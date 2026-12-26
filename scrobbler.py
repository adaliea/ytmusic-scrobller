import hashlib
import json
import logging
import os
import re
import sqlite3
import time

import httpx
import pylast
from ytmusicapi import YTMusic

log_level = os.environ.get("LOG_LEVEL", "INFO").upper()
logging.basicConfig(
    level=getattr(logging, log_level, logging.INFO),
    format="%(asctime)s [%(levelname)s] %(message)s",
)
log = logging.getLogger("yt-scrobbler")

DB_PATH = os.environ.get("DB_PATH", "/data/scrobbled.db")
POLL_INTERVAL = int(os.environ.get("POLL_INTERVAL", 300))
HISTORY_LIMIT = int(os.environ.get("HISTORY_LIMIT", 50))
# Number of history items to store for sequence matching
HISTORY_ANCHOR_SIZE = 10


def init_db():
    db = sqlite3.connect(DB_PATH)
    db.execute(
        """CREATE TABLE IF NOT EXISTS state (
            key TEXT PRIMARY KEY,
            value TEXT
        )"""
    )
    db.execute(
        """CREATE TABLE IF NOT EXISTS pending (
            id INTEGER PRIMARY KEY, artist TEXT, title TEXT, album TEXT,
            liked INTEGER, ts INTEGER, rejection TEXT
        )"""
    )
    db.commit()
    return db


def get_state(db, key):
    row = db.execute("SELECT value FROM state WHERE key = ?", (key,)).fetchone()
    return row[0] if row else None


def set_state(db, key, value):
    db.execute(
        "INSERT OR REPLACE INTO state (key, value) VALUES (?, ?)", (key, value)
    )


def clean_title(title):
    """Remove featured artist tags and other parenthetical noise from a title.

    Used both for scrobbling (so Last.fm gets a clean title) and for dedup matching.
    Examples:
        "Hope (feat. Winona Oak)" -> "Hope"
        "Don't Let Me Down (Illenium Remix) (feat. D..." -> "Don't Let Me Down (Illenium Remix)"
        "BANG BANG" -> "BANG BANG"
    """
    # Remove (feat. ...), (ft. ...), (with ...) — case insensitive
    title = re.sub(r"\s*\((?:feat|ft|with)\.?\s+[^)]*\)\.?", "", title, flags=re.IGNORECASE)
    # Also handle [feat. ...] brackets
    title = re.sub(r"\s*\[(?:feat|ft|with)\.?\s+[^]]*\]", "", title, flags=re.IGNORECASE)
    return title.strip()


def normalize_for_match(text):
    """Normalize a string for fuzzy comparison.

    Strips parenthetical suffixes, punctuation, and extra whitespace,
    then lowercases. Used only for dedup matching, not for scrobbling.
    """
    # Remove all parenthetical/bracket content
    text = re.sub(r"\s*[\(\[][^)\]]*[\)\]]", "", text)
    # Remove punctuation
    text = re.sub(r"[^\w\s]", "", text)
    # Collapse whitespace and lowercase
    return re.sub(r"\s+", " ", text).strip().lower()


def split_artists(artist_string):
    """Split a combined artist string into individual artists.

    Handles: "A & B", "A, B, & C", "A feat. B", "A ft. B", "A x B"
    Returns the list of individual artist names.
    """
    # First split on feat./ft./with (these are secondary artists)
    primary = re.split(r"\s+(?:feat|ft|with)\.?\s+", artist_string, flags=re.IGNORECASE)[0]
    # Then split the primary part on &, comma, or "x" (as separator)
    artists = re.split(r"\s*(?:,\s*(?:&\s*)?|&\s*|\s+x\s+)", primary)
    return [a.strip() for a in artists if a.strip()]


def artists_match(yt_artist, lastfm_artist):
    """Check if a YT Music artist matches a Last.fm artist, accounting for
    multi-artist strings and normalization.

    The browser extension typically scrobbles only the primary artist,
    while YT Music may list "A & B" or "A, B, & C".
    """
    yt_norm = normalize_for_match(yt_artist)
    lastfm_norm = normalize_for_match(lastfm_artist)

    # Direct match
    if yt_norm == lastfm_norm:
        return True

    # Check if the Last.fm artist matches any individual YT artist
    yt_individuals = [normalize_for_match(a) for a in split_artists(yt_artist)]
    if lastfm_norm in yt_individuals:
        return True

    # Check if the first YT artist matches
    if yt_individuals and yt_individuals[0] == lastfm_norm:
        return True

    return False


def titles_match(yt_title, lastfm_title):
    """Fuzzy match titles, ignoring parenthetical differences like (feat. ...) or (Remix)."""
    # Try exact match first
    if yt_title.lower() == lastfm_title.lower():
        return True

    # Try with cleaned titles (feat. removed)
    if clean_title(yt_title).lower() == clean_title(lastfm_title).lower():
        return True

    # Try fully normalized (all parens removed, no punctuation)
    if normalize_for_match(yt_title) == normalize_for_match(lastfm_title):
        return True

    return False


def get_lastfm_network():
    api_key = os.environ["LASTFM_API_KEY"]
    api_secret = os.environ["LASTFM_API_SECRET"]
    session_key = os.environ["LASTFM_SESSION_KEY"]

    return pylast.LastFMNetwork(
        api_key=api_key,
        api_secret=api_secret,
        session_key=session_key,
    )


def extract_track_info(item):
    """Extract artist, title, album, and liked status from a YT Music history item.

    Returns the primary artist only (first listed), and cleans featured artist
    tags from the title since Last.fm handles featured artists separately.
    """
    raw_title = item.get("title", "")
    artists = item.get("artists")
    if artists and len(artists) > 0:
        # Use only the first artist from the YT Music artists list
        artist = artists[0].get("name", "Unknown Artist")
    else:
        artist = "Unknown Artist"
    title = clean_title(raw_title)
    album_info = item.get("album")
    album = album_info.get("name", "") if album_info else ""
    liked = item.get("likeStatus") == "LIKE"
    return artist, title, album, liked


def fetch_history(ytmusic):
    """Fetch recent YT Music history."""
    try:
        history = ytmusic.get_history()
        return history[:HISTORY_LIMIT] if history else []
    except Exception as e:
        log.error("Failed to fetch YT Music history: %s", e)
        return []


def history_to_sequence(items):
    """Convert history items to a list of videoId strings for sequence matching."""
    return [item.get("videoId", "") for item in items]


def save_history_anchor(db, history):
    """Save the top N items as a JSON list of videoIds for sequence matching."""
    seq = history_to_sequence(history[:HISTORY_ANCHOR_SIZE])
    set_state(db, "history_anchor", json.dumps(seq))


def load_history_anchor(db):
    """Load the stored anchor sequence."""
    raw = get_state(db, "history_anchor")
    if raw:
        return json.loads(raw)
    return None


def find_new_items(history, anchor):
    """Find items in history that appeared since the last poll.

    Uses sequence matching against the stored anchor (top N videoIds from
    last poll). Finds where the anchor sequence starts in the current
    history by looking for a run of 2+ consecutive matching videoIds.
    This handles replays of the top song correctly — a single videoId
    match could be a replay, but 2+ consecutive matches means we found
    the real boundary.
    """
    if not anchor:
        # First run — don't scrobble the entire history, just record state
        return []

    current_ids = history_to_sequence(history)

    # Try to find where the anchor sequence appears in current history.
    # Look for at least 2 consecutive matching IDs to avoid false matches
    # from replayed songs.
    min_match = min(2, len(anchor))

    for i in range(len(current_ids)):
        # Check if anchor starts at position i
        match_count = 0
        for j in range(min(len(anchor), len(current_ids) - i)):
            if current_ids[i + j] == anchor[j]:
                match_count += 1
            else:
                break

        if match_count >= min_match:
            log.debug(
                "Anchor matched at position %d (%d consecutive IDs).", i, match_count
            )
            return history[:i]

    # Try single-ID fallback: if the anchor's first ID appears and it's
    # not at position 0, use it. This handles cases where only 1 anchor
    # item remains in the history window.
    for i in range(1, len(current_ids)):
        if current_ids[i] == anchor[0]:
            log.debug("Anchor single-ID fallback matched at position %d.", i)
            return history[:i]

    # Anchor not found at all — history shifted too much. Skip this cycle.
    log.warning(
        "Anchor sequence not found in history. "
        "Skipping this cycle to avoid duplicates."
    )
    return []


class IgnoredScrobble(Exception):
    """Last.fm explicitly rejected this specific play."""


def submit_scrobble(artist, title, timestamp, album=""):
    """Use the write API directly so ignored submissions aren't counted as successes."""
    params = {
        "method": "track.scrobble",
        "api_key": os.environ["LASTFM_API_KEY"],
        "sk": os.environ["LASTFM_SESSION_KEY"],
        "artist": artist,
        "track": title,
        "timestamp": str(timestamp),
    }
    # Last.fm rejects otherwise valid tracks when the album is "N/a".
    if album and album.strip().casefold() != "n/a":
        params["album"] = album
    sig = "".join(k + params[k] for k in sorted(params)) + os.environ["LASTFM_API_SECRET"]
    params["api_sig"] = hashlib.md5(sig.encode()).hexdigest()
    params["format"] = "json"
    response = httpx.post(
        "https://ws.audioscrobbler.com/2.0/",
        data=params,
        headers={"User-Agent": "YTMusicScrobbler/1.0"},
        timeout=20,
    )
    data = response.json()
    if "error" in data:
        raise RuntimeError(f"Last.fm API error {data['error']}")
    response.raise_for_status()
    result = data["scrobbles"]
    if int(result["@attr"]["accepted"]) != 1:
        code = result.get("scrobble", {}).get("ignoredMessage", {}).get("code")
        if str(code) in {"1", "2", "3"}:
            raise IgnoredScrobble(f"Last.fm ignored submission (code {code})")
        raise RuntimeError(f"Last.fm ignored submission (code {code})")


def enqueue_history(db, history):
    if not history:
        return
    items = find_new_items(history, load_history_anchor(db))
    # Commit the cursor and pending plays together, even if Last.fm is down.
    now = int(time.time())
    with db:
        for i, item in reversed(list(enumerate(items, 1))):
            artist, title, album, liked = extract_track_info(item)
            if not item.get("videoId") or not title or artist == "Unknown Artist":
                continue
            db.execute(
                "INSERT INTO pending (artist, title, album, liked, ts) VALUES (?, ?, ?, ?, ?)",
                (artist, title, album, liked, now - i * 60),
            )
        save_history_anchor(db, history)
    if items:
        log.info("Detected %d new history entries.", len(items))


def flush_pending(db, network):
    rows = db.execute(
        "SELECT id, artist, title, album, liked, ts FROM pending WHERE rejection IS NULL ORDER BY id"
    ).fetchall()
    if not rows:
        return
    for row_id, artist, title, album, liked, ts in rows:
        try:
            submit_scrobble(artist, title, ts, album)
        except IgnoredScrobble as exc:
            # Permanent rejections stay available for inspection without blocking the queue.
            with db:
                db.execute("UPDATE pending SET rejection = ? WHERE id = ?", (str(exc), row_id))
            log.warning("%s", exc)
            continue
        with db:
            db.execute("DELETE FROM pending WHERE id = ?", (row_id,))
        log.info("Last.fm accepted a scrobble.")
        if liked:
            try:
                network.get_track(artist, title).love()
            except Exception as e:
                log.warning("Failed to love track (%s).", type(e).__name__)


def main():
    log.info("Starting YT Music Scrobbler (poll every %ds).", POLL_INTERVAL)
    ytmusic = YTMusic("/config/browser.json")
    network = get_lastfm_network()
    db = init_db()
    while True:
        try:
            history = fetch_history(ytmusic)
            if history:
                enqueue_history(db, history)
                log.info("Checked %d history items.", len(history))
            flush_pending(db, network)
        except Exception as e:
            log.error("Poll failed. Pending plays retained. %s", e)
        time.sleep(POLL_INTERVAL)


if __name__ == "__main__":
    main()
