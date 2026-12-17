#!/usr/bin/python
import errno
import logging
import os
import platform
import queue
import re
import shlex
import socket
import threading
import time
from subprocess import call, check_output
from typing import Callable, Dict, Optional

# Local imports
from .async_system_command import AsyncSystemCommand
from .driver import SOURCE_FLATPAK_MASTER, SOURCE_FLATPAK_STABLE, SOURCE_SYSTEM, DeviceDriver
from .flatpak import Flatpak, branch_for_source

INDI_PORT = 7624
INDI_FIFO = '/tmp/indiFIFO'
INDI_LOG = '/tmp/indiserver.log'
try:
    INDI_CONFIG_DIR = os.path.join(os.environ['HOME'], '.indi')
except KeyError:
    INDI_CONFIG_DIR = '/tmp/indi'

# Ports of the secondary indiservers, one for each driver source that a profile
# uses besides its own. The main indiserver reaches them as remote drivers.
SECONDARY_PORTS = {
    SOURCE_SYSTEM: 20001,
    SOURCE_FLATPAK_STABLE: 20002,
    SOURCE_FLATPAK_MASTER: 20003,
}
# How long a secondary indiserver may take to listen (flatpak start-up is slow on a Pi)
SECONDARY_START_TIMEOUT = 30
# How long to wait for indiserver to open its FIFO before giving up on a command
FIFO_WRITE_TIMEOUT = 30

# Characters that must never reach an indiserver FIFO command: control characters,
# such as a newline, would start a second command, and a double quote would end a
# quoted argument and let the rest of the value add options of its own.
_FIFO_UNSAFE = re.compile(r'[\x00-\x1f\x7f"]')


def is_remote_driver_spec(spec) -> bool:
    """
    Whether *spec* is a remote driver, [device]@host[:port], that is safe to send to indiserver.

    A value without '@' is not a remote driver: indiserver would run it as a local executable.
    """
    return isinstance(spec, str) and '@' in spec and not _FIFO_UNSAFE.search(spec)


def _fifo_unsafe_field(driver, label):
    """
    The name of the first driver field that cannot be put in a FIFO command, or None.

    Args:
        driver (DeviceDriver): The driver.
        label (str): The device label that will be sent with -n.
    """
    binary = driver.binary
    if '@' in binary:
        return None if is_remote_driver_spec(binary) else 'binary'
    # A local driver is an executable name: indiserver reads it up to the first space
    if _FIFO_UNSAFE.search(binary) or not binary.strip() or any(c.isspace() for c in binary):
        return 'binary'
    if label is not None and _FIFO_UNSAFE.search(str(label)):
        return 'label'
    if driver.skeleton and _FIFO_UNSAFE.search(str(driver.skeleton)):
        return 'skeleton'
    return None


class _Secondary:
    """A secondary indiserver that runs the drivers of one source."""

    def __init__(self, source, port, fifo):
        self.source = source
        self.port = port
        self.fifo = fifo
        self.cmd: Optional[AsyncSystemCommand] = None
        self.thread: Optional[threading.Thread] = None
        self.ready = False
        self.failed = False
        # Held while waiting for the secondary to listen and chaining it
        self.lock = threading.Lock()


class IndiServer(object):
    """
    Manages the INDI server process and driver interactions.
    """
    def __init__(self, fifo=INDI_FIFO, conf_dir=INDI_CONFIG_DIR, flatpak: Optional[Flatpak] = None):
        """
        Initializes the IndiServer with FIFO and configuration directory paths.

        Args:
            fifo (str, optional): The path to the INDI FIFO file. Defaults to INDI_FIFO.
            conf_dir (str, optional): The path to the INDI configuration directory. Defaults to INDI_CONFIG_DIR.
            flatpak (Flatpak, optional): Access to the KStars flatpak, needed to run flatpak drivers.
        """
        self.__fifo = fifo
        self.__conf_dir = conf_dir
        self.__flatpak = flatpak
        self.__async_cmd = None
        self.__command_thread = None
        self.__running_drivers: Dict[str, DeviceDriver] = {}
        self.__driver_starter_thread: Optional[threading.Thread] = None
        self.__port = INDI_PORT
        self.__driver_source = SOURCE_SYSTEM
        self.__secondaries: Dict[str, _Secondary] = {}
        self.__lock = threading.RLock()
        # Every start() and stop() begins a new generation. Work queued by an
        # earlier generation, such as drivers still being started, is dropped.
        self.__generation = 0
        self.__active = False

    def __driver_starter_worker(self, driver_queue, generation, on_started=None):
        """
        Worker thread to start drivers sequentially from a queue.

        Args:
            driver_queue (queue.Queue): The queue containing drivers to start.
            generation (int): The start() this worker belongs to. It stops when the server is stopped or restarted.
            on_started (callable, optional): Called 3 seconds after the last driver has started.

        Handles:
            queue.Empty: If the queue becomes empty.
            Exception: For any errors during driver startup.
        """
        while not driver_queue.empty():
            if generation != self.__generation:
                logging.info("INDI server was stopped or restarted: not starting the remaining drivers.")
                return
            driver = None
            try:
                driver = driver_queue.get_nowait()
                logging.info(f"Worker thread starting driver: {driver.label}")
                self.start_driver(driver, generation)
                logging.info(f"Worker thread finished starting driver: {driver.label}")
            except queue.Empty:
                # Queue became empty between check and get, just exit
                break
            except Exception as e:
                # One driver error does not stop the others
                logging.error(f"Error starting driver {driver.label if driver else 'unknown'} in worker thread: {e}")
            finally:
                if driver is not None:
                    driver_queue.task_done()
        logging.info("Driver starter worker thread finished.")
        if on_started is not None and generation == self.__generation:
            timer = threading.Timer(3, on_started)
            timer.daemon = True
            timer.start()

    @staticmethod
    def __clear_fifo(fifo):
        """
        Recreates a FIFO and removes the indiserver socket next to it.

        Args:
            fifo (str): The path of the FIFO.
        """
        logging.info("Deleting fifo %s" % fifo)
        for path in (fifo, f"{fifo}_sock"):
            try:
                os.remove(path)
            except FileNotFoundError:
                pass
            except OSError as e:
                logging.warning("Could not remove %s: %s", path, e)
        os.mkfifo(fifo)

    @staticmethod
    def _write_fifo(fifo, line, timeout=FIFO_WRITE_TIMEOUT):
        """
        Writes one command line to an indiserver FIFO.

        Waits up to *timeout* seconds for indiserver to open the FIFO, instead of
        blocking forever when no indiserver reads it.

        Returns:
            bool: True if the command was written.
        """
        logging.info("%s < %s", fifo, line)
        deadline = time.monotonic() + timeout
        while True:
            try:
                fd = os.open(fifo, os.O_WRONLY | os.O_NONBLOCK)
                break
            except OSError as e:
                if e.errno not in (errno.ENXIO, errno.ENOENT) or time.monotonic() >= deadline:
                    logging.error("Could not send '%s' to indiserver: %s", line, e)
                    return False
                time.sleep(0.2)
        try:
            os.write(fd, (line + '\n').encode('utf-8'))
        finally:
            os.close(fd)
        return True

    def __server_command(self, source, port, fifo, log_path):
        """
        Builds the shell command that runs an indiserver from *source*.

        Returns:
            str or None: The command, or None if the source cannot be run.
        """
        args = ['-p', str(port), '-m', '1000', '-v', '-f', fifo]
        if platform.system() != "Darwin":
            args += ['-u', f"{fifo}_sock"]
        if source == SOURCE_SYSTEM:
            argv = ['indiserver'] + args
        else:
            branch = branch_for_source(source)
            if branch is None or self.__flatpak is None or not self.__flatpak.available:
                logging.error("Cannot run indiserver from '%s': flatpak is not available", source)
                return None
            shared = [os.path.dirname(os.path.abspath(fifo))]
            argv = self.__flatpak.indiserver_command(branch, args, shared)
        return '%s > %s 2>&1' % (' '.join(shlex.quote(a) for a in argv), shlex.quote(log_path))

    def __run(self, port):
        """
        Runs the main INDI server process.

        Args:
            port (int): The port number for the INDI server.
        """
        # Store the port for later use
        self.__port = port
        cmd = self.__server_command(self.__driver_source, port, self.__fifo, INDI_LOG)
        if cmd is None:
            return
        logging.info(cmd)
        self.__async_cmd = AsyncSystemCommand(cmd)
        # Run the command asynchronously
        self.__command_thread = threading.Thread(target=self.__async_cmd.run)
        self.__command_thread.start()

    @staticmethod
    def _wait_for_port(port, timeout):
        """Waits until something listens on localhost:*port*. Returns True if it does."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                with socket.create_connection(('127.0.0.1', port), timeout=1):
                    return True
            except OSError:
                time.sleep(0.3)
        return False

    def __fifo_for(self, source, generation=None):
        """
        The FIFO of the indiserver that runs drivers from *source*.

        A secondary indiserver is started, and connected to the main indiserver,
        the first time a driver from a source other than the main one needs it.

        Args:
            source (str): The driver source.
            generation (int, optional): The start() the driver belongs to; None for a single driver.

        Returns:
            str or None: The FIFO path, or None if no indiserver can run the source.
        """
        if source == self.__driver_source:
            return self.__fifo
        with self.__lock:
            if not self.__active or (generation is not None and generation != self.__generation):
                return None
            current = self.__generation
            secondary = self.__secondaries.get(source)
            if secondary is None:
                port = SECONDARY_PORTS.get(source)
                if port is None:
                    logging.error("Unknown driver source '%s'", source)
                    return None
                secondary = _Secondary(source, port, f"{self.__fifo}_{source}")
                self.__secondaries[source] = secondary
                self.__stop_port(port)
                self.__clear_fifo(secondary.fifo)
                cmd = self.__server_command(source, port, secondary.fifo, f"/tmp/indiserver_{source}.log")
                if cmd is None:
                    secondary.failed = True
                else:
                    logging.info("Starting secondary indiserver for '%s' drivers: %s", source, cmd)
                    secondary.cmd = AsyncSystemCommand(cmd)
                    secondary.thread = threading.Thread(target=secondary.cmd.run, daemon=True)
                    secondary.thread.start()

        # Wait for the secondary without holding the server lock, so that stop() is never held up
        with secondary.lock:
            if not secondary.ready and not secondary.failed:
                if not self._wait_for_port(secondary.port, SECONDARY_START_TIMEOUT):
                    logging.error("The secondary indiserver for '%s' drivers did not start, see /tmp/indiserver_%s.log",
                                  source, source)
                    secondary.failed = True
                elif current == self.__generation:
                    secondary.ready = True
                    # Chain the secondary indiserver to the main one
                    self._write_fifo(self.__fifo, f"start @localhost:{secondary.port}")
        if not secondary.ready or current != self.__generation:
            return None
        return secondary.fifo

    def __source_of(self, driver):
        """The source a driver runs from. Remote drivers always run on the main indiserver."""
        if "@" in (getattr(driver, 'binary', None) or ""):
            return self.__driver_source
        return getattr(driver, 'driver_source', None) or SOURCE_SYSTEM

    def __run_rule_script(self, rule, key, title):
        """Runs a rule script. Returns False if it failed."""
        script = rule.get(key)
        if not script:
            return True
        logging.info("Running %s %s" % (title, script))
        try:
            output = check_output(script).decode('utf_8')
        except Exception as error:
            logging.warning("%s failed to execute: %s. Aborting..." % (title, error))
            return False
        logging.info(output)
        return True

    @staticmethod
    def __rule_delay(rule, key, title):
        delay = rule.get(key, 0)
        if delay > 0:
            logging.info("Delaying %s by %d second(s)..." % (title, delay))
            time.sleep(delay)

    def start_driver(self, driver, generation=None):
        """
        Starts an INDI driver on the indiserver of its source.

        Args:
            driver (DeviceDriver): The driver object to start.
            generation (int, optional): The start() the driver belongs to. The driver is not
                started if the server was stopped or restarted since. None for a single driver.

        Handles:
            AttributeError: If the driver object is missing the binary field.
            Exception: If there are issues executing pre or post scripts.
        """
        logging.info("Starting driver: " + driver.label)
        cmd = 'start '
        try:
            cmd += driver.binary
        except (AttributeError, TypeError):
            logging.error("Driver is missing binary field. Is it installed? Please reinstall the driver!")
            return

        unsafe = _fifo_unsafe_field(driver, driver.label)
        if unsafe:
            logging.error("Driver %r was not started: its %s has characters that indiserver cannot take",
                          driver.label, unsafe)
            return

        if driver.skeleton:
            cmd += ' -s "%s"' % driver.skeleton

        # Only add the label if it's not a remote driver (doesn't contain @)
        # If MDPD is enabled, don't add the label as the driver will create multiple devices
        if "@" not in driver.binary and not driver.mdpd:
            cmd += ' -n "%s"' % driver.label

        fifo = self.__fifo_for(self.__source_of(driver), generation)
        if fifo is None:
            logging.error("Driver %s was not started: no indiserver for its source", driver.label)
            return

        rule = driver.rule
        # Check if we have script rule for pre driver startup
        if rule:
            self.__rule_delay(rule, "PreDelay", "driver startup by Pre Delay")
            if not self.__run_rule_script(rule, "PreScript", "Pre Script"):
                return

        if generation is not None and generation != self.__generation:
            return
        if not self._write_fifo(fifo, cmd):
            return

        # Check if we have script rule for post driver startup
        if rule:
            self.__rule_delay(rule, "PostDelay", "post driver startup by Post Delay")
            if not self.__run_rule_script(rule, "PostScript", "Post Script"):
                return

        self.__running_drivers[driver.label] = driver

    def stop_driver(self, driver, device_label=None):
        """
        Stops an INDI driver.

        Args:
            driver (DeviceDriver): The driver object to stop.
            device_label (str, optional): The specific device label to stop if different from driver label. Defaults to None.

        Handles:
            AttributeError: If the driver object is missing the binary field.
            Exception: If there are issues executing pre or post shutdown scripts.
        """
        driver_label = driver.label
        if device_label:
            driver_label = device_label

        rule = driver.rule
        # Check if we have script rule for pre driver shutdown
        if rule:
            if not self.__run_rule_script(rule, "StoppingScript", "Pre Shutdown Script"):
                return
            self.__rule_delay(rule, "StoppingDelay", "driver shutdown by Stopping Delay")

        logging.info("Stopping driver: " + driver_label)
        cmd = 'stop '
        try:
            cmd += driver.binary
        except (AttributeError, TypeError):
            logging.error("Driver is missing binary field. Is it installed? Please reinstall the driver!")
            return

        unsafe = _fifo_unsafe_field(driver, driver_label)
        if unsafe:
            logging.error("Driver %r was not stopped: its %s has characters that indiserver cannot take",
                          driver_label, unsafe)
            return

        # If MDPD is enabled, don't add the label as the driver will create multiple devices
        if "@" not in driver.binary and not driver.mdpd:
            cmd += ' -n "%s"' % driver_label

        source = self.__source_of(driver)
        secondary = self.__secondaries.get(source)
        if source == self.__driver_source:
            self._write_fifo(self.__fifo, cmd)
        elif secondary is not None and secondary.ready:
            self._write_fifo(secondary.fifo, cmd)
        else:
            logging.info("Driver %s is not running on any indiserver", driver_label)

        # Check if we have script rule for post driver shutdown
        if rule:
            self.__rule_delay(rule, "StoppedDelay", "post driver shutdown by Post Delay")
            if not self.__run_rule_script(rule, "StoppedScript", "Post Shutdown Script"):
                return

        self.__running_drivers.pop(driver.label, None)

    def start(self, port=INDI_PORT, drivers=None, driver_source=SOURCE_SYSTEM,
              on_drivers_started: Optional[Callable[[], None]] = None):
        """
        Starts the INDI server and optionally starts a list of drivers.

        The main indiserver runs from *driver_source*. Drivers from other sources run
        on secondary indiservers that are chained to the main one.

        Args:
            port (int, optional): The port to run the INDI server on. Defaults to INDI_PORT.
            drivers (list, optional): A list of DeviceDriver objects to start, in start order. Defaults to [].
            driver_source (str, optional): The source of the main indiserver. Defaults to 'system'.
            on_drivers_started (callable, optional): Called 3 seconds after the last driver has started.
        """
        if self.is_running(port):
            self.stop(port)
        self.__stop_secondaries()

        with self.__lock:
            self.__generation += 1
            generation = self.__generation
            self.__active = True
        self.__driver_source = driver_source or SOURCE_SYSTEM
        self.__clear_fifo(self.__fifo)
        self.__run(port)
        # Reset running drivers list immediately
        self.__running_drivers = {}

        drivers = drivers or []
        if drivers:
            driver_queue: queue.Queue = queue.Queue()
            for driver in drivers:
                driver_queue.put(driver)

            # Start the driver starter worker thread
            starter = threading.Thread(
                target=self.__driver_starter_worker,
                args=(driver_queue, generation, on_drivers_started),
                daemon=True  # Set as daemon so it doesn't block program exit
            )
            logging.info("Starting background thread for driver initialization.")
            self.__driver_starter_thread = starter
            starter.start()
        else:
            logging.info("No drivers specified to start.")

    def wait_for_drivers_started(self, timeout=5):
        """
        Blocks until the driver starter thread has finished or the timeout is reached.

        Args:
            timeout (float): Maximum seconds to wait. Defaults to 5.
        """
        if self.__driver_starter_thread and self.__driver_starter_thread.is_alive():
            self.__driver_starter_thread.join(timeout=timeout)

    @staticmethod
    def __stop_port(port):
        """
        Kills the indiserver listening on *port*.

        Returns:
            bool: False if psutil could not be used to find it.
        """
        try:
            import psutil
            for proc in psutil.process_iter(['name', 'cmdline']):
                if proc.info['name'] != 'indiserver':
                    continue
                try:
                    cmdline = proc.info['cmdline'] or []
                    for i, arg in enumerate(cmdline):
                        if arg == '-p' and i + 1 < len(cmdline) and int(cmdline[i + 1]) == port:
                            logging.info(f"Killing indiserver process {proc.pid} running on port {port}")
                            proc.kill()
                            proc.wait(timeout=5)
                            logging.info(f"indiserver on port {port} terminated successfully")
                            break
                except (psutil.NoSuchProcess, psutil.TimeoutExpired, ValueError):
                    continue
            return True
        except (ImportError, psutil.Error) as e:
            logging.warning(f"Error killing indiserver process: {str(e)}")
            return False

    def __stop_secondaries(self):
        """Stops every secondary indiserver, also ones left by an earlier web manager process."""
        with self.__lock:
            secondaries = list(self.__secondaries.values())
            self.__secondaries = {}
        for secondary in secondaries:
            try:
                if secondary.cmd:
                    secondary.cmd.terminate()
            except Exception as e:
                logging.warning('indi_server: termination of secondary indiserver failed with error ' + str(e))
        for port in SECONDARY_PORTS.values():
            self.__stop_port(port)

    def stop(self, port=None):
        """
        Stops the INDI server process and its secondary indiservers.

        Args:
            port (int, optional): The port of the INDI server to stop. Defaults to the last used port or INDI_PORT.
        """
        # If port is not specified, use the port from the last start command
        if port is None:
            port = self.__port

        with self.__lock:
            self.__generation += 1
            self.__active = False

        # Try to find and kill the indiserver process running on the specified port
        if not self.__stop_port(port):
            # If psutil is not available or there's an error, fall back to the original method
            cmd = ['pkill', '-9', 'indiserver']
            logging.info(' '.join(cmd))
            ret = call(cmd)
            if ret == 0:
                logging.info('indiserver terminated successfully')
            else:
                logging.warning('terminating indiserver failed code ' + str(ret))

        self.__stop_secondaries()

        # Also terminate our async command if it's running
        try:
            if self.__async_cmd:
                self.__async_cmd.terminate()
                self.__command_thread.join()
        except Exception as e:
            logging.warning('indi_server: termination of async command failed with error ' + str(e))

    def is_running(self, port=None):
        """
        Checks if the INDI server is currently running on a specific port.

        Args:
            port (int, optional): The port to check. Defaults to the last used port or INDI_PORT.

        Returns:
            bool: True if the server is running, False otherwise.
        """
        # If port is not specified, use the port from the last start command
        if port is None:
            port = self.__port

        # First check if our async command is running
        if self.__async_cmd and self.__async_cmd.is_running():
            return True

        # If not, check if there's an indiserver process running on the specified port
        try:
            import psutil
            for proc in psutil.process_iter(['name', 'cmdline']):
                if proc.info['name'] == 'indiserver':
                    # Check if this indiserver is running on our port
                    cmdline = proc.info['cmdline'] or []
                    for i, arg in enumerate(cmdline):
                        if arg == '-p' and i + 1 < len(cmdline):
                            if int(cmdline[i + 1]) == port:
                                return True
        except (ImportError, psutil.Error, ValueError, IndexError) as e:
            # If psutil is not available or there's an error, log it
            logging.warning(f"Error checking for indiserver process: {str(e)}")

        return False

    @property
    def port(self):
        """The port of the last started INDI server."""
        return self.__port

    def get_driver_source(self):
        """The driver source of the main indiserver."""
        return self.__driver_source

    def set_prop(self, dev, prop, element, value):
        """
        Sets an INDI property value.

        Args:
            dev (str): The device name.
            prop (str): The property name.
            element (str): The element name.
            value (str): The value to set.
        """
        cmd = ['indi_setprop', '-p', str(self.__port), '%s.%s.%s=%s' % (dev, prop, element, value)]
        call(cmd)

    def get_prop(self, dev, prop, element):
        """
        Gets an INDI property value.

        Args:
            dev (str): The device name.
            prop (str): The property name.
            element (str): The element name.

        Returns:
            str: The value of the property element.

        Handles:
            Exception: If there is an error executing the indi_getprop command.
        """
        cmd = ['indi_getprop', '-p', str(self.__port), '%s.%s.%s' % (dev, prop, element)]
        output = check_output(cmd).decode('utf_8')
        return output.split('=')[1].strip()

    def get_state(self, dev, prop):
        """
        Gets the state of an INDI property.

        Args:
            dev (str): The device name.
            prop (str): The property name.

        Returns:
            str: The state of the property.
        """
        return self.get_prop(dev, prop, '_STATE')

    def auto_connect(self):
        """
        Automatically connects to all available INDI devices.

        Handles:
            Exception: If there is an error executing the indi_getprop command.
        """
        cmd = ['indi_getprop', '-p', str(self.__port), '*.CONNECTION.CONNECT']
        output = ""
        try:
            output = check_output(cmd).decode('utf_8')
        except Exception as e:
            logging.error(e)

        output = output.replace("Off", "On")

        for dev in output.splitlines():
            command = ['indi_setprop', '-p', str(self.__port), dev]
            logging.info(command)
            call(command)

    def get_running_drivers(self) -> Dict[str, DeviceDriver]:
        """
        Gets a dictionary of currently running drivers.

        Returns:
            dict: A dictionary where keys are driver labels and values are DeviceDriver objects.
        """
        drivers = self.__running_drivers
        return drivers
