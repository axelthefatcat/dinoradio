#!/bin/bash
# Double-click in Finder. Keep it (with analyse-music.sh) in a "scripts" folder on the share with the music.
#   1 - installs the analysis tools if they aren't there (about 2 GB, once) and analyses the music:
#       the volume and endings of new songs, and when the singing starts. Songs already done are skipped.
#   2 - removes the analysis tools from this Mac again. The results stay on the NAS for the radio.
#   3 - writes the tempo (BPM) and volume (ReplayGain) into the songs' own tags - only where they're
#       missing, and only after showing what it would do and asking.
cd "$(dirname "$0")" || exit 1
HOME_DIR="$HOME/dj-voice"
HUB="$HOME/.cache/torch/hub"
HF="$HOME/.cache/huggingface/hub"

close() { echo; read -r -p "${1:-Finished} - press Enter to close this window. " _; exit "${2:-0}"; }

echo "Dino's Radio - music analysis"
echo
echo "  1) Install the tools (if needed) and analyse the music"
echo "  2) Remove the tools from this Mac"
echo "  3) Write the tempo and volume into the songs' tags (after analysing; asks first)"
echo
read -r -p "Choose 1, 2 or 3: " choice
export SCRIPTS_DIR="$PWD"

case "$choice" in
1|3)
  # The music folder is remembered in music-folder.txt beside this script (relative to it, so it works
  # from any Mac that has the share connected). The first time, it asks.
  SAVED="music-folder.txt"
  MUSIC=""
  if [ -f "$SAVED" ]; then
    MUSIC="$(cd "$(head -1 "$SAVED")" 2>/dev/null && pwd)"
    [ -n "$MUSIC" ] || echo "The music folder saved last time ($(head -1 "$SAVED")) can't be found."
  fi
  while [ -z "$MUSIC" ]; do
    echo
    echo "Which folder is the music in? It must be the same folder the radio plays from."
    echo "Drag it from Finder into this window, then press Enter:"
    read -r m
    m="${m%"${m##*[![:space:]]}"}"; m="${m//\\ / }"; m="${m%/}"; m="${m#\'}"; m="${m%\'}"
    if [ -d "$m" ]; then
      MUSIC="$(cd "$m" && pwd)"
      python3 -c 'import os,sys; print(os.path.relpath(sys.argv[1], sys.argv[2]))' "$MUSIC" "$PWD" > "$SAVED" 2>/dev/null \
        || echo "$MUSIC" > "$SAVED"
      echo "Saved - it won't ask again (delete $SAVED to change it)."
    else
      echo "That isn't a folder: $m"
    fi
  done
  echo "Music folder: $MUSIC"
  if [ "$choice" = 3 ]; then
    if pgrep -f "analyse-music\.sh" >/dev/null 2>&1; then
      echo "The analysis is still running in another window - let it finish first, then try again."
      close "Nothing written" 1
    fi
    bash ./analyse-music.sh "$MUSIC" --write-tags || close "It stopped unexpectedly - run it again to carry on" 1
  else
    bash ./analyse-music.sh "$MUSIC" || close "It stopped unexpectedly (what it had done is saved) - run it again to carry on" 1
    echo
    echo "Run this again and choose 3 to write the tempo and volume into the songs' tags,"
    echo "or 2 to remove the tools when you've finished (the results stay on the NAS)."
  fi
  close
  ;;
2)
  if pgrep -f "analyse-music\.sh" >/dev/null 2>&1; then
    echo "The analysis is still running in another window - stop it first (Ctrl+C), then try again."
    close "Nothing removed" 1
  fi
  paths=("$HOME_DIR/demucs-venv")
  for f in "$HUB"/checkpoints/*.th "$HF"/models--*demucs*; do [ -e "$f" ] && paths+=("$f"); done
  # uv (the Python installer the script uses) goes too, unless the voice tools are still using it
  others=$(ls -d "$HOME_DIR"/venv "$HOME_DIR"/whisper-venv 2>/dev/null)
  if [ -z "$others" ]; then
    paths+=("$HOME/.local/bin/uv" "$HOME/.local/bin/uvx" "$HOME/.local/bin/env" "$HOME/.local/bin/env.fish"
            "$HOME/.local/share/uv" "$HOME/.cache/uv")
  fi
  have=(); for p in "${paths[@]}"; do [ -e "$p" ] && have+=("$p"); done
  if [ ${#have[@]} -eq 0 ]; then
    echo "The tools aren't installed - nothing to remove."
    close
  fi
  echo
  echo "This removes ($(du -sch "${have[@]}" 2>/dev/null | tail -1 | cut -f1)):"
  for p in "${have[@]}"; do echo "   ${p/#$HOME/\~}"; done
  echo "The results on the NAS (dinoradio-levels.tsv and dinoradio-vocals.tsv) are kept."
  read -r -p "Remove? [y/N] " a
  case "$a" in [yY]*) ;; *) close "Nothing removed" ;; esac
  for p in "${have[@]}"; do rm -rf "$p"; done
  # older versions of uv's installer added a line to the Terminal start-up files - take it out
  if [ ! -e "$HOME/.local/bin/uv" ]; then
    for rc in "$HOME/.zshrc" "$HOME/.zshenv" "$HOME/.zprofile" "$HOME/.bashrc" "$HOME/.bash_profile" "$HOME/.profile"; do
      [ -f "$rc" ] && grep -q '\.local/bin/env' "$rc" && sed -i '' '/\.local\/bin\/env/d' "$rc"
    done
  fi
  for d in "$HUB/checkpoints" "$HUB" "$HOME/.cache/torch" "$HF" "$HOME/.cache/huggingface" \
           "$HOME/.local/bin" "$HOME/.local/share" "$HOME/.local" "$HOME_DIR"; do
    rmdir "$d" 2>/dev/null
  done
  echo "Removed."
  close
  ;;
*)
  close "Nothing chosen"
  ;;
esac
