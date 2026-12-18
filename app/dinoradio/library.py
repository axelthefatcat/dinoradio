"""Keeps the track list in step with the music folder, and measures loudness for volume levelling."""
import logging
import os
import re
import subprocess
import time
import unicodedata

from . import names
from .db import connect

log = logging.getLogger("library")

try:
    import mutagen
except ImportError:            # pragma: no cover - installed by install.sh
    mutagen = None


def _first(tags, *keys):
    if not tags:
        return ""
    for k in keys:
        try:
            v = tags.get(k)
        except Exception:
            v = None
        if v:
            v = v[0] if isinstance(v, (list, tuple)) else v
            v = str(v).strip()
            if v:
                return v
    return ""


def _replaygain_to_amplify(value: str, target_lufs: float):
    """ReplayGain 2 aims at -18 LUFS; shift it to our target. '−3.21 dB' -> float."""
    m = re.search(r"[-+]?\d+(\.\d+)?", value or "")
    if not m:
        return None
    return round(float(m.group()) + (target_lufs + 18.0), 2)


_FRAME = re.compile(r"\bt:\s*([\d.]+)\s+TARGET:\S+\s+LUFS\s+M:\s*(-?[\d.]+)")


# Loudness is measured on the music exactly as the radio plays it - 16-bit stereo at 44.1 kHz - so a surround
# (5.1) or hi-res file is judged by its stereo mix, not by all its channels added together.
MEASURE_AF = "aformat=sample_fmts=s16:sample_rates=44100:channel_layouts=stereo,ebur128=framelog=verbose"


def plausible(lufs):
    """Real music measures somewhere between about -50 and -3 LUFS; anything else is a bad reading."""
    return -50.0 <= lufs <= -3.0


def big_file(row):
    """More than 3 Mbit/s - surround or hi-res, which older measurements got wrong."""
    d = row["duration"] or 0
    return d > 0 and (row["size"] or 0) * 8 / d > 3_000_000


def song_shape(ffmpeg_log: str, loudness: float, fade_drop_db: float = 12.0):
    """From ffmpeg's loudness readings (every 0.1 s, over the last 0.4 s), where the sound starts, where the
    next song should come in, where the sound ends, and whether it fades out:
    (lead_s, mix_s, end_s, fade) - or None if it can't tell."""
    frames = [(float(t), float(m)) for t, m in _FRAME.findall(ffmpeg_log)]
    if len(frames) < 50 or loudness < -60:
        return None
    on = [t for t, m in frames if m > loudness - 30]                 # anything that isn't near-silence
    if not on:
        return None
    # each reading covers the 0.4 s before it, so the sound really starts a little before the first loud
    # reading, and stops a little before the last one
    lead = max(0.0, on[0] - 0.5)
    end = max(lead + 1.0, on[-1] - 0.3)
    full = [t for t, m in frames if m >= loudness - 6 and t <= end]  # still going at full strength
    last_full = full[-1] if full else end
    tail = end - last_full
    fade = 0
    mix = end
    if tail >= 4:
        # A long, quiet tail. A fade-out comes down gradually; a song that just has a quiet ending doesn't
        # drop below the fade level until near the end - either way, bring the next song in once it's
        # dropped well below the song's usual level, but never more than 20 seconds early.
        below = loudness - fade_drop_db
        last_above = max((t for t, m in frames if m >= below and t <= end), default=last_full)
        if end - last_above >= 2:
            fade = 1
            mix = max(last_above - 0.2, end - 20)
    return round(lead, 2), round(mix, 2), round(end, 2), fade


def _year_of(value) -> int:
    m = re.search(r"\b(19\d\d|20\d\d)\b", str(value or ""))
    return int(m.group(1)) if m else 0


def read_year(tags) -> int:
    """The song's year from its tags: the original release date if there is one (so a 1983 song on a 2009
    remaster counts as 1983), otherwise the date. 0 if none."""
    if not tags:
        return 0
    try:
        if hasattr(tags, "getall"):                                   # ID3
            for frame in ("TDOR", "TORY", "TXXX:ORIGINALDATE", "TXXX:originaldate", "TXXX:ORIGINALYEAR",
                          "TDRC", "TYER", "TDAT"):
                for f in tags.getall(frame):
                    y = _year_of(f.text[0] if getattr(f, "text", None) else f)
                    if y:
                        return y
            return 0
        for key in ("originaldate", "ORIGINALDATE", "originalyear", "ORIGINALYEAR",
                    "----:com.apple.iTunes:ORIGINALDATE", "----:com.apple.iTunes:originaldate",
                    "date", "DATE", "year", "YEAR", "\xa9day", "WM/OriginalReleaseYear", "WM/Year"):
            try:
                v = tags.get(key) if hasattr(tags, "get") else None
            except Exception:
                v = None
            if v:
                v = v[0] if isinstance(v, (list, tuple)) else v
                if isinstance(v, bytes):
                    v = v.decode("utf-8", "replace")
                y = _year_of(v)
                if y:
                    return y
    except Exception:
        pass
    return 0


def _open_tags(path):
    if mutagen is None:
        return None
    try:
        f = mutagen.File(path)
    except Exception as e:
        log.debug("tags unreadable %s: %s", path, e)
        return None
    return getattr(f, "tags", None) if f is not None else None


def read_extra(path: str):
    """(comment, year, bpm) from a file's tags - the bits the quick tag reader doesn't cover."""
    tags = _open_tags(path)
    return _comment_of(tags), read_year(tags), read_bpm(tags)


def read_bpm(tags) -> float:
    """The tempo from a BPM tag, if the file has a sensible one; 0 if not."""
    if not tags:
        return 0.0
    vals = []
    try:
        if hasattr(tags, "getall"):                                   # ID3
            vals = [f.text[0] for f in tags.getall("TBPM") if getattr(f, "text", None)]
        else:
            for key in ("bpm", "BPM", "tmpo", "TEMPO", "tempo", "WM/BeatsPerMinute"):
                try:
                    v = tags.get(key) if hasattr(tags, "get") else None
                except Exception:
                    v = None
                if v:
                    vals.append(v[0] if isinstance(v, (list, tuple)) else v)
    except Exception:
        return 0.0
    for v in vals:
        if isinstance(v, bytes):
            v = v.decode("utf-8", "replace")
        try:
            b = float(str(v).strip().replace(",", "."))
        except ValueError:
            continue
        if 40 <= b <= 250:
            return round(b, 1)
    return 0.0


def read_comment(path: str) -> str:
    return _comment_of(_open_tags(path))


def _comment_of(tags) -> str:
    """The comment tag, whatever the file type ('' if none). Where the styles are kept."""
    if not tags:
        return ""
    try:
        if hasattr(tags, "getall"):                       # ID3 (mp3, aiff, wav)
            frames = [c for c in tags.getall("COMM") if not str(c.desc).lower().startswith(("itun", "musicmatch"))]
            frames.sort(key=lambda c: (c.desc not in ("", "ID3v1 Comment"), c.lang != "eng"))
            for c in frames:
                text = " ".join(str(t) for t in c.text).strip()
                if text:
                    return text
            return ""
        for key in ("\xa9cmt", "comment", "COMMENT", "description", "DESCRIPTION", "Description", "WM/Comments"):
            try:
                v = tags.get(key) if hasattr(tags, "get") else None
            except Exception:             # e.g. Vorbis tags refuse key names they can't hold
                v = None
            if v:
                v = v[0] if isinstance(v, (list, tuple)) else v
                v = str(v).strip()
                if v:
                    return v
    except Exception as e:
        log.debug("comment unreadable %s: %s", path, e)
    return ""


def styles_from_comment(comment: str) -> str:
    """'Synth-pop; New Wave' -> 'Synth-pop; New Wave'. Anything that doesn't look like a list of styles
    (web addresses, long sentences) is left out."""
    keep = []
    for part in (comment or "").split(";"):
        part = re.sub(r"\s+", " ", part).strip()
        if not part or len(part) > 40 or re.search(r"https?:|www\.|\.com\b", part, re.I):
            continue
        if part.lower() not in (p.lower() for p in keep):
            keep.append(part)
    return "; ".join(keep)


def read_tags(path: str, target_lufs: float):
    artist = title = album = genre = ""
    duration = 0.0
    gain = None
    if mutagen is not None:
        try:
            f = mutagen.File(path, easy=True)
            if f is not None:
                tags = f.tags
                artist = _first(tags, "artist", "albumartist")
                title = _first(tags, "title")
                album = _first(tags, "album")
                genre = _first(tags, "genre")
                rg = _first(tags, "replaygain_track_gain")
                if rg:
                    gain = _replaygain_to_amplify(rg, target_lufs)
                if getattr(f, "info", None) is not None:
                    duration = float(getattr(f.info, "length", 0) or 0)
        except Exception as e:
            log.debug("tags unreadable %s: %s", path, e)
    if not title or not artist:
        a, t = names.from_filename(path)
        artist = artist or a
        title = title or t
    comment, year, bpm = read_extra(path)
    return dict(artist=artist, title=title, album=album, genre=genre, duration=duration, gain=gain,
                styles=styles_from_comment(comment), year=year, bpm=bpm)


class Library:
    def __init__(self, settings):
        self.s = settings
        self.root = settings.music_folder
        self.scanning = False
        self.last_scan = 0.0
        self.last_full_scan = 0.0
        self.message = "Not scanned yet"

    # ------------------------------------------------------------------ scanning

    def _wanted(self, name: str) -> bool:
        return os.path.splitext(name)[1].lower() in self.s.extensions and not name.startswith("._")

    def scan(self, full: bool = False, stop=None) -> dict:
        """Quick scan: only folders whose date changed (files added, removed or renamed).
        Full scan: every file's size and date too (catches tags edited in place)."""
        con = connect()
        self.scanning = True
        self.message = "Scanning"
        started = time.time()
        added = changed = removed = 0
        try:
            if not os.path.isdir(self.root):
                raise OSError(f"music folder {self.root} isn't available")
            known_folders = {r["path"]: r["mtime"] for r in con.execute("SELECT path, mtime FROM folders")}
            seen_folders = set()
            def _raise(e):
                raise e
            files_seen = 0
            for folder, dirs, files in os.walk(self.root, onerror=_raise):
                if stop is not None and stop.is_set():
                    break
                dirs[:] = sorted(d for d in dirs if not d.startswith(".") and d != "@eaDir" and d != "#recycle")
                seen_folders.add(folder)
                files_seen += len(files)
                mtime = os.stat(folder).st_mtime
                if not full and known_folders.get(folder) == mtime:
                    continue
                a, c, r = self._scan_folder(con, folder, [f for f in files if self._wanted(f)])
                added, changed, removed = added + a, changed + c, removed + r
                con.execute("INSERT OR REPLACE INTO folders(path, mtime) VALUES (?, ?)", (folder, mtime))
                self.message = f"Scanning - {added} new tracks so far" if added else "Scanning"
            else:
                # An empty music folder almost always means the share isn't really there - keep the list
                if files_seen == 0 and len(known_folders) > 1:
                    raise OSError(f"music folder {self.root} looks empty - is the NAS share connected?")
                # folders that have gone away
                for gone in set(known_folders) - seen_folders:
                    n = con.execute("DELETE FROM tracks WHERE folder = ?", (gone,)).rowcount
                    removed += n
                    con.execute("DELETE FROM folders WHERE path = ?", (gone,))
                if full:
                    self.last_full_scan = time.time()
                self.last_scan = time.time()
            total = con.execute("SELECT COUNT(*) FROM tracks").fetchone()[0]
            self.message = (f"{total} tracks - last scan {time.strftime('%H:%M')}"
                            f" (+{added} new, {changed} changed, -{removed} removed, {time.time() - started:.0f}s)")
            log.info("scan%s: %s", " (full)" if full else "", self.message)
            return dict(added=added, changed=changed, removed=removed, total=total)
        finally:
            self.scanning = False

    def _scan_folder(self, con, folder, files):
        rows = {r["path"]: r for r in con.execute("SELECT id, path, size, mtime FROM tracks WHERE folder = ?", (folder,))}
        added = changed = 0
        present = set()
        for name in files:
            path = os.path.join(folder, name)
            try:
                st = os.stat(path)
            except OSError:
                continue
            present.add(path)
            old = rows.get(path)
            if old is not None and old["size"] == st.st_size and old["mtime"] == st.st_mtime:
                continue
            t = read_tags(path, self.s.target_lufs)
            key = names.chart_key(t["artist"], t["title"])
            if old is None:
                con.execute("""INSERT INTO tracks(path, folder, size, mtime, artist, title, album, genre, duration,
                               chart_key, gain, added, styles, year, tag_bpm) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                            (path, folder, st.st_size, st.st_mtime, t["artist"], t["title"], t["album"], t["genre"],
                             t["duration"], key, t["gain"], time.time(), t["styles"], t["year"], t["bpm"]))
                added += 1
            else:
                con.execute("""UPDATE tracks SET size=?, mtime=?, artist=?, title=?, album=?, genre=?, duration=?,
                               chart_key=?, gain=?, styles=?, year=?, tag_bpm=? WHERE id=?""",
                            (st.st_size, st.st_mtime, t["artist"], t["title"], t["album"], t["genre"], t["duration"],
                             key, t["gain"], t["styles"], t["year"], t["bpm"], old["id"]))
                changed += 1
        removed = 0
        for path, r in rows.items():
            if path not in present:
                con.execute("DELETE FROM tracks WHERE id = ?", (r["id"],))
                removed += 1
        return added, changed, removed

    def read_missing_styles(self, stop=None, batch=200) -> int:
        """Reads the styles of songs scanned before styles were collected. Returns how many it read."""
        con = connect()
        done = 0
        while stop is None or not stop.is_set():
            rows = con.execute("SELECT id, path FROM tracks WHERE styles IS NULL OR year IS NULL OR tag_bpm IS NULL "
                               "LIMIT ?", (batch,)).fetchall()
            if not rows:
                break
            for r in rows:
                if stop is not None and stop.is_set():
                    return done
                if not os.path.exists(r["path"]):
                    return done            # the music folder has probably gone away - try again later
                comment, year, bpm = read_extra(r["path"])
                con.execute("UPDATE tracks SET styles = ?, year = ?, tag_bpm = ? WHERE id = ?",
                            (styles_from_comment(comment), year, bpm, r["id"]))
                done += 1
            if done % 1000 < batch:
                log.info("reading styles, years and BPM from the tags: %d songs done", done)
        return done

    VOCALS_FILES = ("dinoradio-vocals.tsv", ".dinoradio-vocals.tsv")   # written into the music folder by
                                                                        # analyse-music (on a Mac/PC)

    def import_vocal_starts(self, last_mtime=0.0):
        """Reads when the singing starts in each song, from the file analyse-music writes into the music
        folder. Returns (new mtime, songs updated); does nothing if the file hasn't changed."""
        for name in self.VOCALS_FILES:
            path = os.path.join(self.root, name)
            try:
                mtime = os.path.getmtime(path)
                break
            except OSError:
                continue
        else:
            return last_mtime, 0
        if mtime <= last_mtime:
            return last_mtime, 0
        found = {}
        with open(path, encoding="utf-8", errors="replace") as f:
            for line in f:
                parts = line.rstrip("\n").split("\t")
                if len(parts) < 2 or parts[0].startswith("#"):
                    continue
                try:
                    found[unicodedata.normalize("NFC", parts[0])] = float(parts[1]) if parts[1] else -1.0
                except ValueError:
                    continue
        con = connect()
        root = self.root.rstrip("/") + "/"
        n = 0
        for row in con.execute("SELECT id, path, vocal_s FROM tracks").fetchall():
            if not row["path"].startswith(root):
                continue
            v = found.get(unicodedata.normalize("NFC", row["path"][len(root):]))
            if v is not None and v != row["vocal_s"]:
                con.execute("UPDATE tracks SET vocal_s = ? WHERE id = ?", (v, row["id"]))
                n += 1
        return mtime, n

    TEMPO_FILE = "dinoradio-tempo.tsv"        # written into the music folder by analyse-music (on a Mac)

    def import_tempo(self, last_mtime=0.0):
        """Reads each song's tempo measured by analyse-music. A song is only updated if its file size still
        matches. Returns (new mtime, songs updated); does nothing if the file hasn't changed."""
        path = os.path.join(self.root, self.TEMPO_FILE)
        try:
            mtime = os.path.getmtime(path)
        except OSError:
            return last_mtime, 0
        if mtime <= last_mtime:
            return last_mtime, 0
        found = {}
        with open(path, encoding="utf-8", errors="replace") as f:
            for line in f:
                p = line.rstrip("\n").split("\t")
                if len(p) < 3 or p[0].startswith("#"):
                    continue
                try:
                    bpm, size = float(p[1]), int(p[2])
                except ValueError:
                    continue
                if 40 <= bpm <= 250:
                    found[unicodedata.normalize("NFC", p[0])] = (round(bpm, 1), size)
        con = connect()
        root = self.root.rstrip("/") + "/"
        n = 0
        for row in con.execute("SELECT id, path, size, mac_bpm FROM tracks").fetchall():
            if not row["path"].startswith(root):
                continue
            got = found.get(unicodedata.normalize("NFC", row["path"][len(root):]))
            if got is None or got[1] != row["size"] or got[0] == row["mac_bpm"]:
                continue
            con.execute("UPDATE tracks SET mac_bpm = ? WHERE id = ?", (got[0], row["id"]))
            n += 1
        return mtime, n

    LEVELS_FILE = "dinoradio-levels.tsv"      # written into the music folder by analyse-music (on a Mac/PC)

    def import_levels(self, last_mtime=0.0):
        """Reads the loudness and shape of each song measured by analyse-music, so the Pi needn't measure them
        itself. A song is only updated if its file size still matches. Returns (new mtime, songs updated)."""
        path = os.path.join(self.root, self.LEVELS_FILE)
        try:
            mtime = os.path.getmtime(path)
        except OSError:
            return last_mtime, 0
        if mtime <= last_mtime:
            return last_mtime, 0
        found = {}
        with open(path, encoding="utf-8", errors="replace") as f:
            for line in f:
                p = line.rstrip("\n").split("\t")
                if len(p) < 7 or p[0].startswith("#"):
                    continue
                try:
                    lufs = float(p[1])
                    shape = (float(p[2]), float(p[3]), float(p[4]), int(p[5])) if p[4] else None
                    method = int(p[7]) if len(p) > 7 and p[7].isdigit() else 1
                    found[unicodedata.normalize("NFC", p[0])] = (lufs, shape, int(p[6]), method)
                except ValueError:
                    continue
        con = connect()
        root = self.root.rstrip("/") + "/"
        n = 0
        for row in con.execute("SELECT id, path, size, duration, gain, end_s FROM tracks").fetchall():
            if not row["path"].startswith(root):
                continue
            got = found.get(unicodedata.normalize("NFC", row["path"][len(root):]))
            if got is None or got[2] != row["size"]:
                continue
            lufs, shape, _, method = got
            if not plausible(lufs) or (method < 2 and big_file(row)):
                continue        # a bad reading, or a surround/hi-res file measured the old way: the Pi measures it
            gain = max(-15.0, min(12.0, round(self.s.target_lufs - lufs, 2)))
            lead, mix, end, fade = shape if shape else (None, None, -1.0, None)
            if row["gain"] == gain and row["end_s"] == end:
                continue
            con.execute("UPDATE tracks SET gain = ?, lead_s = ?, mix_s = ?, end_s = ?, fade = ? WHERE id = ?",
                        (gain, lead, mix, end, fade, row["id"]))
            n += 1
        return mtime, n

    def vocal_counts(self):
        r = connect().execute("SELECT SUM(vocal_s >= 0), SUM(vocal_s < 0) FROM tracks").fetchone()
        t = connect().execute("SELECT SUM(tag_bpm > 0), SUM((tag_bpm IS NULL OR tag_bpm <= 0) AND mac_bpm > 0) "
                              "FROM tracks").fetchone()
        return {"vocals_known": r[0] or 0, "instrumental": r[1] or 0,
                "tempo_tag": t[0] or 0, "tempo_mac": t[1] or 0}

    # ------------------------------------------------------------------ loudness

    def measure(self, track_id: int, path: str, timeout: int = 240):
        """Measures a track's loudness (EBU R128) with ffmpeg and stores the gain for levelling.
        A track that can't be measured (damaged, or far too slow) is marked 0 dB - played as it is -
        so it isn't tried again and again. If the music folder itself has gone, nothing is marked."""
        try:
            # tags in odd encodings appear in ffmpeg's output, so never fail on decoding it
            # framelog=verbose also gives the loudness every 0.1 s - the shape of the song, for free
            out = subprocess.run(
                ["nice", "-n", "19", "ffmpeg", "-hide_banner", "-nostats", "-v", "verbose", "-i", path,
                 "-vn", "-af", MEASURE_AF, "-f", "null", "-"],
                capture_output=True, timeout=timeout).stderr.decode("utf-8", "replace")
            m = re.findall(r"I:\s*(-?\d+(?:\.\d+)?)\s*LUFS", out)
            shape = song_shape(out, float(m[-1])) if m else None
            if shape:
                connect().execute("UPDATE tracks SET lead_s = ?, mix_s = ?, end_s = ?, fade = ? WHERE id = ?",
                                  (*shape, track_id))
            if m and not plausible(float(m[-1])):
                log.warning("%s measured at %s LUFS, which can't be right - it will play as it is", path, m[-1])
                gain = 0.0
            elif m:
                gain = max(-15.0, min(12.0, round(self.s.target_lufs - float(m[-1]), 2)))
            elif not os.path.isdir(self.root):
                return None
            else:
                log.info("couldn't measure the loudness of %s - it will play as it is", path)
                gain = 0.0
        except subprocess.TimeoutExpired:
            log.info("measuring %s took too long - it will play as it is", path)
            gain = 0.0
        except OSError as e:
            log.debug("loudness not measured for %s: %s", path, e)
            return None
        con = connect()
        con.execute("UPDATE tracks SET gain = ? WHERE id = ?", (gain, track_id))
        # a song whose shape couldn't be worked out is marked so it isn't tried again (it plays the usual way)
        con.execute("UPDATE tracks SET end_s = -1 WHERE id = ? AND end_s IS NULL", (track_id,))
        return gain

    def next_unmeasured(self):
        return connect().execute(
            """SELECT id, path FROM tracks WHERE (gain IS NULL OR end_s IS NULL)
               AND (duration = 0 OR duration BETWEEN ? AND ?)
               ORDER BY gain IS NOT NULL, random() LIMIT 1""", (self.s.min_seconds, self.s.max_seconds)).fetchone()

    def counts(self) -> dict:
        con = connect()
        playable = "(duration = 0 OR duration BETWEEN ? AND ?)"
        args = (self.s.min_seconds, self.s.max_seconds)
        total = con.execute(f"SELECT COUNT(*) FROM tracks WHERE {playable}", args).fetchone()[0]
        levelled = con.execute(f"SELECT COUNT(*) FROM tracks WHERE gain IS NOT NULL AND {playable}", args).fetchone()[0]
        shaped = con.execute(f"SELECT COUNT(*) FROM tracks WHERE end_s IS NOT NULL AND {playable}", args).fetchone()[0]
        return dict(total=total, levelled=levelled, shaped=shaped)
