import asyncio
import os
import sys
import random
import re
import json
import time
import aiohttp
from datetime import datetime as _dt, timezone, timedelta
import discord
from discord.ext import commands, tasks
from dotenv import load_dotenv

import utils
import logger
import score_detector
import normalize_sounds

load_dotenv()
DISCORD_TOKEN  = os.getenv("DISCORD_TOKEN")
OWNER_ID       = int(os.getenv("OWNER_ID", "0"))
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY")

SOUNDS_DIR_NAME = "sounds"
FFMPEG_NAME     = "ffmpeg.exe"

_bot_start_time  = _dt.now()
_session_goals   = 0
_session_plays   = 0

_stats_path = utils.full_path("stats.json")

def load_stats():
    if os.path.isfile(_stats_path):
        try:
            with open(_stats_path, encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return {"total_goals": 0, "play_counts": {}}

def save_stats(data):
    try:
        with open(_stats_path, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, ensure_ascii=False)
    except Exception as e:
        logger.error(f"Failed to save stats.json: {e}")

_stats = load_stats()

_statuses_path = utils.full_path("statuses.json")
DEFAULT_STATUSES = [
    "Watching Rocket League ⚽",
    "What a save!",
    "Calculated.",
    "Centering...",
    "Defending...",
    "Nice shot!",
    "Great pass!",
    "Holy cow!",
    "Close one!",
    "This is Rocket League!",
]

def load_statuses():
    if os.path.isfile(_statuses_path):
        try:
            with open(_statuses_path, encoding="utf-8") as f:
                data = json.load(f)
                if isinstance(data, list) and data:
                    return data
        except Exception:
            pass
    return list(DEFAULT_STATUSES)

def save_status(new_status: str):
    if not new_status or not new_status.strip():
        return
    status_text = new_status.strip()
    statuses = load_statuses()
    if status_text not in statuses:
        statuses.append(status_text)
        if len(statuses) > 100:
            statuses = statuses[-100:]
        try:
            with open(_statuses_path, "w", encoding="utf-8") as f:
                json.dump(statuses, f, indent=2, ensure_ascii=False)
        except Exception as e:
            logger.error(f"Failed to save statuses.json: {e}")

def get_fallback_status():
    statuses = load_statuses()
    return random.choice(statuses) if statuses else "Watching Rocket League ⚽"

def record_goal():
    global _session_goals, _stats
    _session_goals += 1
    _stats["total_goals"] = _stats.get("total_goals", 0) + 1
    save_stats(_stats)

def record_play(sound_filename):
    global _session_plays, _stats
    _session_plays += 1
    counts = _stats.setdefault("play_counts", {})
    counts[sound_filename] = counts.get(sound_filename, 0) + 1
    save_stats(_stats)

def normalize_name(s):
    base, _ = os.path.splitext(s.lower())
    return re.sub(r'[\s_\-]+', '', base)

def scan_sounds():
    dir_path = utils.full_path(SOUNDS_DIR_NAME)
    if not os.path.isdir(dir_path):
        logger.error(f"Sounds directory missing at: {dir_path}")
        return {}
    sound_map = {}
    for filename in os.listdir(dir_path):
        if filename.endswith(".mp3"):
            norm = normalize_name(filename)
            sound_map[norm] = filename
    return sound_map

sounds = scan_sounds()

async def normalize_new_sounds():
    """Bring any sound added or changed outside >upload to the standard loudness."""
    sounds_dir = utils.full_path(SOUNDS_DIR_NAME)
    if not os.path.isdir(sounds_dir):
        return 0
    results = await asyncio.to_thread(normalize_sounds.ensure_normalized, sounds_dir)
    fixed = 0
    for f, ok, msg in results:
        if not ok:
            logger.error(f"Could not normalize {f}: {msg}")
        elif "->" in msg:
            fixed += 1
            logger.info(f"Normalized volume of {f}: {msg}")
    return fixed

def random_sound():
    if not sounds:
        return None
    return random.choice(list(sounds.values()))

# "Sad version" for the other team's goals: play at SAD_SPEED of normal speed
# with the pitch dropping along with it, like a slowed-down record. Converting
# to 48 kHz first means every file gets the same effect whatever its own rate.
SAD_SPEED  = 0.8
SAD_FILTER = f"aresample=48000,asetrate={int(48000 * SAD_SPEED)},aresample=48000"

def play_sound(voice_client, sound_filename, sad=False):
    if not voice_client or not voice_client.is_connected():
        logger.warn("Voice client not connected.")
        return
    if not sound_filename:
        logger.warn("No sound available to play.")
        return
    if voice_client.is_playing():
        logger.info("Already playing audio — goal skipped.")
        return
    sound_path = utils.full_path(SOUNDS_DIR_NAME, sound_filename)
    if not os.path.isfile(sound_path):
        logger.error(f"Sound file missing: {sound_path}")
        return
    ffmpeg_path = utils.full_path(FFMPEG_NAME)
    if not os.path.isfile(ffmpeg_path):
        ffmpeg_path = "ffmpeg"

    record_play(sound_filename)
    voice_client.play(discord.FFmpegPCMAudio(
        executable=ffmpeg_path,
        source=sound_path,
        options=f'-af "{SAD_FILTER}"' if sad else None,
    ))
    logger.playing(sound_filename, sad=sad)

intents = discord.Intents.default()
intents.voice_states    = True
intents.message_content = True
intents.members         = True

bot = commands.Bot(command_prefix=">", intents=intents, help_command=None)

# ── State flags ───────────────────────────────────────────────────────────────
# Set True only when the owner runs >leave — prevents auto-rejoin until RL
# restarts. Automatically cleared on the next RL launch detection.
bot._manual_leave     = False
bot._rl_was_running   = False   # tracks previous RL running state
bot._is_connecting    = False   # prevents overlapping connect attempts
bot._is_shutting_down = False   # prevents re-entrant events during shutdown

def is_rl_running():
    try:
        cmd = 'tasklist /FI "IMAGENAME eq RocketLeague.exe" /FO CSV /NH'
        out = os.popen(cmd).read()
        return "RocketLeague.exe" in out
    except Exception as e:
        logger.error(f"Error checking RL process: {e}")
        return False

def owner_only():
    async def predicate(ctx):
        if not OWNER_ID:
            await ctx.send("❌ `OWNER_ID` not set in `.env`. Owner commands disabled.")
            return False
        if ctx.author.id != OWNER_ID:
            await ctx.send("❌ Permission denied. Owner-only command.")
            return False
        return True
    return commands.check(predicate)

# ── Prefix Commands ───────────────────────────────────────────────────────────

@bot.command(name="help", help="Show all available commands")
async def help_cmd(ctx):
    embed = discord.Embed(
        title="🎮 RLScoreBot — Commands",
        description="Auto goal celebration bot for Rocket League",
        color=discord.Color.from_str("#5865F2"),
    )
    embed.add_field(
        name=">join",
        value="Join your current voice channel & start goal detection",
        inline=False,
    )
    embed.add_field(
        name=">leave",
        value="Leave the voice channel & stop goal detection",
        inline=False,
    )
    embed.add_field(
        name=">play [name or number]",
        value="Play a specific sound by name/number, or random if omitted (e.g. `>play 49` or `>play marg`)",
        inline=False,
    )
    embed.add_field(
        name=">sad [name]",
        value="Play the sad (slowed, pitched-down) version of a sound — what plays when the other team scores",
        inline=False,
    )
    embed.add_field(
        name=">list",
        value="List all available sound files in the library",
        inline=False,
    )
    embed.add_field(
        name=">stats",
        value="Show goal counts & play statistics",
        inline=False,
    )
    embed.add_field(
        name=">upload [sound_name]",
        value="Upload an MP3 sound file to the sound library",
        inline=False,
    )
    embed.add_field(
        name=">refresh",
        value="[Owner] Reload sounds from disk without restarting",
        inline=False,
    )
    embed.add_field(
        name=">normalize",
        value="[Owner] Normalize all sounds to -14 LUFS",
        inline=False,
    )
    embed.add_field(
        name=">status_sync",
        value="[Owner] Manually trigger custom status sync from chat history",
        inline=False,
    )
    embed.add_field(
        name=">test",
        value="[Owner] Run diagnostic self-test",
        inline=False,
    )
    embed.set_footer(text="Prefix: >  |  RLScoreBot Desktop")
    await ctx.send(embed=embed)


@bot.command(name="join", help="Join your voice channel and start score detection")
async def join_cmd(ctx):
    # Manual join clears the manual-leave flag so auto-rejoin works again
    bot._manual_leave = False
    if not ctx.author.voice or not ctx.author.voice.channel:
        await ctx.send("❌ You need to be in a voice channel first!")
        return

    channel = ctx.author.voice.channel
    voice_client = ctx.guild.voice_client

    if voice_client and voice_client.is_connected():
        if voice_client.channel.id == channel.id:
            await ctx.send(f"✅ Already in **{channel.name}**.")
            return
        await voice_client.move_to(channel)
        logger.info(f"Moved to voice channel: {channel.name}")
    else:
        await channel.connect()
        logger.info(f"Joined voice channel: {channel.name}")

    if not check_goal.is_running():
        check_goal.start(ctx.guild)
        logger.info("Goal detection loop started manually.")

    await ctx.send(f"✅ Joined **{channel.name}**! Score detection active.")


@bot.command(name="leave", help="Leave the voice channel and stop score detection")
async def leave_cmd(ctx):
    bot._manual_leave = True
    voice_client = ctx.guild.voice_client

    if check_goal.is_running():
        check_goal.stop()
        logger.info("Goal detection loop stopped.")

    if voice_client and voice_client.is_connected():
        await voice_client.disconnect()
        logger.info("Disconnected from voice channel.")
        await ctx.send("👋 Disconnected from voice channel.")
    else:
        await ctx.send("⚠️ I'm not in a voice channel.")


@bot.command(name="play", help="Play a sound by number, name, or random if omitted")
async def play_cmd(ctx, *, sound_name: str = None):
    voice_client = ctx.guild.voice_client
    if not voice_client or not voice_client.is_connected():
        await ctx.send("❌ I'm not in a voice channel! Use `>join` first.")
        return

    if sound_name is None:
        chosen = random_sound()
        if not chosen:
            await ctx.send("❌ Sound library is empty.")
            return
        play_sound(voice_client, chosen)
        await ctx.send(f"🎵 Playing random sound: **`{chosen}`**")
        return

    # Check if user requested a sound by number (e.g. ">play 49" or ">play #49")
    clean_num = re.sub(r'^[#№]\s*', '', sound_name.strip())
    if clean_num.isdigit():
        idx = int(clean_num)
        sorted_sounds = sorted(sounds.values())
        if 1 <= idx <= len(sorted_sounds):
            chosen = sorted_sounds[idx - 1]
            play_sound(voice_client, chosen)
            await ctx.send(f"🎵 Playing **#{idx}**: **`{chosen}`**")
            return
        else:
            await ctx.send(f"❌ Sound number `#{idx}` is out of range (1–{len(sorted_sounds)}). Use `>list` to see available sounds.")
            return

    norm = normalize_name(sound_name)
    if norm in sounds:
        play_sound(voice_client, sounds[norm])
        await ctx.send(f"🎵 Playing: **`{sounds[norm]}`**")
    else:
        matched_file = None
        for key, val in sounds.items():
            if norm in key:
                matched_file = val
                break

        if matched_file:
            play_sound(voice_client, matched_file)
            await ctx.send(f"🎵 Playing closest match: **`{matched_file}`**")
        else:
            await ctx.send(f"❌ Sound `'{sound_name}'` not found. Use `>list` to see available sounds.")


@bot.command(name="sad", help="Play the sad (slowed, pitched-down) version of a sound")
async def sad_cmd(ctx, *, sound_name: str = None):
    voice_client = ctx.guild.voice_client
    if not voice_client or not voice_client.is_connected():
        await ctx.send("❌ I'm not in a voice channel! Use `>join` first.")
        return

    if sound_name is None:
        chosen = random_sound()
    else:
        norm = normalize_name(sound_name)
        chosen = sounds.get(norm) or next((v for k, v in sounds.items() if norm in k), None)

    if not chosen:
        await ctx.send(f"❌ Sound `'{sound_name}'` not found. Use `>list` to see available sounds.")
        return
    play_sound(voice_client, chosen, sad=True)
    await ctx.send(f"😢 Playing sad version: **`{chosen}`**")


@bot.command(name="list", help="List all available sound files")
async def list_cmd(ctx):
    if not sounds:
        await ctx.send("❌ Sound library is empty.")
        return

    sound_names = sorted(sounds.values())
    list_str = "\n".join(f"`{i+1}.` {os.path.splitext(s)[0]}" for i, s in enumerate(sound_names))

    if len(list_str) > 1900:
        pages = []
        current = ""
        for line in list_str.split("\n"):
            if len(current) + len(line) + 1 > 1900:
                pages.append(current)
                current = line
            else:
                current += f"\n{line}" if current else line
        if current:
            pages.append(current)

        for idx, page in enumerate(pages):
            embed = discord.Embed(
                title=f"🎵 Sound Library ({idx+1}/{len(pages)})",
                description=page,
                color=discord.Color.from_str("#5865F2"),
            )
            await ctx.send(embed=embed)
    else:
        embed = discord.Embed(
            title=f"🎵 Sound Library ({len(sounds)} sounds)",
            description=list_str,
            color=discord.Color.from_str("#5865F2"),
        )
        await ctx.send(embed=embed)


@bot.command(name="upload", help="Upload a new sound file (.mp3)")
async def upload_cmd(ctx, *, custom_name: str = None):
    if not ctx.message.attachments:
        await ctx.send("❌ Please attach an `.mp3` file to your message!")
        return

    attachment = ctx.message.attachments[0]
    filename = attachment.filename

    if not filename.lower().endswith(".mp3"):
        await ctx.send("❌ Only `.mp3` files are supported!")
        return

    if custom_name:
        safe_name = re.sub(r'[\s_\-]+', '_', custom_name.strip()).lower()
        if not safe_name.endswith(".mp3"):
            safe_name += ".mp3"
        save_filename = safe_name
    else:
        save_filename = filename

    sounds_dir = utils.full_path(SOUNDS_DIR_NAME)
    if not os.path.exists(sounds_dir):
        os.makedirs(sounds_dir, exist_ok=True)

    dest_path = os.path.join(sounds_dir, save_filename)
    await attachment.save(dest_path)

    # Bring it to the same loudness as every other sound before it can play
    ok, volume_msg = await asyncio.to_thread(normalize_sounds.normalize_file, dest_path)
    if ok:
        await asyncio.to_thread(normalize_sounds.ensure_normalized, sounds_dir)   # records it as done
        logger.success(f"Sound uploaded and normalized ({volume_msg}): {dest_path}")
    else:
        logger.error(f"Uploaded sound could not be normalized ({volume_msg}): {dest_path}")

    global sounds
    sounds = scan_sounds()

    embed = discord.Embed(
        title="✅ Sound Uploaded!" if ok else "⚠️ Sound Uploaded, volume NOT adjusted",
        description=f"Saved as: **`{save_filename}`**\nTotal sounds: **{len(sounds)}**",
        color=discord.Color.green() if ok else discord.Color.orange(),
    )
    embed.add_field(name="Volume", value=volume_msg, inline=False)
    embed.add_field(name="How to play it", value=f"`>play {os.path.splitext(save_filename)[0]}`", inline=False)
    await ctx.send(embed=embed)


@bot.command(name="refresh", help="Reload sound files from disk")
@owner_only()
async def refresh_cmd(ctx):
    global sounds
    fixed = await normalize_new_sounds()
    sounds = scan_sounds()
    logger.success(f"Sound library refreshed: {len(sounds)} sounds loaded")
    note = f" Adjusted the volume of **{fixed}** new/changed file(s)." if fixed else ""
    await ctx.send(f"✅ Sound library reloaded! **{len(sounds)}** sounds active.{note}")


@bot.command(name="normalize", help="Re-check every sound and bring it to -14 LUFS")
@owner_only()
async def normalize_cmd(ctx):
    sounds_dir = utils.full_path(SOUNDS_DIR_NAME)
    if not os.path.isdir(sounds_dir):
        await ctx.send("❌ No sounds folder found.")
        return

    status_msg = await ctx.send("🔊 Measuring every sound and fixing any that aren't at **-14 LUFS**... this may take a minute.")
    results = await asyncio.to_thread(normalize_sounds.ensure_normalized, sounds_dir, recheck=True)

    global sounds
    sounds = scan_sounds()

    changed = [(f, m) for f, ok, m in results if ok and "->" in m]
    failed  = [(f, m) for f, ok, m in results if not ok]
    for f, m in failed:
        logger.error(f"Normalize failed for {f}: {m}")

    embed = discord.Embed(
        title="🔊 Normalization Complete",
        color=discord.Color.green() if not failed else discord.Color.orange(),
    )
    embed.add_field(name="✅ Already right", value=str(len(results) - len(changed) - len(failed)), inline=True)
    embed.add_field(name="🔧 Adjusted", value=str(len(changed)), inline=True)
    embed.add_field(name="❌ Failed", value=str(len(failed)), inline=True)
    if changed:
        embed.add_field(name="Adjusted Files",
                        value="\n".join(f"`{f}` {m}" for f, m in changed[:10]), inline=False)
    if failed:
        embed.add_field(name="Failed Files",
                        value="\n".join(f"`{f}` {m[:80]}" for f, m in failed[:10]), inline=False)
    embed.set_footer(text="Target: -14 LUFS")

    await status_msg.delete()
    await ctx.send(embed=embed)


@bot.command(name="test", help="Run diagnostic self-test")
@owner_only()
async def test_cmd(ctx):
    logger.divider()
    logger.info("Running self-test diagnostics...")

    status_msg = await ctx.send("🔬 Running self-test diagnostics...")
    results = []

    if sounds:
        results.append(("✅", "Sounds loaded", f"{len(sounds)} sounds in memory"))
    else:
        logger.warn("No sounds loaded")
        results.append(("❌", "Sounds loaded", "No sounds — try `>refresh`"))

    ffmpeg_path = utils.full_path(FFMPEG_NAME)
    if os.path.isfile(ffmpeg_path):
        logger.success(f"FFmpeg found: {ffmpeg_path}")
        results.append(("✅", "FFmpeg found", ffmpeg_path))
    else:
        logger.error(f"FFmpeg missing: {ffmpeg_path}")
        results.append(("❌", "FFmpeg found", f"Missing at `{ffmpeg_path}`"))

    sounds_dir = utils.full_path(SOUNDS_DIR_NAME)
    if os.path.isdir(sounds_dir):
        disk_files = os.listdir(sounds_dir)
        results.append(("✅", "Sounds directory", f"{len(disk_files)} files on disk"))
    else:
        results.append(("❌", "Sounds directory", "Directory not found"))

    missing = [
        name for name in sounds.values()
        if not os.path.isfile(utils.full_path(SOUNDS_DIR_NAME, name))
    ]
    if not missing:
        results.append(("✅", "File integrity", "All registered sounds exist on disk"))
    else:
        logger.warn(f"Missing files: {missing}")
        results.append(("⚠️", "File integrity", f"{len(missing)} missing: {', '.join(missing[:5])}"))

    if DISCORD_TOKEN:
        results.append(("✅", "Discord token", "Token loaded from .env"))
    else:
        logger.error("DISCORD_TOKEN not set")
        results.append(("❌", "Discord token", "DISCORD_TOKEN not set in .env"))

    stats_path = utils.full_path("stats.json")
    if os.path.isfile(stats_path):
        try:
            with open(stats_path, encoding="utf-8") as f:
                loaded_stats = json.load(f)
            goals = loaded_stats.get("total_goals", 0)
            plays = sum(loaded_stats.get("play_counts", {}).values())
            results.append(("✅", "Stats file (stats.json)", f"Found and readable ({goals} goals, {plays} plays recorded)"))
        except Exception as e:
            results.append(("❌", "Stats file (stats.json)", f"Found but corrupted: {e}"))
    else:
        results.append(("⚠️", "Stats file (stats.json)", "Not found (will be created automatically)"))

    if OWNER_ID:
        results.append(("✅", "Owner ID configuration", f"Configured ID: `{OWNER_ID}`"))
    else:
        results.append(("⚠️", "Owner ID configuration", "OWNER_ID not set in .env. Owner-only commands disabled."))

    rl_running = is_rl_running()
    results.append(("✅" if rl_running else "⚠️", "Rocket League running", "Detected" if rl_running else "Not detected"))

    voice_client = ctx.guild.voice_client
    if voice_client and voice_client.is_connected():
        results.append(("✅", "Voice connection", f"Connected to **{voice_client.channel.name}**"))
        loop_state = "running" if check_goal.is_running() else "stopped"
        results.append(("✅" if check_goal.is_running() else "⚠️", "Goal detection loop", loop_state))
    else:
        results.append(("⚠️", "Voice connection", "Not in a voice channel (use `>join`)"))
        results.append(("⚠️", "Goal detection loop", "Not started — joins automatically on `>join`"))

    if voice_client and voice_client.is_connected() and sounds:
        if voice_client.is_playing():
            results.append(("⚠️", "Audio playback", "Already playing — skipped live test"))
        else:
            test_sound = random_sound()
            play_sound(voice_client, test_sound)
            results.append(("✅", "Audio playback", f"Playing `{test_sound}` now — can you hear it?"))
    else:
        results.append(("⏭️", "Audio playback", "Skipped — join a voice channel to test audio"))

    logger.divider()

    all_pass = all(e[0] == "✅" for e in results)
    embed = discord.Embed(
        title="🔬 Self-Test Report",
        color=discord.Color.green() if all_pass else discord.Color.orange(),
    )
    for emoji, label, detail in results:
        embed.add_field(name=f"{emoji} {label}", value=detail, inline=False)

    pass_count = sum(1 for e in results if e[0] == "✅")
    embed.set_footer(text=f"{pass_count}/{len(results)} checks passed")

    await status_msg.delete()
    await ctx.send(embed=embed)


# ── Goal Detection Loop ───────────────────────────────────────────────────────

class ScoreTracker:
    """
    Follows one team's score box; update() returns True when that team scored.

    The saved digit images come from an older HUD font and can't reliably
    tell 2/3, 5/6, 6/8, 8/9 apart, and "must read exactly score+1" meant one
    misread stopped every later goal. So a goal is "the digit in the box
    changed shape and held the new shape for STABLE_SECONDS": scores only go
    up by one, so we don't need to know which digit it is. The saved images
    are only used to spot a clear 0 (new match) and to put a number in the log.
    """
    CHANGE_PIXELS  = 15     # glyph_difference above this = a different digit (noise <= 2, real changes >= 32)
    STABLE_SECONDS = 0.6    # a new shape must hold this long (goal flashes are shorter)
    STABLE_READS   = 3      # ...and for at least this many reads
    ZERO_MARGIN    = 0.08   # how clearly a read must be "0" to count as a new match
    GOAL_COOLDOWN  = 4.0    # seconds after a goal while the digit animates in

    def __init__(self, name):
        self.name            = name
        self.score           = -1     # -1 = not read yet
        self.glyph           = None   # the digit shape currently on screen
        self.candidate       = None   # a different shape we're waiting to confirm
        self.candidate_hits  = 0
        self.candidate_since = 0.0
        self.cooldown_until  = 0.0

    def _differs(self, a, b):
        return score_detector.glyph_difference(a, b) > self.CHANGE_PIXELS

    def update(self, reading):
        now = time.monotonic()
        if reading.similarity <= score_detector.SAVED_IMAGE_SIMILARITY_THRESHOLD:
            # Box hidden or unreadable (menus, replays, loading, goal flash)
            self.candidate, self.candidate_hits = None, 0
            return False

        if self.glyph is not None and not self._differs(reading.glyph, self.glyph):
            self.glyph = reading.glyph   # follow tiny drift in how it's drawn
            self.candidate, self.candidate_hits = None, 0
            return False

        # The box shows something other than the known digit: wait until it holds
        if self.candidate is not None and not self._differs(reading.glyph, self.candidate):
            self.candidate_hits += 1
        else:
            self.candidate, self.candidate_hits, self.candidate_since = reading.glyph, 1, now
        if self.candidate_hits < self.STABLE_READS or now - self.candidate_since < self.STABLE_SECONDS:
            return False

        first_read = self.glyph is None
        self.glyph = reading.glyph
        self.candidate, self.candidate_hits = None, 0

        if first_read:
            self.score = reading.digit
            logger.detection("Initialized", f"{self.name} score = {self.score}")
            return False

        if now < self.cooldown_until:
            return False   # the scoring animation settling, not a new goal

        if reading.digit == 0 and reading.margin >= self.ZERO_MARGIN:
            if self.score != 0:
                logger.detection("Game reset", f"{self.name} score → 0")
            self.score = 0
            return False

        self.score += 1
        self.cooldown_until = now + self.GOAL_COOLDOWN
        return True


our_score   = ScoreTracker("our")     # left box: your team → normal sound
their_score = ScoreTracker("their")   # right box: other team → sad sound

@tasks.loop(seconds=0.1)
async def check_goal(guild):
    voice_client = guild.voice_client
    if not voice_client or not voice_client.is_connected():
        return

    try:
        # score_detector.best_match() handles window detection, cropping,
        # resizing, and PIL processing — raises RuntimeError if RL is not
        # focused/foreground, which we silently ignore.
        ours   = await asyncio.to_thread(score_detector.best_match, "left")
        theirs = await asyncio.to_thread(score_detector.best_match, "right")

        before = our_score.score
        if our_score.update(ours):
            logger.goal(before, our_score.score)
            record_goal()
            play_sound(voice_client, random_sound())

        before = their_score.score
        if their_score.update(theirs):
            logger.detection("Their goal", f"score {before} → {their_score.score}")
            play_sound(voice_client, random_sound(), sad=True)

    except RuntimeError:
        # RL not focused / minimized — silent, expected during normal use
        pass
    except Exception as e:
        logger.error(f"Detection loop: {e}")


@bot.command(name="stats", help="Show play stats and goal counts")
async def stats_cmd(ctx):
    uptime = _dt.now() - _bot_start_time
    h, rem = divmod(int(uptime.total_seconds()), 3600)
    m, s   = divmod(rem, 60)
    uptime_str = f"{h}h {m}m {s}s" if h else f"{m}m {s}s"

    top = sorted(_stats["play_counts"].items(), key=lambda x: x[1], reverse=True)[:10]

    embed = discord.Embed(
        title="📊 RLScoreBot — Stats",
        color=discord.Color.from_str("#5865F2"),
    )
    embed.add_field(
        name="🎯 Goals",
        value=(
            f"This session: **{_session_goals}**\n"
            f"All-time: **{_stats['total_goals']}**"
        ),
        inline=True,
    )
    embed.add_field(
        name="🎵 Sounds Played",
        value=(
            f"This session: **{_session_plays}**\n"
            f"Sounds loaded: **{len(sounds)}**"
        ),
        inline=True,
    )
    embed.add_field(name="⏱️ Uptime", value=uptime_str, inline=True)

    if top:
        leaderboard = "\n".join(
            f"`{i+1}.` {os.path.splitext(name)[0]} — **{count}** plays"
            for i, (name, count) in enumerate(top)
        )
        embed.add_field(name="🏆 Most Played (All-Time)", value=leaderboard, inline=False)
    else:
        embed.add_field(name="🏆 Most Played", value="No plays recorded yet.", inline=False)

    embed.set_footer(text="Stats persist across restarts  •  Session resets on each launch")
    await ctx.send(embed=embed)


# ── Gemini Status Sync ─────────────────────────────────────────────────────────

async def fetch_random_chat_history(guild):
    general_channel = None
    for channel in guild.text_channels:
        if channel.name.lower() == "general":
            general_channel = channel
            break

    if not general_channel:
        # Fallback: use the first readable text channel
        for channel in guild.text_channels:
            perms = channel.permissions_for(guild.me)
            if perms.read_messages and perms.read_message_history:
                general_channel = channel
                break

    if not general_channel:
        logger.warn("Could not find any readable text channel for status history.")
        return None

    try:
        start_date = general_channel.created_at
        now = _dt.now(timezone.utc)

        delta = now - start_date
        if delta.total_seconds() <= 0:
            logger.warn("Channel has no valid age/history.")
            return None

        random_seconds = random.randint(0, max(1, int(delta.total_seconds())))
        random_time = start_date + timedelta(seconds=random_seconds)

        messages = []
        async for msg in general_channel.history(limit=50, after=random_time):
            if msg.author.bot or not msg.content.strip():
                continue
            messages.append(f"{msg.author.display_name}: {msg.content.strip()}")

        if not messages:
            async for msg in general_channel.history(limit=50):
                if msg.author.bot or not msg.content.strip():
                    continue
                messages.append(f"{msg.author.display_name}: {msg.content.strip()}")
            messages.reverse()

        return "\n".join(messages)
    except Exception as e:
        logger.error(f"Error fetching random chat history: {e}")
        return None


GEMINI_FALLBACK_MODELS = [
    "gemini-2.5-flash",
    "gemini-flash-latest",
    "gemini-flash-lite-latest",
    "gemini-3.5-flash-lite",
    "gemini-3.7-flash",
]

async def generate_status_from_chat(chat_text: str, api_key: str) -> str:
    if not api_key:
        logger.warn("Gemini API key is missing. Cannot generate status.")
        return None

    payload = {
        "contents": [{
            "parts": [{
                "text": (
                    "Below is a segment of chat history from a Discord channel.\n"
                    "Generate a funny, concise custom status for a bot based on this chat.\n"
                    "Requirements:\n"
                    "1. Must be under 128 characters (extremely short and punchy).\n"
                    "2. Must sound like a custom status message (e.g. an activity, a funny quote, or a dry joke).\n"
                    "3. Absolutely do NOT wrap in quotation marks or prefix with 'Status:' or anything similar.\n"
                    "4. Output only the status text itself.\n\n"
                    f"Chat History:\n{chat_text}"
                )
            }]
        }]
    }

    try:
        async with aiohttp.ClientSession() as session:
            for model_name in GEMINI_FALLBACK_MODELS:
                url = f"https://generativelanguage.googleapis.com/v1beta/models/{model_name}:generateContent?key={api_key}"
                try:
                    async with session.post(url, json=payload, timeout=15) as response:
                        if response.status == 200:
                            data = await response.json()
                            candidates = data.get('candidates', [])
                            if not candidates:
                                continue

                            candidate = candidates[0]
                            content = candidate.get('content')
                            if not content or not content.get('parts'):
                                continue

                            status_text = content['parts'][0]['text'].strip()
                            lines = [l.strip().lstrip('*').lstrip('>').strip() for l in status_text.splitlines() if l.strip()]
                            clean_text = lines[0] if lines else status_text
                            if (clean_text.startswith('"') and clean_text.endswith('"')) or (clean_text.startswith("'") and clean_text.endswith("'")):
                                clean_text = clean_text[1:-1].strip()
                            return clean_text[:120]
                        else:
                            logger.warn(f"Gemini model '{model_name}' returned status {response.status}. Trying fallback model...")
                except Exception as e:
                    logger.warn(f"Error calling model '{model_name}': {e}. Trying fallback model...")
                    continue
    except Exception as e:
        logger.error(f"Error calling Gemini API: {e}")
        return None

    logger.error("All Gemini fallback models exhausted.")
    return None


async def update_bot_status(guild):
    logger.info("Syncing custom status with random chat history...")
    status_text = None

    if GEMINI_API_KEY:
        chat_log = await fetch_random_chat_history(guild)
        if chat_log:
            status_text = await generate_status_from_chat(chat_log, GEMINI_API_KEY)
            if status_text:
                save_status(status_text)

    if not status_text:
        status_text = get_fallback_status()
        logger.info(f'Using cached/fallback status: "{status_text}"')

    activity = discord.CustomActivity(name=status_text)
    await bot.change_presence(activity=activity)
    logger.success(f'Custom status updated to: "{status_text}"')
    return status_text


@tasks.loop(hours=6)
async def auto_status_loop():
    for guild in bot.guilds:
        status_text = await update_bot_status(guild)
        if status_text:
            break


# ── Voice Auto-Join Helper ───────────────────────────────────────────────────

async def auto_join_owner(target_guild=None):
    """
    Connects the bot to the owner's voice channel across all guilds (or target_guild).
    Moves to the owner's channel if the bot is already connected elsewhere.
    Only auto-joins if Rocket League is running.
    """
    if not OWNER_ID:
        return
    if bot._manual_leave or bot._is_connecting or bot._is_shutting_down:
        return
    if not is_rl_running():
        return

    guilds = [target_guild] if target_guild else bot.guilds
    for guild in guilds:
        if not guild:
            continue
        owner = guild.get_member(OWNER_ID)
        if not owner:
            try:
                owner = await guild.fetch_member(OWNER_ID)
            except Exception:
                continue

        if not owner or not owner.voice or not owner.voice.channel:
            continue

        owner_channel = owner.voice.channel
        current_vc = guild.voice_client

        # Bot is already connected (or connecting) in the target channel
        if current_vc and current_vc.channel and current_vc.channel.id == owner_channel.id:
            if current_vc.is_connected() and is_rl_running() and not check_goal.is_running():
                check_goal.start(guild)
                logger.info("Goal detection loop started automatically.")
            return

        bot._is_connecting = True
        try:
            if current_vc and (current_vc.is_connected() or getattr(current_vc, 'is_connecting', lambda: False)()):
                await current_vc.move_to(owner_channel)
                logger.success(f"Followed owner to voice channel: {owner_channel.name}")
            else:
                await owner_channel.connect(reconnect=True)
                logger.success(f"Auto-joined voice channel: {owner_channel.name}")

            if is_rl_running() and not check_goal.is_running():
                check_goal.start(guild)
                logger.info("Goal detection loop started automatically.")
        except discord.ClientException:
            # Already connected / transition in flight
            pass
        except Exception as e:
            logger.error(f"Failed to auto-join/move to voice channel: {e}")
        finally:
            bot._is_connecting = False
        break


# ── Game Monitor Loop ─────────────────────────────────────────────────────────

@tasks.loop(seconds=2)
async def monitor_game_status():
    """
    Watches RocketLeague.exe and keeps voice connection synced:
    - Automatically checks and ensures bot is in owner's VC while RL is running.
    - When RL starts: start goal detection loop.
    - When RL stops (after having been running): stop goal detection, disconnect VC, and exit.
    """
    if bot._is_shutting_down:
        return

    rl_running = is_rl_running()

    # ── RL just stopped (was running previously during this session) ───────────
    if not rl_running and bot._rl_was_running:
        logger.warn("Rocket League closed. Shutting down bot gracefully...")
        bot._is_shutting_down = True
        bot._rl_was_running = False

        if check_goal.is_running():
            check_goal.stop()

        for vc in list(bot.voice_clients):
            if vc and vc.is_connected():
                try:
                    await vc.disconnect(force=True)
                    logger.info("Disconnected from voice channel on RL shutdown.")
                except Exception:
                    pass

        await asyncio.sleep(0.5)
        try:
            await bot.close()
        finally:
            os._exit(0)

    # ── RL is running ─────────────────────────────────────────────────────────
    if rl_running:
        if not bot._rl_was_running:
            logger.info("Rocket League detected. Goal detection enabled.")
            bot._rl_was_running = True
            bot._manual_leave   = False

        # Continuously ensure bot is in voice channel with owner while RL is running
        await auto_join_owner()


@bot.event
async def on_voice_state_update(member, before, after):
    """Auto-join/follow owner when they change voice state, and auto-disconnect when channel is empty."""
    if bot._is_shutting_down:
        return

    # 1. If owner joins a VC or moves between VCs, auto-follow them (only if RL is running)
    if member.id == OWNER_ID:
        if after.channel is not None and before.channel != after.channel:
            bot._manual_leave = False   # moving/joining VC resets manual leave
            if is_rl_running():
                await auto_join_owner(member.guild)

    # 2. Auto-disconnect if no human members remain in the bot's channel
    for vc in list(bot.voice_clients):
        if vc.channel:
            human_members = [m for m in vc.channel.members if not m.bot]
            if len(human_members) == 0:
                logger.info(f"Voice channel #{vc.channel.name} is empty. Disconnecting...")
                if check_goal.is_running():
                    check_goal.stop()
                try:
                    await vc.disconnect()
                except Exception as e:
                    logger.error(f"Disconnect error: {e}")


@bot.command(name="status_sync", help="Manually trigger an LLM-generated status update from random general chat history")
@owner_only()
async def status_sync_cmd(ctx):
    await ctx.send("⏳ Sampling random historical chat history and calling Gemini AI...")
    status_text = await update_bot_status(ctx.guild)
    if status_text:
        await ctx.send(f'✅ Status updated to: "{status_text}"')
    else:
        await ctx.send("❌ Failed to update status. Check bot console logs for details.")


async def _startup_volume_check():
    global sounds
    fixed = await normalize_new_sounds()
    if fixed:
        sounds = scan_sounds()
        logger.success(f"Volume check: adjusted {fixed} sound(s) to -14 LUFS")


@bot.event
async def on_ready():
    logger.success(f"Connected to Discord as {bot.user}")
    logger.divider()

    # Track whether RL is running upon startup
    bot._rl_was_running = is_rl_running()

    if not auto_status_loop.is_running():
        auto_status_loop.start()
        logger.info("Custom status auto-update loop started.")

    if not monitor_game_status.is_running():
        monitor_game_status.start()
        logger.info("Game status monitor loop started.")

    if not getattr(bot, "_checked_volumes", False):
        bot._checked_volumes = True
        asyncio.create_task(_startup_volume_check())

    # Auto-join owner immediately on startup only if Rocket League is running
    if bot._rl_was_running:
        logger.info("Rocket League is running on startup. Joining voice channel...")
        await auto_join_owner()
    else:
        logger.info("Rocket League is not running. Waiting for game launch...")


async def main():
    if not DISCORD_TOKEN:
        logger.error("DISCORD_TOKEN is missing! Please set it in your .env file.")
        return
    async with bot:
        await bot.start(DISCORD_TOKEN)

if __name__ == "__main__":
    asyncio.run(main())