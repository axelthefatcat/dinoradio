#!/bin/bash
# Finds when the singing starts in every song of a music library, for Dino's Radio's DJ.
# Runs on a Mac (Apple Silicon is quickest). For each song it separates the vocals from the first
# 90 seconds with Demucs and notes when they start - or that the song is instrumental.
#
#   bash find-vocal-starts.sh "/Volumes/music/Jukebox"
#
# Point it at the same music folder the radio plays (the NAS share, connected in Finder). It writes
# dinoradio-vocals.tsv into that folder as it goes, and the radio reads it in by itself.
# Stop it with Ctrl+C whenever you like; run it again to carry on (and later, to do new songs only).
set -euo pipefail

LIB="${1:-}"
[ -n "$LIB" ] && [ -d "$LIB" ] || { echo "usage: bash $0 \"/path/to/the music folder\""; exit 1; }
HOME_DIR="$HOME/dj-voice"
VENV="$HOME_DIR/demucs-venv"
mkdir -p "$HOME_DIR"
export PATH="$HOME/.local/bin:$PATH"
if ! command -v uv >/dev/null 2>&1; then
  curl -LsSf https://astral.sh/uv/install.sh | sh
fi
if [ ! -f "$VENV/.ready" ]; then
  echo "== Installing Demucs (vocal separation) - once"
  uv venv --python 3.12 "$VENV"
  VIRTUAL_ENV="$VENV" uv pip install "demucs>=4.1" imageio-ffmpeg numpy
  touch "$VENV/.ready"
fi
export PYTORCH_ENABLE_MPS_FALLBACK=1
caffeinate -i "$VENV/bin/python" - "$LIB" <<'PY'
import os, subprocess, sys, time, unicodedata
import numpy as np

LIB = os.path.abspath(sys.argv[1])
OUT = os.path.join(LIB, "dinoradio-vocals.tsv")
OLD = os.path.join(LIB, ".dinoradio-vocals.tsv")      # the name earlier versions used (hidden)
if os.path.exists(OLD) and not os.path.exists(OUT):
    os.rename(OLD, OUT)
EXT = (".mp3", ".flac", ".m4a", ".ogg", ".opus", ".wav", ".aac", ".wma")
SECONDS = 90          # vocals almost always start within the first minute and a half
RATE = 44100


def nfc(s):
    return unicodedata.normalize("NFC", s)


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
    need = 8                                         # 0.8 s of the next 1.2 s
    for i in range(n - 12):
        if on[i] and on[i:i + 12].sum() >= need:
            return round(i / 10, 1)
    return None


def main():
    import imageio_ffmpeg, torch
    from demucs.pretrained import get_model
    from demucs.apply import apply_model
    ff = imageio_ffmpeg.get_ffmpeg_exe()

    done = {}
    if os.path.exists(OUT):
        for line in open(OUT, encoding="utf-8", errors="replace"):
            p = line.rstrip("\n").split("\t")
            if len(p) >= 3 and not p[0].startswith("#"):
                done[nfc(p[0])] = p[2]               # relative path -> size when it was done
    songs = []
    for folder, dirs, files in os.walk(LIB):
        dirs[:] = [d for d in dirs if not d.startswith((".", "@", "#"))]
        for f in files:
            if f.lower().endswith(EXT) and not f.startswith("._"):
                full = os.path.join(folder, f)
                rel = nfc(os.path.relpath(full, LIB))
                try:
                    size = str(os.path.getsize(full))
                except OSError:
                    continue
                if done.get(rel) != size:
                    songs.append((rel, full, size))
    print(f"{len(done)} songs already done, {len(songs)} to do")
    if not songs:
        return

    model = get_model("htdemucs")
    model.eval()
    voc = model.sources.index("vocals")
    device = "mps" if torch.backends.mps.is_available() else "cpu"
    print(f"Separating on the {'Apple GPU' if device == 'mps' else 'CPU'}")

    new_file = not os.path.exists(OUT)
    out = open(OUT, "a", encoding="utf-8")
    if new_file:
        out.write("# Dino's Radio: when the singing starts. path<TAB>seconds (blank = instrumental)<TAB>file size\n")
    started, count = time.time(), 0
    for rel, full, size in songs:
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
                        if device != "cpu":
                            print(f"   (Apple GPU didn't work: {e} - using the CPU)")
                            device = "cpu"
                            stems = apply_model(model, x[None], device=device, split=True, overlap=0.1, progress=False)
                        else:
                            raise
                vocals = stems[0, voc].cpu().numpy() * float(ref.std()) + float(ref.mean())   # back to real level
                t = vocal_start(vocals, mix)
                result = "" if t is None else f"{t:.1f}"
        except KeyboardInterrupt:
            raise
        except Exception as e:
            print(f"   skipped {rel}: {e}")
            continue
        out.write(f"{rel}\t{result}\t{size}\n")
        out.flush()
        count += 1
        if count % 10 == 0 or count == len(songs):
            each = (time.time() - started) / count
            left = (len(songs) - count) * each / 3600
            print(f"{count} of {len(songs)} - {each:.1f}s a song - about {left:.1f} hours to go"
                  f"   ({rel[:60]}: {result or 'instrumental'})")
    print("Finished.")


try:
    main()
except KeyboardInterrupt:
    print("\nStopped - run it again to carry on where it left off.")
PY
