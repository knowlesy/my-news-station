"""
TTS engine dispatch, engine-aware voices, the preview CLI and a real Phonon run.

Only `test_real_phonon_*` loads a model; it skips when `ptts`, ffmpeg or the
model files are unavailable (it never downloads: it runs with HF_HUB_OFFLINE).
"""
import asyncio
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import scraper  # noqa: E402
import tts  # noqa: E402

FFMPEG = shutil.which("ffmpeg")


@pytest.fixture(autouse=True)
def clean_engine_state(monkeypatch):
    monkeypatch.delenv("TTS_ENGINE", raising=False)
    monkeypatch.delenv("VOICE_SHORT", raising=False)
    monkeypatch.delenv("VOICE_LONG", raising=False)
    monkeypatch.setattr(scraper, "CONFIG", {})


# ── engine dispatch with fake engines ─────────────────────────────

def test_default_engine_is_phonon_and_default_voice_is_freya():
    assert tts.DEFAULT_ENGINE == "phonon"
    assert tts.configured_engine() == "phonon"
    assert scraper.resolve_engine() == "phonon"
    for track in ("radio", "podcast", "bulletin", "ingest"):
        assert scraper.resolve_voice(track) == "Freya"


def test_generate_tts_dispatches_on_the_configured_engine(tmp_path, monkeypatch):
    calls = []

    def fake_phonon(text, out, voice):
        calls.append(("phonon", voice))
        out.write_bytes(b"mp3")

    class FakeCommunicate:
        def __init__(self, text, voice):
            calls.append(("edge", voice))

        async def save(self, path):
            Path(path).write_bytes(b"mp3")

    monkeypatch.setattr(tts, "_phonon_to_mp3", fake_phonon)
    monkeypatch.setattr(tts.edge_tts, "Communicate", FakeCommunicate)

    monkeypatch.setattr(scraper, "CONFIG", {"tts_engine": "phonon"})
    asyncio.run(tts.generate_tts("Hello.", tmp_path / "a.mp3", "Maeve"))
    monkeypatch.setattr(scraper, "CONFIG", {"tts_engine": "edge"})
    asyncio.run(tts.generate_tts("Hello.", tmp_path / "b.mp3", "en-GB-RyanNeural"))
    # An explicit engine wins over the configured one.
    asyncio.run(tts.generate_tts("Hello.", tmp_path / "c.mp3", "Hugh", engine="phonon"))

    assert calls == [("phonon", "Maeve"), ("edge", "en-GB-RyanNeural"), ("phonon", "Hugh")]
    assert all((tmp_path / n).exists() for n in ("a.mp3", "b.mp3", "c.mp3"))


def test_generate_tts_wrong_engine_voice_still_produces_audio(tmp_path, monkeypatch):
    seen = []

    def fake_phonon(text, out, voice):
        seen.append(voice)
        out.write_bytes(b"mp3")

    monkeypatch.setattr(tts, "_phonon_to_mp3", fake_phonon)
    # An Edge name stored before the engine switch.
    asyncio.run(tts.generate_tts("Hello.", tmp_path / "a.mp3", "en-GB-SoniaNeural"))
    assert seen == ["Freya"]


def test_empty_text_is_skipped_for_every_engine(tmp_path):
    asyncio.run(tts.generate_tts("   ", tmp_path / "x.mp3", "Freya"))
    assert not (tmp_path / "x.mp3").exists()


def test_failed_phonon_clip_retries_then_raises_and_leaves_no_file(tmp_path, monkeypatch):
    attempts = []

    def failing(text, out, voice):
        attempts.append(1)
        out.write_bytes(b"partial")
        raise RuntimeError("boom")

    monkeypatch.setattr(tts, "_phonon_to_mp3", failing)
    with pytest.raises(RuntimeError, match="after 3 attempts"):
        asyncio.run(tts.generate_tts("Hello.", tmp_path / "a.mp3", "Freya"))
    assert len(attempts) == 3 and not (tmp_path / "a.mp3").exists()


# ── voices follow the engine ──────────────────────────────────────

def test_phonon_voice_list_matches_the_ui_and_the_catalog_names():
    assert tts.PHONON_VOICES[0] == "Freya"
    assert len(set(tts.PHONON_VOICES)) == 13
    assert "Elodie-Rose" in tts.PHONON_VOICES
    html = (Path(__file__).resolve().parents[2] / "frontend" / "js" / "voices.js").read_text()
    for name in tts.PHONON_VOICES:
        assert f"'{name}'" in html or f'"{name}"' in html, name


@pytest.mark.parametrize("engine,voice,ok", [
    ("phonon", "Freya", True), ("phonon", "freya", True), ("phonon", "Elodie-Rose", True),
    ("phonon", "elodie-rose", True), ("phonon", "en-GB-SoniaNeural", False), ("phonon", "Zoey", False),
    ("phonon", "", False), ("phonon", None, False),
    ("edge", "en-GB-SoniaNeural", True), ("edge", "en-US-AvaMultilingualNeural", True),
    ("edge", "zh-CN-liaoning-XiaobeiNeural", True), ("edge", "Freya", False), ("edge", "-x", False),
])
def test_canonical_voice_validity(engine, voice, ok):
    assert (tts.canonical_voice(engine, voice) is not None) is ok


def test_phonon_voice_is_canonicalised(monkeypatch):
    monkeypatch.setattr(scraper, "CONFIG", {"voice_short": "elodie-rose"})
    assert scraper.resolve_voice("radio") == "Elodie-Rose"


def test_edge_name_with_phonon_engine_falls_back_with_a_warning(monkeypatch, caplog):
    monkeypatch.setattr(scraper, "CONFIG", {"voice_short": "en-GB-SoniaNeural", "voice_long": "Toby"})
    with caplog.at_level("WARNING", logger="news-station"):
        assert scraper.resolve_voice("radio") == "Freya"
    assert "not a phonon voice" in caplog.text
    assert scraper.resolve_voice("podcast") == "Toby"


def test_phonon_name_with_edge_engine_falls_back_to_the_edge_default(monkeypatch, caplog):
    monkeypatch.setattr(scraper, "CONFIG", {"tts_engine": "edge", "voice_short": "Freya"})
    with caplog.at_level("WARNING", logger="news-station"):
        assert scraper.resolve_voice("radio") == "en-GB-SoniaNeural"
        assert scraper.resolve_voice("podcast") == "en-US-GuyNeural"
        assert scraper.resolve_voice("bulletin") == "en-GB-RyanNeural"
    assert "not a edge voice" in caplog.text


def test_voice_env_override_still_works_and_is_checked(monkeypatch):
    monkeypatch.setenv("VOICE_SHORT", "Maeve")
    monkeypatch.setenv("VOICE_LONG", "en-US-GuyNeural")   # wrong engine -> default
    assert scraper.resolve_voice("radio") == "Maeve"
    assert scraper.resolve_voice("podcast") == "Freya"
    monkeypatch.setattr(scraper, "CONFIG", {"tts_engine": "edge"})
    assert scraper.resolve_voice("podcast") == "en-US-GuyNeural"


def test_unknown_engine_setting_falls_back_to_phonon(monkeypatch, caplog):
    monkeypatch.setattr(scraper, "CONFIG", {"tts_engine": "festival"})
    with caplog.at_level("WARNING", logger="news-station"):
        assert scraper.resolve_engine() == "phonon"
    assert "festival" in caplog.text


def test_contract_default_for_tts_engine():
    assert scraper.CONFIG_DEFAULTS["tts_engine"] == "phonon"


# ── preview CLI ───────────────────────────────────────────────────

def test_preview_cli_passes_engine_voice_text_and_out(tmp_path, monkeypatch):
    got = {}

    async def fake_generate(text, out, voice, engine=None):
        got.update(text=text, out=out, voice=voice, engine=engine)
        out.write_bytes(b"x")

    monkeypatch.setattr(tts, "generate_tts", fake_generate)
    out = tmp_path / "p.mp3"
    assert tts._main(["preview", "--voice", "Freya", "--text", "Hi", "--out", str(out), "--engine", "phonon"]) == 0
    assert got == {"text": "Hi", "out": out, "voice": "Freya", "engine": "phonon"}
    assert tts._main(["preview", "--voice", "en-GB-RyanNeural", "--text", "Hi", "--out", str(out), "--engine", "edge"]) == 0
    assert got["engine"] == "edge"


def test_preview_cli_engine_defaults_to_the_configured_engine(tmp_path, monkeypatch):
    got = {}

    async def fake_generate(text, out, voice, engine=None):
        got["engine"] = engine
        out.write_bytes(b"x")

    monkeypatch.setattr(tts, "generate_tts", fake_generate)
    tts._main(["preview", "--voice", "Freya", "--text", "Hi", "--out", str(tmp_path / "p.mp3")])
    assert got["engine"] is None   # generate_tts then uses configured_engine()
    monkeypatch.setattr(tts, "_engine_resolver", None)   # as in the CLI process
    assert tts.configured_engine() == "phonon"
    monkeypatch.setenv("TTS_ENGINE", "edge")
    assert tts.configured_engine() == "edge"


def test_preview_cli_rejects_an_unknown_engine(tmp_path, capsys):
    with pytest.raises(SystemExit):
        tts._main(["preview", "--voice", "x", "--text", "Hi", "--out", str(tmp_path / "p.mp3"), "--engine", "nope"])


# ── one real Phonon synthesis ─────────────────────────────────────

def _phonon_ready():
    pytest.importorskip("ptts")
    if FFMPEG is None:
        pytest.skip("ffmpeg not installed")


def test_real_phonon_synthesis_of_a_short_sentence(tmp_path, monkeypatch):
    _phonon_ready()
    monkeypatch.setenv("HF_HUB_OFFLINE", "1")   # never download in a unit test
    out = tmp_path / "clip.mp3"
    try:
        asyncio.run(tts.generate_tts("Good morning. Here is the news.", out, "Freya", engine="phonon"))
    except RuntimeError as exc:
        if "Hugging Face" in str(exc.__cause__) or "offline" in str(exc.__cause__).lower() or "not found" in str(exc.__cause__).lower():
            pytest.skip(f"Phonon model files not cached: {exc.__cause__}")
        raise
    assert out.exists() and out.stat().st_size > 2000
    probe = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "stream=sample_rate,channels,codec_name:format=duration",
         "-of", "json", str(out)], capture_output=True, check=True, text=True)
    info = json.loads(probe.stdout)
    assert info["streams"][0]["codec_name"] == "mp3"
    assert info["streams"][0]["sample_rate"] == "24000" and info["streams"][0]["channels"] == 1
    assert 1.0 < float(info["format"]["duration"]) < 10.0
    assert not list(tmp_path.glob("*.wav")), "temporary WAV is cleaned up"
