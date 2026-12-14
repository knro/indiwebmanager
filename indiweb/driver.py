#!/usr/bin/python

import logging
import os
import re
import threading
import xml.etree.ElementTree as ET  # noqa: N817
from typing import AbstractSet, Dict, List, Optional, Set, Tuple

from .flatpak import (
    FLATPAK_BRANCHES,
    FLATPAK_INDI_DIR,
    LAZY_WAIT_SECONDS,
    STARTUP_WAIT_SECONDS,
    Flatpak,
    branch_for_source,
    source_for_branch,
)

# Default INDI data directory
INDI_DATA_DIR = os.environ.get('INDI_DATA_DIR', "/usr/share/indi/")

# Where a driver comes from: the system INDI install or a KStars flatpak branch
SOURCE_SYSTEM = 'system'
SOURCE_FLATPAK_STABLE = 'flatpak-stable'
SOURCE_FLATPAK_MASTER = 'flatpak-master'
DRIVER_SOURCES = (SOURCE_SYSTEM, SOURCE_FLATPAK_STABLE, SOURCE_FLATPAK_MASTER)

# Drivers that always run from the system INDI install, whatever source the
# profile uses, because they need the host's hardware stack.
BUILTIN_SYSTEM_ONLY_DRIVERS = frozenset({"Joystick", "LibCamera"})
SYSTEM_ONLY_DRIVERS_FILE = 'system_only_drivers.conf'

# A profile driver label may carry the source it must run from, e.g. "ZWO CCD [flatpak-stable]"
_SOURCE_TAG_RE = re.compile(r'^(.+?)\s+\[(system|flatpak-stable|flatpak-master)\]$')


def parse_label(label: str) -> Tuple[str, Optional[str]]:
    """
    Splits a driver label into its plain label and its source tag.

    Returns:
        tuple: (label, source), where source is None when the label has no tag.
    """
    match = _SOURCE_TAG_RE.match(label or '')
    if match:
        return match.group(1), match.group(2)
    return label, None


def tagged_label(label: str, source: str) -> str:
    """Returns *label* with a ``[source]`` tag."""
    return f"{label} [{source}]"


def load_system_only_drivers(conf_dir: str) -> Set[str]:
    """
    The labels of the drivers that always run from the system INDI install.

    The built-in list is extended with ``system_only_drivers.conf`` in *conf_dir*:
    one driver label per line, blank lines and lines starting with # are ignored.
    """
    drivers = set(BUILTIN_SYSTEM_ONLY_DRIVERS)
    path = os.path.join(conf_dir, SYSTEM_ONLY_DRIVERS_FILE)
    try:
        with open(path) as fh:
            for line in fh:
                line = line.strip()
                if line and not line.startswith('#'):
                    drivers.add(line)
    except FileNotFoundError:
        pass
    except OSError as e:
        logging.warning("Could not read %s: %s", path, e)
    return drivers


class DeviceDriver:
    """
    Represents an INDI device driver.
    """

    def __init__(self, name, label, version, binary, family, skel=None, mdpd=False, custom=False, rule=None,
                 driver_source=SOURCE_SYSTEM):
        """
        Initializes a DeviceDriver object.

        Args:
            name (str): The name of the driver.
            label (str): The label of the driver.
            version (str): The version of the driver.
            binary (str): The binary path of the driver.
            family (str): The family of the driver.
            skel (str, optional): The skeleton file path. Defaults to None.
            mdpd (bool, optional): Whether it's an MDPD driver. Defaults to False.
            custom (bool, optional): Whether it's a custom driver. Defaults to False.
            rule (dict, optional): Associated rule for the driver. Defaults to None.
            driver_source (str, optional): Where the driver runs from. Defaults to 'system'.
        """
        self.name = name
        self.label = label
        self.skeleton = skel
        self.version = version
        self.binary = binary
        self.family = family
        self.mdpd = mdpd
        self.custom = custom
        self.rule = rule
        self.role = ""
        self.driver_source = driver_source


class DriverCollection:
    """
    A collection of INDI drivers.
    """

    def __init__(self, path=INDI_DATA_DIR, source=SOURCE_SYSTEM, xml_files=None):
        """
        Initializes a DriverCollection and parses its drivers.

        Args:
            path (str, optional): The INDI data directory. Defaults to INDI_DATA_DIR.
            source (str, optional): The driver source of this collection. Defaults to 'system'.
            xml_files (dict, optional): File name -> XML content to parse instead of the
                files in *path*, such as the files read from a flatpak. Skeleton paths
                still point to *path*.
        """
        self.path = path
        self.source = source
        self.version = ''
        self.drivers: List[DeviceDriver] = []
        self.files: List[str] = []
        if xml_files is None:
            self.parse_drivers()
        else:
            self.parse_xml_content(xml_files)

    def parse_drivers(self):
        """
        Parses driver information from XML files in the INDI data directory.

        Handles:
            KeyError: If a required attribute is not found in an XML file.
            ET.ParseError: If there is an error parsing an XML file.
        """
        if not os.path.isdir(self.path):
            logging.warning("INDI data directory %s does not exist" % self.path)
            return

        for fname in os.listdir(self.path):
            # Skip Skeleton files
            if fname.endswith('.xml') and '_sk' not in fname:
                self.files.append(os.path.join(self.path, fname))

        for fname in self.files:
            try:
                self._parse_root(ET.parse(fname).getroot())
            except KeyError as e:
                logging.error("Error in file %s: attribute %s not found" % (fname, e))
            except ET.ParseError as e:
                logging.error("Error in file %s: %s" % (fname, e))

        # Sort all drivers by label
        self.drivers.sort(key=lambda x: x.label)

    def parse_xml_content(self, xml_files):
        """
        Parses driver information from XML content.

        Args:
            xml_files (dict): File name -> XML content.
        """
        for fname, content in xml_files.items():
            try:
                self._parse_root(ET.fromstring(content))
            except KeyError as e:
                logging.error("Error in file %s: attribute %s not found" % (fname, e))
            except ET.ParseError as e:
                logging.error("Error in file %s: %s" % (fname, e))

        self.drivers.sort(key=lambda x: x.label)

    def _parse_root(self, root):
        for group in root.findall('devGroup'):
            family = group.attrib['group']

            for device in group.findall('device'):
                label = device.attrib['label']
                skel = device.attrib.get('skel', None)
                mdpd = device.attrib.get('mdpd', None) == 'true'
                drv = device.find('driver')
                name = drv.attrib['name']
                binary = drv.text
                version = device.findtext('version', '0.0')

                skel_file = os.path.join(self.path, skel) if skel else None
                driver = DeviceDriver(name, label, version, binary, family, skel_file, mdpd, False, None,
                                      driver_source=self.source)
                self.drivers.append(driver)

    def parse_custom_drivers(self, drivers):
        """
        Parses custom driver information.

        Args:
            drivers (list): A list of dictionaries representing custom drivers.
        """
        for custom in drivers:
            driver = DeviceDriver(custom['name'], custom['label'], custom['version'], custom['exec'],
                                  custom['family'], None, False, True, None, driver_source=self.source)
            self.drivers.append(driver)

    def clear_custom_drivers(self):
        """
        Removes custom drivers from the collection.
        """
        self.drivers = list(filter(lambda driver: driver.custom is not True, self.drivers))

    def by_label(self, label) -> Optional[DeviceDriver]:
        """
        Finds a driver by its exact label.

        Args:
            label (str): The label of the driver to find.

        Returns:
            DeviceDriver or None: The found driver or None if not found.
        """
        for driver in self.drivers:
            if driver.label == label:
                return driver
        return None

    def by_name(self, name):
        """
        Finds a driver by its name.

        Args:
            name (str): The name of the driver to find.

        Returns:
            DeviceDriver or None: The found driver or None if not found.
        """
        for driver in self.drivers:
            if (driver.name == name):
                return driver

        return None

    def by_binary(self, binary):
        """
        Finds a driver by its binary path.

        Args:
            binary (str): The binary path of the driver to find.

        Returns:
            DeviceDriver or None: The found driver or None if not found.
        """
        for driver in self.drivers:
            if (driver.binary == binary):
                return driver

        return None

    def get_families(self):
        """
        Gets a dictionary of driver families and their associated driver labels.

        Returns:
            dict: A dictionary where keys are family names and values are lists of driver labels.
        """
        families = {}
        for drv in self.drivers:
            if drv.family in families:
                families[drv.family].append(drv.label)
            else:
                families[drv.family] = [drv.label]
        return families

    def apply_rules(self, rules):
        """
        Applies rules to drivers based on their labels. Rules applied before are cleared.

        Args:
            rules (list): A list of dictionaries representing the rules.
        """
        for driver in self.drivers:
            driver.rule = None

        for rule in rules or []:
            driver_label = rule.get('Driver') if isinstance(rule, dict) else None

            if driver_label:
                driver = self.by_label(driver_label)
                if driver:
                    driver.rule = rule


class DriverCollectionManager:
    """
    The driver collections of every driver source: the system INDI install, and
    the KStars flatpak branches that are installed. Flatpak collections are read
    on first use, or in the background at startup with preload(), and are read
    again when the flatpak version changes.
    """

    def __init__(self, system: DriverCollection, flatpak: Optional[Flatpak] = None):
        """
        Args:
            system (DriverCollection): The system driver collection.
            flatpak (Flatpak, optional): Access to the KStars flatpak. None disables flatpak sources.
        """
        self.system = system
        self.flatpak = flatpak
        self._flatpak_collections: Dict[str, DriverCollection] = {}
        self._locks = {source_for_branch(b): threading.Lock() for b in FLATPAK_BRANCHES}

    def _flatpak_usable(self) -> bool:
        return self.flatpak is not None and self.flatpak.available

    def available_sources(self) -> List[str]:
        """The driver sources that are installed, the system source first."""
        sources = [SOURCE_SYSTEM]
        if self.flatpak is not None and self.flatpak.available:
            installed = self.flatpak.installed_branches()
            sources += [source_for_branch(b) for b in FLATPAK_BRANCHES if b in installed]
        return sources

    def get(self, source: str, wait: float = LAZY_WAIT_SECONDS) -> Optional[DriverCollection]:
        """
        The driver collection of *source*.

        Args:
            source (str): 'system', 'flatpak-stable' or 'flatpak-master'.
            wait (float): Seconds to wait for the flatpak, or for a load already in progress.

        Returns:
            DriverCollection or None: None if the source is unknown, not installed, or
            could not be read. A failed load is not remembered, so the next call tries again.
        """
        if source == SOURCE_SYSTEM:
            return self.system
        branch = branch_for_source(source)
        if branch is None or self.flatpak is None or not self.flatpak.available:
            return None

        installed = self.flatpak.installed_branches().get(branch)
        if installed is None:
            return None
        cached = self._flatpak_collections.get(source)
        if cached is not None and cached.version == installed['version']:
            return cached

        lock = self._locks[source]
        if not lock.acquire(timeout=max(wait, 0.1)):
            logging.warning("The '%s' drivers are still loading", source)
            return cached
        try:
            cached = self._flatpak_collections.get(source)
            if cached is not None and cached.version == installed['version']:
                return cached
            collection = self._load(branch, installed['version'], wait)
            if collection is not None:
                self._flatpak_collections[source] = collection
                return collection
            return cached
        finally:
            lock.release()

    def _load(self, branch: str, version: str, wait: float) -> Optional[DriverCollection]:
        assert self.flatpak is not None
        source = source_for_branch(branch)
        if not self.flatpak.wait_until_ready(branch, wait):
            return None
        files = self.flatpak.read_driver_xml(branch)
        if not files:
            return None
        collection = DriverCollection(FLATPAK_INDI_DIR, source, xml_files=files)
        if not collection.drivers:
            logging.error("No drivers found in the KStars flatpak '%s'", branch)
            return None
        collection.version = version
        logging.info("Loaded %d drivers from %s", len(collection.drivers), source)
        return collection

    def preload(self) -> None:
        """Loads the installed flatpak collections in background threads."""
        for source in self.available_sources():
            if source == SOURCE_SYSTEM:
                continue
            threading.Thread(target=self.get, args=(source, STARTUP_WAIT_SECONDS), daemon=True,
                             name=f"preload-{source}").start()

    def resolve(self, label: str, master_source: str, system_only: AbstractSet[str] = BUILTIN_SYSTEM_ONLY_DRIVERS,
                wait: float = LAZY_WAIT_SECONDS) -> Optional[DeviceDriver]:
        """
        Finds the driver a profile label refers to.

        System-only drivers come from the system collection. A tagged label such as
        "ZWO CCD [flatpak-stable]" comes from the source in its tag. A plain label
        comes from *master_source*, or from the first other installed source that
        has it (system, then flatpak-stable, then flatpak-master).

        Returns:
            DeviceDriver or None: The driver as found in its collection, not a copy.
        """
        base, tag = parse_label(label)
        if base in system_only:
            return self.system.by_label(base)
        if tag is not None:
            collection = self.get(tag, wait)
            return collection.by_label(base) if collection is not None else None
        sources = [master_source] + [s for s in DRIVER_SOURCES if s != master_source]
        for source in sources:
            if source != SOURCE_SYSTEM and not self._flatpak_usable():
                continue
            collection = self.get(source, wait)
            if collection is not None:
                driver = collection.by_label(base)
                if driver is not None:
                    return driver
        return None

    def merged_drivers(self, master_source: str) -> List[dict]:
        """
        The drivers of every installed source, as dictionaries.

        Drivers of *master_source* keep their label. Drivers that only other sources
        have get a ``[source]`` tag in their label, so that a profile can keep them.
        """
        master = self.get(master_source)
        if master is None:
            master, master_source = self.system, SOURCE_SYSTEM
        master_labels = {d.label for d in master.drivers}
        result = [dict(d.__dict__) for d in master.drivers]
        for source in self.available_sources():
            if source == master_source:
                continue
            collection = self.get(source)
            if collection is None:
                continue
            for driver in collection.drivers:
                if driver.label not in master_labels:
                    entry = dict(driver.__dict__)
                    entry['label'] = tagged_label(driver.label, source)
                    result.append(entry)
        result.sort(key=lambda d: d['label'].lower())
        return result
