"""Guards the promise that YTMLS never changes the user's YouTube account."""

import re
from pathlib import Path

import pytest

# Every ytmusicapi method that writes to the account.
MUTATING = {
    "rate_song", "rate_playlist", "edit_song_library_status", "edit_playlist", "create_playlist",
    "delete_playlist", "add_playlist_items", "remove_playlist_items", "subscribe_artists",
    "unsubscribe_artists", "add_history_item", "remove_history_items", "upload_song",
    "delete_upload_entity", "subscribe_artist", "remove_search_suggestions",
}

APP_DIR = Path(__file__).resolve().parent.parent / "app"


def test_no_mutating_ytmusicapi_calls():
    offenders = []
    for path in APP_DIR.rglob("*.py"):
        text = path.read_text()
        for name in MUTATING:
            if re.search(rf"\b{name}\b", text):
                offenders.append(f"{path.name}: {name}")
    assert not offenders, offenders


def test_mutating_list_covers_installed_ytmusicapi():
    from ytmusicapi import YTMusic
    suspicious = {
        m for m in dir(YTMusic)
        if re.match(r"(rate|edit|create|delete|add|remove|subscribe|unsubscribe|upload)_", m)
    }
    missing = suspicious - MUTATING
    assert not missing, f"New account-changing methods in ytmusicapi; add them to MUTATING: {missing}"


def test_downloader_never_marks_videos_watched(monkeypatch, tmp_path):
    """yt-dlp can report playback to YouTube; make sure that stays off."""
    captured = {}

    class FakeYDL:
        def __init__(self, opts):
            captured.update(opts)

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def extract_info(self, url, download):
            out = tmp_path / "x.webm"
            out.write_bytes(b"x")
            return {"requested_downloads": [{"filepath": str(out)}], "format_id": "251"}

    import yt_dlp
    monkeypatch.setattr(yt_dlp, "YoutubeDL", FakeYDL)
    from app.downloader import YtDlpDownloader
    YtDlpDownloader().fetch_audio("x", tmp_path, tmp_path / "c.txt", premium=False)
    assert captured["mark_watched"] is False
    assert captured["format"] == "bestaudio/best"
    assert "extractor_args" not in captured
    assert "postprocessors" not in captured  # yt-dlp never re-encodes; the stream is only remuxed
    YtDlpDownloader().fetch_audio("x", tmp_path, tmp_path / "c.txt", premium=True)
    assert captured["format"].startswith("774/141/")
    # yt-dlp would drop YouTube Music's Premium streams when it misses that the account is Premium.
    assert captured["extractor_args"] == {"youtube": {"formats": ["missing_pot"]}}


def test_refused_premium_stream_falls_back_to_standard(monkeypatch, tmp_path):
    from yt_dlp.utils import DownloadError
    seen = []

    class FakeYDL:
        def __init__(self, opts):
            self.opts = opts

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def extract_info(self, url, download):
            seen.append(self.opts["format"])
            if self.opts["format"].startswith("774"):
                raise DownloadError("ERROR: unable to download video data: HTTP Error 403: Forbidden")
            out = tmp_path / "x.webm"
            out.write_bytes(b"x")
            return {"requested_downloads": [{"filepath": str(out)}], "format_id": "251", "acodec": "opus",
                    "abr": 160}

    import yt_dlp
    monkeypatch.setattr(yt_dlp, "YoutubeDL", FakeYDL)
    from app.downloader import YtDlpDownloader
    _, desc = YtDlpDownloader().fetch_audio("x", tmp_path, tmp_path / "c.txt", premium=True)
    assert desc.startswith("251 ") and seen == ["774/141/bestaudio/best", "bestaudio/best"]


def test_premium_only_fetch_downloads_nothing_without_a_premium_stream(monkeypatch, tmp_path):
    """The upgrade asks for the stream list once and only downloads a Premium stream."""
    captured = {"downloads": 0}
    offered = ["251", "140"]

    class FakeYDL:
        def __init__(self, opts):
            captured.update(opts)

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def extract_info(self, url, download, process=True):
            assert download is False and process is False
            return {"formats": [{"format_id": f} for f in offered]}

        def process_ie_result(self, info, download):
            captured["downloads"] += 1
            out = tmp_path / "x.webm"
            out.write_bytes(b"x")
            return {"requested_downloads": [{"filepath": str(out)}], "format_id": "774", "acodec": "opus",
                    "abr": 256}

    import yt_dlp
    monkeypatch.setattr(yt_dlp, "YoutubeDL", FakeYDL)
    from app.downloader import YtDlpDownloader
    d = YtDlpDownloader()
    assert d.fetch_premium_audio("x", tmp_path, tmp_path / "c.txt", ("774", "141")) is None
    assert captured["downloads"] == 0 and captured["mark_watched"] is False
    assert captured["format"] == "774/141"
    assert captured["extractor_args"] == {"youtube": {"formats": ["missing_pot"]}}
    offered.append("774")
    from app.downloader import PremiumInOtherContainer
    with pytest.raises(PremiumInOtherContainer):  # an .m4a asks for 141 only
        d.fetch_premium_audio("x", tmp_path, tmp_path / "c.txt", ("141",))
    assert captured["downloads"] == 0
    _, desc = d.fetch_premium_audio("x", tmp_path, tmp_path / "c.txt", ("774", "141"))
    assert desc == "774 opus 256kbps" and captured["downloads"] == 1
