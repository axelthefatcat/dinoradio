"""The radio's database: tracks, chart positions, loudness and what's been played."""
import os
import sqlite3
import threading

from .config import DATA_DIR

DB_FILE = os.path.join(DATA_DIR, "radio.db")
_local = threading.local()

SCHEMA = """
CREATE TABLE IF NOT EXISTS tracks (
    id INTEGER PRIMARY KEY,
    path TEXT UNIQUE NOT NULL,
    folder TEXT NOT NULL,
    size INTEGER, mtime REAL,
    artist TEXT, title TEXT, album TEXT, genre TEXT,
    duration REAL,
    chart_key TEXT,
    gain REAL,                 -- dB to apply for volume levelling (NULL = not measured yet)
    added REAL
);
CREATE INDEX IF NOT EXISTS tracks_folder ON tracks(folder);
CREATE INDEX IF NOT EXISTS tracks_key ON tracks(chart_key);
CREATE TABLE IF NOT EXISTS charts (
    key TEXT PRIMARY KEY,      -- "artist|title", simplified
    country TEXT,              -- UK / US, NULL = not a chart hit
    position INTEGER,
    year INTEGER,
    checked REAL
);
CREATE TABLE IF NOT EXISTS plays (
    id INTEGER PRIMARY KEY,
    track_id INTEGER, artist_key TEXT, chart_key TEXT, played REAL
);
CREATE INDEX IF NOT EXISTS plays_played ON plays(played);
CREATE TABLE IF NOT EXISTS folders (
    path TEXT PRIMARY KEY, mtime REAL
);
"""


def connect() -> sqlite3.Connection:
    con = getattr(_local, "con", None)
    if con is None:
        os.makedirs(os.path.dirname(DB_FILE), exist_ok=True)
        con = sqlite3.connect(DB_FILE, timeout=30, isolation_level=None)
        con.row_factory = sqlite3.Row
        con.execute("PRAGMA journal_mode=WAL")
        con.execute("PRAGMA synchronous=NORMAL")
        con.executescript(SCHEMA)
        cols = {r[1] for r in con.execute("PRAGMA table_info(tracks)")}
        if "styles" not in cols:             # added later: the styles from the comment tag (NULL = not read yet)
            con.execute("ALTER TABLE tracks ADD COLUMN styles TEXT")
        # added later: the shape of each song, from the loudness measurement (NULL = not measured yet)
        for col in ("lead_s", "mix_s", "end_s"):          # where the sound starts, where to bring in the next
            if col not in cols:                            # song, and where the sound ends (all in seconds)
                con.execute(f"ALTER TABLE tracks ADD COLUMN {col} REAL")
        if "fade" not in cols:                             # 1 = fades out, 0 = ends sharply
            con.execute("ALTER TABLE tracks ADD COLUMN fade INTEGER")
        if "year" not in cols:        # the year from the file's tags (original release date if it has one);
            con.execute("ALTER TABLE tracks ADD COLUMN year INTEGER")     # 0 = none, NULL = not read yet
        if "vocal_s" not in cols:     # when the singing starts (seconds), -1 = instrumental, NULL = not known
            con.execute("ALTER TABLE tracks ADD COLUMN vocal_s REAL")
        # tempo in beats per minute: from a BPM tag in the file (0 = none, NULL = not read yet), or measured by
        # analyse-music on a Mac (NULL = not measured)
        if "tag_bpm" not in cols:
            con.execute("ALTER TABLE tracks ADD COLUMN tag_bpm REAL")
        if "mac_bpm" not in cols:
            con.execute("ALTER TABLE tracks ADD COLUMN mac_bpm REAL")
        # corrected by hand on the status page (double / halve) - wins over everything; the Mac writes it into
        # the song's BPM tag next time its "write tags" option runs
        if "fix_bpm" not in cols:
            con.execute("ALTER TABLE tracks ADD COLUMN fix_bpm REAL")
        if con.execute("PRAGMA user_version").fetchone()[0] < 1:
            # Surround and hi-res files used to be measured on all their channels, so they came out far too
            # loud and played far too quietly - measure them again (and any reading that hit the limit)
            con.execute("""UPDATE tracks SET gain = NULL, end_s = NULL
                           WHERE gain <= -15 OR (duration > 0 AND size * 8.0 / duration > 3000000)""")
            con.execute("PRAGMA user_version = 1")
        _local.con = con
    return con
