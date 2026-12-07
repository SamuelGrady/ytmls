import os
import shutil
import subprocess
import sys
import time
from importlib import metadata
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.main import create_app
from app.updater import CHECK_EVERY_SECONDS, Updater, parse_version

from .conftest import FakeDownloader, FakeLrclib, FakePush, FakeYTM, csrf_from, do_setup

BUNDLED = metadata.version("yt-dlp")
FUTURE = "2099.1.1"


class FakePyPI:
    def __init__(self):
        self.versions = {"yt-dlp": FUTURE, "ytmusicapi": "99.0.0"}
        self.nightly = "2099.1.2.123456.dev0"
        self.fail = False
        self.calls = []

    def __call__(self, url):
        self.calls.append(url)
        if self.fail:
            raise OSError("network down")
        name = url.split("/")[-2]
        releases = {self.versions[name]: [{"yanked": False}]}
        if name == "yt-dlp":
            releases[self.nightly] = [{"yanked": False}]
            releases["2100.1.1.dev0"] = [{"yanked": True}]
        return {"info": {"version": self.versions[name]}, "releases": releases}


class FakePip:
    """Writes a stand-in yt_dlp package where `pip install --user` would put it."""

    def __init__(self):
        self.calls = []
        self.fail = False
        self.also = {}  # extra distributions "pip" upgrades along with yt-dlp

    def __call__(self, args, env):
        self.calls.append(args)
        if self.fail:
            return subprocess.CompletedProcess(args, 1, "", "ERROR: No matching distribution found")
        version = args[-1].split("==")[1]
        import sysconfig
        site = Path(sysconfig.get_paths("posix_user", vars={"userbase": env["PYTHONUSERBASE"]})["purelib"])
        site.mkdir(parents=True, exist_ok=True)
        for old in site.glob("yt_dlp-*.dist-info"):
            shutil.rmtree(old)
        pkg = site / "yt_dlp"
        shutil.rmtree(pkg, ignore_errors=True)
        pkg.mkdir()
        (pkg / "__init__.py").write_text("from .version import __version__\n")
        (pkg / "version.py").write_text(f"__version__ = {version!r}\n")
        for name, ver in {"yt-dlp": version, **self.also}.items():
            info = site / f"{name.replace('-', '_')}-{ver}.dist-info"
            info.mkdir(exist_ok=True)
            (info / "METADATA").write_text(f"Metadata-Version: 2.1\nName: {name}\nVersion: {ver}\n")
        return subprocess.CompletedProcess(args, 0, "Successfully installed", "")


@pytest.fixture(autouse=True)
def restore_yt_dlp():
    """Tests put a fake yt_dlp in front of the real one; take it away afterwards."""
    path, env_path = list(sys.path), os.environ.get("PATH", "")
    yield
    sys.path[:] = path
    os.environ["PATH"] = env_path
    Updater._forget_modules()


@pytest.fixture
def pypi():
    return FakePyPI()


@pytest.fixture
def pip():
    return FakePip()


def make_app(settings, pypi, pip):
    return create_app(settings, ytm_factory=FakeYTM, downloader=FakeDownloader(), start_scheduler=False,
                      push_sender=FakePush(), lyrics_client=FakeLrclib(), pypi_fetch=pypi, run_pip=pip)


@pytest.fixture
def upd_app(settings, pypi, pip):
    return make_app(settings, pypi, pip)


@pytest.fixture
def admin(upd_app):
    c = TestClient(upd_app, base_url="http://testserver")
    assert do_setup(c, upd_app).status_code == 303
    return c


def wait_idle(updater):
    for _ in range(200):
        if not updater.busy:
            return
        time.sleep(0.02)
    raise AssertionError("update check never finished")


def test_versions_sort_like_yt_dlp_releases():
    assert parse_version("2026.12.06") == parse_version("2026.12.6")
    assert parse_version("2026.12.6.232521.dev0") > parse_version("2026.12.06")
    assert parse_version("2026.12.06.1") > parse_version("2026.12.06")
    assert parse_version("2027.01.01") > parse_version("2026.12.6.232521.dev0")


def test_update_now_installs_and_is_used_without_restart(admin, upd_app, pip):
    import yt_dlp
    assert yt_dlp.version.__version__ == BUNDLED
    r = admin.post("/settings/ytdlp/update", data={"csrf_token": csrf_from(admin.get("/settings").text)},
                   follow_redirects=False)
    assert r.headers["location"].endswith("msg=ytdlp_checking#ytdlp")
    wait_idle(upd_app.state.updater)

    # Installed as a user install under the data volume, never touching site-packages.
    assert pip.calls[0][:2] == ["install", "--user"] and pip.calls[0][-1] == f"yt-dlp[default,deno]=={FUTURE}"
    import yt_dlp
    assert yt_dlp.version.__version__ == FUTURE
    assert yt_dlp.__file__.startswith(str(upd_app.state.settings.data_dir / "python"))

    page = admin.get("/settings").text
    assert f"<strong>{FUTURE}</strong>" in page and f"the image has {BUNDLED}" in page
    assert "99.0.0 is out" in page
    assert "Go back to the image" in page
    assert upd_app.state.db.one("SELECT message FROM events WHERE kind = 'update'")["message"] == \
        f"Updated yt-dlp from {BUNDLED} to {FUTURE}"


def test_up_to_date_runs_no_pip(upd_app, pypi, pip):
    pypi.versions["yt-dlp"] = BUNDLED
    assert upd_app.state.updater.check() == "current"
    assert pip.calls == []
    assert upd_app.state.db.get_setting("ytdlp_latest") == BUNDLED


def test_nightly_picks_newest_unyanked_prerelease(upd_app, pip):
    upd_app.state.db.set_setting("ytdlp_nightly", "1")
    assert upd_app.state.updater.check() == "updated"
    assert "--pre" in pip.calls[0] and pip.calls[0][-1].endswith("==2099.1.2.123456.dev0")


def test_restart_survives_and_image_rebuild_cleans_up(upd_app, settings, pypi, pip):
    assert upd_app.state.updater.check() == "updated"
    Updater._forget_modules()
    sys.path.remove(upd_app.state.updater.site_dir)

    # Container restarts: the downloaded copy is put back in front.
    again = make_app(settings, pypi, pip).state.updater
    assert again.current_version() == FUTURE and again.bundled_version() == BUNDLED

    # Image rebuilt with a yt-dlp at least as new: the downloaded copy is removed.
    Updater._forget_modules()
    sys.path.remove(again.site_dir)
    pip(["install", f"yt-dlp=={BUNDLED}"], {"PYTHONUSERBASE": str(again.home)})
    rebuilt = make_app(settings, pypi, pip).state.updater
    assert not again.home.exists()
    assert rebuilt.current_version() == BUNDLED


def test_waits_for_a_running_sync(upd_app, pip):
    updater = upd_app.state.updater
    with upd_app.state.engine.exclusive():
        assert updater.check() == "busy"
    assert pip.calls == [] and updater.due()  # tried again on the next scheduler tick
    assert updater.check() == "updated"


def test_failures_are_shown_and_not_retried_every_minute(admin, upd_app, pypi, pip):
    updater = upd_app.state.updater
    pip.fail = True
    assert updater.check() == "error"
    assert not updater.due()
    assert "No matching distribution" in admin.get("/settings").text
    assert updater.due(now=time.time() + CHECK_EVERY_SECONDS + 1)
    pypi.fail = True
    assert updater.check() == "error"
    assert "reach PyPI: network down" in admin.get("/settings").text


def test_helper_package_updates_ask_for_restart(admin, upd_app, pip):
    pip.also = {"certifi": "2099.1.1"}
    assert upd_app.state.updater.check() == "updated"
    assert "Also updated certifi 2099.1.1" in admin.get("/settings").text


def test_turning_it_off_stops_checks(admin, upd_app):
    csrf = csrf_from(admin.get("/settings").text)
    assert upd_app.state.updater.due()
    admin.post("/settings/ytdlp", data={"csrf_token": csrf}, follow_redirects=False)
    assert not upd_app.state.updater.due()
    admin.post("/settings/ytdlp", data={"csrf_token": csrf, "auto": "1"}, follow_redirects=False)
    assert upd_app.state.updater.due()


def test_scheduler_checks_before_syncing(upd_app, pip):
    sched = upd_app.state.scheduler
    sched._stop.wait = lambda t: None  # skip the start-up delay
    calls = []
    sched.engine.run = lambda trigger: (calls.append(upd_app.state.updater.current_version()), sched._stop.set())
    sched._manual = True
    sched._loop()
    assert calls == [FUTURE]


def test_go_back_to_image_version(admin, upd_app):
    updater = upd_app.state.updater
    assert updater.check() == "updated"
    r = admin.post("/settings/ytdlp/reset", data={"csrf_token": csrf_from(admin.get("/settings").text)},
                   follow_redirects=False)
    assert r.status_code == 303
    import yt_dlp
    assert yt_dlp.version.__version__ == BUNDLED
    assert not updater.home.exists()
    assert not updater.enabled()  # otherwise the next check would reinstall it


def test_settings_need_login_and_csrf(upd_app, admin):
    anon = TestClient(upd_app, base_url="http://testserver")
    assert anon.post("/settings/ytdlp/update", data={"csrf_token": "x"}, follow_redirects=False).status_code in (303, 401, 403)
    assert admin.post("/settings/ytdlp/update", data={"csrf_token": "wrong"}, follow_redirects=False).status_code == 403
