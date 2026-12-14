"""Driver sources: label tags, system-only drivers, flatpak collections and driver resolution.

The KStars flatpak is replaced by a fake that serves fixture XML, so these tests
do not depend on the flatpaks installed on the machine.
"""

import os

import pytest

from indiweb.driver import (
    DriverCollection,
    DriverCollectionManager,
    load_system_only_drivers,
    parse_label,
    tagged_label,
)
from indiweb.flatpak import Flatpak

FIXTURE_XML_DIR = os.path.join(os.path.dirname(__file__), "fixtures", "xml")

FLATPAK_XML = """<?xml version="1.0"?>
<indilist>
  <devGroup group="CCDs">
    <device label="CCD Simulator">
      <driver name="CCD Simulator">indi_simulator_ccd</driver>
      <version>2.0</version>
    </device>
    <device label="ZWO CCD" mdpd="true">
      <driver name="ZWO CCD">indi_asi_ccd</driver>
      <version>2.0</version>
    </device>
  </devGroup>
  <devGroup group="Auxiliary">
    <device label="Joystick">
      <driver name="Joystick">indi_joystick</driver>
      <version>1.0</version>
    </device>
  </devGroup>
</indilist>
"""

MASTER_XML = """<?xml version="1.0"?>
<indilist>
  <devGroup group="CCDs">
    <device label="QHY CCD">
      <driver name="QHY CCD">indi_qhy_ccd</driver>
      <version>3.0</version>
    </device>
  </devGroup>
</indilist>
"""


class FakeFlatpak:
    """Serves fixture XML as the driver files of the installed KStars flatpak branches."""

    available = True
    run_as = None

    def __init__(self, branches=None, ready=True):
        self.branches = branches if branches is not None else {
            "stable": {"version": "3.8.0", "origin": "flathub"},
            "master": {"version": "3.8.1", "origin": "kstars-nightly"},
        }
        self.xml = {"stable": FLATPAK_XML, "master": MASTER_XML}
        self.ready = ready
        self.reads = 0

    def installed_branches(self):
        return dict(self.branches)

    def wait_until_ready(self, branch, max_wait):
        return self.ready

    def read_driver_xml(self, branch):
        self.reads += 1
        return {"drivers.xml": self.xml[branch]}


@pytest.fixture
def system():
    return DriverCollection(FIXTURE_XML_DIR)


@pytest.fixture
def flatpak():
    return FakeFlatpak()


@pytest.fixture
def manager(system, flatpak):
    return DriverCollectionManager(system, flatpak)


# --- Labels ---


def test_parse_label_with_and_without_tag():
    assert parse_label("ZWO CCD [flatpak-stable]") == ("ZWO CCD", "flatpak-stable")
    assert parse_label("LibCamera [system]") == ("LibCamera", "system")
    assert parse_label("ZWO CCD") == ("ZWO CCD", None)
    # Brackets that are not a known source stay part of the label
    assert parse_label("Camera [v2]") == ("Camera [v2]", None)


def test_tagged_label_round_trips():
    assert parse_label(tagged_label("ZWO CCD", "flatpak-master")) == ("ZWO CCD", "flatpak-master")


def test_system_only_drivers_builtin_and_conf(tmp_path):
    assert load_system_only_drivers(str(tmp_path)) == {"Joystick", "LibCamera"}
    (tmp_path / "system_only_drivers.conf").write_text("# comment\n\nMy Driver\n  Other Driver  \n")
    assert load_system_only_drivers(str(tmp_path)) == {"Joystick", "LibCamera", "My Driver", "Other Driver"}


# --- Collections ---


def test_collection_from_xml_content_uses_flatpak_paths():
    collection = DriverCollection("/app/share/indi", "flatpak-stable", xml_files={"a.xml": FLATPAK_XML})
    driver = collection.by_label("ZWO CCD")
    assert driver is not None
    assert driver.driver_source == "flatpak-stable"
    assert driver.mdpd is True
    assert collection.files == []


def test_collection_missing_directory_is_empty(tmp_path):
    assert DriverCollection(str(tmp_path / "missing")).drivers == []


def test_system_drivers_have_system_source(system):
    assert all(d.driver_source == "system" for d in system.drivers)


def test_manager_loads_flatpak_collection_once(manager, flatpak):
    first = manager.get("flatpak-stable")
    assert first is not None and first.by_label("ZWO CCD") is not None
    assert manager.get("flatpak-stable") is first
    assert flatpak.reads == 1


def test_manager_reloads_when_flatpak_is_updated(manager, flatpak):
    manager.get("flatpak-stable")
    flatpak.branches["stable"] = {"version": "3.9.0", "origin": "flathub"}
    manager.get("flatpak-stable")
    assert flatpak.reads == 2


def test_manager_does_not_remember_failed_load(system):
    flatpak = FakeFlatpak(ready=False)
    manager = DriverCollectionManager(system, flatpak)
    assert manager.get("flatpak-stable", wait=0) is None
    flatpak.ready = True
    assert manager.get("flatpak-stable", wait=0) is not None


def test_manager_unknown_or_missing_sources(system):
    manager = DriverCollectionManager(system, FakeFlatpak(branches={"stable": {"version": "1", "origin": ""}}))
    assert manager.get("system") is system
    assert manager.get("flatpak-master") is None
    assert manager.get("bogus") is None
    assert manager.available_sources() == ["system", "flatpak-stable"]


def test_manager_without_flatpak(system):
    manager = DriverCollectionManager(system, None)
    assert manager.available_sources() == ["system"]
    assert manager.get("flatpak-stable") is None
    assert manager.resolve("ZWO CCD", "system") is None


# --- Resolution ---


def test_resolve_prefers_master_source(manager):
    assert manager.resolve("CCD Simulator", "system").driver_source == "system"
    assert manager.resolve("CCD Simulator", "flatpak-stable").driver_source == "flatpak-stable"


def test_resolve_falls_back_to_other_sources(manager):
    assert manager.resolve("ZWO CCD", "system").driver_source == "flatpak-stable"
    assert manager.resolve("QHY CCD", "system").driver_source == "flatpak-master"
    assert manager.resolve("Telescope Simulator", "flatpak-stable").driver_source == "system"
    assert manager.resolve("No Such Driver", "system") is None


def test_resolve_tag_uses_only_that_source(manager):
    assert manager.resolve("CCD Simulator [flatpak-stable]", "system").driver_source == "flatpak-stable"
    assert manager.resolve("ZWO CCD [flatpak-master]", "system") is None


def test_resolve_system_only_drivers_from_system(manager, system):
    system.parse_custom_drivers([{"name": "Joystick", "label": "Joystick", "version": "1",
                                  "exec": "indi_joystick", "family": "Auxiliary"}])
    driver = manager.resolve("Joystick [flatpak-stable]", "flatpak-stable")
    assert driver is not None and driver.driver_source == "system"


def test_merged_drivers_tags_drivers_of_other_sources(manager):
    labels = {d["label"]: d["driver_source"] for d in manager.merged_drivers("system")}
    assert labels["CCD Simulator"] == "system"
    assert labels["ZWO CCD [flatpak-stable]"] == "flatpak-stable"
    assert labels["QHY CCD [flatpak-master]"] == "flatpak-master"
    assert "CCD Simulator [flatpak-stable]" not in labels


def test_merged_drivers_with_flatpak_master_source(manager):
    labels = {d["label"] for d in manager.merged_drivers("flatpak-stable")}
    assert "ZWO CCD" in labels
    assert "Telescope Simulator [system]" in labels


# --- Running flatpak as its owner ---


def test_flatpak_command_runs_as_owner():
    flatpak = Flatpak.__new__(Flatpak)
    flatpak.run_as = "astro"
    assert flatpak.command("list") == ["runuser", "-u", "astro", "--", "flatpak", "list"]
    flatpak.run_as = None
    assert flatpak.command("list") == ["flatpak", "list"]


def test_flatpak_user_ignored_when_not_root(monkeypatch):
    import pwd
    monkeypatch.setattr("indiweb.flatpak.platform.system", lambda: "Linux")
    monkeypatch.setattr("indiweb.flatpak.shutil.which", lambda name: "/usr/bin/" + name)
    monkeypatch.setattr("indiweb.flatpak.os.geteuid", lambda: 1000)
    other = next((p.pw_name for p in pwd.getpwall() if p.pw_uid not in (0, 1000)), None)
    if other is None:
        pytest.skip("no other user on this machine")
    assert Flatpak(other).run_as is None


def test_flatpak_root_uses_flatpak_user(monkeypatch):
    import pwd
    monkeypatch.setattr("indiweb.flatpak.platform.system", lambda: "Linux")
    monkeypatch.setattr("indiweb.flatpak.shutil.which", lambda name: "/usr/bin/" + name)
    monkeypatch.setattr("indiweb.flatpak.os.geteuid", lambda: 0)
    user = next((p for p in pwd.getpwall() if p.pw_uid != 0), None)
    if user is None:
        pytest.skip("no non-root user on this machine")
    flatpak = Flatpak(user.pw_name)
    assert flatpak.run_as == user.pw_name
    assert flatpak.home == user.pw_dir


def test_flatpak_root_finds_single_owner(monkeypatch):
    import pwd
    monkeypatch.setattr("indiweb.flatpak.platform.system", lambda: "Linux")
    monkeypatch.setattr("indiweb.flatpak.shutil.which", lambda name: "/usr/bin/" + name)
    monkeypatch.setattr("indiweb.flatpak.os.geteuid", lambda: 0)
    user = next((p for p in pwd.getpwall() if p.pw_uid != 0), None)
    if user is None:
        pytest.skip("no non-root user on this machine")
    monkeypatch.setattr("indiweb.flatpak.find_flatpak_owners", lambda app_id="": [user.pw_name])
    assert Flatpak().run_as == user.pw_name
    monkeypatch.setattr("indiweb.flatpak.find_flatpak_owners", lambda app_id="": [user.pw_name, "other"])
    assert Flatpak().run_as is None
