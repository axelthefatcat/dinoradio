#!/bin/bash
# Analyses a music library for Dino's Radio, on a Mac (Apple Silicon is quickest):
#   1. the volume and the shape of every song (how loud it is, where the sound starts and ends, whether
#      it fades out) - the same measurement the radio makes, but much faster, several songs at once;
#   2. the tempo (beats per minute), with DeepRhythm - a model trained to tell 70 from 140 BPM;
#   3. when the singing starts, by separating the vocals from the first 90 seconds with Demucs.
#
#   bash analyse-music.sh "/Volumes/music/<your music folder>"
#
# Point it at the folder the radio plays (the NAS share, connected in Finder). It writes
# dinoradio-levels.tsv, dinoradio-tempo.tsv and dinoradio-vocals.tsv into that folder as it goes; the radio reads them in by
# itself. Stop it with Ctrl+C whenever you like; run it again to carry on, and after adding music to do
# just the new songs.
set -euo pipefail

LIB="${1:-}"
[ -n "$LIB" ] && [ -d "$LIB" ] || { echo "usage: bash $0 \"/path/to/the music folder\""; exit 1; }
HOME_DIR="$HOME/dj-voice"
VENV="$HOME_DIR/demucs-venv"
mkdir -p "$HOME_DIR"
export PATH="$HOME/.local/bin:$PATH"
if ! command -v uv >/dev/null 2>&1; then
  curl -LsSf https://astral.sh/uv/install.sh | env UV_NO_MODIFY_PATH=1 sh
fi
if [ ! -f "$VENV/.ready" ]; then
  echo "== Installing the analysis tools (Demucs, about 2 GB) - once"
  uv venv --python 3.12 "$VENV"
  VIRTUAL_ENV="$VENV" uv pip install "demucs>=4.1" imageio-ffmpeg numpy
  touch "$VENV/.ready"
fi
if ! "$VENV/bin/python" -c "import librosa, deeprhythm, mutagen" >/dev/null 2>&1; then
  echo "== Installing the tempo finder (DeepRhythm) and tag writer - once"
  VIRTUAL_ENV="$VENV" uv pip install "librosa>=0.10" deeprhythm mutagen
fi
export PYTORCH_ENABLE_MPS_FALLBACK=1
caffeinate -i "$VENV/bin/python" - "$LIB" "${2:-}" <<'PY'
import concurrent.futures, os, re, subprocess, sys, time, unicodedata
import numpy as np

LIB = os.path.abspath(sys.argv[1])
MODE = sys.argv[2] if len(sys.argv) > 2 else ""          # "--write-tags": write tempo and volume into the tags
EXT = (".mp3", ".flac", ".m4a", ".ogg", ".opus", ".wav", ".aac", ".wma")
RATE = 44100
SECONDS = 90          # vocals almost always start within the first minute and a half


def nfc(s):
    return unicodedata.normalize("NFC", s)


_SONGS = {}


def songs_in(lib):
    """Every song in the folder: (relative path, full path, size). The folder is walked once per run
    (it's slow over the network), with a running count."""
    if lib in _SONGS:
        return _SONGS[lib]
    out, last = [], 0
    for folder, dirs, files in os.walk(lib):
        dirs[:] = [d for d in dirs if not d.startswith((".", "@", "#"))]
        for f in files:
            if f.lower().endswith(EXT) and not f.startswith("._"):
                full = os.path.join(folder, f)
                try:
                    out.append((nfc(os.path.relpath(full, lib)), full, str(os.path.getsize(full))))
                except OSError:
                    pass
                if time.time() - last > 0.5:
                    last = time.time()
                    live(f"  Looking through the music folder: {len(out):,} songs found so far")
    say(f"  Found {len(out):,} songs in the music folder.")
    _SONGS[lib] = out
    return out


def done_in(path, size_col):
    done = {}
    if os.path.exists(path):
        for line in open(path, encoding="utf-8", errors="replace"):
            p = line.rstrip("\n").split("\t")
            if len(p) > size_col and not p[0].startswith("#"):
                done[nfc(p[0])] = p[size_col]
    return done


def opened(path, header):
    new = not os.path.exists(path)
    f = open(path, "a", encoding="utf-8")
    if new:
        f.write(header + "\n")
    return f


def ahead(pool, fn, items, n):
    """Like pool.map, but only ever n jobs ahead - so finished results (whole decoded songs, say) can't
    pile up in memory faster than they're used."""
    import collections
    items = iter(items)
    jobs = collections.deque(pool.submit(fn, x) for _, x in zip(range(n), items))
    while jobs:
        job = jobs.popleft()
        for x in items:
            jobs.append(pool.submit(fn, x))
            break
        yield job.result()


TTY = sys.stdout.isatty()
STAGE = {"name": "", "n": 0, "of": 0}
_live = {"on": False, "shown": 0.0, "tenth": -1}


def title(text):
    """The Terminal window's title - so the progress shows even when the window is behind others."""
    if TTY:
        sys.stdout.write(f"\033]0;{text}\007")


def live(text):
    """A line that's redrawn in place (on a terminal), for the running progress."""
    if TTY:
        cols = max(40, os.get_terminal_size().columns - 1) if TTY else 200
        sys.stdout.write("\r\033[K" + text[:cols])
        sys.stdout.flush()
        _live["on"] = True


def say(text=""):
    """A line that stays - clearing the progress line first, so they don't run together."""
    if _live["on"]:
        sys.stdout.write("\r\033[K")
        _live["on"] = False
    print(text, flush=True)


def stage(n, of, name, done=None, todo=None):
    STAGE.update(name=name, n=n, of=of)
    _live["tenth"] = -1
    say(f"\n== Stage {n} of {of}: {name}")
    if todo is not None:
        say((f"   {done:,} songs already done, " if done is not None else "   ") + f"{todo:,} to do"
            + ("" if todo else " - nothing to do here"))
    title(f"Stage {n}/{of} {name}" + (f": 0 of {todo:,}" if todo else ""))


def hm(seconds):
    seconds = int(seconds)
    if seconds < 60:
        return f"{seconds}s"
    h, m = divmod(seconds // 60, 60)
    return f"{h}h {m:02d}m" if h else f"{m}m"


def progress(count, total, started, label, what):
    now = time.time()
    took = now - started
    each = took / count
    left = (total - count) * each
    pct = 100 * count / total
    name = os.path.splitext(os.path.basename(label))[0]
    eta = time.strftime("%H:%M", time.localtime(now + left))
    if left > 20 * 3600:
        eta = time.strftime("%a %H:%M", time.localtime(now + left))
    st = f"Stage {STAGE['n']} of {STAGE['of']}" if STAGE["n"] else ""
    tenth = int(pct // 10) if count < total else 10
    if not TTY:                                   # e.g. written to a file: a line every 10 songs
        if count % 10 == 0 or count == total:
            print(f"  {st}: {count:,} of {total:,} ({pct:.0f}%) - {each:.1f}s each - about {hm(left)} to go, "
                  f"done about {eta}  ({name[:40]}: {what})", flush=True)
        return
    if tenth > max(0, _live["tenth"]):       # a line that stays at every 10%, as a record
        _live["tenth"] = tenth
        say(f"   {tenth * 10:3d}%  {count:,} of {total:,} - {hm(took)} so far"
            + (f", about {hm(left)} to go (done about {eta})" if count < total else " - finished this stage"))
    if now - _live["shown"] >= 0.5 or count == total:
        _live["shown"] = now
        width = 20
        fill = int(width * count / total)
        bar = "█" * fill + "░" * (width - fill)
        live(f"  {bar} {pct:5.1f}%  {count:,}/{total:,}  ~{hm(left)} left (done ~{eta})  {each:.1f}s each"
             f"  | {name[:36]}: {what}")
        title(f"{st} {STAGE['name']}: {pct:.0f}% ({count:,}/{total:,}) ~{hm(left)} left")


# ------------------------------------------------------------------ 1. volume and shape
# (the same measurement as the radio's: copied from app/dinoradio/library.py)
_FRAME = re.compile(r"\bt:\s*([\d.]+)\s+TARGET:\S+\s+LUFS\s+M:\s*(-?[\d.]+)")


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


# measured on the music as the radio plays it (16-bit stereo, 44.1 kHz), so surround files come out right
MEASURE_AF = "aformat=sample_fmts=s16:sample_rates=44100:channel_layouts=stereo,ebur128=framelog=verbose:peak=true"
METHOD = "3"        # written in the 8th column: 3 also records the true peak (for ReplayGain tags); 2 didn't, and
                    # 1 measured surround files on every channel


def measure(full, ff):
    r = subprocess.run([ff, "-hide_banner", "-nostats", "-v", "verbose", "-i", full, "-vn",
                        "-af", MEASURE_AF, "-f", "null", "-"], capture_output=True, timeout=600)
    log = r.stderr.decode("utf-8", "replace")
    m = re.findall(r"I:\s*(-?\d+(?:\.\d+)?)\s*LUFS", log)
    if not m:
        return None
    lufs = float(m[-1])
    p = re.findall(r"Peak:\s*(-?\d+(?:\.\d+)?|-inf)\s*dBFS", log)
    peak = None if not p or p[-1] == "-inf" else round(10 ** (float(p[-1]) / 20), 6)    # dBFS -> 0..1+
    return lufs, song_shape(log, lufs), peak


def levels(ff):
    out_path = os.path.join(LIB, "dinoradio-levels.tsv")
    done = done_in(out_path, 6)
    method = done_in(out_path, 7)
    songs = songs_in(LIB)
    # new or changed songs, and songs measured by an earlier version (without the peak)
    todo = [s for s in songs if done.get(s[0]) != s[2] or method.get(s[0]) != METHOD]
    stage(1, 3, "Volume and endings", len(songs) - len(todo), len(todo))
    if not todo:
        return
    out = opened(out_path, "# Dino's Radio: loudness and shape. path<TAB>LUFS<TAB>start<TAB>next in<TAB>end<TAB>fades<TAB>size<TAB>method<TAB>true peak")
    workers = max(2, (os.cpu_count() or 4) - 2)
    started, count = time.time(), 0
    with concurrent.futures.ThreadPoolExecutor(workers) as pool:
        jobs = {pool.submit(measure, full, ff): (rel, size) for rel, full, size in todo}
        for job in concurrent.futures.as_completed(jobs):
            rel, size = jobs[job]
            try:
                got = job.result()
            except Exception as e:
                say(f"  skipped {rel}: {e}")
                continue
            if got is None:
                continue
            lufs, shape, peak = got
            cols = [f"{lufs:.1f}"] + ([f"{shape[0]}", f"{shape[1]}", f"{shape[2]}", str(shape[3])] if shape else ["", "", "", ""])
            out.write("\t".join([rel] + cols + [size, METHOD, "" if peak is None else f"{peak:.6f}"]) + "\n")
            out.flush()
            count += 1
            progress(count, len(todo), started, rel, f"{lufs:.1f} LUFS" + (", fades out" if shape and shape[3] else ""))
    out.close()


# ------------------------------------------------------------------ 2. tempo
TEMPO_SR = 22050


def decode_mono(path, ff, start="0", seconds=None):
    """A song (or part of it) as mono float32 at 22.05 kHz, or None."""
    cmd = [ff, "-v", "error", "-nostdin", "-ss", start, "-i", path]
    if seconds:
        cmd += ["-t", str(seconds)]
    r = subprocess.run(cmd + ["-vn", "-f", "f32le", "-ac", "1", "-ar", str(TEMPO_SR), "-"], capture_output=True)
    if r.returncode != 0 or len(r.stdout) < TEMPO_SR * 4 * 10:          # under 10 seconds: no use
        return None
    return np.frombuffer(r.stdout, np.float32).copy()


def tempo_simple(path, ff):
    """The fallback if DeepRhythm can't run: beat tracking (sometimes reads half or double the speed).
    Beats per minute, from up to two minutes from 30 seconds in (past any slow intro). None if not found."""
    import librosa
    sr = 22050
    y = None
    for start in ("30", "0"):
        r = subprocess.run([ff, "-v", "error", "-nostdin", "-ss", start, "-i", path, "-t", "120", "-vn",
                            "-f", "f32le", "-ac", "1", "-ar", str(sr), "-"], capture_output=True)
        if r.returncode == 0 and len(r.stdout) >= sr * 4 * 20:      # at least 20 seconds
            y = np.frombuffer(r.stdout, np.float32).copy()
            break
    if y is None:
        return None
    onset = librosa.onset.onset_strength(y=y, sr=sr)
    if float(onset.mean()) < 1e-3:
        return None                                    # silence
    bpm = float(np.atleast_1d(librosa.feature.tempo(onset_envelope=onset, sr=sr, start_bpm=110))[0])
    if not bpm:
        return None
    while bpm < 60:
        bpm *= 2
    while bpm > 190:
        bpm /= 2
    return round(bpm, 1)


def tempo(ff):
    out_path = os.path.join(LIB, "dinoradio-tempo.tsv")
    done = done_in(out_path, 2)
    how = done_in(out_path, 3)              # which method each was measured with
    # DeepRhythm, a model trained on real songs, rarely mistakes a song for half or double its speed;
    # if it can't run, simple beat tracking is used instead (and those songs are redone when it can)
    model = None
    try:
        import warnings
        warnings.filterwarnings("ignore")
        from deeprhythm import DeepRhythmPredictor
        model = DeepRhythmPredictor(quiet=True)
    except Exception as e:
        print(f"  (DeepRhythm didn't start: {e} - using simple beat tracking)", flush=True)
    method = "dr" if model is not None else "simple"
    songs = songs_in(LIB)
    todo = [s for s in songs if done.get(s[0]) != s[2] or (method == "dr" and how.get(s[0]) != "dr")]
    stage(2, 3, "Tempo", len(songs) - len(todo), len(todo))
    if not todo:
        return
    out = opened(out_path, "# Dino's Radio: tempo. path<TAB>beats per minute (blank = none found)<TAB>size<TAB>method")
    started, count = time.time(), 0

    def load(song):                          # decoding runs ahead in threads; the model takes them in turn
        rel, full, size = song
        try:
            if model is None:
                return song, tempo_simple(full, ff), None
            return song, decode_mono(full, ff), None
        except Exception as e:
            return song, None, e

    with concurrent.futures.ThreadPoolExecutor(3) as pool:
        for (rel, full, size), got, err in ahead(pool, load, todo, 4):
            if err is not None:
                say(f"  skipped {rel}: {err}")
                continue
            bpm = got
            if model is not None:
                bpm = None
                if got is not None:
                    try:
                        bpm = round(float(model.predict_from_audio(got, TEMPO_SR)), 1)
                    except Exception as e:
                        say(f"  skipped {rel}: {e}")
                        continue
            out.write(f"{rel}\t{'' if not bpm else bpm}\t{size}\t{method}\n")
            out.flush()
            count += 1
            got = None                       # let the decoded song go
            progress(count, len(todo), started, rel, f"{bpm:.0f} BPM" if bpm else "no beat found")
    out.close()


# ------------------------------------------------------------------ 3. when the singing starts
def decode(path, ff):
    """The first SECONDS of a song as float32 stereo at 44.1 kHz."""
    r = subprocess.run([ff, "-v", "error", "-nostdin", "-i", path, "-t", str(SECONDS), "-vn",
                        "-f", "f32le", "-ac", "2", "-ar", str(RATE), "-"], capture_output=True)
    if r.returncode != 0 or not r.stdout:
        return None
    return np.frombuffer(r.stdout, np.float32).reshape(-1, 2).T.copy()


def vocal_start(vocals, mix, rate=RATE):
    """When the separated vocals start (seconds), or None if the song is instrumental (so far).
    Looks for the vocals rising to near their usual level and staying there for a moment, so stray
    bits of other instruments left in the vocal track don't count."""
    v = vocals.mean(0) if vocals.ndim == 2 else vocals
    m = mix.mean(0) if mix.ndim == 2 else mix
    hop = rate // 10
    n = len(v) // hop
    if n < 20:
        return None
    vdb = 20 * np.log10(np.sqrt((v[:n * hop].reshape(n, hop) ** 2).mean(1)) + 1e-9)
    mdb = 20 * np.log10(np.sqrt((m[:n * hop].reshape(n, hop) ** 2).mean(1)) + 1e-9)
    loud = np.percentile(vdb, 95)
    if loud < np.percentile(mdb, 95) - 18 or loud < -45:
        return None                                  # never really there: instrumental
    on = vdb > loud - 15
    for i in range(n - 12):
        if on[i] and on[i:i + 12].sum() >= 8:        # 0.8 s of the next 1.2 s
            return round(i / 10, 1)
    return None


def vocals(ff):
    out_path = os.path.join(LIB, "dinoradio-vocals.tsv")
    old = os.path.join(LIB, ".dinoradio-vocals.tsv")      # the name an earlier version used (hidden)
    if os.path.exists(old) and not os.path.exists(out_path):
        os.rename(old, out_path)
    done = done_in(out_path, 2)
    todo = [s for s in songs_in(LIB) if done.get(s[0]) != s[2]]
    stage(3, 3, "When the singing starts", len(done), len(todo))
    if not todo:
        return
    import torch
    from demucs.pretrained import get_model
    from demucs.apply import apply_model
    model = get_model("htdemucs")
    model.eval()
    voc = model.sources.index("vocals")
    device = "mps" if torch.backends.mps.is_available() else "cpu"
    say(f"   separating on the {'Apple GPU' if device == 'mps' else 'CPU'}", flush=True)
    out = opened(out_path, "# Dino's Radio: when the singing starts. path<TAB>seconds (blank = instrumental)<TAB>size")
    started, count = time.time(), 0
    for rel, full, size in todo:
        try:
            mix = decode(full, ff)
            if mix is None or mix.shape[1] < RATE * 3:
                result = ""
            else:
                ref = mix.mean(0)
                x = torch.from_numpy((mix - ref.mean()) / (ref.std() + 1e-8))
                with torch.no_grad():
                    try:
                        stems = apply_model(model, x[None], device=device, split=True, overlap=0.1, progress=False)
                    except Exception as e:
                        if device == "cpu":
                            raise
                        say(f"  (the Apple GPU didn't work: {e} - using the CPU)")
                        device = "cpu"
                        stems = apply_model(model, x[None], device=device, split=True, overlap=0.1, progress=False)
                v = stems[0, voc].cpu().numpy() * float(ref.std()) + float(ref.mean())   # back to real level
                t = vocal_start(v, mix)
                result = "" if t is None else f"{t:.1f}"
        except KeyboardInterrupt:
            raise
        except Exception as e:
            say(f"  skipped {rel}: {e}")
            continue
        out.write(f"{rel}\t{result}\t{size}\n")
        out.flush()
        count += 1
        progress(count, len(todo), started, rel, result + "s" if result else "instrumental")
    out.close()


# ------------------------------------------------------------------ writing the results into the tags
REF_LUFS = -18.0            # ReplayGain 2.0's reference loudness


def last_lines(path):
    """{song: its last line, split} from a results file (a song's latest line is the one that counts)."""
    out = {}
    if os.path.exists(path):
        for line in open(path, encoding="utf-8", errors="replace"):
            p = line.rstrip("\n").split("\t")
            if p and p[0] and not p[0].startswith("#"):
                out[nfc(p[0])] = p
    return out


def song_name(full):
    """(artist, title, length in seconds) from a file's tags, falling back to an "Artist - Title" file name."""
    import mutagen
    artist = title = ""
    length = 0.0
    try:
        f = mutagen.File(full, easy=True)
        if f is not None:
            length = float(getattr(f.info, "length", 0) or 0)
            if f.tags is not None:
                artist = str((f.tags.get("artist") or [""])[0])
                title = str((f.tags.get("title") or [""])[0])
    except Exception:
        pass
    if not title:
        parts = [p.strip() for p in os.path.splitext(os.path.basename(full))[0].split(" - ")]
        parts = [p for p in parts if not re.fullmatch(r"[\d.\s]+", p)]     # drop track numbers
        if len(parts) >= 2:
            artist, title = parts[0], " - ".join(parts[1:])
        elif parts:
            title = parts[0]
    return artist, title, length


def plain(s):
    """For comparing names: lower case, without (Remastered), [Single Version], feat. ... and punctuation."""
    s = re.sub(r"[\(\[].*?[\)\]]", " ", s.lower())
    s = re.split(r"\s(?:feat\.?|ft\.?|featuring)\s", s)[0]
    return re.sub(r"[^a-z0-9]+", "", s)


def tempo_check(songs):
    """Songs that appear more than once (same title, and the same artist or nearly the same length) should
    have the same tempo. Where copies disagree by double or half - the usual tempo mistake - all of them get
    the slower reading. songs: [(rel, artist, title, length, bpm)]. Returns ({rel: new bpm}, [group report])."""
    by_title = {}
    for s in songs:
        if s[4] and plain(s[2]):
            by_title.setdefault(plain(s[2]), []).append(s)
    fixes, report = {}, []
    for same in by_title.values():
        if len(same) < 2:
            continue
        # join copies with the same artist, or within 8% of each other's length (a cover with the same title
        # and a different length is a different song)
        group = {i: i for i in range(len(same))}
        def top(i):
            while group[i] != i:
                i = group[i]
            return i
        for i in range(len(same)):
            for j in range(i + 1, len(same)):
                a, b = same[i], same[j]
                if (plain(a[1]) and plain(a[1]) == plain(b[1])) or \
                        (a[3] and b[3] and abs(a[3] - b[3]) <= 0.08 * max(a[3], b[3])):
                    group[top(j)] = top(i)
        groups = {}
        for i, s in enumerate(same):
            groups.setdefault(top(i), []).append(s)
        for g in groups.values():
            if len(g) < 2:
                continue
            slow = min(s[4] for s in g)
            if all(abs(s[4] - slow) <= 0.04 * slow or abs(s[4] - 2 * slow) <= 0.06 * slow for s in g) \
                    and any(abs(s[4] - 2 * slow) <= 0.06 * slow for s in g):
                for s in g:
                    if abs(s[4] - 2 * slow) <= 0.06 * slow:
                        fixes[s[0]] = slow
                report.append((g, slow))
    return fixes, report


def tags_present(full):
    """(can tag this file, its BPM tag or "", its ReplayGain track gain or "") - to skip songs already right"""
    import mutagen
    from mutagen.id3 import ID3
    f = mutagen.File(full)
    if f is None:
        return False, "", ""
    tags = f.tags
    if tags is None:
        return True, "", ""
    def first(v):
        v = v[0] if isinstance(v, (list, tuple)) and v else v
        return (bytes(v).decode("utf-8", "replace") if isinstance(v, (bytes, bytearray)) else str(v or "")).strip()
    if isinstance(tags, ID3):
        bpm = first(tags.getall("TBPM")[0].text) if tags.getall("TBPM") else ""
        gain = next((first(fr.text) for fr in tags.getall("TXXX") if str(fr.desc).lower() == "replaygain_track_gain"), "")
        if tags.getall("RVA2") and not gain:
            gain = "RVA2"                                    # old-style ReplayGain: replaced too
        return True, bpm, gain
    bpm = gain = ""
    for k, v in tags.items():
        k = str(k).lower()
        if k in ("bpm", "tmpo", "tempo") or k.endswith(":bpm"):
            bpm = first(v)
        elif k.endswith("replaygain_track_gain"):
            gain = first(v)
    return True, bpm, gain


def add_tags(full, bpm, gain_db, peak):
    """Adds a BPM tag and/or ReplayGain track gain and peak; touches nothing else."""
    import mutagen
    from mutagen.id3 import ID3, TBPM, TXXX
    from mutagen.mp4 import MP4, MP4FreeForm
    f = mutagen.File(full)
    if f is None:
        raise ValueError("not a file the tag writer knows")
    if isinstance(f, MP4):
        if bpm:
            f["tmpo"] = [int(round(bpm))]
        if gain_db is not None:
            for k in [k for k in f.keys() if k.lower().endswith(("replaygain_track_gain", "replaygain_track_peak"))]:
                del f[k]
            f["----:com.apple.iTunes:replaygain_track_gain"] = [MP4FreeForm(f"{gain_db:+.2f} dB".encode())]
            f["----:com.apple.iTunes:replaygain_track_peak"] = [MP4FreeForm(f"{peak:.6f}".encode())]
        f.save()
        return
    if f.tags is None:
        f.add_tags()
    t = f.tags
    if isinstance(t, ID3):                                       # MP3, AIFF, WAV
        if bpm:
            t.delall("TBPM")
            t.add(TBPM(encoding=3, text=[str(int(round(bpm)))]))
        if gain_db is not None:
            for fr in list(t.getall("TXXX")):
                if str(fr.desc).lower() in ("replaygain_track_gain", "replaygain_track_peak"):
                    del t[fr.HashKey]
            t.delall("RVA2")                                 # old-style ReplayGain
            t.add(TXXX(encoding=3, desc="REPLAYGAIN_TRACK_GAIN", text=[f"{gain_db:+.2f} dB"]))
            t.add(TXXX(encoding=3, desc="REPLAYGAIN_TRACK_PEAK", text=[f"{peak:.6f}"]))
        ver = t.version[1] if getattr(t, "version", None) else 4
        f.save(v2_version=3 if ver == 3 else 4)                 # keep the file's own ID3 version
        return
    if not hasattr(t, "__setitem__") or type(f).__name__ in ("ASF",):
        raise ValueError("this kind of file isn't tagged")
    if bpm:                                                      # FLAC, Ogg, Opus (Vorbis comments)
        for k in [k for k in t.keys() if k.lower() in ("tempo",)]:
            del t[k]
        t["BPM"] = str(int(round(bpm)))
    if gain_db is not None:
        t["REPLAYGAIN_TRACK_GAIN"] = f"{gain_db:+.2f} dB"
        t["REPLAYGAIN_TRACK_PEAK"] = f"{peak:.6f}"
    f.save()


def radio_fixes():
    """Tempos corrected with the double / halve buttons on the radio's status page: {song: bpm}.
    The radio's address is read from radio-address.txt next to this script (e.g. 192.168.1.222:8080),
    or found as dinoradio.local."""
    import urllib.request
    folder = os.environ.get("SCRIPTS_DIR") or LIB
    addrs = []
    try:
        addrs.append(open(os.path.join(folder, "radio-address.txt")).read().strip())
    except OSError:
        pass
    addrs.append("dinoradio.local:8080")
    for a in addrs:
        if not a:
            continue
        url = (a if a.startswith("http") else "http://" + a).rstrip("/") + "/api/bpm-fixes"
        try:
            text = urllib.request.urlopen(url, timeout=6).read().decode("utf-8", "replace")
        except Exception:
            continue
        fixes = {}
        for line in text.splitlines():
            p = line.split("\t")
            if len(p) == 2 and not p[0].startswith("#") and p[1].strip().isdigit():
                fixes[nfc(p[0])] = float(p[1])
        print(f"Tempo corrections from the radio: {len(fixes)}", flush=True)
        return fixes
    print("(Couldn't reach the radio for tempo corrections made on its status page - put its address, e.g.\n"
          " 192.168.1.222:8080, in radio-address.txt next to this script)", flush=True)
    return {}


def write_tags():
    """Writes the tempo (BPM) and volume (ReplayGain track gain and peak) into the songs, replacing any
    already there. Only from DeepRhythm's tempos and measurements with a peak; songs whose tags already
    match are left alone; asks first."""
    files = {k: os.path.join(LIB, f"dinoradio-{k}.tsv") for k in ("levels", "tempo", "vocals")}
    lines = {k: last_lines(p) for k, p in files.items()}
    fixes = radio_fixes()
    stage(1, 3, "Reading the measurements")
    title("Writing tags: looking through the music folder")
    candidates = []
    for rel, full, size in songs_in(LIB):
        lv, tp = lines["levels"].get(rel), lines["tempo"].get(rel)
        bpm = float(tp[1]) if tp and len(tp) > 3 and tp[3] == "dr" and tp[1] and tp[2] == size else None
        bpm = fixes.get(rel, bpm)                             # a correction made on the radio wins
        gain = peak = None
        if lv and len(lv) > 8 and lv[7] == METHOD and lv[8] and lv[1] and lv[6] == size:
            gain, peak = round(REF_LUFS - float(lv[1]), 2), float(lv[8])
        if bpm or gain is not None:
            candidates.append((rel, full, size, bpm, gain, peak))
    stage(2, 3, "Checking the tags already in the songs", None, len(candidates))

    def check(c):
        try:
            return c, tags_present(c[1]), song_name(c[1])
        except Exception:
            return c, (False, "", ""), ("", "", 0.0)
    checked, started = [], time.time()
    with concurrent.futures.ThreadPoolExecutor(8) as pool:
        for got in ahead(pool, check, candidates, 16):
            checked.append(got)
            progress(len(checked), len(candidates), started, got[0][0], "checked")
    say()

    # copies of the same song should agree on the tempo (see tempo_check)
    radio = fixes
    fixes, report = tempo_check([(c[0], n[0], n[1], n[2], c[3]) for c, _t, n in checked
                                 if c[3] and c[0] not in radio])
    if fixes:
        review = os.path.join(os.environ.get("SCRIPTS_DIR") or LIB, time.strftime("tempo-check-%Y-%m-%d-%H%M%S.txt"))
        with open(review, "w", encoding="utf-8") as r:
            r.write("# Songs that appear more than once whose tempos disagreed by double or half - all given the "
                    "slower one.\n# BPM measured<TAB>BPM used<TAB>path\n")
            for g, slow in sorted(report, key=lambda x: x[0][0][2].lower()):
                for s in g:
                    r.write(f"{s[4]:.0f}\t{slow:.0f}\t{s[0]}\n")
                r.write("\n")
        print(f"\nTempo check: {len(fixes)} songs read at double the speed of another copy of the same song - "
              f"they'll use the slower tempo. For example:")
        for g, slow in report[:5]:
            print(f"   {g[0][1]} - {g[0][2]}: " + ", ".join(f"{s[4]:.0f}" for s in g) + f"  ->  {slow:.0f} BPM")
        print(f"   (all of them are listed in {review})")
        # the radio's tempo file gets the same correction
        tempo_out = opened(files["tempo"], "")
        for rel, bpm in fixes.items():
            old = lines["tempo"].get(rel)
            if old and len(old) > 3:
                old = list(old)
                old[1] = f"{bpm:.1f}"
                lines["tempo"][rel] = old
                tempo_out.write("\t".join(old) + "\n")
        tempo_out.close()
        checked = [((c[0], c[1], c[2], fixes.get(c[0], c[3]), c[4], c[5]), t, n) for c, t, n in checked]

    # A BPM tag that's different from the one this script last wrote has been corrected by hand since:
    # keep it. (What was written is in the tags-written-....txt lists.)
    written = {}
    folder = os.environ.get("SCRIPTS_DIR") or LIB
    for name in sorted(n for n in os.listdir(folder) if n.startswith("tags-written-") and n.endswith(".txt")):
        for line in open(os.path.join(folder, name), encoding="utf-8", errors="replace"):
            p = line.rstrip("\n").split("\t")
            if len(p) > 1 and p[1] and not p[0].startswith("#"):
                written[nfc(p[0])] = p[1]
    kept = []
    todo, replacing = [], [0, 0]
    if True:
        for (rel, full, size, bpm, gain, peak), (ok, old_bpm, old_gain), _name in checked:
            if not ok:
                continue
            if rel in radio and lines["tempo"].get(rel) and lines["tempo"][rel][1] != f"{radio[rel]:.1f}":
                fixed = list(lines["tempo"][rel])             # the radio's tempo file gets the correction too
                fixed[1] = f"{radio[rel]:.1f}"
                lines["tempo"][rel] = fixed
                with opened(files["tempo"], "") as tout:
                    tout.write("\t".join(fixed) + "\n")
            if bpm and old_bpm and rel in written and old_bpm.split(".")[0] != written[rel] and rel not in radio:
                kept.append((rel, old_bpm, bpm))             # corrected by hand since: leave it
                bpm = None
            if bpm and old_bpm == str(int(round(bpm))):
                bpm = None                                   # already right
            if gain is not None and old_gain.replace(" ", "").lower() == f"{gain:+.2f}db":
                gain = None
            if bpm or gain is not None:
                todo.append((rel, full, size, bpm, gain, peak, old_bpm, old_gain))
                replacing[0] += bool(bpm and old_bpm)
                replacing[1] += bool(gain is not None and old_gain)
    n_bpm = sum(1 for t in todo if t[3])
    n_rg = sum(1 for t in todo if t[4] is not None)
    if kept:
        print(f"\nKeeping {len(kept)} BPM tags that have been changed by hand since they were written, e.g.:")
        for rel, old_bpm, bpm in kept[:5]:
            print(f"   {rel[-60:]}: keeping {old_bpm} (measured {bpm:.0f})")
    if not todo:
        print("\nEvery song's tags already match (or it hasn't been measured yet) - nothing to write.")
        return
    print(f"\n{len(todo)} songs would get tags: {n_bpm} a BPM tag ({replacing[0]} replacing one already there), "
          f"{n_rg} ReplayGain volume tags ({replacing[1]} replacing ones already there). For example:")
    shown = sorted(todo, key=lambda t: not (t[6] or t[7]))[:8]          # show some replacements first
    for rel, full, size, bpm, gain, peak, old_bpm, old_gain in shown:
        bits = ([f"BPM {int(round(bpm))}" + (f" (was {old_bpm})" if old_bpm else "")] if bpm else []) + \
               ([f"ReplayGain {gain:+.2f} dB" + (f" (was {old_gain})" if old_gain else "") + f", peak {peak:.3f}"]
                if gain is not None else [])
        print(f"   {rel[-60:]}:  {', '.join(bits)}")
    try:
        with open("/dev/tty") as tty:
            print("\nWrite these tags into the music files? [y/N] ", end="", flush=True)
            answer = tty.readline().strip().lower()
    except OSError:
        answer = ""
    if answer not in ("y", "yes"):
        print("Nothing written.")
        return
    record = os.path.join(os.environ.get("SCRIPTS_DIR") or LIB, time.strftime("tags-written-%Y-%m-%d-%H%M%S.txt"))
    rec = open(record, "a", encoding="utf-8")
    rec.write("# Tags written by Dino's Radio's analyse-music. path<TAB>BPM<TAB>ReplayGain track gain<TAB>peak"
              "<TAB>BPM before<TAB>ReplayGain before\n")
    outs = {k: opened(p, "") if os.path.exists(p) else None for k, p in files.items()}
    size_col = {"levels": 6, "tempo": 2, "vocals": 2}
    stage(3, 3, "Writing the tags", None, len(todo))
    started, count = time.time(), 0
    try:
        for rel, full, size, bpm, gain, peak, old_bpm, old_gain in todo:
            try:
                add_tags(full, bpm, gain, peak)
            except Exception as e:
                say(f"  skipped {rel}: {e}")
                continue
            rec.write(f"{rel}\t{int(round(bpm)) if bpm else ''}\t{'' if gain is None else f'{gain:+.2f} dB'}\t"
                      f"{'' if gain is None else f'{peak:.6f}'}\t{old_bpm if bpm else ''}\t{old_gain if gain is not None else ''}\n")
            rec.flush()
            # the music is unchanged, so the results still hold - but the file's size may have changed a little,
            # and size is how the radio matches them: record the new size so nothing is measured again
            new = str(os.path.getsize(full))
            if new != size:
                for k, out in outs.items():
                    old = lines[k].get(rel)
                    if out is not None and old is not None and len(old) > size_col[k] and old[size_col[k]] == size:
                        old = list(old)
                        old[size_col[k]] = new
                        out.write("\t".join(old) + "\n")
                        out.flush()
            count += 1
            progress(count, len(todo), started, rel, "tagged")
    finally:
        rec.close()
        for out in outs.values():
            if out is not None:
                out.close()
    say(f"\nTags written to {count:,} songs. The list is in {record}")
    title("Writing tags: finished")


try:
    import imageio_ffmpeg
    ff = imageio_ffmpeg.get_ffmpeg_exe()
    if MODE == "--write-tags":
        write_tags()
    else:
        say("Looking through the music folder (a few minutes for a big library on the network)...")
        began = time.time()
        levels(ff)
        tempo(ff)
        vocals(ff)
        say(f"\nFinished - all three stages done in {hm(time.time() - began)}.")
        title("Analysing music: finished")
except KeyboardInterrupt:
    say(f"\nStopped during stage {STAGE['n']} ({STAGE['name']}) - run it again to carry on where it left off.")
    title("Analysing music: stopped")
PY
