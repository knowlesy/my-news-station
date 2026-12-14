"""
Speech generation for the station — the ONE place that talks to a TTS engine.

Every audio track goes through `generate_tts()`: the single-file Flash Briefing
and Full Podcast, each section clip of the News Bulletin and the Labs ingest,
and the Settings voice preview (via the CLI at the bottom of this file).
`generate_tts()` dispatches on the configured engine:

  * `phonon` (default) — Gradium Phonon 31M, run locally through the `ptts`
    package with full-precision (f32) weights. Offline once the model files are
    in the Hugging Face cache (the image bakes them in). Output is a 24 kHz mono
    WAV, encoded here to the MP3 clip format the rest of the pipeline expects.
  * `edge` — Microsoft Edge online neural voices through `edge-tts`. Needs
    internet and no key. Kept as an option.

Voices belong to an engine: Phonon voice names are single words (`Freya`),
Edge voice names look like `en-GB-SoniaNeural`. A configured voice that is not
valid for the active engine falls back to that engine's default, so an install
that stored an Edge name keeps producing audio after switching to Phonon.

Sectioned tracks (`render_sections`) are voiced one section per call, so a
failed TTS call retries one section rather than the whole track. The clips are
kept as they are (small files the On Air page can play one at a time), and
joined ONCE into `full.mp3`: every clip is decoded to PCM, exact sample counts
of silence go between them, and the result is encoded a single time. Section
start times are computed from those sample counts, so they match positions in
`full.mp3` without MP3 encoder padding drift.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import re
import shutil
import subprocess
import tempfile
import threading
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

import edge_tts

log = logging.getLogger("news-station")

# ── Engines and voices ───────────────────────────────────────────
ENGINE_PHONON = "phonon"
ENGINE_EDGE = "edge"
ENGINES = (ENGINE_PHONON, ENGINE_EDGE)
DEFAULT_ENGINE = ENGINE_PHONON

# Phonon 31M English, full precision. Model and voices are Apache 2.0 (see
# THIRD_PARTY_NOTICES.md).
PHONON_MODEL = "hf://gradium/phonon-31m-en"
PHONON_LANG = "en"
PHONON_QUANT = "f32"
PHONON_TEMPERATURE = 0.3
PHONON_DEFAULT_VOICE = "Freya"
# British voices from gradium/phonon-voices (voices.jsonl, locale en-gb).
PHONON_VOICES = (
    "Freya", "Maeve", "Pippa", "Imogen", "Lottie", "Bryony", "Elodie-Rose",
    "Alfie", "Hugh", "Edwin", "Spencer", "Toby", "Teddy",
)

# Per-engine, per-track default voice. Phonon uses one voice for every track.
DEFAULT_VOICES = {
    ENGINE_PHONON: {t: PHONON_DEFAULT_VOICE for t in ("radio", "podcast", "bulletin", "ingest")},
    ENGINE_EDGE: {
        "radio":    "en-GB-SoniaNeural",   # Flash briefing — crisp British female
        "podcast":  "en-US-GuyNeural",     # Long podcast — warm American male
        "bulletin": "en-GB-RyanNeural",    # News bulletin
        "ingest":   "en-GB-SoniaNeural",   # Labs ingest (explainer)
    },
}

_EDGE_VOICE_RE = re.compile(r"^[a-z]{2,3}-[A-Z]{2}(-[A-Za-z]+)?-[A-Za-z0-9]+Neural$")


def _fold(name: str) -> str:
    """Case- and accent-insensitive key for matching voice names."""
    decomposed = unicodedata.normalize("NFKD", name)
    return "".join(c for c in decomposed if not unicodedata.combining(c)).casefold()


_PHONON_BY_KEY = {_fold(v): v for v in PHONON_VOICES}


def normalise_engine(value) -> str | None:
    """`phonon` or `edge` for a configured value, else None."""
    if isinstance(value, str) and value.strip().lower() in ENGINES:
        return value.strip().lower()
    return None


def canonical_voice(engine: str, voice) -> str | None:
    """The voice's canonical spelling if it is valid for `engine`, else None."""
    if not isinstance(voice, str) or not voice.strip():
        return None
    voice = voice.strip()
    if engine == ENGINE_PHONON:
        return _PHONON_BY_KEY.get(_fold(voice))
    if engine == ENGINE_EDGE:
        return voice if _EDGE_VOICE_RE.match(voice) else None
    return None


def default_voice(engine: str, track: str) -> str:
    return DEFAULT_VOICES[engine].get(track) or next(iter(DEFAULT_VOICES[engine].values()))


# The scraper registers a function returning the configured engine, so callers
# of generate_tts() do not have to pass one.
_engine_resolver: Callable[[], str] | None = None


def set_engine_resolver(fn: Callable[[], str] | None) -> None:
    global _engine_resolver
    _engine_resolver = fn


def configured_engine() -> str:
    """Engine from the registered resolver, else $TTS_ENGINE, else the default."""
    if _engine_resolver is not None:
        engine = normalise_engine(_engine_resolver())
        if engine:
            return engine
    return normalise_engine(os.environ.get("TTS_ENGINE")) or DEFAULT_ENGINE

# PCM format the clips are decoded to before joining. 24 kHz mono is what the
# edge-tts voices produce, so decoding does not resample.
PCM_RATE = 24_000
PCM_CHANNELS = 1
PCM_BYTES_PER_SAMPLE = 2  # s16le
SECTION_GAP_SECONDS = 0.7
FULL_MP3_BITRATE = "64k"
TTS_ATTEMPTS = 3


# ═══════════════════════════════════════════════════════════════════
# THE single TTS function
# ═══════════════════════════════════════════════════════════════════

# Clip bitrate: speech at 24 kHz mono; matches the joined full.mp3.
CLIP_MP3_BITRATE = "64k"

_phonon_model = None
_phonon_lock = threading.Lock()   # guards loading and serialises synthesis


def _load_phonon():
    """The ptts model, loaded once per process."""
    global _phonon_model
    if _phonon_model is None:
        import ptts  # heavy native module: only imported when Phonon is used

        log.info("Loading Phonon model %s (%s)…", PHONON_MODEL, PHONON_QUANT)
        # device=None lets ptts pick (CPU in the image, Metal on a Mac);
        # PHONON_DEVICE=cpu pins it, e.g. to measure the CPU path on a Mac.
        _phonon_model = ptts.TTS(PHONON_MODEL, lang=PHONON_LANG, quant=PHONON_QUANT,
                                 temperature=PHONON_TEMPERATURE,
                                 device=os.environ.get("PHONON_DEVICE") or None)
    return _phonon_model


def _wav_to_mp3(wav_path: Path, mp3_path: Path) -> None:
    subprocess.run(
        [
            "ffmpeg", "-v", "error", "-nostdin", "-y", "-i", str(wav_path),
            "-ac", str(PCM_CHANNELS), "-ar", str(PCM_RATE),
            "-codec:a", "libmp3lame", "-b:a", CLIP_MP3_BITRATE, "-f", "mp3", str(mp3_path),
        ],
        capture_output=True,
        check=True,
    )


def _phonon_to_mp3(text: str, output_path: Path, voice: str) -> None:
    """Blocking: synthesise with Phonon to a WAV, then encode it as the MP3 clip."""
    if not ffmpeg_available():
        raise RuntimeError("ffmpeg is required to encode Phonon audio but was not found on PATH")
    fd, wav_name = tempfile.mkstemp(suffix=".wav", dir=output_path.parent)
    os.close(fd)
    wav_path = Path(wav_name)
    try:
        with _phonon_lock:
            _load_phonon().save(str(wav_path), text, voice=voice)
        _wav_to_mp3(wav_path, output_path)
    finally:
        wav_path.unlink(missing_ok=True)


async def _synthesise(engine: str, text: str, output_path: Path, voice: str) -> None:
    if engine == ENGINE_PHONON:
        await asyncio.to_thread(_phonon_to_mp3, text, output_path, voice)
    else:
        await edge_tts.Communicate(text, voice).save(str(output_path))


async def generate_tts(text: str, output_path: Path, voice: str, engine: str | None = None) -> None:
    """
    Convert plain text to an MP3 file with the configured engine (Phonon by
    default, Edge TTS as an option). `engine` overrides the configured one.
    """
    if not text.strip():
        log.warning("Skipping TTS — empty text for %s", output_path.name)
        return

    engine = normalise_engine(engine) or configured_engine()
    checked = canonical_voice(engine, voice)
    if checked is None:
        fallback = default_voice(engine, "radio")
        log.warning("Voice %r is not a %s voice — using %s", voice, engine, fallback)
        checked = fallback
    voice = checked

    log.info("Generating TTS → %s  (engine: %s, voice: %s, chars: %d)",
             output_path.name, engine, voice, len(text))
    # Edge streams from a network service and occasionally drops mid-way on
    # long scripts, and Phonon can hit a transient local error — retry rather
    # than losing the whole track. Edge backs off; Phonon is local so it does not.
    last_exc: Exception | None = None
    for attempt in range(1, TTS_ATTEMPTS + 1):
        try:
            await _synthesise(engine, text, output_path, voice)
            log.info("Audio saved → %s", output_path)
            return
        except Exception as exc:
            last_exc = exc
            output_path.unlink(missing_ok=True)  # remove any partial file
            log.warning("TTS attempt %d/%d failed for %s: %s",
                        attempt, TTS_ATTEMPTS, output_path.name, exc)
            if attempt < TTS_ATTEMPTS and engine == ENGINE_EDGE:
                await asyncio.sleep(5 * attempt)
    raise RuntimeError(f"TTS failed after {TTS_ATTEMPTS} attempts for {output_path.name}") from last_exc


def prefetch_phonon() -> None:
    """Download the model and every listed voice into the Hugging Face cache (image build)."""
    model = _load_phonon()
    for name in PHONON_VOICES:
        model.synth("Ready.", voice=name)
        log.info("Cached Phonon voice %s", name)


# ═══════════════════════════════════════════════════════════════════
# SECTIONED AUDIO
# ═══════════════════════════════════════════════════════════════════

@dataclass
class Section:
    """One spoken section. `text` is exactly what is read aloud."""
    headline: str
    text: str
    outlets: list[str]
    urls: list[str]


def ffmpeg_available() -> bool:
    return shutil.which("ffmpeg") is not None


def decode_to_pcm(mp3_path: Path) -> bytes:
    """Decode an audio file to raw s16le mono PCM at PCM_RATE."""
    result = subprocess.run(
        [
            "ffmpeg", "-v", "error", "-nostdin", "-i", str(mp3_path),
            "-f", "s16le", "-acodec", "pcm_s16le",
            "-ac", str(PCM_CHANNELS), "-ar", str(PCM_RATE), "-",
        ],
        capture_output=True,
        check=True,
    )
    return result.stdout


def encode_pcm_to_mp3(pcm_path: Path, out_path: Path) -> None:
    subprocess.run(
        [
            "ffmpeg", "-v", "error", "-nostdin", "-y",
            "-f", "s16le", "-ar", str(PCM_RATE), "-ac", str(PCM_CHANNELS), "-i", str(pcm_path),
            "-codec:a", "libmp3lame", "-b:a", FULL_MP3_BITRATE, str(out_path),
        ],
        capture_output=True,
        check=True,
    )


def samples_to_seconds(n_samples: int) -> float:
    return n_samples / PCM_RATE


def plan_timeline(sample_counts: list[int], gap_seconds: float = SECTION_GAP_SECONDS) -> tuple[list[tuple[float, float]], float]:
    """
    (start, duration) per section and the total duration, in seconds, for clips
    of the given sample counts joined with `gap_seconds` of silence between them.
    Works in whole samples so the numbers match the joined PCM exactly.
    """
    gap = int(round(gap_seconds * PCM_RATE))
    timeline = []
    cursor = 0
    for i, n in enumerate(sample_counts):
        if i > 0:
            cursor += gap
        timeline.append((round(samples_to_seconds(cursor), 3), round(samples_to_seconds(n), 3)))
        cursor += n
    return timeline, round(samples_to_seconds(cursor), 3)


def join_clips(clip_paths: list[Path], out_path: Path, gap_seconds: float = SECTION_GAP_SECONDS) -> list[int]:
    """
    Decode each clip, join with exact silence, encode once into `out_path`.
    Returns the sample count of each clip.
    """
    gap_bytes = b"\x00" * (int(round(gap_seconds * PCM_RATE)) * PCM_BYTES_PER_SAMPLE * PCM_CHANNELS)
    counts: list[int] = []
    with tempfile.NamedTemporaryFile(suffix=".pcm", dir=out_path.parent, delete=False) as tmp:
        pcm_path = Path(tmp.name)
        try:
            for i, clip in enumerate(clip_paths):
                pcm = decode_to_pcm(clip)
                counts.append(len(pcm) // (PCM_BYTES_PER_SAMPLE * PCM_CHANNELS))
                if i > 0:
                    tmp.write(gap_bytes)
                tmp.write(pcm)
            tmp.flush()
            encode_pcm_to_mp3(pcm_path, out_path)
        finally:
            tmp.close()
            pcm_path.unlink(missing_ok=True)
    return counts


async def render_sections(sections: list[Section], out_dir: Path, voice: str) -> dict:
    """
    Voice each section into `out_dir/NN.mp3`, join them into `out_dir/full.mp3`.

    Returns {"duration": total_seconds, "sections": [sidecar section dicts]}.
    Raises if any section fails after its retries, or if ffmpeg is missing —
    a partial bulletin is worse than a clear failure in the run log.
    """
    if not sections:
        raise ValueError("No sections to render")
    if not ffmpeg_available():
        raise RuntimeError("ffmpeg is required to join sectioned audio but was not found on PATH")

    out_dir.mkdir(parents=True, exist_ok=True)
    width = max(2, len(str(len(sections))))
    clip_paths: list[Path] = []
    for i, section in enumerate(sections, 1):
        clip = out_dir / f"{i:0{width}d}.mp3"
        await generate_tts(section.text, clip, voice)
        if not clip.exists():
            raise RuntimeError(f"Section {i} produced no audio ({section.headline!r})")
        clip_paths.append(clip)

    counts = join_clips(clip_paths, out_dir / "full.mp3")
    timeline, total = plan_timeline(counts)
    log.info("Joined %d sections → %s (%.1f s)", len(sections), out_dir / "full.mp3", total)

    return {
        "duration": total,
        "sections": [
            {
                "file": clip.name,
                "start": start,
                "duration": duration,
                "headline": section.headline,
                "text": section.text,
                "outlets": list(section.outlets),
                "urls": list(section.urls),
            }
            for clip, section, (start, duration) in zip(clip_paths, sections, timeline)
        ],
    }


# ═══════════════════════════════════════════════════════════════════
# CLI — used by the server's /api/tts/preview so previews take the same path
# ═══════════════════════════════════════════════════════════════════

def _main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Station TTS helper")
    sub = parser.add_subparsers(dest="cmd", required=True)
    prev = sub.add_parser("preview", help="Write a short voice sample")
    prev.add_argument("--voice", required=True)
    prev.add_argument("--text", required=True)
    prev.add_argument("--out", required=True)
    prev.add_argument("--engine", choices=ENGINES, default=None,
                      help="TTS engine (default: the configured engine)")
    sub.add_parser("prefetch", help="Download the Phonon model and voices into the HF cache")
    args = parser.parse_args(argv)
    if args.cmd == "preview":
        asyncio.run(generate_tts(args.text, Path(args.out), args.voice, engine=args.engine))
        return 0 if Path(args.out).exists() else 1
    if args.cmd == "prefetch":
        prefetch_phonon()
        return 0
    return 2


if __name__ == "__main__":
    raise SystemExit(_main())
