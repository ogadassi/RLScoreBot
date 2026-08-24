# RLScoreBot — Legacy Desktop Build

A local Discord bot that watches your Rocket League game and automatically plays a sound effect in your voice channel whenever a goal is scored.

> **Two builds exist.** This branch (`legacy/desktop-cv`) is the local desktop version.
> The online cloud build lives on `master` and is hosted on Render.com.

---

## How It Works

The bot uses **computer vision** to read your screen — no game mods or telemetry needed.

1. Every 100ms it takes a screenshot of the score area at the top-centre of the Rocket League window.
2. It converts the image to black-and-white and compares it against a library of reference score images.
3. When a score change is confirmed across 3 consecutive frames, it triggers a goal.
4. It plays a random MP3 from the `sounds/` folder in your Discord voice channel.
5. When Rocket League closes, the bot gracefully exits and the CMD window closes.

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
"F:\Programming\new stuff\RLScoreBot\steam_launch.bat" %command%
```

This opens the bot in a visible CMD window and then launches Rocket League. When RL closes, the bot shuts down and the window closes automatically.

### Manual launch

Double-click `start_bot.bat`, or run:

```bash
python RLScoreBot.py
```

`start_bot.bat` wraps the bot in a restart loop — crash exits (code 1) restart automatically, clean RL-close exits (code 2) close the window.

---

## Discord Commands

### Voice & Detection

| Command | Description |
|---|---|
| `>join` | Join your current voice channel and start goal detection |
| `>leave` | Leave the voice channel and stop detection |
| `>play [name]` | Play a sound by name, or a random sound if no name given |

### Sound Library

| Command | Description |
|---|---|
| `>list` | List all available sounds |
| `>upload [name]` | Upload an `.mp3` file as a new sound (attach to message) |
| `>refresh` | 🔒 Reload sounds from disk without restarting |
| `>normalize` | 🔒 Normalize all sounds to -14 LUFS using ffmpeg |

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
| `RLScoreBot.py` | Main bot — commands, goal detection loop, game monitor |
| `score_detector.py` | CV module — screen capture, image comparison, score reading |
| `logger.py` | Colourised console logging |
| `normalize_sounds.py` | Batch audio normalization via ffmpeg |
| `utils.py` | Path helper |
| `start_bot.bat` | Restart-loop launcher |
| `steam_launch.bat` | Steam launch option wrapper |
| `sounds/` | MP3 sound library |
| `images/` | Reference score images (0–20) for CV comparison |
| `stats.json` | Persistent goal and play count stats (auto-created) |

---

## Troubleshooting

| Problem | Fix |
|---|---|
| Bot doesn't detect goals | Make sure Rocket League is the foreground window. Check that `images/` folder exists with the reference PNGs. |
| No sound plays | Check `ffmpeg.exe` is in the project folder. Make sure the bot is in a voice channel (`>join`). |
| Bot exits immediately on launch | RL was not detected within 60 seconds of bot start. Launch RL first, or use `steam_launch.bat`. |
| Sounds sound too loud/quiet | Run `>normalize` to batch-normalize the whole library to -14 LUFS. |
