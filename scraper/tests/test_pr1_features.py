"""Tests for the PR 1 features: News Bulletin, per-track scheduling, personality,
Labs ingest, deployment overrides and Dropbox publishing.

No test touches the network (an autouse fixture blocks `requests`), the LLM
(`call_llm` is mocked) or a TTS engine (`generate_tts` is faked).
"""
import asyncio
import json
import logging
import shutil
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))
import bulletin  # noqa: E402
import ingest  # noqa: E402
import scraper  # noqa: E402
import station_config  # noqa: E402
import tts  # noqa: E402

GOLDEN = Path(__file__).parent / "golden"
FFMPEG = shutil.which("ffmpeg") or ("/opt/homebrew/bin/ffmpeg" if Path("/opt/homebrew/bin/ffmpeg").exists() else None)


@pytest.fixture(autouse=True)
def forbid_network(monkeypatch):
    def blocked_request(*args, **kwargs):
        raise AssertionError("Network requests are forbidden in scraper unit tests")
    monkeypatch.setattr(scraper.requests.sessions.Session, "request", blocked_request)


@pytest.fixture
def station(tmp_path, monkeypatch):
    """A scratch DATA_DIR with a loadable config; `load(**fields)` writes config.json and loads it."""
    monkeypatch.setattr(scraper, "DATA_DIR", tmp_path)
    for name in ("STATION_CONFIG_FILE", "STATION_CONFIG_URL", "RUN_SLOT", "RUN_TRACKS",
                 "VOICE_SHORT", "VOICE_LONG", "SHORT_SOURCES", "LONG_SOURCES", "REGEN_TRACK",
                 "DROPBOX_APP_KEY", "DROPBOX_REFRESH_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("DEPLOY_CONFIG", str(tmp_path / "no-deploy-config.json"))
    for name in ("RSS_FEEDS", "MEDIUM_TAGS", "SOURCES_SHORT", "SOURCES_LONG", "TASK_LLM",
                 "OUTPUT_ENABLED", "SYSTEM_PROMPT", "CONFIG"):
        monkeypatch.setattr(scraper, name, getattr(scraper, name))
    monkeypatch.setattr(scraper, "get_dropbox_client", lambda: None)

    def load(**fields):
        base = {"rss_feeds": [{"name": "BBC News", "url": "http://x/bbc"},
                              {"name": "Sky News", "url": "http://x/sky"}]}
        base.update(fields)
        (tmp_path / "config.json").write_text(json.dumps(base))
        scraper.load_config()
        return tmp_path

    return load


def article(title, source, url, content="", published=None, fetched_at=None, **extra):
    a = {"title": title, "source": source, "url": url, "content": content, "summary": "",
         "audio_highlight": False}
    if published:
        a["published"] = published
    if fetched_at:
        a["fetched_at"] = fetched_at
    a.update(extra)
    return a


# ═══════════════════════════════════════════════════════════════════
# Story grouping and ranking
# ═══════════════════════════════════════════════════════════════════

ENERGY = "Government announces energy price cap cut for households"
ENERGY_BODY = ("The government has announced a cut to the household energy price cap, "
               "saying bills will fall from April for millions of households across the country.")
FOOTBALL = ("Local football club wins cup final on penalties",
            "Thousands of fans celebrated as the club won the regional cup final after a dramatic penalty shootout.")


def test_same_event_across_outlets_merges_and_unrelated_stays_apart():
    arts = [
        article(ENERGY, "BBC News", "u1", ENERGY_BODY),
        article("Energy price cap cut announced by government for households", "Sky News", "u2", ENERGY_BODY + " Ministers welcomed it."),
        article(FOOTBALL[0], "BBC News", "u3", FOOTBALL[1]),
    ]
    clusters = bulletin.cluster_articles(arts)
    assert len(clusters) == 2
    merged = next(c for c in clusters if len(c.articles) == 2)
    assert {a["url"] for a in merged.articles} == {"u1", "u2"}
    assert merged.outlets == ["BBC News", "Sky News"]
    alone = next(c for c in clusters if len(c.articles) == 1)
    assert alone.articles[0]["url"] == "u3"


def test_ranking_by_outlet_count_then_recency():
    c_two = bulletin.Cluster([article("a", "BBC News", "1", published="2026-12-14T06:00:00Z"),
                              article("a", "Sky News", "2", published="2026-12-14T06:00:00Z")])
    c_one_new = bulletin.Cluster([article("b", "BBC News", "3", published="2026-12-14T09:00:00Z")])
    c_one_old = bulletin.Cluster([article("c", "BBC News", "4", fetched_at="2026-12-14T05:00:00Z")])
    ranked = bulletin.rank_clusters([c_one_old, c_one_new, c_two])
    assert ranked == [c_two, c_one_new, c_one_old]


def test_pm_new_first_floats_new_stories_above_better_covered_old_ones():
    old_big = bulletin.Cluster([article("a", "BBC News", "1"), article("a", "Sky News", "2")])
    new_small = bulletin.Cluster([article("b", "BBC News", "3")])
    bulletin.mark_new_since([old_big, new_small], {"1", "2"})
    assert (old_big.is_new, new_small.is_new) == (False, True)
    assert bulletin.rank_clusters([old_big, new_small], new_first=False)[0] is old_big
    assert bulletin.rank_clusters([old_big, new_small], new_first=True)[0] is new_small


# ═══════════════════════════════════════════════════════════════════
# JSON parse + fallback, attribution
# ═══════════════════════════════════════════════════════════════════

VALID = {"intro": "Hello.", "stories": [{"headline": "Cap cut", "text": "Bills fall.",
                                          "outlets": ["BBC News"], "urls": ["u1"]}], "outro": "Bye."}


def test_parse_valid_json():
    parsed, fallback = bulletin.parse_bulletin_response(json.dumps(VALID))
    assert not fallback
    assert parsed["stories"][0]["headline"] == "Cap cut"
    assert parsed["intro"] == "Hello." and parsed["outro"] == "Bye."


def test_parse_fenced_json():
    parsed, fallback = bulletin.parse_bulletin_response("```json\n" + json.dumps(VALID) + "\n```")
    assert not fallback and len(parsed["stories"]) == 1


def test_parse_json_with_prose_around_it():
    parsed, fallback = bulletin.parse_bulletin_response("Here you go:\n" + json.dumps(VALID) + "\nHope that helps.")
    assert not fallback and parsed["stories"][0]["text"] == "Bills fall."


def test_parse_garbage_falls_back_with_warning(caplog):
    text = "Intro paragraph.\n\nFirst story. It happened today in town.\n\nSecond one without a split\n\nOutro."
    with caplog.at_level(logging.WARNING, logger="news-station"):
        parsed, fallback = bulletin.parse_bulletin_response(text)
    assert fallback
    assert "falling back" in caplog.text
    assert len(parsed["stories"]) == 2
    assert parsed["intro"] == "Intro paragraph." and parsed["outro"] == "Outro."


def test_parse_empty_garbage_gives_no_stories():
    parsed, fallback = bulletin.parse_bulletin_response("")
    assert fallback and parsed["stories"] == []


def test_attribution_drops_unknown_outlets_and_urls(caplog):
    cluster = bulletin.Cluster([article("t", "BBC News", "u1"), article("t", "Sky News", "u2")])
    b = {"intro": "", "outro": "", "stories": [{
        "headline": "h", "text": "t",
        "outlets": ["bbc news", "Made Up Times", "Sky News"],
        "urls": ["u1", "https://invented.example/x"]}]}
    with caplog.at_level(logging.WARNING, logger="news-station"):
        dropped = bulletin.enforce_attribution(b, [cluster])
    assert dropped == 2
    assert b["stories"][0]["outlets"] == ["BBC News", "Sky News"]   # canonical casing
    assert b["stories"][0]["urls"] == ["u1"]
    assert "Made Up Times" in caplog.text


def test_trim_to_length_drops_from_the_end():
    b = {"intro": "", "outro": "", "stories": [
        {"headline": "a", "text": "word " * 100, "outlets": [], "urls": []},
        {"headline": "b", "text": "word " * 100, "outlets": [], "urls": []},
        {"headline": "c", "text": "word " * 100, "outlets": [], "urls": []}]}
    assert bulletin.trim_to_length(b, 250) == 1
    assert [s["headline"] for s in b["stories"]] == ["a", "b"]


def test_word_range_and_cluster_count():
    assert bulletin.word_range(6, 15) == (900, 2250)
    assert bulletin.word_range(15, 6) == (900, 2250)
    assert bulletin.clusters_needed(2250) >= bulletin.clusters_needed(900) >= 3


# ═══════════════════════════════════════════════════════════════════
# Section timing and real joining
# ═══════════════════════════════════════════════════════════════════

def test_plan_timeline_sums_with_exact_gaps():
    counts = [24_000, 48_000, 12_000]            # 1.0 s, 2.0 s, 0.5 s at 24 kHz
    timeline, total = tts.plan_timeline(counts)
    assert timeline == [(0.0, 1.0), (1.7, 2.0), (4.4, 0.5)]
    assert total == 4.9 == round(sum(counts) / 24_000 + 2 * 0.7, 3)


def _tone(path: Path, seconds: float, freq: int) -> None:
    subprocess.run(
        [FFMPEG, "-v", "error", "-y", "-f", "lavfi", "-i", f"sine=frequency={freq}:duration={seconds}",
         "-ar", "24000", "-ac", "1", "-codec:a", "libmp3lame", "-b:a", "48k", str(path)],
        check=True, capture_output=True)


@pytest.mark.skipif(FFMPEG is None, reason="ffmpeg not installed")
def test_render_sections_real_join_durations_add_up(tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", f"{Path(FFMPEG).parent}:" + __import__("os").environ["PATH"])
    lengths = {"One.": 1.3, "Two.": 0.8, "Three.": 2.1}

    async def fake_tts(text, output_path, voice):
        _tone(output_path, lengths[text], 440)

    monkeypatch.setattr(tts, "generate_tts", fake_tts)
    sections = [tts.Section("Intro", "One.", [], []),
                tts.Section("Story", "Two.", ["BBC News"], ["u1"]),
                tts.Section("Outro", "Three.", [], [])]
    result = asyncio.run(tts.render_sections(sections, tmp_path / "out", "voice"))

    assert [s["file"] for s in result["sections"]] == ["01.mp3", "02.mp3", "03.mp3"]
    assert (tmp_path / "out" / "full.mp3").exists()
    starts = [s["start"] for s in result["sections"]]
    durs = [s["duration"] for s in result["sections"]]
    for i in range(1, 3):
        assert starts[i] == pytest.approx(starts[i - 1] + durs[i - 1] + 0.7, abs=0.002)
    assert result["duration"] == pytest.approx(starts[-1] + durs[-1], abs=0.002)
    assert result["sections"][1]["outlets"] == ["BBC News"] and result["sections"][1]["urls"] == ["u1"]

    probe = subprocess.run(
        [str(Path(FFMPEG).with_name("ffprobe")), "-v", "error", "-show_entries", "format=duration",
         "-of", "default=nw=1:nk=1", str(tmp_path / "out" / "full.mp3")],
        capture_output=True, text=True, check=True)
    assert float(probe.stdout) == pytest.approx(result["duration"], abs=0.05)
    # each clip is about as long as its tone, and the sum of clips + gaps matches the total
    assert sum(durs) + 0.7 * 2 == pytest.approx(result["duration"], abs=0.002)
    for d, expected in zip(durs, lengths.values()):
        assert d == pytest.approx(expected, abs=0.1)


# ═══════════════════════════════════════════════════════════════════
# Markdown ingest parser
# ═══════════════════════════════════════════════════════════════════

MD = """# Daily Explainer

Welcome to the **briefing**.

## Markets
Shares *rose* after the [central bank](https://example.com/cb) held rates.

## Weather
`Sunny` spells, with ~~rain~~ showers later.
- Wind from the west
"""


def test_markdown_one_section_per_h2_links_read_as_text_emphasis_stripped():
    doc = ingest.parse_markdown(MD)
    assert doc.title == "Daily Explainer"
    assert [h for h, _ in doc.sections] == ["Markets", "Weather"]
    markets = doc.sections[0][1]
    assert "central bank held rates" in markets
    assert "http" not in markets and "[" not in markets and "*" not in markets
    weather = doc.sections[1][1]
    assert "Sunny" in weather and "`" not in weather and "~" not in weather
    assert "Wind from the west" in weather and "- " not in weather


def test_markdown_preamble_kept_after_title_in_first_section():
    first = ingest.parse_markdown(MD).sections[0][1]
    assert first.startswith("Daily Explainer.")
    assert "Welcome to the briefing." in first
    assert first.index("Welcome") < first.index("Markets")


def test_markdown_text_is_word_for_word():
    doc = ingest.parse_markdown("# T\n\n## A\nOne two three.\n\nFour five six.\n")
    assert doc.sections[0][1].endswith("A. One two three. Four five six.")


def test_markdown_without_headings_is_one_section():
    doc = ingest.parse_markdown("# Only a title\n\nJust some text.")
    assert len(doc.sections) == 1 and "Just some text." in doc.sections[0][1]


def test_ingest_path_tokens_and_local_path_confinement(tmp_path):
    when = datetime(2026, 12, 4, 6, 0)
    assert ingest.resolve_path_tokens("dropbox://inbox/{yyyy}-{mm}-{dd}-{slot}.md", when, "pm") == \
        "dropbox://inbox/2026-12-04-pm.md"
    with pytest.raises(ValueError):
        ingest.local_ingest_path(tmp_path, "../../etc/passwd")


# ═══════════════════════════════════════════════════════════════════
# Run plan / schedule
# ═══════════════════════════════════════════════════════════════════

def at(hour, tz="UTC", day=14):
    return datetime(2026, 12, day, hour, 0, tzinfo=timezone.utc).astimezone(scraper.resolve_timezone(tz))


def due(plan):
    return sorted(t for t in scraper.KNOWN_TRACKS if getattr(plan, t))


def test_defaults_enabled_flags(station):
    station()
    assert scraper.OUTPUT_ENABLED == {"radio": True, "bulletin": False, "podcast": False, "tldr": True}


def test_slot_from_local_hour_in_timezone(station):
    station(timezone="Pacific/Auckland", enable_bulletin=True)
    # 20:00 UTC is 09:00 next day in Auckland (NZDT) -> am; 23:30 UTC -> 12:30 -> pm
    assert scraper.compute_run_plan({}, at(20, "Pacific/Auckland")).slot == "am"
    assert scraper.compute_run_plan({}, at(23, "Pacific/Auckland")).slot == "pm"


def test_run_slot_env_overrides_clock(station):
    station(enable_bulletin=True)
    assert scraper.compute_run_plan({"RUN_SLOT": "pm"}, at(6)).slot == "pm"
    assert scraper.compute_run_plan({"RUN_SLOT": "bogus"}, at(6)).slot == "am"


def test_am_due_tracks_follow_enabled_and_slot_flags(station):
    station(enable_bulletin=True, enable_podcast=True)
    plan = scraper.compute_run_plan({}, at(6))
    assert due(plan) == ["bulletin", "podcast", "radio", "tldr"]
    assert plan.scrape and plan.source == "schedule"


def test_pm_defaults_only_bulletin_and_no_tldr(station):
    station(enable_bulletin=True, enable_podcast=True)
    plan = scraper.compute_run_plan({}, at(14))
    assert due(plan) == ["bulletin"]          # radio/podcast pm flags default false; tldr is am-only


def test_pm_tldr_runs_when_radio_due(station):
    station(radio_pm_enabled=True)
    assert due(scraper.compute_run_plan({}, at(14))) == ["radio", "tldr"]


def test_slot_flag_off_removes_track(station):
    station(enable_bulletin=True, bulletin_am_enabled=False)
    assert "bulletin" not in due(scraper.compute_run_plan({}, at(6)))


def test_run_tracks_wins_over_schedule(station):
    station(enable_bulletin=True, enable_podcast=True, labs_ingest_enabled=True)
    plan = scraper.compute_run_plan({"RUN_TRACKS": "podcast, tldr"}, at(14))
    assert due(plan) == ["podcast", "tldr"] and plan.source == "RUN_TRACKS"
    plan = scraper.compute_run_plan({"RUN_TRACKS": "radio,bulletin,podcast,tldr,ingest"}, at(14))
    assert due(plan) == ["bulletin", "ingest", "podcast", "radio", "tldr"]


def test_run_tracks_skips_disabled_tracks(station):
    station()   # bulletin, podcast, ingest all disabled
    assert due(scraper.compute_run_plan({"RUN_TRACKS": "bulletin,podcast,ingest,radio"}, at(6))) == ["radio"]


def test_ingest_only_run_skips_scraping(station):
    station(labs_ingest_enabled=True, enable_radio=False, enable_tldr=False)
    plan = scraper.compute_run_plan({}, at(6))
    assert due(plan) == ["ingest"] and not plan.scrape
    assert not scraper.compute_run_plan({"RUN_TRACKS": "ingest"}, at(6)).scrape


def test_ingest_needs_its_enable_flag(station):
    station(enable_radio=False, enable_tldr=False)
    assert due(scraper.compute_run_plan({}, at(6))) == []


# ═══════════════════════════════════════════════════════════════════
# Deployment override rule (station_config)
# ═══════════════════════════════════════════════════════════════════

def test_env_beats_deploy_file_beats_config_json(tmp_path, monkeypatch):
    (tmp_path / "config.json").write_text(json.dumps(
        {"enable_bulletin": False, "timezone": "UTC", "bulletin_max_minutes": 15, "dropbox_folder": "a"}))
    deploy = tmp_path / "deploy.json"
    deploy.write_text(json.dumps({"timezone": "Europe/London", "dropbox_folder": "from-file"}))
    env = {"DEPLOY_CONFIG": str(deploy), "STATION_DROPBOX_FOLDER": "from-env",
           "STATION_ENABLE_BULLETIN": "true", "STATION_BULLETIN_MAX_MINUTES": "20"}
    cfg = station_config.load_effective_config(tmp_path, env)
    assert cfg["dropbox_folder"] == "from-env"            # env > file > config.json
    assert cfg["timezone"] == "Europe/London"              # file > config.json
    assert cfg["enable_bulletin"] is True                  # typed: bool
    assert cfg["bulletin_max_minutes"] == 20               # typed: int


def test_typed_coercion_and_bad_values_ignored():
    assert station_config.coerce_env_value("0612", "06:00") == "0612"
    assert station_config.coerce_env_value("off", True) is False
    assert station_config.coerce_env_value("a, b", ["x"]) == ["a", "b"]
    assert station_config.coerce_env_value('["a","b"]', ["x"]) == ["a", "b"]
    with pytest.raises(ValueError):
        station_config.coerce_env_value("maybe", True)
    merged = station_config.apply_deployment_overrides({"enable_radio": True}, None, {"STATION_ENABLE_RADIO": "maybe"})
    assert merged["enable_radio"] is True


def test_response_only_fields_are_stripped(tmp_path):
    served = tmp_path / "served.json"
    served.write_text(json.dumps({"enable_radio": True, "deployment_set": ["x"], "runtime_overridden": [],
                                  "ntfy_env_locked": True, "ntfy_token_set": False,
                                  "dropbox_configured": True, "scheduler_mode": "k8s"}))
    cfg = station_config.load_effective_config(tmp_path, {"STATION_CONFIG_FILE": str(served)})
    assert cfg == {"enable_radio": True}
    (tmp_path / "config.json").write_text(json.dumps({"enable_radio": True, "scheduler_mode": "internal"}))
    deploy = tmp_path / "d.json"
    deploy.write_text(json.dumps({"deployment_set": ["a"], "timezone": "UTC"}))
    cfg = station_config.load_effective_config(tmp_path, {"DEPLOY_CONFIG": str(deploy)})
    assert "scheduler_mode" not in cfg and "deployment_set" not in cfg and cfg["timezone"] == "UTC"


def test_no_config_anywhere_is_none_and_load_config_exits(tmp_path, monkeypatch):
    assert station_config.load_effective_config(tmp_path, {"DEPLOY_CONFIG": str(tmp_path / "nope.json"),
                                                           "SEED_CONFIG": str(tmp_path / "nope2.json")}) is None
    monkeypatch.setattr(scraper, "DATA_DIR", tmp_path)
    monkeypatch.setenv("DEPLOY_CONFIG", str(tmp_path / "nope.json"))
    monkeypatch.setenv("SEED_CONFIG", str(tmp_path / "nope2.json"))
    for k in ("STATION_CONFIG_FILE", "STATION_CONFIG_URL"):
        monkeypatch.delenv(k, raising=False)
    with pytest.raises(SystemExit):
        scraper.load_config()


def test_voice_precedence_env_over_config_over_default(station, monkeypatch):
    station(voice_short="en-US-AriaNeural", voice_bulletin="en-GB-LibbyNeural")
    assert scraper.resolve_voice("radio") == "en-US-AriaNeural"
    assert scraper.resolve_voice("podcast") == "en-US-GuyNeural"
    assert scraper.resolve_voice("bulletin") == "en-GB-LibbyNeural"
    assert scraper.resolve_voice("ingest") == "en-GB-SoniaNeural"
    monkeypatch.setenv("VOICE_SHORT", "en-AU-NatashaNeural")
    assert scraper.resolve_voice("radio") == "en-AU-NatashaNeural"
    station()
    assert scraper.resolve_voice("bulletin") == "en-GB-RyanNeural"


# ═══════════════════════════════════════════════════════════════════
# Personality and the prompt
# ═══════════════════════════════════════════════════════════════════

PROMPT_ARTICLES = [
    {"title": "BBC tax story", "source": "BBC News", "url": "u1", "content": "BBC CONTENT", "audio_highlight": True},
    {"title": "Terraform guide", "source": "Medium/tags/terraform", "url": "u2", "content": "MEDIUM CONTENT", "audio_highlight": True},
    {"title": "Other", "source": "Sky", "url": "u3", "summary": "SKY SUMMARY", "audio_highlight": False},
]
OLD_TLDR_SENTENCE = "No wit needed here — pure clarity.\n"


@pytest.fixture
def prompt_env(monkeypatch):
    monkeypatch.delenv("SHORT_SOURCES", raising=False)
    monkeypatch.delenv("LONG_SOURCES", raising=False)
    monkeypatch.setattr(scraper, "SOURCES_SHORT", ["BBC News"])
    monkeypatch.setattr(scraper, "SOURCES_LONG", ["Medium/tags/terraform"])
    monkeypatch.setattr(scraper, "SYSTEM_PROMPT", scraper.DEFAULT_SYSTEM_PROMPT)


def test_default_system_prompt_unchanged():
    assert scraper.DEFAULT_SYSTEM_PROMPT == (GOLDEN / "default_system_prompt.txt").read_text()


def test_personality_on_prompt_is_byte_identical_to_the_old_one(prompt_env):
    assert scraper.build_prompt(PROMPT_ARTICLES, ("radio", "podcast"), False) == \
        (GOLDEN / "prompt_both_no_tldr.txt").read_text()
    assert scraper.build_prompt(PROMPT_ARTICLES, ("radio",), False, personality=True) == \
        (GOLDEN / "prompt_radio.txt").read_text()


def test_personality_on_with_tldr_differs_only_by_the_tldr_instruction(prompt_env):
    old = (GOLDEN / "prompt_both_tldr.txt").read_text()
    new = scraper.build_prompt(PROMPT_ARTICLES, ("radio", "podcast"), True)
    assert OLD_TLDR_SENTENCE in old and OLD_TLDR_SENTENCE not in new
    head, tail = old.split(OLD_TLDR_SENTENCE)
    assert new.startswith(head) and new.endswith(tail)
    inserted = new[len(head):len(new) - len(tail)]
    assert "ALWAYS plain and neutral" in inserted and "overrides every tone" in inserted


def test_personality_off_drops_tone_rules_but_keeps_structure(prompt_env):
    p = scraper.build_prompt(PROMPT_ARTICLES, ("radio", "podcast"), False, personality=False)
    for gone in ("TONE RULES", "sardonic", "witty", "distinct personality", "have opinions", "You have opinions"):
        assert gone not in p
    for kept in ("<short_radio>", "<long_podcast>", "30-minute reading time", "500 to 2,000 words",
                 "NO markdown formatting", "time-neutral greetings", "OUTPUT CONTRACT",
                 "CRITICAL CONTENT FILTER RULES", "BBC CONTENT", "MEDIUM CONTENT"):
        assert kept in p
    assert "plain, neutral, factual tone" in p


def test_tldr_always_carries_the_plain_instruction(prompt_env):
    for personality in (True, False):
        p = scraper.build_prompt(PROMPT_ARTICLES, ("radio",), True, personality=personality)
        assert "<tldr_digest> is ALWAYS plain and neutral" in p
    only = scraper.build_prompt(PROMPT_ARTICLES, (), True, personality=False)
    assert "<tldr_digest> is ALWAYS plain and neutral" in only


def test_llm_groups_by_backend_and_personality_tldr_joins_matching_backend(station):
    station(enable_podcast=True, personality_radio=True, personality_podcast=False)
    groups = scraper.plan_llm_groups(["radio", "podcast", "tldr"])
    assert groups == [(scraper.LLM_BACKEND, True, ["radio", "tldr"]),
                      (scraper.LLM_BACKEND, False, ["podcast"])]


def test_llm_groups_same_settings_share_one_call(station):
    station(enable_podcast=True)
    assert scraper.plan_llm_groups(["radio", "podcast", "tldr"]) == \
        [(scraper.LLM_BACKEND, True, ["radio", "podcast", "tldr"])]


def test_llm_groups_tldr_own_call_when_backend_differs(station):
    station(llm_tldr="gemini", personality_radio=False)
    groups = scraper.plan_llm_groups(["radio", "tldr"])
    assert groups == [(scraper.LLM_BACKEND, False, ["radio"]), ("gemini", False, ["tldr"])]


def test_run_llm_tasks_uses_plain_prompt_for_personality_off(station, monkeypatch):
    station(personality_radio=False)
    prompts = []
    monkeypatch.setattr(scraper, "call_llm", lambda prompt, backend=None: prompts.append(prompt) or "<short_radio>x</short_radio>")
    scraper.run_llm_tasks(PROMPT_ARTICLES, ["radio"])
    assert len(prompts) == 1 and "sardonic" not in prompts[0] and "<short_radio>" in prompts[0]


def test_run_llm_tasks_no_tasks_no_call(station, monkeypatch):
    station()
    monkeypatch.setattr(scraper, "call_llm", lambda *a, **k: pytest.fail("LLM must not be called"))
    assert scraper.run_llm_tasks(PROMPT_ARTICLES, []) == {}


# ═══════════════════════════════════════════════════════════════════
# Pipeline: end to end with mocks
# ═══════════════════════════════════════════════════════════════════

BULLETIN_JSON = json.dumps({
    "intro": "Here is the news bulletin.",
    "stories": [{"headline": "Energy cap cut", "text": "Bills will fall from April.",
                 "outlets": ["BBC News", "Invented Outlet"], "urls": ["u1", "https://invented.example"]}],
    "outro": "That was the news."})


class Recorder:
    def __init__(self):
        self.llm_prompts = []
        self.tts_calls = []
        self.render_calls = []
        self.epub_calls = 0
        self.fetches = 0


@pytest.fixture
def pipeline(station, monkeypatch):
    """Mock every outward edge of run_pipeline; returns (recorder, set_pool(list), load(**cfg))."""
    rec = Recorder()
    state = {"fresh": []}

    async def fake_collect():
        rec.fetches += 1
        return list(state["fresh"])

    def fake_llm(prompt, backend=None):
        rec.llm_prompts.append((backend, prompt))
        if "NEWS BULLETIN" in prompt:
            return "<news_bulletin>" + BULLETIN_JSON + "</news_bulletin>"
        return ("<short_radio>radio script</short_radio><long_podcast>podcast script</long_podcast>"
                "<tldr_digest>[[BBC News]]\n- t :: s</tldr_digest>")

    async def fake_tts(text, path, voice):
        rec.tts_calls.append((path.name, voice))
        if text.strip():
            path.write_bytes(b"mp3")

    async def fake_render(sections, out_dir, voice):
        rec.render_calls.append((out_dir.name, [s.headline for s in sections], voice))
        out_dir.mkdir(parents=True, exist_ok=True)
        (out_dir / "full.mp3").write_bytes(b"mp3")
        timeline, total = tts.plan_timeline([24_000] * len(sections))
        return {"duration": total, "sections": [
            {"file": f"{i:02d}.mp3", "start": st, "duration": du, "headline": s.headline, "text": s.text,
             "outlets": s.outlets, "urls": s.urls}
            for i, (s, (st, du)) in enumerate(zip(sections, timeline), 1)]}

    def fake_epub(articles, date_str):
        rec.epub_calls += 1

    monkeypatch.setattr(scraper, "collect_new_articles", fake_collect)
    monkeypatch.setattr(scraper, "call_llm", fake_llm)
    monkeypatch.setattr(scraper, "generate_tts", fake_tts)
    monkeypatch.setattr(scraper, "render_sections", fake_render)
    monkeypatch.setattr(scraper, "build_epub_variants", fake_epub)
    monkeypatch.setattr(scraper, "build_tldr_epub", lambda text, date_str: None)

    def set_pool(pool):
        state["fresh"] = pool

    return rec, set_pool, station


def today_key():
    return scraper.local_now().strftime("%Y%m%d")


def run_pipeline():
    asyncio.run(scraper.run_pipeline())


def fresh_pool():
    return [article(ENERGY, "BBC News", "u1", ENERGY_BODY),
            article("Energy price cap cut announced by government for households", "Sky News", "u2", ENERGY_BODY),
            article(FOOTBALL[0], "BBC News", "u3", FOOTBALL[1])]


def files(tmp_path):
    return sorted(p.name for p in tmp_path.iterdir() if p.name not in ("config.json",))


def test_bulletin_run_writes_folder_and_contract_sidecar(pipeline, monkeypatch):
    rec, set_pool, load = pipeline
    tmp = load(enable_bulletin=True, enable_radio=False, enable_tldr=False, voice_bulletin="en-GB-LibbyNeural")
    monkeypatch.setenv("RUN_SLOT", "am")
    set_pool(fresh_pool())
    run_pipeline()

    sidecars = sorted(tmp.glob("news-bulletin-*.json"))
    assert len(sidecars) == 1
    side = json.loads(sidecars[0].read_text())
    assert list(side) == ["track", "slot", "title", "date", "generated_at", "duration", "voice",
                          "outlets_read", "outlets_missing", "source", "sections"]
    assert side["track"] == "bulletin" and side["slot"] == "am" and side["title"] == "Morning bulletin"
    assert side["voice"] == "en-GB-LibbyNeural" and side["source"] is None
    assert side["generated_at"].endswith("Z") and len(side["date"]) == 10
    assert side["outlets_read"] == ["BBC News", "Sky News"] and side["outlets_missing"] == []
    assert [s["headline"] for s in side["sections"]] == ["Intro", "Energy cap cut", "Outro"]
    story = side["sections"][1]
    assert story["outlets"] == ["BBC News"] and story["urls"] == ["u1"]       # invented ones dropped
    assert story["text"].startswith("Energy cap cut. Bills will fall")
    assert side["sections"][0]["outlets"] == [] and side["sections"][0]["urls"] == []
    folder = tmp / sidecars[0].name.replace(".json", "")
    assert (folder / "full.mp3").exists()
    assert rec.epub_calls == 1                       # fresh articles -> EPUB rebuilt
    assert len(rec.llm_prompts) == 1                 # only the bulletin call
    assert not list(tmp.glob("short-radio-*")) and not list(tmp.glob("long-podcast-*"))


def test_bulletin_missing_outlet_reported(pipeline, monkeypatch):
    rec, set_pool, load = pipeline
    tmp = load(enable_bulletin=True, enable_radio=False, enable_tldr=False,
               sources_bulletin=["BBC News", "Reuters"])
    monkeypatch.setenv("RUN_SLOT", "am")
    set_pool(fresh_pool())
    run_pipeline()
    side = json.loads(next(tmp.glob("news-bulletin-*.json")).read_text())
    assert side["outlets_read"] == ["BBC News"] and side["outlets_missing"] == ["Reuters"]
    prompt = rec.llm_prompts[0][1]
    assert "Energy price cap cut announced" not in prompt     # Sky News not in sources_bulletin


def test_bulletin_default_pool_excludes_medium(station):
    station()
    arts = [article("a", "BBC News", "1"), article("b", "Medium/tags/terraform", "2")]
    pool, read, missing = scraper.select_bulletin_pool(arts)
    assert [a["url"] for a in pool] == ["1"] and read == ["BBC News"] and missing == ["Sky News"]


def test_pm_run_with_zero_new_urls_still_produces_bulletin_from_merged_pool(pipeline, monkeypatch):
    rec, set_pool, load = pipeline
    tmp = load(enable_bulletin=True, enable_radio=False, enable_tldr=False)
    key = today_key()
    morning = fresh_pool()
    (tmp / f"articles-{key}.json").write_text(json.dumps(morning[:2] + [
        article("Fresh afternoon story about a bridge opening in the city", "Sky News", "u9", "A new bridge opens.")]))
    # am bulletin covered u1/u2 only
    (tmp / f"news-bulletin-{key}-060000.json").write_text(json.dumps({
        "slot": "am", "sections": [{"headline": "Intro", "urls": []},
                                   {"headline": "Energy cap cut", "urls": ["u1", "u2"]}]}))
    monkeypatch.setenv("RUN_SLOT", "pm")
    set_pool([])                                      # nothing new on the wire
    run_pipeline()

    assert rec.fetches == 1
    assert rec.epub_calls == 0                        # no new articles -> no EPUB rebuild
    assert len(rec.llm_prompts) == 1
    prompt = rec.llm_prompts[0][1]
    assert "AFTERNOON" in prompt
    assert "This morning's bulletin covered: Energy cap cut" in prompt
    assert "[NEW OR CHANGED SINCE THIS MORNING]" in prompt
    # the new story is listed before the old (even better covered) one
    assert prompt.index("bridge opening") < prompt.index("Government announces energy price cap")
    sides = [json.loads(p.read_text()) for p in tmp.glob("news-bulletin-*.json") if p.name != f"news-bulletin-{key}-060000.json"]
    assert len(sides) == 1 and sides[0]["slot"] == "pm" and sides[0]["title"] == "Afternoon bulletin"


def test_no_articles_at_all_returns_without_output(pipeline, monkeypatch):
    rec, set_pool, load = pipeline
    tmp = load(enable_bulletin=True)
    monkeypatch.setenv("RUN_SLOT", "am")
    set_pool([])
    run_pipeline()
    assert rec.llm_prompts == [] and files(tmp) == []


def test_disabled_tracks_call_no_llm_and_write_no_files(pipeline, monkeypatch):
    rec, set_pool, load = pipeline
    tmp = load(enable_radio=False, enable_podcast=False, enable_bulletin=False, enable_tldr=False)
    monkeypatch.setenv("RUN_SLOT", "am")
    set_pool(fresh_pool())
    run_pipeline()
    assert rec.llm_prompts == [] and rec.tts_calls == [] and rec.render_calls == []
    assert not list(tmp.glob("*.mp3")) and not list(tmp.glob("news-bulletin*")) and not list(tmp.glob("ingest-*"))


def test_only_enabled_track_writes_its_audio(pipeline, monkeypatch):
    rec, set_pool, load = pipeline
    tmp = load(enable_radio=True, enable_podcast=False, enable_tldr=False, voice_short="en-US-AriaNeural")
    monkeypatch.setenv("RUN_SLOT", "am")
    set_pool(fresh_pool())
    run_pipeline()
    assert len(rec.llm_prompts) == 1
    prompt = rec.llm_prompts[0][1]
    assert "<short_radio>" in prompt and "ONLY the following output block(s): <short_radio>" in prompt
    assert [c[1] for c in rec.tts_calls] == ["en-US-AriaNeural"]
    assert len(list(tmp.glob("short-radio-*.mp3"))) == 1 and not list(tmp.glob("long-podcast-*"))


def test_sidecar_keeps_fetched_at_and_published_through_merge(pipeline, monkeypatch):
    rec, set_pool, load = pipeline
    tmp = load(enable_radio=True, enable_tldr=False)
    key = today_key()
    prior = article("Morning", "BBC News", "m1", "x", published="2026-12-14T05:00:00Z", fetched_at="2026-12-14T06:00:00Z")
    (tmp / f"articles-{key}.json").write_text(json.dumps([prior]))
    monkeypatch.setenv("RUN_SLOT", "am")
    set_pool([article("Fresh", "BBC News", "f1", "y", fetched_at="2026-12-14T12:00:00Z")])
    run_pipeline()
    saved = json.loads((tmp / f"articles-{key}.json").read_text())
    by_url = {a["url"]: a for a in saved}
    assert by_url["m1"]["published"] == "2026-12-14T05:00:00Z" and by_url["m1"]["fetched_at"] == "2026-12-14T06:00:00Z"
    assert by_url["f1"]["fetched_at"] == "2026-12-14T12:00:00Z"


def test_bulletin_failure_exits_nonzero_after_other_outputs(pipeline, monkeypatch):
    rec, set_pool, load = pipeline
    tmp = load(enable_bulletin=True, enable_radio=True, enable_tldr=False)

    def llm(prompt, backend=None):
        if "NEWS BULLETIN" in prompt:
            raise RuntimeError("model unavailable")
        return "<short_radio>radio script</short_radio>"

    monkeypatch.setattr(scraper, "call_llm", llm)
    monkeypatch.setenv("RUN_SLOT", "am")
    set_pool(fresh_pool())
    with pytest.raises(SystemExit) as exc:
        run_pipeline()
    assert exc.value.code == 1
    assert len(list(tmp.glob("short-radio-*.mp3"))) == 1                # radio still written
    assert (tmp / "scraped_urls.json").exists()
    assert not list(tmp.glob("news-bulletin-*.json"))


def test_bulletin_fallback_parse_still_produces_sections(pipeline, monkeypatch):
    rec, set_pool, load = pipeline
    tmp = load(enable_bulletin=True, enable_radio=False, enable_tldr=False)
    monkeypatch.setattr(scraper, "call_llm", lambda p, b=None: "Intro line.\n\nStory one. It happened.\n\nStory two. Also happened.\n\nGoodbye.")
    monkeypatch.setenv("RUN_SLOT", "am")
    set_pool(fresh_pool())
    run_pipeline()
    side = json.loads(next(tmp.glob("news-bulletin-*.json")).read_text())
    assert [s["headline"] for s in side["sections"]] == ["Intro", "Story one", "Story two", "Outro"]


# ═══════════════════════════════════════════════════════════════════
# Regen
# ═══════════════════════════════════════════════════════════════════

def test_regen_bulletin_overwrites_folder_and_sidecar_with_slot_from_key(pipeline, monkeypatch):
    rec, set_pool, load = pipeline
    tmp = load(enable_bulletin=False)       # explicit regen works even when disabled
    (tmp / "articles-20261214.json").write_text(json.dumps(fresh_pool()))
    old_folder = tmp / "news-bulletin-20261214-153000"
    old_folder.mkdir()
    (old_folder / "09.mp3").write_bytes(b"stale")
    (tmp / "news-bulletin-20261214-153000.json").write_text("{}")
    monkeypatch.setenv("REGEN_TRACK", "bulletin")
    asyncio.run(scraper.run_regen_audio("20261214-153000"))
    side = json.loads((tmp / "news-bulletin-20261214-153000.json").read_text())
    assert side["slot"] == "pm" and side["date"] == "2026-12-14"
    assert not (old_folder / "09.mp3").exists() and (old_folder / "full.mp3").exists()
    assert len(rec.llm_prompts) == 1

    asyncio.run(scraper.run_regen_audio("20261214-060000"))
    assert json.loads((tmp / "news-bulletin-20261214-060000.json").read_text())["slot"] == "am"


# ═══════════════════════════════════════════════════════════════════
# Labs ingest
# ═══════════════════════════════════════════════════════════════════

def test_ingest_missing_logs_marker_and_run_succeeds(pipeline, monkeypatch, caplog):
    rec, set_pool, load = pipeline
    tmp = load(labs_ingest_enabled=True, labs_ingest_path="inbox/{yyyy}-{mm}-{dd}-{slot}.md",
               enable_radio=False, enable_tldr=False)
    monkeypatch.setenv("RUN_TRACKS", "ingest")
    monkeypatch.setenv("RUN_SLOT", "am")
    with caplog.at_level(logging.WARNING, logger="news-station"):
        run_pipeline()                                  # must not raise
    expected = ingest.resolve_path_tokens("inbox/{yyyy}-{mm}-{dd}-{slot}.md", scraper.local_now(), "am")
    assert f"INGEST_MISSING: {expected}" in caplog.text
    assert rec.fetches == 0 and rec.render_calls == [] and rec.llm_prompts == []
    assert not list(tmp.glob("ingest-*"))


def test_ingest_dropbox_without_client_is_missing(pipeline, monkeypatch, caplog):
    rec, set_pool, load = pipeline
    load(labs_ingest_enabled=True, enable_radio=False, enable_tldr=False)   # default dropbox:// path
    monkeypatch.setenv("RUN_TRACKS", "ingest")
    with caplog.at_level(logging.WARNING, logger="news-station"):
        run_pipeline()
    assert "INGEST_MISSING: dropbox://inbox/" in caplog.text and "not configured" in caplog.text


def test_ingest_local_file_is_voiced_word_for_word(pipeline, monkeypatch):
    rec, set_pool, load = pipeline
    tmp = load(labs_ingest_enabled=True, labs_ingest_path="inbox/brief.md", voice_ingest="en-GB-MaisieNeural",
               enable_radio=False, enable_tldr=False)
    (tmp / "inbox").mkdir()
    (tmp / "inbox" / "brief.md").write_text(MD)
    monkeypatch.setenv("RUN_TRACKS", "ingest")
    monkeypatch.setenv("RUN_SLOT", "pm")
    run_pipeline()
    side = json.loads(next(tmp.glob("ingest-*.json")).read_text())
    assert side["track"] == "ingest" and side["title"] == "Daily Explainer" and side["slot"] == "pm"
    assert side["source"] == "inbox/brief.md" and side["voice"] == "en-GB-MaisieNeural"
    assert [s["headline"] for s in side["sections"]] == ["Markets", "Weather"]
    assert all(s["outlets"] == [] for s in side["sections"])
    assert rec.fetches == 0 and rec.llm_prompts == []


def test_ingest_downloads_from_dropbox_when_client_present(pipeline, monkeypatch):
    rec, set_pool, load = pipeline
    tmp = load(labs_ingest_enabled=True, labs_ingest_path="dropbox://inbox/{yyyy}-{mm}-{dd}-{slot}.md",
               enable_radio=False, enable_tldr=False)
    asked = []

    class Client:
        def download(self, path):
            asked.append(path)
            return b"# From Dropbox\n\n## One\nHello there.\n"

    monkeypatch.setattr(scraper, "get_dropbox_client", lambda: Client())
    import dropbox_sync
    monkeypatch.setattr(dropbox_sync, "apply_retention", lambda *a, **k: [])
    monkeypatch.setenv("RUN_TRACKS", "ingest")
    monkeypatch.setenv("RUN_SLOT", "am")
    run_pipeline()
    assert asked and asked[0].startswith("/inbox/") and asked[0].endswith("-am.md")
    side = json.loads(next(tmp.glob("ingest-*.json")).read_text())
    assert side["title"] == "From Dropbox" and side["source"].startswith("dropbox://inbox/")


# ═══════════════════════════════════════════════════════════════════
# Dropbox publishing
# ═══════════════════════════════════════════════════════════════════

def test_dropbox_publish_and_retention(pipeline, monkeypatch):
    rec, set_pool, load = pipeline
    tmp = load(enable_bulletin=True, enable_radio=True, enable_tldr=False, dropbox_bulletin=True,
               dropbox_radio=False, dropbox_folder="audio", cleanup_max_age_days=7)
    import dropbox_sync
    published, retained = [], []
    monkeypatch.setattr(scraper, "get_dropbox_client", lambda: "CLIENT")
    monkeypatch.setattr(dropbox_sync, "publish_track",
                        lambda client, mp3, track, date, slot, folder: published.append((client, mp3, track, date, slot, folder)) or [])
    monkeypatch.setattr(dropbox_sync, "apply_retention",
                        lambda client, folder, age, today: retained.append((client, folder, age, today)) or [])
    monkeypatch.setenv("RUN_SLOT", "am")
    set_pool(fresh_pool())
    run_pipeline()
    assert len(published) == 1                      # radio has dropbox_radio off
    client, mp3, track, date, slot, folder = published[0]
    assert (client, track, slot, folder) == ("CLIENT", "bulletin", "am", "audio")
    assert mp3.name == "full.mp3" and mp3.parent.name.startswith("news-bulletin-")
    assert date == scraper.local_now().date()
    assert retained == [("CLIENT", "audio", 7, scraper.local_now().date())]


def test_dropbox_errors_never_fail_the_run(pipeline, monkeypatch, caplog):
    rec, set_pool, load = pipeline
    load(enable_radio=True, enable_tldr=False, dropbox_radio=True)
    import dropbox_sync

    def boom(*a, **k):
        raise dropbox_sync.DropboxError("upload failed")

    monkeypatch.setattr(scraper, "get_dropbox_client", lambda: "CLIENT")
    monkeypatch.setattr(dropbox_sync, "publish_track", boom)
    monkeypatch.setattr(dropbox_sync, "apply_retention", boom)
    monkeypatch.setenv("RUN_SLOT", "am")
    set_pool(fresh_pool())
    with caplog.at_level(logging.WARNING, logger="news-station"):
        run_pipeline()                              # no SystemExit
    assert "could not publish radio" in caplog.text and "retention failed" in caplog.text


def test_no_dropbox_client_means_no_dropbox_calls(pipeline, monkeypatch):
    rec, set_pool, load = pipeline
    load(enable_radio=True, enable_tldr=False, dropbox_radio=True)
    import dropbox_sync
    monkeypatch.setattr(dropbox_sync, "publish_track", lambda *a, **k: pytest.fail("no client"))
    monkeypatch.setattr(dropbox_sync, "apply_retention", lambda *a, **k: pytest.fail("no client"))
    monkeypatch.setenv("RUN_SLOT", "am")
    set_pool(fresh_pool())
    run_pipeline()


# ═══════════════════════════════════════════════════════════════════
# Misc contract bits
# ═══════════════════════════════════════════════════════════════════

def test_scraper_generate_tts_is_the_tts_module_function():
    assert scraper.generate_tts is tts.generate_tts
    assert not hasattr(scraper, "edge_tts")


def test_entry_published_iso_prefers_published_then_updated():
    import time as _time
    entry = {"published_parsed": _time.struct_time((2026, 12, 14, 6, 30, 0, 0, 348, 0))}
    assert scraper.entry_published_iso(entry) == "2026-12-14T06:30:00Z"
    entry = {"updated_parsed": _time.struct_time((2026, 12, 14, 7, 0, 0, 0, 348, 0))}
    assert scraper.entry_published_iso(entry) == "2026-12-14T07:00:00Z"
    assert scraper.entry_published_iso({}) is None


def test_scrape_rss_tags_published(monkeypatch):
    rss = (b"<?xml version='1.0'?><rss version='2.0'><channel><title>t</title><item><title>Hello</title>"
           b"<link>http://x/1</link><pubDate>Mon, 14 Dec 2026 06:30:00 GMT</pubDate></item></channel></rss>")

    class Resp:
        content = rss
        def raise_for_status(self): pass

    monkeypatch.setattr(scraper.requests, "get", lambda *a, **k: Resp())
    arts = scraper.scrape_rss({"name": "Feed", "url": "http://x/feed"})
    assert arts[0]["published"] == "2026-12-14T06:30:00Z"


def test_spoken_date():
    assert bulletin.spoken_date(datetime(2026, 12, 14)) == "Monday the 14th of December 2026"
    assert bulletin.spoken_date(datetime(2026, 12, 1)).startswith("Tuesday the 1st")
    assert bulletin.spoken_date(datetime(2026, 12, 22)).startswith("Tuesday the 22nd")
