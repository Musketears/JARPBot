"""Turn a downloaded file into a loudness-normalized Opus file with two-pass EBU R128 loudnorm."""
from __future__ import annotations

import asyncio
import json
import logging
import os
from pathlib import Path

log = logging.getLogger(__name__)

TARGET_I = -16.0   # integrated loudness, LUFS
TARGET_TP = -1.5   # true peak, dBTP
TARGET_LRA = 11.0  # loudness range


async def _run(*args: str) -> tuple[int, str]:
    proc = await asyncio.create_subprocess_exec(
        *args, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE
    )
    try:
        _, err = await proc.communicate()
    except asyncio.CancelledError:
        proc.kill()
        await proc.wait()
        raise
    return proc.returncode, err.decode(errors="replace")


def _parse_measurement(stderr: str) -> dict | None:
    """loudnorm prints its JSON measurement as the last {...} block on stderr."""
    start = stderr.rfind("{")
    end = stderr.rfind("}")
    if start == -1 or end < start:
        return None
    try:
        data = json.loads(stderr[start : end + 1])
    except json.JSONDecodeError:
        return None
    needed = ("input_i", "input_tp", "input_lra", "input_thresh", "target_offset")
    if not all(k in data for k in needed):
        return None
    # Silent tracks report -inf, which loudnorm can't take back as a measured value.
    if any(str(data[k]).lstrip("-") in ("inf", "nan") for k in needed):
        return None
    return data


async def to_normalized_opus(src: Path, dst: Path, ffmpeg: str = "ffmpeg") -> bool:
    """Write ``dst`` (48 kHz stereo Opus). Returns True if loudness was normalized.

    If measuring fails, the audio is still converted, just without normalization.
    """
    base = f"loudnorm=I={TARGET_I}:TP={TARGET_TP}:LRA={TARGET_LRA}"
    code, err = await _run(
        ffmpeg, "-hide_banner", "-nostats", "-i", str(src),
        "-af", f"{base}:print_format=json", "-vn", "-f", "null", "-",
    )
    m = _parse_measurement(err) if code == 0 else None
    if m:
        af = (
            f"{base}:measured_I={m['input_i']}:measured_TP={m['input_tp']}"
            f":measured_LRA={m['input_lra']}:measured_thresh={m['input_thresh']}"
            f":offset={m['target_offset']}:linear=true"
        )
    else:
        log.warning("Loudness measurement failed for %s; converting without normalization", src.name)
        af = "anull"

    partial = dst.with_suffix(".partial.opus")
    code, err = await _run(
        ffmpeg, "-hide_banner", "-nostats", "-y", "-i", str(src),
        "-af", af, "-vn", "-ar", "48000", "-ac", "2",
        "-c:a", "libopus", "-b:a", "128k", str(partial),
    )
    if code != 0:
        partial.unlink(missing_ok=True)
        raise RuntimeError(f"ffmpeg failed to convert audio: {err.strip().splitlines()[-1:]}")
    os.replace(partial, dst)  # atomic: a half-written file is never visible as cached
    return m is not None
