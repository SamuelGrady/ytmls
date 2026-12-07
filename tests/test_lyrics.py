import io
import shutil
import time
import urllib.error
from email.message import Message

import pytest

from app import lyrics, media
from app.lyrics import LrclibClient, RateLimited, find_lyrics, normalise, strip_extras

from .conftest import FakeLrclib, FakeYTM, _artist, csrf_from, lrclib_entry
from .test_singles import add_release, set_singles
from .test_sync import enable, music, ready  # noqa: F401 - fixture

needs_ffmpeg = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg is required")


# ---------------------------------------------------------------- matching


def test_strip_extras_and_normalise():
    assert strip_extras("Song (feat. Someone)") == "Song"
    assert strip_extras("Song [Official Music Video]") == "Song"
    assert strip_extras("Song ft. Someone Else") == "Song"
    assert strip_extras("(Intro)") == "(Intro)"
    assert normalise("Beyoncé & Jay-Z") == normalise("beyonce and jay z")
    assert normalise("Don’t Stop") == normalise("Dont Stop")


def test_exact_synced_match_needs_one_request():
    FakeLrclib.entries = [lrclib_entry("Song", "A", "Real Album", 200)]
    found = find_lyrics(FakeLrclib(), "Song", ["A"], "Real Album", 201)
    assert found.kind == "synced" and "[00:00.10]" in found.text
    assert FakeLrclib.calls == [("get", "Song", "A", "Real Album", 201)]


def test_search_finds_synced_when_exact_only_has_plain():
    FakeLrclib.entries = [lrclib_entry("Song", "A", "Real Album", 200, synced=False, id=1),
                          lrclib_entry("Song", "A", "Other Album", 200, id=2)]
    found = find_lyrics(FakeLrclib(), "Song", ["A"], "Real Album", 200)
    assert found.kind == "synced" and found.lrclib_id == 2


def test_search_rejects_wrong_length_and_wrong_artist():
    FakeLrclib.entries = [lrclib_entry("Song", "A", None, 260, id=1),      # remix, much longer
                          lrclib_entry("Song", "Somebody", None, 200, id=2),  # other artist
                          lrclib_entry("Song", "A", None, 200, synced=False, id=3)]
    found = find_lyrics(FakeLrclib(), "Song", ["A"], None, 201)
    assert found.kind == "plain" and found.lrclib_id == 3
    assert find_lyrics(FakeLrclib(), "Song", ["A"], None, 201, allow_plain=False) is None


def test_multi_artist_and_feat_titles():
    # LRCLIB lists the song under its first artist only, with a clean title.
    FakeLrclib.entries = [lrclib_entry("Song", "A", "Album", 100)]
    found = find_lyrics(FakeLrclib(), "Song (feat. B)", ["A", "B"], "Album", 100)
    assert found.kind == "synced"
    assert ("get", "Song (feat. B)", "A, B", "Album", 100) in FakeLrclib.calls
    assert ("search", "Song", "A") in FakeLrclib.calls


def test_instrumental_is_recognised():
    FakeLrclib.entries = [lrclib_entry("Theme", "A", "OST", 90, synced=False, plain=False, instrumental=True)]
    assert find_lyrics(FakeLrclib(), "Theme", ["A"], "OST", 90).kind == "instrumental"


# ---------------------------------------------------------------- HTTP client


class FakeResp(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def test_client_sends_user_agent_and_handles_404():
    seen = []

    def opener(req, timeout):
        seen.append(req)
        if "search" in req.full_url:
            return FakeResp(b'[{"trackName": "x"}]')
        raise urllib.error.HTTPError(req.full_url, 404, "nf", Message(), None)

    sleeps = []
    client = LrclibClient(opener=opener, sleep=sleeps.append, min_interval=1.0)
    assert client.get("Song", "A", "Al bum", 200) is None
    assert client.search("Song", "A") == [{"trackName": "x"}]
    assert seen[0].get_header("User-agent").startswith("YTMLS (")
    assert "album_name=Al+bum" in seen[0].full_url and "duration=200" in seen[0].full_url
    assert sleeps and 0 < sleeps[0] <= 1.0  # the second request waited


def test_client_raises_rate_limited_with_retry_after():
    def opener(req, timeout):
        headers = Message()
        headers["Retry-After"] = "7"
        raise urllib.error.HTTPError(req.full_url, 503, "busy", headers, None)

    with pytest.raises(RateLimited) as exc:
        LrclibClient(opener=opener, min_interval=0).get("Song", "A", None, None)
    assert exc.value.retry_after == 7


# ---------------------------------------------------------------- sync


def turn_on(app, plain=True):
    app.state.db.set_setting("lyrics_enabled", "1")
    app.state.db.set_setting("lyrics_plain", "1" if plain else "0")


def status(app, vid):
    return app.state.db.one("SELECT lyrics_status FROM tracks WHERE video_id = ?", (vid,))["lyrics_status"]


@needs_ffmpeg
def test_off_by_default(ready):
    enable(ready, "MPREb_1")
    ready.state.engine.run("manual")
    assert FakeLrclib.calls == []


@needs_ffmpeg
def test_sync_saves_lrc_and_txt_next_to_songs(ready):
    FakeLrclib.entries = [lrclib_entry("First Song", "Artist A", "Album One", 1),
                          lrclib_entry("Second/Song", "Artist A", "Album One", 1, synced=False)]
    turn_on(ready)
    enable(ready, "MPREb_1")
    s = ready.state.engine.run("manual")
    album = music(ready) / "Artist A" / "Album One"
    assert (album / "01 - First Song.lrc").read_text().startswith("[00:00.10] First Song")
    assert (album / "02 - Second_Song.txt").exists()
    assert not (album / "02 - Second_Song.lrc").exists()
    assert s.lyrics_added == 2 and "lyrics for 2" in s.headline()
    assert status(ready, "a1") == "synced" and status(ready, "a2") == "plain"
    # Nothing is asked again on the next run.
    FakeLrclib.calls = []
    ready.state.engine.run("manual")
    assert FakeLrclib.calls == []


@needs_ffmpeg
def test_plain_can_be_turned_off(ready):
    FakeLrclib.entries = [lrclib_entry("First Song", "Artist A", "Album One", 1, synced=False)]
    turn_on(ready, plain=False)
    enable(ready, "MPREb_1")
    ready.state.engine.run("manual")
    assert not list((music(ready) / "Artist A" / "Album One").glob("*.txt"))
    assert status(ready, "a1") == "missing"


@needs_ffmpeg
def test_loose_single_is_looked_up_with_its_real_album(ready, authed):
    add_release("MPREb_S", "Hit Song", "Single", "Artist C", [("s1", "Hit Song")])
    ready.state.engine.run("manual")
    set_singles(ready, authed, True)
    FakeLrclib.entries = [lrclib_entry("Hit Song", "Artist C", "Hit Song", 1)]
    turn_on(ready)
    enable(ready, "MPREb_S")
    ready.state.engine.run("manual")
    assert (music(ready) / "Artist C" / "Hit Song.lrc").exists()
    assert ("get", "Hit Song", "Artist C", "Hit Song", 1) in FakeLrclib.calls


@needs_ffmpeg
def test_song_without_album_is_looked_up_without_one(ready):
    FakeLrclib.entries = [lrclib_entry("Music Video", "Artist B", None, 1)]
    turn_on(ready)
    enable(ready, "PL1")
    ready.state.engine.run("manual")
    assert ("get", "Music Video", "Artist B", None, 1) in FakeLrclib.calls
    assert status(ready, "v9") == "synced"


@needs_ffmpeg
def test_own_lyrics_file_is_left_alone(ready):
    enable(ready, "MPREb_1")
    ready.state.engine.run("manual")
    mine = music(ready) / "Artist A" / "Album One" / "01 - First Song.lrc"
    mine.write_text("my own")
    FakeLrclib.entries = [lrclib_entry("First Song", "Artist A", "Album One", 1)]
    turn_on(ready)
    ready.state.engine.run("manual")
    assert mine.read_text() == "my own"
    assert status(ready, "a1") == "own"


@needs_ffmpeg
def test_lyrics_move_and_get_deleted_with_the_song(ready, authed):
    add_release("MPREb_S", "Hit Song", "Single", "Artist C", [("s1", "Hit Song")])
    ready.state.engine.run("manual")  # picks the new release up into the library
    FakeLrclib.entries = [lrclib_entry("Hit Song", "Artist C", "Hit Song", 1)]
    turn_on(ready)
    enable(ready, "MPREb_S")
    ready.state.engine.run("manual")
    in_album = music(ready) / "Artist C" / "Hit Song" / "01 - Hit Song.lrc"
    assert in_album.exists()
    set_singles(ready, authed, True)
    assert (music(ready) / "Artist C" / "Hit Song.lrc").exists()
    assert not in_album.exists() and not in_album.parent.exists()
    # Unsync and confirm the deletion: the lyrics go too, and the folder is cleaned up.
    ready.state.db.execute("UPDATE library_items SET sync_enabled = 0 WHERE id = 'MPREb_S'")
    ready.state.engine.run("manual")
    rid = ready.state.db.one("SELECT id FROM removals WHERE decision IS NULL AND ref = 's1'")["id"]
    ready.state.engine.decide_removal(rid, delete=True)
    assert not (music(ready) / "Artist C").exists()


@needs_ffmpeg
def test_missing_is_checked_again_after_30_days(ready):
    turn_on(ready)
    enable(ready, "MPREb_1")
    ready.state.engine.run("manual")
    assert status(ready, "a1") == "missing"
    FakeLrclib.calls = []
    ready.state.engine.run("manual")
    assert FakeLrclib.calls == []
    ready.state.db.execute("UPDATE tracks SET lyrics_checked_at = ?", (time.time() - 31 * 86400,))
    FakeLrclib.entries = [lrclib_entry("First Song", "Artist A", "Album One", 1)]
    ready.state.engine.run("manual")
    assert status(ready, "a1") == "synced"


@needs_ffmpeg
def test_backfill_is_limited_per_run_and_rate_limit_stops_it(ready):
    enable(ready, "MPREb_1", "PL1")
    ready.state.engine.run("manual")
    turn_on(ready)
    ready.state.db.set_setting("max_lyrics_per_run", "1")
    s = ready.state.engine.run("manual")
    assert s.lyrics_pending == 2
    assert ready.state.db.one("SELECT COUNT(*) AS n FROM tracks WHERE lyrics_status IS NULL")["n"] == 2
    ready.state.db.set_setting("max_lyrics_per_run", "300")
    FakeLrclib.calls = []
    FakeLrclib.fail = RateLimited(2)
    s = ready.state.engine.run("manual")
    # One track tried (with one retry after waiting), then it stops for this run.
    assert len(FakeLrclib.calls) == 2 and s.lyrics_pending == 1
    assert not s.errors  # lyrics problems never make the sync itself fail


@needs_ffmpeg
def test_settings_and_track_page(ready, authed):
    enable(ready, "MPREb_1")
    ready.state.engine.run("manual")
    csrf = csrf_from(authed.get("/settings").text)
    r = authed.post("/settings/lyrics", data={"csrf_token": csrf, "enabled": "1", "plain": "1"},
                    follow_redirects=False)
    assert r.headers["location"].startswith("/settings?msg=lyrics_on")
    page = authed.get("/settings").text
    assert "Not looked up yet: 2" in page
    FakeLrclib.entries = [lrclib_entry("First Song", "Artist A", "Album One", 1)]
    r = authed.post("/tracks/a1/lyrics", data={"csrf_token": csrf}, follow_redirects=False)
    assert r.headers["location"] == "/tracks/a1?msg=lyrics_synced"
    page = authed.get("/tracks/a1").text
    assert "Synced lyrics" in page and "First Song line one" in page
    # Looking again when LRCLIB has nothing keeps the file you have.
    FakeLrclib.entries = []
    authed.post("/tracks/a1/lyrics", data={"csrf_token": csrf}, follow_redirects=False)
    assert (music(ready) / "Artist A" / "Album One" / "01 - First Song.lrc").exists()
    assert status(ready, "a1") == "synced"


# ---------------------------------------------------------------- manual search on the track page


@needs_ffmpeg
def test_manual_search_lists_results_and_saves_the_pick(ready, authed):
    enable(ready, "MPREb_1")
    ready.state.engine.run("manual")
    FakeLrclib.entries = [
        lrclib_entry("First Song", "Artist A", "Live", 300, id=10),
        lrclib_entry("First Song", "Artist A", "Album One", 1, synced=False, id=11),
        lrclib_entry("First Song", "Artist A", "Remaster", 2, id=12),
    ]
    page = authed.get("/tracks/a1").text
    assert 'name="track" value="First Song"' in page and 'name="album" value="Album One"' in page
    page = authed.get("/tracks/a1/lyrics/search", params={"track": "First Song", "artist": "Artist A"}).text
    assert ("search", "First Song", "Artist A") in FakeLrclib.calls
    # Results with a matching length come first, synced before plain; the live version is last.
    assert page.index("Remaster") < page.index("Album One</span>") < page.index("Live")
    assert "length matches" in page
    csrf = csrf_from(page)
    r = authed.post("/tracks/a1/lyrics/use", data={"csrf_token": csrf, "lrclib_id": "12", "kind": "synced"},
                    follow_redirects=False)
    assert r.headers["location"].startswith("/tracks/a1?msg=lyrics_chosen_synced")
    lrc = music(ready) / "Artist A" / "Album One" / "01 - First Song.lrc"
    assert lrc.read_text().startswith("[00:00.10]")
    assert status(ready, "a1") == "synced"
    # Switching to plain lyrics replaces the .lrc with a .txt.
    authed.post("/tracks/a1/lyrics/use", data={"csrf_token": csrf, "lrclib_id": "11", "kind": "plain"})
    assert not lrc.exists() and lrc.with_suffix(".txt").exists()
    # Asking for synced lyrics an entry doesn't have is refused.
    page = authed.post("/tracks/a1/lyrics/use", data={"csrf_token": csrf, "lrclib_id": "11", "kind": "synced"}).text
    assert "doesn&#39;t have those lyrics" in page or "doesn't have those lyrics" in page
    assert lrc.with_suffix(".txt").exists()


@needs_ffmpeg
def test_manual_pick_replaces_own_file_and_remove_stops_lookups(ready, authed):
    enable(ready, "MPREb_1")
    ready.state.engine.run("manual")
    own = music(ready) / "Artist A" / "Album One" / "01 - First Song.txt"
    own.write_text("mine")
    FakeLrclib.entries = [lrclib_entry("First Song", "Artist A", "Album One", 1, id=5)]
    csrf = csrf_from(authed.get("/tracks/a1").text)
    authed.post("/tracks/a1/lyrics/use", data={"csrf_token": csrf, "lrclib_id": "5", "kind": "synced"})
    assert not own.exists() and own.with_suffix(".lrc").exists()
    r = authed.post("/tracks/a1/lyrics/remove", data={"csrf_token": csrf}, follow_redirects=False)
    assert r.headers["location"].startswith("/tracks/a1?msg=lyrics_removed")
    assert not own.with_suffix(".lrc").exists() and status(ready, "a1") == "none"
    # Automatic lookups leave a song whose lyrics you removed alone.
    turn_on(ready)
    FakeLrclib.calls = []
    ready.state.engine.run("manual")
    assert not any(c[1] == "First Song" for c in FakeLrclib.calls)


@needs_ffmpeg
def test_manual_search_needs_a_title_and_csrf(ready, authed):
    enable(ready, "MPREb_1")
    ready.state.engine.run("manual")
    page = authed.get("/tracks/a1/lyrics/search", params={"track": " ", "artist": "x"}).text
    assert "Enter a title" in page and FakeLrclib.calls == []
    r = authed.post("/tracks/a1/lyrics/use", data={"csrf_token": "nope", "lrclib_id": "1", "kind": "synced"})
    assert r.status_code == 403
