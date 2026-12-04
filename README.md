# RLScoreBot — Legacy Desktop Build

A local Discord bot that watches your Rocket League game and plays a sound in your voice channel whenever a goal is scored: a random sound for your team's goals, and a slowed-down, pitched-down "sad version" for the other team's.

> **Two builds exist.** This branch (`legacy/desktop-cv`) is the local desktop version.
> The online cloud build lives on `master` and is hosted on Render.com.

---

## How It Works

The bot uses **computer vision** to read your screen — no game mods or telemetry needed.

1. About 7 times a second it screenshots the two score boxes at the top of the Rocket League window: the left one (your team) and the right one (the other team).
2. It turns each box into a black-and-white outline of the digit.
3. **A goal is the digit changing shape and holding the new shape for 0.6 seconds.** Scores only go up by one, so the bot doesn't need to know which number it is, and one misread can't block later goals. The hold time stops goal-explosion flashes over the box from counting.
4. Your team scores → it plays a random MP3 from `sounds/`. The other team scores → it plays a random sound in the sad version (see below).
5. A box changing to a clear **0** means a new match: the count resets without a sound.
6. When Rocket League closes, the bot gracefully exits and the CMD window closes.

The reference images in `images/` (0–20) are only used to recognise a 0 and to put the score in the log. They come from an older HUD with thicker digits, so they can't reliably tell 2/3, 5/6 or 8/9 apart; comparing live reads with each other can.

---

## Sad Version

When the other team scores, the bot plays a random sound **20% slower and lower in pitch**, like a record played too slow. The log marks it `(sad version)`.

- Try it any time with `>sad` (random sound) or `>sad shuk` (a specific one).
- To make it sadder or less sad, change `SAD_SPEED` in `RLScoreBot.py` (default `0.8`; lower = slower and deeper).

---

## Volume

Every sound is kept at the same loudness: **-14 LUFS**, with peaks below -1.5 dB so nothing clips.

- **On `>upload`**, the new file is normalized before it can play. The reply shows the change, e.g. `Volume: -24.1 -> -14.0 LUFS`.
- **At startup and on `>refresh`**, any file added to or changed in `sounds/` outside the bot (e.g. copied in by hand) is normalized too. `normalized.json` remembers which files are already done, so this only takes a moment.
- **`>normalize`** re-measures every file and fixes any that are off.
- Files already within 0.5 dB of the target are never re-encoded, so quality doesn't degrade over repeated runs.
- `.wav`, `.ogg`, `.flac` and `.m4a` files are converted to `.mp3` (the bot only plays MP3).

How: ffmpeg measures the whole file first, then applies one fixed volume change. Very peaky songs, which that would leave too quiet to protect their peaks, get the full change plus a peak limiter.

From the command line:

```bash
python normalize_sounds.py            # fix any new or changed files
python normalize_sounds.py --recheck  # re-measure every file
python normalize_sounds.py --report   # only list each file's loudness
```

---

## Requirements

- **Windows** — required for `win32gui` screen capture
- **Python 3.10+**
- **Rocket League** running on your PC (any resolution — the bot scales to your window size)
- `ffmpeg.exe` in the project folder (included)
- A Discord bot token (see setup below)

---

## Setup

### 1. Install Python dependencies

```bash
pip install -r requirements.txt
```

### 2. Create a Discord bot

- Go to the [Discord Developer Portal](https://discord.com/developers/applications)
- Create a new application → add a Bot
- Copy the **Token**
- Enable **Message Content Intent** and **Server Members Intent** under Bot → Privileged Gateway Intents
- Invite the bot to your server (OAuth2 → Bot scope, with permissions: Connect, Speak, Send Messages, Read Message History, Manage Messages)

> ⚠️ **Use a dedicated bot application for this build.** The online cloud build uses a separate bot application and token. Do not share tokens between the two builds.

### 3. Configure `.env`

Copy `.env.example` to `.env` and fill in your values:

```env
DISCORD_TOKEN=your_legacy_desktop_bot_token_here
OWNER_ID=your_discord_user_id_here
GEMINI_API_KEY=your_gemini_api_key_here   # optional — powers AI custom status
```

---

## Running the Bot

### Recommended — via Steam launch option

Set `steam_launch.bat` as a Steam launch option so the bot opens automatically with Rocket League:

```
"F:\Programming\Projects\RLScoreBot - Rocket League goal sounds\steam_launch.bat" %command%
```

This opens the bot in a visible CMD window and then launches Rocket League. When RL closes, the bot shuts down and the window closes automatically.

### Manual launch

Double-click `start_bot.bat`, or run:

```bash
python RLScoreBot.py
```

`start_bot.bat` wraps the bot in a restart loop: a crash (exit code 1) restarts it after 5 seconds; a clean exit when RL closes (code 0 or 2) closes the window.

---

## Discord Commands

### Voice & Detection

| Command | Description |
|---|---|
| `>join` | Join your current voice channel and start goal detection |
| `>leave` | Leave the voice channel and stop detection |
| `>play [name or number]` | Play a sound by name or by its number in `>list`, or a random one if omitted |
| `>sad [name]` | Play the sad version of a sound (random if omitted) |

### Sound Library

| Command | Description |
|---|---|
| `>list` | List all available sounds |
| `>upload [name]` | Upload an `.mp3` file as a new sound (attach to message); its volume is normalized automatically |
| `>refresh` | 🔒 Reload sounds from disk and normalize any new or changed files |
| `>normalize` | 🔒 Re-measure every sound and fix any that aren't at -14 LUFS |

### Stats & Info

| Command | Description |
|---|---|
| `>stats` | Show goal counts, session stats, and top 10 most played sounds |
| `>help` | Show this command list |

### Owner-only (🔒)

| Command | Description |
|---|---|
| `>test` | Run a full diagnostic self-test and report results |
| `>status_sync` | Manually trigger a Gemini AI-generated bot status from chat history |

*Owner is the Discord user ID set in `OWNER_ID` in your `.env`.*

---

## Auto-Behaviour

- **On RL start**: bot automatically joins the owner's current voice channel and starts goal detection.
- **On RL close**: bot stops detection, disconnects from voice, and exits (closing the CMD window).
- **`>leave` + RL restart**: manual leave is respected for the session; auto-rejoin re-activates on the next RL launch.
- **Empty VC**: bot disconnects automatically if all humans leave the voice channel.
- **Custom status**: every 6 hours, Gemini AI samples random chat history and sets a funny bot status (requires `GEMINI_API_KEY`).

---

## Project Files

| File | Purpose |
|---|---|
| `RLScoreBot.py` | Main bot — commands, goal detection loop (`ScoreTracker`), game monitor |
| `score_detector.py` | CV module — screen capture, reading a score box, comparing digit shapes |
| `logger.py` | Colourised console logging |
| `normalize_sounds.py` | Volume normalization via ffmpeg (used by the bot and from the command line) |
| `tests/` | Automated tests for goal detection and volume (see below) |
| `utils.py` | Path helper |
| `start_bot.bat` | Restart-loop launcher |
| `steam_launch.bat` | Steam launch option wrapper |
| `sounds/` | MP3 sound library |
| `images/` | Reference score images (0–20) for CV comparison |
| `stats.json` | Persistent goal and play count stats (auto-created, not in git) |
| `statuses.json` | Saved AI-generated statuses, used as fallbacks (auto-created, not in git) |
| `normalized.json` | Which sounds are already at the right volume (auto-created, not in git) |

---

## Tests

```bash
python -m unittest discover -s tests -v
```

Takes about 5 minutes; Rocket League doesn't need to be running.

- **`test_goal_detection.py`**: every score 0–20 for both teams, both teams in one game, goal flashes, hidden box during replays, new matches, the bot starting mid-match, and how fast the sound follows the goal. Uses real score-box screenshots from play (`tests/fixtures/live/`) plus generated images for the scores those don't cover.
- **`test_normalize.py`**: quiet, loud and peaky files reach -14 LUFS, `.wav` becomes `.mp3`, files already right are left alone, every file in `sounds/` is at the target, and `>upload` normalizes end to end.

---

## Troubleshooting

| Problem | Fix |
|---|---|
| Bot doesn't detect goals | Rocket League must be visible (not minimized). Check the console for `Initialized … score = N` lines once a match starts. Check the `images/` folder exists with the reference PNGs. |
| No sound plays | Check `ffmpeg.exe` is in the project folder. Make sure the bot is in a voice channel (`>join`). |
| A sound is skipped | Only one sound plays at a time: a goal during another sound (e.g. a long sad version) is skipped and logged as `Already playing audio`. |
| Sounds sound too loud/quiet | Run `>normalize`; it re-measures every file and fixes any that are off. |
