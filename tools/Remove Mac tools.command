#!/bin/bash
# Housekeeping: removes what the Dino's Radio helper scripts installed on this Mac.
# Double-click it in Finder. Choose "everything" for a clean sweep, or go through each group with its size.
# Finished voices (.onnx) and your recordings zip are copied to the NAS first (scripts/voice-backup),
# so nothing you made is lost. Nothing else on the NAS is touched.
HOME_DIR="$HOME/dj-voice"
NAS_BACKUP="/Volumes/music/scripts/voice-backup"
DL="$HOME/Downloads"
ALL=0
HUB="$HOME/.cache/torch/hub"
HF="$HOME/.cache/huggingface/hub"

say()  { printf "\n\033[1m%s\033[0m\n" "$*"; }
gone() { printf "   \033[32mremoved\033[0m %s\n" "$*"; }

size_of() {          # total size of the paths that exist
  local p have=()
  for p in "$@"; do [ -e "$p" ] && have+=("$p"); done
  [ ${#have[@]} -eq 0 ] && { echo ""; return; }
  du -sch "${have[@]}" 2>/dev/null | tail -1 | cut -f1
}

offer() {            # offer "Title" "explanation" default(y/n) paths...
  local title="$1" why="$2" def="$3"; shift 3
  local size; size=$(size_of "$@")
  [ -z "$size" ] && return
  say "$title ($size)"
  echo "   $why"
  local p; for p in "$@"; do [ -e "$p" ] && echo "     ${p/#$HOME/\~}"; done
  local a=y
  if [ "$ALL" != 1 ]; then
    local prompt="Remove? [y/N] "; [ "$def" = y ] && prompt="Remove? [Y/n] "
    read -r -p "   $prompt" a
    a=$(echo "${a:-$def}" | tr '[:upper:]' '[:lower:]')
  fi
  if [ "$a" = y ] || [ "$a" = yes ]; then
    for p in "$@"; do [ -e "$p" ] && rm -rf "$p" && gone "${p/#$HOME/\~}"; done
  else
    echo "   kept"
  fi
}

echo "Dino's Radio - removing the helper tools from this Mac"
echo "(The scripts and the dinoradio-*.tsv results on the NAS stay where they are.)"

if pgrep -f "piper.train" >/dev/null 2>&1 || pgrep -f "analyse-music" >/dev/null 2>&1 \
   || pgrep -f "find-vocal-starts" >/dev/null 2>&1 || pgrep -f "mlx_whisper" >/dev/null 2>&1; then
  echo
  echo "Something is still running (voice training or music analysis). Stop it first (Ctrl+C in its"
  echo "Terminal window), then run this again."
  read -r -p "Press Enter to close. " _
  exit 1
fi

echo
echo "  1) Remove everything (finished voices and your recordings zip are copied to the NAS first)"
echo "  2) Go through it one group at a time"
read -r -p "Choose 1 or 2 [2]: " mode
[ "$mode" = 1 ] && ALL=1

# --- 0. keep a copy of what you made on the NAS
keep=()
for f in "$HOME_DIR"/*.onnx "$HOME_DIR"/*.onnx.json "$DL"/dj-voice-dataset*.zip; do [ -e "$f" ] && keep+=("$f"); done
if [ ${#keep[@]} -gt 0 ]; then
  if [ -d /Volumes/music ] && mkdir -p "$NAS_BACKUP" 2>/dev/null && cp -p "${keep[@]}" "$NAS_BACKUP"/; then
    say "Copied your voices and recordings to the NAS: scripts/voice-backup"
    for f in "${keep[@]}"; do echo "     $(basename "$f")"; done
    BACKED_UP=1
  else
    say "Couldn't reach the NAS (/Volumes/music) - your voices and recordings will be kept on this Mac."
    BACKED_UP=0
  fi
fi

# --- 1. the music analysis (volume, endings, vocal starts)
demucs_files=()
if [ -x "$HOME_DIR/demucs-venv/bin/python" ]; then
  while IFS= read -r f; do
    [ -n "$f" ] && [ -e "$HUB/checkpoints/$f" ] && demucs_files+=("$HUB/checkpoints/$f")
  done < <("$HOME_DIR/demucs-venv/bin/python" -c "
import demucs, os
p = os.path.join(os.path.dirname(demucs.__file__), 'remote', 'files.txt')
print('\n'.join(l.strip().split('/')[-1] for l in open(p) if l.strip() and not l.startswith('#')))" 2>/dev/null)
fi
for d in "$HF"/models--*demucs* "$HF"/models--*htdemucs*; do [ -e "$d" ] && demucs_files+=("$d"); done
offer "Music analysis tools (Analyse new music)" \
  "Demucs and its model. Running 'Analyse new music' again reinstalls them (about 2 GB download)." y \
  "$HOME_DIR/demucs-venv" ${demucs_files[@]+"${demucs_files[@]}"}

# --- 2. preparing an audiobook for training
offer "Audiobook preparation tools (prepare-audiobook)" \
  "Whisper (speech-to-text) and its model." y \
  "$HOME_DIR/whisper-venv" "$HF/models--mlx-community--whisper-large-v3-turbo" \
  "$HOME_DIR"/dataset-*/.bin

# --- 3. voice training
runs=(); for d in "$HOME_DIR"/training*; do [ -d "$d" ] && runs+=("$d"); done
offer "Voice training tools (train-my-voice)" \
  "Piper's trainer, its Python packages, the starting voices and the quality-score model." y \
  "$HOME_DIR/venv" "$HOME_DIR/piper1-gpl" "$HOME_DIR"/*.ckpt \
  "$HUB/tarepan_SpeechMOS_v1.2.0" "$HUB/v1.2.0.zip"
offer "Voice training runs" \
  "The training checkpoints. Without them, training can't carry on where it stopped (the finished voices are separate, below)." n \
  ${runs[@]+"${runs[@]}"}

# --- 4. your own work: kept unless asked
voices=(); for f in "$HOME_DIR"/*.onnx "$HOME_DIR"/*.onnx.json; do [ -e "$f" ] && voices+=("$f"); done
data=(); for d in "$HOME_DIR"/dataset "$HOME_DIR"/dataset-*; do [ -d "$d" ] && data+=("$d"); done
zips=(); for f in "$DL"/dj-voice-dataset*.zip; do [ -e "$f" ] && zips+=("$f"); done
if [ "$ALL" = 1 ] && [ "${BACKED_UP:-1}" = 0 ]; then
  say "Keeping your trained voices and recordings (no copy on the NAS)"
else
  offer "Your trained voices" \
    "The finished voice files (copied to the NAS above, if it was connected)." n \
    ${voices[@]+"${voices[@]}"}
  offer "Your recordings and prepared audio" \
    "The clips the voices were trained from (your recordings zip was copied to the NAS above)." n \
    ${data[@]+"${data[@]}"} ${zips[@]+"${zips[@]}"} "$HOME_DIR/sample.wav" "$HOME_DIR/say.wav"
fi

# --- 4b. the scripts and recorder downloaded from the chat
dls=()
for f in "$DL"/train-my-voice*.sh "$DL"/prepare-audiobook*.sh "$DL"/find-vocal-starts*.sh \
         "$DL"/dj-voice-recorder*.html "$DL"/analyse-music*.sh; do [ -e "$f" ] && dls+=("$f"); done
offer "Downloaded scripts in Downloads" \
  "Copies of the voice scripts and the recorder page. The music scripts stay on the NAS." y \
  ${dls[@]+"${dls[@]}"}

# --- 5. uv, which installed the Pythons the tools used
uv_had=0; [ -e "$HOME/.local/bin/uv" ] && uv_had=1
offer "uv and the Python versions it installed" \
  "Only remove this if nothing else on your Mac uses uv." n \
  "$HOME/.local/bin/uv" "$HOME/.local/bin/uvx" "$HOME/.local/share/uv" "$HOME/.cache/uv"
if [ "$uv_had" = 1 ] && [ ! -e "$HOME/.local/bin/uv" ]; then
  # uv's installer added a line to the shell start-up files; take it out so Terminal doesn't complain
  rm -f "$HOME/.local/bin/env" "$HOME/.local/bin/env.fish"
  for rc in "$HOME/.zshrc" "$HOME/.zshenv" "$HOME/.zprofile" "$HOME/.bashrc" "$HOME/.bash_profile" "$HOME/.profile"; do
    if [ -f "$rc" ] && grep -q '\.local/bin/env' "$rc"; then
      sed -i '' '/\.local\/bin\/env/d' "$rc" && gone "uv's line in ${rc/#$HOME/\~}"
    fi
  done
  rmdir "$HOME/.local/bin" "$HOME/.local/share" "$HOME/.local" 2>/dev/null
fi
for d in "$HUB/checkpoints" "$HUB" "$HOME/.cache/torch" "$HF" "$HOME/.cache/huggingface"; do rmdir "$d" 2>/dev/null; done

# tidy up an empty folder
if [ -d "$HOME_DIR" ] && [ -z "$(ls -A "$HOME_DIR" 2>/dev/null | grep -v '^\.DS_Store$')" ]; then
  rm -rf "$HOME_DIR" && gone "~/dj-voice (empty)"
fi
echo
read -r -p "All done - press Enter to close. " _
