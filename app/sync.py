"""The sync engine.

A run:
1. refreshes the library snapshot,
2. reads the tracks of every checked album and playlist,
3. downloads tracks that are wanted but missing,
4. queues files that nothing references any more for confirmation (never deletes on its own),
5. writes an .m3u8 file for every synced playlist.
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import lyrics as lyrics_mod
from . import media
from .db import Database
from .downloader import Downloader, produce_track
from .library import refresh_library
from .media import TrackMeta
from .ytauth import CookieStore, looks_like_auth_error
from .ytm import LibrarySource, parse_cookies, thumb_url

log = logging.getLogger("ytmls.sync")

ALBUM_CACHE_SECONDS = 30 * 86400
MAX_ATTEMPTS = 5
MAX_CONSECUTIVE_FAILURES = 5

DEFAULTS = {
    "sync_interval_hours": "6",
    "premium_quality": "0",
    "max_downloads_per_run": "200",
    "download_delay_seconds": "3",
    "singles_loose": "0",
    "incomplete_loose": "0",
    "lyrics_enabled": "0",
    "lyrics_plain": "1",
    "max_lyrics_per_run": "300",
}

# Songs LRCLIB had nothing for are looked up again after this long, since people
# keep adding lyrics there. A lookup that failed (LRCLIB unreachable) is retried sooner.
LYRICS_RECHECK_SECONDS = 30 * 86400
LYRICS_ERROR_RETRY_SECONDS = 86400
LYRICS_MAX_UNAVAILABLE = 3
LYRICS_LABELS = {
    "synced": "synced lyrics", "plain": "plain lyrics", "instrumental": "instrumental",
    "missing": "nothing on LRCLIB yet", "own": "has its own lyrics file", "error": "LRCLIB couldn't be reached",
    "none": "no lyrics (you removed them, so YTMLS won't look again)",
}

# Release types that "Keep singles out of Albums" stores loose in the artist folder.
# "none" is a song with no album at all (a music video or upload in a playlist).
LOOSE_RELEASES = {"single", "none"}
# When a song reaches us through several releases, the most album-like one wins.
RELEASE_RANK = {"none": 0, "single": 1, "ep": 2, "album": 3}
# Tag layout written by this version. 1: one value per artist (ARTIST, ALBUMARTIST,
# ARTISTS, ALBUMARTISTS), and the artist folder named after the first album artist.
TAGS_REV = 1


def release_type(raw: Any) -> str:
    """Normalise YouTube Music's release label ("Album", "EP", "Single")."""
    value = str(raw or "").strip().casefold()
    if value == "single":
        return "single"
    if value == "ep":
        return "ep"
    return "album"


def parse_names(raw: str | None) -> list[str]:
    try:
        value = json.loads(raw) if raw else []
    except ValueError:
        return []
    return [str(v) for v in value if v] if isinstance(value, list) else []


def get_option(db: Database, key: str) -> str:
    value = db.get_setting(key)
    return value if value is not None else DEFAULTS[key]


@dataclass
class SyncSummary:
    library_new: list[str] = field(default_factory=list)
    library_gone: list[str] = field(default_factory=list)
    tracks_new: dict[str, list[str]] = field(default_factory=dict)       # item title -> track titles
    tracks_dropped: dict[str, list[str]] = field(default_factory=dict)   # item title -> track titles
    downloaded: int = 0
    downloaded_titles: list[str] = field(default_factory=list)
    failed: list[str] = field(default_factory=list)
    deferred: int = 0
    removals_queued: list[str] = field(default_factory=list)
    removals_cancelled: int = 0
    relocated: int = 0
    retagged: int = 0
    lyrics_added: int = 0
    lyrics_pending: int = 0
    playlists_written: int = 0
    errors: list[str] = field(default_factory=list)

    def to_json(self) -> str:
        return json.dumps(self.__dict__)

    @classmethod
    def from_json(cls, raw: str | None) -> "SyncSummary | None":
        if not raw:
            return None
        data = json.loads(raw)
        known = {k: v for k, v in data.items() if k in cls.__dataclass_fields__}
        return cls(**known)

    def detail_lines(self, include_library: bool = True) -> list[str]:
        lines = []
        for title, tracks in self.tracks_new.items():
            lines.append(f"{title}: {len(tracks)} new ({', '.join(tracks[:3])}{'…' if len(tracks) > 3 else ''})")
        if self.library_new and include_library:
            lines.append(f"New in library: {', '.join(self.library_new[:3])}{'…' if len(self.library_new) > 3 else ''}")
        if self.removals_queued:
            lines.append(f"Waiting for your OK to remove: {', '.join(self.removals_queued[:3])}"
                         f"{'…' if len(self.removals_queued) > 3 else ''}")
        if self.failed:
            lines.append(f"Failed: {', '.join(self.failed[:3])}{'…' if len(self.failed) > 3 else ''}")
        return lines

    def headline(self) -> str:
        parts = []
        if self.downloaded:
            parts.append(f"{self.downloaded} downloaded")
        new_tracks = sum(len(v) for v in self.tracks_new.values())
        if new_tracks:
            parts.append(f"{new_tracks} new in synced items")
        if self.failed:
            parts.append(f"{len(self.failed)} failed")
        if self.relocated:
            parts.append(f"{self.relocated} moved")
        if self.retagged:
            parts.append(f"{self.retagged} retagged")
        if self.lyrics_added:
            parts.append(f"lyrics for {self.lyrics_added}")
        if self.deferred:
            parts.append(f"{self.deferred} left for next run")
        if self.removals_queued:
            n = len(self.removals_queued)
            parts.append(f"{n} removal{'s' if n != 1 else ''} need{'s' if n == 1 else ''} your OK")
        if self.library_new:
            n = len(self.library_new)
            parts.append(f"{n} new library item{'s' if n != 1 else ''}")
        if self.errors:
            parts.append(f"{len(self.errors)} errors")
        return ", ".join(parts) or "No changes"


class SyncBusy(Exception):
    pass


class _Release:
    def __init__(self, lock: threading.Lock):
        self.lock = lock

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.lock.release()
        return False


class SyncEngine:
    def __init__(
        self,
        db: Database,
        music_dir: Path,
        tmp_root: Path,
        cookies: CookieStore,
        source_factory: Callable[[str], LibrarySource],
        downloader: Downloader,
        sleep: Callable[[float], None] = time.sleep,
        lyrics_client: lyrics_mod.LrclibClient | None = None,
    ):
        self.db = db
        self.music_dir = music_dir
        self.tmp_root = tmp_root
        self.cookies = cookies
        self.source_factory = source_factory
        self.downloader = downloader
        self.sleep = sleep
        self.lyrics_client = lyrics_client or lyrics_mod.LrclibClient()
        self.covers_dir = tmp_root.parent / "covers"
        self._lock = threading.Lock()
        self.progress: dict[str, Any] = {}
        # Called after every run with (status, summary, error).
        self.on_finished: Callable[[str, SyncSummary, str | None], None] | None = None

    @property
    def running(self) -> bool:
        return self._lock.locked()

    def exclusive(self):
        """Hold the sync lock while editing files, so a sync can't run at the same time."""
        if not self._lock.acquire(blocking=False):
            raise SyncBusy()
        return _Release(self._lock)

    # ------------------------------------------------------------ run

    def run(self, trigger: str) -> SyncSummary:
        if not self._lock.acquire(blocking=False):
            raise SyncBusy()
        run_id = self.db.execute(
            "INSERT INTO sync_runs(trigger, started_at, status) VALUES(?, ?, 'running')", (trigger, time.time())
        ).lastrowid
        summary = SyncSummary()
        status, error = "ok", None
        try:
            self.progress = {"phase": "Reading library"}
            netscape, gen = self.cookies.load()
            if not netscape:
                raise RuntimeError("No YouTube Music cookies are saved.")
            try:
                source = self.source_factory(parse_cookies(netscape).cookie_header)
                lib = refresh_library(self.db, source)
            except Exception as exc:
                self.cookies.record_failure(f"Reading the library failed: {exc}")
                raise
            self.cookies.record_ok()
            summary.library_new = [] if lib.first_import else [e.title for e in lib.added]
            summary.library_gone = list(lib.removed)

            self.progress = {"phase": "Reading synced albums and playlists"}
            try:
                self._update_memberships(source, summary)
            finally:
                self._save_from_source(source, gen)
            summary.removals_cancelled = self._cancel_stale_removals()

            problem = media.folder_problem(self.music_dir)
            if problem:
                raise RuntimeError(problem)
            summary.relocated, summary.retagged = self._apply_layout()
            latest, latest_gen = self.cookies.load()
            if latest is None or latest_gen != gen:
                raise RuntimeError("The YouTube Music cookies were changed during the sync; run it again.")
            self._download_missing(latest, gen, summary)
            self._queue_removals(summary)
            self._write_playlists(summary)
            self._fetch_lyrics(summary)
            if summary.failed or summary.errors:
                status = "partial"
        except Exception as exc:  # recorded on the run; never crash the scheduler
            log.exception("Sync run failed")
            status, error = "error", str(exc)[:500]
            summary.errors.append(error)
        finally:
            self.progress = {}
            self.db.execute(
                "UPDATE sync_runs SET finished_at = ?, status = ?, summary = ?, error = ? WHERE id = ?",
                (time.time(), status, summary.to_json(), error, run_id),
            )
            self.db.log_event("sync", f"Sync finished ({trigger}): {summary.headline()}", summary.to_json())
            self._lock.release()
        if self.on_finished:
            try:
                self.on_finished(status, summary, error)
            except Exception:
                log.exception("on_finished hook failed")
        return summary

    # ------------------------------------------------------------ sign-in

    def _save_from_source(self, source: LibrarySource, gen: str | None) -> None:
        get = getattr(source, "refreshed_cookies", None)
        if get is None:
            return
        try:
            self.cookies.save_refreshed(get(), gen)
        except Exception:
            log.warning("Could not save refreshed cookies", exc_info=True)

    def keep_alive(self) -> bool | None:
        """Small read-only request between syncs, so the sign-in keeps getting refreshed.

        Returns True if it worked, False if YouTube refused, None if skipped.
        """
        if not self._lock.acquire(blocking=False):
            return None
        try:
            netscape, gen = self.cookies.load()
            if not netscape:
                return None
            try:
                source = self.source_factory(parse_cookies(netscape).cookie_header)
                ping = getattr(source, "ping", None)
                if ping is not None:
                    ping()
                else:
                    source.library_playlists()
            except Exception as exc:
                log.warning("YouTube Music sign-in check failed: %s", exc)
                self.cookies.record_failure(f"Sign-in check failed: {exc}")
                return False
            self.cookies.record_ok()
            self._save_from_source(source, gen)
            return True
        finally:
            self._lock.release()

    # ------------------------------------------------------------ tracks

    def _album(self, source: LibrarySource, browse_id: str, force: bool = False) -> dict[str, Any] | None:
        row = self.db.one("SELECT data, fetched_at FROM album_cache WHERE browse_id = ?", (browse_id,))
        if row and not force and time.time() - row["fetched_at"] < ALBUM_CACHE_SECONDS:
            cached = json.loads(row["data"])
            if "type" in cached:  # entries cached before release types were kept are re-read
                return cached
        try:
            data = source.album(browse_id)
        except Exception as exc:
            log.warning("Could not read album %s: %s", browse_id, exc)
            return json.loads(row["data"]) if row else None
        slim = {
            "title": data.get("title"),
            "type": release_type(data.get("type")),
            "artists": [a.get("name") for a in data.get("artists") or [] if a.get("name")],
            "year": data.get("year"),
            "cover": thumb_url(data),
            "tracks": [
                {"videoId": t.get("videoId"), "title": t.get("title"), "trackNumber": t.get("trackNumber"),
                 "artists": [a.get("name") for a in t.get("artists") or [] if a.get("name")],
                 "isAvailable": t.get("isAvailable", True), "duration": t.get("duration_seconds")}
                for t in data.get("tracks") or []
            ],
        }
        self.db.execute(
            "INSERT INTO album_cache(browse_id, data, fetched_at) VALUES(?, ?, ?) "
            "ON CONFLICT(browse_id) DO UPDATE SET data = excluded.data, fetched_at = excluded.fetched_at",
            (browse_id, json.dumps(slim), time.time()),
        )
        return slim

    def _tracks_for_album(self, source: LibrarySource, browse_id: str) -> list[tuple[TrackMeta, int | None, str]]:
        album = self._album(source, browse_id, force=True)
        if not album:
            raise RuntimeError("album could not be read")
        album_names = media.clean_names(album["artists"]) or ["Various Artists"]
        album_artist = ", ".join(album_names)
        out = []
        for t in album["tracks"]:
            if not t.get("videoId") or t.get("isAvailable") is False:
                continue
            names = media.clean_names(t.get("artists")) or album_names
            out.append((TrackMeta(
                video_id=t["videoId"], title=t.get("title") or t["videoId"],
                artists=", ".join(names),
                album=album.get("title") or "Unknown Album", album_artist=album_artist,
                track_number=t.get("trackNumber") or None, year=album.get("year"), cover_url=album.get("cover"),
                artist_names=names, album_artist_names=album_names,
            ), t.get("duration"), album.get("type") or "album"))
        return out

    def _tracks_for_playlist(self, source: LibrarySource, playlist_id: str) -> list[tuple[TrackMeta, int | None, str]]:
        data = source.playlist(playlist_id)
        out = []
        for t in data.get("tracks") or []:
            vid = t.get("videoId")
            if not vid or t.get("isAvailable") is False:
                continue
            title = t.get("title") or vid
            names = media.clean_names([a.get("name") for a in t.get("artists") or []]) or ["Unknown Artist"]
            artists = ", ".join(names)
            album_ref = t.get("album") or {}
            album = self._album(source, album_ref["id"]) if album_ref.get("id") else None
            if album:
                album_names = media.clean_names(album["artists"]) or names
                match = next((x for x in album["tracks"] if x.get("videoId") == vid), None) or next(
                    (x for x in album["tracks"] if (x.get("title") or "").casefold() == title.casefold()), None)
                meta = TrackMeta(vid, title, artists, album.get("title") or album_ref.get("name") or title,
                                 ", ".join(album_names), (match or {}).get("trackNumber") or None, album.get("year"),
                                 album.get("cover") or thumb_url(t),
                                 artist_names=names, album_artist_names=album_names)
                release = album.get("type") or "album"
            else:
                # No album (music video or upload): file it as a single, under its first artist.
                meta = TrackMeta(vid, title, artists, album_ref.get("name") or title, names[0],
                                 None, None, thumb_url(t), artist_names=names, album_artist_names=names[:1])
                release = "none"
            out.append((meta, t.get("duration_seconds"), release))
        return out

    def _upsert_track(self, meta: TrackMeta, duration: int | None) -> None:
        now = time.time()
        row = self.db.one("SELECT status, meta_locked, artists, album_artist, artist_names, album_artist_names "
                          "FROM tracks WHERE video_id = ?", (meta.video_id,))
        names, album_names = json.dumps(meta.artist_list()), json.dumps(meta.album_artist_list())
        if row is None:
            self.db.execute(
                "INSERT INTO tracks(video_id, title, artists, album, album_artist, track_number, year, duration, "
                "cover_url, status, updated_at, artist_names, album_artist_names, tags_rev) "
                "VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?, ?, ?)",
                (meta.video_id, meta.title, meta.artists, meta.album, meta.album_artist, meta.track_number,
                 meta.year, duration, meta.cover_url, now, names, album_names, TAGS_REV),
            )
        elif row["status"] != "downloaded" and not row["meta_locked"]:
            # Downloaded files keep the metadata they were written with, and tracks you
            # edited in the dashboard keep your edits.
            self.db.execute(
                "UPDATE tracks SET title = ?, artists = ?, album = ?, album_artist = ?, track_number = ?, "
                "year = ?, duration = ?, cover_url = ?, updated_at = ?, artist_names = ?, album_artist_names = ?, "
                "tags_rev = ? WHERE video_id = ?",
                (meta.title, meta.artists, meta.album, meta.album_artist, meta.track_number, meta.year,
                 duration, meta.cover_url, now, names, album_names, TAGS_REV, meta.video_id),
            )
        else:
            # Files from before artists were kept one by one: learn the separate names,
            # but only where they spell the same thing the file already has (so your
            # edits and the file's metadata stay as they are).
            sets: dict[str, str] = {}
            if row["artist_names"] is None:
                sets["artist_names"] = names if row["artists"] == meta.artists else json.dumps(
                    [row["artists"]] if row["artists"] else [])
            if row["album_artist_names"] is None:
                sets["album_artist_names"] = album_names if row["album_artist"] == meta.album_artist else json.dumps(
                    [row["album_artist"]] if row["album_artist"] else [])
            if sets:
                self.db.execute(f"UPDATE tracks SET {', '.join(f'{k} = ?' for k in sets)} WHERE video_id = ?",
                                (*sets.values(), meta.video_id))

    def _update_memberships(self, source: LibrarySource, summary: SyncSummary) -> None:
        items = self.db.all(
            "SELECT id, kind, title FROM library_items WHERE sync_enabled = 1 AND removed_at IS NULL ORDER BY title")
        releases: dict[str, str] = {}
        for item in items:
            try:
                if item["kind"] == "album":
                    tracks = self._tracks_for_album(source, item["id"])
                else:
                    tracks = self._tracks_for_playlist(source, item["id"])
            except Exception as exc:
                log.warning("Could not read %s: %s", item["title"], exc)
                summary.errors.append(f"Could not read {item['title']}: {exc}"[:300])
                continue
            now = time.time()
            first_sync = self.db.one("SELECT 1 FROM item_tracks WHERE item_id = ? LIMIT 1", (item["id"],)) is None
            seen: set[str] = set()
            new_titles: list[str] = []
            with self.db.transaction():
                for pos, (meta, duration, release) in enumerate(tracks):
                    if meta.video_id in seen:
                        continue
                    seen.add(meta.video_id)
                    if RELEASE_RANK[release] >= RELEASE_RANK[releases.get(meta.video_id, "none")]:
                        releases[meta.video_id] = release
                    self._upsert_track(meta, duration)
                    row = self.db.one("SELECT removed_at FROM item_tracks WHERE item_id = ? AND video_id = ?",
                                      (item["id"], meta.video_id))
                    if row is None:
                        self.db.execute(
                            "INSERT INTO item_tracks(item_id, video_id, position, added_at) VALUES(?, ?, ?, ?)",
                            (item["id"], meta.video_id, pos, now))
                        new_titles.append(meta.title)
                    else:
                        if row["removed_at"] is not None:
                            new_titles.append(meta.title)
                        self.db.execute(
                            "UPDATE item_tracks SET position = ?, removed_at = NULL WHERE item_id = ? AND video_id = ?",
                            (pos, item["id"], meta.video_id))
                dropped = self.db.all(
                    "SELECT it.video_id, t.title FROM item_tracks it JOIN tracks t ON t.video_id = it.video_id "
                    "WHERE it.item_id = ? AND it.removed_at IS NULL", (item["id"],))
                dropped_titles = []
                for row in dropped:
                    if row["video_id"] not in seen:
                        self.db.execute("UPDATE item_tracks SET removed_at = ? WHERE item_id = ? AND video_id = ?",
                                        (now, item["id"], row["video_id"]))
                        dropped_titles.append(row["title"])
                self.db.execute("UPDATE library_items SET track_count = ? WHERE id = ?", (len(seen), item["id"]))
            if new_titles and not first_sync:
                summary.tracks_new[item["title"]] = new_titles
                self.db.log_event("tracks", f"{len(new_titles)} new in {item['title']}", json.dumps(new_titles))
            elif first_sync and new_titles:
                self.db.log_event("tracks", f"Started syncing {item['title']} ({len(new_titles)} tracks)")
            if dropped_titles:
                summary.tracks_dropped[item["title"]] = dropped_titles
                self.db.log_event("tracks", f"{len(dropped_titles)} no longer in {item['title']}",
                                  json.dumps(dropped_titles))
        # The release type describes where the song comes from, not your metadata, so it is
        # kept current even for downloaded or edited tracks.
        with self.db.transaction():
            for vid, release in releases.items():
                self.db.execute("UPDATE tracks SET release_type = ? WHERE video_id = ?", (release, vid))

    # ------------------------------------------------------------ wanted / removals

    WANTED_SQL = (
        "SELECT DISTINCT it.video_id FROM item_tracks it JOIN library_items li ON li.id = it.item_id "
        "WHERE li.sync_enabled = 1 AND li.removed_at IS NULL AND it.removed_at IS NULL"
    )

    def wanted(self) -> set[str]:
        return {r["video_id"] for r in self.db.all(self.WANTED_SQL)}

    def _cancel_stale_removals(self) -> int:
        wanted = self.wanted()
        cancelled = 0
        for r in self.db.all("SELECT id, kind, ref FROM removals WHERE decision IS NULL"):
            still_needed = r["ref"] in wanted if r["kind"] == "track" else self._playlist_active(r["ref"])
            if still_needed:
                self.db.execute("UPDATE removals SET decision = 'cancelled', decided_at = ? WHERE id = ?",
                                (time.time(), r["id"]))
                cancelled += 1
        return cancelled

    def _playlist_active(self, item_id: str) -> bool:
        return self.db.one("SELECT 1 FROM library_items WHERE id = ? AND sync_enabled = 1 AND removed_at IS NULL",
                           (item_id,)) is not None

    def _removal_reason(self, video_id: str) -> str:
        reasons = []
        for r in self.db.all(
            "SELECT li.title, li.kind, li.sync_enabled, li.removed_at AS item_removed, it.removed_at AS link_removed "
            "FROM item_tracks it JOIN library_items li ON li.id = it.item_id WHERE it.video_id = ?", (video_id,)
        ):
            if r["link_removed"]:
                reasons.append(f"Removed from {r['kind']} {r['title']}")
            elif r["item_removed"]:
                reasons.append(f"{r['title']} is no longer in your library")
            elif not r["sync_enabled"]:
                reasons.append(f"Sync turned off for {r['title']}")
        return "; ".join(dict.fromkeys(reasons)) or "No synced album or playlist includes it"

    def _queue_removals(self, summary: SyncSummary) -> None:
        wanted = self.wanted()
        now = time.time()
        pending_tracks = {r["ref"] for r in self.db.all(
            "SELECT ref FROM removals WHERE decision IS NULL AND kind = 'track'")}
        for t in self.db.all("SELECT video_id, title, artists, file_path FROM tracks "
                             "WHERE status = 'downloaded' AND keep = 0"):
            if t["video_id"] in wanted or t["video_id"] in pending_tracks:
                continue
            self.db.execute(
                "INSERT INTO removals(kind, ref, title, detail, reason, created_at) VALUES('track', ?, ?, ?, ?, ?)",
                (t["video_id"], t["title"], t["file_path"], self._removal_reason(t["video_id"]), now))
            summary.removals_queued.append(t["title"])

        pending_lists = {r["ref"] for r in self.db.all(
            "SELECT ref FROM removals WHERE decision IS NULL AND kind = 'playlist_file'")}
        for p in self.db.all("SELECT id, title, playlist_file, sync_enabled, removed_at FROM library_items "
                             "WHERE playlist_file IS NOT NULL"):
            if self._playlist_active(p["id"]) or p["id"] in pending_lists:
                continue
            reason = "No longer in your library" if p["removed_at"] else "Sync turned off"
            self.db.execute(
                "INSERT INTO removals(kind, ref, title, detail, reason, created_at) "
                "VALUES('playlist_file', ?, ?, ?, ?, ?)",
                (p["id"], f"Playlist file: {p['title']}", p["playlist_file"], reason, now))
            summary.removals_queued.append(f"Playlist file: {p['title']}")
        if summary.removals_queued:
            n = len(summary.removals_queued)
            self.db.log_event("removal", f"{n} removal{'s' if n != 1 else ''} waiting for confirmation",
                              json.dumps(summary.removals_queued))

    def decide_removal(self, removal_id: int, delete: bool) -> str | None:
        r = self.db.one("SELECT * FROM removals WHERE id = ? AND decision IS NULL", (removal_id,))
        if r is None:
            return None
        now = time.time()
        if r["kind"] == "track":
            track = self.db.one("SELECT * FROM tracks WHERE video_id = ?", (r["ref"],))
            if delete and r["ref"] in self.wanted():
                # It became wanted again since the request was made; don't delete.
                self.db.execute("UPDATE removals SET decision = 'cancelled', decided_at = ? WHERE id = ?",
                                (now, removal_id))
                return "cancelled"
            if delete:
                if track and track["file_path"]:
                    media.remove_file(self.music_dir, track["file_path"])
                self.db.execute("UPDATE tracks SET status = 'removed', file_path = NULL, updated_at = ? "
                                "WHERE video_id = ?", (now, r["ref"]))
                self.db.log_event("removal", f"Deleted: {r['title']}", r["detail"])
            else:
                self.db.execute("UPDATE tracks SET keep = 1 WHERE video_id = ?", (r["ref"],))
                self.db.log_event("removal", f"Kept: {r['title']}", r["detail"])
        else:
            if delete and not self._playlist_active(r["ref"]):
                media.remove_file(self.music_dir, r["detail"])
                self.db.log_event("removal", f"Deleted {r['title']}", r["detail"])
            else:
                self.db.log_event("removal", f"Kept {r['title']} (no longer updated)", r["detail"])
            self.db.execute("UPDATE library_items SET playlist_file = NULL WHERE id = ?", (r["ref"],))
        decision = "deleted" if delete else "kept"
        self.db.execute("UPDATE removals SET decision = ?, decided_at = ? WHERE id = ?", (decision, now, removal_id))
        return decision

    # ------------------------------------------------------------ downloads

    def _custom_cover(self, name: str | None) -> tuple[bytes, str] | None:
        if not name:
            return None
        path = self.covers_dir / name
        try:
            data = path.read_bytes()
        except OSError:
            return None
        mime = media.sniff_image(data)
        return (data, mime) if mime else None

    def target_path(self, meta: TrackMeta, suffix: str) -> Path:
        return self._target_path(meta, suffix)

    def singles_loose(self) -> bool:
        return get_option(self.db, "singles_loose") == "1"

    def incomplete_loose(self) -> bool:
        return get_option(self.db, "incomplete_loose") == "1"

    ALBUM_MEMBERS_SQL = (
        "SELECT DISTINCT it.video_id FROM item_tracks it JOIN library_items li ON li.id = it.item_id "
        "WHERE li.kind = 'album' AND li.sync_enabled = 1 AND li.removed_at IS NULL AND it.removed_at IS NULL"
    )

    def _album_members(self) -> set[str]:
        """Songs that belong to an album you sync, so that album is complete in the music folder."""
        return {r["video_id"] for r in self.db.all(self.ALBUM_MEMBERS_SQL)}

    def _layout_rules(self) -> tuple[bool, set[str] | None]:
        return self.singles_loose(), (self._album_members() if self.incomplete_loose() else None)

    def meta_for(self, t: Any, rules: tuple[bool, set[str] | None] | None = None) -> TrackMeta:
        """Build the metadata a track's file should have, from its database row.

        A track is stored loose in its artist folder when it is a single (and singles
        are kept out of Albums), or when it only comes from playlists and its album
        isn't one you sync (and incomplete albums are hidden).
        """
        singles, album_members = rules if rules is not None else self._layout_rules()
        loose = (singles and t["release_type"] in LOOSE_RELEASES) or (
            album_members is not None and t["video_id"] not in album_members)
        return TrackMeta(t["video_id"], t["title"], t["artists"] or "", t["album"] or t["title"],
                         t["album_artist"] or t["artists"] or "Unknown Artist", t["track_number"],
                         t["year"], t["cover_url"], loose=loose,
                         artist_names=parse_names(t["artist_names"]),
                         album_artist_names=parse_names(t["album_artist_names"]))

    def place_artist_nfo(self, rel: Path, meta: TrackMeta) -> None:
        if meta.loose:
            media.ensure_artist_nfo(self.music_dir, rel.parent, meta.folder_artist)

    def relayout(self) -> int:
        """Move existing files to match the settings. Raises SyncBusy during a sync."""
        with self.exclusive():
            moved, _ = self._apply_layout()
            if moved:
                self.rewrite_playlists()
        return moved

    def _apply_layout(self) -> tuple[int, int]:
        """Bring downloaded files in line with the settings and the artist layout.

        - Songs move in or out of their album folders to match the singles and
          incomplete-album settings (album tag and track number off for loose songs,
          back on otherwise).
        - Songs filed under a joined "A, B" artist folder move to the first album
          artist's folder, and files with several artists get one tag value per
          artist so Jellyfin splits them.

        Your cover art stays as it is. Returns (files moved, files only retagged).
        """
        rules = self._layout_rules()
        wanted = self.wanted()
        moved = to_loose = refoldered = retagged = 0
        touched: set[Path] = set()
        for t in self.db.all("SELECT * FROM tracks WHERE status = 'downloaded' AND file_path IS NOT NULL"):
            if t["video_id"] not in wanted:
                continue  # waiting for your OK to remove, or kept: leave the file where it is
            meta = self.meta_for(t, rules)
            current = Path(t["file_path"])
            is_loose = len(current.parts) == 2
            names_known = t["artist_names"] is not None and t["album_artist_names"] is not None
            old_tags = names_known and (t["tags_rev"] or 0) < TAGS_REV
            wrong_folder = current.parts[0] != media.safe_name(meta.folder_artist, "Unknown Artist")
            needs_move = meta.loose != is_loose or wrong_folder
            needs_tags = old_tags and (len(meta.artist_list()) > 1 or len(meta.album_artist_list()) > 1)
            if not needs_move:
                if meta.loose:
                    self.place_artist_nfo(current, meta)
                if needs_tags:
                    try:
                        media.retag(media.ensure_inside(self.music_dir, current), meta)
                    except Exception as exc:  # a damaged file must not stop the run
                        log.warning("Could not retag %s: %s", t["file_path"], exc)
                        continue
                    retagged += 1
                if old_tags:
                    self.db.execute("UPDATE tracks SET tags_rev = ? WHERE video_id = ?", (TAGS_REV, t["video_id"]))
                continue
            try:
                src = media.ensure_inside(self.music_dir, current)
                if not src.exists():
                    continue
                target = self._target_path(meta, current.suffix)
                media.retag(src, meta)
                media.move_track(self.music_dir, t["file_path"], target)
            except Exception as exc:
                log.warning("Could not move %s: %s", t["file_path"], exc)
                continue
            self.place_artist_nfo(target, meta)
            self.db.execute("UPDATE tracks SET file_path = ?, updated_at = ?, tags_rev = ? WHERE video_id = ?",
                            (target.as_posix(), time.time(), TAGS_REV if names_known else t["tags_rev"],
                             t["video_id"]))
            touched.add(Path(current.parts[0]))
            moved += 1
            if meta.loose != is_loose:
                to_loose += meta.loose
            else:
                refoldered += 1
        for artist_dir in touched:
            try:
                media.remove_our_nfo_if_unneeded(self.music_dir, artist_dir)
            except (OSError, ValueError):
                pass
        parts = []
        if to_loose:
            parts.append(f"{to_loose} into their artist folders")
        if moved - to_loose - refoldered:
            parts.append(f"{moved - to_loose - refoldered} into album folders")
        if refoldered:
            parts.append(f"{refoldered} into their first artist's folder")
        if parts:
            self.db.log_event("layout", f"Moved {moved} song{'s' if moved != 1 else ''}: {', '.join(parts)}")
        if retagged:
            self.db.log_event("layout", f"Rewrote the artist tags of {retagged} song{'s' if retagged != 1 else ''} "
                                        "so Jellyfin sees each artist")
        return moved, retagged

    def _target_path(self, meta: TrackMeta, suffix: str) -> Path:
        rel = media.track_relpath(meta, suffix)
        clash = self.db.one("SELECT video_id FROM tracks WHERE file_path = ? AND video_id != ?",
                            (rel.as_posix(), meta.video_id))
        if clash or ((self.music_dir / rel).exists() and not self.db.one(
                "SELECT 1 FROM tracks WHERE file_path = ?", (rel.as_posix(),))):
            rel = rel.with_name(f"{rel.stem} [{meta.video_id}]{suffix}")
        return rel

    def _download_missing(self, netscape: str, gen: str | None, summary: SyncSummary) -> None:
        wanted = self.wanted()
        todo = [r for r in self.db.all(
            "SELECT * FROM tracks WHERE status IN ('pending', 'failed', 'removed') AND attempts < ? "
            "ORDER BY updated_at", (MAX_ATTEMPTS,)) if r["video_id"] in wanted]
        if not todo:
            return
        limit = int(get_option(self.db, "max_downloads_per_run"))
        delay = float(get_option(self.db, "download_delay_seconds"))
        premium = get_option(self.db, "premium_quality") == "1"
        summary.deferred = max(0, len(todo) - limit)
        todo = todo[:limit]

        self.tmp_root.mkdir(parents=True, exist_ok=True)
        cookies_file = self.tmp_root / f"cookies-{os.getpid()}-{threading.get_ident()}.txt"
        fd = os.open(cookies_file, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as fh:
            fh.write(netscape)
        consecutive = 0
        rules = self._layout_rules()
        try:
            for n, t in enumerate(todo, start=1):
                self.progress = {"phase": "Downloading", "done": n - 1, "total": len(todo), "current": t["title"]}
                meta = self.meta_for(t, rules)
                try:
                    rel, _ = produce_track(self.downloader, meta, self.music_dir,
                                           lambda suffix, meta=meta: self._target_path(meta, suffix),
                                           cookies_file, premium=premium, tmp_root=self.tmp_root,
                                           cover_override=self._custom_cover(t["custom_cover"]))
                except Exception as exc:
                    consecutive += 1
                    msg = str(exc).splitlines()[0][:400] if str(exc) else type(exc).__name__
                    self.db.execute("UPDATE tracks SET status = 'failed', attempts = attempts + 1, error = ?, "
                                    "updated_at = ? WHERE video_id = ?", (msg, time.time(), t["video_id"]))
                    summary.failed.append(t["title"])
                    log.warning("Download failed for %s: %s", t["video_id"], msg)
                    if looks_like_auth_error(str(exc)):
                        # Every other download would fail the same way; stop cleanly.
                        self.cookies.record_failure(f"YouTube refused a download: {msg}")
                        summary.errors.append(
                            "YouTube stopped accepting the saved cookies. Downloads are paused until you "
                            "upload fresh ones in Settings.")
                        summary.deferred += len(todo) - n
                        break
                    if consecutive >= MAX_CONSECUTIVE_FAILURES:
                        summary.errors.append(
                            f"Stopped after {consecutive} failures in a row. Last error: {msg}. "
                            "If this keeps happening, your cookies may need refreshing.")
                        summary.deferred += len(todo) - n
                        break
                else:
                    consecutive = 0
                    try:
                        self.place_artist_nfo(rel, meta)
                    except OSError as exc:
                        log.warning("Could not write artist.nfo for %s: %s", rel, exc)
                    self.db.execute(
                        "UPDATE tracks SET status = 'downloaded', file_path = ?, error = NULL, attempts = 0, "
                        "downloaded_at = ?, updated_at = ?, tags_rev = ? WHERE video_id = ?",
                        (rel.as_posix(), time.time(), time.time(), TAGS_REV, t["video_id"]))
                    summary.downloaded += 1
                    summary.downloaded_titles.append(t["title"])
                if delay and n < len(todo):
                    self.sleep(delay)
        finally:
            # yt-dlp writes the refreshed values YouTube sent back into this file.
            try:
                self.cookies.save_refreshed(cookies_file.read_text(), gen)
            except OSError:
                pass
            except Exception:
                log.warning("Could not save refreshed cookies from yt-dlp", exc_info=True)
            cookies_file.unlink(missing_ok=True)
        if summary.downloaded:
            self.db.log_event("download", f"Downloaded {summary.downloaded} tracks")
        if summary.failed:
            self.db.log_event("download", f"{len(summary.failed)} downloads failed", json.dumps(summary.failed))

    # ------------------------------------------------------------ lyrics

    def lyrics_enabled(self) -> bool:
        return get_option(self.db, "lyrics_enabled") == "1"

    @staticmethod
    def lyrics_query(t: Any) -> tuple[str, list[str], str | None, int | None]:
        """What to ask LRCLIB for: title, each artist, the real album and the length.

        The album comes from YouTube Music even when the song is filed loose with no
        album tag (singles, incomplete albums), which Jellyfin can't know. Songs with
        no album at all (music videos) are looked up without one.
        """
        names = parse_names(t["artist_names"]) or ([t["artists"]] if t["artists"] else []) or parse_names(
            t["album_artist_names"]) or ([t["album_artist"]] if t["album_artist"] else [])
        album = t["album"] if t["album"] and t["release_type"] != "none" else None
        return t["title"], names, album, t["duration"]

    def _lyrics_for_track(self, t: Any, replace: bool = False) -> str:
        """Look up one downloaded song and save what LRCLIB has. Returns its lyrics status.

        A lyrics file YTMLS didn't write is never touched. ``replace`` (the track
        page's "Find lyrics again") keeps the current file when nothing better turns up.
        Raises LyricsUnavailable when LRCLIB can't be reached.
        """
        audio_rel = Path(t["file_path"])
        audio = media.ensure_inside(self.music_dir, audio_rel)
        ours = t["lyrics_status"] if t["lyrics_status"] in media.LYRIC_FILE else None
        own_suffix = media.LYRIC_FILE.get(ours or "")
        if any(p.suffix != own_suffix for p in media.lyric_sidecars(audio)):
            status = "own"
        else:
            found = lyrics_mod.find_lyrics(self.lyrics_client, *self.lyrics_query(t),
                                           allow_plain=get_option(self.db, "lyrics_plain") == "1")
            if found is None:
                status = ours if (ours and replace) else "missing"
                if status == "missing":
                    media.remove_lyrics(self.music_dir, audio_rel, ours)
            elif found.kind == lyrics_mod.INSTRUMENTAL:
                media.remove_lyrics(self.music_dir, audio_rel, ours)
                status = lyrics_mod.INSTRUMENTAL
            else:
                if ours and ours != found.kind:
                    media.remove_lyrics(self.music_dir, audio_rel, ours)
                media.write_lyrics(self.music_dir, audio_rel, found.kind, found.text)
                status = found.kind
        self.db.execute("UPDATE tracks SET lyrics_status = ?, lyrics_checked_at = ? WHERE video_id = ?",
                        (status, time.time(), t["video_id"]))
        return status

    def _lyrics_attempt(self, t: Any, replace: bool = False) -> str:
        """One lookup, waiting and trying once more if LRCLIB asks us to slow down."""
        try:
            return self._lyrics_for_track(t, replace)
        except lyrics_mod.RateLimited as exc:
            self.sleep(exc.retry_after)
            return self._lyrics_for_track(t, replace)

    def _mark_lyrics_error(self, video_id: str) -> None:
        self.db.execute("UPDATE tracks SET lyrics_status = 'error', lyrics_checked_at = ? "
                        "WHERE video_id = ? AND (lyrics_status IS NULL OR lyrics_status IN ('missing', 'own', 'error'))",
                        (time.time(), video_id))

    def _fetch_lyrics(self, summary: SyncSummary) -> None:
        """Find lyrics for songs that don't have any yet, a limited number per run.

        Newly downloaded songs come first; songs downloaded before lyrics were turned
        on are filled in over the next runs. Songs LRCLIB had nothing for are asked
        about again after 30 days.
        """
        if not self.lyrics_enabled():
            return
        now = time.time()
        pending_removal = {r["ref"] for r in self.db.all(
            "SELECT ref FROM removals WHERE decision IS NULL AND kind = 'track'")}
        todo = [r for r in self.db.all(
            "SELECT * FROM tracks WHERE status = 'downloaded' AND file_path IS NOT NULL AND ("
            " lyrics_status IS NULL"
            " OR (lyrics_status IN ('missing', 'own') AND lyrics_checked_at < ?)"
            " OR (lyrics_status = 'error' AND lyrics_checked_at < ?)) "
            "ORDER BY lyrics_status IS NOT NULL, downloaded_at DESC",
            (now - LYRICS_RECHECK_SECONDS, now - LYRICS_ERROR_RETRY_SECONDS)) if r["video_id"] not in pending_removal]
        if not todo:
            return
        limit = int(get_option(self.db, "max_lyrics_per_run"))
        summary.lyrics_pending = max(0, len(todo) - limit)
        todo = todo[:limit]
        unavailable = 0
        for n, t in enumerate(todo, start=1):
            self.progress = {"phase": "Fetching lyrics", "done": n - 1, "total": len(todo), "current": t["title"]}
            try:
                status = self._lyrics_attempt(t)
            except lyrics_mod.LyricsUnavailable as exc:
                self._mark_lyrics_error(t["video_id"])
                unavailable += 1
                log.warning("Lyrics lookup failed for %s: %s", t["video_id"], exc)
                if isinstance(exc, lyrics_mod.RateLimited) or unavailable >= LYRICS_MAX_UNAVAILABLE:
                    # LRCLIB is busy or down; leave the rest for the next run.
                    summary.lyrics_pending += len(todo) - n
                    self.db.log_event("lyrics", f"Stopped looking up lyrics for now: {exc}")
                    break
                continue
            except (OSError, ValueError) as exc:  # couldn't write next to the song
                log.warning("Could not save lyrics for %s: %s", t["file_path"], exc)
                self._mark_lyrics_error(t["video_id"])
                continue
            unavailable = 0
            if status in media.LYRIC_FILE:
                summary.lyrics_added += 1
        if summary.lyrics_added:
            n = summary.lyrics_added
            self.db.log_event("lyrics", f"Saved lyrics for {n} song{'s' if n != 1 else ''}"
                                        + (f", {summary.lyrics_pending} left for later runs"
                                           if summary.lyrics_pending else ""))

    def refetch_lyrics(self, video_id: str) -> str:
        """Look a song's lyrics up again right now (the track page's button). Raises SyncBusy."""
        with self.exclusive():
            t = self.db.one("SELECT * FROM tracks WHERE video_id = ?", (video_id,))
            if t is None or t["status"] != "downloaded" or not t["file_path"]:
                raise ValueError("This song isn't downloaded yet.")
            status = self._lyrics_attempt(t, replace=True)
            self.db.log_event("lyrics", f"Looked up lyrics for {t['title']}: {LYRICS_LABELS.get(status, status)}")
            return status

    def search_lyrics(self, track: str, artist: str, album: str | None, duration: int | None) -> list[dict]:
        """Search LRCLIB for the track page. Synced results with a matching length come first."""
        found = [lyrics_mod.describe(c, duration) for c in self.lyrics_client.search(track, artist, album or None)]
        found = [r for r in found if r["id"] is not None and (r["synced"] or r["plain"] or r["instrumental"])]
        found.sort(key=lambda r: (not r["length_matches"], not r["synced"]))
        return found[:25]

    def _track_file(self, video_id: str) -> tuple[Any, Path]:
        t = self.db.one("SELECT * FROM tracks WHERE video_id = ?", (video_id,))
        if t is None or t["status"] != "downloaded" or not t["file_path"]:
            raise ValueError("This song isn't downloaded yet.")
        return t, Path(t["file_path"])

    def use_lyrics(self, video_id: str, lrclib_id: int, kind: str) -> str:
        """Save the LRCLIB entry you picked on the track page, replacing any lyrics file the song has.

        The entry is fetched again by its id, so only what LRCLIB really has gets written.
        Raises SyncBusy, ValueError or LyricsUnavailable.
        """
        if kind not in (lyrics_mod.SYNCED, lyrics_mod.PLAIN, lyrics_mod.INSTRUMENTAL):
            raise ValueError("Pick synced or plain lyrics.")
        with self.exclusive():
            t, rel = self._track_file(video_id)
            entry = self.lyrics_client.get_by_id(lrclib_id)
            found = lyrics_mod.pick(entry, kind) if entry else None
            if found is None:
                raise ValueError("LRCLIB doesn't have those lyrics any more. Search again.")
            for side in media.lyric_sidecars(media.ensure_inside(self.music_dir, rel)):
                side.unlink()
            if found.kind in media.LYRIC_FILE:
                media.write_lyrics(self.music_dir, rel, found.kind, found.text)
            self.db.execute("UPDATE tracks SET lyrics_status = ?, lyrics_checked_at = ? WHERE video_id = ?",
                            (found.kind, time.time(), video_id))
            what = {"synced": "synced lyrics", "plain": "plain lyrics", "instrumental": "instrumental"}[found.kind]
            self.db.log_event("lyrics", f"Chose {what} for {t['title']} from LRCLIB "
                                        f"({entry.get('artistName')} - {entry.get('trackName')})")
            return found.kind

    def clear_lyrics(self, video_id: str) -> None:
        """Delete a song's lyrics files and stop looking them up. Raises SyncBusy or ValueError."""
        with self.exclusive():
            t, rel = self._track_file(video_id)
            for side in media.lyric_sidecars(media.ensure_inside(self.music_dir, rel)):
                side.unlink()
            self.db.execute("UPDATE tracks SET lyrics_status = 'none', lyrics_checked_at = ? WHERE video_id = ?",
                            (time.time(), video_id))
            self.db.log_event("lyrics", f"Removed the lyrics of {t['title']}")

    def lyrics_counts(self) -> dict[str, int]:
        rows = self.db.all("SELECT COALESCE(lyrics_status, 'unchecked') AS s, COUNT(*) AS n FROM tracks "
                           "WHERE status = 'downloaded' GROUP BY s")
        return {r["s"]: r["n"] for r in rows}

    def retry_missing_lyrics(self) -> int:
        return self.db.execute("UPDATE tracks SET lyrics_status = NULL WHERE lyrics_status IN ('missing', 'error')"
                               ).rowcount

    # ------------------------------------------------------------ playlists

    def rewrite_playlists(self) -> None:
        self._write_playlists(SyncSummary())

    def _write_playlists(self, summary: SyncSummary) -> None:
        for p in self.db.all("SELECT id, title, playlist_file FROM library_items "
                             "WHERE kind = 'playlist' AND sync_enabled = 1 AND removed_at IS NULL"):
            entries = [
                (r["file_path"], r["duration"] or -1, f"{r['artists']} - {r['title']}" if r["artists"] else r["title"])
                for r in self.db.all(
                    "SELECT t.file_path, t.duration, t.title, t.artists FROM item_tracks it "
                    "JOIN tracks t ON t.video_id = it.video_id "
                    "WHERE it.item_id = ? AND it.removed_at IS NULL AND t.status = 'downloaded' "
                    "ORDER BY it.position", (p["id"],))
            ]
            try:
                rel = media.write_m3u(self.music_dir, p["title"], p["id"], entries)
                if p["playlist_file"] and p["playlist_file"] != rel.as_posix():
                    # Playlist was renamed on YouTube Music; the old file is just the previous name.
                    media.remove_file(self.music_dir, p["playlist_file"])
            except OSError as exc:
                summary.errors.append(f"Could not write playlist {p['title']}: {exc}"[:300])
                continue
            self.db.execute("UPDATE library_items SET playlist_file = ? WHERE id = ?", (rel.as_posix(), p["id"]))
            summary.playlists_written += 1


class Scheduler:
    """Runs the engine every N hours (from settings) and on demand."""

    def __init__(self, engine: SyncEngine, db: Database):
        self.engine = engine
        self.db = db
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._manual = False
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        self._thread = threading.Thread(target=self._loop, name="ytmls-scheduler", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()

    @property
    def queued(self) -> bool:
        return self._manual

    def trigger_now(self) -> bool:
        if self.engine.running:
            return False
        self._manual = True
        self._wake.set()
        return True

    def next_run_at(self) -> float | None:
        if not self.db.get_setting("ytm_cookies_enc"):
            return None
        last = self.db.one("SELECT MAX(started_at) AS t FROM sync_runs WHERE trigger = 'schedule'")["t"]
        last_any = self.db.one("SELECT MAX(started_at) AS t FROM sync_runs")["t"]
        base = max(filter(None, [last, last_any]), default=None)
        hours = float(get_option(self.db, "sync_interval_hours"))
        return (base + hours * 3600) if base else time.time()

    def _loop(self) -> None:
        # Give the web server a moment to come up before the first run.
        self._stop.wait(30)
        while not self._stop.is_set():
            due = self.next_run_at()
            if self._manual or (due is not None and time.time() >= due):
                trigger = "manual" if self._manual else "schedule"
                self._manual = False
                try:
                    self.engine.run(trigger)
                except SyncBusy:
                    pass
                except Exception:
                    log.exception("Scheduler run crashed")
            elif self.engine.cookies.keepalive_due():
                try:
                    self.engine.keep_alive()
                except Exception:
                    log.exception("Sign-in check crashed")
            self._wake.wait(60)
            self._wake.clear()
