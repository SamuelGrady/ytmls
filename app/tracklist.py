"""Filtering, sorting and paging for the Tracks page.

Every filter comes from the query string, so a filtered view is a plain link that
can be bookmarked or shared, and the browser's back button returns to it.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlencode

from .db import Database
from .sync import parse_names

# status filter -> (label, SQL condition)
STATUSES: dict[str, tuple[str, str]] = {
    "all": ("All", "1"),
    "downloaded": ("Downloaded", "t.status = 'downloaded'"),
    "pending": ("Waiting", "t.status = 'pending'"),
    "failed": ("Failed", "t.status = 'failed'"),
    "removal": ("Removal waiting", "EXISTS (SELECT 1 FROM removals r WHERE r.kind = 'track' "
                                   "AND r.ref = t.video_id AND r.decision IS NULL)"),
    "kept": ("Kept", "t.keep = 1"),
    "removed": ("Removed", "t.status = 'removed'"),
}

LYRICS: dict[str, tuple[str, str]] = {
    "has": ("Has lyrics", "t.lyrics_status IN ('synced', 'plain', 'own')"),
    "synced": ("Synced (.lrc)", "t.lyrics_status = 'synced'"),
    "plain": ("Plain (.txt)", "t.lyrics_status = 'plain'"),
    "own": ("Your own file", "t.lyrics_status = 'own'"),
    "instrumental": ("Instrumental", "t.lyrics_status = 'instrumental'"),
    "missing": ("Not on LRCLIB", "t.lyrics_status = 'missing'"),
    "error": ("Lookup failed", "t.lyrics_status = 'error'"),
    "none": ("Removed", "t.lyrics_status = 'none'"),
    "unchecked": ("Not looked up yet", "t.lyrics_status IS NULL"),
}

RELEASES: dict[str, tuple[str, str]] = {
    "album": ("Album", "t.release_type = 'album'"),
    "ep": ("EP", "t.release_type = 'ep'"),
    "single": ("Single", "t.release_type = 'single'"),
    "none": ("No album", "t.release_type = 'none'"),
    "unknown": ("Unknown", "t.release_type IS NULL"),
}

FORMATS: dict[str, tuple[str, str]] = {
    "opus": ("Opus", "lower(t.file_path) LIKE '%.opus'"),
    "m4a": ("M4A (AAC)", "lower(t.file_path) LIKE '%.m4a'"),
    "mp3": ("MP3", "lower(t.file_path) LIKE '%.mp3'"),
    "other": ("Other", "t.file_path IS NOT NULL AND lower(t.file_path) NOT LIKE '%.opus' "
                       "AND lower(t.file_path) NOT LIKE '%.m4a' AND lower(t.file_path) NOT LIKE '%.mp3'"),
}

PREMIUM_SQL = "t.audio_format IN ('774', '141')"
QUALITIES: dict[str, tuple[str, str]] = {
    "premium": ("Premium (256 kbps)", PREMIUM_SQL),
    "standard": ("Standard", f"t.audio_format IS NOT NULL AND NOT {PREMIUM_SQL}"),
    "unknown": ("Not known yet", "t.file_path IS NOT NULL AND t.audio_format IS NULL"),
    "upgrading": ("Waiting for upgrade", "t.upgrade_queued = 1"),
}

EDITED: dict[str, tuple[str, str]] = {
    "yes": ("Edited", "(t.meta_locked = 1 OR t.custom_cover IS NOT NULL)"),
    "no": ("Not edited", "(t.meta_locked = 0 AND t.custom_cover IS NULL)"),
}

NC = "COLLATE NOCASE"
SORTS: dict[str, tuple[str, str]] = {
    "artist": ("Artist", f"t.album_artist {NC} {{d}}, t.album {NC} {{d}}, t.track_number {{d}}, t.title {NC} {{d}}"),
    "title": ("Title", f"t.title {NC} {{d}}, t.artists {NC} {{d}}"),
    "album": ("Album", f"t.album {NC} {{d}}, t.track_number {{d}}, t.title {NC} {{d}}"),
    "added": ("Date added", "t.downloaded_at IS NULL, t.downloaded_at {d}, t.updated_at {d}"),
    "year": ("Year", f"t.year IS NULL, t.year {{d}}, t.album_artist {NC}, t.album {NC}, t.track_number"),
    "length": ("Length", f"t.duration IS NULL, t.duration {{d}}, t.title {NC}"),
}
DEFAULT_DIR = {"added": "desc"}
PER_PAGE = (50, 100, 200)

# Query-string keys, in the order links are built.
KEYS = ("q", "status", "artist", "album", "source", "release", "lyrics", "format", "quality", "edited", "sort", "dir",
        "per", "page")


@dataclass
class TrackQuery:
    q: str = ""
    status: str = "all"
    artist: str = ""
    album: str = ""
    source: str = ""
    release: str = ""
    lyrics: str = ""
    format: str = ""
    quality: str = ""
    edited: str = ""
    sort: str = "artist"
    dir: str = "asc"
    per: int = 100
    page: int = 1

    @classmethod
    def from_params(cls, p: Any) -> "TrackQuery":
        def pick(key: str, allowed: dict, default: str = "") -> str:
            v = (p.get(key) or "").strip()
            return v if v in allowed else default

        sort = pick("sort", SORTS, "artist")
        direction = (p.get("dir") or "").strip()
        if direction not in ("asc", "desc"):
            direction = DEFAULT_DIR.get(sort, "asc")
        try:
            per = int(p.get("per") or 100)
        except ValueError:
            per = 100
        try:
            page = max(1, int(p.get("page") or 1))
        except ValueError:
            page = 1
        return cls(
            q=(p.get("q") or "").strip()[:100],
            status=pick("status", STATUSES, "all"),
            artist=(p.get("artist") or "").strip()[:200],
            album=(p.get("album") or "").strip()[:200],
            source=(p.get("source") or "").strip()[:200],
            release=pick("release", RELEASES),
            lyrics=pick("lyrics", LYRICS),
            format=pick("format", FORMATS),
            quality=pick("quality", QUALITIES),
            edited=pick("edited", EDITED),
            sort=sort, dir=direction,
            per=per if per in PER_PAGE else 100,
            page=page,
        )

    def params(self, **changes: Any) -> dict[str, str]:
        """Non-default values as a dict, with `changes` applied. Any change resets the page."""
        vals = {k: getattr(self, k) for k in KEYS}
        if changes and "page" not in changes:
            changes["page"] = 1
        vals.update(changes)
        defaults = TrackQuery()
        out = {}
        for k in KEYS:
            v = vals[k]
            default = DEFAULT_DIR.get(vals["sort"], "asc") if k == "dir" else getattr(defaults, k)
            if v not in ("", None) and v != default:
                out[k] = str(v)
        return out

    def url(self, **changes: Any) -> str:
        qs = urlencode(self.params(**changes))
        return "/tracks" + (f"?{qs}" if qs else "")

    def sort_url(self, key: str) -> str:
        """Link for a column header: same column flips direction, a new one starts at its default."""
        if key == self.sort:
            return self.url(sort=key, dir="asc" if self.dir == "desc" else "desc")
        return self.url(sort=key, dir=DEFAULT_DIR.get(key, "asc"))

    @property
    def filtered(self) -> bool:
        return any((self.q, self.artist, self.album, self.source, self.release, self.lyrics, self.format,
                    self.quality, self.edited))


@dataclass
class TrackPage:
    query: TrackQuery
    rows: list
    total: int
    pages: int
    status_counts: dict[str, int]
    sources: list
    source_title: str | None
    chips: list[tuple[str, str]] = field(default_factory=list)  # (label, url without it)


def _where(query: TrackQuery, skip_status: bool = False) -> tuple[str, list]:
    conds: list[str] = []
    params: list = []
    if query.q:
        like = f"%{query.q}%"
        conds.append("(t.title LIKE ? OR t.artists LIKE ? OR t.album LIKE ? OR t.album_artist LIKE ?)")
        params += [like] * 4
    if query.artist:
        conds.append("(t.album_artist = ? COLLATE NOCASE OR t.artists = ? COLLATE NOCASE OR EXISTS "
                     "(SELECT 1 FROM json_each(CASE WHEN json_valid(t.artist_names) THEN t.artist_names ELSE '[]' END) j "
                     "WHERE j.value = ? COLLATE NOCASE) OR EXISTS "
                     "(SELECT 1 FROM json_each(CASE WHEN json_valid(t.album_artist_names) "
                     "THEN t.album_artist_names ELSE '[]' END) j WHERE j.value = ? COLLATE NOCASE))")
        params += [query.artist] * 4
    if query.album:
        conds.append("t.album = ? COLLATE NOCASE")
        params.append(query.album)
    if query.source:
        conds.append("EXISTS (SELECT 1 FROM item_tracks it WHERE it.video_id = t.video_id "
                     "AND it.item_id = ? AND it.removed_at IS NULL)")
        params.append(query.source)
    for value, table in ((query.release, RELEASES), (query.lyrics, LYRICS), (query.format, FORMATS),
                         (query.quality, QUALITIES), (query.edited, EDITED)):
        if value:
            conds.append(table[value][1])
    if not skip_status:
        conds.append(STATUSES[query.status][1])
    return (" AND ".join(conds) or "1"), params


def load(db: Database, query: TrackQuery) -> TrackPage:
    where, params = _where(query)
    total = db.one(f"SELECT COUNT(*) AS n FROM tracks t WHERE {where}", tuple(params))["n"]
    pages = max(1, -(-total // query.per))
    if query.page > pages:
        query.page = pages
    order = SORTS[query.sort][1].format(d=query.dir.upper())
    rows = db.all(
        f"SELECT t.*, "
        f"EXISTS (SELECT 1 FROM removals r WHERE r.kind = 'track' AND r.ref = t.video_id "
        f"AND r.decision IS NULL) AS removal_pending "
        f"FROM tracks t WHERE {where} ORDER BY {order} LIMIT ? OFFSET ?",
        (*params, query.per, (query.page - 1) * query.per))

    # Counts for the status tabs use every other filter, so they show what each tab would hold.
    base, base_params = _where(query, skip_status=True)
    cols = ", ".join(f"SUM(CASE WHEN {cond} THEN 1 ELSE 0 END) AS s_{key}" for key, (_, cond) in STATUSES.items())
    counts_row = db.one(f"SELECT {cols} FROM tracks t WHERE {base}", tuple(base_params))
    status_counts = {k: (counts_row[f"s_{k}"] or 0) for k in STATUSES}

    sources = db.all(
        "SELECT li.id, li.title, li.kind, li.sync_enabled, "
        "(SELECT COUNT(*) FROM item_tracks it WHERE it.item_id = li.id AND it.removed_at IS NULL) AS n "
        "FROM library_items li WHERE EXISTS (SELECT 1 FROM item_tracks it WHERE it.item_id = li.id) "
        "ORDER BY li.kind DESC, li.title COLLATE NOCASE")
    source_title = next((s["title"] for s in sources if s["id"] == query.source), None)

    chips: list[tuple[str, str]] = []
    if query.q:
        chips.append((f"Search: {query.q}", query.url(q="")))
    if query.artist:
        chips.append((f"Artist: {query.artist}", query.url(artist="")))
    if query.album:
        chips.append((f"Album: {query.album}", query.url(album="")))
    if query.source:
        chips.append((f"In: {source_title or query.source}", query.url(source="")))
    for key, table, prefix in (("release", RELEASES, "Release"), ("lyrics", LYRICS, "Lyrics"),
                               ("format", FORMATS, "Format"), ("quality", QUALITIES, "Quality"),
                               ("edited", EDITED, "")):
        value = getattr(query, key)
        if value:
            label = table[value][0]
            chips.append((f"{prefix}: {label}" if prefix else label, query.url(**{key: ""})))

    return TrackPage(query=query, rows=rows, total=total, pages=pages, status_counts=status_counts,
                     sources=sources, source_title=source_title, chips=chips)


def artists_of(row) -> list[str]:
    """Each artist of a track on its own, for per-artist filter links."""
    return parse_names(row["artist_names"]) or ([row["artists"]] if row["artists"] else [])


def quality(row) -> tuple[str, str, str] | None:
    """(filter key, short label, tooltip) for a stored song's audio quality, or None if not stored."""
    if not row["file_path"]:
        return None
    desc = row["audio_desc"] or ""
    m = re.search(r"(\d+)\s*kbps", desc)
    kbps = f"{m.group(1)}k" if m and m.group(1) != "0" else ""
    if row["audio_format"] is None:
        return "unknown", "?", "Saved before YTMLS recorded the stream; measured during the next upgrade"
    if row["audio_format"] in ("774", "141"):
        return "premium", f"Premium {kbps}".strip(), desc
    return "standard", kbps or "standard", desc


def file_format(row) -> str:
    path = row["file_path"] or ""
    return path.rsplit(".", 1)[-1].lower() if "." in path else ""
