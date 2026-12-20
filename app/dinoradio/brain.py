"""Dino's Radio - the brain. Chooses the music, prepares the DJ, watches the NAS and feeds the audio engine."""
import argparse
import collections
import datetime
import itertools
import json
import logging
import os
import random
import signal
import socket
import socketserver
import sys
import subprocess
import threading
import time

from mutagen.mp3 import MP3

from . import backup, config, gate, listeners, names, nowplaying, voices, webui
from .charts import Charts
from .db import connect
from .dj import DJ
from .engine import Engine
from .library import Library
from .picker import GROUPS as PICKER_GROUPS, TEMPOS, Picker, _CHRISTMAS, bpm_of, pace_jump, tempo_of
from .weather import Weather

log = logging.getLogger("brain")
STATUS_FILE = os.path.join(config.RUN_DIR, "status.json")
SOCKET_FILE = os.path.join(config.RUN_DIR, "brain.sock")
REMOUNT = "/usr/local/sbin/dinoradio-remount"
AUDIO_EXT = (".mp3", ".flac", ".m4a", ".ogg", ".opus", ".wav", ".aac")


REMIND_SLACK = 7       # a "takes over in N minutes" reminder can be up to this many minutes either side


def picker_christmas(title):
    return bool(_CHRISTMAS.search(title or ""))


class Item:
    def __init__(self, kind, path, row=None, voice=None, title="", artist="", script=""):
        self.kind, self.path, self.row, self.voice = kind, path, row, list(voice or [])
        self.title, self.artist, self.script = title, artist, script
        self.rid = None
        self.tag = None
        self.pushed = 0.0
        self.started = None
        self.voice_sent = False
        self.talk_at = None             # seconds into the song for the DJ to start (None = the usual delay)


class Brain:
    def __init__(self, settings):
        self.s = settings
        self.stop = threading.Event()
        self.lib = Library(settings)
        self.charts = Charts(settings)
        self.picker = Picker(settings)
        self.dj = DJ(settings)
        self.voices = voices.VoiceCache(settings, {p.voice: p.model for p in self.dj.presenters}, self.stop)
        self.last_presenter = None      # who presented the last song (for handovers)
        self.reminded = set()           # (end of turn, minutes) reminders already given
        self.voices.filler = self._lines_to_voice_ahead
        self.listeners = listeners.Listeners(settings, self.stop)
        self.gate = gate.Gate(settings)
        self.plan = collections.deque()  # songs chosen in advance: {"row", "talk", "back", "prev_id", "ident"}
        self.plan_lock = threading.RLock()
        self.vocals_mtime = 0.0
        self.tempo_mtime = 0.0
        self.levels_mtime = 0.0
        self._load_live()
        self.silent_for = 0             # songs since the DJ last actually spoke
        self.weather_line = None        # (text, when) - waiting to be voiced / said
        self.say_at = 0
        self.ahead = {}                 # voice -> {"top10": [ready, total], "chart": [...]}
        self.ahead_checked = 0
        self.ahead_idle_until = 0
        self.weather = Weather(settings)
        self.engine = Engine(settings)
        self.items = {}                 # rid -> Item, pushed and not finished
        self.now = None                 # the Item on air
        self.preparing = False
        self.standby = False
        self.standby_since = None
        self.standby_test = False
        self.back_on_air = False
        self.ok_in_a_row = 0
        self.fail_in_a_row = 0
        self.nas_message = "Not checked yet"
        self.recent_standby = []
        self.say_next = None            # text to say over the next song once it's voiced (dinoradio say)
        self.load_failures = 0
        self.started = time.time()
        self.history = []               # recent (time, artist, title, kind)
        self.counter = itertools.count(1)

    # ================================================================== threads

    def run(self):
        os.makedirs(config.RUN_DIR, exist_ok=True)
        os.makedirs(config.SD_STANDBY, exist_ok=True)
        self.standby_count = 0
        connect()
        self.engine.run()
        threading.Thread(target=self._prepare_standby_voice, daemon=True, name="standby-voice").start()
        if self.dj.available:
            threading.Thread(target=self._keep_running, args=(self.voices.run,), daemon=True, name="voices").start()
        threading.Thread(target=self._keep_running, args=(self.listeners.run,), daemon=True, name="listeners").start()
        for target in (self._dj_loop, self._health_loop, self._scan_loop, self._charts_loop, self._levelling_loop,
                       self._backup_loop, self._control_server):
            threading.Thread(target=self._keep_running, args=(target,), daemon=True, name=target.__name__).start()
        if self.s.web_port:
            threading.Thread(target=webui.serve, args=(self, self.s.web_port), daemon=True, name="web").start()
        if self.s.gate_port:
            threading.Thread(target=self.gate.serve, daemon=True, name="gate").start()
        if self.s.public_port:
            threading.Thread(target=nowplaying.serve, args=(self, self.s.public_port), daemon=True,
                             name="nowplaying").start()
        log.info("Dino's Radio brain started - music folder %s", self.s.music_folder)
        last_status = 0
        while not self.stop.is_set():
            try:
                self._tick()
            except Exception:
                log.exception("tick failed")
            if time.time() - last_status >= 2:
                self._write_status()
                last_status = time.time()
            self.stop.wait(1)

    def _tick(self):
        alive = self.engine.alive()
        on_air = self.engine.on_air_tag
        newest_started = None
        for rid, item in list(self.items.items()):
            if item.started is None and on_air == item.tag:
                self._started(item)
            if item.started is not None:
                newest_started = item if newest_started is None or item.started > newest_started.started \
                    else newest_started
        for rid, item in list(self.items.items()):
            if item.started is None:
                failed = (alive is not None and rid not in alive) or time.time() - item.pushed > 1800
                if failed:
                    log.warning("couldn't play %s", item.path)
                    if item.kind == "song":
                        self.load_failures += 1
                    del self.items[rid]
            elif item is not newest_started and time.time() - item.started > 60:
                del self.items[rid]       # finished
        pending = [i for i in self.items.values() if i.started is None]
        if not pending and not self.preparing:
            self.preparing = True
            threading.Thread(target=self._prepare, daemon=True, name="prepare").start()

    def _started(self, item):
        item.started = time.time()
        self.now = item
        if item.kind == "song":
            self.picker.played(item.row)
            self.load_failures = 0
        self.history.insert(0, (time.strftime("%H:%M"), item.artist, item.title, item.kind, self._chart(item.row),
                                item.path, (item.row or {}).get("album") or "", time.time(), self._bpm(item.row)))
        del self.history[20:]
        when = ""
        if item.voice and item.talk_at is not None:
            when = (f" (timed to the vocals: starts {-item.talk_at:.1f}s before the song)" if item.talk_at < 0
                    else f" (timed to the vocals: starts {item.talk_at:.1f}s in)")
        log.info("on air: %s - %s%s", item.artist, item.title,
                 f'  [DJ{when}: "{item.script}"]' if item.voice and item.kind == "song" else ("  [DJ]" if item.voice else ""))

    def _keep_running(self, job):
        """Runs a background job, and starts it again if it ever stops with an error."""
        while not self.stop.is_set():
            try:
                job()
                return
            except Exception:
                log.exception("%s stopped with an error - restarting it in 30 seconds", job.__name__.strip("_"))
                self.stop.wait(30)

    # ================================================================== preparing the next item

    def _prepare(self):
        try:
            item = self._standby_item() if self.standby else self._song_item()
            if item is None:
                self.stop.wait(5)
                return
            item.tag = f"{os.getpid()}-{next(self.counter)}"
            gain = item.row["gain"] if item.row is not None and item.row["gain"] is not None \
                and self.s.levelling else 0.0
            shape = None
            if item.row is not None and (item.row.get("end_s") or 0) > 0:
                shape = (item.row["lead_s"], item.row["mix_s"], item.row["end_s"], item.row["fade"])
            at = item.talk_at if item.talk_at is not None else self.s.talk_delay_seconds
            rid = self.engine.push(item.path, gain_db=gain, tag=item.tag, title=item.title, artist=item.artist,
                                   shape=shape, link=item.voice, link_at=at)
            item.voice_sent = True       # the engine starts the link at the right moment
            item.rid = rid
            item.pushed = time.time()
            self.items[rid] = item
        except OSError as e:
            log.warning("prepare: %s", e)
            self.stop.wait(3)
        except Exception:
            log.exception("prepare failed")
            self.stop.wait(5)
        finally:
            self.preparing = False

    # ================================================================== changing the mix from the web page

    LIVE_FILE = os.path.join(config.DATA_DIR, "live.json")

    def _load_live(self):
        try:
            with open(self.LIVE_FILE) as f:
                d = json.load(f)
            self.picker.set_live(d.get("genres") or [], d.get("groups") or list(PICKER_GROUPS), d.get("styles") or [],
                                 d.get("not_genres") or [], d.get("not_styles") or [], d.get("decades") or [],
                                 d.get("tempos") or [])
            if any(d.get(k) for k in ("genres", "styles", "not_genres", "not_styles", "decades", "tempos")) \
                    or len(self.picker.live["groups"]) < 3:
                log.info("mix from the web page: %s", self._live_text())
        except (OSError, ValueError):
            pass

    def _live_text(self):
        lv = self.picker.live
        names = {"top10": "top 10 hits", "chart": "other chart hits", "other": "album tracks"}
        groups = "everything" if len(lv["groups"]) == 3 else " + ".join(names[g] for g in lv["groups"])
        if lv.get("decades"):
            groups += " from the " + ", ".join(("year unknown" if d == "unknown" else
                                                 (f"{d[2:]}s" if d < "2000" else f"{d}s")) for d in lv["decades"])
        if lv.get("tempos"):
            names = {k: n.lower() for k, n, *_ in TEMPOS}
            names["unknown"] = "tempo unknown"
            groups += ", " + " + ".join(names.get(t, t) for t in lv["tempos"])
        genres = "all genres" if not lv["genres"] else ", ".join(lv["genres"])
        styles = (", styles: " + ", ".join(lv["styles"])) if lv.get("styles") else ""
        nots = (lv.get("not_genres") or []) + (lv.get("not_styles") or [])
        nots = (", not: " + ", ".join(nots)) if nots else ""
        return f"{groups}, {genres}{styles}{nots}"

    def set_live(self, genres, groups, styles=(), not_genres=(), not_styles=(), decades=(), tempos=()):
        """New genres / mix from the web page. What's playing and the song already queued after it carry on
        as they are; planned songs that no longer fit are swapped for ones that do."""
        groups = [g for g in PICKER_GROUPS if g in (groups or [])]
        genres = sorted({str(g).strip().lower() for g in (genres or []) if str(g).strip()})
        styles = sorted({str(g).strip().lower() for g in (styles or []) if str(g).strip()})
        not_genres = sorted({str(g).strip().lower() for g in (not_genres or []) if str(g).strip()} - set(genres))
        not_styles = sorted({str(g).strip().lower() for g in (not_styles or []) if str(g).strip()} - set(styles))
        decades = sorted({str(d).strip() for d in (decades or []) if str(d).strip()})
        tempos = [str(t).strip() for t in (tempos or []) if str(t).strip()]
        if not groups:
            return False, "Choose at least one of top 10 hits, other chart hits or album tracks."
        n = self.picker.count_matching(genres, groups, styles, not_genres, not_styles, decades, tempos)
        if n == 0:
            return False, "No songs in the library fit that - nothing changed."
        with self.plan_lock:
            self.picker.set_live(genres, groups, styles, not_genres, not_styles, decades, tempos)
            tmp = self.LIVE_FILE + ".part"
            with open(tmp, "w") as f:
                json.dump(self.picker.live, f)
            os.replace(tmp, self.LIVE_FILE)
            before = len(self.plan)
            self.plan = collections.deque(e for e in self.plan if self.picker.live_matches(e["row"]))
            dropped = before - len(self.plan)
            # a "that was..." line must be about the song that really comes before
            prev = self._queued_row()
            for e in self.plan:
                if e["back"] and (prev is None or e["prev_id"] != prev["id"]):
                    e["back"] = self.dj.back_announce(prev) if prev is not None else None
                    e["prev_id"] = prev["id"] if prev is not None else None
                # "let's slow things down" only if it still does
                if e.get("pace") and not pace_jump(tempo_of(prev) if prev is not None else "unknown",
                                                    tempo_of(e["row"])):
                    e["pace"] = None
                prev = e["row"]
            self._plan_songs_locked()
        log.info("mix changed: %s (%d songs fit; %d planned song%s swapped)", self._live_text(), n,
                 dropped, "" if dropped == 1 else "s")
        msg = f"{n:,} songs fit. The song playing and the next one carry on; the new mix starts after that."
        if n < 40:
            msg += " That's only a few songs, so repeats will come round sooner than usual."
        return True, msg

    def live_info(self, genres=None, groups=None, decades=None):
        cat = self.picker.catalogue(genres=genres, groups=groups, decades=decades)
        lv = self.picker.live
        return {"genres": cat["genres"], "styles": cat["styles"], "styles_unread": cat["styles_unread"],
                "decades": cat["decades"], "tempos": cat["tempos"],
                "groups": cat["groups"], "chosen": lv,
                "matching": self.picker.count_matching(lv["genres"], lv["groups"], lv.get("styles") or [],
                                                       lv.get("not_genres") or [], lv.get("not_styles") or [],
                                                       lv.get("decades") or [], lv.get("tempos") or []),
                "ratio": {"top10": self.s.top10_percent, "chart": self.s.chart_percent,
                          "other": self.s.other_percent}}

    def _voice(self, p):
        return self.dj.presenters[p].voice if p < len(self.dj.presenters) else None

    def _play_len(self, row):
        """How long a song holds the air before the next one starts (seconds) - from its measured shape
        when it has one (start of the sound to the fade or the last note), else its length less the crossfade."""
        xf = self.s.crossfade_seconds
        if row is None:
            return 210 - xf
        if self.s.smart_endings and (row.get("end_s") or 0) > 0 and row.get("mix_s") is not None:
            lead = row.get("lead_s") or 0
            return max(5.0, (row["mix_s"] if row.get("fade") else row["end_s"]) - lead)
        return max(5.0, (row.get("duration") or 210) - xf)

    def _now_timing(self):
        """(seconds played, seconds it holds the air) for what's on now, or None."""
        n = self.now
        if n is None or not n.started:
            return None
        pos = self.engine.position(n.tag) if n.tag else None
        if pos is None:
            pos = time.time() - n.started
        return pos, self._play_len(n.row)

    def _pending(self):
        return sorted((i for i in self.items.values() if i.started is None), key=lambda i: i.pushed or 0)

    def _next_start(self):
        """Roughly when the next song to be pushed will start."""
        t = time.time()
        nt = self._now_timing()
        if nt is not None:
            t += max(0.0, nt[1] - nt[0])
        for i in self._pending():
            t += self._play_len(i.row)
        return t

    def _queued_row(self):
        """The last song already on its way to air (queued, else playing) - what the first planned song follows."""
        queued = [i for i in self.items.values() if i.row is not None and i.kind == "song"]
        if queued:
            return max(queued, key=lambda i: i.pushed or 0).row
        return self.now.row if self.now is not None and self.now.kind == "song" else None

    def _plan_songs(self):
        with self.plan_lock:
            self._plan_songs_locked()

    def _plan_songs_locked(self):
        """Keeps the next few songs chosen in advance, and asks for their DJ lines to be voiced -
        the nearest first, in the voice of whoever will be presenting when each one plays."""
        while len(self.plan) < max(1, self.s.plan_ahead):
            taken = [i.row for i in self.items.values() if i.row is not None] + [p["row"] for p in self.plan]
            before = self.plan[-1]["row"] if self.plan else self._queued_row()
            when = self._next_start() + sum(self._play_len(p["row"]) for p in self.plan)
            row = self.picker.pick(exclude_ids={r["id"] for r in taken},
                                   exclude_artists={names.artist_key(r["artist"]) for r in taken},
                                   exclude_keys={r["chart_key"] for r in taken}, after=before, when=when)
            if row is None:
                break
            if self.picker.ignoring_live and (self.plan or self._queued_row() is not None):
                # everything that fits the chosen mix is already planned - plan fewer songs rather than
                # step outside the mix (only if there's nothing else at all does anything else play)
                break
            if self.picker.ignoring_live:
                log.warning("nothing that fits the chosen mix is free to play - playing something else for now")
            row = dict(row)
            prev = self.plan[-1]["row"] if self.plan else self._queued_row()
            entry = {"row": row, "talk": False, "back": None, "prev_id": None, "ident": None, "pace": None}
            if self.dj.available:
                entry["talk"] = self.dj.should_talk(Picker.group_of(row))
                self.dj.note(entry["talk"])
                if entry["talk"] and prev is not None and random.random() * 100 < self.s.back_announce_chance:
                    entry["back"] = self.dj.back_announce(prev)
                    entry["prev_id"] = prev["id"]
                if entry["talk"] and random.random() * 100 < self.s.station_ident_chance:
                    entry["ident"] = random.randrange(100)       # which ident: chosen once the presenter is known
                # a big change of pace (three tempo groups or more): sometimes the DJ says so
                jump = pace_jump(tempo_of(prev) if prev is not None else "unknown", tempo_of(row))
                if entry["talk"] and jump and random.random() * 100 < self.s.pace_line_chance:
                    entry["pace"] = random.choice(self.dj.pace_lines(faster=jump > 0))
            self.plan.append(entry)
        if not self.dj.available:
            return
        eta = self._next_start()
        for n, e in enumerate(self.plan):
            e["p"] = self.dj.presenter_at(eta)
            eta += self._play_len(e["row"])
            voice = self._voice(e["p"])
            if e["talk"]:
                self.voices.want(self.dj.intro(e["row"]), 10 + n, voice=voice)
                self.voices.want(e["back"], 40 + n, voice=voice)
                if e["ident"] is not None:
                    self.voices.want(self._ident(e), 40 + n, voice=voice)
                if e.get("pace"):
                    self.voices.want(e["pace"], 15 + n, voice=voice)
        # the handover, in both voices, well before it's needed
        if len(self.dj.presenters) > 1:
            now_p = self.dj.presenter_at(time.time())
            nxt = (now_p + 1) % len(self.dj.presenters)
            outs, ins = self.dj.handover(now_p, nxt)
            for t in outs:
                self.voices.want(t, 20, voice=self._voice(now_p))
            for t in ins:
                self.voices.want(t, 20, voice=self._voice(nxt))
            after = (nxt + 1) % len(self.dj.presenters)
            for out_p, in_p, prio in ((now_p, nxt, 30), (nxt, after, 60)):
                for target in self.s.handover_reminders:
                    for m in range(max(1, target - REMIND_SLACK), target + REMIND_SLACK + 1):
                        self.voices.want(self.dj.handover_soon(out_p, in_p, m), prio, voice=self._voice(out_p))

    def _ident(self, entry):
        lines = self.dj.idents(entry.get("p", 0))
        return lines[entry["ident"] % len(lines)]

    def _song_item(self):
        self._plan_songs()
        if not self.plan:
            self.nas_message = "No music in the library yet"
            return None
        with self.plan_lock:
            if not self.plan:
                return None
            entry = self.plan.popleft()
        row = entry["row"]
        # Measure its loudness now if there's time (a song is playing); otherwise it plays unlevelled this once
        if (row["gain"] is None or row["end_s"] is None) and not self.standby and self.now is not None:
            row["gain"] = self.lib.measure(row["id"], row["path"], timeout=120)
            got = connect().execute("SELECT lead_s, mix_s, end_s, fade FROM tracks WHERE id = ?", (row["id"],)).fetchone()
            if got:
                row.update(dict(got))
        entry["start"] = self._next_start()
        entry["p"] = self.dj.presenter_at(entry["start"]) if self.dj.available else 0
        clips, words = self._link(entry)
        self._plan_songs()
        item = Item("song", row["path"], row=row, voice=clips, title=row["title"], artist=row["artist"],
                    script=" ".join(words))
        item.talk_at = self._talk_time(row, clips)
        return item

    def _talk_time(self, row, clips):
        """When to start the link so it finishes just before the singing starts - None for the usual time."""
        vocal = row.get("vocal_s")
        if not clips or not self.s.talk_up_intros or vocal is None or vocal < 0:
            return None
        if self.s.smart_endings and (row.get("end_s") or 0) > 0:
            vocal -= row.get("lead_s") or 0          # the silence before the music is skipped
        try:
            length = sum(MP3(c).info.length for c in clips) + 0.15 * len(clips)
        except Exception:
            return None
        start = vocal - length - 0.8                 # finish a moment before the vocals, as the music comes back up
        if start < -15:
            return None                              # far too long a link for this intro - talk as usual
        # a short intro: start over the end of the song before (as a DJ would), up to 15 seconds early
        return round(min(start, 30.0), 1)

    def _link(self, entry):
        """What the DJ says over this song: only lines whose voice clips are ready.
        Anything not voiced in time is simply left out - the song plays without a link."""
        if not self.dj.available:
            return [], []
        v = self.voices
        p = entry["p"]
        voice = self._voice(p)
        clips, words = [], []

        def add(text, kind=voices.KEEP, in_voice=None):
            f = v.ready(text, kind, in_voice or voice)
            if f:
                clips.append(f)
                words.append(text)
            return f

        special = False
        # a change of presenter: the outgoing one says goodbye, the new one says hello
        last = self.last_presenter
        self.last_presenter = p
        if last is not None and last != p and last < len(self.dj.presenters):
            outs, ins = self.dj.handover(last, p)
            o = [t for t in outs if v.ready(t, voices.KEEP, self._voice(last))]
            i = [t for t in ins if v.ready(t, voices.KEEP, voice)]
            if o and i:
                add(random.choice(o), in_voice=self._voice(last))
                add(random.choice(i))
                special = True
                log.info("handover: %s -> %s", self.dj.presenters[last].name or last,
                         self.dj.presenters[p].name or p)
        if self.back_on_air:
            self.back_on_air = False
            special = any(add(t) for t in random.sample(self.dj.back_lines(), 2)) or special
        if self.say_next:
            text, sv = self.say_next
            if add(text, voices.SHORT, sv):
                self.say_next, special = None, True
            elif time.time() - self.say_at > 3600:
                log.info("gave up waiting for the voice for: %s", text)
                self.say_next = None
        if self.weather_line and not special:
            text, when, wv = self.weather_line
            if add(text, voices.SHORT, wv):
                self.weather_line, special = None, True
            elif time.time() - when > 45 * 60:
                log.info("the weather wasn't voiced in time - skipped this hour")
                self.weather_line = None
        # near the end of a turn: "Alan takes over in thirty-seven minutes"
        if len(self.dj.presenters) > 1 and not special and self.s.handover_reminders:
            start = entry.get("start") or time.time()
            end = self.dj.shift_end(start)
            self.reminded = {k for k in self.reminded if k[0] > start - 3600}
            left = round((end - start - self.s.talk_delay_seconds) / 60)
            nxt = self.dj.presenter_at(end + 60)
            for target in self.s.handover_reminders:
                if (end, target) not in self.reminded and abs(left - target) <= REMIND_SLACK:
                    if add(self.dj.handover_soon(p, nxt, left)):
                        self.reminded.add((end, target))
                        special = True
                    break
        intro = self.dj.intro(entry["row"])
        if v.ready(intro, voices.KEEP, voice) and \
                (entry["talk"] or special or self.silent_for + 1 >= max(1, self.s.at_least_every)):
            if not special:
                if entry["back"]:
                    add(entry["back"])
                if entry["ident"] is not None:
                    add(self._ident(entry))
                if entry.get("pace"):
                    add(entry["pace"])
            add(intro)
        self.silent_for = 0 if clips else self.silent_for + 1
        return clips, words

    def _lines_to_voice_ahead(self):
        """For quiet moments: introductions for the top 10 hits, then the other chart hits,
        that haven't been voiced yet - in every presenter's voice. Also keeps count for the status page."""
        if not self.dj.available or time.time() < self.ahead_idle_until:
            return []
        rows = connect().execute(
            """SELECT t.artist, t.title, t.chart_key, c.country, c.position, c.year
               FROM tracks t JOIN charts c ON c.key = t.chart_key
               WHERE c.position BETWEEN 1 AND 100 GROUP BY t.chart_key ORDER BY c.position, t.chart_key""").fetchall()
        todo = {"top10": [], "chart": []}
        counts = {}
        christmas_ok = self.picker._christmas_allowed()
        voice_list = [p.voice for p in self.dj.presenters]
        for pr in self.dj.presenters:
            counts[pr.voice] = {"top10": [0, 0], "chart": [0, 0]}
        for r in rows:
            if not christmas_ok and picker_christmas(r["title"]):
                continue
            g = "top10" if r["position"] <= 10 else "chart"
            text = self.dj.intro(r)
            for voice in voice_list:
                counts[voice][g][1] += 1
                if self.voices.ready(text, voices.KEEP, voice):
                    counts[voice][g][0] += 1
                else:
                    todo[g].append((voice, text))
        self.ahead = counts
        out = todo["top10"][:8] + (todo["chart"][:8] if self.s.chart_chance > 0 else [])
        if not out:
            self.ahead_idle_until = time.time() + 600     # all done - look again in a while (new music)
        return out

    def _standby_item(self):
        files = config.standby_tracks(self.s)
        if not files:
            self.stop.wait(5)
            return None
        recent = self.recent_standby[-min(len(files) - 1, 20):] if len(files) > 1 else []
        path = random.choice([f for f in files if f not in recent] or files)
        self.recent_standby.append(path)
        del self.recent_standby[:-20]
        # the "please hold" message on the first standby track, then every few tracks
        voice = []
        msgs = self._standby_messages()
        if msgs and self.standby_count % max(1, self.s.message_every) == 0:
            voice = [random.choice(msgs)]
        self.standby_count += 1
        title, artist = os.path.splitext(os.path.basename(path))[0], self.s.name
        row = connect().execute("SELECT artist, title FROM tracks WHERE path LIKE ? LIMIT 1",
                                ("%/" + os.path.basename(path),)).fetchone()
        if row:
            artist, title = row["artist"], row["title"]
        return Item("standby", path, voice=voice, title=title, artist=artist,
                    script="(standby message)" if voice else "")

    def _standby_messages(self, first_only=False):
        """The 'please hold' clips in the voice of whoever is presenting (or anyone's, if theirs aren't ready)."""
        if not self.dj.available:
            return []
        voice = self._voice(self.dj.presenter_at(time.time()))
        lines = self.dj.standby_lines()[:2 if first_only else None]
        mine = [f for f in (self.voices.ready(t, voices.STANDBY, voice) for t in lines) if f]
        if mine:
            return mine
        for pr in self.dj.presenters:
            other = [f for f in (self.voices.ready(t, voices.STANDBY, pr.voice) for t in lines) if f]
            if other:
                return other
        return []

    def _prepare_standby_voice(self):
        """The 'please hold' messages are voiced first and kept, so they work without the NAS."""
        if not self.dj.available:
            return
        lines = self.dj.standby_lines()
        for n, pr in enumerate(self.dj.presenters):
            # the first apology straight away; the rest after the next songs' introductions
            for k, t in enumerate(lines):
                self.voices.want(t, 0 if k == 0 else 45 + n, voices.STANDBY, pr.voice)
            for t in self.dj.back_lines():
                self.voices.want(t, 45 + n, voice=pr.voice)
            for t in self.dj.idents(n):
                self.voices.want(t, 50 + n, voice=pr.voice)
        for t in lines:
            for pr in self.dj.presenters:
                self.voices.wait_for(t, voices.STANDBY, 3 * 3600, pr.voice)
        log.info("standby messages ready")

    def _dj_loop(self):
        """Fetches the weather when it's due, so it can be voiced before it's read out."""
        while not self.stop.is_set():
            if self.dj.available and not self.standby and self.weather_line is None:
                line = self.weather.take()
                if line:
                    voice = self._voice(self.dj.presenter_at(time.time() + 300))
                    self.weather_line = (line, time.time(), voice)
                    self.voices.want(line, 1, voices.SHORT, voice)
            self.stop.wait(30)

    # ================================================================== the NAS

    def _nas_ok(self) -> bool:
        root = self.s.music_folder
        con = connect()
        samples = [r[0] for r in con.execute("SELECT path FROM tracks ORDER BY random() LIMIT 2")]
        script = 'ls -d "$1" >/dev/null || exit 1; shift; [ $# -eq 0 ] && exit 0; ' \
                 'for f in "$@"; do head -c 65536 "$f" >/dev/null 2>&1 && exit 0; done; exit 1'
        try:
            r = subprocess.run(["timeout", "20", "sh", "-c", script, "check", root] + samples,
                               capture_output=True, timeout=30)
            return r.returncode == 0
        except (subprocess.SubprocessError, OSError):
            return False

    def _health_loop(self):
        while not self.stop.is_set():
            ok = self._nas_ok() and not self.standby_test
            if self.load_failures >= 2:
                ok = False
            if ok:
                self.ok_in_a_row += 1
                self.fail_in_a_row = 0
                self.nas_message = "Connected"
            else:
                self.fail_in_a_row += 1
                self.ok_in_a_row = 0
                self.nas_message = "Test standby" if self.standby_test else "Can't read the music folder"
                if not self.standby_test and self.fail_in_a_row % 3 == 2 and os.path.exists(REMOUNT):
                    log.info("trying to reconnect the music share")
                    subprocess.run(["sudo", "-n", REMOUNT], capture_output=True, timeout=60)
            if not self.standby and (self.fail_in_a_row >= 2 or self.standby_test):
                self._enter_standby()
            elif self.standby and self.ok_in_a_row >= 2:
                self._leave_standby()
            self.stop.wait(5 if self.standby_test or self.standby else self.s.check_seconds)

    def _enter_standby(self):
        log.warning("music library unavailable - going to standby")
        self.standby = True
        self.standby_since = time.time()
        self.standby_count = 1          # the apology plays now, so the next message comes a few tracks later
        self.load_failures = 0
        # Apologise straight away, then the standby loop takes over
        msgs = self._standby_messages(first_only=True)
        if msgs:
            try:
                self.engine.say(random.choice(msgs))
            except OSError:
                pass
        # Whatever is playing or queued from the NAS won't play now: clear it and start the standby loop
        for _ in range(30):
            if not self.preparing:
                break
            time.sleep(1)
        self.preparing = True
        self.engine.flush_and_skip()
        for rid, item in list(self.items.items()):
            if item.started is None:
                del self.items[rid]
        self._prepare()

    def _leave_standby(self):
        log.info("music library is back - back on air after %.0f minutes", (time.time() - self.standby_since) / 60)
        self.standby = False
        self.standby_since = None
        self.back_on_air = True
        self.load_failures = 0

    # ================================================================== background work

    def _scan_loop(self):
        last_quick = 0
        last_full_day = None
        while not self.stop.is_set():
            now = time.localtime()
            need_full = connect().execute("SELECT COUNT(*) FROM tracks").fetchone()[0] == 0
            due_full = now.tm_hour == self.s.full_rescan_hour and last_full_day != now.tm_yday
            due_quick = time.time() - last_quick >= self.s.rescan_minutes * 60
            if not self.standby and (need_full or due_full or due_quick or self.rescan_requested):
                full = due_full or self.rescan_requested == "full"
                self.rescan_requested = None
                try:
                    self.lib.scan(full=full, stop=self.stop)
                    if full:
                        last_full_day = now.tm_yday
                except OSError as e:
                    self.lib.message = f"Scan stopped: {e}"
                    log.warning(self.lib.message)
                last_quick = time.time()
                self.picker.invalidate()
                self.voices.tidy()
            if not self.standby and not self.rescan_requested:
                # songs scanned before styles were collected: read their comment tags (once, in the background)
                n = self.lib.read_missing_styles(stop=self.stop)
                if n:
                    self.picker.invalidate()
                    log.info("styles and years read for %d songs", n)
                # Results from analyse-music (run on a Mac): volume and endings, and when the singing starts.
                # Optional - without them the radio measures volume itself and the DJ uses the usual timing -
                # so a missing, half-copied or damaged file is skipped and tried again later.
                try:
                    self.levels_mtime, n = self.lib.import_levels(self.levels_mtime)
                    if n:
                        self.picker.invalidate()
                        log.info("volume and endings read for %d songs (measured on another computer)", n)
                except Exception as e:
                    log.warning("couldn't read %s (will try again): %s", self.lib.LEVELS_FILE, e)
                try:
                    self.vocals_mtime, n = self.lib.import_vocal_starts(self.vocals_mtime)
                    if n:
                        self.picker.invalidate()
                        log.info("vocal starts read for %d songs", n)
                except Exception as e:
                    log.warning("couldn't read the vocal starts file (will try again): %s", e)
                try:
                    self.tempo_mtime, n = self.lib.import_tempo(self.tempo_mtime)
                    if n:
                        self.picker.invalidate()
                        log.info("tempo read for %d songs (measured on another computer)", n)
                except Exception as e:
                    log.warning("couldn't read %s (will try again): %s", self.lib.TEMPO_FILE, e)
            self.stop.wait(20)

    rescan_requested = None
    backup_requested = False
    backup_message = "None yet"

    def _backup_loop(self):
        last_day = None
        latest = backup.latest(self.s) if not backup.drive_missing(self.s) else None
        if latest:
            self.backup_message = "Last: " + os.path.basename(latest)[len(backup.PREFIX):-7]
        while not self.stop.is_set():
            now = time.localtime()
            due = now.tm_hour == self.s.backup_hour and last_day != now.tm_yday
            if due or self.backup_requested:
                self.backup_requested = False
                try:
                    out = backup.make(self.s)
                    self.backup_message = "Last: " + os.path.basename(out)[len(backup.PREFIX):-7]
                    last_day = now.tm_yday
                except Exception as e:
                    self.backup_message = f"Failed {time.strftime('%d %b %H:%M')}: {e}"
                    log.warning("backup failed: %s", e)
                    if due:
                        last_day = now.tm_yday      # try again tomorrow (or: dinoradio backup)
            self.stop.wait(20)

    def _charts_loop(self):
        while not self.stop.is_set():
            worked = False
            if not self.standby:
                try:
                    worked = self.charts.look_up_one()
                except Exception:
                    log.exception("chart lookup failed")
            self.stop.wait(3 if worked else 60)        # gently - about one song every few seconds

    def _levelling_loop(self):
        while not self.stop.is_set():
            row = None
            if self.s.levelling and not self.standby and not self.lib.scanning:
                row = self.lib.next_unmeasured()
                if row is not None:
                    self.lib.measure(row["id"], row["path"])
            self.stop.wait(2 if row is not None else 300)

    # ================================================================== status and control

    def status(self) -> dict:
        pending = self._pending()
        now = self._item_info(self.now)
        nt = self._now_timing()
        if now is not None and nt is not None:
            now["elapsed"], now["length"] = round(nt[0]), round(nt[1])
        cur = self.engine.current
        if cur is not None and (self.now is None or not cur.tag):      # nothing queued yet, or a fallback track
            now = {"kind": "standby" if not cur.tag else "song", "artist": cur.artist, "title": cur.title, "dj": None}
        return {
            "station": self.s.name,
            "state": "STANDBY" if self.standby else ("ON AIR" if self.engine.encoder_ok else "NOT STREAMING"),
            "standby_minutes": round((time.time() - self.standby_since) / 60) if self.standby_since else None,
            "now": now,
            "next": self._item_info(pending[0]) if pending else None,
            "nas": self.nas_message,
            "library": self.lib.message,
            "levelling": {**self.lib.counts(), **self.lib.vocal_counts()},
            "charts": {**self.charts.counts(), "message": self.charts.message},
            "dj": ("on - " + self.voices.status()) if self.dj.available else
                  ("off" if not self.s.dj_enabled else "voice not installed"),
            "presenter": self._presenter_text() if self.dj.available else None,
            "mix": self._live_text(),
            "voiced_ahead": self._ahead_text() if self.dj.available else None,
            "coming_up": [self._coming(p) for p in list(self.plan)],
            "upcoming": self._upcoming(5),
            "listeners": self.listeners.status(),
            "keys": self.gate.status(),
            "standby_tracks": len(config.standby_tracks(self.s)),
            "standby_messages": len(self._standby_messages()),
            "backup": self.backup_message,
            "weather": self.weather.message,
            "history": self.history[:10],
            "played": [{"at": h[0], "artist": h[1], "title": h[2], "kind": h[3], "chart": h[4] if len(h) > 4 else None,
                        "bpm": h[8] if len(h) > 8 else None}
                       for h in self.history[1 if self.now is not None else 0:][:5]],
            "stream": f"http://<this pi>:{self.s.icecast_port}/{self.s.stream_mount}",
            "uptime_minutes": round((time.time() - self.started) / 60),
        }

    def _ahead_text(self):
        if not self.ahead:
            return "Counting..."
        parts = []
        for pr in self.dj.presenters:
            a = self.ahead.get(pr.voice)
            if not a:
                continue
            t, c = a["top10"], a["chart"]
            who = (pr.name or pr.voice) + ": " if len(self.dj.presenters) > 1 else ""
            parts.append(f"{who}top 10 hits {t[0]} of {t[1]}, other chart hits {c[0]} of {c[1]}")
        return "; ".join(parts) or "Counting..."

    def _presenter_text(self):
        now = time.time()
        pr = self.dj.presenters[self.dj.presenter_at(now)]
        name = pr.name or pr.voice
        if len(self.dj.presenters) < 2:
            return name
        end = self.dj.shift_end(now)
        nxt = self.dj.presenters[self.dj.presenter_at(end + 60)]
        return f"{name} until {time.strftime('%H:%M', time.localtime(end))}, then {nxt.name or nxt.voice}"

    @staticmethod
    def _chart(row):
        if row is None or not row.get("position"):
            return None
        return f'{row["country"]} {row["position"]}' + (f' ({row["year"]})' if row.get("year") else "")

    def _item_info(self, i):
        if i is None:
            return None
        d = {"kind": i.kind, "artist": i.artist, "title": i.title, "dj": i.script or None,
             "bpm": self._bpm(i.row)}
        if self._chart(i.row):
            d["chart"] = self._chart(i.row)
        return d

    def fix_bpm(self, factor):
        """Doubles or halves the tempo of the song on air (to the nearest whole number), for a song read at
        the wrong speed. Used at once; the Mac writes it into the song's BPM tag next time it writes tags."""
        n = self.now
        if n is None or n.row is None or factor not in (2, 0.5):
            raise ValueError("There's no song on air to correct")
        old = bpm_of(n.row)
        if not old:
            raise ValueError("This song's tempo isn't known yet")
        new = int(round(old * factor))
        if not 40 <= new <= 250:
            raise ValueError(f"{new} BPM isn't a likely tempo")
        connect().execute("UPDATE tracks SET fix_bpm = ? WHERE id = ?", (new, n.row["id"]))
        n.row = dict(n.row)
        n.row["fix_bpm"] = new
        self.picker.invalidate()
        log.info("tempo corrected: %s - %s, %s -> %d BPM", n.artist, n.title, f"{old:.0f}", new)
        return {"ok": True, "bpm": new, "was": int(round(old))}

    def bpm_fixes(self):
        """Tempos corrected on the status page, for the Mac to write into the tags: [(path in the music
        folder, bpm)]."""
        root = self.lib.root.rstrip("/") + "/"
        rows = connect().execute("SELECT path, fix_bpm FROM tracks WHERE fix_bpm > 0").fetchall()
        return [(r["path"][len(root):], int(r["fix_bpm"])) for r in rows if r["path"].startswith(root)]

    @staticmethod
    def _bpm(row):
        """The song's tempo as a whole number, or None if not known."""
        b = bpm_of(row) if row is not None else None
        return int(round(b)) if b else None

    def _upcoming(self, count):
        """The next few songs - queued first, then planned - with roughly when each will start."""
        out = []
        t = self._next_start() - sum(self._play_len(i.row) for i in self._pending())
        for i in self._pending():
            d = self._item_info(i)
            d["dj"] = "on" if i.voice else None
            d["script"] = i.script or None
            out.append(d)
        plan = list(self.plan)          # (a copy - without waiting for the planner)
        for e in plan:
            d = self._coming(e)
            d["kind"] = "song"
            if self._chart(e["row"]):
                d["chart"] = self._chart(e["row"])
            out.append(d)
        rows = [i.row for i in self._pending()] + [e["row"] for e in plan]
        paths = [i.path for i in self._pending()] + [e["row"]["path"] for e in plan]
        for d, row, path in zip(out, rows, paths):
            d["path"], d["album"], d["eta_ts"] = path, (row or {}).get("album") or "", round(t)
            d["eta"] = time.strftime("%H:%M", time.localtime(t))
            d["in_min"] = max(0, round((t - time.time()) / 60))
            t += self._play_len(row)
        return out[:count]

    def _coming(self, e):
        info = {"artist": e["row"]["artist"], "title": e["row"]["title"], "dj": None, "bpm": self._bpm(e["row"])}
        if e["talk"] and self.dj.available:
            voice = self._voice(e.get("p", 0))
            info["dj"] = "ready" if self.voices.ready(self.dj.intro(e["row"]), voices.KEEP, voice) else "waiting"
            if len(self.dj.presenters) > 1:
                info["presenter"] = self.dj.presenters[e.get("p", 0)].name or voice
        return info

    def _write_status(self):
        try:
            tmp = STATUS_FILE + ".tmp"
            with open(tmp, "w") as f:
                json.dump(self.status(), f, indent=1)
            os.replace(tmp, STATUS_FILE)
        except Exception as e:
            log.debug("status not written: %s", e)

    def handle(self, line: str) -> str:
        cmd, _, arg = line.strip().partition(" ")
        if cmd == "status":
            return json.dumps(self.status())
        if cmd == "keys":
            try:
                return json.dumps(self.gate.command(arg))
            except ValueError as e:
                return json.dumps({"ok": False, "message": str(e)})
        if cmd == "skip":
            self.engine.skip()
            return "Skipped."
        if cmd == "rescan":
            self.rescan_requested = "full" if arg == "full" else "quick"
            return "Rescan started." if not self.standby else "On standby - will rescan when the NAS is back."
        if cmd == "backup":
            self.backup_requested = True
            return f"Backing up to {backup.folder_for(self.s)} - check with: dinoradio status"
        if cmd == "weather":
            if not self.weather.enabled:
                return "No weather location is set - add one with: dinoradio settings  ([weather] location)"
            self.weather.next_due = datetime.datetime.now()
            return ("Getting the weather now. The DJ reads it over the first song after it's been voiced "
                    "(a few minutes - longer with a high-quality voice).")
        if cmd == "say":
            if not self.dj.available:
                return "The DJ voice isn't available."
            voice = self._voice(self.dj.presenter_at(time.time() + 300))
            self.say_next = (arg.strip(), voice)
            self.say_at = time.time()
            self.voices.want(arg.strip(), 0, voices.SHORT, voice)
            return ("The DJ will say that over the first song after it's been voiced "
                    "(a few minutes - longer with a high-quality voice).")
        if cmd == "standby":
            self.standby_test = arg.strip() == "on"
            return "Standby test on - it switches over within a few seconds." if self.standby_test \
                else "Standby test off - back on air within a few seconds."
        return "Unknown command"

    def _control_server(self):
        brain = self

        class Handler(socketserver.StreamRequestHandler):
            def handle(self):
                line = self.rfile.readline().decode("utf-8", "replace")
                try:
                    reply = brain.handle(line)
                except Exception as e:
                    reply = f"Error: {e}"
                self.wfile.write(reply.encode("utf-8") + b"\n")

        try:
            os.remove(SOCKET_FILE)
        except OSError:
            pass
        server = socketserver.ThreadingUnixStreamServer(SOCKET_FILE, Handler)
        os.chmod(SOCKET_FILE, 0o666)
        server.serve_forever()


def main():
    ap = argparse.ArgumentParser(description="Dino's Radio brain")
    ap.add_argument("--scan", action="store_true", help="scan the music folder and exit")
    ap.add_argument("--fill-standby", type=int, metavar="N", help="copy N random tracks to the standby folder and exit")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    logging.getLogger().addHandler(webui.LOG)
    s = config.load()
    if args.scan:
        print(Library(s).scan(full=True))
        return
    if args.fill_standby:
        fill_standby(s, args.fill_standby)
        return
    brain = Brain(s)
    signal.signal(signal.SIGTERM, lambda *a: brain.stop.set())
    brain.run()


def random_files(root: str, n: int, tries: int = 400):
    """n random songs without reading the whole library: wander down random folders."""
    found = set()
    for _ in range(tries):
        if len(found) >= n:
            break
        folder = root
        for _depth in range(6):
            try:
                entries = [e for e in os.scandir(folder) if not e.name.startswith((".", "@", "#"))]
            except OSError:
                break
            songs = [e.path for e in entries if e.is_file() and e.name.lower().endswith(AUDIO_EXT)
                     and 2_000_000 < e.stat().st_size < 60_000_000]
            dirs = [e.path for e in entries if e.is_dir()]
            if songs and (not dirs or random.random() < 0.6):
                found.add(random.choice(songs))
                break
            if not dirs:
                break
            folder = random.choice(dirs)
    return list(found)


def fill_standby(s, n: int):
    """Copies n more songs from the library to the standby folder (normally on the USB drive):
    top 10 hits first, one per artist, leaving at least 500 MB free on the drive."""
    import shutil
    folder = s.standby_folder
    if folder.startswith(config.USB_MOUNT + "/") and not os.path.ismount(config.USB_MOUNT):
        sys.exit("The USB drive isn't plugged in.")
    os.makedirs(folder, exist_ok=True)
    have = set(os.listdir(folder))
    rows = connect().execute(
        """SELECT t.path, t.artist FROM tracks t LEFT JOIN charts c ON c.key = t.chart_key
           WHERE t.duration BETWEEN 120 AND 420
           ORDER BY CASE WHEN c.position <= 10 THEN 0 WHEN c.position <= 40 THEN 1 ELSE 2 END, random()
           LIMIT ?""", (n * 20,)).fetchall()
    candidates, artists = [], set()
    for path, artist in rows:
        a = (artist or "").lower()
        if os.path.basename(path) in have or a in artists:
            continue
        artists.add(a)
        candidates.append(path)
    if not candidates:
        candidates = [p for p in random_files(s.music_folder, n) if os.path.basename(p) not in have]
    copied = 0
    for path in candidates[:n]:
        if shutil.disk_usage(folder).free < 500_000_000:
            print("Stopping - the drive is nearly full")
            break
        dest = os.path.join(folder, os.path.basename(path))
        try:
            shutil.copyfile(path, dest + ".part")
            os.replace(dest + ".part", dest)
            copied += 1
            print(f"  {copied:3}  {os.path.basename(path)}")
        except OSError as e:
            print(f"  skipped {os.path.basename(path)}: {e}")
    total = len([f for f in os.listdir(folder) if f.lower().endswith(AUDIO_EXT)])
    print(f"Copied {copied} - the standby folder now has {total} tracks "
          f"({shutil.disk_usage(folder).free / 1e9:.1f} GB free)")


if __name__ == "__main__":
    main()
