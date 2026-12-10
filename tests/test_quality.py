"""Premium quality: recording each song's stream, the fallback warning, and the opt-in upgrade."""

import shutil

import pytest

from app import sync

from .conftest import FakeDownloader, csrf_from
from .test_sync import enable, music, ready  # noqa: F401  (fixture)

pytestmark = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg is required")

FIRST = ("Artist A", "Album One", "01 - First Song.opus")


def track(app, vid):
    return app.state.db.one("SELECT * FROM tracks WHERE video_id = ?", (vid,))


def premium_on(app):
    app.state.db.set_setting("premium_quality", "1")


def queue(app, authed):
    csrf = csrf_from(authed.get("/settings").text)
    return authed.post("/settings/quality/upgrade", data={"csrf_token": csrf}, follow_redirects=False)


def test_stream_is_recorded_and_shown(ready, authed):
    enable(ready, "MPREb_1")
    ready.state.engine.run("manual")
    t = track(ready, "a1")
    assert t["audio_format"] == "251" and t["audio_desc"] == "251 opus 160kbps"
    page = authed.get("/tracks/a1").text
    assert "Audio: 251 opus 160kbps" in page and "Premium quality" not in page.split("Audio:")[1][:60]


def test_premium_fallback_warns_once(ready, authed):
    premium_on(ready)
    enable(ready, "MPREb_1")
    s = ready.state.engine.run("manual")
    assert s.warnings == [sync.PREMIUM_FALLBACK_WARNING]
    assert sync.PREMIUM_FALLBACK_WARNING in s.detail_lines()  # so it reaches the push notification
    assert "probably not from a Premium account" in authed.get("/settings").text
    enable(ready, "PL1")
    assert ready.state.engine.run("manual").warnings == []  # not repeated every sync


def test_premium_stream_clears_the_warning(ready, authed):
    premium_on(ready)
    ready.state.db.set_setting("premium_fallback", "1")
    FakeDownloader.premium_account = True
    enable(ready, "MPREb_1")
    s = ready.state.engine.run("manual")
    assert s.warnings == [] and track(ready, "a1")["audio_format"] == "774"
    assert ready.state.db.get_setting("premium_fallback") is None
    assert "probably not from a Premium account" not in authed.get("/settings").text


def test_upgrade_button_only_with_premium_on(ready, authed):
    enable(ready, "MPREb_1")
    ready.state.engine.run("manual")
    assert "Upgrade to Premium quality" not in authed.get("/settings").text
    queue(ready, authed)
    assert track(ready, "a1")["upgrade_queued"] == 0
    premium_on(ready)
    assert "Upgrade to Premium quality" in authed.get("/settings").text
    assert queue(ready, authed).headers["location"].startswith("/settings?msg=upgrade_queued")
    assert track(ready, "a1")["upgrade_queued"] == 1


def test_upgrade_replaces_in_place_and_keeps_lyrics(ready, authed):
    enable(ready, "MPREb_1")
    ready.state.engine.run("manual")
    f = music(ready).joinpath(*FIRST)
    lrc = f.with_suffix(".lrc")
    lrc.write_text("[00:00.00]la")
    before = f.read_bytes()
    premium_on(ready)
    FakeDownloader.premium_account = True
    queue(ready, authed)
    FakeDownloader.calls = []
    s = ready.state.engine.run("manual")
    assert s.upgraded == 2 and s.upgrades_pending == 0
    assert FakeDownloader.calls == []  # only the Premium-only fetch was used
    assert [c[1] for c in FakeDownloader.premium_calls] == [("774",)] * 2  # .opus files stay Opus
    assert f.exists() and f.read_bytes() != before and lrc.exists()
    t = track(ready, "a1")
    assert t["audio_format"] == "774" and t["file_path"] == "/".join(FIRST) and t["upgrade_queued"] == 0
    # Already Premium: nothing left to queue, and no request on the next run.
    assert queue(ready, authed).headers["location"].startswith("/settings?msg=upgrade_none")
    FakeDownloader.premium_calls = []
    ready.state.engine.run("manual")
    assert FakeDownloader.premium_calls == []


def test_upgrade_never_downgrades_without_premium(ready, authed, monkeypatch):
    monkeypatch.setattr(sync, "UPGRADE_MAX_UNAVAILABLE", 2)
    FakeDownloader.premium_account = True
    premium_on(ready)
    enable(ready, "MPREb_1")
    ready.state.engine.run("manual")  # a1, a2 in Premium quality
    f = music(ready).joinpath(*FIRST)
    premium_bytes = f.read_bytes()
    enable(ready, "PL1")
    FakeDownloader.premium_account = False
    ready.state.engine.run("manual")  # v9 in standard quality
    assert queue(ready, authed).headers["location"].startswith("/settings?msg=upgrade_queued")
    assert track(ready, "a1")["upgrade_queued"] == 0  # Premium songs aren't even queued
    s = ready.state.engine.run("manual")
    assert s.upgraded == 0
    assert f.read_bytes() == premium_bytes
    assert track(ready, "v9")["audio_format"] == "251"


def test_upgrade_gives_up_when_cookies_are_not_premium(ready, authed, monkeypatch):
    monkeypatch.setattr(sync, "UPGRADE_MAX_UNAVAILABLE", 2)
    enable(ready, "MPREb_1", "PL1")
    ready.state.engine.run("manual")
    premium_on(ready)
    queue(ready, authed)
    assert ready.state.engine.quality_counts()["queued"] == 3
    s = ready.state.engine.run("manual")
    assert len(FakeDownloader.premium_calls) == 2  # stopped instead of asking for every song
    assert s.upgraded == 0 and any("Stopped upgrading" in w for w in s.warnings)
    assert ready.state.engine.quality_counts()["queued"] == 0


def test_upgrades_use_what_is_left_of_the_download_limit(ready, authed):
    enable(ready, "MPREb_1", "PL1")
    ready.state.engine.run("manual")
    premium_on(ready)
    FakeDownloader.premium_account = True
    ready.state.db.set_setting("max_downloads_per_run", "2")
    queue(ready, authed)
    s = ready.state.engine.run("manual")
    assert s.upgraded == 2 and s.upgrades_pending == 1
    assert ready.state.engine.run("manual").upgraded == 1


def test_songs_saved_before_recording_are_measured(ready, authed):
    premium_on(ready)
    FakeDownloader.premium_account = True
    enable(ready, "MPREb_1")
    ready.state.engine.run("manual")  # a1, a2 at 256 kbps
    ready.state.db.execute("UPDATE tracks SET audio_format = NULL, audio_desc = NULL")
    assert ready.state.engine.quality_counts()["unknown"] == 2
    queue(ready, authed)
    s = ready.state.engine.run("manual")
    assert FakeDownloader.premium_calls == [] and s.upgraded == 0
    t = track(ready, "a1")
    assert t["audio_format"] == "774" and "read from the file" in t["audio_desc"]


def test_m4a_files_keep_their_name(ready, authed):
    FakeDownloader.stream = "m4a"
    enable(ready, "MPREb_1")
    ready.state.engine.run("manual")  # 140, AAC 128 kbps
    f = music(ready) / "Artist A" / "Album One" / "01 - First Song.m4a"
    before = f.read_bytes()
    premium_on(ready)
    FakeDownloader.premium_account = True
    queue(ready, authed)
    s = ready.state.engine.run("manual")
    assert s.upgraded == 2
    assert [c[1] for c in FakeDownloader.premium_calls] == [("141",)] * 2
    assert f.exists() and f.read_bytes() != before
    t = track(ready, "a1")
    assert t["file_path"].endswith("01 - First Song.m4a") and t["audio_format"] == "141"


def test_premium_only_in_another_container_is_left_alone(ready, authed, monkeypatch):
    monkeypatch.setattr(sync, "UPGRADE_MAX_UNAVAILABLE", 2)
    FakeDownloader.stream = "m4a"
    enable(ready, "MPREb_1", "PL1")
    ready.state.engine.run("manual")
    f = music(ready) / "Artist A" / "Album One" / "01 - First Song.m4a"
    before = f.read_bytes()
    premium_on(ready)
    FakeDownloader.premium_account = True
    FakeDownloader.premium_offered = ("774",)  # Premium Opus only: would turn the .m4a into .opus
    queue(ready, authed)
    s = ready.state.engine.run("manual")
    assert s.upgraded == 0 and not s.warnings  # Premium cookies: no "give up" warning
    assert len(FakeDownloader.premium_calls) == 3  # didn't stop early
    assert f.read_bytes() == before and not f.with_suffix(".opus").exists()
    assert track(ready, "a1")["file_path"].endswith(".m4a")
    assert ready.state.engine.quality_counts()["queued"] == 0


def test_old_mp3_is_replaced_and_lyrics_move(ready, authed):
    enable(ready, "MPREb_1")
    ready.state.engine.run("manual")
    f = music(ready).joinpath(*FIRST)
    mp3 = f.with_suffix(".mp3")
    import subprocess
    subprocess.run(["ffmpeg", "-nostdin", "-loglevel", "error", "-f", "lavfi", "-i", "sine=frequency=440:duration=1",
                    "-c:a", "libmp3lame", "-b:a", "320k", str(mp3)], check=True)
    f.unlink()
    mp3.with_suffix(".lrc").write_text("[00:00.00]la")
    ready.state.db.execute("UPDATE tracks SET file_path = ?, audio_format = NULL, audio_desc = NULL "
                           "WHERE video_id = 'a1'", ("/".join(FIRST[:2] + ("01 - First Song.mp3",)),))
    premium_on(ready)
    FakeDownloader.premium_account = True
    queue(ready, authed)
    ready.state.engine.run("manual")
    assert f.exists() and not mp3.exists() and f.with_suffix(".lrc").exists()
    t = track(ready, "a1")
    assert t["file_path"] == "/".join(FIRST) and t["audio_format"] == "774"


def test_stop_upgrading(ready, authed):
    enable(ready, "MPREb_1")
    ready.state.engine.run("manual")
    premium_on(ready)
    queue(ready, authed)
    assert "Stop upgrading" in authed.get("/settings").text
    csrf = csrf_from(authed.get("/settings").text)
    authed.post("/settings/quality/cancel", data={"csrf_token": csrf})
    assert ready.state.engine.quality_counts()["queued"] == 0
    ready.state.engine.run("manual")
    assert FakeDownloader.premium_calls == []


def test_library_page_shows_waiting_upgrades(ready, authed):
    enable(ready, "MPREb_1")
    ready.state.engine.run("manual")
    premium_on(ready)
    queue(ready, authed)
    page = authed.get("/").text
    assert "2 songs waiting for the Premium quality upgrade" in page
    assert authed.get("/api/status").json()["pending_upgrades"] == 2
    ready.state.db.set_setting("max_downloads_per_run", "1")
    FakeDownloader.premium_account = True
    s = ready.state.engine.run("manual")
    assert "1 upgraded to Premium quality" in s.headline() and "1 upgrade left for next run" in s.headline()
    assert "1 song waiting for the Premium quality upgrade" in authed.get("/").text
    ready.state.db.set_setting("premium_quality", "0")
    assert "waiting for the Premium quality upgrade" not in authed.get("/").text


def test_uploaded_videos_dont_count_towards_giving_up(ready, authed, monkeypatch):
    monkeypatch.setattr(sync, "UPGRADE_MAX_UNAVAILABLE", 2)
    enable(ready, "MPREb_1", "PL1")
    ready.state.engine.run("manual")
    ready.state.db.execute("UPDATE tracks SET downloaded_at = 0 WHERE video_id = 'v9'")  # checked first
    assert track(ready, "v9")["release_type"] == "none"
    premium_on(ready)
    queue(ready, authed)
    s = ready.state.engine.run("manual")
    assert [c[0] for c in FakeDownloader.premium_calls] == ["v9", "a1", "a2"]
    assert any("2 songs in a row" in w for w in s.warnings)
