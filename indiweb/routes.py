"""Route handlers for the INDI Web Manager application."""

import asyncio
import copy
import glob
import json
import logging
import os
import platform
import shutil
import socket
import subprocess
from typing import Callable, List, Optional, cast

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse
from importlib_metadata import version

from .database import Database
from .device import Device
from .driver import (
    DRIVER_SOURCES,
    SOURCE_SYSTEM,
    DeviceDriver,
    DriverCollection,
    DriverCollectionManager,
    load_system_only_drivers,
    parse_label,
)
from .flatpak import FLATPAK_BRANCHES, LAZY_WAIT_SECONDS, branch_for_source, source_for_branch
from .indi_server import IndiServer, is_remote_driver_spec
from .state import AppState

router = APIRouter()

# Requests that carry this header with the value "webui" come from the web UI:
# their profile settings and driver lists are taken as they are. Other callers,
# such as KStars, cannot see every driver of a profile, so the drivers they
# cannot see and the driver source chosen in the web UI are kept.
WEBUI_HEADER = "X-Indiweb-Source"

# Driver files in the INDI config directory that are data, not settings
_KEEP_CONFIG_FILES = {"ParkData.xml"}


# --- Dependency injection ---


def get_state(request: Request) -> AppState:
    """Extract typed app state from request. Single cast at framework boundary."""
    return cast(AppState, request.app.state)


def get_db(request: Request) -> Database:
    state: AppState = get_state(request)
    return state.db


def get_indi_server(request: Request) -> IndiServer:
    state: AppState = get_state(request)
    return state.indi_server


def get_collection(request: Request) -> DriverCollection:
    state: AppState = get_state(request)
    return state.collection


def get_drivers(request: Request) -> DriverCollectionManager:
    state: AppState = get_state(request)
    return state.drivers


def get_indi_device(request: Request) -> Device:
    state: AppState = get_state(request)
    return state.indi_device


def get_args(request: Request):
    return get_state(request).args


# --- Helpers ---


def _is_webui(request: Request) -> bool:
    return request.headers.get(WEBUI_HEADER, "").lower() == "webui"


def _profile_source(info: Optional[dict]) -> str:
    """The driver source of a profile. Profiles that never chose one use the system drivers."""
    source = (info or {}).get('driver_source') or SOURCE_SYSTEM
    return source if source in DRIVER_SOURCES else SOURCE_SYSTEM


def _profile_rules(info: Optional[dict]) -> List[dict]:
    """The driver rules (scripts) of a profile."""
    raw = (info or {}).get('scripts')
    if not raw:
        return []
    try:
        rules = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        logging.warning("Failed to parse scripts JSON for profile %s" % (info or {}).get('name'))
        return []
    if not isinstance(rules, list):
        return []
    return [rule for rule in rules if isinstance(rule, dict)]


def _rule_for(rules: List[dict], label: str) -> Optional[dict]:
    for rule in rules:
        if rule.get('Driver') == label:
            return rule
    return None


def _with_rule(driver: DeviceDriver, rule: Optional[dict]) -> DeviceDriver:
    """A copy of *driver* with *rule*, so that rules never stay on the shared driver objects."""
    one_driver = copy.copy(driver)
    one_driver.rule = rule
    return one_driver


def _hidden_from_kstars(label: str, master: str, master_collection: Callable[[], Optional[DriverCollection]]) -> bool:
    """
    Whether the KStars view of a profile leaves out a stored driver label.

    KStars only gets plain labels. A tagged driver that the profile's own source
    does not have is left out, because KStars could not find it. KStars cannot
    remove such a driver, so its profile syncs keep it.
    """
    base, tag = parse_label(label)
    if tag is None or tag == master:
        return False
    collection = master_collection()
    return collection is None or collection.by_label(base) is None


def _cached(getter: Callable[[], Optional[DriverCollection]]) -> Callable[[], Optional[DriverCollection]]:
    """Calls *getter* at most once."""
    result: List[Optional[DriverCollection]] = []

    def get() -> Optional[DriverCollection]:
        if not result:
            result.append(getter())
        return result[0]
    return get


def _collection_or_404(drivers: DriverCollectionManager, source: Optional[str]) -> DriverCollection:
    collection = drivers.get(source or SOURCE_SYSTEM)
    if collection is None:
        raise HTTPException(status_code=404, detail=f"Driver source '{source}' is not available")
    return collection


# --- Profile startup logic ---


def start_profile(state: AppState, profile: str, collection_wait: float = LAZY_WAIT_SECONDS) -> None:
    """
    Starts the INDI server with the specified profile.

    The main indiserver runs from the profile's driver source. Each driver comes
    from the source in its label tag, from the profile's source, or from the first
    other installed source that has it; drivers from other sources run on
    secondary indiservers.

    Args:
        state: Typed app state with db, drivers, indi_server.
        profile: The name of the profile to start.
        collection_wait: Seconds to wait for flatpak drivers that are still loading.
    """
    db = state.db
    indi_server = state.indi_server

    info = db.get_profile(profile)

    if info is None:
        logging.warning(f"Profile '{profile}' not found in the database.")
        raise HTTPException(status_code=404, detail=f"Profile '{profile}' not found")

    master = _profile_source(info)
    if master != SOURCE_SYSTEM and state.drivers.get(master, collection_wait) is None:
        installed = state.flatpak.installed_branches() if state.flatpak is not None and state.flatpak.available else {}
        if branch_for_source(master) in installed:
            raise HTTPException(status_code=503,
                                detail=f"The '{master}' drivers of profile '{profile}' are not ready yet: "
                                "the KStars flatpak is not answering. Try again shortly.")
        logging.warning(f"Driver source '{master}' of profile '{profile}' is not installed, using the system drivers.")
        master = SOURCE_SYSTEM

    # Load every installed source once, so that looking up the drivers does not wait again
    for source in state.drivers.available_sources():
        state.drivers.get(source, collection_wait)

    rules = _profile_rules(info)
    system_only = load_system_only_drivers(state.args.conf)
    all_drivers = []

    for d in db.get_profile_drivers_labels(profile):
        label = d.get('label')
        if not label:
            continue
        logging.debug("Finding driver with label: " + label)
        one_driver = state.drivers.resolve(label, master, system_only, wait=0)
        if one_driver is None:
            logging.warning("Driver " + label + " is not found on the system. Install the driver.")
        else:
            logging.info(f"Adding driver: {one_driver.label} ({one_driver.driver_source})")
            all_drivers.append(_with_rule(one_driver, _rule_for(rules, one_driver.label)))

    # Find if we have any remote drivers
    for remote_driver in db.get_profile_remote_drivers(profile) or []:
        driver = remote_driver['drivers']
        one_driver = DeviceDriver(driver, driver, "1.0", driver, "Remote", driver_source=master)
        one_driver.rule = _rule_for(rules, driver)
        logging.info("Adding remote driver: " + driver)
        all_drivers.append(one_driver)

    # Sort drivers - those with a rule first, then remote drivers (family="Remote"), then others
    all_drivers = sorted(all_drivers,
                         key=lambda d: (0 if getattr(d, 'rule', None) else 1,
                                        1 if getattr(d, 'family', '') == 'Remote' else 2))

    if all_drivers:
        # Auto connect drivers 3 seconds after the last one has started, if required.
        auto_connect = indi_server.auto_connect if info['autoconnect'] == 1 else None
        indi_server.start(info['port'], all_drivers, master, on_drivers_started=auto_connect)


def _keep_drivers_hidden_from_kstars(state: AppState, name: str, drivers: list) -> list:
    """
    Merges a driver list sent by KStars with the stored one.

    The stored drivers that KStars was not shown (see _hidden_from_kstars) are kept,
    and the source tag of a stored driver is put back on the plain label KStars sends
    for it. Every other driver is as KStars sent it.
    """
    existing_rows = state.db.get_profile_drivers_labels(name)
    if not existing_rows:
        return drivers

    master = _profile_source(state.db.get_profile(name))
    master_collection = _cached(lambda: state.drivers.get(master))

    tagged = {}
    kept = []
    for row in existing_rows:
        label = row['label']
        base, tag = parse_label(label)
        if _hidden_from_kstars(label, master, master_collection):
            logging.info(f"Keeping driver '{label}' of profile '{name}': KStars cannot see it")
            kept.append({'label': label})
        elif tag is not None:
            tagged[base] = label

    result = []
    for d in drivers:
        if isinstance(d, dict) and d.get('label'):
            base, tag = parse_label(d['label'])
            if tag is None and base in tagged:
                d = dict(d, label=tagged[base])
            if any(k['label'] == d['label'] for k in kept):
                continue
        result.append(d)
    return result + kept


def _find_driver(state: AppState, label: str) -> Optional[DeviceDriver]:
    """
    The driver a label refers to: the running driver with that label, or the driver
    from the collections, with the rule of the active profile.
    """
    base, _ = parse_label(label)
    running = state.indi_server.get_running_drivers().get(base)
    if running is not None:
        return running
    master = state.indi_server.get_driver_source()
    driver = state.drivers.resolve(label, master, load_system_only_drivers(state.args.conf))
    if driver is None:
        return None
    rules = _profile_rules(state.db.get_profile(state.active_profile)) if state.active_profile else []
    return _with_rule(driver, _rule_for(rules, driver.label))


# --- Web Interface ---


@router.get("/", response_class=HTMLResponse, tags=["Web Interface"])
async def main_form(request: Request,
                    db: Database = Depends(get_db),
                    collection: DriverCollection = Depends(get_collection),
                    state: AppState = Depends(get_state)):
    """Renders the main form page."""
    state.saved_profile = request.cookies.get('indiserver_profile') or 'Simulators'
    drivers = collection.get_families()
    profiles = db.get_profiles()
    logging.debug(f"Profiles retrieved from DB: {profiles}")
    return state.templates.TemplateResponse(
        request,
        "form.tpl",
        {"profiles": profiles,
         "drivers": drivers,
         "saved_profile": state.saved_profile,
         "hostname": state.hostname,
         "sorted": sorted}
    )


# --- Profiles ---


@router.get('/api/profiles', tags=["Profiles"])
async def get_json_profiles(db: Database = Depends(get_db)):
    """Gets all profiles from the database as JSON."""
    results = db.get_profiles()
    return JSONResponse(content=results)


@router.get('/api/profiles/{item}', tags=["Profiles"])
async def get_json_profile(item: str, db: Database = Depends(get_db)):
    """Gets information for a specific profile as JSON."""
    results = db.get_profile(item)
    if results:
        return JSONResponse(content=results)
    raise HTTPException(status_code=404, detail="Profile not found")


@router.post('/api/profiles/{name}', tags=["Profiles"])
async def add_profile(name: str, db: Database = Depends(get_db)):
    """Adds a new profile to the database."""
    db.add_profile(name)
    return {"message": f"Profile {name} added"}


@router.delete('/api/profiles/{name}', tags=["Profiles"])
async def delete_profile(name: str, db: Database = Depends(get_db)):
    """Deletes a profile from the database."""
    db.delete_profile(name)
    return {"message": f"Profile {name} deleted"}


@router.put('/api/profiles/{name}', tags=["Profiles"])
async def update_profile(request: Request, response: Response, name: str,
                         db: Database = Depends(get_db),
                         args=Depends(get_args),
                         state: AppState = Depends(get_state)):
    """
    Updates the information for a specific profile.

    Fields that are not sent keep their stored value. The driver source is set by
    the web UI; other callers, such as KStars, only set it for a profile that has none.
    """
    response.set_cookie(key="indiserver_profile", value=name, max_age=3600000, path='/')
    data = await request.json()
    existing = db.get_profile(name) or {}

    port = data.get('port', existing.get('port', args.indi_port))
    autostart = bool(data['autostart']) if 'autostart' in data else bool(existing.get('autostart', 0))
    autoconnect = bool(data['autoconnect']) if 'autoconnect' in data else bool(existing.get('autoconnect', 0))
    scripts = data['scripts'] if 'scripts' in data else existing.get('scripts')

    requested = data.get('driver_source')
    if requested is not None and requested not in DRIVER_SOURCES:
        logging.warning(f"Ignoring unknown driver source '{requested}' for profile {name}")
        requested = None
    if _is_webui(request):
        driver_source = requested
    else:
        driver_source = None if existing.get('driver_source') else requested

    db.update_profile(name, port, autostart, autoconnect, scripts, driver_source)
    return {"message": f"Profile {name} updated"}


@router.post('/api/profiles/{name}/drivers', tags=["Profiles"])
async def save_profile_drivers(request: Request, name: str,
                               db: Database = Depends(get_db),
                               state: AppState = Depends(get_state)):
    """
    Saves the drivers associated with a profile.

    The web UI list replaces the stored one. Lists from other callers, such as
    KStars, keep the stored drivers that GET .../labels does not show them.
    """
    data = await request.json()
    if not _is_webui(request):
        data = await asyncio.to_thread(_keep_drivers_hidden_from_kstars, state, name, data)
    db.save_profile_drivers(name, data)
    return {"message": f"Drivers saved for profile {name}"}


@router.post('/api/profiles/custom/add', tags=["Profiles"])
async def save_profile_custom_driver(request: Request,
                                     db: Database = Depends(get_db),
                                     collection: DriverCollection = Depends(get_collection)):
    """Adds a custom driver to the database and updates the driver collection."""
    data = await request.json()
    db.save_profile_custom_driver(data)
    collection.clear_custom_drivers()
    collection.parse_custom_drivers(db.get_custom_drivers())
    return {"message": "Custom driver saved and collection updated"}


@router.get('/api/profiles/{item}/labels', tags=["Profiles"])
def get_json_profile_labels(item: str, raw: bool = False,
                            db: Database = Depends(get_db),
                            drivers: DriverCollectionManager = Depends(get_drivers)):
    """
    Gets the driver labels for a specific profile as JSON.

    By default source tags are removed, and drivers that the profile's driver source
    does not have are left out, as KStars could not find them. With raw=true the
    stored labels are returned as they are.
    """
    rows = db.get_profile_drivers_labels(item)
    if raw:
        return JSONResponse(content=rows)

    master = _profile_source(db.get_profile(item))
    master_collection = _cached(lambda: drivers.get(master))
    results = [{'label': parse_label(row['label'])[0]} for row in rows
               if not _hidden_from_kstars(row['label'], master, master_collection)]
    return JSONResponse(content=results)


@router.get('/api/profiles/{item}/remote', tags=["Profiles"])
async def get_remote_drivers(item: str, db: Database = Depends(get_db)):
    """Gets the remote drivers for a specific profile as JSON."""
    results = db.get_profile_remote_drivers(item)
    if results and isinstance(results, list) and len(results) > 0:
        return JSONResponse(content=results[0])
    return JSONResponse(content={})


@router.get('/api/profiles/{item}/driver-source', tags=["Profiles"])
async def get_profile_driver_source(item: str, db: Database = Depends(get_db)):
    """Gets the driver source of a specific profile."""
    info = db.get_profile(item)
    if info is None:
        raise HTTPException(status_code=404, detail="Profile not found")
    return {"profile": item, "driver_source": _profile_source(info)}


# --- Server ---


@router.get('/api/server/status', tags=["Server"])
async def get_server_status(indi_server: IndiServer = Depends(get_indi_server),
                            state: AppState = Depends(get_state)):
    """Gets the status of the INDI server and the active profile as JSON."""
    status = [{'status': str(indi_server.is_running()), 'active_profile': state.active_profile}]
    return JSONResponse(content=status)


@router.get('/api/server/drivers', tags=["Server"])
async def get_server_drivers(indi_server: IndiServer = Depends(get_indi_server)):
    """Lists the currently running server drivers as JSON."""
    drivers = []
    if indi_server.is_running() is True:
        for driver in indi_server.get_running_drivers().values():
            drivers.append(driver.__dict__)
    return JSONResponse(content=drivers)


@router.get('/api/server/driver-sources', tags=["Server"])
def get_driver_sources(state: AppState = Depends(get_state)):
    """Lists the installed driver sources: the system INDI drivers and the KStars flatpak branches."""
    sources = [{"id": SOURCE_SYSTEM, "name": "System INDI drivers", "version": "", "origin": ""}]
    if state.flatpak is not None and state.flatpak.available:
        installed = state.flatpak.installed_branches()
        for branch in FLATPAK_BRANCHES:
            if branch in installed:
                info = installed[branch]
                name = f"KStars flatpak {branch}" + (f" ({info['version']})" if info['version'] else "")
                sources.append({"id": source_for_branch(branch), "name": name,
                                "version": info['version'], "origin": info['origin']})
    return sources


@router.post('/api/server/start/{profile}', tags=["Server"])
async def start_server(response: Response, profile: str,
                       indi_server: IndiServer = Depends(get_indi_server),
                       state: AppState = Depends(get_state)):
    """Starts the INDI server for a specific profile."""
    state.saved_profile = profile
    state.active_profile = profile
    response.set_cookie(key="indiserver_profile", value=profile, max_age=3600000, path='/')
    await asyncio.to_thread(start_profile, state, profile)
    # Wait for driver starter thread so getActiveDrivers sees all drivers when frontend polls
    await asyncio.to_thread(indi_server.wait_for_drivers_started, 5)
    return {"message": f"INDI server started for profile {profile}"}


@router.post('/api/server/stop', tags=["Server"])
async def stop_server(request: Request):
    """Stops the INDI server."""
    state = get_state(request)
    await asyncio.to_thread(state.indi_server.stop)
    state.active_profile = ""
    return {"message": "INDI server stopped"}


# --- Info ---


@router.get('/api/info/version', tags=["Info"])
async def get_version():
    """Gets the version of indiwebmanager."""
    return {"version": version("indiweb")}


@router.get('/api/info/arch', tags=["Info"])
async def get_arch():
    """Gets the architecture of the system."""
    arch = platform.machine()
    if arch == "aarch64":
        arch = "arm64"
    elif arch == "armv7l":
        arch = "armhf"
    return arch


@router.get('/api/info/hostname', tags=["Info"])
async def get_hostname():
    """Gets the hostname of the system."""
    return {"hostname": socket.gethostname()}


# --- Drivers ---


@router.get('/api/drivers/groups', tags=["Drivers"])
def get_json_groups(source: Optional[str] = None,
                    drivers: DriverCollectionManager = Depends(get_drivers)):
    """Gets all driver families of a driver source (default: system) as JSON."""
    families = _collection_or_404(drivers, source).get_families()
    return JSONResponse(content=sorted(families.keys()))


@router.get('/api/drivers', tags=["Drivers"])
def get_json_drivers(source: Optional[str] = None, merged: bool = False,
                     drivers: DriverCollectionManager = Depends(get_drivers)):
    """
    Gets all drivers of a driver source (default: system) as JSON.

    With merged=true the drivers of every installed source are listed: drivers of
    *source* as they are, drivers that only other sources have with a ``[source]``
    tag in their label, e.g. "ZWO CCD [flatpak-stable]".
    """
    if merged:
        return JSONResponse(content=drivers.merged_drivers(source or SOURCE_SYSTEM))
    collection = _collection_or_404(drivers, source)
    return JSONResponse(content=[ob.__dict__ for ob in collection.drivers])


@router.delete('/api/drivers', tags=["Drivers"])
def delete_driver_configs(state: AppState = Depends(get_state)):
    """Deletes the saved driver settings (*.xml, *.default) and driver logs. Mount park data is kept."""
    dirs = {os.path.abspath(state.args.conf)}
    if state.flatpak is not None and state.flatpak.run_as:
        dirs.add(os.path.join(state.flatpak.home, '.indi'))
    removed = 0
    for conf_dir in sorted(dirs):
        for pattern in ('*.xml', '*.default', os.path.join('logs', '*')):
            for path in glob.glob(os.path.join(conf_dir, pattern)):
                if os.path.basename(path) in _KEEP_CONFIG_FILES:
                    continue
                try:
                    if os.path.isdir(path) and not os.path.islink(path):
                        shutil.rmtree(path)
                    else:
                        os.remove(path)
                    removed += 1
                except OSError as e:
                    logging.warning(f"Could not delete {path}: {e}")
    logging.info(f"Deleted {removed} driver configuration and log files")
    return {"message": f"Deleted {removed} driver configuration and log files"}


@router.post('/api/drivers/start/{label}', tags=["Drivers"])
async def start_driver(label: str, state: AppState = Depends(get_state)):
    """Starts an INDI driver by label. A label may carry a source tag, e.g. "ZWO CCD [flatpak-stable]"."""
    driver = await asyncio.to_thread(_find_driver, state, label)
    if driver is None:
        raise HTTPException(status_code=404, detail="Driver not found")
    if not state.indi_server.is_running():
        raise HTTPException(status_code=409, detail="INDI server is not running")
    await asyncio.to_thread(state.indi_server.start_driver, driver)
    logging.info('Driver "%s" started.' % label)
    return {"message": f"Driver {label} started"}


def _check_remote_driver_spec(label: str):
    """Rejects a remote driver that is not [device]@host[:port] or that indiserver could misread."""
    if not is_remote_driver_spec(label):
        raise HTTPException(status_code=400,
                            detail="A remote driver must be [device]@host[:port], without quotes or control characters")


@router.post('/api/drivers/start_remote/{label}', tags=["Drivers"])
async def start_remote_driver(label: str,
                              indi_server: IndiServer = Depends(get_indi_server)):
    """Starts a remote INDI driver given as [device]@host[:port]."""
    _check_remote_driver_spec(label)
    driver = DeviceDriver(label, label, "1.0", label, "Remote", driver_source=indi_server.get_driver_source())
    await asyncio.to_thread(indi_server.start_driver, driver)
    logging.info('Driver "%s" started.' % label)
    return {"message": f"Remote driver {label} started"}


@router.post('/api/drivers/stop/{label}', tags=["Drivers"])
async def stop_driver(label: str, state: AppState = Depends(get_state)):
    """Stops an INDI driver by label."""
    driver = await asyncio.to_thread(_find_driver, state, label)
    if driver is None:
        raise HTTPException(status_code=404, detail="Driver not found")
    await asyncio.to_thread(state.indi_server.stop_driver, driver)
    logging.info('Driver "%s" stopped.' % label)
    return {"message": f"Driver {label} stopped"}


@router.post('/api/drivers/stop_remote/{label}', tags=["Drivers"])
async def stop_remote_driver(label: str,
                             indi_server: IndiServer = Depends(get_indi_server)):
    """Stops a remote INDI driver given as [device]@host[:port]."""
    _check_remote_driver_spec(label)
    driver = DeviceDriver(label, label, "1.0", label, "Remote", driver_source=indi_server.get_driver_source())
    await asyncio.to_thread(indi_server.stop_driver, driver)
    logging.info('Driver "%s" stopped.' % label)
    return {"message": f"Remote driver {label} stopped"}


@router.post('/api/drivers/restart/{label}', tags=["Drivers"])
async def restart_driver(label: str, state: AppState = Depends(get_state)):
    """Restarts an INDI driver by label, on the indiserver of its driver source."""
    driver = await asyncio.to_thread(_find_driver, state, label)
    if driver is None:
        raise HTTPException(status_code=404, detail="Driver not found")
    await asyncio.to_thread(state.indi_server.stop_driver, driver)
    await asyncio.to_thread(state.indi_server.start_driver, driver)
    logging.info('Driver "%s" restarted.' % label)
    return {"message": f"Driver {label} restarted"}


# --- Devices ---


@router.get('/api/devices', tags=["Devices"])
async def get_devices(indi_device: Device = Depends(get_indi_device),
                      indi_server: IndiServer = Depends(get_indi_server)):
    """Gets a list of connected INDI devices as JSON."""
    devices = await asyncio.to_thread(indi_device.get_devices, indi_server.port)
    return JSONResponse(content=devices)


# --- System ---


@router.post('/api/system/reboot', tags=["System"])
async def system_reboot(request: Request, args=Depends(get_args)):
    """Reboots the system running indi-web."""
    logging.info('System reboot, stopping server...')
    await stop_server(request)
    logging.info('rebooting...')
    sudo = args.sudo
    subprocess.run(["sudo", "reboot"] if sudo else ["reboot"])
    return {"message": "System is rebooting"}


@router.post('/api/system/poweroff', tags=["System"])
async def system_poweroff(request: Request, args=Depends(get_args)):
    """Powers off the system."""
    logging.info('System poweroff, stopping server...')
    await stop_server(request)
    logging.info('poweroff...')
    sudo = args.sudo
    subprocess.run(["sudo", "poweroff"] if sudo else ["poweroff"])
    return {"message": "System is powering off"}
