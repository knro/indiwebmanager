"""IndiServer unit tests. Mocks only the FIFO writes and process launches at the boundary."""

import os
import threading
from unittest.mock import MagicMock, patch

import pytest

from indiweb.driver import DeviceDriver
from indiweb.indi_server import SECONDARY_PORTS, IndiServer


@pytest.fixture
def fifo_path(tmp_path):
    """Temporary FIFO path for tests."""
    return str(tmp_path / "indi_fifo")


@pytest.fixture
def indi_server(fifo_path):
    """IndiServer instance with temp fifo."""
    return IndiServer(fifo=fifo_path)


@pytest.fixture
def sample_driver():
    """Sample DeviceDriver for tests."""
    return DeviceDriver(
        name="CCD Simulator",
        label="CCD Simulator",
        version="1.0",
        binary="indi_simulator_ccd",
        family="CCDs",
    )


@pytest.fixture
def write_fifo():
    """Records the commands written to indiserver FIFOs."""
    with patch.object(IndiServer, "_write_fifo", return_value=True) as mock:
        yield mock


def written(mock):
    """(fifo, line) pairs written by IndiServer."""
    return [(c.args[0], c.args[1]) for c in mock.call_args_list]


def test_start_driver_builds_fifo_command(write_fifo, indi_server, fifo_path, sample_driver):
    """start_driver writes the start command to the FIFO."""
    indi_server.start_driver(sample_driver)
    assert written(write_fifo) == [(fifo_path, 'start indi_simulator_ccd -n "CCD Simulator"')]
    assert indi_server.get_running_drivers()["CCD Simulator"] == sample_driver


def test_start_driver_adds_skeleton(write_fifo, indi_server, sample_driver):
    """start_driver passes the skeleton file."""
    sample_driver.skeleton = "/usr/share/indi/ccd_sk.xml"
    indi_server.start_driver(sample_driver)
    assert '-s "/usr/share/indi/ccd_sk.xml"' in written(write_fifo)[0][1]


def test_stop_driver_builds_stop_command(write_fifo, indi_server, fifo_path, sample_driver):
    """stop_driver writes the stop command and forgets the driver."""
    indi_server.start_driver(sample_driver)
    write_fifo.reset_mock()
    indi_server.stop_driver(sample_driver)
    assert written(write_fifo) == [(fifo_path, 'stop indi_simulator_ccd -n "CCD Simulator"')]
    assert indi_server.get_running_drivers() == {}


def test_stop_driver_not_running_does_not_raise(write_fifo, indi_server, sample_driver):
    """Stopping a driver that is not running is not an error."""
    indi_server.stop_driver(sample_driver)
    assert indi_server.get_running_drivers() == {}


def test_start_driver_missing_binary_returns_early(write_fifo, indi_server):
    """start_driver returns early when driver has no binary attribute."""
    driver_no_binary = type("DriverNoBinary", (), {"label": "BadDriver"})()
    indi_server.start_driver(driver_no_binary)
    write_fifo.assert_not_called()


def test_start_driver_failed_pre_script_does_not_start(write_fifo, indi_server, sample_driver):
    """A failing pre script aborts the driver start."""
    sample_driver.rule = {"Driver": "CCD Simulator", "PreScript": "/nonexistent/script"}
    indi_server.start_driver(sample_driver)
    write_fifo.assert_not_called()
    assert indi_server.get_running_drivers() == {}


def test_get_running_drivers_after_start(write_fifo, indi_server, sample_driver):
    """get_running_drivers returns drivers added by start_driver."""
    assert indi_server.get_running_drivers() == {}
    indi_server.start_driver(sample_driver)
    drivers = indi_server.get_running_drivers()
    assert "CCD Simulator" in drivers
    assert drivers["CCD Simulator"].label == "CCD Simulator"


def test_is_running_false_when_not_started(indi_server):
    """is_running returns False when server was never started."""
    assert indi_server.is_running() is False


def test_write_fifo_delivers_line(tmp_path):
    """_write_fifo writes one line that the FIFO reader receives."""
    fifo = str(tmp_path / "fifo")
    os.mkfifo(fifo)
    received = []

    def reader():
        with open(fifo) as f:
            received.append(f.readline())

    t = threading.Thread(target=reader)
    t.start()
    assert IndiServer._write_fifo(fifo, 'start indi_simulator_ccd -n "CCD Simulator"', timeout=5)
    t.join(timeout=5)
    assert received == ['start indi_simulator_ccd -n "CCD Simulator"\n']


def test_write_fifo_gives_up_without_reader(tmp_path):
    """_write_fifo does not block forever when no indiserver reads the FIFO."""
    fifo = str(tmp_path / "fifo")
    os.mkfifo(fifo)
    assert IndiServer._write_fifo(fifo, "start x", timeout=0.3) is False


# --- Drivers from other sources run on secondary indiservers ---


class FakeFlatpak:
    available = True
    run_as = None

    def indiserver_command(self, branch, args, shared_dirs):
        return ['flatpak', 'run', f'--branch={branch}', '--command=indiserver',
                *[f'--filesystem={d}' for d in shared_dirs], 'org.kde.kstars', *args]


@pytest.fixture
def launches():
    """Records the indiserver commands launched, without running or killing any indiserver."""
    with patch("indiweb.indi_server.AsyncSystemCommand") as cmd_class, \
            patch.object(IndiServer, "_wait_for_port", return_value=True), \
            patch.object(IndiServer, "_IndiServer__stop_port", return_value=True), \
            patch.object(IndiServer, "is_running", return_value=False):
        cmd_class.return_value = MagicMock()
        yield cmd_class


def running_server(fifo_path, launches, source="system", flatpak=None):
    """An IndiServer whose main indiserver was started (as a mock) from *source*."""
    server = IndiServer(fifo=fifo_path, flatpak=flatpak if flatpak is not None else FakeFlatpak())
    server.start(7624, [], source)
    launches.reset_mock()
    return server


def flatpak_driver(label="ZWO CCD", branch="stable"):
    return DeviceDriver(label, label, "1.0", "indi_asi_ccd", "CCDs", driver_source=f"flatpak-{branch}")


def test_flatpak_driver_starts_secondary_and_bridge(write_fifo, launches, fifo_path):
    """A flatpak driver in a system profile runs on a chained secondary flatpak indiserver."""
    server = running_server(fifo_path, launches)
    server.start_driver(flatpak_driver())

    cmd = launches.call_args.args[0]
    assert "flatpak run --branch=stable --command=indiserver" in cmd
    assert f"-p {SECONDARY_PORTS['flatpak-stable']}" in cmd
    assert f"--filesystem={os.path.dirname(fifo_path)}" in cmd

    secondary_fifo = f"{fifo_path}_flatpak-stable"
    assert written(write_fifo) == [
        (fifo_path, f"start @localhost:{SECONDARY_PORTS['flatpak-stable']}"),
        (secondary_fifo, 'start indi_asi_ccd -n "ZWO CCD"'),
    ]


def test_secondary_started_once_per_source(write_fifo, launches, fifo_path):
    """Drivers of the same source share one secondary indiserver and one bridge."""
    server = running_server(fifo_path, launches)
    server.start_driver(flatpak_driver("ZWO CCD"))
    server.start_driver(flatpak_driver("ZWO EFW"))
    assert launches.call_count == 1
    bridges = [line for _, line in written(write_fifo) if line.startswith("start @localhost")]
    assert len(bridges) == 1


def test_each_flatpak_branch_gets_its_own_secondary(write_fifo, launches, fifo_path):
    """Stable and master drivers in one profile run on their own branches."""
    server = running_server(fifo_path, launches)
    server.start_driver(flatpak_driver("ZWO CCD", "stable"))
    server.start_driver(flatpak_driver("QHY CCD", "master"))
    cmds = [c.args[0] for c in launches.call_args_list]
    assert any("--branch=stable" in c for c in cmds)
    assert any("--branch=master" in c for c in cmds)


def test_flatpak_driver_without_flatpak_is_not_started(write_fifo, launches, fifo_path):
    """Without flatpak, a flatpak driver is not started and nothing is launched."""
    server = IndiServer(fifo=fifo_path)
    server.start(7624, [], "system")
    launches.reset_mock()
    server.start_driver(flatpak_driver())
    launches.assert_not_called()
    write_fifo.assert_not_called()
    assert server.get_running_drivers() == {}


def test_secondary_that_never_listens_is_not_used(write_fifo, launches, fifo_path):
    """When the secondary indiserver does not start, its drivers are skipped."""
    server = running_server(fifo_path, launches)
    with patch.object(IndiServer, "_wait_for_port", return_value=False):
        server.start_driver(flatpak_driver())
    write_fifo.assert_not_called()


def test_remote_driver_always_runs_on_main_server(write_fifo, launches, fifo_path):
    """Remote drivers go to the main indiserver, whatever their source."""
    server = running_server(fifo_path, launches)
    remote = DeviceDriver("cam@host", "cam@host", "1.0", "cam@host", "Remote", driver_source="flatpak-stable")
    server.start_driver(remote)
    launches.assert_not_called()
    assert written(write_fifo) == [(fifo_path, "start cam@host")]


def test_stop_flatpak_driver_goes_to_its_secondary(write_fifo, launches, fifo_path):
    """Stopping a flatpak driver writes to the secondary indiserver it runs on."""
    server = running_server(fifo_path, launches)
    driver = flatpak_driver()
    server.start_driver(driver)
    write_fifo.reset_mock()
    server.stop_driver(driver)
    assert written(write_fifo) == [(f"{fifo_path}_flatpak-stable", 'stop indi_asi_ccd -n "ZWO CCD"')]


def test_flatpak_main_server_uses_system_secondary(write_fifo, launches, fifo_path):
    """In a flatpak profile, system drivers run on a secondary system indiserver."""
    server = IndiServer(fifo=fifo_path, flatpak=FakeFlatpak())
    server.start(7624, [], "flatpak-stable")
    main_cmd = launches.call_args_list[0].args[0]
    assert "--branch=stable" in main_cmd and "-p 7624" in main_cmd

    server.start_driver(DeviceDriver("Joystick", "Joystick", "1.0", "indi_joystick", "Auxiliary"))
    system_cmd = launches.call_args_list[-1].args[0]
    assert system_cmd.startswith("indiserver ")
    assert f"-p {SECONDARY_PORTS['system']}" in system_cmd
    assert (f"{fifo_path}_system", 'start indi_joystick -n "Joystick"') in written(write_fifo)


def test_no_secondary_after_stop(write_fifo, launches, fifo_path):
    """Once the server is stopped, no secondary indiserver is started for a late driver."""
    server = running_server(fifo_path, launches)
    server.stop()
    server.start_driver(flatpak_driver())
    launches.assert_not_called()
    write_fifo.assert_not_called()


def test_drivers_of_a_stopped_start_are_dropped(write_fifo, launches, fifo_path, sample_driver):
    """A driver queued by an earlier start() is not started after stop() or a new start()."""
    server = running_server(fifo_path, launches)  # generation 1
    server.stop()  # generation 2
    server.start_driver(sample_driver, generation=1)
    write_fifo.assert_not_called()
    server.start(7624, [], "system")  # generation 3
    server.start_driver(sample_driver, generation=1)
    write_fifo.assert_not_called()


def test_on_drivers_started_runs_after_last_driver(write_fifo, launches, fifo_path, sample_driver):
    """The callback (auto connect) is scheduled once the drivers have been started."""
    server = IndiServer(fifo=fifo_path)
    with patch("indiweb.indi_server.threading.Timer") as timer:
        callback = MagicMock()
        server.start(7624, [sample_driver], "system", on_drivers_started=callback)
        server.wait_for_drivers_started(5)
    assert write_fifo.called
    timer.assert_called_once_with(3, callback)


@pytest.mark.parametrize("field, value", [
    ("label", 'CCD" -p "/tmp'),
    ("label", "CCD\nstart xterm"),
    ("binary", "indi_simulator_ccd\nstart xterm"),
    ("binary", "$(touch /tmp/marker) x"),
    ("binary", 'Telescope@localhost"\nstart xterm'),
    ("skeleton", 'sk.xml" -p "/tmp'),
])
def test_start_and_stop_reject_fifo_unsafe_fields(write_fifo, indi_server, sample_driver, field, value):
    """A driver whose fields could add or change indiserver FIFO commands is never sent."""
    setattr(sample_driver, field, value)
    indi_server.start_driver(sample_driver)
    indi_server.stop_driver(sample_driver)
    write_fifo.assert_not_called()
    assert indi_server.get_running_drivers() == {}


def test_stop_driver_rejects_unsafe_device_label(write_fifo, indi_server, sample_driver):
    """The device label given to stop_driver is checked as well."""
    indi_server.stop_driver(sample_driver, device_label="CCD\nstart xterm")
    write_fifo.assert_not_called()


def test_remote_driver_with_spaces_is_sent(write_fifo, indi_server, fifo_path):
    """Remote device names may have spaces: they are sent without -n."""
    driver = DeviceDriver("Telescope Simulator@host:7625", "Telescope Simulator@host:7625", "1.0",
                          "Telescope Simulator@host:7625", "Remote")
    indi_server.start_driver(driver)
    assert written(write_fifo) == [(fifo_path, "start Telescope Simulator@host:7625")]
