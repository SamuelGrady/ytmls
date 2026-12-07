"""Lyrics from LRCLIB (https://lrclib.net), saved next to each song where Jellyfin finds them.

Jellyfin (10.9 and later) reads a lyrics file that sits next to the audio file and
has the same name: ``01 - Song.lrc`` for synced lyrics (timestamped lines that
scroll with the song) and ``01 - Song.txt`` for plain text. Sidecar files work for
every format YTMLS writes, while lyrics embedded in .opus tags are not read
reliably, so YTMLS only writes sidecars.

YTMLS knows more about each song than Jellyfin does: the real album even when the
song is filed loose (singles, incomplete albums), every artist on their own, and the
exact length YouTube Music reports. The lookup uses all of that, and prefers synced
lyrics over plain ones.

LRCLIB is a free community service. YTMLS identifies itself with a User-Agent,
spaces its requests out, and backs off when the service asks it to.
"""

from __future__ import annotations

import json
import logging
import re
import time
import unicodedata
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlencode

log = logging.getLogger("ytmls.lyrics")

API = "https://lrclib.net/api"
USER_AGENT = "YTMLS (https://github.com/SamuelGrady/ytmls)"
MAX_RESPONSE_BYTES = 4 * 1024 * 1024
# LRCLIB's own /api/get accepts a length within 2 seconds. Search results get a
# little more room, since YouTube and other sources round lengths differently.
DURATION_TOLERANCE = 3
MAX_RETRY_AFTER = 60

SYNCED, PLAIN, INSTRUMENTAL = "synced", "plain", "instrumental"


class LyricsUnavailable(Exception):
    """LRCLIB couldn't be reached or answered with an error. Try again later."""


class RateLimited(LyricsUnavailable):
    def __init__(self, retry_after: float):
        super().__init__(f"LRCLIB asked us to slow down (retry after {retry_after:g}s)")
        self.retry_after = retry_after


@dataclass
class Lyrics:
    kind: str           # synced | plain | instrumental
    text: str           # LRC text for synced, plain text for plain, "" for instrumental
    lrclib_id: int | None = None


class LrclibClient:
    """A small, polite client for LRCLIB's read-only API."""

    def __init__(self, opener: Callable[..., Any] | None = None, min_interval: float = 1.0,
                 sleep: Callable[[float], None] = time.sleep, clock: Callable[[], float] = time.monotonic,
                 timeout: float = 20):
        self._open = opener or urllib.request.urlopen
        self.min_interval = min_interval
        self.sleep = sleep
        self.clock = clock
        self.timeout = timeout
        self._last = 0.0

    def _call(self, path: str, params: dict[str, Any]) -> Any:
        wait = self._last + self.min_interval - self.clock()
        if wait > 0:
            self.sleep(wait)
        url = f"{API}{path}?{urlencode({k: v for k, v in params.items() if v not in (None, '')})}"
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/json"})
        try:
            with self._open(req, timeout=self.timeout) as resp:
                body = resp.read(MAX_RESPONSE_BYTES + 1)
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                return None
            if exc.code in (429, 503):
                try:
                    retry = float(exc.headers.get("Retry-After") or 5)
                except (TypeError, ValueError):
                    retry = 5.0
                raise RateLimited(min(MAX_RETRY_AFTER, max(1.0, retry))) from exc
            raise LyricsUnavailable(f"LRCLIB answered {exc.code}") from exc
        except (urllib.error.URLError, OSError) as exc:
            raise LyricsUnavailable(f"Could not reach LRCLIB: {getattr(exc, 'reason', exc)}") from exc
        finally:
            self._last = self.clock()
        if len(body) > MAX_RESPONSE_BYTES:
            raise LyricsUnavailable("LRCLIB sent an unexpectedly large answer")
        try:
            return json.loads(body)
        except ValueError as exc:
            raise LyricsUnavailable("LRCLIB sent something that isn't JSON") from exc

    def get(self, track: str, artist: str, album: str | None, duration: int | None) -> dict | None:
        """Exact lookup by title, artist, album and length (LRCLIB matches length within 2 s)."""
        data = self._call("/get", {"track_name": track, "artist_name": artist, "album_name": album,
                                   "duration": int(duration) if duration else None})
        return data if isinstance(data, dict) else None

    def search(self, track: str, artist: str, album: str | None = None) -> list[dict]:
        data = self._call("/search", {"track_name": track, "artist_name": artist, "album_name": album})
        return [d for d in data if isinstance(d, dict)] if isinstance(data, list) else []

    def get_by_id(self, lrclib_id: int) -> dict | None:
        data = self._call(f"/get/{int(lrclib_id)}", {})
        return data if isinstance(data, dict) else None


# ---------------------------------------------------------------- matching

_EXTRAS = re.compile(
    r"\s*[\(\[]\s*(?:feat\.?|ft\.?|featuring|with|official|lyrics?|audio|visuali[sz]er|music video|video|"
    r"mv|hd|hq|explicit|clean)\b[^\)\]]*[\)\]]",
    re.IGNORECASE,
)
_TRAILING_FEAT = re.compile(r"\s+(?:feat\.?|ft\.?|featuring)\s.+$", re.IGNORECASE)


def strip_extras(title: str) -> str:
    """Drop "(feat. X)", "(Official Video)" and similar from a YouTube title."""
    cleaned = _TRAILING_FEAT.sub("", _EXTRAS.sub("", title or "")).strip(" -")
    return cleaned or (title or "")


def normalise(text: str | None) -> str:
    text = unicodedata.normalize("NFKD", text or "")
    text = "".join(c for c in text if not unicodedata.combining(c)).casefold()
    text = text.replace("&", " and ").replace("’", "'")
    text = re.sub(r"[^\w']+", " ", text).replace("'", "")
    return re.sub(r"\s+", " ", text).strip()


def _kind(c: dict) -> str | None:
    if (c.get("syncedLyrics") or "").strip():
        return SYNCED
    if (c.get("plainLyrics") or "").strip():
        return PLAIN
    if c.get("instrumental"):
        return INSTRUMENTAL
    return None


def score(c: dict, titles: list[str], artists: list[str], album: str | None, duration: int | None,
          trusted: bool = False) -> float | None:
    """How well an LRCLIB entry fits this song; None when it's the wrong song.

    ``trusted`` entries came from LRCLIB's exact lookup, which already checked the
    title, artist and length, so only the kind of lyrics counts.
    """
    kind = _kind(c)
    if kind is None:
        return None
    s = {SYNCED: 100.0, INSTRUMENTAL: 60.0, PLAIN: 10.0}[kind]
    cand_len = c.get("duration")
    if duration and cand_len:
        diff = abs(float(cand_len) - float(duration))
        if diff > DURATION_TOLERANCE:
            return None
        s += (DURATION_TOLERANCE - diff) * 5
    elif not trusted:
        s -= 15  # an unknown length is a weaker match
    if not trusted:
        if normalise(c.get("trackName")) not in {normalise(t) for t in titles}:
            return None
        cand_artist = f" {normalise(c.get('artistName'))} "
        if not any(f" {normalise(a)} " in cand_artist for a in artists if normalise(a)):
            return None
    if album and normalise(c.get("albumName")) == normalise(album):
        s += 20
    if trusted:
        s += 30
    return s


def find_lyrics(client: LrclibClient, title: str, artists: list[str], album: str | None,
                duration: int | None, allow_plain: bool = True) -> Lyrics | None:
    """Look a song up on LRCLIB. Synced lyrics win over plain ones.

    1. LRCLIB's exact lookup with the real album and length. Often that's all it takes.
    2. Otherwise a search by title and first artist (and again with "(feat. X)" and
       similar removed from the title), keeping only results with the same title,
       one of the song's artists and a length within a few seconds.
    """
    artists = [a for a in artists if a] or [""]
    titles = list(dict.fromkeys(t for t in (title, strip_extras(title)) if t))
    scored: list[tuple[float, dict]] = []

    def add(c: dict, trusted: bool = False) -> None:
        value = score(c, titles, artists, album, duration, trusted)
        if value is not None and (allow_plain or _kind(c) != PLAIN):
            scored.append((value, c))

    def best_kind() -> str | None:
        return _kind(max(scored, key=lambda x: x[0])[1]) if scored else None

    joined = ", ".join(a for a in artists if a)
    exact = client.get(titles[0], joined or artists[0], album, duration)
    if exact is None and len(artists) > 1:
        exact = client.get(titles[0], artists[0], album, duration)
    if exact:
        add(exact, trusted=True)
    if best_kind() not in (SYNCED, INSTRUMENTAL):
        for t in titles:
            for c in client.search(t, artists[0]):
                add(c)
            if best_kind() == SYNCED:
                break
    if not scored:
        return None
    _, c = max(scored, key=lambda x: x[0])
    return pick(c, _kind(c))


def pick(c: dict, kind: str | None) -> Lyrics | None:
    """The lyrics of one LRCLIB entry, in the kind asked for (None if it hasn't got that kind)."""
    if kind == INSTRUMENTAL:
        return Lyrics(INSTRUMENTAL, "", c.get("id")) if c.get("instrumental") else None
    text = (c.get("syncedLyrics") if kind == SYNCED else c.get("plainLyrics") if kind == PLAIN else "") or ""
    if not text.strip():
        return None
    return Lyrics(kind, text.replace("\r\n", "\n").strip() + "\n", c.get("id"))


def describe(c: dict, duration: int | None) -> dict[str, Any]:
    """A search result as the track page shows it."""
    length = c.get("duration")
    diff = abs(float(length) - float(duration)) if length and duration else None
    return {
        "id": c.get("id"), "track": c.get("trackName") or "", "artist": c.get("artistName") or "",
        "album": c.get("albumName") or "", "duration": int(length) if length else None,
        "length_matches": diff is not None and diff <= DURATION_TOLERANCE, "diff": diff,
        "synced": bool((c.get("syncedLyrics") or "").strip()), "plain": bool((c.get("plainLyrics") or "").strip()),
        "instrumental": bool(c.get("instrumental")),
        "preview": ((c.get("syncedLyrics") or c.get("plainLyrics") or "").replace("\r\n", "\n").strip())[:4000],
    }
