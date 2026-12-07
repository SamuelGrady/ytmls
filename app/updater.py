"""Keep yt-dlp current without rebuilding the image.

YouTube changes often and old yt-dlp versions stop working, so YTMLS installs
newer releases itself. The image's own copy in site-packages is read-only (the
container runs as an unprivileged user on a read-only root filesystem), so newer
versions go to a pip "user" install under the data volume, which is put in front
of site-packages on sys.path. yt-dlp is only imported inside each download, so
after an update the old modules are dropped and the next download imports the new
ones: no restart needed.

ytmusicapi is deliberately not updated this way. It rarely breaks on its own, and
its releases change its Python API, which YTMLS's code is written against. YTMLS
only shows when a newer one exists; it arrives with the next image rebuild.
"""

from __future__ import annotations

import importlib
import json
import logging
import os
import shutil
import subprocess
import sys
import sysconfig
import threading
import time
import urllib.request
from collections.abc import Callable
from importlib import metadata
from pathlib import Path
from typing import Any

from .db import Database
from .sync import SyncBusy

log = logging.getLogger(__name__)

PACKAGE = "yt-dlp"
# The deno extra lets pip fetch a newer deno if a yt-dlp release needs one; when
# the image's deno is new enough, pip leaves it alone.
REQUIREMENT = "yt-dlp[default,deno]"
# Modules dropped from memory after an update, so the next download imports the new ones.
RELOADABLE = ("yt_dlp", "yt_dlp_ejs")
RELOADABLE_DISTS = {"yt-dlp", "yt-dlp-ejs"}
CHECK_EVERY_SECONDS = 6 * 3600
PIP_TIMEOUT_SECONDS = 600
PYPI_URL = "https://pypi.org/pypi/{name}/json"

Fetch = Callable[[str], dict[str, Any]]
RunPip = Callable[[list[str], dict[str, str]], subprocess.CompletedProcess]


def parse_version(raw: str | None) -> tuple[int, ...]:
    """'2026.12.06' -> (2026, 12, 6); nightlies like '2026.12.6.232521.dev0' sort after that day's release."""
    parts = []
    for piece in (raw or "").replace("-", ".").split("."):
        digits = "".join(ch for ch in piece if ch.isdigit())
        parts.append(int(digits) if digits else 0)
    while parts and parts[-1] == 0 and len(parts) > 3:
        parts.pop()
    return tuple(parts)


def newer(a: str | None, b: str | None) -> bool:
    return bool(a) and (not b or parse_version(a) > parse_version(b))


def _norm(name: str) -> str:
    return name.lower().replace("_", "-")


def _fetch_json(url: str) -> dict[str, Any]:
    req = urllib.request.Request(url, headers={"Accept": "application/json", "User-Agent": "ytmls-updater"})
    with urllib.request.urlopen(req, timeout=20) as resp:
        return json.load(resp)


def _run_pip(args: list[str], env: dict[str, str]) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, "-m", "pip", *args], env=env, capture_output=True, text=True,
                          timeout=PIP_TIMEOUT_SECONDS)


def dist_versions(path: str) -> dict[str, str]:
    """Distributions installed in one directory: {normalized name: version}."""
    if not os.path.isdir(path):
        return {}
    return {_norm(d.metadata["Name"]): d.version for d in metadata.distributions(path=[path])}


def version_on(paths: list[str], name: str) -> str | None:
    """Version of the first copy of a distribution found on these paths (what an import would load)."""
    for d in metadata.distributions(name=name, path=paths):
        return d.version
    return None


class Updater:
    def __init__(self, db: Database, data_dir: Path, exclusive: Callable[[], Any],
                 fetch: Fetch | None = None, run_pip: RunPip | None = None):
        self.db = db
        self.home = data_dir / "python"
        scheme = f"{os.name}_user"
        paths = sysconfig.get_paths(scheme, vars={"userbase": str(self.home)})
        self.site_dir = paths["purelib"]
        self.bin_dir = paths["scripts"]
        # A context manager that holds the sync lock, so no download is running
        # while files are replaced and modules reloaded. Raises SyncBusy if taken.
        self.exclusive = exclusive
        self.fetch = fetch or _fetch_json
        self.run_pip = run_pip or _run_pip
        self._busy = threading.Lock()

    # ------------------------------------------------------------ state

    def enabled(self) -> bool:
        return self.db.get_setting("ytdlp_auto_update") != "0"

    def nightly(self) -> bool:
        return self.db.get_setting("ytdlp_nightly") == "1"

    @property
    def busy(self) -> bool:
        return self._busy.locked()

    def bundled_version(self, name: str = PACKAGE) -> str | None:
        return version_on([p for p in sys.path if p != self.site_dir], name)

    def current_version(self, name: str = PACKAGE) -> str | None:
        return version_on(sys.path, name)

    def updated_version(self) -> str | None:
        return dist_versions(self.site_dir).get(PACKAGE) if self.site_dir in sys.path else None

    def due(self, now: float | None = None) -> bool:
        if not self.enabled() or self.busy:
            return False
        last = float(self.db.get_setting("ytdlp_checked_at") or 0)
        return (now or time.time()) - last >= CHECK_EVERY_SECONDS

    def status(self) -> dict[str, Any]:
        cfg = self.db.all_settings()
        ytm_latest = cfg.get("ytmusicapi_latest")
        ytm_current = self.current_version("ytmusicapi")
        return {
            "auto": self.enabled(),
            "nightly": self.nightly(),
            "busy": self.busy,
            "current": self.current_version(),
            "bundled": self.bundled_version(),
            "updated": self.updated_version(),
            "latest": cfg.get("ytdlp_latest"),
            "checked_at": float(cfg.get("ytdlp_checked_at") or 0) or None,
            "updated_at": float(cfg.get("ytdlp_updated_at") or 0) or None,
            "error": cfg.get("ytdlp_error"),
            "restart_for": cfg.get("ytdlp_restart_for"),
            "ytmusicapi": ytm_current,
            "ytmusicapi_latest": ytm_latest if newer(ytm_latest, ytm_current) else None,
        }

    # ------------------------------------------------------------ startup

    def activate(self) -> None:
        """At startup: use the updated copy if it's newer than the image's, else drop it.

        Must run before anything imports yt_dlp.
        """
        self.db.set_setting("ytdlp_restart_for", None)
        updated = dist_versions(self.site_dir).get(PACKAGE)
        if not updated:
            return
        bundled = self.bundled_version()
        if newer(updated, bundled):
            self._add_to_path()
            log.info("Using yt-dlp %s from %s (image has %s)", updated, self.site_dir, bundled)
        else:
            # The image was rebuilt with the same or a newer yt-dlp: the copy on the
            # data volume would only shadow newer helper packages, so remove it.
            shutil.rmtree(self.home, ignore_errors=True)
            self.db.log_event("update", f"The image now has yt-dlp {bundled}; removed the downloaded {updated}")

    def _add_to_path(self) -> None:
        if self.site_dir not in sys.path:
            sys.path.insert(0, self.site_dir)
        path = os.environ.get("PATH", "")
        if self.bin_dir not in path.split(os.pathsep):
            os.environ["PATH"] = self.bin_dir + (os.pathsep + path if path else "")
        importlib.invalidate_caches()

    def _remove_from_path(self) -> None:
        while self.site_dir in sys.path:
            sys.path.remove(self.site_dir)
        os.environ["PATH"] = os.pathsep.join(p for p in os.environ.get("PATH", "").split(os.pathsep)
                                             if p != self.bin_dir)
        importlib.invalidate_caches()

    @staticmethod
    def _forget_modules() -> None:
        for name in list(sys.modules):
            if any(name == m or name.startswith(m + ".") for m in RELOADABLE):
                del sys.modules[name]
        importlib.invalidate_caches()

    # ------------------------------------------------------------ checking and installing

    def latest(self, name: str, pre: bool = False) -> str:
        data = self.fetch(PYPI_URL.format(name=name))
        if not pre:
            return data["info"]["version"]
        versions = [v for v, files in data.get("releases", {}).items()
                    if files and not all(f.get("yanked") for f in files)]
        return max(versions, key=parse_version)

    def check(self, install: bool = True) -> str:
        """Look up the newest yt-dlp and install it if it's newer.

        Returns "updated", "current", "busy" (a sync or edit held the lock; try later)
        or "error". Never raises.
        """
        if not self._busy.acquire(blocking=False):
            return "busy"
        try:
            return self._check(install)
        finally:
            self._busy.release()

    def _check(self, install: bool) -> str:
        try:
            latest = self.latest(PACKAGE, pre=self.nightly())
        except Exception as exc:
            log.warning("Could not look up the latest yt-dlp: %s", exc)
            return self._fail(f"Couldn't reach PyPI: {exc}")
        try:
            self.db.set_setting("ytmusicapi_latest", self.latest("ytmusicapi"))
        except Exception:
            log.info("Could not look up the latest ytmusicapi", exc_info=True)
        self.db.set_setting("ytdlp_latest", latest)
        current = self.current_version()
        if not install or not newer(latest, current):
            self.db.set_setting("ytdlp_checked_at", str(time.time()))
            self.db.set_setting("ytdlp_error", None)
            return "current"
        try:
            with self.exclusive():
                return self._install(latest, current)
        except SyncBusy:
            return "busy"

    def _fail(self, error: str) -> str:
        # Recorded as a check so a broken network doesn't mean a retry every minute.
        self.db.set_setting("ytdlp_checked_at", str(time.time()))
        self.db.set_setting("ytdlp_error", error[:500])
        return "error"

    def _install(self, version: str, previous: str | None) -> str:
        before = dist_versions(self.site_dir)
        env = dict(os.environ, PYTHONUSERBASE=str(self.home), PIP_NO_CACHE_DIR="1",
                   PIP_DISABLE_PIP_VERSION_CHECK="1", PIP_NO_INPUT="1")
        args = ["install", "--user", "--upgrade-strategy", "only-if-needed", "--no-warn-script-location",
                "--progress-bar", "off", f"{REQUIREMENT}=={version}"]
        if self.nightly():
            args.insert(1, "--pre")
        try:
            result = self.run_pip(args, env)
        except Exception as exc:
            log.warning("pip failed to run: %s", exc)
            return self._fail(f"pip failed to run: {exc}")
        if result.returncode != 0:
            tail = " ".join((result.stderr or result.stdout or "").strip().splitlines()[-3:])
            log.warning("Installing yt-dlp %s failed: %s", version, result.stderr)
            return self._fail(f"Installing yt-dlp {version} failed: {tail}")
        after = dist_versions(self.site_dir)
        changed = {n for n, v in after.items() if before.get(n) != v}
        self._add_to_path()
        self._forget_modules()
        now = self.current_version()
        if parse_version(now) != parse_version(version):
            return self._fail(f"Installed yt-dlp {version}, but {now} is still the one in use")
        others = sorted(changed - RELOADABLE_DISTS)
        if others:
            # Helper packages already in memory (requests, certifi...) keep their old
            # version until the next restart. yt-dlp works with them meanwhile.
            self.db.set_setting("ytdlp_restart_for", ", ".join(f"{n} {after[n]}" for n in others))
        self.db.set_setting("ytdlp_checked_at", str(time.time()))
        self.db.set_setting("ytdlp_updated_at", str(time.time()))
        self.db.set_setting("ytdlp_error", None)
        self.db.log_event("update", f"Updated yt-dlp from {previous or 'unknown'} to {version}",
                          json.dumps([f"Also updated {n} {after[n]}" for n in others]) if others else None)
        return "updated"

    def check_in_background(self) -> bool:
        """For the Settings button. Returns False if a check is already running."""
        if self.busy:
            return False
        threading.Thread(target=self.check, name="ytmls-ytdlp-update", daemon=True).start()
        return True

    def reset(self) -> None:
        """Go back to the image's yt-dlp. Raises SyncBusy during a sync."""
        if not self._busy.acquire(blocking=False):
            raise SyncBusy()
        try:
            self._reset()
        finally:
            self._busy.release()

    def _reset(self) -> None:
        with self.exclusive():
            previous = self.updated_version()
            self._remove_from_path()
            self._forget_modules()
            shutil.rmtree(self.home, ignore_errors=True)
            self.db.set_setting("ytdlp_updated_at", None)
            self.db.set_setting("ytdlp_restart_for", None)
            self.db.log_event("update", f"Went back to the image's yt-dlp {self.bundled_version()}"
                                        + (f" (removed {previous})" if previous else ""))
