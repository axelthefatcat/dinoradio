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
if ! "$VENV/bin/python" -c "import librosa, deeprhythm" >/dev/null 2>&1; then
  echo "== Installing the tempo finder (DeepRhythm) - once"
  VIRTUAL_ENV="$VENV" uv pip install "librosa>=0.10" deeprhythm
fi
export PYTORCH_ENABLE_MPS_FALLBACK=1
caffeinate -i "$VENV/bin/python" - "$LIB" <<'PY'
import concurrent.futures, os, re, subprocess, sys, time, unicodedata
import numpy as np

LIB = os.path.abspath(sys.argv[1])
EXT = (".mp3", ".flac", ".m4a", ".ogg", ".opus", ".wav", ".aac", ".wma")
RATE = 44100
SECONDS = 90          # vocals almost always start within the first minute and a half


def nfc(s):
    return unicodedata.normalize("NFC", s)


def songs_in(lib):
    out = []
    for folder, dirs, files in os.walk(lib):
        dirs[:] = [d for d in dirs if not d.startswith((".", "@", "#"))]
        for f in files:
            if f.lower().endswith(EXT) and not f.startswith("._"):
                full = os.path.join(folder, f)
                try:
                    out.append((nfc(os.path.relpath(full, lib)), full, str(os.path.getsize(full))))
                except OSError:
                    pass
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


def progress(count, total, started, label, what):
    if count % 10 == 0 or count == total:
        each = (time.time() - started) / count
        print(f"  {count} of {total} - {each:.1f}s a song - about {(total - count) * each / 3600:.1f} hours to go"
              f"   ({label[:55]}: {what})", flush=True)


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
MEASURE_AF = "aformat=sample_fmts=s16:sample_rates=44100:channel_layouts=stereo,ebur128=framelog=verbose"
METHOD = "2"        # written in the last column; earlier versions measured surround files on every channel


def measure(full, ff):
    r = subprocess.run([ff, "-hide_banner", "-nostats", "-v", "verbose", "-i", full, "-vn",
                        "-af", MEASURE_AF, "-f", "null", "-"], capture_output=True, timeout=600)
    log = r.stderr.decode("utf-8", "replace")
    m = re.findall(r"I:\s*(-?\d+(?:\.\d+)?)\s*LUFS", log)
    if not m:
        return None
    lufs = float(m[-1])
    return lufs, song_shape(log, lufs)


def more_than_stereo(full, ff):
    """Whether a file has more than two channels (just reads its header - instant)."""
    r = subprocess.run([ff, "-hide_banner", "-nostdin", "-i", full], capture_output=True, timeout=60)
    m = re.search(r"Audio: [^\n]*?Hz, ([^,\n]+)", r.stderr.decode("utf-8", "replace"))
    return bool(m) and m.group(1).strip() not in ("mono", "stereo", "1 channels", "2 channels")


def levels(ff):
    out_path = os.path.join(LIB, "dinoradio-levels.tsv")
    done = done_in(out_path, 6)
    method = done_in(out_path, 7)
    songs = songs_in(LIB)
    todo = [s for s in songs if done.get(s[0]) != s[2]]
    # songs measured by an earlier version: only surround (more than stereo) ones need doing again
    old = [s for s in songs if done.get(s[0]) == s[2] and method.get(s[0]) != METHOD]
    if old:
        print(f"  Checking {len(old)} songs measured by an earlier version for surround sound...", flush=True)
        with concurrent.futures.ThreadPoolExecutor(8) as pool:
            redo = [s for s, multi in zip(old, pool.map(lambda s: more_than_stereo(s[1], ff), old)) if multi]
        if redo:
            print(f"  {len(redo)} surround songs to measure again", flush=True)
        todo += redo
    print(f"\n== 1. Volume and endings: {len(done)} songs already done, {len(todo)} to do", flush=True)
    if not todo:
        return
    out = opened(out_path, "# Dino's Radio: loudness and shape. path<TAB>LUFS<TAB>start<TAB>next in<TAB>end<TAB>fades<TAB>size<TAB>method")
    workers = max(2, (os.cpu_count() or 4) - 2)
    started, count = time.time(), 0
    with concurrent.futures.ThreadPoolExecutor(workers) as pool:
        jobs = {pool.submit(measure, full, ff): (rel, size) for rel, full, size in todo}
        for job in concurrent.futures.as_completed(jobs):
            rel, size = jobs[job]
            try:
                got = job.result()
            except Exception as e:
                print(f"  skipped {rel}: {e}")
                continue
            if got is None:
                continue
            lufs, shape = got
            cols = [f"{lufs:.1f}"] + ([f"{shape[0]}", f"{shape[1]}", f"{shape[2]}", str(shape[3])] if shape else ["", "", "", ""])
            out.write("\t".join([rel] + cols + [size, METHOD]) + "\n")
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
    print(f"\n== 2. Tempo: {len(songs) - len(todo)} songs already done, {len(todo)} to do", flush=True)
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

    with concurrent.futures.ThreadPoolExecutor(4) as pool:
        for (rel, full, size), got, err in pool.map(load, todo):
            if err is not None:
                print(f"  skipped {rel}: {err}")
                continue
            bpm = got
            if model is not None:
                bpm = None
                if got is not None:
                    try:
                        bpm = round(float(model.predict_from_audio(got, TEMPO_SR)), 1)
                    except Exception as e:
                        print(f"  skipped {rel}: {e}")
                        continue
            out.write(f"{rel}\t{'' if not bpm else bpm}\t{size}\t{method}\n")
            out.flush()
            count += 1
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
    print(f"\n== 3. When the singing starts: {len(done)} songs already done, {len(todo)} to do", flush=True)
    if not todo:
        return
    import torch
    from demucs.pretrained import get_model
    from demucs.apply import apply_model
    model = get_model("htdemucs")
    model.eval()
    voc = model.sources.index("vocals")
    device = "mps" if torch.backends.mps.is_available() else "cpu"
    print(f"  separating on the {'Apple GPU' if device == 'mps' else 'CPU'}", flush=True)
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
                        print(f"  (the Apple GPU didn't work: {e} - using the CPU)")
                        device = "cpu"
                        stems = apply_model(model, x[None], device=device, split=True, overlap=0.1, progress=False)
                v = stems[0, voc].cpu().numpy() * float(ref.std()) + float(ref.mean())   # back to real level
                t = vocal_start(v, mix)
                result = "" if t is None else f"{t:.1f}"
        except KeyboardInterrupt:
            raise
        except Exception as e:
            print(f"  skipped {rel}: {e}")
            continue
        out.write(f"{rel}\t{result}\t{size}\n")
        out.flush()
        count += 1
        progress(count, len(todo), started, rel, result + "s" if result else "instrumental")
    out.close()


try:
    import imageio_ffmpeg
    ff = imageio_ffmpeg.get_ffmpeg_exe()
    levels(ff)
    tempo(ff)
    vocals(ff)
    print("\nFinished.")
except KeyboardInterrupt:
    print("\nStopped - run it again to carry on where it left off.")
PY
