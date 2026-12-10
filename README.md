# YTMLS: YouTube Music Library Sync

Downloads the albums and playlists you pick from your YouTube Music library into a Jellyfin music folder, and keeps them up to date.

It only reads your YouTube Music account. It never likes, adds or removes anything there (`tests/test_read_only.py` checks this).

## Setup

1. In `compose.yaml`, point the `/path/to/jellyfin/music` volume at your Jellyfin music folder, and set `user:` to the UID:GID that owns it.
2. `mkdir data && sudo chown 1000:1000 data` (same UID:GID).
3. `docker compose up -d --build`
4. Get the setup token: `docker compose logs ytmls | grep "setup token"`
5. Open the dashboard, enter the token and create your account.
6. Add your YouTube Music cookies in **Settings** (see below).
7. Turn on two-factor in **Settings**.

### Cookies

Cookies exported from a browser you keep using stop working within a day, because YouTube keeps changing them. Export from a private window instead:

1. Open a private window (close any others first) and sign in at `music.youtube.com`.
2. In the same tab, open `music.youtube.com/robots.txt`.
3. Export the cookies in `cookies.txt` format, for example with the "Get cookies.txt LOCALLY" extension.
4. Close the window. Don't sign out.
5. Upload the file in Settings.

YTMLS keeps the session alive after that. If YouTube stops accepting it, syncing pauses and you get a notification.

## Syncing

Check an album or playlist in the library and it's downloaded on the next sync. Syncs run every 6 hours by default, or when you press **Sync now**.

- Files go in `Album Artist/Album/NN - Title.opus`, with tags and cover art. Songs with no album go in `Artist/Title/Title.opus`.
- Songs with several artists are filed under the first one, with every artist written as a separate tag so Jellyfin lists the song under each.
- Each playlist becomes `Playlists/<name>.m3u8`. A song in several playlists is stored once.
- Audio is saved as YouTube sends it, without re-encoding: about 160 kbps Opus, or 256 kbps with **Premium quality** on and a Premium account. Older MP3s are left as they are.
- Each song's track page shows which stream it came from. If Premium quality is on but YouTube keeps sending the standard stream, Settings and the sync notification say so once. With Premium quality on, **Settings → Sync → Upgrade songs you already have** re-downloads older songs in Premium quality over the next syncs. A file is only replaced when YouTube has a Premium stream for it in the same format, so it keeps its name and its Jellyfin play counts (old MP3s excepted), and the upgrade stops by itself if the first few songs have none.
- Up to 200 downloads per sync (you can change this), so a big first sync spreads over several runs. Failed downloads are retried up to 5 times.

Two settings help with how Jellyfin shows albums:

- **Keep singles out of Albums** saves singles as `Artist/Title.opus` with no album tag, so each one doesn't show up as an album.
- **Hide incomplete albums** does the same for playlist songs from albums you don't sync.

### Removals

Nothing is deleted on its own. When a song leaves a playlist, an item leaves your library or you uncheck something, it's listed on the **Removals** page. **Delete** removes the file. **Keep** leaves it and stops asking.

## Notifications

In **Settings → Notifications**, press **Turn on for this device**. You'll be notified about new library items, sync results and failures.

Notifications need HTTPS. On iPhone or iPad, add YTMLS to your Home Screen first.

## Tracks and tags

**Tracks** lists every song, with filters for status, artist, album, source, lyrics, format and edits. Click an artist, album or badge in a row to filter by it.

Open a track to change its title, artists, album, year or cover. Separate artists with `;`. Files are renamed and moved to match, and syncs won't overwrite your changes. **Edit album details** on an album's page changes every track at once.

## Lyrics

Turn on **Settings → Lyrics** to save lyrics from [LRCLIB](https://lrclib.net) next to each song as `.lrc` (synced) or `.txt` (plain). Jellyfin 10.9 and later shows them.

- Existing songs are filled in over the next few syncs.
- Songs with no lyrics are tried again after 30 days.
- Lyrics files you added yourself are never touched.
- On a track's page you can search LRCLIB yourself and pick the right result, or remove the lyrics.

## Jellyfin rescan

In **Settings → Jellyfin**, enter Jellyfin's address as the container sees it (for example `http://jellyfin:8096`) and an API key from Jellyfin's Dashboard → API Keys. YTMLS then asks Jellyfin to rescan after files change.

## History

The **History** page lists every change by day. Expand a sync to see what it downloaded and changed.

## Updating yt-dlp

YouTube changes often, and old versions of yt-dlp stop working. YTMLS keeps yt-dlp up to date by itself: every 6 hours, and before a sync, it checks PyPI and installs a newer release into `/data/python` (the image itself stays read-only). The next download uses it, with no restart. **Settings → Downloader updates** shows the version in use and the latest one, and has an **Update now** button, a switch to turn this off, an option for nightly builds (YouTube fixes often land there first), and a way to go back to the image's version.

Rebuilding the image still works too, and is the only way to update everything else:

```sh
docker compose build --pull && docker compose up -d
```

When the rebuilt image has a yt-dlp at least as new as the downloaded one, YTMLS removes the downloaded copy.

ytmusicapi, which reads your library, isn't updated automatically: it rarely breaks on its own, and new versions can change how YTMLS calls it. Settings shows when a newer one is out; it arrives with a rebuild.

## Running it on the internet

The dashboard is meant to sit behind a Cloudflare Tunnel.

- Don't publish ports, or bind them to `127.0.0.1` like `compose.yaml` does. Only then is `YTMLS_TRUST_PROXY_HEADERS=true` safe.
- Put Cloudflare Access in front of it so strangers never see the sign-in page.
- Turn on two-factor.
- Set `YTMLS_PUBLIC_URL` to your tunnel address.

**Settings → Security checklist** shows what's in place.

The app itself:

- needs the setup token to create the first account
- hashes passwords with Argon2id (12 characters minimum) and supports TOTP codes
- uses server-side sessions with `HttpOnly`, `Secure`, `SameSite=Strict` cookies (72 hours idle, 30 days max)
- checks a CSRF token and the `Origin` on every form
- locks an IP out after 5 failed sign-ins in 15 minutes, and pauses all sign-ins after 20
- sends a strict Content-Security-Policy, HSTS and `X-Frame-Options: DENY`
- encrypts YouTube cookies and TOTP secrets with a key in `/data/secret.key`, or in `YTMLS_SECRET_KEY` / `YTMLS_SECRET_KEY_FILE` if you'd rather keep it out of backups
- runs as non-root on a read-only filesystem with no capabilities

## Configuration

| Variable | Default | |
| --- | --- | --- |
| `YTMLS_DATA_DIR` | `/data` | Database and key |
| `YTMLS_MUSIC_DIR` | `/music` | Jellyfin music folder |
| `YTMLS_PUBLIC_URL` | | Your public address, e.g. `https://music.example.com` |
| `YTMLS_COOKIE_SECURE` | `auto` | `auto`: Secure cookies over HTTPS. `true`: always (plain http stops working) |
| `YTMLS_TRUST_PROXY_HEADERS` | `false` | Use `CF-Connecting-IP` / `X-Forwarded-For` as the client IP |
| `YTMLS_SECRET_KEY` / `YTMLS_SECRET_KEY_FILE` | generated | Encryption key |
| `YTMLS_VAPID_SUBJECT` | `mailto:ytmls@example.com` | Contact sent to push services |
| `YTMLS_SESSION_IDLE_HOURS` | `72` | Idle sign-out |
| `YTMLS_SESSION_MAX_DAYS` | `30` | Longest a sign-in lasts |
| `YTMLS_IP_MAX_FAILURES` | `5` | Failed sign-ins per IP before lockout |
| `YTMLS_ACCOUNT_MAX_FAILURES` | `20` | Failed sign-ins in total before pausing |
| `YTMLS_LOCKOUT_MINUTES` | `15` | Lockout length |

## Forgot your password

Delete the account and restart. A new setup token is printed in the logs.

```sh
docker compose run --rm --entrypoint python ytmls -c \
  "import sqlite3; c=sqlite3.connect('/data/ytmls.db'); c.execute('DELETE FROM users'); c.commit()"
```

## Development

```sh
python -m venv .venv && . .venv/bin/activate
pip install -r requirements-dev.txt
pytest
YTMLS_DATA_DIR=./data uvicorn app.main:get_app --factory --reload
```
