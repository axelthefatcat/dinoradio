# Dino's Radio

**Your own music library as a non-stop internet radio station, on a Raspberry Pi.**

Dino's Radio plays the music on your NAS as a continuous radio station, with DJs who introduce
the hits, crossfades between songs, and even volume across old and new recordings. It streams
MP3 through Icecast, so you can listen on an Amazon Echo (through a simple Alexa skill), a web
browser, VLC, or any internet-radio player.

![The status page](docs/status-page.png)

## What it does

- **A hits-first mix.** Chart positions are looked up on Wikipedia, and every song is placed in
  one of three groups. By default 50% of songs are UK/US top 10 hits, 35% charted at 11–100,
  and 15% are album tracks or songs that didn't chart. No song repeats within 3 days, and no
  artist within 15 songs.
- **DJs.** Natural voices ([Piper](https://github.com/rhasspy/piper), running entirely on the
  Pi) talk over the start of a song with the music dipped underneath: *"Here's a UK number one
  from nineteen eighty-four…"*. Top 10 hits always get an introduction, other chart hits often,
  everything else now and then.
- **Two presenters, if you like.** They take turns by the clock (2 hours each by default), give a
  heads-up before the change (*"Stay with us. Alan takes over in twenty minutes."*) and hand over
  on air: *"That's my two hours done. Here's Alan with the next two hours."* *"Thanks, Cori.
  Hello, I'm Alan, and this is…"*
- **Voiced ahead of time.** The next 6 songs are chosen in advance and the DJ's lines are voiced
  in the background, so the music never waits for a voice. Clips are kept, so slow,
  high-quality voices work even on a Raspberry Pi 2. See [The DJ](#the-dj).
- **Change the mix from your phone.** The status page has a **Mix** panel: choose decades, genres
  and styles (or exclude them), and whether to play top 10 hits, other chart hits and/or album
  tracks. The change starts straight after the next song, without cutting off a DJ link. See
  [Changing the mix](#changing-the-mix).
- **The weather, once an hour.** At a random time each hour (7am–10pm by default) the DJ reads
  the weather for your town: what it's doing, the temperature, the wind, and whether rain's on
  the way. It comes from [Open-Meteo](https://open-meteo.com), with no account needed.
- **Smart endings.** Each song's shape is measured along with its volume. When a song fades out,
  the next one starts as the fade drops away, with the old song finishing underneath. A sharp
  ending plays right out and goes straight into the next song. Silence at either end of a file
  is skipped. Songs not measured yet use a normal 4-second crossfade.
- **Talking up to the vocals.** With an optional one-off job on a Mac or PC, the radio learns when the
  singing starts in each song. The DJ then times each link to finish just before the vocals, starting
  during the intro, or over the end of the song before when the intro is short. See
  [Timing links to the vocals](#timing-links-to-the-vocals).
- **Christmas songs in December only** (by default), recognised from the genre, style, title or
  album.
- **Never off air.** If the NAS goes away (a reboot, a network drop), the radio switches to
  standby tracks kept on a USB stick, and the DJ says *"Sorry, we're having a little trouble
  reaching the record library… please hold"* now and then. When the music comes back:
  *"And we're back!"*
- **Looks after itself.** It checks for new or changed music every 15 minutes and checks every
  file once a night. It starts by itself when the Pi powers up.
- **Status page** at `http://<the Pi>:8080`: what's on now and next, what the DJ will say, who's
  presenting, the mix, **who's listening** (how many, on what, and for how long), progress,
  recently played, a **Listen** button and the live log.
- **Nightly backup** to a USB stick. Rebuilding the Pi restores everything, including its fixed
  IP address, with no rescan of your library.

## What you need

- A **Raspberry Pi 2** or newer, wired to your network. It was developed on a Pi 2 Model B. The
  original Pi 1 is too slow.
- **Raspberry Pi OS Lite** (Trixie), 32- or 64-bit, with SSH turned on.
- Your music on a **NAS or Windows share** (SMB), in MP3, FLAC, M4A, OGG, Opus or WAV. A
  read-only user for the share is best.
- A **USB stick** (1 GB or more; 8 GB is plenty), formatted FAT32, exFAT, NTFS or ext4. It's
  optional but recommended: it holds the backups, the standby tracks and the DJ's voice clips.
- Internet access while installing, to download the software and the DJ voices.

## Install

1. Put **Raspberry Pi OS Lite** on an SD card with Raspberry Pi Imager. In its settings, set the
   hostname (e.g. `dinoradio`), turn on SSH and create a user.
2. Boot the Pi on a network cable, plug in the USB stick, and connect with SSH (PuTTY on Windows,
   Terminal on a Mac).
3. Run:

   ```bash
   curl -L https://github.com/axelthefatcat/dinoradio/archive/refs/heads/main.tar.gz | tar xz
   cd dinoradio-main
   sudo bash install.sh
   ```

4. Answer the questions: station name, NAS address, share and folder, NAS user name and
   password, your town (for the weather) and which USB stick to use. It then takes 20–30 minutes
   on a Pi 2. At the end it shows your **stream address** (e.g.
   `http://192.168.1.50:8000/radio-k3x9q2…`) and the **status page** address.

The first time, it reads the whole library (allow up to an hour for ~12,000 tracks). Chart
positions take about a day and volume levels a few days, filling in quietly in the background.
Until the charts are in, the mix sounds more random.

> **Tip:** give the Pi a fixed IP address, so your players and the Alexa skill always find it.
> On Raspberry Pi OS Trixie, check the connection's name with
> `nmcli -t -f NAME,DEVICE connection show`, then:
> `sudo nmcli connection modify netplan-eth0 ipv4.method manual ipv4.addresses 192.168.1.50/24 ipv4.gateway 192.168.1.1 ipv4.dns 192.168.1.1 && sudo nmcli connection up netplan-eth0`

## Tagging your music

The radio reads the tags in your files. Any tagger works: Mp3tag, MusicBrainz Picard, foobar2000,
iTunes/Music, Discogs-based taggers and so on. After retagging, the radio picks up the changes
at its next check (within 15 minutes), or straight away with `dinoradio rescan`.

| What | Tag | Used for | Example |
|---|---|---|---|
| **Artist** and **Title** | Artist, Title | The DJ's introductions and the chart lookups. Without them, the file name is used: `Artist - Title.mp3`. | `Frankie Goes to Hollywood` / `Relax` |
| **Genres** | Genre | The Genres list in the Mix panel. | `Electronic; Pop` |
| **Styles** | Comment | The Styles list in the Mix panel. | `Synth-pop; Hi NRG` |
| **Year** | Original release date, else Date | The Decades buttons in the Mix panel, for songs the chart lookups have no year for. | `1983` |
| Album | Album | Spotting Christmas albums. | |
| Volume | ReplayGain (optional) | Used for levelling if present; otherwise the radio measures each track itself. | |

**Genres** go in the Genre tag. A song can have several, separated by `;`, `/`, `,` or `|`.
Discogs' genres are recognised as single genres even though they contain a separator:
**Folk, World & Country** and **Funk / Soul**. Capitals and punctuation don't matter
(`Hip-Hop`, `hip hop` and `Hip Hop` are the same genre).

**Styles** go in the **Comment** tag, separated by semicolons (`;`), the way Discogs organises
its styles under genres. For example, Genre `Electronic; Pop` with Comment
`Synth-pop; New Wave`. Anything in the comment that doesn't look like a list of styles is
ignored: web addresses, long sentences, and the hidden comments iTunes adds. A song without
styles is listed as "(No style)".

When the radio is updated to a version that reads styles, it reads the comment tags of your
existing library once, in the background, while it plays. The Mix panel shows how many songs
are left.

**Years** come first from the chart lookups (the original release year on Wikipedia, which
isn't fooled by remasters or compilations), and otherwise from the file. In the file, an
**original release date** tag is used in preference to the plain date, so a 1983 song on a 2009
remaster counts as 1983. MusicBrainz Picard writes this tag (`originaldate`), and Mp3tag can
too (`ORIGINALYEAR` or ID3's `TDOR`). Songs with no year at all are listed as "Year unknown".

**Christmas songs** are recognised from "Christmas", "Xmas", "Santa", "Jingle Bell" and similar
words in the genre, style, title or album. They play in December only; the `christmas_songs`
setting under `[music]` can be `"december"`, `"always"` or `"never"`.

**Genres you never want** (e.g. spoken word): either exclude them in the Mix panel, or list them
in `exclude_genres` under `[music]` in the settings, which applies permanently.

## Changing the mix

Open the status page (`http://<the Pi>:8080`) on any phone or computer on your network. The
**Mix** panel has these parts:

- **Play:** top 10 hits, other chart hits, and album tracks & unknown. Switch any of them off;
  the ones left keep the usual ratio between them (e.g. with album tracks off, 50 : 35 becomes
  59% : 41%).
- **Decades:** every decade in your library, with how many songs are from each. Pick one or
  several (60s + 70s, say); none picked means all of them.
- **Tempo**, in beats per minute: **Chilled** (under 80), **Relaxed** (80–99), **Mid-tempo** (100–114),
  **Lively** (115–127) and **Upbeat** (128 and over), plus **Tempo unknown** for songs without one. Pick
  one or several, e.g. *80s + Lively + Upbeat* for a party. Tempos come from BPM tags, or from analysing
  your music on a Mac (see below).
- **Genres:** the genres in your library, most common first, with how many songs have each. Type
  in the search box to find rarer ones.
- **Styles:** the styles from the comment tags. When genres or decades are chosen, only the styles
  found in those songs are listed.

Click a genre or style to cycle it through three states: **pink** = play only these, **red and
crossed out** = never play, **plain** = no effect. Within a list, any of the pink ones counts
(Disco *or* Funk); between the lists, both must match (genre Electronic *and* style Synth-pop).
Then press **Apply**. **Back to normal** returns to everything.

**What happens when you apply:** the song playing and the next one (already queued with its DJ
link) carry on. Planned songs that no longer fit are swapped for ones that do, and any "that
was…" line is rewritten so it names the right song. If only a few songs fit, it plans fewer
ahead rather than playing anything that doesn't fit. If nothing in the library fits, nothing
changes and the page says why. The mix is remembered through restarts and updates, and shown
under **Station** on the page and in `dinoradio status`.

### Tempo: a smoother running order and calmer nights

Once songs have a tempo, the radio uses it even when no tempo is chosen in the Mix panel:

- **Smoother running order:** among the songs it could play next, it favours those near the
  tempo of the one before, so the pace drifts rather than jumping from a slow ballad straight to a
  fast dance track. It's only a preference: any song can still follow any other, and songs
  without a tempo take their chances in the middle.
- **Calmer nights:** from 11pm to 7am it leans towards slower songs.
- **The DJ notices:** on the occasions it does jump three tempo groups or more (chilled to lively, say),
  the DJ sometimes says so (*"Let's pick up the pace."*, *"Let's slow things down a little."*).
- **Correcting a tempo:** the status page shows each song's tempo after its name. If the song on air
  has been read at double or half its real speed, press **½** or **×2** under it. The radio uses the
  corrected tempo straight away, and the next time you run *Analyse new music → 3* on the Mac it writes
  it into the song's BPM tag. (The Mac finds the radio as `dinoradio.local`; if that doesn't work, put
  the radio's address, e.g. `192.168.1.222:8080`, in a file called `radio-address.txt` next to the script.)

A song's own BPM tag always wins. Otherwise the tempo comes from the Mac analysis, which uses
[DeepRhythm](https://github.com/bleugreen/deeprhythm), a model trained on real songs. Simple beat
counting often reads a slow ballad at double speed, or a fast song at half; DeepRhythm is trained to
tell them apart and rarely does. If it gets one wrong, give that song a BPM tag. To turn these off, or change
the night hours, edit `smooth_tempo`, `calmer_at_night`, `night_from_hour` and `night_to_hour`
under `[mix]`, and `pace_line_chance` under `[dj]`, with `dinoradio settings`.

## The DJ

### What the DJ says

- **Introductions:** the chart position and year where known (*"A top ten hit from nineteen
  eighty-three. Number two in the UK for…"*), otherwise just the artist and title. Each song's
  introduction is always worded the same way, so its voice clip can be kept and reused.
- **"That was…"** for the previous song, and **station idents** now and then.
- **The weather**, once an hour.
- **Anything you like:** `dinoradio say "Happy birthday, Sam!"` reads it over the first song
  after it's been voiced.
- With two presenters: **handover reminders** and the **handover** itself.
- When the NAS is unreachable: the **"please hold"** and **"we're back"** messages.

How often the DJ talks is set under `[dj]` in the settings (`top10_chance`, `chart_chance`,
`other_chance`, `back_announce_chance`, `station_ident_chance` and so on).

### Voices

Any [Piper voice](https://rhasspy.github.io/piper-samples) can be used; listen to the samples
first. Set it in the settings (`dinoradio settings`) and run `update-radio`, which downloads it.

```toml
[dj]
voice = "en_GB-cori-high"        # the first presenter
name = ""                        # blank = from the voice ("Cori")
```

Piper voices come in several qualities. **Medium** and **high** produce the same sample rate
and pronounce everything the same way, because the text is turned into speech sounds
identically. **High** uses a bigger model, so it sounds clearer and richer, with crisper
consonants and less of a synthetic edge. The cost is speed: on a Pi 2, a medium voice takes
about 8 seconds to make each second of speech, and a high voice about 50.

### Voiced ahead of time

Because voicing is slow on a small Pi, nothing waits for it:

- The radio plans the next 6 songs (`plan_ahead`) and voices their lines in the background,
  nearest first. The weather and `dinoradio say` lines are voiced as soon as they're asked for.
- **Every clip is kept**, in `voice-cache` on the USB stick (or on the SD card without one).
  Clips are small MP3s, about 50 KB for an introduction, so even thousands of them take only a
  few hundred megabytes.
- **In quiet moments** (`prerender = true`), it voices the introductions for every top 10 hit in
  the library, then the other chart hits, so they're ready whenever those songs come up.
- **If a line isn't ready in time, that song plays without a link.** After a new install or a
  change of voice the DJ is quieter at first, and talks more and more as clips build up. With a
  high voice on a Pi 2, the top 10 introductions take two or three days; with a medium voice,
  under a day. `dinoradio status` and the status page show progress under **Voiced ahead**.

Clips belong to the voice that made them, so changing a voice means its lines are voiced again
(the old clips stay on the stick, unused). Restarting, updating and restoring keep them.

### Two presenters

```toml
[dj]
voice = "en_GB-cori-high"
voice2 = "en_GB-alan-medium"     # blank = one presenter all day
name2 = ""                       # blank = from the voice ("Alan")
shift_hours = 2                  # turns change on the clock: midnight-2am, 2-4am, 4-6am...
handover_reminders = [40, 20]    # "Alan takes over in N minutes" at about these points; [] = none
```

Run `update-radio` after setting `voice2`, so the voice is downloaded. A voice that isn't named
after a person (e.g. `en_GB-northern_english_male-medium`) needs `name2` filling in.

- Each presenter has their own introductions, idents and "please hold" messages, all voiced in
  the background for both. A medium voice fills its cache several times faster than a high one.
- The **reminders** give the real number of minutes left from when that song starts (*"Just
  thirty-seven minutes now until Alan takes over"*), once per turn for each point.
- The **handover** goes over the first song of the new turn: the outgoing presenter says goodbye
  in their voice and the new one says hello in theirs. If either half isn't voiced yet, that
  handover is skipped.
- The status page shows who's on air now and who's next.

### Timing links to the vocals

Normally the DJ starts talking 2 seconds into a song (`talk_delay_seconds`), which sometimes means
talking over the first line of the singing. If the radio knows when the singing starts, it does
what a radio DJ does instead and **talks up the intro**: the link is timed to finish just before
the vocals. If the intro is too short for the link, it starts over the end of the song before (up
to 15 seconds early) and carries on into the intro. Instrumentals, and songs it doesn't know about,
get the usual 2 seconds.

Working out when the singing starts means separating the vocals from the music, which is far too
slow for a Pi. So it's done on a faster computer, by `tools/analyse-music.sh` (see
[Analysing your music on a Mac](#analysing-your-music-on-a-mac-optional)). `dinoradio status` shows how many
songs it knows about (**Vocal starts**). The log shows each timed link, e.g. *"DJ (timed to the
vocals: starts 4.2s before the song)"*. Turn it off with `talk_up_intros = false` under `[dj]`.

### Your own voice

A Piper voice you've trained yourself can be used like any other. Name the two files in Piper's
style, e.g. `en_GB-yourname-medium.onnx` and `en_GB-yourname-medium.onnx.json`, copy them into
`/opt/dinoradio/voices/` on the Pi, set `voice2 = "en_GB-yourname-medium"`, and run
`update-radio`. It finds the voice already there and doesn't try to download it.

Voices trained with the newer Piper (piper1-gpl) list some combined sounds in their `.onnx.json`
that the Pi's Piper won't load ("Phonemes must be one codepoint"). They aren't used unless the
voice was trained with vowel clusters, so remove them:

```bash
sudo python3 - <<'EOF'
import json
p = "/opt/dinoradio/voices/en_GB-yourname-medium.onnx.json"
c = json.load(open(p))
c["phoneme_id_map"] = {k: v for k, v in c["phoneme_id_map"].items() if len(k) == 1}
json.dump(c, open(p, "w"), ensure_ascii=False, indent=2)
EOF
```

Only use voices you have the right to use: your own, or ones whose owners agreed.

## Analysing your music on a Mac (optional)

This is an optional extra. **The radio works fine without it**: if the results files aren't there,
the Pi measures each song's volume and ending itself, and the DJ talks 2 seconds into each song as
usual. Running the analysis on a Mac adds three things:

- **Volume and endings, much sooner.** A Pi 2 takes days to measure a big library. A Mac does it in
  hours, several songs at a time.
- **When the singing starts**, so the DJ can talk up each intro and finish just before the vocals.
  This means pulling the vocals out of the music with [Demucs](https://github.com/adefossez/demucs).
  That takes seconds a song on a Mac, but would take about an hour a song on a Pi.
- **The tempo** of each song (beats per minute), with DeepRhythm, for the Tempo buttons, a smoother
  running order and calmer nights (see [Changing the mix](#changing-the-mix)). About a second a song.
  If DeepRhythm can't run, it counts the beats the simple way instead, and redoes those songs the next
  time DeepRhythm works.

It writes its results into three text files in the music folder. The radio picks them up by itself.
If a file is missing, half-copied or damaged, the radio skips it and tries again later. Songs the
files don't cover just play the usual way.

### What you need

- **A Mac.** Apple Silicon (M1 or later) is quickest, because it separates the vocals on the GPU.
  An Intel Mac works too, just more slowly.
- **The music share connected in Finder.** Use the same music the radio plays.
- **About 3 GB free on the Mac**, and an internet connection the first time.

Nothing else needs installing first. The script fetches its own copy of Python and the tools it
uses, and keeps them in `~/dj-voice` on the Mac, away from everything else.

### Step 1: put the scripts on the music share (once)

1. On GitHub, open the `tools` folder and download **`analyse-music.sh`** and
   **`Analyse new music.command`**. Open each one and use the download button ("Download raw file").
2. On the music share, make a folder called **`scripts`** and copy both files into it.
   Next to the music folder is tidiest, but anywhere on the share works.

Keeping them on the share means they're there whenever you add music, from any Mac.

### Step 2: connect the share on the Mac

In Finder, choose **Go › Connect to Server…**, type `smb://<your NAS>/<share>` (for example
`smb://192.168.0.221/music`) and click **Connect**. The share appears under **Locations**.

### Step 3: let the launcher run (once)

Files copied from Windows or downloaded from the web often aren't allowed to run. Open **Terminal**
and type this, with the right share name:

```bash
chmod +x "/Volumes/music/scripts/Analyse new music.command"
```

The first time you open it, macOS may say it's from an unidentified developer. If so, **right-click**
it, choose **Open**, then click **Open** again. After that, a double-click is enough.

### Step 4: run it

1. Double-click **Analyse new music**. A Terminal window opens.
2. Type **1** (*Install the tools (if needed) and analyse the music*) and press Enter.
3. **The first time only**, it asks which folder the music is in. Drag the music folder from Finder
   into the window and press Enter. It must be **the same folder the radio plays**: the one set as
   `folder` under `[music]` in the settings. The radio matches songs by their path inside that
   folder. The choice is saved in `music-folder.txt` next to the script. Delete that file to choose
   again.
4. **The first time only**, it downloads the tools: about 2 GB, 10–20 minutes on a good connection.
5. Then it works through three passes, showing progress as it goes:
   - **Volume and endings:** every song it hasn't measured before.
   - **Tempo:** every song without one. About a second a song.
   - **When the singing starts:** a few seconds a song on Apple Silicon. Allow a few hours for a big
     library.

You can leave it running. It keeps the Mac awake while it works. To stop it, press **Ctrl+C** or
close the window. The next run carries on where it stopped, because results are saved after every
song.

### Step 5: the radio picks up the results

The script writes `dinoradio-levels.tsv` (volume and endings), `dinoradio-tempo.tsv` (tempo) and
`dinoradio-vocals.tsv` (when the singing starts) into the music folder as it goes. Within a few minutes, without being told, the
radio:

- reads them in,
- logs *"volume and endings read for … songs"*, *"tempo read for … songs"* and *"vocal starts read
  for … songs"*,
- shows the counts in `dinoradio status` as **Endings**, **Tempo** and **Vocal starts**.

Each DJ link timed this way shows in the log as *"DJ (timed to the vocals: starts 4.2s before the
song)"*.

A measurement is only used if the song's file hasn't changed since (its size still matches), so a
replaced or retagged song gets measured again.

### After adding music

Run it again and choose **1**. It skips the songs it has already done, and only does:

- new or changed songs,
- songs measured by an older version of the script that turn out to be surround (5.1). It spots
  these by reading each file's header, which is quick.

### Writing the tempo and volume into your music's tags (optional)

Run it again and choose **3** to copy the results into the songs' own tags, so other players can use
them too:

- **BPM:** the tempo, for DJ software, smart playlists and so on. Only DeepRhythm's tempos are written.
- **ReplayGain** (track gain and peak): the volume level, understood by most players (foobar2000, VLC,
  Plex, Navidrome and many phone apps; Apple's own players use Sound Check instead). The gain is worked
  out for ReplayGain's usual reference of −18 LUFS.

Before writing, it checks songs you have more than one copy of: the same title, with the same artist
or nearly the same length (an album version and a single, say). The usual tempo mistake is reading a
song at double or half its speed, so where copies disagree by exactly that, all of them get the slower
reading. It shows the ones it corrected, saves the full list in `tempo-check-….txt` next to the script,
and puts the same correction in `dinoradio-tempo.tsv`, so the radio agrees.

If a song's tempo is wrong (a slow ballad read at double speed, say), set its BPM tag yourself in any
tagger. The script remembers what it wrote (in the `tags-written-….txt` lists), so a BPM tag that's
been changed since is treated as your correction and never overwritten, and the radio uses it too.

It **replaces** any BPM and ReplayGain *track* tags already in a song with the new measurements,
including other spellings of them and old-style MP3 ReplayGain (RVA2) frames; songs whose tags already
match are left alone, so running it again is quick. ReplayGain *album* tags are left as they are, and
nothing else in the file changes. It first shows how many songs it would tag and how many of those
replace existing tags, with examples ("BPM 120 (was 80)"), and asks before writing anything. It also
saves a list of every file it changed, with the old values (`tags-written-….txt`, next to the script),
so any change can be looked up. If adding a tag changes a file's size, the results files are updated to match, so the
radio doesn't measure those songs again.

It writes to your music files over the network, so do it after a backup. Run **1** first: the peak
is measured in the volume pass, and versions of the script before December 2026 didn't record it, so
the first run after updating measures the volume of every song again (a few hours on a Mac).

### Removing the tools from the Mac

Run it again and choose **2**. It lists what it installed and how much space that takes, then asks
before removing anything. The results files stay on the share for the radio. Running **1** again
later reinstalls the tools.

### If something goes wrong

| What happens | What to do |
|---|---|
| Double-clicking does nothing, or "you don't have permission" | Do step 3. |
| "…can't be opened because it is from an unidentified developer" | Right-click › **Open** › **Open** (step 3). |
| "That isn't a folder" | Check the share is connected (step 2), then drag the folder in again. |
| It analysed the wrong folder | Delete `music-folder.txt` from the scripts folder and run it again. |
| The radio never says it read the results | Check the files are in the folder the radio plays (its `folder` setting), not in a folder above or below it. |
| The Mac went to sleep, or the window was closed | Run it again. It carries on. |
| Some songs never get a vocal start | That's normal for instrumentals. They're marked as such, and the DJ uses the usual timing for them. |

To run it without the launcher: `bash analyse-music.sh "/Volumes/music/<your music folder>"`.

## Day to day

Open **`http://<the Pi>:8080`** in any browser on your network for the status page and the Mix
panel. Or, over SSH:

| Command | What it does |
|---|---|
| `dinoradio status` | What's on air, what's next, the mix, presenters and progress |
| `dinoradio skip` | Skip the current song |
| `dinoradio say "text"` | The DJ says something over an upcoming song |
| `dinoradio weather` | The DJ reads the weather over an upcoming song |
| `dinoradio rescan` | Look for new music now (`rescan full` checks every file) |
| `dinoradio standby on` / `off` | Test standby mode |
| `dinoradio fill-standby 25` | Copy 25 more songs to the standby folder |
| `dinoradio backup` | Back up now |
| `dinoradio settings` | Edit the settings, then restart |
| `update-radio` | Update to the latest version from GitHub |
| `dinoradio log` | Watch what it's doing, including what the DJ says (Ctrl+C to stop) |
| `dinoradio stream` | Show the stream address |

All the settings are in `/etc/dinoradio/settings.toml`: the mix percentages and repeat rules, the
DJ voices and how often they talk, the weather town, crossfade length, levelling, Christmas songs,
genres to leave out, and the standby and backup options. `dinoradio settings` opens the file and
offers to restart afterwards. Changes made in the Mix panel are separate and don't touch this
file.

## Updating

Over SSH on the Pi, from any folder:

```bash
update-radio
```

It downloads the latest version from GitHub and runs the installer. The installer recognises an
existing station and doesn't ask its questions again: your settings, stream address, chart
positions, volume levels, play history, mix, standby tracks and voice clips are all kept. New
settings start with their defaults. After an update, **reload the
status page** in your browser to get the new version of it.

To change the NAS details or the station name, run `update-radio --reconfigure` instead.

An install from before `update-radio` existed needs updating the long way once:

```bash
cd ~ && rm -rf dinoradio-main
curl -L https://github.com/axelthefatcat/dinoradio/archive/refs/heads/main.tar.gz | tar xz
cd dinoradio-main && sudo bash install.sh
```

## Backup and restore

**What's backed up:** every night at 3am, the radio backs up everything it has learnt to the
USB stick, in a `dinoradio` folder:
- the track list, chart positions, styles, volume levels and play history
- your settings, including the stream address
- the "please hold" messages
- the Pi's network settings, including its fixed IP address

The standby tracks and the DJ's voice clips already live on the stick. Seven nights are kept.
The NAS password isn't backed up, so you'll type it again on a rebuild.

- **Back up now:** `dinoradio backup`. The result shows in `dinoradio status` and on the
  status page.
- **Added a USB stick after installing?** Run `update-radio --usb`.
- **Rebuilding the Pi** (new SD card, or a new Pi):
  1. Install as normal, with the USB stick plugged in.
  2. The installer finds the latest backup and offers to restore it.
  3. After restoring, it offers to put the fixed IP address back. Your SSH session then drops,
     so reconnect on the old address.
  The station carries on with the same stream address, so players and the Alexa skill keep
  working, and there's no full rescan or re-voicing.
- **Go back to last night's backup** on a working Pi: `update-radio --restore`.

If the stick isn't plugged in, the nightly backup is skipped, and the status shows why, rather
than quietly filling the SD card. A few standby tracks are also kept on the SD card in case
the stick is ever missing.

## Listening away from home and on an Amazon Echo

An Echo needs an **HTTPS** address for a stream, so put a reverse proxy in front of the Pi. A
Synology NAS can do this in **Control Panel › Login Portal › Advanced › Reverse Proxy**. Then use
the address in a simple Alexa skill (an AudioPlayer skill that plays one stream). There's a
step-by-step guide, with the skill code, at
[echo-home-stream](https://github.com/axelthefatcat/echo-home-stream).

### Listening keys: only the people you choose

Without a key, anyone who learns the stream's address can listen. Alexa can't send a username or
password with a stream, so the check goes in the link itself. Each device or person gets their own
**listening key**, a link like this:

    https://radio.your-domain/listen/kitchen-echo-cvp5rtsqmh52hf

Only links with a key that's switched on can play the stream from outside. Any key can be switched
off at any time, which also cuts off anyone listening with it straight away, without affecting
anyone else.

1. **Point the reverse proxy at the key gate.** Send `https://radio.your-domain` to
   `http://<the Pi>:8092` (not Icecast's port 8000). From then on, the stream's own address
   (`/<stream mount>`) no longer works from outside; only `/listen/<key>` does. On your home
   network, `http://<the Pi>:8000/<stream mount>` still works as before.
2. **Add a key for each device or person.** On the status page, open the **Station** tab. Under
   **Listening keys**, enter your HTTPS address once (it's only used to show whole links), type a
   name such as *Kitchen Echo* and click **Add key**. **Copy link** gives you the link to use.
3. **Put each link where it's needed:** in the Alexa skill (in place of the old stream address), in
   the iPhone app's **Stream address**, in VLC, and so on.

The status page shows, for each key, whether it's in use now and when and where it was last used
(at home or away from home). The listener list names the key, e.g. *Amazon Echo (Kitchen Echo)*.
The same works over SSH:

    dinoradio keys                       # list them, with their links
    dinoradio keys add "Kitchen Echo"    # a new key, and its link
    dinoradio keys off "Kitchen Echo"    # switch off (and cut off anyone using it)
    dinoradio keys on "Kitchen Echo"
    dinoradio keys remove "Kitchen Echo"

Keys are about 70 random bits, wrong guesses are slowed down, and the keys are kept in a file only
the radio can read. Each listener uses about 0.2 Mbit/s of your home upload at 192 kbps.

Don't put the status page (port 8080) on the internet: it has no login, it can change the mix and
it shows the keys. It's meant for your home network. Keep the now-playing service (port 8091) on its
own reverse-proxy rule (below). That one is read-only.

## Now playing, with pictures, for apps

The stream itself only carries the song's name. For anything more – the album cover, the artist
picture, how far through the song it is, what's coming up – the Pi runs a small **read-only** service
on port 8091, separate from the status page:

| Address | What it gives |
|---|---|
| `http://<the Pi>:8091/nowplaying.json` | The song on air (artist, title, album, year, chart position, the DJ's words, `started_at` and `length` in seconds), the next five with an estimated start time (`eta`), and the last five played |
| `http://<the Pi>:8091/art/<id>/cover` | The album cover embedded in that song's file (or a `cover.jpg` / `folder.jpg` beside it) |
| `http://<the Pi>:8091/art/<id>/artist` | The artist picture embedded in the file, if it has one |

The picture links in `nowplaying.json` are relative (`/art/…`), and they're only there when the
file has that picture. The pictures come from the files the radio is playing, so an app shows the
right ones even if its own copy of the music is different. `server_time` lets an app allow for its
clock being out, and what you hear is a few seconds behind the Pi because of buffering, so an app
should change the picture a little after the song changes here.

It can't change anything, and it only serves pictures for songs just played, playing or coming up,
so unlike the status page it's safe to put online: add a second reverse-proxy rule, e.g.
`https://radio-info.your-domain` → `http://<the Pi>:8091`. Set `now_playing_port` under `[web]`
in the settings to move it, or to `0` to turn it off.

## Watching it on a TV

`http://<the Pi>:8091/tv` is a full-screen page made for a TV's web browser: on a Fire TV, the free
**Silk** browser from the Amazon Appstore. It plays the radio and shows big cover art (changing to the
artist's picture half-way through), the title, artist, album, chart position and tempo, a progress bar,
the DJ's words, and what's coming up and just played. Press **OK** on the remote once to start the
sound (browsers need one press before they play anything); after that it carries on by itself,
reconnects if the stream drops, and changes picture a few seconds after each new song starts on the Pi,
when you hear it. Bookmark it once and it's two presses away.

At home that's all: it plays the stream straight from the Pi. Through the now-playing reverse proxy
(e.g. `https://radio-info.your-domain/tv`) it needs a listening key: `…/tv?key=<key>`, made on the
status page like any other. If the picture changes too early or late for your TV, add `&lag=8` (or
another number of seconds; the default is 6).

## Listening in Dino's Jukebox on an iPhone

[Dino's Jukebox](https://www.matthews.casa/iphonejukebox) for iPhone can play the radio alongside
its own music, and it shows what's on air with the Pi's pictures and timings. It also does this on
the lock screen and in CarPlay.

1. In the app, open **Configuration › Display › Radio stream** and fill in:

   | Box | What to enter |
   |---|---|
   | **Station name** | Whatever you'd like it called, e.g. *Dino's Radio* |
   | **Stream address** | At home: `http://<the Pi>:8000/<stream mount>`. Away as well: the HTTPS address through your reverse proxy, `https://radio.your-domain/<stream mount>` (see [Listening away from home](#listening-away-from-home-and-on-an-amazon-echo)). |
   | **Now playing address** (optional) | Leave blank if the stream address is the Pi's own address: the app uses port 8091 on the same address. If you use the HTTPS address, enter the now-playing rule's address, e.g. `https://radio-info.your-domain` (see [Now playing, with pictures, for apps](#now-playing-with-pictures-for-apps)). |

2. **Tap the jukebox's name at the top of the screen** to switch to the radio. The name changes to
   the station's, and it shows the song on air.
3. Tap the name again, or pick a song, to go back to the jukebox. Whatever was playing carries on.

While the radio plays, the app shows the **cover art taken from the file the Pi is playing**, the
title, artist and album, and a timer for the song. Your phone's copy of the music doesn't need to
match the NAS. What you hear runs a few seconds behind the Pi because of buffering, and the app
allows for that, so the picture and timer change with the music. If the now-playing service can't be
reached, the app still plays the stream and shows the song's name from the stream itself.

## Troubleshooting

| Problem | What to do |
|---|---|
| Status says **STANDBY** | The Pi can't read the music. Check the NAS is on, then `dinoradio log`. It reconnects by itself, and you can force it with `sudo mount -a`. |
| **NOT STREAMING** | Icecast isn't running: `sudo systemctl restart icecast2 dinoradio`. |
| The status page looks old after an update | Reload the page in your browser. |
| Listeners shows "not available" | Run `update-radio` once; it gives the radio access to Icecast's listener list. |
| Every outside listener shows "via the NAS" | That's normal: listeners through the reverse proxy all reach the Pi from the NAS, so it can't tell home from away for them. |
| No DJ | `dinoradio status` shows why. Voices need internet access once, during install or `update-radio`. |
| The DJ is quiet | Lines are still being voiced, e.g. after changing a voice. Watch **Voiced ahead** on the status page; the DJ talks more as clips build up. |
| No styles in the Mix panel | They're read in the background after an update; the panel shows how many songs are left. Check your styles are in the **Comment** tag, separated by `;`. |
| A genre is split in two, or two genres should be one | Check how it's written in the Genre tag (separators are `;` `/` `,` `|`). |
| Changing the mix is slow | It's quicker after the first change, which reads the library afresh. |
| A trained voice won't load ("Phonemes must be one codepoint") | See [Your own voice](#your-own-voice). |
| Chart lookups paused | Wikipedia asked it to slow down. It waits and carries on by itself, from 10 minutes up to 6 hours. |
| Swapped the USB stick's contents on a PC | Put it back in, then `sudo mount -a` (or reboot). |

## How it's built

- **Language and libraries:** Python 3, with NumPy for mixing and Mutagen for tags.
- **Audio:** FFmpeg decodes the music, measures loudness (EBU R128) and encodes the stream.
- **Streaming:** Icecast serves the stream.
- **Voices:** Piper, one process per presenter, voicing a queue of lines in the background.
- **Data:** a SQLite database holds the library, charts and history.
- **Services:** one systemd service runs the radio; `install.sh` sets everything up.
- **On a Mac (optional):** `tools/analyse-music.sh` measures loudness and endings in parallel and finds
  vocal starts with Demucs, writing results files the radio reads.

Chart data comes from Wikipedia (CC BY-SA). Weather data comes from Open-Meteo (CC BY 4.0). The
DJ voices come from the [Piper voices collection](https://huggingface.co/rhasspy/piper-voices)
(each voice has its own licence) and are downloaded during install.
