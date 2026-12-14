"""
Speech generation for the station — the ONE place that talks to a TTS engine.

Every audio track goes through `generate_tts()`: the single-file Flash Briefing
and Full Podcast, each section clip of the News Bulletin and the Labs ingest,
and the Settings voice preview (via the CLI at the bottom of this file). A
future engine swap changes this module only.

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
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path

import edge_tts

log = logging.getLogger("news-station")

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

async def generate_tts(text: str, output_path: Path, voice: str) -> None:
    """
    Convert plain text to an MP3 file using Microsoft Edge TTS neural voices.
    edge-tts is free and requires no API key.
    """
    if not text.strip():
        log.warning("Skipping TTS — empty text for %s", output_path.name)
        return

    log.info("Generating TTS → %s  (voice: %s, chars: %d)", output_path.name, voice, len(text))
    # edge-tts streams from a network service and occasionally drops mid-way
    # on long scripts — retry with backoff rather than losing the whole track
    last_exc: Exception | None = None
    for attempt in range(1, TTS_ATTEMPTS + 1):
        try:
            communicate = edge_tts.Communicate(text, voice)
            await communicate.save(str(output_path))
            log.info("Audio saved → %s", output_path)
            return
        except Exception as exc:
            last_exc = exc
            output_path.unlink(missing_ok=True)  # remove any partial file
            log.warning("TTS attempt %d/%d failed for %s: %s",
                        attempt, TTS_ATTEMPTS, output_path.name, exc)
            if attempt < TTS_ATTEMPTS:
                await asyncio.sleep(5 * attempt)
    raise RuntimeError(f"TTS failed after {TTS_ATTEMPTS} attempts for {output_path.name}") from last_exc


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

def _main() -> int:
    parser = argparse.ArgumentParser(description="Station TTS helper")
    sub = parser.add_subparsers(dest="cmd", required=True)
    prev = sub.add_parser("preview", help="Write a short voice sample")
    prev.add_argument("--voice", required=True)
    prev.add_argument("--text", required=True)
    prev.add_argument("--out", required=True)
    args = parser.parse_args()
    if args.cmd == "preview":
        asyncio.run(generate_tts(args.text, Path(args.out), args.voice))
        return 0 if Path(args.out).exists() else 1
    return 2


if __name__ == "__main__":
    raise SystemExit(_main())
