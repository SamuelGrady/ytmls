import re
from dataclasses import replace

import pytest
from fastapi.testclient import TestClient

from app.config import load_settings
from app.main import create_app
from app.ytm import LibraryEntry

COOKIES = (
    "# Netscape HTTP Cookie File\n"
    ".youtube.com\tTRUE\t/\tTRUE\t1893456000\t__Secure-3PAPISID\tabc123\n"
    "#HttpOnly_.youtube.com\tTRUE\t/\tTRUE\t1893456000\tSID\tsidvalue\n"
    ".google.com\tTRUE\t/\tTRUE\t1893456000\tNID\tignored\n"
)
PASSWORD = "correct horse battery"


class FakeYTM:
    album_data: dict = {}
    playlist_tracks: dict = {}
    albums = [LibraryEntry("MPREb_1", "album", "Album One", "Artist A", "2020", None, None)]
    playlists = [LibraryEntry("PL1", "playlist", "Road Trip", "Me", None, 12, None)]
    fail = False

    def __init__(self, cookie_header: str):
        assert "__Secure-3PAPISID=abc123" in cookie_header
        if FakeYTM.fail:
            raise RuntimeError("401")

    def library_albums(self):
        return list(FakeYTM.albums)

    def library_playlists(self):
        return list(FakeYTM.playlists)

    def album(self, browse_id):
        return FakeYTM.album_data[browse_id]

    def playlist(self, playlist_id):
        return {"tracks": list(FakeYTM.playlist_tracks.get(playlist_id, []))}


def _artist(name):
    return [{"name": name, "id": "UC" + name}]


def default_album_data():
    return {
        "MPREb_1": {
            "title": "Album One", "artists": _artist("Artist A"), "year": "2020",
            "thumbnails": [{"url": "https://lh3.googleusercontent.com/x=w60-h60-l90-rj", "width": 60}],
            "tracks": [
                {"videoId": "a1", "title": "First Song", "artists": _artist("Artist A"), "trackNumber": 1,
                 "isAvailable": True, "duration_seconds": 1},
                {"videoId": "a2", "title": "Second/Song", "artists": _artist("Artist A"), "trackNumber": 2,
                 "isAvailable": True, "duration_seconds": 1},
                {"videoId": None, "title": "Unavailable", "isAvailable": False},
            ],
        },
    }


def default_playlist_tracks():
    return {
        "PL1": [
            {"videoId": "a2", "title": "Second/Song", "artists": _artist("Artist A"),
             "album": {"name": "Album One", "id": "MPREb_1"}, "duration_seconds": 1},
            {"videoId": "v9", "title": "Music Video", "artists": _artist("Artist B"), "album": None,
             "duration_seconds": 1, "thumbnails": [{"url": "https://i.ytimg.com/vi/v9/hq.jpg", "width": 480}]},
        ],
    }


@pytest.fixture(autouse=True)
def reset_fake():
    FakeYTM.albums = [LibraryEntry("MPREb_1", "album", "Album One", "Artist A", "2020", None, None)]
    FakeYTM.playlists = [LibraryEntry("PL1", "playlist", "Road Trip", "Me", None, 12, None)]
    FakeYTM.fail = False
    FakeYTM.album_data = default_album_data()
    FakeYTM.playlist_tracks = default_playlist_tracks()


@pytest.fixture
def settings(tmp_path, monkeypatch):
    monkeypatch.setenv("YTMLS_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("YTMLS_MUSIC_DIR", str(tmp_path / "music"))
    return replace(load_settings(), cookie_secure=False)


class FakeDownloader:
    """Produces a short generated tone instead of contacting YouTube."""

    calls: list = []
    fail_ids: set = set()
    # What YouTube "sends": Opus in WebM (itag 251/774) or AAC in MP4 (itag 140/141).
    stream = "webm"

    # Whether the "account" gets YouTube's Premium streams (774 / 141).
    premium_account = False
    premium_offered = ("774", "141")
    premium_calls: list = []

    def fetch_audio(self, video_id, workdir, cookies_file, premium):
        FakeDownloader.calls.append((video_id, premium, cookies_file.read_text().count("abc123")))
        if video_id in FakeDownloader.fail_ids:
            raise RuntimeError("ERROR: Video unavailable")
        return self._make(video_id, workdir, premium and FakeDownloader.premium_account)

    def fetch_premium_audio(self, video_id, workdir, cookies_file, formats):
        FakeDownloader.premium_calls.append((video_id, formats))
        if video_id in FakeDownloader.fail_ids:
            raise RuntimeError("ERROR: Video unavailable")
        if not FakeDownloader.premium_account:
            return None
        if not set(formats) & set(FakeDownloader.premium_offered):
            from app.downloader import PremiumInOtherContainer
            raise PremiumInOtherContainer("other container")
        return self._make(video_id, workdir, True)

    @staticmethod
    def _make(video_id, workdir, premium):
        import subprocess
        if FakeDownloader.stream == "m4a":
            out, codec = workdir / f"{video_id}.m4a", ["-c:a", "aac", "-b:a", "256k" if premium else "128k"]
            desc = "141 mp4a.40.2 256kbps" if premium else "140 mp4a.40.2 128kbps"
        else:
            out, codec = workdir / f"{video_id}.webm", ["-c:a", "libopus", "-b:a", "256k" if premium else "160k"]
            desc = "774 opus 256kbps" if premium else "251 opus 160kbps"
        subprocess.run(["ffmpeg", "-nostdin", "-loglevel", "error", "-f", "lavfi", "-i",
                        "sine=frequency=440:duration=1", *codec, str(out)], check=True)
        return out, desc


class FakePush:
    sent: list = []
    fail_status: int | None = None

    def __call__(self, subscription_info, data, vapid_private_key, vapid_claims, ttl, timeout):
        import json
        if FakePush.fail_status:
            class Resp:
                status_code = FakePush.fail_status
            err = RuntimeError("push failed")
            err.response = Resp()
            raise err
        FakePush.sent.append({"endpoint": subscription_info["endpoint"], **json.loads(data),
                              "sub": vapid_claims["sub"]})


class FakeLrclib:
    """Stands in for LRCLIB. ``entries`` are what it "has"; ``calls`` records every request."""

    entries: list = []
    calls: list = []
    fail: Exception | None = None

    def _check(self, call):
        FakeLrclib.calls.append(call)
        if FakeLrclib.fail is not None:
            raise FakeLrclib.fail

    def get(self, track, artist, album, duration):
        self._check(("get", track, artist, album, duration))
        for e in FakeLrclib.entries:
            if (e["trackName"] == track and e["artistName"] == artist
                    and (album is None or e.get("albumName") == album)
                    and (not duration or abs(e["duration"] - duration) <= 2)):
                return e
        return None

    def search(self, track, artist, album=None):
        self._check(("search", track, artist) + ((album,) if album else ()))
        return [e for e in FakeLrclib.entries if track.casefold() in e["trackName"].casefold()
                and (not album or e.get("albumName") == album)]

    def get_by_id(self, lrclib_id):
        self._check(("get_by_id", lrclib_id))
        return next((e for e in FakeLrclib.entries if e["id"] == lrclib_id), None)


def lrclib_entry(track, artist, album=None, duration=1, synced=True, plain=True, instrumental=False, id=1):
    return {"id": id, "trackName": track, "artistName": artist, "albumName": album, "duration": duration,
            "instrumental": instrumental,
            "syncedLyrics": f"[00:00.10] {track} line one\n[00:00.60] line two" if synced else None,
            "plainLyrics": f"{track} line one\nline two" if plain else None}


@pytest.fixture(autouse=True)
def reset_lrclib():
    FakeLrclib.entries = []
    FakeLrclib.calls = []
    FakeLrclib.fail = None


@pytest.fixture(autouse=True)
def reset_downloader():
    FakePush.sent = []
    FakePush.fail_status = None
    FakeDownloader.calls = []
    FakeDownloader.fail_ids = set()
    FakeDownloader.stream = "webm"
    FakeDownloader.premium_account = False
    FakeDownloader.premium_offered = ("774", "141")
    FakeDownloader.premium_calls = []


@pytest.fixture
def app(settings, monkeypatch):
    # Covers are fetched from the internet in production; stub it out.
    monkeypatch.setattr("app.media.fetch_cover", lambda url, timeout=20: (b"\xff\xd8\xff\xe0fakejpeg", "image/jpeg"))
    app = create_app(settings, ytm_factory=FakeYTM, downloader=FakeDownloader(), start_scheduler=False,
                     push_sender=FakePush(), lyrics_client=FakeLrclib())
    app.state.engine.sleep = lambda s: None
    return app


@pytest.fixture
def client(app):
    return TestClient(app, base_url="http://testserver")


def pre_token(client, path):
    r = client.get(path)
    return re.search(r'name="pre" value="([^"]+)"', r.text).group(1)


def csrf_from(html):
    return re.search(r'name="csrf_token" value="([^"]+)"', html).group(1)


def do_setup(client, app):
    pre = pre_token(client, "/setup")
    return client.post("/setup", data={
        "pre": pre, "setup_token": app.state.setup_token, "username": "admin",
        "password": PASSWORD, "confirm": PASSWORD,
    }, follow_redirects=False)


@pytest.fixture
def authed(client, app):
    r = do_setup(client, app)
    assert r.status_code == 303
    return client
