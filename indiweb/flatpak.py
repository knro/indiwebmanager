"""Access to the INDI drivers shipped inside the KStars flatpak.

Every flatpak command goes through :class:`Flatpak`, which also decides which
user runs it. Flatpak only sees the per-user installs of the user who runs it,
so when the web manager runs as root it switches to the owner of the KStars
flatpak with ``runuser``. That owner is the ``--flatpak-user`` option, or, when
the option is not given, the only user with a per-user install of KStars.
"""

import logging
import os
import platform
import pwd
import shutil
import subprocess
import threading
import time
from typing import Dict, List, Optional

KSTARS_APP_ID = 'org.kde.kstars'
FLATPAK_BRANCHES = ('stable', 'master')
FLATPAK_INDI_DIR = '/app/share/indi'

# At boot the web manager may start before flatpak answers, so the startup
# preload keeps trying much longer than a load requested later on.
STARTUP_WAIT_SECONDS = 180
LAZY_WAIT_SECONDS = 30
PROBE_TIMEOUT_SECONDS = 10
READ_TIMEOUT_SECONDS = 120
INSTALLED_CACHE_SECONDS = 30

# Separators between files in read_driver_xml() output (ASCII RS and US)
_FILE_SEP = '\x1e'
_NAME_SEP = '\x1f'


def source_for_branch(branch: str) -> str:
    """Driver source name of a KStars flatpak branch, e.g. 'flatpak-stable'."""
    return f'flatpak-{branch}'


def branch_for_source(source: Optional[str]) -> Optional[str]:
    """KStars flatpak branch of a driver source, or None if it is not a flatpak source."""
    if source and source.startswith('flatpak-'):
        branch = source[len('flatpak-'):]
        if branch in FLATPAK_BRANCHES:
            return branch
    return None


def find_flatpak_owners(app_id: str = KSTARS_APP_ID) -> List[str]:
    """Names of the users that have a per-user install of *app_id*."""
    owners = []
    seen_homes = set()
    for entry in pwd.getpwall():
        home = entry.pw_dir
        if not home or home in seen_homes or entry.pw_uid == 0:
            continue
        seen_homes.add(home)
        if os.path.isdir(os.path.join(home, '.local', 'share', 'flatpak', 'app', app_id)):
            owners.append(entry.pw_name)
    return owners


class Flatpak:
    """Runs flatpak commands for the KStars flatpak."""

    def __init__(self, user: Optional[str] = None):
        """
        Args:
            user (str, optional): The user that owns the KStars flatpak. Only used
                when the web manager runs as root.
        """
        self.available = platform.system() == 'Linux' and shutil.which('flatpak') is not None
        self.run_as: Optional[str] = None
        self.home = os.path.expanduser('~')
        self._installed: Dict[str, Dict[str, str]] = {}
        self._installed_time = 0.0
        self._installed_lock = threading.Lock()

        if not self.available:
            logging.info("flatpak is not available: only system INDI drivers can be used")
            return

        is_root = os.geteuid() == 0
        if user:
            try:
                entry = pwd.getpwnam(user)
            except KeyError:
                logging.error("--flatpak-user: user '%s' does not exist", user)
                return
            if entry.pw_uid == os.geteuid():
                return
            if not is_root:
                logging.warning("--flatpak-user %s is ignored: only root can run flatpak as another user", user)
                return
            self._switch_to(entry.pw_name, entry.pw_dir)
        elif is_root:
            owners = find_flatpak_owners()
            if len(owners) == 1:
                entry = pwd.getpwnam(owners[0])
                logging.info("Running the KStars flatpak as its owner '%s'", owners[0])
                self._switch_to(entry.pw_name, entry.pw_dir)
            elif len(owners) > 1:
                logging.warning("The KStars flatpak is installed for several users (%s): choose one "
                                "with --flatpak-user. Until then only a system-wide install is used.",
                                ', '.join(owners))

    def _switch_to(self, name: str, home: str) -> None:
        if shutil.which('runuser') is None:
            logging.error("runuser is not available: cannot run the KStars flatpak as '%s'", name)
            return
        self.run_as = name
        self.home = home

    def command(self, *args: str) -> List[str]:
        """The argument list that runs ``flatpak *args`` as the right user."""
        prefix = ['runuser', '-u', self.run_as, '--'] if self.run_as else []
        return prefix + ['flatpak', *args]

    def installed_branches(self) -> Dict[str, Dict[str, str]]:
        """
        The KStars flatpak branches that are installed.

        Returns:
            dict: branch -> {'version': ..., 'origin': ...}. Cached for a short while.
        """
        if not self.available:
            return {}
        with self._installed_lock:
            if time.monotonic() - self._installed_time < INSTALLED_CACHE_SECONDS:
                return dict(self._installed)
            installed: Dict[str, Dict[str, str]] = {}
            try:
                result = subprocess.run(
                    self.command('list', '--app', '--columns=application,branch,version,origin'),
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=PROBE_TIMEOUT_SECONDS)
                for line in result.stdout.decode('utf-8', 'replace').splitlines():
                    cols = line.split('\t')
                    if len(cols) >= 2 and cols[0] == KSTARS_APP_ID and cols[1] in FLATPAK_BRANCHES:
                        installed.setdefault(cols[1], {
                            'version': cols[2] if len(cols) > 2 else '',
                            'origin': cols[3] if len(cols) > 3 else '',
                        })
            except (OSError, subprocess.SubprocessError) as e:
                logging.warning("Could not list the installed flatpaks: %s", e)
            self._installed = installed
            self._installed_time = time.monotonic()
            return dict(installed)

    def wait_until_ready(self, branch: str, max_wait: float) -> bool:
        """
        Wait until 'flatpak run' of the KStars flatpak answers.

        Args:
            branch (str): 'stable' or 'master'.
            max_wait (float): Seconds to keep trying. It is tried at least once.

        Returns:
            bool: True once flatpak answers, False if it never did.
        """
        cmd = self.command('run', f'--branch={branch}', '--command=true', KSTARS_APP_ID)
        start = time.monotonic()
        deadline = start + max(0.0, max_wait)
        attempt = 0
        while True:
            attempt += 1
            try:
                result = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                                        timeout=PROBE_TIMEOUT_SECONDS)
                if result.returncode == 0:
                    return True
                reason = result.stderr.decode('utf-8', 'replace').strip() or f"exit code {result.returncode}"
            except subprocess.TimeoutExpired:
                reason = f"no answer within {PROBE_TIMEOUT_SECONDS} s"
            except OSError as e:
                reason = str(e)
            if attempt == 1:
                logging.warning("KStars flatpak '%s' is not ready (%s); waiting up to %.0f s", branch, reason, max_wait)
            if time.monotonic() + 2 > deadline:
                logging.error("KStars flatpak '%s' did not answer within %.0f s (%s)",
                              branch, time.monotonic() - start, reason)
                return False
            time.sleep(2)

    def read_driver_xml(self, branch: str) -> Dict[str, str]:
        """
        Read every driver XML file of the flatpak, skeleton files excluded, with one 'flatpak run'.

        Args:
            branch (str): 'stable' or 'master'.

        Returns:
            dict: file name -> XML content. Empty if the flatpak could not be read.
        """
        script = (
            f'for f in {FLATPAK_INDI_DIR}/*.xml; do '
            '  case "$f" in *_sk*) continue ;; esac; '
            '  [ -f "$f" ] || continue; '
            '  printf "\\036%s\\037" "${f##*/}"; '
            '  cat "$f"; '
            'done'
        )
        cmd = self.command('run', f'--branch={branch}', '--command=sh', KSTARS_APP_ID, '-c', script)
        try:
            output = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                    timeout=READ_TIMEOUT_SECONDS, check=True).stdout.decode('utf-8', 'replace')
        except (OSError, subprocess.SubprocessError) as e:
            logging.error("Could not read the driver XML files of the KStars flatpak '%s': %s", branch, e)
            return {}

        files = {}
        for chunk in output.split(_FILE_SEP)[1:]:
            name, sep, content = chunk.partition(_NAME_SEP)
            if sep and name and content.strip():
                files[name] = content
        logging.info("Read %d driver XML files from the KStars flatpak '%s'", len(files), branch)
        return files

    def indiserver_command(self, branch: str, args: List[str], shared_dirs: List[str]) -> List[str]:
        """
        The argument list that runs the indiserver of the KStars flatpak.

        Args:
            branch (str): 'stable' or 'master'.
            args (list): indiserver arguments.
            shared_dirs (list): Host directories the sandbox must see, such as the FIFO directory.
        """
        run_args = ['run', f'--branch={branch}', '--command=indiserver']
        run_args += [f'--filesystem={d}' for d in shared_dirs]
        return self.command(*run_args, KSTARS_APP_ID, *args)
