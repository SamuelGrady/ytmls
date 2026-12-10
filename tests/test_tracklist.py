import json
import re
import time

import pytest

from app.tracklist import TrackQuery


def add(db, vid, title, *, artists=("Artist A",), album="Album One", status="downloaded", fmt="opus",
        lyrics=None, release="album", duration=200, added=None, keep=0, locked=0, number=1):
    now = time.time()
    db.execute(
        "INSERT INTO tracks (video_id, title, artists, artist_names, album, album_artist, album_artist_names, "
        "track_number, duration, status, file_path, lyrics_status, release_type, downloaded_at, keep, meta_locked, "
        "updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (vid, title, ", ".join(artists), json.dumps(list(artists)), album, artists[0], json.dumps([artists[0]]),
         number, duration, status, f"{artists[0]}/{album}/{title}.{fmt}" if status == "downloaded" else None,
         lyrics, release, added if added is not None else (now if status == "downloaded" else None),
         keep, locked, now))


@pytest.fixture
def lib(app):
    db = app.state.db
    now = time.time()
    add(db, "t1", "Alpha", lyrics="synced", added=now - 300, duration=100)
    add(db, "t2", "Bravo", artists=("Artist B", "Artist A"), album="Duets", fmt="m4a", lyrics="missing",
        release="single", added=now - 200, duration=300)
    add(db, "t3", "Charlie", artists=("Artist C",), album="Other", fmt="mp3", locked=1, added=now - 100,
        duration=200)
    add(db, "t4", "Delta", status="pending")
    add(db, "t5", "Echo", status="failed", artists=("Artist C",), album="Other")
    add(db, "t6", "Foxtrot", keep=1, lyrics="plain")
    db.execute("UPDATE tracks SET audio_format = '774', audio_desc = '774 opus 256kbps' WHERE video_id = 't1'")
    db.execute("UPDATE tracks SET audio_format = '140', audio_desc = '140 mp4a.40.2 129kbps', upgrade_queued = 1 "
               "WHERE video_id = 't2'")
    db.execute("INSERT INTO library_items (id, kind, title, sync_enabled, first_seen, last_seen) "
               "VALUES ('PLx', 'playlist', 'Road Trip', 1, ?, ?)", (now, now))
    for i, vid in enumerate(("t2", "t3")):
        db.execute("INSERT INTO item_tracks (item_id, video_id, position, added_at) VALUES ('PLx', ?, ?, ?)",
                   (vid, i, now))
    db.execute("INSERT INTO removals (kind, ref, title, reason, created_at) VALUES ('track', 't6', 'Foxtrot', "
               "'gone', ?)", (now,))
    return app


def titles(html):
    return re.findall(r'class="title" href="[^"]+">([^<]+)</a>', html)


def test_shows_every_status_by_default(lib, authed):
    page = authed.get("/tracks").text
    assert set(titles(page)) == {"Alpha", "Bravo", "Charlie", "Delta", "Echo", "Foxtrot"}
    assert "removal waiting" in page and "retry" in page


@pytest.mark.parametrize("qs, expected", [
    ("status=downloaded", {"Alpha", "Bravo", "Charlie", "Foxtrot"}),
    ("status=pending", {"Delta"}),
    ("status=failed", {"Echo"}),
    ("status=kept", {"Foxtrot"}),
    ("status=removal", {"Foxtrot"}),
    ("q=brav", {"Bravo"}),
    ("artist=Artist+A", {"Alpha", "Bravo", "Delta", "Foxtrot"}),
    ("artist=artist+c", {"Charlie", "Echo"}),
    ("album=Other", {"Charlie", "Echo"}),
    ("source=PLx", {"Bravo", "Charlie"}),
    ("release=single", {"Bravo"}),
    ("lyrics=has", {"Alpha", "Foxtrot"}),
    ("lyrics=missing", {"Bravo"}),
    ("lyrics=unchecked", {"Charlie", "Delta", "Echo"}),
    ("format=m4a", {"Bravo"}),
    ("format=mp3", {"Charlie"}),
    ("edited=yes", {"Charlie"}),
    ("quality=premium", {"Alpha"}),
    ("quality=standard", {"Bravo"}),
    ("quality=unknown", {"Charlie", "Foxtrot"}),
    ("quality=upgrading", {"Bravo"}),
    ("status=downloaded&artist=Artist+C", {"Charlie"}),
])
def test_filters(lib, authed, qs, expected):
    assert set(titles(authed.get(f"/tracks?{qs}").text)) == expected


def test_sorting(lib, authed):
    assert titles(authed.get("/tracks?status=downloaded&sort=added").text)[:3] == ["Foxtrot", "Charlie", "Bravo"]
    assert titles(authed.get("/tracks?status=downloaded&sort=length&dir=desc").text)[0] == "Bravo"
    assert titles(authed.get("/tracks?sort=title&dir=desc").text)[0] == "Foxtrot"


def test_paging_keeps_filters(lib, authed, app):
    for i in range(60):
        add(app.state.db, f"p{i:02d}", f"Song {i:02d}", album="Big")
    page = authed.get("/tracks?album=Big&per=50").text
    assert len(titles(page)) == 50
    assert "Page 1 of 2" in page
    assert "/tracks?album=Big&amp;per=50&amp;page=2" in page
    assert len(titles(authed.get("/tracks?album=Big&per=50&page=2").text)) == 10
    # A page past the end shows the last page instead of nothing.
    assert len(titles(authed.get("/tracks?album=Big&per=50&page=99").text)) == 10


def test_status_tab_counts_follow_other_filters(lib, authed):
    page = authed.get("/tracks?artist=Artist+C").text
    assert re.search(r'Failed <span class="tab-count">1</span>', page)
    assert re.search(r'All <span class="tab-count">2</span>', page)


def test_bad_values_fall_back_to_defaults(lib, authed):
    r = authed.get("/tracks?status=nope&sort=drop+table&dir=sideways&per=7&page=abc&lyrics=x")
    assert r.status_code == 200
    assert len(titles(r.text)) == 6


def test_filter_chips_remove_one_filter():
    q = TrackQuery.from_params({"artist": "A & B", "lyrics": "has", "page": "3"})
    assert q.url(lyrics="") == "/tracks?artist=A+%26+B"
    assert q.url(page=4) == "/tracks?artist=A+%26+B&lyrics=has&page=4"
    assert TrackQuery.from_params({"sort": "added"}).dir == "desc"
    assert TrackQuery.from_params({}).url() == "/tracks"


def test_track_page_back_link_returns_to_filtered_list(lib, authed):
    page = authed.get("/tracks/t1", params={"back": "/tracks?lyrics=has"}).text
    assert 'href="/tracks?lyrics=has"' in page
    page = authed.get("/tracks/t1", params={"back": "https://evil.example/"}).text
    assert "evil.example" not in page


def test_retry_returns_to_filtered_list(lib, authed):
    from .conftest import csrf_from
    csrf = csrf_from(authed.get("/tracks").text)
    r = authed.post("/tracks/t5/retry", data={"csrf_token": csrf, "back": "/tracks?status=failed"},
                    follow_redirects=False)
    assert r.headers["location"] == "/tracks?status=failed"
    r = authed.post("/tracks/t5/retry", data={"csrf_token": csrf, "back": "//evil.example"},
                    follow_redirects=False)
    assert r.headers["location"] == "/"


def test_static_files_are_versioned_so_updates_show_at_once(authed):
    page = authed.get("/tracks").text
    css = re.search(r'href="(/static/style\.css\?v=[0-9a-f]{12})"', page).group(1)
    assert re.search(r'src="/static/app\.js\?v=[0-9a-f]{12}"', page)
    assert "immutable" in authed.get(css).headers["cache-control"]
    assert authed.get("/static/style.css").headers["cache-control"] == "no-cache"


def test_quality_column(lib, authed):
    page = authed.get("/tracks?status=downloaded").text
    assert ">Premium 256k</a>" in page and ">129k</a>" in page and ">upgrading</a>" in page
    assert 'title="Saved before YTMLS recorded the stream' in page
    assert "Quality: Premium (256 kbps)" in authed.get("/tracks?quality=premium").text
