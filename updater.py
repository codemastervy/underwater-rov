"""Automatic updates from GitHub (used by the dashboard; needs only Python and an internet connection).

The dashboard checks GitHub at start-up and every 30 minutes. When a newer version is there it
shows "UPDATE READY"; UPDATE NOW on the SYSTEM page (only while SAFE) installs it and
opens the app again. Your settings are never touched (motor flips, profiles, camera, autopilot,
mission, arm tune).

VERSION (next to this file) holds the GitHub commit the installed copy came from.
"""
import os
import shutil
import subprocess
import tarfile
import tempfile
import threading
import time
import urllib.request

REPO = "codemastervy/underwater-rov"
BRANCH = "main"
HERE = os.path.dirname(os.path.abspath(__file__))
PREVIOUS = os.path.join(HERE, "previous")      # the version before the last update, for GO BACK
VERSION_FILE = os.path.join(HERE, "VERSION")
CHECK_EVERY = 30 * 60
UA = {"User-Agent": "rov-updater"}


def local_version(folder=None):
    try:
        with open(os.path.join(folder, "VERSION") if folder else VERSION_FILE) as f:
            return f.read().strip()
    except OSError:
        return ""


def latest_version(timeout=10):
    """Newest commit on GitHub (40-character id)."""
    req = urllib.request.Request(f"https://api.github.com/repos/{REPO}/commits/{BRANCH}",
                                 headers={**UA, "Accept": "application/vnd.github.sha"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        sha = r.read().decode().strip()
    if len(sha) != 40:
        raise ValueError("unexpected answer from GitHub")
    return sha


def download(sha, into):
    """Download and unpack that version; returns the folder with the files."""
    req = urllib.request.Request(f"https://codeload.github.com/{REPO}/tar.gz/{sha}", headers=UA)
    path = os.path.join(into, "src.tar.gz")
    with urllib.request.urlopen(req, timeout=60) as r, open(path, "wb") as f:
        shutil.copyfileobj(r, f)
    with tarfile.open(path) as t:
        for m in t.getmembers():
            if (m.name.startswith("/") or ".." in m.name.split("/")
                    or not (m.isfile() or m.isdir())):     # no links, devices or pipes
                raise ValueError(f"unsafe file in download: {m.name}")
        try:
            t.extractall(into, filter="data")    # Python 3.12+ (and patched 3.11): strict extraction
        except TypeError:
            t.extractall(into)
    dirs = [d for d in os.listdir(into) if os.path.isdir(os.path.join(into, d))]
    if len(dirs) != 1 or not os.path.isfile(os.path.join(into, dirs[0], "rov.py")):
        raise ValueError("download doesn't look like the ROV program")
    return os.path.join(into, dirs[0])


def copy_program(src, dest):
    """Copy the program over the installed one (your settings are not among these files)."""
    for name in os.listdir(src):
        if name.endswith((".py", ".sh")) or name == "README.md":
            shutil.copy2(os.path.join(src, name), os.path.join(dest, name))
    shutil.rmtree(os.path.join(dest, "dashboard"), ignore_errors=True)
    shutil.copytree(os.path.join(src, "dashboard"), os.path.join(dest, "dashboard"))


def check_program(src):
    """Refuse a version that can't even start: at the pool nobody can repair it."""
    for folder, _, files in os.walk(src):
        for name in files:
            if name.endswith(".py"):
                path = os.path.join(folder, name)
                with open(path, "rb") as f:
                    try:
                        compile(f.read(), path, "exec")
                    except (SyntaxError, ValueError) as ex:
                        raise ValueError(f"the new version has an error in {name}, kept this one") from ex


def save_previous():
    """Keep the program as it is now (not the settings)."""
    new = PREVIOUS + ".new"
    shutil.rmtree(new, ignore_errors=True)
    os.makedirs(new)
    for name in os.listdir(HERE):
        path = os.path.join(HERE, name)
        if name.endswith((".py", ".sh")) or name in ("README.md", "VERSION"):
            shutil.copy2(path, os.path.join(new, name))
        elif name in ("dashboard", "rov_mega") and os.path.isdir(path):
            shutil.copytree(path, os.path.join(new, name), ignore=shutil.ignore_patterns("__pycache__"))
    shutil.rmtree(PREVIOUS, ignore_errors=True)
    os.rename(new, PREVIOUS)


class Updater:
    """Background checker/installer. Read .state / .text from the GUI; call check() / install()."""

    def __init__(self, on_done=None):
        self.current = local_version()
        self.latest = ""
        self.state = "idle"        # idle, checking, ready, current, offline, installing, done, failed
        self.text = "Not checked yet"
        self.next_check = 0.0
        self.busy = False
        self.notes = []            # extra things to tell the user after an update
        self.on_done = on_done

    @property
    def ready(self):
        return self.state == "ready"

    @property
    def can_go_back(self):
        return not self.busy and self.state != "done" and os.path.isfile(os.path.join(PREVIOUS, "rov.py")) \
            and local_version(PREVIOUS) != self.current

    def go_back(self):
        """Put the version from before the last update back. Your settings stay."""
        if not self.can_go_back:
            return
        try:
            copy_program(PREVIOUS, HERE)
            self.current = local_version(PREVIOUS)
            with open(VERSION_FILE, "w") as f:
                f.write(self.current + "\n")
            self.state, self.text = "done", "Back to the version before. Restarting…"
        except OSError as ex:
            self.state, self.text = "failed", f"Couldn't go back: {ex}"[:90]

    def short(self, sha):
        return sha[:7] if sha else "unknown"

    def tick(self):
        """Call often; starts a check every CHECK_EVERY seconds (in a thread)."""
        if not self.busy and time.monotonic() >= self.next_check and self.state not in ("done", "installing"):
            self.check()

    def check(self):
        if self.busy:
            return
        if os.path.exists(os.path.join(HERE, ".git")):      # never overwrite somebody's work
            self.next_check = float("inf")
            self.state, self.text = "current", "This is a git folder: update it with git pull"
            return
        self.busy = True
        self.next_check = time.monotonic() + CHECK_EVERY
        if self.state != "ready":
            self.state, self.text = "checking", "Checking GitHub for updates…"
        threading.Thread(target=self._check, daemon=True).start()

    def _check(self):
        try:
            self.latest = latest_version()
            if self.latest == self.current:
                self.state, self.text = "current", f"Up to date (version {self.short(self.current)})"
            else:
                self.state, self.text = "ready", (f"UPDATE READY: {self.short(self.current)} → "
                                                  f"{self.short(self.latest)}. Tap UPDATE NOW (while SAFE)")
        except Exception:
            self.next_check = time.monotonic() + 5 * 60     # no internet (at the pool): try again in 5 min
            if self.state != "ready":
                self.state, self.text = "offline", "Can't reach GitHub (no internet?) - will try again"
        finally:
            self.busy = False

    def install(self):
        if self.busy or not self.latest:
            return
        self.busy = True
        self.state, self.text = "installing", "Downloading the update…"
        threading.Thread(target=self._install, daemon=True).start()

    def _install(self):
        tmp = tempfile.mkdtemp(prefix="rov-update-")
        try:
            src = download(self.latest, tmp)
            check_program(src)
            save_previous()
            self.text = "Installing the update…"
            self.notes = install_files(src, HERE)
            with open(VERSION_FILE, "w") as f:
                f.write(self.latest + "\n")
            self.current = self.latest
            self.state, self.text = "done", "Updated! Restarting… " + " · ".join(self.notes)
            if self.on_done:
                self.on_done()
        except Exception as ex:
            self.state, self.text = "failed", f"Update failed: {ex}"[:90]
            self.next_check = time.monotonic() + 5 * 60
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
            self.busy = False


def install_files(src, dest):
    """Raspberry Pi: run the new install.sh (packages, autostart). If sudo needs a password,
    just copy the program files (/opt/rov belongs to the pi user). Returns notes for the user."""
    user = os.environ.get("USER") or "pi"
    try:
        r = subprocess.run(["sudo", "-n", "env", f"ROV_USER={user}", "ROV_FROM_UPDATE=1", "bash",
                            os.path.join(src, "install.sh")], capture_output=True, text=True, timeout=900)
        ok = r.returncode == 0
    except (OSError, subprocess.SubprocessError):
        ok = False
    if not ok:
        copy_program(src, dest)
        return ["copied the program only (the installer couldn't run, packages not checked)"]
    if os.path.realpath(dest) != "/opt/rov":         # install.sh only updates /opt/rov
        copy_program(src, dest)
    return []
