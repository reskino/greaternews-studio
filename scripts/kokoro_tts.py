"""Kokoro "Heart": the PC's own offline voice, the backup when Groq's voice fails (owner's pick, Dec 24).

Kokoro-82M (Apache-2.0, commercial use allowed) runs on this PC with no internet and no daily
allowance. Its Python sandbox (tools/tts-venv) and model files (models/kokoro) are local and kept
out of git.

This file has two halves:
- kokoro_wav(text, voice) runs in the normal Python (the voice helper, Deep Dives). It starts the
  sandbox's Python in isolated mode (-I) on this same file and returns the WAV bytes.
- main() runs inside the sandbox: text on stdin -> a 16-bit, 24 kHz mono WAV file.
"""
import argparse
import os
import re
import subprocess
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
VENV_PY = os.path.join(ROOT, "tools", "tts-venv", "Scripts", "python.exe")
MODEL_DIR = os.path.join(ROOT, "models", "kokoro")
DEFAULT_VOICE = "af_heart"   # American woman, warm and clear: the owner's pick from the Dec 24 samples
VOICE_RE = re.compile(r"[a-z]{2}_[a-z]+")   # af_heart, bm_george ... (first letter: a = American, b = British)
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)   # no console flash from the windowless helper


def available():
    return os.path.exists(VENV_PY) and os.path.exists(os.path.join(MODEL_DIR, "kokoro-v1.0.onnx"))


def kokoro_wav(text, voice=DEFAULT_VOICE, speed=1.0, timeout=600):
    """Narration -> WAV bytes from the offline voice. Raises RuntimeError when it can't."""
    if not available():
        raise RuntimeError("Kokoro is not installed (tools/tts-venv, models/kokoro)")
    voice = voice if VOICE_RE.fullmatch(voice or "") else DEFAULT_VOICE
    with tempfile.TemporaryDirectory() as tmp:
        out = os.path.join(tmp, "voice.wav")
        try:
            proc = subprocess.run(
                [VENV_PY, "-I", os.path.abspath(__file__), "--voice", voice, "--speed", str(speed),
                 "--models", MODEL_DIR, "--out", out],
                input=text.encode("utf-8"), capture_output=True, timeout=timeout, creationflags=NO_WINDOW)
        except subprocess.TimeoutExpired:
            raise RuntimeError(f"Kokoro took longer than {timeout}s") from None
        if proc.returncode != 0 or not os.path.exists(out) or os.path.getsize(out) < 1000:
            raise RuntimeError("Kokoro failed: " + proc.stderr.decode("utf-8", "replace").strip()[-240:])
        with open(out, "rb") as handle:
            return handle.read()


def main():
    parser = argparse.ArgumentParser(description="Kokoro text-to-speech: text on stdin -> WAV file")
    parser.add_argument("--voice", default=DEFAULT_VOICE)
    parser.add_argument("--speed", type=float, default=1.0)
    parser.add_argument("--models", default=MODEL_DIR)
    parser.add_argument("--out", required=True)
    args = parser.parse_args()
    text = sys.stdin.buffer.read().decode("utf-8").strip()
    if not text:
        sys.exit("no text on stdin")
    import soundfile                 # these two exist only inside the sandbox
    from kokoro_onnx import Kokoro
    engine = Kokoro(os.path.join(args.models, "kokoro-v1.0.onnx"), os.path.join(args.models, "voices-v1.0.bin"))
    lang = "en-gb" if args.voice.startswith("b") else "en-us"
    audio, rate = engine.create(text, voice=args.voice, speed=args.speed, lang=lang)
    soundfile.write(args.out, audio, rate, subtype="PCM_16")


if __name__ == "__main__":
    main()
