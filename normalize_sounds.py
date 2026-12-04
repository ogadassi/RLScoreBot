# -*- coding: utf-8 -*-
"""
normalize_sounds.py
-------------------
Makes every sound in sounds/ play at the same loudness (-14 LUFS by default).

How: ffmpeg's loudnorm filter in two passes. Pass 1 measures the whole file;
pass 2 applies one fixed gain (with a peak limit of -1.5 dBTP) so the result
lands on the target. The old single-pass mode guessed as it went and left
files several dB off. After converting, the file is measured again.

Files already within TOLERANCE_LU of the target are left untouched, so
re-running never re-encodes (and degrades) a file that's already right.
Results are cached in normalized.json (by file size and modified time) so the
bot can check the whole folder at startup in a moment.

The bot calls this:
- on >upload, for the new file
- at startup and on >refresh, for any file added or changed outside the bot
- on >normalize, for every file (forced re-check)

Usage:
    python normalize_sounds.py            check all, fix what's off
    python normalize_sounds.py --lufs -16 (quieter target)
    python normalize_sounds.py --report   only measure, change nothing
"""

import argparse
import json
import os
import subprocess
import sys
import tempfile

# ── Config ────────────────────────────────────────────────────────────────────
SCRIPT_DIR   = os.path.dirname(os.path.abspath(__file__))
SOUNDS_DIR   = os.path.join(SCRIPT_DIR, "sounds")
FFMPEG_PATH  = os.path.join(SCRIPT_DIR, "ffmpeg.exe")
CACHE_PATH   = os.path.join(SCRIPT_DIR, "normalized.json")

TARGET_LUFS  = -14.0
TRUE_PEAK    = -1.5
TOLERANCE_LU = 0.5      # "already normalized" if this close to the target

SUPPORTED_EXTS = {".mp3", ".wav", ".ogg", ".flac", ".m4a"}

_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


# ── Helpers ───────────────────────────────────────────────────────────────────

def _ffmpeg():
    return FFMPEG_PATH if os.path.isfile(FFMPEG_PATH) else "ffmpeg"


def measure(file_path: str) -> dict:
    """Loudness stats of a file: input_i (LUFS), input_tp, input_lra, input_thresh, target_offset."""
    p = subprocess.run(
        [_ffmpeg(), "-hide_banner", "-nostats", "-i", file_path,
         "-af", f"loudnorm=I={TARGET_LUFS}:TP={TRUE_PEAK}:print_format=json", "-f", "null", "-"],
        capture_output=True, text=True, errors="replace", creationflags=_NO_WINDOW,
    )
    err = p.stderr
    if p.returncode != 0 or "{" not in err:
        tail = " | ".join(err.strip().splitlines()[-3:]) or "unknown error"
        raise RuntimeError(f"ffmpeg could not read the file: {tail}")
    stats = json.loads(err[err.rindex("{"):err.rindex("}") + 1])
    return {k: float(v) for k, v in stats.items() if k.startswith(("input_", "target_offset"))}


def normalize_file(file_path: str, target_lufs: float = TARGET_LUFS, force: bool = False) -> tuple[bool, str]:
    """
    Bring one file to target_lufs. Non-MP3 files are converted to MP3 (the
    bot only plays .mp3) and the original removed.
    Returns (success, message). The message says the loudness before/after.
    """
    try:
        before = measure(file_path)
    except Exception as exc:
        return False, str(exc)

    lufs = before["input_i"]
    if lufs == float("-inf") or lufs < -70:
        return False, "file is silent"

    is_mp3 = file_path.lower().endswith(".mp3")
    if is_mp3 and not force and abs(lufs - target_lufs) <= TOLERANCE_LU and before["input_tp"] <= 0.0:
        return True, f"already {lufs:.1f} LUFS"

    out_path = os.path.splitext(file_path)[0] + ".mp3"
    tmp_fd, tmp_path = tempfile.mkstemp(suffix=".mp3", dir=os.path.dirname(file_path))
    os.close(tmp_fd)
    # Linear (one fixed gain) only happens if the target range covers the file's own range
    lra = max(11.0, min(50.0, before["input_lra"] + 1))
    loudnorm = (
        f"loudnorm=I={target_lufs}:TP={TRUE_PEAK}:LRA={lra}"
        f":measured_I={before['input_i']}:measured_TP={before['input_tp']}"
        f":measured_LRA={before['input_lra']}:measured_thresh={before['input_thresh']}"
        f":offset={before['target_offset']}:linear=true"
    )
    try:
        result = subprocess.run(
            [_ffmpeg(), "-y", "-hide_banner", "-i", file_path, "-vn", "-af", loudnorm,
             "-ar", "48000",                 # loudnorm works at 192 kHz; Discord plays 48 kHz
             "-c:a", "libmp3lame", "-q:a", "2",
             tmp_path],
            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, creationflags=_NO_WINDOW,
        )
        if result.returncode != 0:
            err = result.stderr.decode(errors="replace").strip().splitlines()
            return False, "ffmpeg error: " + (" | ".join(err[-3:]) if err else "unknown error")

        after = measure(tmp_path)["input_i"]
        if abs(after - target_lufs) > TOLERANCE_LU:
            # Very peaky files: loudnorm holds back the gain so peaks stay under
            # TRUE_PEAK, leaving them quieter than the rest (tay_tay ended at
            # -16.2). Apply the full gain and let a limiter catch the peaks;
            # limiting costs a little loudness, so correct once more.
            gain = target_lufs - lufs
            best_tmp = tmp_path + ".best.mp3"
            best_after = after
            os.replace(tmp_path, best_tmp)
            for _ in range(3):
                ok, err = _gain_and_limit(file_path, tmp_path, gain)
                if not ok:
                    break
                attempt = measure(tmp_path)["input_i"]
                if abs(attempt - target_lufs) < abs(best_after - target_lufs):
                    best_after = attempt
                    os.replace(tmp_path, best_tmp)
                if abs(best_after - target_lufs) <= TOLERANCE_LU:
                    break
                gain += target_lufs - attempt
            os.replace(best_tmp, tmp_path)   # keep whichever attempt came closest
            after = best_after
        os.replace(tmp_path, out_path)
        if out_path != file_path:
            os.remove(file_path)
        return True, f"{lufs:.1f} -> {after:.1f} LUFS"
    except Exception as exc:
        return False, str(exc)
    finally:
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass


def _gain_and_limit(src: str, dst: str, gain_db: float) -> tuple[bool, str]:
    """Write src to dst louder by gain_db, peaks limited to TRUE_PEAK."""
    limit = 10 ** (TRUE_PEAK / 20)
    result = subprocess.run(
        [_ffmpeg(), "-y", "-hide_banner", "-i", src, "-vn",
         "-af", f"volume={gain_db:.2f}dB,aresample=192000,"
                f"alimiter=limit={limit:.3f}:attack=1:release=50:level=disabled,aresample=48000",
         "-c:a", "libmp3lame", "-q:a", "2", dst],
        stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, creationflags=_NO_WINDOW,
    )
    if result.returncode != 0:
        err = result.stderr.decode(errors="replace").strip().splitlines()
        return False, "ffmpeg error: " + (" | ".join(err[-3:]) if err else "unknown error")
    return True, ""


# ── Folder check with cache ───────────────────────────────────────────────────

def _load_cache() -> dict:
    try:
        with open(CACHE_PATH, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def _save_cache(cache: dict):
    try:
        with open(CACHE_PATH, "w", encoding="utf-8") as f:
            json.dump(cache, f, indent=1, ensure_ascii=False)
    except Exception:
        pass


def _stamp(path: str) -> list:
    st = os.stat(path)
    return [st.st_size, int(st.st_mtime)]


def ensure_normalized(sounds_dir: str = SOUNDS_DIR, target_lufs: float = TARGET_LUFS,
                      recheck: bool = False, progress=None) -> list[tuple[str, bool, str]]:
    """
    Normalize every audio file in sounds_dir that isn't known to be at the
    target already. Returns [(filename, success, message)] for each file that
    was checked. Files unchanged since the last check are skipped unless
    recheck; a re-checked file already on target is still not re-encoded.
    """
    cache = _load_cache()
    key_target = str(target_lufs)
    results = []
    files = sorted(f for f in os.listdir(sounds_dir) if os.path.splitext(f)[1].lower() in SUPPORTED_EXTS)
    for i, filename in enumerate(files, 1):
        path = os.path.join(sounds_dir, filename)
        entry = cache.get(filename)
        if not recheck and entry and entry.get("stamp") == _stamp(path) and entry.get("target") == key_target:
            continue
        if progress:
            progress(i, len(files), filename)
        ok, msg = normalize_file(path, target_lufs)
        results.append((filename, ok, msg))
        mp3_name = os.path.splitext(filename)[0] + ".mp3"
        mp3_path = os.path.join(sounds_dir, mp3_name)
        if ok and os.path.isfile(mp3_path):
            cache.pop(filename, None)
            cache[mp3_name] = {"stamp": _stamp(mp3_path), "target": key_target, "result": msg}
    # forget files that no longer exist
    cache = {k: v for k, v in cache.items() if os.path.isfile(os.path.join(sounds_dir, k))}
    _save_cache(cache)
    return results


def main():
    parser = argparse.ArgumentParser(description="Normalize all sounds to a target loudness.")
    parser.add_argument("--lufs", type=float, default=TARGET_LUFS, help="Target loudness in LUFS (default: -14)")
    parser.add_argument("--recheck", action="store_true", help="Re-measure every file, ignoring the cache")
    parser.add_argument("--report", action="store_true", help="Only measure and list loudness, change nothing")
    args = parser.parse_args()

    if not os.path.isdir(SOUNDS_DIR):
        print(f"[ERROR] sounds/ directory not found at: {SOUNDS_DIR}")
        sys.exit(1)

    if args.report:
        rows = []
        for f in sorted(os.listdir(SOUNDS_DIR)):
            if os.path.splitext(f)[1].lower() in SUPPORTED_EXTS:
                try:
                    rows.append((measure(os.path.join(SOUNDS_DIR, f))["input_i"], f))
                except Exception as exc:
                    print(f"FAIL  {f}: {exc}")
        for lufs, f in sorted(rows):
            print(f"{lufs:7.1f} LUFS  {f}")
        vals = [r[0] for r in rows]
        if vals:
            print(f"{len(vals)} files, {min(vals):.1f} to {max(vals):.1f} LUFS (spread {max(vals) - min(vals):.1f} dB)")
        return

    print(f"Target loudness : {args.lufs} LUFS")
    results = ensure_normalized(SOUNDS_DIR, args.lufs, recheck=args.recheck,
                                progress=lambda i, n, f: print(f"[{i:>2}/{n}] checking {f}", flush=True))
    ok_count = sum(1 for _, ok, _ in results if ok)
    err = [(f, m) for f, ok, m in results if not ok]
    for f, ok, m in results:
        print(f"{'OK  ' if ok else 'FAIL'}  {f}: {m}")
    print("-" * 50)
    print(f"Done: {ok_count} OK, {len(err)} failed, {len(results)} checked.")
    if err:
        sys.exit(1)


if __name__ == "__main__":
    main()
