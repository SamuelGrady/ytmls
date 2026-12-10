"""Fetch audio with yt-dlp and place it, tagged but never re-encoded, in the music folder."""

from __future__ import annotations

import logging
import os
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Protocol

from . import media
from .media import TrackMeta

# yt-dlp format selectors. Without Premium the best stream YouTube Music offers is
# itag 251, Opus at about 130-160 kbps. Premium accounts can also get itag 774
# (Opus, about 256 kbps) and 141 (AAC, 256 kbps); either falls back to the best
# stream when the account doesn't get them.
FORMAT_STANDARD = "bestaudio/best"
FORMAT_PREMIUM = "774/141/bestaudio/best"
# Streams only Premium accounts get. A song stored from one of these is never replaced.
PREMIUM_FORMATS = ("774", "141")
# The Premium streams come from YouTube Music's web client. yt-dlp drops that client's
# streams unless it sees the account is Premium (YouTube waives the PO token then), and
# its check often misses Premium accounts. With Premium quality on, keep them anyway:
# if the account isn't Premium they aren't offered, and a refused one falls back below.
PREMIUM_EXTRACTOR_ARGS = {"youtube": {"formats": ["missing_pot"]}}

log = logging.getLogger("ytmls.downloader")


class PremiumInOtherContainer(Exception):
    """YouTube has a Premium stream for the song, but not one of the formats asked for."""


def format_id(desc: str | None) -> str | None:
    """The yt-dlp format id at the start of a source description ("251 opus 160kbps")."""
    first = (desc or "").split(" ", 1)[0]
    return first.split("-", 1)[0] or None


def is_premium(fmt: str | None) -> bool:
    return fmt in PREMIUM_FORMATS


class Downloader(Protocol):
    def fetch_audio(self, video_id: str, workdir: Path, cookies_file: Path, premium: bool) -> tuple[Path, str]:
        """Download the best audio stream into workdir. Returns (path, description)."""
        ...

    def fetch_premium_audio(self, video_id: str, workdir: Path, cookies_file: Path,
                            formats: tuple[str, ...]) -> tuple[Path, str] | None:
        """Download one of ``formats`` if YouTube offers it. Returns None, downloading
        nothing, when it offers no Premium stream at all, and raises
        PremiumInOtherContainer when it only has a Premium stream not in ``formats``.
        Costs the same requests as a normal download."""
        ...


class YtDlpDownloader:
    @staticmethod
    def _opts(fmt: str, workdir: Path, cookies_file: Path, premium: bool = False) -> dict:
        extra = {"extractor_args": PREMIUM_EXTRACTOR_ARGS} if premium else {}
        return extra | {
            "format": fmt,
            "outtmpl": str(workdir / "%(id)s.%(ext)s"),
            "cookiefile": str(cookies_file),
            "noplaylist": True,
            "quiet": True,
            "no_warnings": True,
            "noprogress": True,
            # Read-only: never report playback to YouTube (no watch history).
            "mark_watched": False,
            "retries": 3,
            "fragment_retries": 3,
            "socket_timeout": 30,
            "cachedir": str(workdir / ".cache"),
            "overwrites": True,
        }

    @staticmethod
    def _result(info: dict, workdir: Path, video_id: str) -> tuple[Path, str]:
        path = Path(info["requested_downloads"][0]["filepath"]) if info.get("requested_downloads") else None
        if path is None or not path.exists():
            candidates = [p for p in workdir.glob(f"{video_id}.*") if p.is_file()]
            if not candidates:
                raise RuntimeError("yt-dlp finished without producing a file")
            path = candidates[0]
        desc = f"{info.get('format_id')} {info.get('acodec')} {round(info.get('abr') or 0)}kbps"
        return path, desc

    def fetch_audio(self, video_id: str, workdir: Path, cookies_file: Path, premium: bool) -> tuple[Path, str]:
        from yt_dlp import YoutubeDL

        from yt_dlp.utils import DownloadError

        url = f"https://music.youtube.com/watch?v={video_id}"
        if premium:
            try:
                with YoutubeDL(self._opts(FORMAT_PREMIUM, workdir, cookies_file, premium=True)) as ydl:
                    info = ydl.extract_info(url, download=True)
                return self._result(info, workdir, video_id)
            except DownloadError as exc:
                if "403" not in str(exc):
                    raise
                # YouTube refused the Premium stream; take the standard one instead.
                log.warning("Premium stream refused for %s, using the standard one: %s", video_id, exc)
                for leftover in workdir.glob(f"{video_id}.*"):
                    leftover.unlink(missing_ok=True)
        with YoutubeDL(self._opts(FORMAT_STANDARD, workdir, cookies_file)) as ydl:
            info = ydl.extract_info(url, download=True)
        return self._result(info, workdir, video_id)

    def fetch_premium_audio(self, video_id: str, workdir: Path, cookies_file: Path,
                            formats: tuple[str, ...]) -> tuple[Path, str] | None:
        from yt_dlp import YoutubeDL

        opts = self._opts("/".join(formats), workdir, cookies_file, premium=True)
        url = f"https://music.youtube.com/watch?v={video_id}"
        with YoutubeDL(opts) as ydl:
            # Read the stream list first, then download from that same answer, so a song
            # without a Premium stream costs one lookup and no download.
            info = ydl.extract_info(url, download=False, process=False)
            offered = {str(f.get("format_id") or "") for f in info.get("formats") or []}
            if not offered.intersection(formats):
                other = sorted(offered.intersection(PREMIUM_FORMATS))
                if other:
                    raise PremiumInOtherContainer(f"Only Premium stream {', '.join(other)} is offered")
                return None
            info = ydl.process_ie_result(info, download=True)
        return self._result(info, workdir, video_id)


def produce_track(
    downloader: Downloader,
    meta: TrackMeta,
    music_dir: Path,
    place: Callable[[str], Path],
    cookies_file: Path,
    *,
    premium: bool,
    tmp_root: Path,
    cover_override: tuple[bytes, str] | None = None,
    only_formats: tuple[str, ...] | None = None,
) -> tuple[Path, str] | None:
    """Download, tag and atomically place one track.

    The audio stream is kept exactly as YouTube sent it. ``place`` maps the file's
    suffix (which depends on the stream that came back) to its path in the music
    folder. Returns (that path, a source description). With ``only_formats``, only
    those streams are accepted, and None is returned, with nothing changed on disk,
    when YouTube doesn't offer any of them.
    """
    with tempfile.TemporaryDirectory(dir=tmp_root, prefix="dl-") as tmp:
        workdir = Path(tmp)
        if only_formats:
            got = downloader.fetch_premium_audio(meta.video_id, workdir, cookies_file, only_formats)
            if got is None:
                return None
            src, desc = got
            if format_id(desc) not in only_formats:
                raise RuntimeError(f"yt-dlp returned stream {desc} instead of a Premium one")
        else:
            src, desc = downloader.fetch_audio(meta.video_id, workdir, cookies_file, premium)
        out = media.remux_audio(src, workdir)
        rel_path = place(out.suffix)
        dest = media.ensure_inside(music_dir, rel_path)
        cover = cover_override
        if cover is None:
            try:
                cover = media.fetch_cover(media.big_cover_url(meta.cover_url))
            except Exception:
                cover = None
        media.write_tags(out, meta, cover)
        dest.parent.mkdir(parents=True, exist_ok=True)
        partial = dest.with_name(dest.name + ".partial")
        # Copy onto the music volume first, then rename, so Jellyfin never sees half a file.
        with open(out, "rb") as fin, open(partial, "wb") as fout:
            while chunk := fin.read(1024 * 1024):
                fout.write(chunk)
        os.replace(partial, dest)
    return rel_path, desc
