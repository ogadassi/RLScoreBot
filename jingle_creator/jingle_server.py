"""
Jingle Creator — FastAPI Backend
Handles YouTube audio extraction and ffmpeg processing for RLScoreBot jingle creation.
"""

import os
import json
import time
import hashlib
import asyncio
import tempfile
import logging
from pathlib import Path
from typing import Optional

from fastapi import FastAPI, HTTPException, Request
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse, StreamingResponse, JSONResponse
from fastapi.middleware.cors import CORSMiddleware
from fastapi.background import BackgroundTasks
from pydantic import BaseModel
from slowapi import Limiter, _rate_limit_exceeded_handler
from slowapi.util import get_remote_address
from slowapi.errors import RateLimitExceeded

# ─── Logging ────────────────────────────────────────────────────────────────
logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
log = logging.getLogger(__name__)

# ─── Rate Limiter ────────────────────────────────────────────────────────────
limiter = Limiter(key_func=get_remote_address, default_limits=["100/hour"])

app = FastAPI(title="Jingle Creator API", version="1.0.0")
app.state.limiter = limiter
app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

# ─── Static Files ─────────────────────────────────────────────────────────────
STATIC_DIR = Path(__file__).parent / "static"
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

# ─── Audio Cache (in-memory, keyed by URL hash) ──────────────────────────────
# Maps url_hash -> (filepath, timestamp)
_audio_cache: dict[str, tuple[str, float]] = {}
CACHE_TTL = 600  # 10 minutes

CACHE_DIR = Path(tempfile.gettempdir()) / "jingle_cache"
CACHE_DIR.mkdir(exist_ok=True)

# ─── YouTube Cookies (from YOUTUBE_COOKIES env var) ──────────────────────────
# Set this in Render's Environment tab with the contents of a cookies.txt file
# exported from your browser while logged into YouTube.
COOKIE_FILE: Optional[Path] = None
_raw_cookies = os.environ.get("YOUTUBE_COOKIES", "").strip()
if _raw_cookies:
    _cookie_path = CACHE_DIR / "yt_cookies.txt"
    # Normalize line endings to Unix (LF) — Windows CRLF breaks cookie parsing
    _cookie_path.write_text(_raw_cookies.replace("\r\n", "\n").replace("\r", "\n"))
    COOKIE_FILE = _cookie_path
    log.info(f"YouTube cookies loaded ({_cookie_path.stat().st_size} bytes)")
else:
    log.warning("YOUTUBE_COOKIES not set — YouTube may block requests from cloud IPs")


def cache_key(url: str) -> str:
    return hashlib.md5(url.encode()).hexdigest()


def get_cached_audio(url: str) -> Optional[str]:
    key = cache_key(url)
    if key in _audio_cache:
        path, ts = _audio_cache[key]
        if time.time() - ts < CACHE_TTL and os.path.exists(path):
            return path
        # Expired — clean up
        _audio_cache.pop(key, None)
        try:
            os.unlink(path)
        except OSError:
            pass
    return None


def store_cached_audio(url: str, path: str) -> None:
    _audio_cache[cache_key(url)] = (path, time.time())


# ─── ffmpeg Resolution ───────────────────────────────────────────────────────
def get_ffmpeg() -> str:
    """Return path to ffmpeg — prefers system ffmpeg on Railway (Linux)."""
    return "ffmpeg"


# ─── Core Async Helpers ──────────────────────────────────────────────────────
async def run_command(cmd: list[str], error_msg: str = "Command failed") -> tuple[bytes, bytes]:
    """Run a subprocess command asynchronously."""
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout, stderr = await proc.communicate()
    if proc.returncode != 0:
        log.error(f"{error_msg}: {stderr.decode()[:500]}")
        raise HTTPException(status_code=400, detail=f"{error_msg}: {stderr.decode()[:300]}")
    return stdout, stderr


# ─── Robust Audio & Metadata Extraction ────────────────────────────────────
def sync_fetch_oembed(url: str) -> Optional[dict]:
    """Fetch video metadata using YouTube's public oEmbed API."""
    import urllib.request
    import urllib.parse
    try:
        oembed_url = f"https://www.youtube.com/oembed?url={urllib.parse.quote(url)}&format=json"
        req = urllib.request.Request(oembed_url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=10) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            return {
                "title": data.get("title", "YouTube Audio"),
                "duration": 0,  # oEmbed doesn't include duration
                "thumbnail": data.get("thumbnail_url", ""),
                "uploader": data.get("author_name", "YouTube"),
                "webpage_url": url,
            }
    except Exception as e:
        log.warning(f"oEmbed fetch failed: {e}")
        return None


def sync_fetch_cobalt(url: str, output_mp3_path: str) -> bool:
    """Download YouTube audio using Cobalt API."""
    import urllib.request
    try:
        api_url = "https://api.cobalt.tools/"
        payload = json.dumps({
            "url": url,
            "downloadMode": "audio",
            "audioFormat": "mp3",
        }).encode("utf-8")

        req = urllib.request.Request(
            api_url,
            data=payload,
            headers={
                "Accept": "application/json",
                "Content-Type": "application/json",
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)",
            },
            method="POST"
        )
        with urllib.request.urlopen(req, timeout=15) as resp:
            res_data = json.loads(resp.read().decode("utf-8"))

        dl_url = res_data.get("url")
        if not dl_url and "picker" in res_data:
            items = res_data.get("picker", [])
            if items:
                dl_url = items[0].get("url")

        if not dl_url:
            log.warning(f"Cobalt response contained no download URL: {res_data}")
            return False

        log.info("Cobalt download URL obtained. Fetching audio stream...")
        dl_req = urllib.request.Request(dl_url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(dl_req, timeout=30) as audio_resp, open(output_mp3_path, "wb") as out_file:
            while chunk := audio_resp.read(65536):
                out_file.write(chunk)

        if os.path.exists(output_mp3_path) and os.path.getsize(output_mp3_path) > 1000:
            log.info(f"Cobalt download successful: {output_mp3_path}")
            return True
    except Exception as e:
        log.warning(f"Cobalt download attempt failed: {e}")
    return False


async def get_audio_duration_ffprobe(file_path: str) -> float:
    """Get exact duration in seconds of an audio file using ffprobe."""
    try:
        stdout, _ = await run_command(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration",
             "-of", "default=noprint_wrappers=1:nokey=1", file_path],
            error_msg="ffprobe failed"
        )
        return float(stdout.decode().strip())
    except Exception as e:
        log.warning(f"ffprobe duration check failed: {e}")
        return 0.0


async def fetch_video_info(url: str) -> dict:
    """Fetch video metadata with yt-dlp (android client) and fallback to oEmbed."""
    # Strategy 1: Try yt-dlp with android player client (bypasses n-challenge)
    cmd = [
        "yt-dlp", "--dump-json", "--no-playlist",
        "--js-runtimes", "node:/usr/bin/node",
        "--extractor-args", "youtube:player_client=android,web",
    ]
    if COOKIE_FILE:
        cmd += ["--cookies", str(COOKIE_FILE)]
    cmd.append(url)

    try:
        stdout, _ = await run_command(cmd, error_msg="yt-dlp info command failed")
        info = json.loads(stdout.decode())
        return {
            "title": info.get("title", "Unknown"),
            "duration": info.get("duration", 0),
            "thumbnail": info.get("thumbnail", ""),
            "uploader": info.get("uploader", "Unknown"),
            "webpage_url": info.get("webpage_url", url),
        }
    except Exception as err:
        log.warning(f"yt-dlp fetch_video_info failed ({err}). Trying oEmbed fallback...")

    # Strategy 2: Fallback to YouTube oEmbed API
    oembed = await asyncio.to_thread(sync_fetch_oembed, url)
    if oembed:
        # Pre-download audio to measure duration via ffprobe if possible
        try:
            audio_path = await download_audio(url)
            dur = await get_audio_duration_ffprobe(audio_path)
            oembed["duration"] = dur or 300.0
        except Exception:
            oembed["duration"] = 300.0  # Default 5-minute fallback duration
        return oembed

    raise HTTPException(status_code=400, detail="Failed to fetch video info. Please verify the YouTube URL.")


async def download_audio(url: str) -> str:
    """Download audio from YouTube using Cobalt API -> Android yt-dlp -> Standard yt-dlp."""
    cached = get_cached_audio(url)
    if cached:
        log.info(f"Cache hit for {url[:60]}")
        return cached

    log.info(f"Downloading audio for: {url[:60]}")
    key = cache_key(url)
    dest_path = str(CACHE_DIR / f"{key}.mp3")

    # Strategy A: Try Cobalt API first
    cobalt_success = await asyncio.to_thread(sync_fetch_cobalt, url, dest_path)
    if cobalt_success:
        store_cached_audio(url, dest_path)
        return dest_path

    # Strategy B: Try yt-dlp with android player client
    log.info("Trying yt-dlp (android client)...")
    output_template = str(CACHE_DIR / f"{key}.%(ext)s")
    cmd_android = [
        "yt-dlp", "-x",
        "--audio-format", "mp3",
        "--audio-quality", "0",
        "-o", output_template,
        "--no-playlist",
        "--extractor-args", "youtube:player_client=android,web",
        url,
    ]
    try:
        await run_command(cmd_android, error_msg="yt-dlp android client failed")
        matches = list(CACHE_DIR.glob(f"{key}.*"))
        if matches:
            path = str(matches[0])
            store_cached_audio(url, path)
            log.info(f"yt-dlp android download successful: {path}")
            return path
    except Exception as e:
        log.warning(f"yt-dlp android client strategy failed: {e}")

    # Strategy C: Standard yt-dlp with cookies & node JS runtime
    log.info("Trying standard yt-dlp with cookies...")
    cmd_standard = [
        "yt-dlp", "-x",
        "--audio-format", "mp3",
        "--audio-quality", "0",
        "-o", output_template,
        "--no-playlist",
        "--js-runtimes", "node:/usr/bin/node",
    ]
    if COOKIE_FILE:
        cmd_standard += ["--cookies", str(COOKIE_FILE)]
    cmd_standard.append(url)

    await run_command(cmd_standard, error_msg="All YouTube download strategies failed")

    matches = list(CACHE_DIR.glob(f"{key}.*"))
    if not matches:
        raise HTTPException(status_code=500, detail="Audio download produced no file")

    path = str(matches[0])
    store_cached_audio(url, path)
    log.info(f"Downloaded and cached: {path}")
    return path


async def process_audio(
    input_path: str,
    output_path: str,
    start: float,
    end: float,
    fade_in: float,
    fade_out: float,
) -> None:
    """Trim audio and apply fade in/out via ffmpeg."""
    duration = end - start
    if duration <= 0:
        raise HTTPException(status_code=400, detail="End time must be greater than start time")
    if duration > 60:
        raise HTTPException(status_code=400, detail="Clip duration cannot exceed 60 seconds")

    # Build audio filter chain
    filters = []
    if fade_in > 0:
        filters.append(f"afade=t=in:st=0:d={fade_in:.3f}")
    if fade_out > 0:
        fade_start = max(0.0, duration - fade_out)
        filters.append(f"afade=t=out:st={fade_start:.3f}:d={fade_out:.3f}")
    filter_str = ",".join(filters) if filters else "anull"

    ffmpeg = get_ffmpeg()
    await run_command(
        [
            ffmpeg, "-y",
            "-ss", str(start),
            "-t", str(duration),
            "-i", input_path,
            "-af", filter_str,
            "-codec:a", "libmp3lame",
            "-q:a", "2",
            output_path,
        ],
        error_msg="Failed to process audio"
    )


# ─── Request Models ──────────────────────────────────────────────────────────
class FetchInfoRequest(BaseModel):
    url: str


class ProcessRequest(BaseModel):
    url: str
    start: float
    end: float
    fade_in: float = 0.0
    fade_out: float = 0.0
    filename: str = "jingle"


# ─── Routes ──────────────────────────────────────────────────────────────────
@app.get("/")
async def serve_index():
    return FileResponse(STATIC_DIR / "index.html")


@app.get("/health")
async def health():
    return {"status": "ok"}


@app.get("/api/debug")
async def debug():
    """Diagnostic endpoint — shows runtime environment info."""
    import shutil
    node_path = shutil.which("node")
    node_ver = None
    if node_path:
        try:
            proc = await asyncio.create_subprocess_exec(
                node_path, "--version",
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
            )
            out, _ = await proc.communicate()
            node_ver = out.decode().strip()
        except Exception as e:
            node_ver = f"error: {e}"

    ytdlp_ver = None
    try:
        proc = await asyncio.create_subprocess_exec(
            "yt-dlp", "--version",
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
        )
        out, _ = await proc.communicate()
        ytdlp_ver = out.decode().strip()
    except Exception as e:
        ytdlp_ver = f"error: {e}"

    cookie_info = None
    if COOKIE_FILE and COOKIE_FILE.exists():
        lines = COOKIE_FILE.read_text().splitlines()
        cookie_info = {
            "size_bytes": COOKIE_FILE.stat().st_size,
            "line_count": len(lines),
            "first_line": lines[0] if lines else "(empty)",
        }

    return {
        "node_path": node_path,
        "node_version": node_ver,
        "ytdlp_version": ytdlp_ver,
        "cookie_file": str(COOKIE_FILE) if COOKIE_FILE else None,
        "cookie_info": cookie_info,
    }


@app.post("/api/fetch-info")
@limiter.limit("30/hour")
async def api_fetch_info(request: Request, body: FetchInfoRequest):
    """Return YouTube video metadata (title, duration, thumbnail)."""
    if not body.url.strip():
        raise HTTPException(status_code=400, detail="URL is required")
    info = await fetch_video_info(body.url.strip())
    return info


@app.post("/api/process")
@limiter.limit("15/hour")
async def api_process(request: Request, body: ProcessRequest, background_tasks: BackgroundTasks):
    """
    Download (or use cached) audio, trim, apply fades, return MP3.
    Used for both preview (inline) and download (attachment) — frontend handles distinction.
    """
    if not body.url.strip():
        raise HTTPException(status_code=400, detail="URL is required")

    # Validate
    if body.start < 0:
        raise HTTPException(status_code=400, detail="Start time cannot be negative")
    if body.end <= body.start:
        raise HTTPException(status_code=400, detail="End must be after start")
    if body.fade_in < 0 or body.fade_in > 10:
        raise HTTPException(status_code=400, detail="Fade in must be 0–10 seconds")
    if body.fade_out < 0 or body.fade_out > 10:
        raise HTTPException(status_code=400, detail="Fade out must be 0–10 seconds")

    # Sanitize filename
    safe_name = "".join(c for c in body.filename if c.isalnum() or c in " _-").strip() or "jingle"

    # Get raw audio (cached)
    input_path = await download_audio(body.url.strip())

    # Process to a temp file
    tmp_file = tempfile.NamedTemporaryFile(suffix=".mp3", delete=False, dir=CACHE_DIR)
    tmp_file.close()
    output_path = tmp_file.name

    try:
        await process_audio(input_path, output_path, body.start, body.end, body.fade_in, body.fade_out)
    except Exception:
        background_tasks.add_task(os.unlink, output_path)
        raise

    # Stream back to client
    file_size = os.path.getsize(output_path)

    def iterfile():
        try:
            with open(output_path, "rb") as f:
                while chunk := f.read(65536):
                    yield chunk
        finally:
            try:
                os.unlink(output_path)
            except OSError:
                pass

    return StreamingResponse(
        iterfile(),
        media_type="audio/mpeg",
        headers={
            "Content-Disposition": f'inline; filename="{safe_name}.mp3"',
            "Content-Length": str(file_size),
            "Accept-Ranges": "bytes",
            "X-Filename": f"{safe_name}.mp3",
        },
    )
