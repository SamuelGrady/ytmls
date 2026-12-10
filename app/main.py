"""Web dashboard and API."""

from __future__ import annotations

import functools
import hashlib
import json
import logging
from contextlib import asynccontextmanager
import secrets
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlsplit

import segno
from fastapi import Body, FastAPI, File, Form, Request, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.concurrency import run_in_threadpool

from . import media, security, tracklist
from .config import Settings, load_settings
from .db import Database
from .downloader import Downloader, YtDlpDownloader
from .library import refresh_library
from .notify import Notifier
from .editor import EditError, MetadataEditor
from .jellyfin import Jellyfin, JellyfinError
from .lyrics import LrclibClient, LyricsUnavailable
from .sync import (DEFAULTS, LYRICS_LABELS, Scheduler, SyncBusy, SyncEngine, SyncSummary, get_option, parse_names,
                   plural)
from .security import LoginThrottle, Session, SessionStore, Vault
from .updater import Fetch, RunPip, Updater
from .ytauth import CookieStore
from .ytm import CookieError, LibrarySource, ReadOnlyYTMusic, parse_cookies

log = logging.getLogger("ytmls")

BASE = Path(__file__).parent
SESSION_COOKIE = "ytmls_session"
PRE_COOKIE = "ytmls_pre"
MAX_COOKIE_UPLOAD = 512 * 1024

MESSAGES = {
    "track_saved": "Saved.",
    "album_saved": "Album saved.",
    "nothing_changed": "Nothing changed.",
    "jellyfin_saved": "Connected to Jellyfin.",
    "jellyfin_removed": "Disconnected from Jellyfin.",
    "jellyfin_refresh": "Jellyfin is rescanning.",
    "cookies_saved": "Cookies saved. YouTube Music is connected.",
    "cookies_removed": "Cookies removed.",
    "password_changed": "Password changed. Other devices were signed out.",
    "2fa_enabled": "Two-factor authentication is on.",
    "2fa_disabled": "Two-factor authentication is off.",
    "sessions_revoked": "Signed out everywhere else.",
    "refreshed": "Library refreshed.",
    "sync_started": "Sync started.",
    "sync_busy": "A sync is already running.",
    "sync_saved": "Saved.",
    "layout_moved": "Saved. Existing songs were moved to match.",
    "singles_later": "Saved. Existing songs will be moved at the start of the next sync.",
    "removals_done": "Done.",
    "push_test": "Test sent.",
    "push_removed": "Device removed.",
    "notify_saved": "Saved.",
    "lyrics_saved": "Saved.",
    "lyrics_on": "Saved. Lyrics are looked up from the next sync on.",
    "lyrics_retry": "Songs without lyrics will be retried on the next sync.",
    "upgrade_queued": "Songs not yet in Premium quality will be upgraded over the next syncs, where YouTube has "
                      "a Premium stream for them.",
    "upgrade_none": "Every song is already in Premium quality.",
    "upgrade_cancelled": "Upgrade stopped.",
    "lyrics_synced": "Saved synced lyrics.",
    "lyrics_plain": "Saved plain lyrics. No synced ones were found.",
    "lyrics_instrumental": "LRCLIB lists this as instrumental.",
    "lyrics_missing": "No lyrics found.",
    "lyrics_own": "This song already has your own lyrics file, so it was left alone.",
    "lyrics_chosen_synced": "Saved synced lyrics.",
    "lyrics_chosen_plain": "Saved plain lyrics.",
    "lyrics_chosen_instrumental": "Marked as instrumental.",
    "lyrics_removed": "Lyrics removed. They won't be looked up again unless you ask.",
    "ytdlp_saved": "Saved.",
    "ytdlp_checking": "Checking for a newer yt-dlp. Reload this page in a minute to see the result.",
    "ytdlp_busy": "A check is already running.",
    "ytdlp_reset": "Went back to the yt-dlp built into the image, and turned automatic updates off.",
}

CSP = (
    "default-src 'self'; script-src 'self'; style-src 'self'; "
    "img-src 'self' data: https://*.googleusercontent.com https://*.ggpht.com https://i.ytimg.com; "
    "connect-src 'self'; frame-ancestors 'none'; form-action 'self'; base-uri 'none'; object-src 'none'"
)


MAX_COVER_UPLOAD = media.MAX_COVER_BYTES
SYNC_BUSY = "A sync is running. Try again when it finishes."
FORM_OVERHEAD = 256 * 1024


def _body_limit(path: str) -> int:
    """Largest request body accepted for a path: cover uploads get room for a
    10 MB image, everything else stays small."""
    parts = path.strip("/").split("/")
    is_cover_form = (len(parts) == 2 and parts[0] == "tracks") or (
        len(parts) == 3 and parts[0] == "items" and parts[2] == "album")
    return (MAX_COVER_UPLOAD if is_cover_form else MAX_COOKIE_UPLOAD) + FORM_OVERHEAD


class LoginRequired(Exception):
    def __init__(self, api: bool):
        self.api = api


class Forbidden(Exception):
    def __init__(self, reason: str, detail: str = ""):
        self.reason = reason
        self.detail = detail


def create_app(
    settings: Settings | None = None,
    ytm_factory: Callable[[str], LibrarySource] | None = None,
    downloader: Downloader | None = None,
    start_scheduler: bool = True,
    push_sender: Callable[..., Any] | None = None,
    lyrics_client: LrclibClient | None = None,
    pypi_fetch: Fetch | None = None,
    run_pip: RunPip | None = None,
) -> FastAPI:
    settings = settings or load_settings()
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    db = Database(settings.db_path)
    vault = Vault(security.load_or_create_key(settings))
    sessions = SessionStore(db, settings)
    throttle = LoginThrottle(db, settings)
    ytm_factory = ytm_factory or ReadOnlyYTMusic
    templates = Jinja2Templates(directory=str(BASE / "templates"))
    templates.env.filters["ago"] = _ago
    # An artist field as typed in the editor: one name per artist, split by ";".
    templates.env.filters["names"] = lambda raw, fallback=None: "; ".join(parse_names(raw)) or fallback or ""
    templates.env.filters["mmss"] = lambda sec: f"{int(sec) // 60}:{int(sec) % 60:02d}" if sec else "?"
    templates.env.filters["until"] = lambda ts: _until(ts) or ""
    templates.env.filters["clock"] = lambda ts: time.strftime("%H:%M", time.localtime(ts))
    templates.env.filters["datetime"] = lambda ts: time.strftime("%Y-%m-%d %H:%M", time.localtime(ts))
    templates.env.globals["asset"] = asset_url

    cookie_store = CookieStore(db, vault)
    engine = SyncEngine(
        db, settings.music_dir, settings.data_dir / "tmp", cookie_store, ytm_factory,
        downloader or YtDlpDownloader(), lyrics_client=lyrics_client,
    )
    updater = Updater(db, settings.data_dir, engine.exclusive, fetch=pypi_fetch, run_pip=run_pip)
    # Before anything imports yt_dlp, so a newer downloaded copy wins over the image's.
    updater.activate()
    scheduler = Scheduler(engine, db, updater)
    notifier = Notifier(db, vault, settings.vapid_subject, sender=push_sender, background=push_sender is None)
    cookie_store.on_expired = notifier.cookies_expired

    jellyfin = Jellyfin(db, vault)
    editor = MetadataEditor(db, engine, settings.music_dir)

    def after_sync(status: str, summary: SyncSummary, error: str | None) -> None:
        if summary.downloaded or summary.relocated or summary.retagged or summary.lyrics_added:
            jellyfin.auto_refresh(delay=5)
        notifier.new_library_items(summary.library_new)
        notifier.sync_finished(status, summary.headline(), summary.detail_lines(include_library=False),
                               len(summary.removals_queued), error,
                               quiet_if_unchanged=db.get_setting("notify_quiet_unchanged") == "1")

    engine.on_finished = after_sync

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        # A run interrupted by a restart would otherwise look like it's still going.
        db.execute("UPDATE sync_runs SET status = 'error', error = 'Interrupted by restart', finished_at = ? "
                   "WHERE status = 'running'", (time.time(),))
        if start_scheduler:
            scheduler.start()
        yield
        scheduler.stop()

    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)
    app.state.engine = engine
    app.state.scheduler = scheduler
    app.state.updater = updater
    app.state.notifier = notifier
    app.state.jellyfin = jellyfin
    app.state.editor = editor
    app.state.db = db
    app.state.settings = settings
    app.state.setup_token = None
    app.mount("/static", StaticFiles(directory=str(BASE / "static")), name="static")

    def has_admin() -> bool:
        return db.one("SELECT 1 FROM users LIMIT 1") is not None

    if not has_admin():
        app.state.setup_token = secrets.token_urlsafe(18)
        log.warning("No admin account yet. Open /setup and enter this setup token: %s", app.state.setup_token)
        print(f"[ytmls] First-run setup token: {app.state.setup_token}", flush=True)

    # ------------------------------------------------------------ helpers

    def client_ip(request: Request) -> str:
        if settings.trust_proxy_headers:
            cf = request.headers.get("cf-connecting-ip")
            if cf:
                return cf.strip()[:64]
            xff = request.headers.get("x-forwarded-for")
            if xff:
                return xff.split(",")[0].strip()[:64]
        return request.client.host if request.client else "unknown"

    def is_https(request: Request) -> bool:
        if request.url.scheme == "https":
            return True
        proto = request.headers.get("x-forwarded-proto", "").split(",")[0].strip().lower()
        return proto == "https" or '"scheme":"https"' in request.headers.get("cf-visitor", "").replace(" ", "")

    def cookie_secure(request: Request) -> bool:
        return settings.cookie_secure if settings.cookie_secure is not None else is_https(request)

    def set_cookie(request: Request, resp: Response, name: str, value: str, max_age: int | None) -> None:
        resp.set_cookie(
            name, value, max_age=max_age, httponly=True, secure=cookie_secure(request),
            samesite="strict", path="/",
        )

    def current_session(request: Request) -> Session | None:
        return sessions.get(request.cookies.get(SESSION_COOKIE))

    def require(request: Request, api: bool = False) -> Session:
        s = current_session(request)
        if s is None or s.stage != "full":
            raise LoginRequired(api)
        return s

    def check_origin(request: Request) -> None:
        origin = request.headers.get("origin")
        if not origin or origin == "null":
            return
        allowed = {request.headers.get("host", "").lower()}
        fwd = request.headers.get("x-forwarded-host")
        if fwd:
            allowed.add(fwd.split(",")[0].strip().lower())
        if settings.public_url:
            allowed.add(urlsplit(settings.public_url).netloc.lower())
        got = urlsplit(origin).netloc.lower()
        if got not in allowed:
            raise Forbidden("origin", f"form posted from {got}, but this server answers as {', '.join(sorted(allowed))}")

    def require_csrf(request: Request, s: Session, token: str | None) -> None:
        check_origin(request)
        if not security.csrf_matches(s.csrf_token, token):
            raise Forbidden("token")

    def require_form(request: Request, csrf_token: str) -> Session:
        s = require(request)
        require_csrf(request, s, csrf_token)
        return s

    def require_api_write(request: Request) -> Session:
        s = require(request, api=True)
        require_csrf(request, s, request.headers.get("x-csrf-token"))
        return s

    async def cover_upload(form) -> bytes | None:
        upload = form.get("cover")
        return await upload.read(MAX_COVER_UPLOAD + 1) if getattr(upload, "filename", None) else None

    def totp_setup(secret: str, username: str, **extra) -> dict[str, Any]:
        qr = segno.make(security.totp_uri(secret, username), error="m").svg_inline(scale=5, dark="#111", light="#fff")
        return {"secret": secret, "qr": qr, **extra}

    def pre_token(request: Request) -> str:
        return request.cookies.get(PRE_COOKIE) or secrets.token_urlsafe(24)

    def require_pre_csrf(request: Request, token: str) -> None:
        check_origin(request)
        cookie = request.cookies.get(PRE_COOKIE)
        if cookie is None:
            raise Forbidden("no_cookie")
        if not security.csrf_matches(cookie, token):
            raise Forbidden("token")

    def render(request: Request, name: str, ctx: dict[str, Any], status: int = 200,
               pre: str | None = None) -> HTMLResponse:
        msg = request.query_params.get("msg")
        ctx.setdefault("notice", MESSAGES.get(msg or ""))
        if ctx.get("s"):
            ctx.setdefault("pending_removals", db.one(
                "SELECT COUNT(*) AS n FROM removals WHERE decision IS NULL")["n"])
        resp = templates.TemplateResponse(request, name, ctx, status_code=status)
        if pre:
            set_cookie(request, resp, PRE_COOKIE, pre, 3600)
        return resp

    def user_row(user_id: int):
        return db.one("SELECT * FROM users WHERE id = ?", (user_id,))

    def start_session(request: Request, user_id: int, stage: str, to: str) -> RedirectResponse:
        old = request.cookies.get(SESSION_COOKIE)
        if old:
            existing = sessions.get(old)
            if existing:
                sessions.delete(existing.token_hash)
        token, _ = sessions.create(user_id, stage, client_ip(request), request.headers.get("user-agent"))
        resp = RedirectResponse(to, status_code=303)
        max_age = security.PENDING_2FA_SECONDS if stage == "pending_2fa" else settings.session_max_days * 86400
        set_cookie(request, resp, SESSION_COOKIE, token, max_age)
        resp.delete_cookie(PRE_COOKIE, path="/")
        return resp

    def do_refresh(testing_upload: bool = False) -> str:
        netscape, gen = cookie_store.load()
        if not netscape:
            raise CookieError("Add your YouTube Music cookies in Settings first.")
        header = parse_cookies(netscape).cookie_header
        try:
            source = ytm_factory(header)
            result = refresh_library(db, source)
            if not result.first_import:
                notifier.new_library_items([e.title for e in result.added])
        except CookieError:
            raise
        except Exception as exc:  # network / auth failures from ytmusicapi
            log.exception("Library refresh failed")
            if not testing_upload:  # a rejected upload is rolled back, not counted against the saved set
                cookie_store.record_failure(f"Reading the library failed: {exc}")
            raise CookieError(
                "YouTube Music rejected the cookies. They may have expired. Export new ones."
            ) from exc
        cookie_store.record_ok()
        engine.save_cookies_from(source, gen)
        return result.summary()

    # ------------------------------------------------------------ middleware & errors

    @app.middleware("http")
    async def headers_mw(request: Request, call_next):
        length = request.headers.get("content-length")
        if length and length.isdigit() and int(length) > _body_limit(request.url.path):
            return Response("Request too large", status_code=413)
        resp = await call_next(request)
        resp.headers["Content-Security-Policy"] = CSP
        resp.headers["X-Content-Type-Options"] = "nosniff"
        resp.headers["X-Frame-Options"] = "DENY"
        resp.headers["Referrer-Policy"] = "no-referrer"
        resp.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
        resp.headers["Cross-Origin-Opener-Policy"] = "same-origin"
        if is_https(request):
            resp.headers["Strict-Transport-Security"] = "max-age=31536000"
        if not request.url.path.startswith("/static"):
            resp.headers["Cache-Control"] = "no-store"
        elif request.query_params.get("v"):
            # Versioned URL (see asset_url): the content behind it never changes.
            resp.headers["Cache-Control"] = "public, max-age=31536000, immutable"
        else:
            # Unversioned: browsers and Cloudflare must check back, so an update shows up at once.
            resp.headers["Cache-Control"] = "no-cache"
        return resp

    @app.exception_handler(LoginRequired)
    async def _login_required(request: Request, exc: LoginRequired):
        if exc.api:
            return JSONResponse({"error": "not signed in"}, status_code=401)
        target = "/setup" if not has_admin() else "/login"
        return RedirectResponse(target, status_code=303)

    @app.exception_handler(Forbidden)
    async def _forbidden(request: Request, exc: Forbidden):
        if exc.reason == "no_cookie":
            if settings.cookie_secure and not is_https(request):
                why = ("This page was opened over http, but YTMLS_COOKIE_SECURE is true, so the security "
                       "cookie only works over https. Use the https address or set YTMLS_COOKIE_SECURE=auto.")
            else:
                why = "Your browser didn't send the security cookie. Allow cookies for this site and reload."
        elif exc.reason == "origin":
            why = (f"The form came from an unexpected address ({exc.detail}). If you use a tunnel or proxy, "
                   "set YTMLS_PUBLIC_URL to that address.")
        else:
            why = "The form expired. Reload the page and try again."
        log.warning("Rejected %s %s: %s %s", request.method, request.url.path, exc.reason, exc.detail)
        back = request.url.path if request.url.path in {"/login", "/setup"} else "/"
        return templates.TemplateResponse(request, "forbidden.html", {"why": why, "back": back}, status_code=403)

    # ------------------------------------------------------------ public

    @app.get("/healthz")
    def healthz():
        return {"ok": True}

    @app.get("/setup")
    def setup_page(request: Request):
        if has_admin():
            return RedirectResponse("/login", status_code=303)
        pre = pre_token(request)
        return render(request, "setup.html", {"pre": pre}, pre=pre)

    @app.post("/setup")
    def setup_submit(
        request: Request,
        pre: str = Form(""),
        setup_token: str = Form(""),
        username: str = Form(""),
        password: str = Form(""),
        confirm: str = Form(""),
    ):
        require_pre_csrf(request, pre)
        if has_admin():
            return RedirectResponse("/login", status_code=303)
        ip = client_ip(request)
        if reason := throttle.blocked_reason(ip):
            return render(request, "setup.html", {"pre": pre, "error": reason}, 429)
        error = None
        if not security.csrf_matches(app.state.setup_token, setup_token.strip()):
            throttle.record(ip, False)
            error = "Setup token is incorrect. Find it in the container logs."
        elif not (username := username.strip()) or len(username) > 64:
            error = "Choose a username (up to 64 characters)."
        else:
            error = security.password_problem(password, confirm)
        if error:
            return render(request, "setup.html", {"pre": pre, "error": error, "username": username}, 400)
        cur = db.execute(
            "INSERT INTO users(username, password_hash, created_at) VALUES(?, ?, ?)",
            (username, security.hash_password(password), time.time()),
        )
        app.state.setup_token = None
        db.log_event("security", f"Admin account '{username}' created")
        return start_session(request, cur.lastrowid, "full", "/settings")

    @app.get("/login")
    def login_page(request: Request):
        if not has_admin():
            return RedirectResponse("/setup", status_code=303)
        s = current_session(request)
        if s and s.stage == "full":
            return RedirectResponse("/", status_code=303)
        pre = pre_token(request)
        return render(request, "login.html", {"pre": pre}, pre=pre)

    @app.post("/login")
    def login_submit(request: Request, pre: str = Form(""), username: str = Form(""), password: str = Form("")):
        require_pre_csrf(request, pre)
        ip = client_ip(request)
        if reason := throttle.blocked_reason(ip):
            return render(request, "login.html", {"pre": pre, "error": reason}, 429)
        row = db.one("SELECT * FROM users WHERE username = ?", (username.strip(),))
        if not security.verify_password(row["password_hash"] if row else None, password[:1024]):
            throttle.record(ip, False)
            log.warning("Failed sign-in from %s", ip)
            return render(request, "login.html", {"pre": pre, "error": "Incorrect username or password."}, 401)
        if row["totp_enabled"]:
            return start_session(request, row["id"], "pending_2fa", "/login/2fa")
        throttle.record(ip, True)
        db.log_event("security", f"Signed in from {ip}")
        return start_session(request, row["id"], "full", "/")

    @app.get("/login/2fa")
    def twofa_page(request: Request):
        s = current_session(request)
        if s is None or s.stage != "pending_2fa":
            return RedirectResponse("/login", status_code=303)
        return render(request, "twofa.html", {"csrf": s.csrf_token})

    @app.post("/login/2fa")
    def twofa_submit(request: Request, csrf_token: str = Form(""), code: str = Form("")):
        s = current_session(request)
        if s is None or s.stage != "pending_2fa":
            return RedirectResponse("/login", status_code=303)
        require_csrf(request, s, csrf_token)
        ip = client_ip(request)
        if reason := throttle.blocked_reason(ip):
            sessions.delete(s.token_hash)
            return render(request, "login.html", {"pre": pre_token(request), "error": reason}, 429)
        row = user_row(s.user_id)
        step = security.verify_totp(vault.decrypt(row["totp_secret_enc"]), code, row["totp_last_step"])
        if step is None:
            throttle.record(ip, False)
            return render(request, "twofa.html", {"csrf": s.csrf_token, "error": "That code didn't work."}, 401)
        db.execute("UPDATE users SET totp_last_step = ? WHERE id = ?", (step, row["id"]))
        throttle.record(ip, True)
        db.log_event("security", f"Signed in with two-factor from {ip}")
        return start_session(request, row["id"], "full", "/")

    @app.post("/logout")
    def logout(request: Request, csrf_token: str = Form("")):
        s = current_session(request)
        if s:
            require_csrf(request, s, csrf_token)
            sessions.delete(s.token_hash)
        resp = RedirectResponse("/login", status_code=303)
        resp.delete_cookie(SESSION_COOKIE, path="/")
        return resp

    # ------------------------------------------------------------ dashboard

    @app.get("/")
    def library_page(request: Request):
        s = require(request)
        items = db.all(
            "SELECT li.*, COUNT(it.video_id) AS known, COUNT(CASE WHEN t.status = 'downloaded' THEN 1 END) AS downloaded "
            "FROM library_items li LEFT JOIN item_tracks it ON it.item_id = li.id AND it.removed_at IS NULL "
            "LEFT JOIN tracks t ON t.video_id = it.video_id GROUP BY li.id "
            "ORDER BY li.removed_at IS NOT NULL, li.kind DESC, li.title COLLATE NOCASE")
        last = db.get_setting("library_last_refresh")
        return render(request, "library.html", {
            "s": s, "items": items, "csrf": s.csrf_token,
            "last_refresh": float(last) if last else None,
            "status": sync_status(),
            "folder_problem": media.folder_problem(settings.music_dir),
            "has_cookies": db.get_setting("ytm_cookies_enc") is not None,
            "new_count": sum(1 for i in items if not i["reviewed"] and i["removed_at"] is None),
            "error": request.query_params.get("error") == "refresh" and db.get_setting("last_refresh_error"),
        })

    @app.post("/library/refresh")
    def library_refresh(request: Request, csrf_token: str = Form("")):
        require_form(request, csrf_token)
        try:
            do_refresh()
        except CookieError as exc:
            db.set_setting("last_refresh_error", str(exc))
            return RedirectResponse("/?error=refresh", status_code=303)
        return RedirectResponse("/?msg=refreshed", status_code=303)

    @app.post("/api/items/{item_id}/sync")
    def api_toggle(request: Request, item_id: str, payload: dict = Body(...)):
        require_api_write(request)
        enabled = bool(payload.get("enabled"))
        row = db.one("SELECT title, sync_enabled FROM library_items WHERE id = ?", (item_id,))
        if row is None:
            return JSONResponse({"error": "not found"}, status_code=404)
        db.execute("UPDATE library_items SET sync_enabled = ?, reviewed = 1 WHERE id = ?", (int(enabled), item_id))
        if bool(row["sync_enabled"]) != enabled:
            db.log_event("selection", f"{'Sync turned on' if enabled else 'Sync turned off'}: {row['title']}")
        return {"id": item_id, "enabled": enabled}

    @app.post("/api/items/review-all")
    def api_review_all(request: Request):
        require_api_write(request)
        db.execute("UPDATE library_items SET reviewed = 1 WHERE reviewed = 0")
        return {"ok": True}

    # ------------------------------------------------------------ sync

    def sync_status() -> dict[str, Any]:
        last = db.one("SELECT * FROM sync_runs WHERE status != 'running' ORDER BY id DESC LIMIT 1")
        last_summary = SyncSummary.from_json(last["summary"]) if last else None
        headline = last_summary.headline() if last_summary else None
        return {
            "running": engine.running or scheduler.queued,
            "progress": dict(engine.progress),
            "last_run": {"finished_at": last["finished_at"], "status": last["status"], "headline": headline,
                         "error": last["error"]} if last else None,
            "next_run": scheduler.next_run_at(),
            "pending_removals": db.one("SELECT COUNT(*) AS n FROM removals WHERE decision IS NULL")["n"],
            "pending_upgrades": db.one("SELECT COUNT(*) AS n FROM tracks WHERE upgrade_queued = 1")["n"]
            if engine.premium_on() else 0,
        }

    @app.post("/sync/now")
    def sync_now(request: Request, csrf_token: str = Form("")):
        require_form(request, csrf_token)
        started = scheduler.trigger_now()
        return RedirectResponse(f"/?msg={'sync_started' if started else 'sync_busy'}", status_code=303)

    @app.get("/api/status")
    def api_status(request: Request):
        require(request, api=True)
        st = sync_status()
        st["last_run_ago"] = _ago(st["last_run"]["finished_at"]) if st["last_run"] else None
        st["next_run_in"] = _until(st["next_run"])
        return st

    @app.get("/items/{item_id}")
    def item_page(request: Request, item_id: str):
        s = require(request)
        item = db.one("SELECT * FROM library_items WHERE id = ?", (item_id,))
        if item is None:
            return Response("Not found", status_code=404)
        tracks = db.all(
            "SELECT t.*, it.position, it.removed_at AS link_removed FROM item_tracks it "
            "JOIN tracks t ON t.video_id = it.video_id WHERE it.item_id = ? "
            "ORDER BY it.removed_at IS NOT NULL, it.position", (item_id,))
        first = next((t for t in tracks if not t["link_removed"]), None)
        album = {"album": first["album"], "album_artist": first["album_artist"],
                 "album_artist_names": first["album_artist_names"], "year": first["year"]} \
            if first else {"album": item["title"], "album_artist": item["subtitle"], "album_artist_names": None,
                           "year": item["year"]}
        error = db.get_setting("last_edit_error") if request.query_params.get("error") == "edit" else None
        return render(request, "item.html", {"s": s, "csrf": s.csrf_token, "item": item, "tracks": tracks,
                                             "album": album, "error": error})

    @app.post("/tracks/{video_id}/retry")
    def track_retry(request: Request, video_id: str, csrf_token: str = Form(""), back: str = Form("/")):
        require_form(request, csrf_token)
        db.execute("UPDATE tracks SET attempts = 0, status = 'pending', error = NULL WHERE video_id = ? "
                   "AND status = 'failed'", (video_id,))
        target = back if back.startswith(("/items/", "/tracks?")) or back == "/tracks" else "/"
        return RedirectResponse(target, status_code=303)

    @app.get("/removals")
    def removals_page(request: Request):
        s = require(request)
        pending = db.all("SELECT * FROM removals WHERE decision IS NULL ORDER BY created_at, title")
        decided = db.all("SELECT * FROM removals WHERE decision IS NOT NULL ORDER BY decided_at DESC LIMIT 50")
        return render(request, "removals.html", {"s": s, "csrf": s.csrf_token, "pending": pending,
                                                 "decided": decided})

    @app.post("/removals/decide")
    def removals_decide(request: Request, csrf_token: str = Form(""), action: str = Form(""),
                        ids: list[int] = Form(default_factory=list)):
        require_form(request, csrf_token)
        if action not in {"delete", "keep"}:
            return RedirectResponse("/removals", status_code=303)
        deleted = 0
        for rid in ids[:5000]:
            if engine.decide_removal(rid, delete=(action == "delete")) == "deleted":
                deleted += 1
        if deleted:
            jellyfin.auto_refresh()
        return RedirectResponse("/removals?msg=removals_done", status_code=303)

    @app.post("/settings/sync")
    def settings_sync(request: Request, csrf_token: str = Form(""), interval: str = Form("6"),
                      premium: str = Form(""), max_per_run: str = Form("200"),
                      singles: str = Form(""), incomplete: str = Form("")):
        s = require_form(request, csrf_token)
        try:
            hours = min(48.0, max(1.0, float(interval)))
            per_run = min(2000, max(1, int(max_per_run)))
        except ValueError:
            return render(request, "settings.html", settings_ctx(request, s, sync_error="Enter numbers for the interval "
                                                                    "and the per-run limit."), 400)
        db.set_setting("sync_interval_hours", f"{hours:g}")
        db.set_setting("premium_quality", "1" if premium else "0")
        if not premium:
            db.set_setting("premium_fallback", None)
        db.set_setting("max_downloads_per_run", str(per_run))
        before = (get_option(db, "singles_loose"), get_option(db, "incomplete_loose"))
        db.set_setting("singles_loose", "1" if singles else "0")
        db.set_setting("incomplete_loose", "1" if incomplete else "0")
        db.log_event("settings", f"Sync settings: every {hours:g}h, "
                                 f"Premium quality {'on' if premium else 'off'}, up to {per_run} downloads per run, "
                                 f"singles {'kept out of Albums' if singles else 'in album folders'}, "
                                 f"incomplete albums {'hidden' if incomplete else 'shown'}")
        msg = "sync_saved"
        if before != ("1" if singles else "0", "1" if incomplete else "0"):
            try:
                moved = engine.relayout()
            except SyncBusy:
                msg = "singles_later"
            else:
                msg = "layout_moved" if moved else "sync_saved"
                if moved:
                    jellyfin.auto_refresh()
        return RedirectResponse(f"/settings?msg={msg}#sync", status_code=303)

    @app.post("/settings/quality/upgrade")
    def settings_quality_upgrade(request: Request, csrf_token: str = Form("")):
        require_form(request, csrf_token)
        if not engine.premium_on():
            return RedirectResponse("/settings#sync", status_code=303)
        n = engine.queue_upgrades()
        if n:
            db.log_event("settings", f"Asked to upgrade {plural(n, 'song')} to Premium quality")
        return RedirectResponse(f"/settings?msg={'upgrade_queued' if n else 'upgrade_none'}#sync", status_code=303)

    @app.post("/settings/quality/cancel")
    def settings_quality_cancel(request: Request, csrf_token: str = Form("")):
        require_form(request, csrf_token)
        n = engine.cancel_upgrades()
        if n:
            db.log_event("settings", f"Stopped the upgrade to Premium quality ({plural(n, 'song')} left)")
        return RedirectResponse("/settings?msg=upgrade_cancelled#sync", status_code=303)

    @app.post("/settings/lyrics")
    def settings_lyrics(request: Request, csrf_token: str = Form(""), enabled: str = Form(""),
                        plain: str = Form("")):
        require_form(request, csrf_token)
        was_on = engine.lyrics_enabled()
        db.set_setting("lyrics_enabled", "1" if enabled else "0")
        db.set_setting("lyrics_plain", "1" if plain else "0")
        db.log_event("settings", f"Lyrics from LRCLIB {'on' if enabled else 'off'}"
                                 + (f", plain lyrics {'saved' if plain else 'skipped'} when there are no synced ones"
                                    if enabled else ""))
        return RedirectResponse(f"/settings?msg={'lyrics_on' if enabled and not was_on else 'lyrics_saved'}#lyrics",
                                status_code=303)

    @app.post("/settings/lyrics/retry")
    def settings_lyrics_retry(request: Request, csrf_token: str = Form("")):
        require_form(request, csrf_token)
        n = engine.retry_missing_lyrics()
        db.log_event("lyrics", f"Asked to look up lyrics again for {plural(n, 'song')}")
        return RedirectResponse("/settings?msg=lyrics_retry#lyrics", status_code=303)

    @app.post("/settings/ytdlp")
    def settings_ytdlp(request: Request, csrf_token: str = Form(""), auto: str = Form(""), nightly: str = Form("")):
        require_form(request, csrf_token)
        db.set_setting("ytdlp_auto_update", "1" if auto else "0")
        db.set_setting("ytdlp_nightly", "1" if nightly else "0")
        db.log_event("settings", f"Automatic yt-dlp updates {'on' if auto else 'off'}"
                                 + (", nightly builds" if auto and nightly else ""))
        return RedirectResponse("/settings?msg=ytdlp_saved#ytdlp", status_code=303)

    @app.post("/settings/ytdlp/update")
    def settings_ytdlp_update(request: Request, csrf_token: str = Form("")):
        require_form(request, csrf_token)
        started = updater.check_in_background()
        return RedirectResponse(f"/settings?msg={'ytdlp_checking' if started else 'ytdlp_busy'}#ytdlp",
                                status_code=303)

    @app.post("/settings/ytdlp/reset")
    def settings_ytdlp_reset(request: Request, csrf_token: str = Form("")):
        s = require_form(request, csrf_token)
        try:
            updater.reset()
        except SyncBusy:
            return render(request, "settings.html", settings_ctx(request, s, ytdlp_error=SYNC_BUSY), 409)
        # Otherwise the next check would install the newest version again.
        db.set_setting("ytdlp_auto_update", "0")
        return RedirectResponse("/settings?msg=ytdlp_reset#ytdlp", status_code=303)

    # ------------------------------------------------------------ push notifications

    @app.get("/sw.js")
    def service_worker():
        resp = Response((BASE / "static" / "sw.js").read_text(), media_type="text/javascript")
        resp.headers["Service-Worker-Allowed"] = "/"
        return resp

    @app.get("/api/push/key")
    def push_key(request: Request):
        require(request, api=True)
        return {"key": notifier.public_key()}

    @app.post("/api/push/subscribe")
    def push_subscribe(request: Request, payload: dict = Body(...)):
        require_api_write(request)
        label = str(payload.get("label") or _device_label(request.headers.get("user-agent", "")))
        try:
            notifier.subscribe(payload.get("subscription") or {}, label)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        db.log_event("settings", f"Notifications turned on for {label}")
        return {"ok": True}

    @app.post("/api/push/unsubscribe")
    def push_unsubscribe(request: Request, payload: dict = Body(...)):
        require_api_write(request)
        notifier.unsubscribe(endpoint=str(payload.get("endpoint") or ""))
        return {"ok": True}

    @app.post("/settings/push/remove")
    def push_remove(request: Request, csrf_token: str = Form(""), sub_id: int = Form(0)):
        require_form(request, csrf_token)
        notifier.unsubscribe(sub_id=sub_id)
        db.log_event("settings", "Removed a device from notifications")
        return RedirectResponse("/settings?msg=push_removed#notifications", status_code=303)

    @app.post("/settings/push/test")
    def push_test(request: Request, csrf_token: str = Form("")):
        require_form(request, csrf_token)
        notifier.send("YTMLS test", "Notifications are working.", "/settings#notifications", tag="ytmls-test")
        return RedirectResponse("/settings?msg=push_test#notifications", status_code=303)

    @app.post("/settings/notifications")
    def notify_settings(request: Request, csrf_token: str = Form(""), quiet: str = Form("")):
        require_form(request, csrf_token)
        db.set_setting("notify_quiet_unchanged", "1" if quiet else "0")
        return RedirectResponse("/settings?msg=notify_saved#notifications", status_code=303)

    # ------------------------------------------------------------ metadata editor

    @app.get("/tracks")
    def tracks_page(request: Request):
        s = require(request)
        view = tracklist.load(db, tracklist.TrackQuery.from_params(request.query_params))
        return render(request, "tracks.html", {"s": s, "csrf": s.csrf_token, "v": view, "tq": view.query,
                                               "T": tracklist, "here": str(request.url.path) + (
                                                   f"?{request.url.query}" if request.url.query else "")})

    @app.get("/tracks/{video_id}")
    def track_page(request: Request, video_id: str, error: str | None = None):
        return track_view(request, video_id, error)

    def track_view(request: Request, video_id: str, error: str | None = None,
                   search: dict[str, str] | None = None, results: list[dict] | None = None):
        s = require(request)
        t = db.one("SELECT * FROM tracks WHERE video_id = ?", (video_id,))
        if t is None:
            return Response("Not found", status_code=404)
        items = db.all("SELECT li.id, li.title, li.kind FROM item_tracks it JOIN library_items li ON li.id = it.item_id "
                       "WHERE it.video_id = ? AND it.removed_at IS NULL", (video_id,))
        lyrics_text = None
        if t["file_path"] and t["lyrics_status"] in ("synced", "plain", "own"):
            try:
                audio = media.ensure_inside(settings.music_dir, Path(t["file_path"]))
                side = next(iter(media.lyric_sidecars(audio)), None)
                lyrics_text = side.read_text(encoding="utf-8", errors="replace")[:20000] if side else None
            except (OSError, ValueError):
                lyrics_text = None
        return render(request, "track.html", {"s": s, "csrf": s.csrf_token, "t": t, "items": items,
                                              "error": error, "back": request.query_params.get("back"),
                                              "lyrics_on": engine.lyrics_enabled(),
                                              "lyrics_label": LYRICS_LABELS.get(t["lyrics_status"] or "",
                                                                                "not looked up yet"),
                                              "lyrics_text": lyrics_text,
                                              "lyrics_search": search or {
                                                  "track": t["title"], "artist": (parse_names(t["artist_names"])
                                                                                  or [t["artists"] or ""])[0],
                                                  "album": "" if t["release_type"] == "none" else (t["album"] or "")},
                                              "lyrics_results": results})

    @app.get("/tracks/{video_id}/lyrics/search")
    def track_lyrics_search(request: Request, video_id: str, track: str = "", artist: str = "", album: str = ""):
        require(request)
        t = db.one("SELECT duration FROM tracks WHERE video_id = ?", (video_id,))
        if t is None:
            return Response("Not found", status_code=404)
        search = {"track": track.strip()[:300], "artist": artist.strip()[:300], "album": album.strip()[:300]}
        if not search["track"]:
            return track_view(request, video_id, error="Enter a title to search for.", search=search)
        try:
            results = engine.search_lyrics(search["track"], search["artist"], search["album"], t["duration"])
        except LyricsUnavailable as exc:
            return track_view(request, video_id, error=f"Couldn't search LRCLIB: {exc}", search=search)
        return track_view(request, video_id, search=search, results=results)

    def lyrics_action(request: Request, video_id: str, action: Callable[[], Any], lookup: str, file: str):
        """Run a lyrics change for the track page. Returns (result, None) or (None, the page with the error)."""
        try:
            return action(), None
        except SyncBusy:
            error = SYNC_BUSY
        except LyricsUnavailable as exc:
            error = f"{lookup}: {exc}"
        except ValueError as exc:
            error = str(exc)
        except OSError as exc:
            error = f"{file}: {exc.strerror or exc}"
        return None, track_view(request, video_id, error=error)

    @app.post("/tracks/{video_id}/lyrics/use")
    def track_lyrics_use(request: Request, video_id: str, csrf_token: str = Form(""), lrclib_id: int = Form(0),
                         kind: str = Form("")):
        require_form(request, csrf_token)
        status, page = lyrics_action(request, video_id, lambda: engine.use_lyrics(video_id, lrclib_id, kind),
                                     "Couldn't fetch those lyrics", "Couldn't save the lyrics file")
        if page:
            return page
        jellyfin.auto_refresh()
        return RedirectResponse(f"/tracks/{quote(video_id)}?msg=lyrics_chosen_{status}#lyrics", status_code=303)

    @app.post("/tracks/{video_id}/lyrics/remove")
    def track_lyrics_remove(request: Request, video_id: str, csrf_token: str = Form("")):
        require_form(request, csrf_token)
        _, page = lyrics_action(request, video_id, lambda: engine.clear_lyrics(video_id),
                                "Couldn't reach LRCLIB", "Couldn't delete the lyrics file")
        if page:
            return page
        jellyfin.auto_refresh()
        return RedirectResponse(f"/tracks/{quote(video_id)}?msg=lyrics_removed#lyrics", status_code=303)

    @app.post("/tracks/{video_id}/lyrics")
    def track_lyrics(request: Request, video_id: str, csrf_token: str = Form("")):
        require_form(request, csrf_token)
        status, page = lyrics_action(request, video_id, lambda: engine.refetch_lyrics(video_id),
                                     "Couldn't look up lyrics", "Couldn't save the lyrics file")
        if page:
            return page
        if status in ("synced", "plain"):
            jellyfin.auto_refresh()
        return RedirectResponse(f"/tracks/{quote(video_id)}?msg=lyrics_{status}", status_code=303)

    @app.post("/tracks/{video_id}")
    async def track_save(request: Request, video_id: str):
        s = require(request)
        form = await request.form()
        require_csrf(request, s, str(form.get("csrf_token") or ""))
        raw = {k: str(form.get(k) or "") for k in ("title", "artists", "album", "album_artist", "track_number", "year")}
        cover = await cover_upload(form)
        reset = form.get("reset_cover") == "1"
        try:
            result = await run_in_threadpool(editor.edit_track, video_id, raw, cover, reset)
        except EditError as exc:
            return track_page(request, video_id, error=str(exc))
        except SyncBusy:
            return track_page(request, video_id, error=SYNC_BUSY)
        if result.changed:
            jellyfin.auto_refresh()
        msg = "track_saved" if result.changed else "nothing_changed"
        return RedirectResponse(f"/tracks/{quote(video_id)}?msg={msg}", status_code=303)

    @app.post("/items/{item_id}/album")
    async def album_save(request: Request, item_id: str):
        s = require(request)
        form = await request.form()
        require_csrf(request, s, str(form.get("csrf_token") or ""))
        raw = {k: str(form.get(k) or "") for k in ("album", "album_artist", "year")}
        cover = await cover_upload(form)
        target = f"/items/{quote(item_id)}"
        try:
            changed = await run_in_threadpool(editor.edit_album, item_id, raw, cover)
        except (EditError, SyncBusy) as exc:
            db.set_setting("last_edit_error", str(exc) if isinstance(exc, EditError)
                           else SYNC_BUSY)
            return RedirectResponse(f"{target}?error=edit", status_code=303)
        if changed:
            jellyfin.auto_refresh()
        return RedirectResponse(f"{target}?msg={'album_saved' if changed else 'nothing_changed'}", status_code=303)

    @app.get("/covers/{video_id}")
    def cover_image(request: Request, video_id: str):
        require(request)
        t = db.one("SELECT custom_cover, file_path, status FROM tracks WHERE video_id = ?", (video_id,))
        data = None
        if t and t["custom_cover"]:
            try:
                data = (engine.covers_dir / t["custom_cover"]).read_bytes()
            except OSError:
                data = None
        if data is None and t and t["file_path"] and t["status"] == "downloaded":
            got = media.read_cover(media.ensure_inside(settings.music_dir, Path(t["file_path"])))
            data = got[0] if got else None
        mime = media.sniff_image(data) if data else None
        if not mime:
            return Response(status_code=404)
        return Response(data, media_type=mime, headers={"Cache-Control": "private, max-age=60"})

    # ------------------------------------------------------------ jellyfin

    @app.post("/settings/jellyfin")
    def jellyfin_save(request: Request, csrf_token: str = Form(""), url: str = Form(""), api_key: str = Form(""),
                      auto: str = Form("")):
        s = require_form(request, csrf_token)
        try:
            jellyfin.save(url, api_key.strip() or None)
            if not db.get_setting("jellyfin_key_enc"):
                raise JellyfinError("Enter an API key (Jellyfin Dashboard → API Keys).")
            version = jellyfin.test()
        except JellyfinError as exc:
            return render(request, "settings.html", settings_ctx(request, s, jf_error=str(exc)), 400)
        db.set_setting("jellyfin_auto", "1" if auto else "0")
        db.log_event("settings", f"Connected to Jellyfin ({version})")
        return RedirectResponse("/settings?msg=jellyfin_saved#jellyfin", status_code=303)

    @app.post("/settings/jellyfin/refresh")
    def jellyfin_refresh(request: Request, csrf_token: str = Form("")):
        require_form(request, csrf_token)
        jellyfin.refresh_now()
        return RedirectResponse("/settings?msg=jellyfin_refresh#jellyfin", status_code=303)

    @app.post("/settings/jellyfin/remove")
    def jellyfin_remove(request: Request, csrf_token: str = Form("")):
        require_form(request, csrf_token)
        jellyfin.clear()
        db.log_event("settings", "Disconnected Jellyfin")
        return RedirectResponse("/settings?msg=jellyfin_removed#jellyfin", status_code=303)

    @app.get("/history")
    def history_page(request: Request, kind: str = "all", before: int | None = None):
        s = require(request)
        kinds = HISTORY_FILTERS.get(kind)
        if kinds is None:
            kind, kinds = "all", []
        where, params = [], []
        if kinds:
            where.append(f"kind IN ({','.join('?' for _ in kinds)})")
            params += kinds
        if before:
            where.append("id < ?")
            params.append(before)
        sql = "SELECT * FROM events" + (" WHERE " + " AND ".join(where) if where else "")
        rows = db.all(sql + " ORDER BY id DESC LIMIT ?", (*params, HISTORY_PAGE + 1))
        more = len(rows) > HISTORY_PAGE
        rows = rows[:HISTORY_PAGE]
        days: list[dict[str, Any]] = []
        for r in rows:
            label = _day_label(r["ts"])
            if not days or days[-1]["label"] != label:
                days.append({"label": label, "events": []})
            days[-1]["events"].append(_event_view(r))
        return render(request, "history.html", {
            "s": s, "csrf": s.csrf_token, "days": days, "kind": kind, "filters": list(HISTORY_FILTERS),
            "older": rows[-1]["id"] if more and rows else None,
        })

    # ------------------------------------------------------------ settings

    def security_checklist(request: Request, user) -> list[dict[str, Any]]:
        https = is_https(request)
        access = bool(request.headers.get("cf-access-authenticated-user-email")
                      or request.cookies.get("CF_Authorization"))
        separate_key = bool(settings.secret_key) or bool(
            settings.secret_key_file and not settings.secret_key_file.is_relative_to(settings.data_dir))
        return [
            {"ok": bool(user["totp_enabled"]), "label": "Two-factor authentication is on",
             "fix": "Turn it on above."},
            {"ok": https, "label": "You're connected over HTTPS",
             "fix": "Use your Cloudflare Tunnel address, not plain http."},
            {"ok": access, "label": "Cloudflare Access protects this page",
             "fix": "Add a Cloudflare Access application for this hostname (Zero Trust → Access → Applications).", "optional": True},
            {"ok": bool(settings.public_url), "label": "YTMLS_PUBLIC_URL is set",
             "fix": "Set it in compose.yaml to your tunnel address."},
            {"ok": settings.cookie_secure is not False, "label": "Cookies are only sent over HTTPS",
             "fix": "Remove YTMLS_COOKIE_SECURE=false (use auto or true)."},
            {"ok": settings.trust_proxy_headers, "label": "Lockouts see the real visitor IP",
             "fix": "Set YTMLS_TRUST_PROXY_HEADERS=true and keep the port bound to 127.0.0.1 (or unpublished)."},
            {"ok": separate_key, "label": "Encryption key is kept outside the data folder",
             "fix": "Set YTMLS_SECRET_KEY_FILE to a Docker secret so backups of /data don't include it.", "optional": True},
        ]

    def settings_ctx(request: Request, s: Session, **extra) -> dict[str, Any]:
        row = user_row(s.user_id)
        cfg = db.all_settings()

        def ts(key: str) -> float | None:
            return float(cfg.get(key) or 0) or None

        ctx = {
            "s": s, "csrf": s.csrf_token, "user": row,
            "has_cookies": "ytm_cookies_enc" in cfg,
            "cookies_saved_at": ts("ytm_cookies_saved_at"),
            "cookies_expiry": ts("ytm_cookies_expiry"),
            "ytm_status": cfg.get("ytm_status"),
            "cookies_refreshed_at": ts("ytm_cookies_refreshed_at"),
            "ytm_last_check": ts("ytm_last_check"),
            "ytm_last_error": cfg.get("ytm_last_error"),
            "ytm_fail_streak": int(cfg.get("ytm_fail_streak") or 0),
            "other_sessions": sessions.count_for_user(s.user_id) - 1,
            "sync": {k: cfg.get(k, v) for k, v in DEFAULTS.items()},
            "lyrics_counts": engine.lyrics_counts(),
            "quality_counts": engine.quality_counts(),
            "premium_fallback": bool(cfg.get("premium_fallback")),
            "ytdlp": updater.status(),
            "push_subs": notifier.subscriptions(),
            "notify_quiet": cfg.get("notify_quiet_unchanged") == "1",
            "jellyfin_url": cfg.get("jellyfin_url"),
            "jellyfin_has_key": "jellyfin_key_enc" in cfg,
            "jellyfin_auto": cfg.get("jellyfin_auto") != "0",
            "jellyfin_last": json.loads(cfg.get("jellyfin_last_refresh") or "null"),
            "checklist": security_checklist(request, row),
        }
        ctx.update(extra)
        return ctx

    @app.get("/settings")
    def settings_page(request: Request):
        s = require(request)
        return render(request, "settings.html", settings_ctx(request, s))

    @app.post("/settings/youtube")
    async def settings_youtube(
        request: Request,
        csrf_token: str = Form(""),
        cookies_text: str = Form(""),
        cookies_file: UploadFile | None = File(None),
    ):
        s = require_form(request, csrf_token)
        text = cookies_text
        if cookies_file is not None and cookies_file.filename:
            raw = await cookies_file.read(MAX_COOKIE_UPLOAD + 1)
            if len(raw) > MAX_COOKIE_UPLOAD:
                return render(request, "settings.html", settings_ctx(request, s, yt_error="That file is too large."), 400)
            text = raw.decode("utf-8", errors="replace")
        try:
            parsed = parse_cookies(text)
        except CookieError as exc:
            return render(request, "settings.html", settings_ctx(request, s, yt_error=str(exc)), 400)

        previous = cookie_store.replace(parsed.netscape)
        try:
            await run_in_threadpool(do_refresh, True)
        except CookieError as exc:
            cookie_store.rollback(previous)
            return render(request, "settings.html", settings_ctx(request, s, yt_error=str(exc)), 400)
        cookie_store.uploaded(parsed.earliest_expiry)
        db.log_event("security", "YouTube Music cookies updated")
        return RedirectResponse("/settings?msg=cookies_saved", status_code=303)

    @app.post("/settings/youtube/remove")
    def settings_youtube_remove(request: Request, csrf_token: str = Form("")):
        require_form(request, csrf_token)
        cookie_store.clear()
        db.log_event("security", "YouTube Music cookies removed")
        return RedirectResponse("/settings?msg=cookies_removed", status_code=303)

    @app.post("/settings/password")
    def settings_password(
        request: Request,
        csrf_token: str = Form(""),
        current: str = Form(""),
        new: str = Form(""),
        confirm: str = Form(""),
    ):
        s = require_form(request, csrf_token)
        row = user_row(s.user_id)
        if not security.verify_password(row["password_hash"], current[:1024]):
            return render(request, "settings.html", settings_ctx(request, s, pw_error="Current password is incorrect."), 400)
        if error := security.password_problem(new, confirm):
            return render(request, "settings.html", settings_ctx(request, s, pw_error=error), 400)
        db.execute("UPDATE users SET password_hash = ? WHERE id = ?", (security.hash_password(new), s.user_id))
        sessions.delete_all_for_user(s.user_id, except_hash=s.token_hash)
        db.log_event("security", "Password changed")
        return RedirectResponse("/settings?msg=password_changed", status_code=303)

    @app.post("/settings/2fa/start")
    def settings_2fa_start(request: Request, csrf_token: str = Form("")):
        s = require_form(request, csrf_token)
        secret = security.new_totp_secret()
        db.set_setting(f"totp_pending_{s.user_id}", vault.encrypt(secret))
        return render(request, "settings.html", settings_ctx(request, s, totp_setup=totp_setup(secret, s.username)))

    @app.post("/settings/2fa/confirm")
    def settings_2fa_confirm(request: Request, csrf_token: str = Form(""), code: str = Form("")):
        s = require_form(request, csrf_token)
        enc = db.get_setting(f"totp_pending_{s.user_id}")
        if not enc:
            return RedirectResponse("/settings", status_code=303)
        secret = vault.decrypt(enc)
        step = security.verify_totp(secret, code, 0)
        if step is None:
            return render(request, "settings.html", settings_ctx(request, s, totp_setup=totp_setup(
                secret, s.username, error="That code didn't work. Try the next one.")), 400)
        db.execute(
            "UPDATE users SET totp_secret_enc = ?, totp_enabled = 1, totp_last_step = ? WHERE id = ?",
            (enc, step, s.user_id),
        )
        db.set_setting(f"totp_pending_{s.user_id}", None)
        db.log_event("security", "Two-factor authentication turned on")
        return RedirectResponse("/settings?msg=2fa_enabled", status_code=303)

    @app.post("/settings/2fa/disable")
    def settings_2fa_disable(request: Request, csrf_token: str = Form(""), password: str = Form(""),
                             code: str = Form("")):
        s = require_form(request, csrf_token)
        row = user_row(s.user_id)
        ok = security.verify_password(row["password_hash"], password[:1024])
        step = ok and row["totp_enabled"] and security.verify_totp(
            vault.decrypt(row["totp_secret_enc"]), code, row["totp_last_step"])
        if not step:
            return render(request, "settings.html", settings_ctx(
                request, s, totp_error="Enter your password and a current code to turn this off."), 400)
        db.execute("UPDATE users SET totp_secret_enc = NULL, totp_enabled = 0, totp_last_step = 0 WHERE id = ?",
                   (s.user_id,))
        db.log_event("security", "Two-factor authentication turned off")
        return RedirectResponse("/settings?msg=2fa_disabled", status_code=303)

    @app.post("/settings/sessions/revoke")
    def settings_revoke(request: Request, csrf_token: str = Form("")):
        s = require_form(request, csrf_token)
        sessions.delete_all_for_user(s.user_id, except_hash=s.token_hash)
        db.log_event("security", "Signed out all other sessions")
        return RedirectResponse("/settings?msg=sessions_revoked", status_code=303)

    return app


@functools.cache
def asset_url(name: str) -> str:
    """URL of a file in static/ with a content hash, so a new release is never served from an old cache."""
    digest = hashlib.sha256((BASE / "static" / name).read_bytes()).hexdigest()[:12]
    return f"/static/{name}?v={digest}"


def _ago(ts: float | None) -> str:
    if not ts:
        return "never"
    delta = max(0, time.time() - ts)
    for size, unit in ((86400, "day"), (3600, "hour"), (60, "minute")):
        if delta >= size:
            return f"{plural(int(delta // size), unit)} ago"
    return "just now"


HISTORY_PAGE = 150
HISTORY_FILTERS = {
    "all": [],
    "syncs": ["sync"],
    "library": ["library"],
    "tracks": ["tracks", "download", "layout"],
    "removals": ["removal"],
    "selection": ["selection"],
    "account": ["security", "settings"],
}


def _day_label(ts: float) -> str:
    day = time.localtime(ts)
    today = time.localtime()
    yesterday = time.localtime(time.time() - 86400)
    if day[:3] == today[:3]:
        return "Today"
    if day[:3] == yesterday[:3]:
        return "Yesterday"
    return time.strftime("%A, %B %-d, %Y", day)


def _event_view(row) -> dict[str, Any]:
    """Turn an event row into something the history template can show, with
    structured details for sync runs and plain lists for everything else."""
    view = {"ts": row["ts"], "kind": row["kind"], "message": row["message"], "sections": [], "detail": None}
    raw = row["details"]
    if not raw:
        return view
    try:
        data = json.loads(raw)
    except ValueError:
        view["detail"] = raw
        return view
    if row["kind"] == "sync" and isinstance(data, dict):
        summ = SyncSummary.from_json(raw)
        view["sections"] = [
            *((f"New in {title}", tracks) for title, tracks in summ.tracks_new.items()),
            *((f"No longer in {title}", tracks) for title, tracks in summ.tracks_dropped.items()),
            *((label, items) for label, items in (
                ("Downloaded", summ.downloaded_titles), ("New in your library", summ.library_new),
                ("Left your library", summ.library_gone), ("Waiting for your OK to remove", summ.removals_queued),
                ("Failed downloads", summ.failed), ("Errors", summ.errors)) if items),
        ]
    elif isinstance(data, list):
        view["sections"] = [("Items", [str(x) for x in data])]
    elif isinstance(data, dict):
        view["detail"] = ", ".join(f"{k}: {v}" for k, v in data.items())
    return view


def _device_label(ua: str) -> str:
    browser = next((b for b in ("Edg", "Firefox", "Chrome", "Safari") if b in ua), "Browser")
    browser = {"Edg": "Edge"}.get(browser, browser)
    system = next((o for o in ("Android", "iPhone", "iPad", "Windows", "Mac OS", "Linux") if o in ua), "")
    system = {"Mac OS": "macOS"}.get(system, system)
    return f"{browser} on {system}" if system else browser


def _until(ts: float | None) -> str | None:
    if ts is None:
        return None
    delta = ts - time.time()
    if delta <= 60:
        return "any moment"
    hours, rem = divmod(int(delta), 3600)
    return f"in {hours}h {rem // 60}m" if hours else f"in {rem // 60}m"


def get_app() -> FastAPI:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    return create_app()
