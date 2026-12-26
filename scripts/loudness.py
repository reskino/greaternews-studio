"""One loudness for every finished video, so ours don't sound weak between other people's Reels.

On Dec 26 the Deep Dives measured -20 to -21 LUFS and the news Reels -17 to -18.5, some with peaks right at
the limit. level() brings a video to TARGET and keeps its peaks under CEILING. The picture is copied as it is,
and when anything goes wrong the file is left alone.

    python scripts/loudness.py video.mp4 [more.mp4]      measure only
"""
import os
import re
import subprocess
import sys

TARGET = -16.0     # LUFS
CEILING = 0.80     # of full scale (-1.9 dB): room for Facebook's own re-encoding
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def _ffmpeg(args, timeout=180):
    return subprocess.run(["ffmpeg", "-hide_banner", "-nostats", "-y"] + args, capture_output=True, text=True,
                          encoding="utf-8", errors="replace", stdin=subprocess.DEVNULL, timeout=timeout,
                          creationflags=NO_WINDOW)


def measure(path):
    """Integrated loudness in LUFS, or None (no sound track, unreadable)."""
    found = re.findall(r"I:\s+(-?[\d.]+) LUFS", _ffmpeg(["-i", path, "-map", "0:a:0", "-af", "ebur128", "-f", "null", "-"]).stderr)
    return float(found[-1]) if found else None


def _seconds(path):
    out = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "default=nk=1:nw=1", path],
                         capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=60, creationflags=NO_WINDOW).stdout
    return float(out.strip() or 0)


def level(path, log=print):
    """Bring the video's sound to TARGET, in place. True when it was changed."""
    ready = path + ".level.mp4"
    try:
        before = measure(path)
        if before is None or before < -45 or abs(TARGET - before) < 0.7:   # no sound, silence, or already there
            return False
        gain = max(-12.0, min(12.0, TARGET - before))
        done = _ffmpeg(["-i", path, "-map", "0:v:0", "-map", "0:a:0", "-c:v", "copy",
                        "-af", f"volume={gain:.2f}dB,alimiter=limit={CEILING}:attack=5:release=60:level=0",
                        "-c:a", "aac", "-b:a", "192k", "-ar", "48000", "-movflags", "+faststart", ready])
        after = measure(ready) if done.returncode == 0 else None
        if after is None or abs(_seconds(ready) - _seconds(path)) > 0.3:
            raise RuntimeError((done.stderr or "").strip()[-120:] or "the levelled copy isn't the same length")
        os.replace(ready, path)
        log(f"  sound: {before:.1f} -> {after:.1f} LUFS ({os.path.basename(path)})")
        return True
    except Exception as e:
        log(f"  sound left as it was ({os.path.basename(path)}): {str(e)[:140]}")
        return False
    finally:
        if os.path.exists(ready):
            os.remove(ready)


if __name__ == "__main__":
    for video in sys.argv[1:]:
        print(f"{measure(video)} LUFS  {video}")
