"""Chooses what plays next: mostly top 10 hits, then other chart hits, then album tracks."""
import datetime
import math
import functools
import logging
import random
import re
import time

from . import names
from .db import connect

log = logging.getLogger("picker")

GROUPS = ("top10", "chart", "other")
NO_GENRE = "(no genre)"
NO_STYLE = "(no style)"
_GENRE_SPLIT = re.compile(r"\s*[;/|,]\s*")
# Genres whose names contain a separator (Discogs uses these) - kept whole rather than split up
_WHOLE_GENRES = [(re.compile(r"folk\s*,\s*world\s*,?\s*(?:&|and)\s*country", re.I), "Folk, World & Country"),
                 (re.compile(r"funk\s*/\s*soul", re.I), "Funk / Soul")]


@functools.lru_cache(maxsize=20000)
def split_genres(raw) -> tuple:
    """'Rock; Folk, World, & Country' -> ['Rock', 'Folk, World & Country'] (as written, tidied)."""
    text, kept = raw or "", []
    for pattern, name in _WHOLE_GENRES:
        def keep(_m, name=name):
            kept.append(name)
            return f"\x00{len(kept) - 1}\x00"
        text = pattern.sub(keep, text)
    out = []
    for part in _GENRE_SPLIT.split(text):
        part = re.sub(r"\x00(\d+)\x00", lambda m: kept[int(m.group(1))], part).strip()
        if part:
            out.append(part)
    return tuple(out)
_CHRISTMAS = re.compile(r"christmas|xmas|santa|jingle bell|mistletoe|sleigh ride|rudolph", re.I)


@functools.lru_cache(maxsize=20000)
def genre_keys(raw) -> tuple:
    """'Pop/Rock; Soul' -> ['pop', 'rock', 'soul'] (lower case, tidy), or [] for no genre."""
    out = []
    for g in split_genres(raw):
        k = re.sub(r"[^\w&+']+", " ", g.lower()).strip()
        if k and k not in out:
            out.append(k)
    return tuple(out)


def decade_of(row) -> str:
    """'1980' for a song from the 80s - from the chart lookup's release year, else the file's year tag;
    'unknown' if neither."""
    y = row["year"] or row["tag_year"]
    return str(y // 10 * 10) if y and 1900 <= y < 2100 else "unknown"


@functools.lru_cache(maxsize=50000)
def style_keys(raw) -> tuple:
    """Styles are kept in the comment tag, separated by semicolons: 'Synth-pop; New Wave'."""
    out = []
    for g in (raw or "").split(";"):
        k = re.sub(r"[^\w&+']+", " ", g.lower()).strip()
        if k and k not in out:
            out.append(k)
    return tuple(out)


# Tempo groups for the Mix panel, slowest to fastest, by beats per minute: (key, name, from, up to)
TEMPOS = (("chilled", "Chilled", 0, 80), ("relaxed", "Relaxed", 80, 100), ("mid", "Mid-tempo", 100, 115),
          ("lively", "Lively", 115, 128), ("upbeat", "Upbeat", 128, 999))
TEMPO_ORDER = {k: i for i, (k, *_) in enumerate(TEMPOS)}


def tempo_range(lo, hi):
    """'under 80', '80-99' or '128 and over' (BPM)."""
    if lo <= 0:
        return f"under {hi}"
    if hi >= 999:
        return f"{lo} and over"
    return f"{lo}\u2013{hi - 1}"


def pace_jump(was, now):
    """+1 for a big step up in pace (three groups or more), -1 for a big step down, else 0."""
    if was not in TEMPO_ORDER or now not in TEMPO_ORDER:
        return 0
    d = TEMPO_ORDER[now] - TEMPO_ORDER[was]
    return 1 if d >= 3 else -1 if d <= -3 else 0


def bpm_of(row):
    """A song's tempo: corrected on the status page, else from its BPM tag, else as measured on the Mac.
    None if not known."""
    try:
        f = row["fix_bpm"] if "fix_bpm" in row.keys() else None
        if f and f > 0:
            return float(f)
        t = row["tag_bpm"]
        if t and t > 0:
            return float(t)
        m = row["mac_bpm"]
        return float(m) if m and m > 0 else None
    except (KeyError, IndexError, TypeError):
        return None


def tempo_of(row):
    """The tempo group's key (see TEMPOS), or 'unknown'."""
    b = bpm_of(row)
    if b is None:
        return "unknown"
    for key, _name, lo, hi in TEMPOS:
        if lo <= b < hi:
            return key
    return "unknown"


class Picker:
    def __init__(self, settings, rng=random):
        self.s = settings
        self.rng = rng
        # Changed on the fly from the web page: which genres (empty = all) and which groups play.
        self.live = {"genres": [], "styles": [], "groups": list(GROUPS), "not_genres": [], "not_styles": [],
                     "decades": [], "tempos": []}
        self.ignoring_live = False

    def set_live(self, genres, groups, styles=(), not_genres=(), not_styles=(), decades=(), tempos=()):
        self.live = {"genres": sorted({g for g in genres if g}), "styles": sorted({g for g in styles if g}),
                     "groups": [g for g in GROUPS if g in groups],
                     "not_genres": sorted({g for g in not_genres if g}), "not_styles": sorted({g for g in not_styles if g}),
                     "decades": sorted({str(d) for d in decades if d}),
                     "tempos": [k for k, *_ in TEMPOS + (("unknown",),) if k in (tempos or ())]}

    def live_matches(self, row) -> bool:
        """Does a song fit the genres and groups chosen on the web page?"""
        return self._fits(row, self.live)

    def _fits(self, row, live) -> bool:
        if self.group_of(row) not in live["groups"]:
            return False
        if live.get("decades") and decade_of(row) not in live["decades"]:
            return False
        if live.get("tempos") and tempo_of(row) not in live["tempos"]:
            return False
        # anything excluded never plays
        no = live.get("not_genres") or []
        if no:
            keys = genre_keys(row["genre"])
            if (not keys and NO_GENRE in no) or any(k in no for k in keys):
                return False
        no = live.get("not_styles") or []
        if no:
            keys = style_keys(row["styles"])
            if (not keys and NO_STYLE in no) or any(k in no for k in keys):
                return False
        # any of the chosen genres, and any of the chosen styles (nothing chosen = all)
        want = live["genres"]
        if want:
            keys = genre_keys(row["genre"])
            if not ((not keys and NO_GENRE in want) or any(k in want for k in keys)):
                return False
        want = live.get("styles") or []
        if want:
            keys = style_keys(row["styles"])
            if not ((not keys and NO_STYLE in want) or any(k in want for k in keys)):
                return False
        return True

    def _christmas_allowed(self) -> bool:
        mode = (self.s.christmas or "december").lower()
        if mode == "always":
            return True
        if mode == "never":
            return False
        return datetime.date.today().month == 12

    def _choose_group(self, groups=GROUPS) -> str:
        """A group, by the usual percentages - among the groups that are switched on, in the same ratio."""
        base = {"top10": self.s.top10_percent, "chart": self.s.chart_percent, "other": self.s.other_percent}
        weights = [max(0, base[g]) for g in groups]
        if sum(weights) == 0:
            weights = [1] * len(groups)
        return self.rng.choices(list(groups), weights=weights)[0]

    TRACKS_MAX_AGE = 30

    def invalidate(self):
        """The library has changed (scan, chart positions, styles): read it afresh next time."""
        self._cache = None

    def _tracks(self):
        cache = getattr(self, "_cache", None)
        if cache is not None and time.time() - cache[0] < self.TRACKS_MAX_AGE and cache[1] == self._christmas_allowed():
            return cache[2]
        rows = connect().execute(
            """SELECT t.id, t.path, t.artist, t.title, t.album, t.genre, t.styles, t.duration, t.chart_key, t.gain,
                      t.lead_s, t.mix_s, t.end_s, t.fade, t.vocal_s, t.year AS tag_year, t.tag_bpm, t.mac_bpm, t.fix_bpm,
                      c.country, c.position, c.year
               FROM tracks t LEFT JOIN charts c ON c.key = t.chart_key""").fetchall()
        christmas_ok = self._christmas_allowed()
        excluded = set(self.s.exclude_genres)
        out = []
        for r in rows:
            d = r["duration"] or 0
            if d and (d < self.s.min_seconds or d > self.s.max_seconds):
                continue
            genre = (r["genre"] or "").lower()
            if excluded and any(g in genre for g in excluded):
                continue
            if not christmas_ok and (_CHRISTMAS.search(r["genre"] or "") or _CHRISTMAS.search(r["title"] or "")
                                     or _CHRISTMAS.search(r["album"] or "") or _CHRISTMAS.search(r["styles"] or "")):
                continue
            out.append(r)
        self._cache = (time.time(), christmas_ok, out)
        return out

    @staticmethod
    def group_of(row) -> str:
        p = row["position"]
        if p is not None and p <= 10:
            return "top10"
        if p is not None and p <= 100:
            return "chart"
        return "other"

    def _tempo_target(self, after, when):
        """The tempo to aim for: close to the song before (so the pace drifts rather than jumps), and
        calmer late at night. None = no preference."""
        prev = bpm_of(after) if (after is not None and self.s.smooth_tempo) else None
        night = None
        if self.s.calmer_at_night:
            h = datetime.datetime.fromtimestamp(when or time.time()).hour
            a, b = self.s.night_from_hour, self.s.night_to_hour
            if (a <= h or h < b) if a > b else (a <= h < b):
                night = 90.0
        if prev and night:
            return (prev * night) ** 0.5 if prev > night else prev
        return prev or night

    def _by_tempo(self, cands, target):
        """One of the candidates, favouring those near the target tempo - but never ruling any out, so the
        music still varies. Songs whose tempo isn't known take their chances in the middle."""
        if target is None or len(cands) < 2:
            return self.rng.choice(cands)
        pool = cands if len(cands) <= 24 else self.rng.sample(cands, 24)
        weights = []
        for t in pool:
            b = bpm_of(t)
            if b is None:
                weights.append(0.35)
            else:
                d = abs(math.log2(b / target))           # 0.26 = a third faster or slower
                weights.append(0.08 + math.exp(-(d / 0.18) ** 2))
        return self.rng.choices(pool, weights=weights)[0]

    def pick(self, exclude_ids=(), exclude_artists=(), exclude_keys=(), after=None, when=None):
        """The next song (a database row), or None if the library is empty.
        exclude_artists / exclude_keys: songs already planned but not played yet.
        after: the song it follows (for a smooth change of tempo); when: roughly when it will play."""
        everything = [t for t in self._tracks() if t["id"] not in exclude_ids]
        if not everything:
            return None
        tracks = [t for t in everything if self.live_matches(t)]
        groups = [g for g in GROUPS if g in self.live["groups"]]
        if not tracks or not groups:
            # nothing fits the web page's choices (any more) - keep the music going regardless
            self.ignoring_live = True
            tracks, groups = everything, list(GROUPS)
        else:
            self.ignoring_live = False
        con = connect()
        since = time.time() - self.s.song_repeat_hours * 3600
        recent_songs = {r[0] for r in con.execute("SELECT chart_key FROM plays WHERE played > ?", (since,))}
        recent_songs |= set(exclude_keys)
        recent_artists = [r[0] for r in con.execute(
            "SELECT artist_key FROM plays ORDER BY id DESC LIMIT ?", (max(0, self.s.artist_gap),))]
        recent_artists = set(recent_artists) | set(exclude_artists)

        by_group = {g: [] for g in GROUPS}
        for t in tracks:
            by_group[self.group_of(t)].append(t)

        first = self._choose_group(groups)
        order = [first] + [g for g in groups if g != first]
        # Strictest rules first; relax them only if nothing at all fits
        for rules in ("both", "song", "none"):
            for g in order:
                cands = by_group[g]
                if rules in ("both", "song"):
                    cands = [t for t in cands if t["chart_key"] not in recent_songs]
                if rules == "both":
                    cands = [t for t in cands if names.artist_key(t["artist"]) not in recent_artists]
                if cands:
                    choice = self._by_tempo(cands, self._tempo_target(after, when))
                    if g != first or rules != "both":
                        log.debug("wanted %s, took %s (rules: %s)", first, g, rules)
                    return choice
        return None

    def catalogue(self, genres=None, groups=None, decades=None):
        """For the web page: every genre with how many songs have it, how many songs are in each group, and the
        styles - only those found among songs of the given genres/groups (all of them when none are given)."""
        style_filter = None
        if genres or groups or decades:
            style_filter = {"genres": sorted(set(genres or [])), "styles": [],
                            "groups": [g for g in GROUPS if g in (groups or GROUPS)],
                            "decades": sorted({str(d) for d in decades or []})}
        names_seen, counts = {}, {}
        snames, scounts, unread = {}, {}, 0
        groups = {g: 0 for g in GROUPS}
        decades = {}
        tempos = {k: 0 for k, *_ in TEMPOS}
        tempos["unknown"] = 0
        for t in self._tracks():
            groups[self.group_of(t)] += 1
            tempos[tempo_of(t)] += 1
            d = decade_of(t)
            decades[d] = decades.get(d, 0) + 1
            if t["styles"] is None:
                unread += 1
            elif style_filter is not None and not self._fits(t, style_filter):
                pass
            else:
                for raw in [p.strip() for p in t["styles"].split(";") if p.strip()] or [None]:
                    k = (style_keys(raw) or [NO_STYLE])[0] if raw else NO_STYLE
                    scounts[k] = scounts.get(k, 0) + 1
                    if raw:
                        snames.setdefault(k, {}).setdefault(raw, 0)
                        snames[k][raw] += 1
            raws = split_genres(t["genre"])
            keys = genre_keys(t["genre"]) or [NO_GENRE]
            for k in keys:
                counts[k] = counts.get(k, 0) + 1
            for raw in raws:
                k = (genre_keys(raw) or [None])[0]
                if k:
                    names_seen.setdefault(k, {}).setdefault(raw, 0)
                    names_seen[k][raw] += 1
        genres = []
        for k, n in counts.items():
            spellings = names_seen.get(k)
            name = max(spellings, key=spellings.get) if spellings else "(No genre)"
            genres.append({"key": k, "name": name, "count": n})
        genres.sort(key=lambda g: (-g["count"], g["name"].lower()))
        styles = []
        for k, n in scounts.items():
            sp = snames.get(k)
            styles.append({"key": k, "name": max(sp, key=sp.get) if sp else "(No style)", "count": n})
        styles.sort(key=lambda g: (-g["count"], g["name"].lower()))
        decade_list = [{"key": d, "name": (f"{d[2:]}s" if d < "2000" else f"{d}s") if d != "unknown" else "Year unknown",
                        "count": n} for d, n in sorted(decades.items(), key=lambda kv: (kv[0] == "unknown", kv[0]))]
        tempo_list = [{"key": k, "name": n, "range": tempo_range(lo, hi), "count": tempos[k]}
                      for k, n, lo, hi in TEMPOS]
        if tempos["unknown"]:
            tempo_list.append({"key": "unknown", "name": "Tempo unknown", "count": tempos["unknown"]})
        return {"genres": genres, "styles": styles, "groups": groups, "styles_unread": unread, "decades": decade_list,
                "tempos": tempo_list}

    def count_matching(self, genres, groups, styles=(), not_genres=(), not_styles=(), decades=(), tempos=()):
        saved = self.live
        try:
            self.set_live(genres, groups, styles, not_genres, not_styles, decades, tempos)
            return sum(1 for t in self._tracks() if self.live_matches(t))
        finally:
            self.live = saved

    @staticmethod
    def played(row):
        connect().execute("INSERT INTO plays(track_id, artist_key, chart_key, played) VALUES (?,?,?,?)",
                          (row["id"], names.artist_key(row["artist"]), row["chart_key"], time.time()))
        connect().execute("DELETE FROM plays WHERE played < ?", (time.time() - 60 * 86400,))
