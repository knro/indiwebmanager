"""API tests for profile syncing with KStars, profile start and driver sources."""

import json
import os
from unittest.mock import patch

import pytest

from indiweb.driver import DriverCollectionManager
from tests.test_driver_sources import FakeFlatpak

WEBUI = {"X-Indiweb-Source": "webui"}


@pytest.fixture
def flatpak_app(test_app):
    """The test app with a fake KStars flatpak that has stable and master branches."""
    flatpak = FakeFlatpak()
    test_app.state.flatpak = flatpak
    test_app.state.drivers = DriverCollectionManager(test_app.state.collection, flatpak)
    return test_app


@pytest.fixture
def started(test_app):
    """Records IndiServer.start calls instead of starting indiserver."""
    with patch.object(test_app.state.indi_server, "start") as start:
        yield start


def raw_labels(client, profile):
    return [d["label"] for d in client.get(f"/api/profiles/{profile}/labels?raw=true").json()]


# --- Profile settings ---


def test_kstars_sync_with_script_list(client):
    """KStars sends scripts as a JSON array; they are stored and returned as JSON text."""
    client.post("/api/profiles/KS")
    rules = [{"Driver": "CCD Simulator", "PreDelay": 1}]
    r = client.put("/api/profiles/KS", json={"port": 7625, "driver_source": "system", "autoconnect": 1,
                                             "scripts": rules})
    assert r.status_code == 200, r.text
    profile = client.get("/api/profiles/KS").json()
    assert json.loads(profile["scripts"]) == rules
    assert profile["port"] == 7625
    assert profile["autoconnect"] == 1


def test_put_keeps_fields_not_sent(client):
    """A KStars sync, which never sends autostart, does not turn autostart off or drop scripts."""
    client.post("/api/profiles/Keep")
    client.put("/api/profiles/Keep", headers=WEBUI,
               json={"port": 7624, "autostart": 1, "autoconnect": 1, "scripts": '[{"Driver": "CCD Simulator"}]'})
    client.put("/api/profiles/Keep", json={"port": 7624, "driver_source": "system", "autoconnect": 0})
    profile = client.get("/api/profiles/Keep").json()
    assert profile["autostart"] == 1
    assert profile["autoconnect"] == 0
    assert json.loads(profile["scripts"]) == [{"Driver": "CCD Simulator"}]


def test_webui_save_keeps_scripts(client):
    """The web UI does not send scripts, so saving its settings keeps them."""
    client.post("/api/profiles/WebKeep")
    client.put("/api/profiles/WebKeep", json={"port": 7624, "scripts": [{"Driver": "CCD Simulator"}]})
    client.put("/api/profiles/WebKeep", headers=WEBUI, json={"port": 7624, "autostart": 0, "autoconnect": 0})
    assert json.loads(client.get("/api/profiles/WebKeep").json()["scripts"]) == [{"Driver": "CCD Simulator"}]


def test_driver_source_set_by_kstars_only_when_unset(client):
    """KStars sets the driver source of a new profile, but cannot change one already chosen."""
    client.post("/api/profiles/Src")
    assert client.get("/api/profiles/Src/driver-source").json()["driver_source"] == "system"
    client.put("/api/profiles/Src", json={"port": 7624, "driver_source": "flatpak-stable"})
    assert client.get("/api/profiles/Src").json()["driver_source"] == "flatpak-stable"
    client.put("/api/profiles/Src", json={"port": 7624, "driver_source": "system"})
    assert client.get("/api/profiles/Src").json()["driver_source"] == "flatpak-stable"
    client.put("/api/profiles/Src", headers=WEBUI, json={"port": 7624, "driver_source": "flatpak-master"})
    assert client.get("/api/profiles/Src").json()["driver_source"] == "flatpak-master"
    client.put("/api/profiles/Src", headers=WEBUI, json={"port": 7624, "driver_source": "bogus"})
    assert client.get("/api/profiles/Src").json()["driver_source"] == "flatpak-master"


def test_profile_driver_source_404(client):
    assert client.get("/api/profiles/Missing/driver-source").status_code == 404


# --- Profile drivers ---


def test_kstars_sync_keeps_drivers_it_cannot_see(flatpak_app, client):
    """Drivers that the labels KStars gets leave out survive a KStars sync."""
    client.post("/api/profiles/Mixed")
    client.post("/api/profiles/Mixed/drivers", headers=WEBUI,
                json=[{"label": "CCD Simulator"}, {"label": "ZWO CCD [flatpak-stable]"}])
    assert [d["label"] for d in client.get("/api/profiles/Mixed/labels").json()] == ["CCD Simulator"]
    client.post("/api/profiles/Mixed/drivers", json=[{"label": "CCD Simulator"}])
    assert raw_labels(client, "Mixed") == ["CCD Simulator", "ZWO CCD [flatpak-stable]"]


def test_kstars_sync_keeps_hidden_drivers_whatever_its_source(flatpak_app, client):
    """KStars reporting another driver source does not make it remove drivers it was not shown."""
    client.post("/api/profiles/Other")
    client.put("/api/profiles/Other", headers=WEBUI, json={"port": 7624, "driver_source": "system"})
    client.post("/api/profiles/Other/drivers", headers=WEBUI,
                json=[{"label": "CCD Simulator"}, {"label": "ZWO CCD [flatpak-stable]"}])
    client.put("/api/profiles/Other", json={"port": 7624, "driver_source": "flatpak-stable"})
    client.post("/api/profiles/Other/drivers", json=[{"label": "CCD Simulator"}])
    assert raw_labels(client, "Other") == ["CCD Simulator", "ZWO CCD [flatpak-stable]"]


def test_kstars_sync_removes_drivers_this_host_lacks(flatpak_app, client):
    """A driver KStars was shown is removed when KStars leaves it out, even if no source here has it."""
    client.post("/api/profiles/Gone")
    client.post("/api/profiles/Gone/drivers", headers=WEBUI,
                json=[{"label": "CCD Simulator"}, {"label": "Driver From Elsewhere"}])
    client.post("/api/profiles/Gone/drivers", json=[{"label": "CCD Simulator"}])
    assert raw_labels(client, "Gone") == ["CCD Simulator"]


def test_kstars_sync_removes_drivers_it_can_see(flatpak_app, client):
    """A driver KStars can see and leaves out was removed in KStars."""
    client.post("/api/profiles/Removed")
    client.post("/api/profiles/Removed/drivers", headers=WEBUI,
                json=[{"label": "CCD Simulator"}, {"label": "Telescope Simulator"}])
    client.post("/api/profiles/Removed/drivers", json=[{"label": "CCD Simulator"}])
    assert raw_labels(client, "Removed") == ["CCD Simulator"]


def test_kstars_sync_keeps_source_tags(flatpak_app, client):
    """A plain label from KStars gets back the source tag chosen in the web UI."""
    client.post("/api/profiles/Tagged")
    client.post("/api/profiles/Tagged/drivers", headers=WEBUI, json=[{"label": "CCD Simulator [flatpak-stable]"}])
    client.post("/api/profiles/Tagged/drivers", json=[{"label": "CCD Simulator"}])
    assert raw_labels(client, "Tagged") == ["CCD Simulator [flatpak-stable]"]


def test_webui_driver_list_replaces_stored_list(flatpak_app, client):
    client.post("/api/profiles/Replace")
    client.post("/api/profiles/Replace/drivers", headers=WEBUI,
                json=[{"label": "CCD Simulator"}, {"label": "ZWO CCD [flatpak-stable]"}])
    client.post("/api/profiles/Replace/drivers", headers=WEBUI, json=[{"label": "CCD Simulator"}])
    assert raw_labels(client, "Replace") == ["CCD Simulator"]


def test_labels_for_kstars_strip_tags_and_hide_other_sources(flatpak_app, client):
    """By default labels have no tags, and drivers the profile's source lacks are left out."""
    client.post("/api/profiles/Labels")
    stored = [{"label": "CCD Simulator [flatpak-stable]"}, {"label": "ZWO CCD [flatpak-stable]"},
              {"label": "Telescope Simulator"}]
    client.post("/api/profiles/Labels/drivers", headers=WEBUI, json=stored)
    labels = [d["label"] for d in client.get("/api/profiles/Labels/labels").json()]
    assert labels == ["CCD Simulator", "Telescope Simulator"]
    assert raw_labels(client, "Labels") == [d["label"] for d in stored]


# --- Profile start ---


def test_start_profile_rules_first_and_not_shared(test_app, client, started):
    """Drivers with rules start first, and rules stay with the profile that has them."""
    client.post("/api/profiles/Rules")
    client.put("/api/profiles/Rules", json={"port": 7624, "scripts": [{"Driver": "Focuser Simulator", "PreDelay": 1}]})
    client.post("/api/profiles/Rules/drivers",
                json=[{"label": "Telescope Simulator"}, {"label": "Focuser Simulator"}, {"remote": "cam@host"}])
    assert client.post("/api/server/start/Rules").status_code == 200

    port, drivers, source = started.call_args.args
    assert [d.label for d in drivers] == ["Focuser Simulator", "cam@host", "Telescope Simulator"]
    assert drivers[0].rule == {"Driver": "Focuser Simulator", "PreDelay": 1}
    assert test_app.state.collection.by_label("Focuser Simulator").rule is None
    assert source == "system"

    client.post("/api/profiles/NoRules")
    client.post("/api/profiles/NoRules/drivers", json=[{"label": "Focuser Simulator"}])
    client.post("/api/server/start/NoRules")
    assert started.call_args.args[1][0].rule is None


def test_start_profile_mixes_driver_sources(flatpak_app, client, started):
    """A flatpak profile runs its drivers from the flatpak, and the others from other sources."""
    client.post("/api/profiles/Flat")
    client.put("/api/profiles/Flat", headers=WEBUI, json={"port": 7624, "driver_source": "flatpak-stable"})
    client.post("/api/profiles/Flat/drivers", headers=WEBUI,
                json=[{"label": "CCD Simulator"}, {"label": "Telescope Simulator [system]"},
                      {"label": "QHY CCD [flatpak-master]"}])
    client.post("/api/server/start/Flat")
    _, drivers, source = started.call_args.args
    assert source == "flatpak-stable"
    assert {d.label: d.driver_source for d in drivers} == {
        "CCD Simulator": "flatpak-stable",
        "Telescope Simulator": "system",
        "QHY CCD": "flatpak-master",
    }


def test_start_profile_source_still_loading_is_an_error(flatpak_app, client, started):
    """A profile whose flatpak is installed but not answering yet is not run from other drivers."""
    flatpak_app.state.flatpak.ready = False
    client.post("/api/profiles/Loading")
    client.put("/api/profiles/Loading", headers=WEBUI, json={"port": 7624, "driver_source": "flatpak-stable"})
    client.post("/api/profiles/Loading/drivers", json=[{"label": "CCD Simulator"}])
    r = client.post("/api/server/start/Loading")
    assert r.status_code == 503
    started.assert_not_called()


def test_start_profile_autoconnect_after_drivers_started(test_app, client, started):
    client.post("/api/profiles/Auto")
    client.put("/api/profiles/Auto", json={"port": 7624, "autoconnect": 1})
    client.post("/api/profiles/Auto/drivers", json=[{"label": "CCD Simulator"}])
    client.post("/api/server/start/Auto")
    assert started.call_args.kwargs["on_drivers_started"] == test_app.state.indi_server.auto_connect


def test_start_profile_unavailable_source_uses_system(client, started):
    """A profile whose flatpak source is not installed runs from the system drivers."""
    client.post("/api/profiles/NoFlatpak")
    client.put("/api/profiles/NoFlatpak", headers=WEBUI, json={"port": 7624, "driver_source": "flatpak-stable"})
    client.post("/api/profiles/NoFlatpak/drivers", json=[{"label": "CCD Simulator"}])
    client.post("/api/server/start/NoFlatpak")
    _, drivers, source = started.call_args.args
    assert source == "system"
    assert [d.label for d in drivers] == ["CCD Simulator"]


# --- Drivers ---


def test_driver_sources_without_flatpak(client):
    assert client.get("/api/server/driver-sources").json() == [
        {"id": "system", "name": "System INDI drivers", "version": "", "origin": ""}]


def test_driver_sources_with_flatpak(flatpak_app, client):
    ids = [s["id"] for s in client.get("/api/server/driver-sources").json()]
    assert ids == ["system", "flatpak-stable", "flatpak-master"]


def test_drivers_of_source_and_merged(flatpak_app, client):
    stable = [d["label"] for d in client.get("/api/drivers?source=flatpak-stable").json()]
    assert "ZWO CCD" in stable and "Telescope Simulator" not in stable
    merged = [d["label"] for d in client.get("/api/drivers?source=system&merged=true").json()]
    assert "ZWO CCD [flatpak-stable]" in merged and "Telescope Simulator" in merged
    assert client.get("/api/drivers/groups?source=flatpak-master").json() == ["CCDs"]


def test_drivers_of_missing_source_404(client):
    assert client.get("/api/drivers?source=flatpak-stable").status_code == 404
    assert client.get("/api/drivers/groups?source=bogus").status_code == 404


def test_start_driver_needs_running_server(client):
    assert client.post("/api/drivers/start/CCD Simulator").status_code == 409


def test_delete_driver_configs(client, tmp_conf):
    """Driver settings and logs are deleted; park data and the profile database are kept."""
    for name in ("CCD Simulator_config.xml", "CCD Simulator_config.xml.default", "ParkData.xml"):
        open(os.path.join(tmp_conf, name), "w").close()
    os.makedirs(os.path.join(tmp_conf, "logs", "2026-12-14"))
    open(os.path.join(tmp_conf, "logs", "2026-12-14", "ccd.log"), "w").close()

    r = client.delete("/api/drivers")
    assert r.status_code == 200
    assert sorted(os.listdir(tmp_conf)) == ["ParkData.xml", "logs", "profiles.db"]
    assert os.listdir(os.path.join(tmp_conf, "logs")) == []
