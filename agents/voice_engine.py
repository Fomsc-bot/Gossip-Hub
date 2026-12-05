"""100% Free Neural Voice Engine using edge-tts with gTTS fallback & audio QA."""

from __future__ import annotations

import asyncio
import html
import re
import threading
import time
from pathlib import Path
from typing import Tuple

try:
    from gtts import gTTS
except ImportError:
    gTTS = None

try:
    import edge_tts
except ImportError:
    edge_tts = None

try:
    from mutagen.mp3 import MP3
except ImportError:
    MP3 = None

VOICE_PROFILES = {
    "en-US-AndrewMultilingualNeural": {"style": "confident_viral_narrator", "pitch": "+0Hz"},
    "en-US-AriaNeural": {"style": "expressive_breaking_news", "pitch": "+2Hz"},
    "en-US-GuyNeural": {"style": "energetic_storyteller", "pitch": "+0Hz"},
    "en-US-JennyNeural": {"style": "warm_conversational", "pitch": "+0Hz"},
    "en-US-BrianNeural": {"style": "authoritative_documentary", "pitch": "-2Hz"},
    "en-GB-RyanNeural": {"style": "sharp_tabloid_host", "pitch": "+0Hz"},
}


def clean_speech_text(text: str) -> str:
    """Prepare text so TTS speaks naturally without reading URLs, hashtags, or truncation markers."""
    if not text:
        return ""
    cleaned = html.unescape(text)
    # Remove NewsAPI truncation suffix like "[+1234 chars]"
    cleaned = re.sub(r"\[\+\d+\s*chars\]", "", cleaned, flags=re.IGNORECASE)
    # Remove URLs
    cleaned = re.sub(r"https?://\S+", "", cleaned)
    # Strip hashtag symbols so "#Shorts" isn't spoken awkwardly as "hashtag shorts"
    cleaned = re.sub(r"#([A-Za-z0-9_]+)", r"\1", cleaned)
    # Remove emojis/non-speech symbols while keeping standard punctuation
    cleaned = re.sub(r"[^\w\s.,!?;:'\"%\-$&()]", " ", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned


def measure_audio_duration(audio_path: Path) -> float:
    """Measure MP3 duration reliably via mutagen, ffprobe, or MoviePy 1.x/2.x."""
    if not audio_path.exists() or audio_path.stat().st_size == 0:
        return 0.0
    if MP3 is not None:
        try:
            info = MP3(str(audio_path)).info
            if info and info.length > 0:
                return float(info.length)
        except Exception:
            pass
    try:
        import shutil
        import subprocess

        ffprobe_bin = shutil.which("ffprobe")
        if ffprobe_bin:
            proc = subprocess.run(
                [ffprobe_bin, "-v", "error", "-show_entries", "format=duration", "-of", "default=noprint_wrappers=1:nokey=1", str(audio_path)],
                capture_output=True,
                text=True,
                timeout=10,
            )
            if proc.returncode == 0 and proc.stdout.strip():
                val = float(proc.stdout.strip())
                if val > 0:
                    return val
    except Exception:
        pass
    for mod_name in ("moviepy.editor", "moviepy"):
        try:
            mod = __import__(mod_name, fromlist=["AudioFileClip"])
            clip = mod.AudioFileClip(str(audio_path))
            dur = float(clip.duration or 0.0)
            clip.close()
            if dur > 0:
                return dur
        except Exception:
            continue
    return 0.0


def _run_coro_sync(coro) -> None:
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        asyncio.run(coro)
        return

    exc_holder: list[BaseException] = []

    def _runner():
        try:
            asyncio.run(coro)
        except BaseException as exc:
            exc_holder.append(exc)

    thread = threading.Thread(target=_runner, daemon=True)
    thread.start()
    thread.join()
    if exc_holder:
        raise exc_holder[0]


async def _edge_tts_save(text: str, voice: str, rate: str, pitch: str, out_path: Path) -> None:
    communicate = edge_tts.Communicate(text=text, voice=voice, rate=rate, pitch=pitch)
    await communicate.save(str(out_path))


def synthesize_line(
    text: str,
    out_path: Path,
    voice: str = "en-US-AndrewMultilingualNeural",
    rate: str = "+6%",
    pitch: str = "+0Hz",
) -> Tuple[bool, str, float]:
    """Synthesize a single spoken line with edge-tts, falling back to another voice or gTTS."""
    speech_text = clean_speech_text(text)
    if not speech_text:
        return False, "empty", 0.0

    out_path.parent.mkdir(parents=True, exist_ok=True)
    candidate_voices = [voice] + [v for v in VOICE_PROFILES if v != voice][:2]

    if edge_tts is not None:
        for candidate in candidate_voices:
            profile_pitch = VOICE_PROFILES.get(candidate, {}).get("pitch", pitch)
            for attempt in range(2):
                try:
                    _run_coro_sync(_edge_tts_save(speech_text, candidate, rate, profile_pitch, out_path))
                    dur = measure_audio_duration(out_path)
                    if out_path.exists() and out_path.stat().st_size > 800 and dur > 0.25:
                        return True, f"edge:{candidate}", dur
                except Exception as exc:
                    print(f"[VOICE] edge-tts ({candidate}) attempt {attempt + 1} failed: {exc}", flush=True)
                    time.sleep(0.8)

    # Free offline-resilient fallback via gTTS
    if gTTS is not None:
        for attempt in range(2):
            try:
                tts = gTTS(text=speech_text, lang="en", slow=False)
                tts.save(str(out_path))
                dur = measure_audio_duration(out_path)
                if out_path.exists() and out_path.stat().st_size > 500 and dur > 0.25:
                    return True, "gtts:en", dur
            except Exception as exc:
                print(f"[VOICE] gTTS attempt {attempt + 1} failed: {exc}", flush=True)
                time.sleep(1.0)

    return False, "failed", 0.0


def synthesize_script(
    lines: list[str],
    output_dir: Path,
    voice: str = "en-US-AndrewMultilingualNeural",
    rate: str = "+6%",
    pause_sec: float = 0.28,
) -> Tuple[list[str], list[float], str]:
    """Synthesize an entire script, returning audio paths, segment durations, and engine used."""
    output_dir.mkdir(parents=True, exist_ok=True)
    paths: list[str] = []
    durations: list[float] = []
    engines_used: list[str] = []

    for i, line in enumerate(lines):
        out_path = output_dir / f"tts_agent_{i}.mp3"
        ok, engine, dur = synthesize_line(line, out_path, voice=voice, rate=rate)
        if not ok:
            raise RuntimeError(f"Voice synthesis failed for line {i}: {line[:60]}")
        paths.append(str(out_path))
        durations.append(round(dur + pause_sec, 3))
        engines_used.append(engine)
        if i > 0:
            time.sleep(0.15)

    primary_engine = engines_used[0] if engines_used else f"edge:{voice}"
    return paths, durations, primary_engine
