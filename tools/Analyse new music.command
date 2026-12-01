#!/bin/bash
# Double-click in Finder to analyse any new songs for Dino's Radio: their volume and endings, and when the
# singing starts. Lives in the "scripts" folder on the NAS, next to the "Jukebox" music folder.
cd "$(dirname "$0")" || exit 1
MUSIC="$(cd ../Jukebox 2>/dev/null && pwd)"
if [ -z "$MUSIC" ]; then
  echo "Can't find the Jukebox folder next to this scripts folder."
  read -r -p "Press Enter to close this window. " _
  exit 1
fi
echo "Music folder: $MUSIC"
bash ./analyse-music.sh "$MUSIC"
echo
read -r -p "Finished - press Enter to close this window. " _
