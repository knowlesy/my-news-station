#!/usr/bin/env python3
"""
╔══════════════════════════════════════════════════════════════════╗
║          Daily News Media Station — AI Orchestrator             ║
║                                                                  ║
║  Backends:  gemini | claude_api | claude_cli                     ║
║  Claude CLI OAuth setup:                                         ║
║    docker exec -it <container> claude                            ║
║    → follow URL → paste code → credentials cached to ~/.claude/  ║
╚══════════════════════════════════════════════════════════════════╝
"""

import asyncio
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import feedparser
import requests
import trafilatura
from bs4 import BeautifulSoup
from ebooklib import epub
from playwright.async_api import async_playwright
from playwright_stealth import Stealth
from sklearn.feature_extraction.text import TfidfVectorizer
from sklearn.metrics.pairwise import cosine_similarity

import bulletin as bulletin_lib
import ingest as ingest_lib
import station_config
import tts as tts_lib
from tts import Section, generate_tts, render_sections  # noqa: F401  (generate_tts stays importable here)

# ═══════════════════════════════════════════════════════════════════
# CONFIGURATION — override all values via environment variables
# ═══════════════════════════════════════════════════════════════════

DATA_DIR = Path(os.getenv("DATA_DIR", "/app/data"))
COOKIES_PATH = Path(os.getenv("COOKIES_PATH", "/app/cookies.json"))

# ── LLM backend selection ────────────────────────────────────────
#   gemini      → Google AI Studio REST (GOOGLE_AI_KEY)
#   claude_api  → Anthropic Python SDK  (ANTHROPIC_API_KEY)
#   claude_cli  → `claude` CLI OAuth    (cached ~/.claude/ creds)
LLM_BACKEND = os.getenv("LLM_BACKEND", "claude_cli")

GOOGLE_AI_KEY   = os.getenv("GOOGLE_AI_KEY", "")
ANTHROPIC_API_KEY = os.getenv("ANTHROPIC_API_KEY", "")
CLAUDE_MODEL    = os.getenv("CLAUDE_MODEL", "claude-opus-4-5")
GEMINI_MODEL    = os.getenv("GEMINI_MODEL", "gemini-2.5-flash")

# ── News sources ─────────────────────────────────────────────────
# Sources are OWNED by config.json (data dir). The web server materialises the
# canonical defaults there on first boot; the scraper has no embedded list.
# Both are populated by load_config(), called from the entry points below.
RSS_FEEDS: list[dict] = []
MEDIUM_TAGS: list[str] = []
SOURCES_SHORT: list[str] = []
SOURCES_LONG: list[str] = []
# Per-task LLM backend overrides ("" = use LLM_BACKEND env default) and
# per-output enable flags — both owned by config.json (Settings UI).
TASK_LLM: dict[str, str] = {"radio": "", "podcast": "", "tldr": "", "bulletin": ""}
OUTPUT_ENABLED: dict[str, bool] = {"radio": True, "bulletin": False, "podcast": False, "tldr": True}
# The effective config of this run (see station_config.load_effective_config);
# every setting is read through cfg() so each one carries its contract default.
CONFIG: dict = {}

# Sources whose article pages hard-block automated fetches at the network
# level (Akamai edge, in Daily Mail's case) regardless of browser fingerprint —
# skip the full-page fetch and use the RSS summary as the content instead.
NO_BROWSER_FETCH_SOURCES = {"Daily Mail"}

# ── Tuning ───────────────────────────────────────────────────────
TOP_N                = 10     # Max articles per source
SIMILARITY_THRESHOLD = 0.6    # TF-IDF cosine sim → "High-Impact Highlight"
TOP_MEDIUM_AUDIO     = 3      # Top Medium posts forced into audio track
TOP_SOURCE_AUDIO     = 3      # Top posts per configured short/long source forced into audio track
EXTRACT_CONCURRENCY  = int(os.getenv("EXTRACT_CONCURRENCY", "6"))  # Max simultaneous browser pages
FEED_TIMEOUT_SECS    = 15     # Per-feed HTTP timeout for RSS fetches

# ── Browser fingerprint ──────────────────────────────────────────
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/125.0.0.0 Safari/537.36"
)

# ── TTS voices ───────────────────────────────────────────────────
# The engine is the `tts_engine` setting (phonon by default, edge as an option).
# Voices belong to an engine; DEFAULT_VOICES[engine][track] is the fallback.
# Precedence: env (manual trigger params) > config.json > these defaults.
DEFAULT_VOICES = tts_lib.DEFAULT_VOICES
VOICE_ENV = {"radio": "VOICE_SHORT", "podcast": "VOICE_LONG"}
VOICE_CONFIG_KEY = {"radio": "voice_short", "podcast": "voice_long",
                    "bulletin": "voice_bulletin", "ingest": "voice_ingest"}

# ═══════════════════════════════════════════════════════════════════
# LOGGING
# ═══════════════════════════════════════════════════════════════════

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s — %(message)s",
    handlers=[logging.StreamHandler(sys.stdout)],
)
log = logging.getLogger("news-station")

# ═══════════════════════════════════════════════════════════════════
# JSON FILE HELPERS & CONFIGURATION LOADING
# ═══════════════════════════════════════════════════════════════════

CONFIG_PATH = DATA_DIR / "config.json"


def load_json(path: Path, default):
    """Read a JSON file, returning `default` if it is missing or unparseable."""
    if not path.exists():
        return default
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception as e:
        log.warning("Failed to read %s: %s", path, e)
        return default


def save_json(path: Path, obj) -> None:
    """Write an object as pretty-printed JSON, logging (not raising) on failure."""
    try:
        with open(path, "w", encoding="utf-8") as f:
            json.dump(obj, f, ensure_ascii=False, indent=2, default=str)
    except Exception as e:
        log.warning("Failed to write %s: %s", path, e)


def _normalise_feed(item) -> dict | None:
    """Coerce a config feed entry (dict or bare URL string) into {name, url}."""
    url = item.get("url", "") if isinstance(item, dict) else item
    if not isinstance(url, str) or not url:
        return None

    # Auto-normalize Substack URLs to RSS feeds
    if ".substack.com" in url.lower() and not url.lower().rstrip("/").endswith("/feed"):
        url = url.rstrip("/") + "/feed"

    if isinstance(item, dict):
        return {**item, "url": url}
    from urllib.parse import urlparse
    domain = urlparse(url).netloc or "News Feed"
    return {"name": domain.replace("www.", ""), "url": url}


# Contract defaults for every setting the scraper reads (see the PR 1 contract).
# Anything absent from the effective config falls back to these.
CONFIG_DEFAULTS: dict = {
    "enable_radio": True,
    "enable_bulletin": False,
    "enable_podcast": False,
    "enable_tldr": True,
    "llm_bulletin": None,
    "tts_engine": tts_lib.DEFAULT_ENGINE,
    "voice_bulletin": None,
    "sources_bulletin": [],
    "bulletin_min_minutes": 6,
    "bulletin_max_minutes": 15,
    "personality_radio": True,
    "personality_podcast": True,
    "personality_bulletin": False,
    "timezone": "UTC",
    "radio_am_enabled": True, "podcast_am_enabled": True,
    "bulletin_am_enabled": True, "ingest_am_enabled": True,
    "radio_pm_enabled": False, "podcast_pm_enabled": False,
    "bulletin_pm_enabled": True, "ingest_pm_enabled": False,
    "dropbox_radio": False, "dropbox_podcast": False,
    "dropbox_bulletin": False, "dropbox_ingest": False,
    "dropbox_folder": "",
    "cleanup_max_age_days": 10,
    "labs_ingest_enabled": False,
    "labs_ingest_path": ingest_lib.DEFAULT_INGEST_PATH,
    "labs_ingest_notify_missing": False,
    "voice_ingest": None,
    "skip_paywalled_posts": True,
}


def cfg(key: str, default=None):
    """A setting from the effective config, else its contract default, else `default`."""
    value = CONFIG.get(key)
    if value is None:
        value = CONFIG_DEFAULTS.get(key, default)
    return value if value is not None else default


def resolve_engine() -> str:
    """The TTS engine from the `tts_engine` setting; an unknown value falls back to the default."""
    configured = cfg("tts_engine")
    engine = tts_lib.normalise_engine(configured)
    if engine is None:
        log.warning("Unknown tts_engine %r — using %s", configured, tts_lib.DEFAULT_ENGINE)
        return tts_lib.DEFAULT_ENGINE
    return engine


tts_lib.set_engine_resolver(resolve_engine)


def resolve_voice(track: str) -> str:
    """
    Voice for a track: env (manual trigger) > config.json > the engine's default.
    A voice that is not valid for the active engine (say an Edge name left over
    from before the engine switch) falls back to the engine default, with a warning.
    """
    engine = resolve_engine()
    env_name = VOICE_ENV.get(track)
    candidate = None
    if env_name and os.getenv(env_name, "").strip():
        candidate = os.environ[env_name].strip()
    else:
        configured = cfg(VOICE_CONFIG_KEY[track])
        if isinstance(configured, str) and configured.strip():
            candidate = configured.strip()
    if candidate is None:
        return DEFAULT_VOICES[engine][track]
    voice = tts_lib.canonical_voice(engine, candidate)
    if voice is None:
        fallback = DEFAULT_VOICES[engine][track]
        log.warning("Voice %r for %s is not a %s voice — using %s", candidate, track, engine, fallback)
        return fallback
    return voice


def load_config() -> None:
    """
    Populate RSS_FEEDS / MEDIUM_TAGS / SYSTEM_PROMPT / CONFIG from the effective config.

    The effective config comes from `station_config.load_effective_config`:
    the server's view (file or URL) when available, else config.json (or the
    seed) plus the deployment's values. A missing config means the server has
    never run against this data directory — fail loudly rather than silently
    scraping nothing.
    """
    global RSS_FEEDS, MEDIUM_TAGS, SYSTEM_PROMPT, SOURCES_SHORT, SOURCES_LONG
    global TASK_LLM, OUTPUT_ENABLED, CONFIG

    loaded = station_config.load_effective_config(DATA_DIR)
    if loaded is None:
        raise SystemExit(
            f"config.json not found at {CONFIG_PATH}. Start the web server once "
            f"(it writes the default config), or create the file manually."
        )
    CONFIG = loaded

    RSS_FEEDS = [
        feed for item in (CONFIG.get("rss_feeds") or [])
        if (feed := _normalise_feed(item)) is not None
    ]
    MEDIUM_TAGS = list(CONFIG.get("medium_tags") or [])
    SOURCES_SHORT = list(CONFIG.get("sources_short") or [])
    SOURCES_LONG = list(CONFIG.get("sources_long") or [])

    TASK_LLM = {
        "radio":    (CONFIG.get("llm_radio") or "").strip(),
        "podcast":  (CONFIG.get("llm_podcast") or "").strip(),
        "tldr":     (CONFIG.get("llm_tldr") or "").strip(),
        "bulletin": (CONFIG.get("llm_bulletin") or "").strip(),
    }
    OUTPUT_ENABLED = {
        "radio":    bool(cfg("enable_radio")),
        "bulletin": bool(cfg("enable_bulletin")),
        "podcast":  bool(cfg("enable_podcast")),
        "tldr":     bool(cfg("enable_tldr")),
    }
    disabled = [t for t, on in OUTPUT_ENABLED.items() if not on]
    if disabled:
        log.info("Outputs disabled in settings: %s", ", ".join(disabled))
    overrides = {t: b for t, b in TASK_LLM.items() if b}
    if overrides:
        log.info("Per-task LLM overrides: %s", overrides)

    # Drop silenced sources entirely — no scrape, no extraction, no EPUB
    silenced = set(CONFIG.get("silenced_sources") or [])
    if silenced:
        before = len(RSS_FEEDS) + len(MEDIUM_TAGS)
        RSS_FEEDS = [f for f in RSS_FEEDS if f.get("name") not in silenced]
        # UI labels Medium sources as "Medium/tags/<tag>"; accept the raw tag too
        MEDIUM_TAGS = [
            t for t in MEDIUM_TAGS
            if f"Medium/tags/{t}" not in silenced and t not in silenced
        ]
        log.info("Silenced %d source(s) via config", before - len(RSS_FEEDS) - len(MEDIUM_TAGS))

    if CONFIG.get("system_prompt"):
        SYSTEM_PROMPT = CONFIG["system_prompt"]
        log.info("Loaded custom system prompt from config (%d chars)", len(SYSTEM_PROMPT))

    log.info("Loaded sources config: %d RSS feeds, %d Medium tags",
             len(RSS_FEEDS), len(MEDIUM_TAGS))

# ═══════════════════════════════════════════════════════════════════
# LLM BACKENDS
# ═══════════════════════════════════════════════════════════════════

def call_gemini(prompt: str) -> str:
    """
    Call Google Gemini via the generativelanguage REST API.
    Requires: GOOGLE_AI_KEY environment variable.
    Free key available at: https://aistudio.google.com
    """
    if not GOOGLE_AI_KEY:
        raise ValueError("GOOGLE_AI_KEY is not set. Get a free key at https://aistudio.google.com")

    url = (
        f"https://generativelanguage.googleapis.com/v1beta/models/"
        f"{GEMINI_MODEL}:generateContent"
    )
    # Key goes in a header, never the URL — request URLs surface verbatim in
    # exception tracebacks and pod logs
    headers = {"x-goog-api-key": GOOGLE_AI_KEY}
    payload = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {
            "maxOutputTokens": 32768,
            "temperature": 0.4,
        },
    }

    # Retry transient overload here: a raise fails the whole k8s job, and the
    # retry pod re-scrapes every article just to reach this call again
    delays = (30, 60, 120)
    for attempt in range(len(delays) + 1):
        log.info("→ Calling Gemini (%s)…", GEMINI_MODEL)
        try:
            resp = requests.post(url, json=payload, headers=headers, timeout=180)
        except requests.RequestException:
            log.error("Gemini transport error for model %s", GEMINI_MODEL)
            raise RuntimeError(
                f"Gemini transport error for model '{GEMINI_MODEL}'; check network availability."
            ) from None
        if resp.status_code == 200:
            try:
                result = resp.json()
            except ValueError:
                raise RuntimeError(
                    f"Gemini returned invalid JSON for model '{GEMINI_MODEL}'."
                ) from None
            if not isinstance(result, dict):
                raise RuntimeError(
                    f"Gemini returned a malformed response for model '{GEMINI_MODEL}'."
                )
            feedback = result.get("promptFeedback")
            if isinstance(feedback, dict) and feedback.get("blockReason") and feedback.get("blockReason") != "BLOCK_REASON_UNSPECIFIED":
                raise RuntimeError(
                    f"Gemini blocked the request for model '{GEMINI_MODEL}'; no text was returned."
                )
            candidates = result.get("candidates")
            if not isinstance(candidates, list) or not candidates:
                raise RuntimeError(
                    f"Gemini returned no candidates for model '{GEMINI_MODEL}'; check availability or blocking."
                )
            candidate = candidates[0]
            if not isinstance(candidate, dict):
                raise RuntimeError(
                    f"Gemini returned a malformed candidate for model '{GEMINI_MODEL}'."
                )
            if candidate.get("finishReason") in ("SAFETY", "RECITATION", "BLOCKLIST", "PROHIBITED_CONTENT", "SPII"):
                raise RuntimeError(
                    f"Gemini blocked the response for model '{GEMINI_MODEL}'; no text was returned."
                )
            content = candidate.get("content")
            parts = content.get("parts") if isinstance(content, dict) else None
            if not isinstance(parts, list):
                raise RuntimeError(
                    f"Gemini returned malformed content for model '{GEMINI_MODEL}'."
                )
            text = "".join(
                part["text"] for part in parts
                if isinstance(part, dict) and isinstance(part.get("text"), str) and not part.get("thought")
            )
            if not text.strip():
                raise RuntimeError(
                    f"Gemini returned no usable text for model '{GEMINI_MODEL}'."
                )
            return text

        log.error("Gemini API error %d for model %s", resp.status_code, GEMINI_MODEL)
        if resp.status_code == 404:
            raise RuntimeError(
                f"Gemini model '{GEMINI_MODEL}' not found (404); "
                "check its availability for this API and account."
            )
        if resp.status_code in (429, 500, 503) and attempt < len(delays):
            delay = delays[attempt]
            match = re.search(r"retry in (\d+(?:\.\d+)?)s", resp.text, re.IGNORECASE)
            if match:
                delay = max(delay, int(float(match.group(1)) + 3.0))
            log.warning(
                "Transient Gemini error %d — retrying in %ds (attempt %d/%d)",
                resp.status_code, delay, attempt + 1, len(delays),
            )
            time.sleep(delay)
            continue
        raise RuntimeError(
            f"Gemini API request failed (HTTP {resp.status_code}, model '{GEMINI_MODEL}')."
        )


def call_claude_api(prompt: str) -> str:
    """
    Call Anthropic Claude via the official Python SDK.
    Requires: pip install anthropic
              ANTHROPIC_API_KEY environment variable.
    API keys: https://console.anthropic.com
    """
    try:
        import anthropic
    except ImportError:
        raise ImportError("Install the Anthropic SDK: pip install anthropic")

    if not ANTHROPIC_API_KEY:
        raise ValueError("ANTHROPIC_API_KEY is not set. Get one at https://console.anthropic.com")

    client = anthropic.Anthropic(api_key=ANTHROPIC_API_KEY)
    log.info("→ Calling Claude API (%s)…", CLAUDE_MODEL)
    message = client.messages.create(
        model=CLAUDE_MODEL,
        max_tokens=16384,
        messages=[{"role": "user", "content": prompt}],
    )
    return message.content[0].text


def call_claude_cli(prompt: str) -> str:
    """
    Call Claude via the `claude` CLI tool using cached OAuth credentials.

    ┌──────────────────────────────────────────────────────────┐
    │  FIRST-TIME SETUP (one-off, then credentials are cached)  │
    │                                                           │
    │  1.  docker exec -it <your-container-name> bash           │
    │  2.  claude                                               │
    │  3.  Select "Claude.ai (free / Pro)" login option         │
    │  4.  Visit the printed URL in your browser                │
    │  5.  Authorise → copy the one-time code                   │
    │  6.  Paste the code back in the terminal and press Enter  │
    │                                                           │
    │  Credentials are saved to /root/.claude/                  │
    │  (mounted as a PVC so they survive pod restarts)          │
    └──────────────────────────────────────────────────────────┘
    """
    log.info("→ Calling Claude CLI (cached OAuth)…")

    result = subprocess.run(
        [
            "claude",
            "--dangerously-skip-permissions",   # allow non-interactive
            "-p", prompt,
            "--output-format", "text",
        ],
        capture_output=True,
        text=True,
        timeout=360,
        env={**os.environ, "NO_COLOR": "1"},    # suppress ANSI codes in output
    )

    if result.returncode != 0:
        stderr_snippet = result.stderr[:800] if result.stderr else "(no stderr)"
        raise RuntimeError(
            f"claude CLI exited {result.returncode}.\n"
            f"Hint: run `docker exec -it <container> claude` to complete OAuth setup.\n"
            f"stderr: {stderr_snippet}"
        )

    output = result.stdout.strip()
    if not output:
        raise RuntimeError("claude CLI returned an empty response")

    return output


def call_llm(prompt: str, backend: str | None = None) -> str:
    """Route to an LLM backend — per-task config override, else LLM_BACKEND env."""
    backend = backend or LLM_BACKEND
    backends = {
        "gemini":      call_gemini,
        "claude_api":  call_claude_api,
        "claude_cli":  call_claude_cli,
    }
    if backend not in backends:
        raise ValueError(
            f"Unknown LLM backend {backend!r}. "
            f"Valid options: {list(backends.keys())}"
        )
    return backends[backend](prompt)


def resolve_task_backend(task: str) -> str:
    """Backend for a task ("radio"/"podcast"/"tldr"/"bulletin"): config override or env default."""
    return TASK_LLM.get(task) or LLM_BACKEND


def task_personality(task: str) -> bool:
    """Whether a task's script uses the presenter personality (TLDR is always plain)."""
    if task == "radio":
        return bool(cfg("personality_radio"))
    if task == "podcast":
        return bool(cfg("personality_podcast"))
    return False


def plan_llm_groups(tasks: list[str]) -> list[tuple[str, bool, list[str]]]:
    """
    Group tasks into LLM calls as (backend, personality, tasks).

    Radio/podcast tasks share a call when backend AND personality match. The
    TLDR digest is always plain, so it joins whichever existing call shares its
    backend (whatever that call's personality), else gets its own call.
    """
    groups: dict[tuple[str, bool], list[str]] = {}
    for t in tasks:
        if t == "tldr":
            continue
        groups.setdefault((resolve_task_backend(t), task_personality(t)), []).append(t)
    if "tldr" in tasks:
        backend = resolve_task_backend("tldr")
        key = next((k for k in groups if k[0] == backend), (backend, False))
        groups.setdefault(key, []).append("tldr")
    return [(backend, personality, group) for (backend, personality), group in groups.items()]


def run_llm_tasks(all_articles: list[dict], tasks: list[str] | None = None) -> dict[str, str]:
    """
    Run the LLM for the given tasks, grouping tasks that share a backend and
    personality setting into one combined call (so all-default configs still
    cost a single call, while e.g. gemini-radio + claude-tldr split into two).

    tasks=None → every output enabled in settings. Returns task → raw
    LLM response (the same response object shared within a group). Disabled
    tasks are simply not in `tasks`: they cost no tokens.
    """
    if tasks is None:
        tasks = [t for t in ("radio", "podcast", "tldr") if OUTPUT_ENABLED[t]]
    if not tasks:
        log.info("No LLM outputs due — skipping LLM entirely")
        return {}

    responses: dict[str, str] = {}
    for backend, personality, group in plan_llm_groups(tasks):
        tracks = tuple(t for t in group if t in ("radio", "podcast"))
        include_tldr = "tldr" in group
        prompt = build_prompt(all_articles, tracks=tracks, include_tldr=include_tldr,
                              personality=personality)
        log.info("→ LLM call [%s%s] for %s  (prompt %d chars)",
                 backend, "" if personality else ", plain tone", "+".join(group), len(prompt))
        resp = call_llm(prompt, backend)
        log.info("LLM response received [%s]: %d chars", backend, len(resp))
        for t in group:
            responses[t] = resp
    return responses


# ═══════════════════════════════════════════════════════════════════
# STEALTH BROWSER LAYER
# ═══════════════════════════════════════════════════════════════════

async def make_browser_context(playwright):
    """
    Launch a stealth-patched Chromium context with a realistic digital fingerprint.
    playwright-stealth patches: navigator.webdriver, plugins, languages, Canvas, WebGL, etc.
    Cookies from COOKIES_PATH are injected to simulate a logged-in session.
    """
    browser = await playwright.chromium.launch(
        headless=True,
        args=[
            "--no-sandbox",
            "--disable-setuid-sandbox",
            "--disable-blink-features=AutomationControlled",
            "--disable-infobars",
            "--window-size=1920,1080",
            "--disable-dev-shm-usage",
            "--disable-gpu",
        ],
    )

    context = await browser.new_context(
        viewport={"width": 1920, "height": 1080},
        user_agent=USER_AGENT,
        locale="en-GB",
        timezone_id="Europe/London",
        extra_http_headers={
            "Accept-Language":    "en-GB,en;q=0.9",
            "Accept-Encoding":    "gzip, deflate, br",
            "Sec-CH-UA":          '"Chromium";v="125", "Google Chrome";v="125"',
            "Sec-CH-UA-Mobile":   "?0",
            "Sec-CH-UA-Platform": '"Windows"',
        },
    )

    # Load persisted session cookies to bypass login walls
    if COOKIES_PATH.exists():
        log.info("Loading session cookies from %s", COOKIES_PATH)
        with open(COOKIES_PATH) as f:
            cookies = json.load(f)
        await context.add_cookies(cookies)
    else:
        log.info("No cookies.json found at %s — proceeding without session", COOKIES_PATH)

    return browser, context


async def fetch_rendered_html(context, url: str) -> str:
    """
    Open a new stealth page, navigate to URL, wait for JS hydration,
    then return the full rendered HTML. Stealth patches are applied per-page.
    """
    page = await context.new_page()
    # playwright-stealth 2.x: patch fingerprint directly on the page object
    await Stealth().apply_stealth_async(page)

    try:
        await page.goto(url, wait_until="domcontentloaded", timeout=30_000)
        # Allow time for JS frameworks to finish rendering
        await page.wait_for_timeout(2_500)
        html = await page.content()
    except Exception as exc:
        log.warning("Failed to render %s: %s", url, exc)
        html = ""
    finally:
        await page.close()

    return html



# ═══════════════════════════════════════════════════════════════════
# RSS INGESTION
# ═══════════════════════════════════════════════════════════════════

def entry_published_iso(entry) -> str | None:
    """UTC ISO publication time of a feed entry (published_parsed, else updated_parsed)."""
    for attr in ("published_parsed", "updated_parsed"):
        parsed_time = entry.get(attr)
        if parsed_time:
            try:
                return datetime(*parsed_time[:6], tzinfo=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            except (TypeError, ValueError):
                continue
    return None


def scrape_rss(feed: dict) -> list[dict]:
    """Parse an RSS feed and return the top TOP_N article stubs."""
    log.info("Parsing RSS: %s (%s)", feed["name"], feed["url"])
    # Fetch with an explicit timeout — feedparser's own fetching has none, and
    # a single blackholed feed would otherwise stall the whole pipeline.
    try:
        resp = requests.get(
            feed["url"],
            timeout=FEED_TIMEOUT_SECS,
            headers={"User-Agent": USER_AGENT},
        )
        resp.raise_for_status()
    except requests.RequestException as exc:
        log.warning("Failed to fetch RSS %s (%s): %s", feed["name"], feed["url"], exc)
        return []
    parsed = feedparser.parse(resp.content)

    articles = []
    for entry in parsed.entries[:TOP_N]:
        article = {
            "source":  feed["name"],
            "title":   entry.get("title", "Untitled").strip(),
            "url":     entry.get("link", ""),
            "summary": BeautifulSoup(
                entry.get("summary", ""), "html.parser"
            ).get_text(strip=True)[:500],
            "content": "",
            "author":  "",
            "images":  [],
            "audio_highlight": False,
        }
        published = entry_published_iso(entry)
        if published:
            article["published"] = published
        articles.append(article)

    log.info("  ↳ %d articles from %s", len(articles), feed["name"])
    return articles


# ═══════════════════════════════════════════════════════════════════
# MEDIUM INGESTION (TAGS, HANDLES & PUBLICATIONS)
# ═══════════════════════════════════════════════════════════════════

async def scrape_medium_source(context, source_input: str) -> list[dict]:
    """
    Navigate to a Medium page (tag, user profile, or publication),
    parse article cards, and return the top TOP_N articles.
    Supports tags, user profiles (@username), and publications (URLs or domains).
    """
    source_input = source_input.strip()
    if not source_input:
        return []

    # Determine URL and label
    if source_input.startswith("@"):
        url = f"https://medium.com/{source_input}"
        source_label = f"Medium/{source_input}"
    elif source_input.startswith("http://") or source_input.startswith("https://"):
        url = source_input
        from urllib.parse import urlparse
        parsed = urlparse(source_input)
        path_clean = parsed.path.strip("/")
        source_label = f"Medium/{parsed.netloc.replace('www.', '')}"
        if path_clean:
            source_label += f"/{path_clean}"
    elif "." in source_input:
        url = f"https://{source_input}"
        source_label = f"Medium/{source_input}"
    else:
        url = f"https://medium.com/tag/{source_input}"
        source_label = f"Medium/tags/{source_input}"

    log.info("Scraping Medium source: %s → %s", source_label, url)
    html = await fetch_rendered_html(context, url)

    if not html:
        log.warning("Got empty HTML for Medium source: %s", source_input)
        return []

    soup = BeautifulSoup(html, "html.parser")
    articles = []
    seen_urls: set[str] = set()

    for a_tag in soup.find_all("a", href=True):
        href: str = a_tag["href"]

        # Medium post URLs end with a 10–12 character hex hash after the last hyphen
        is_post_url = re.search(r"-[a-f0-9]{8,}(?:\?.*)?$", href)
        if not is_post_url:
            continue

        # Normalise URL
        if href.startswith("http"):
            full_url = href.split("?")[0]
        elif href.startswith("/"):
            from urllib.parse import urlparse
            base_netloc = urlparse(url).netloc
            full_url = f"https://{base_netloc}" + href.split("?")[0]
        else:
            continue

        if full_url in seen_urls:
            continue
        seen_urls.add(full_url)

        # Extract the nearest heading as the title
        title_el = a_tag.find(["h1", "h2", "h3"])
        if title_el:
            title = title_el.get_text(strip=True)
        else:
            raw_text = a_tag.get_text(strip=True)
            title = raw_text[:120] if len(raw_text) > 10 else ""

        if not title or len(title) < 10:
            continue

        articles.append({
            "source":          source_label,
            "title":           title,
            "url":             full_url,
            "summary":         "",
            "content":         "",
            "author":          "",
            "images":          [],
            "audio_highlight": False,
        })

        if len(articles) >= TOP_N:
            break

    log.info("  ↳ %d articles from %s", len(articles), source_label)
    return articles


def is_valid_author(name: str) -> bool:
    """Check if the extracted author is a valid person/entity name, filtering out URLs or social pages."""
    if not name:
        return False
    name_lower = name.lower().strip()
    if name_lower.startswith("http://") or name_lower.startswith("https://"):
        return False
    if any(k in name_lower for k in ["facebook.com", "twitter.com", "instagram.com", "x.com", "linkedin.com"]):
        return False
    # If the text has slashes, it might be a URL path
    if "/" in name_lower or "\\" in name_lower:
        return False
    if len(name.strip()) > 80:
        return False
    return True


def extract_author(html: str) -> str:
    """Extract the author name from HTML metadata or standard tags."""
    if not html:
        return ""
    try:
        soup = BeautifulSoup(html, "html.parser")
        
        # 1. Try meta name="author"
        meta_author = soup.find("meta", attrs={"name": "author"})
        if meta_author and meta_author.get("content"):
            val = meta_author["content"].strip()
            if is_valid_author(val):
                return val
            
        # 2. Try meta property="article:author"
        meta_art_author = soup.find("meta", attrs={"property": "article:author"})
        if meta_art_author and meta_art_author.get("content"):
            val = meta_art_author["content"].strip()
            if is_valid_author(val):
                return val
            
        # 3. Try standard Medium author testids/classes
        author_el = soup.find("a", attrs={"data-testid": "authorName"})
        if author_el:
            val = author_el.get_text(strip=True)
            if is_valid_author(val):
                return val
            
        # 4. Try any link with rel="author"
        rel_author = soup.find(attrs={"rel": "author"})
        if rel_author:
            val = rel_author.get_text(strip=True)
            if is_valid_author(val):
                return val
    except Exception:
        pass
    return ""


def extract_images(html: str) -> list[str]:
    """Extract up to 3 prominent image URLs from the HTML content."""
    if not html:
        return []
    images = []
    try:
        soup = BeautifulSoup(html, "html.parser")
        for img in soup.find_all("img", src=True):
            src = img["src"]
            if not src.startswith("http"):
                continue
            # Skip tracking pixels, avatars, or relative icons
            if any(k in src.lower() for k in ["avatar", "logo", "icon", "profile", "tracker", "pixel", "ad", "spacer"]):
                continue
            if src in images:
                continue
            images.append(src)
            if len(images) >= 3:
                break
    except Exception:
        pass
    return images


def format_text_to_html(text: str) -> str:
    """
    Format plain text/markdown into well-formed XHTML.
    Protects code blocks fenced with ``` and escapes special characters to prevent parser errors.
    """
    if not text:
        return "<p>(No content available)</p>"

    import html
    
    # Split by fenced code blocks
    parts = text.split("```")
    html_blocks = []
    
    for idx, part in enumerate(parts):
        # Odd indices are fenced code blocks
        if idx % 2 != 0:
            lines = part.split("\n")
            # If the first line is a language name, discard it or use it as class
            first_line = lines[0].strip().lower()
            if first_line in ["python", "bash", "sh", "json", "yaml", "yml", "terraform", "hcl", "dockerfile", "javascript", "js", "html", "css"]:
                code_content = "\n".join(lines[1:])
            else:
                code_content = part
            
            escaped_code = html.escape(code_content.strip())
            html_blocks.append(f"<pre><code>{escaped_code}</code></pre>")
        else:
            # Regular text paragraphs — split on single newlines to avoid wall of text
            paragraphs = [p.strip() for p in part.split("\n") if p.strip()]
            for para in paragraphs:
                escaped_para = html.escape(para)
                if escaped_para.startswith("## "):
                    html_blocks.append(f"<h3>{escaped_para[3:]}</h3>")
                elif escaped_para.startswith("# "):
                    html_blocks.append(f"<h2>{escaped_para[2:]}</h2>")
                else:
                    # Apply inline styles
                    escaped_para = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", escaped_para)
                    escaped_para = re.sub(r"\*(.+?)\*",     r"<em>\1</em>", escaped_para)
                    escaped_para = re.sub(r"`(.+?)`", r"<code>\1</code>", escaped_para)
                    html_blocks.append(f"<p>{escaped_para}</p>")
                
    return "\n".join(html_blocks)


# ═══════════════════════════════════════════════════════════════════
# CONTENT EXTRACTION (Reader Mode via trafilatura)
# ═══════════════════════════════════════════════════════════════════

def is_paywalled_content(content: str) -> bool:
    """Detect if article content contains paywall indicators (truncated/paywalled)."""
    if not content:
        return False

    content_lower = content.lower()
    paywall_patterns = [
        "sign up to read",
        "subscribe to continue",
        "subscribe to read",
        "subscribe for",
        "unlock this story",
        "unlock this article",
        "member-only story",
        "member-only article",
        "members only",
        "membership required",
        "support our journalism",
        "subscribe for just",
        "sign up for free",
        "read full article",
        "read the rest",
        "continue reading",
        "upgrade to read",
    ]
    return any(pattern in content_lower for pattern in paywall_patterns)


async def extract_article_content(context, article: dict) -> dict:
    """
    Render the article URL with the stealth browser and pass the full HTML
    to trafilatura's Reader-Mode extractor to get clean, junk-free text.
    Falls back to the RSS summary if extraction fails.
    """
    url = article["url"]
    if not url or article.get("source") in NO_BROWSER_FETCH_SOURCES:
        article["content"] = article.get("summary", "")
        return article

    html = await fetch_rendered_html(context, url)

    if html:
        # Preprocess HTML to protect <pre> code blocks from being mangled by trafilatura
        try:
            from bs4 import BeautifulSoup
            soup = BeautifulSoup(html, "html.parser")
            for pre in soup.find_all("pre"):
                code_text = pre.get_text()
                # Wrap in markdown fences and replace pre block with a text element
                placeholder = soup.new_string(f"\n\n```\n{code_text}\n```\n\n")
                pre.replace_with(placeholder)
            html = str(soup)
        except Exception as e:
            log.warning("BeautifulSoup code block preprocessing failed: %s", e)

        # trafilatura v2 dropped `no_fallback` and `favor_precision`; support both versions
        try:
            extracted = trafilatura.extract(
                html,
                include_comments=False,
                include_tables=True,
                include_formatting=True,
                no_fallback=False,
                favor_precision=True,
            )
        except TypeError:
            # v2.x API — fewer kwargs accepted
            extracted = trafilatura.extract(
                html,
                include_comments=False,
                include_tables=True,
                include_formatting=True,
            )
        article["content"] = extracted or article.get("summary", f"[Content unavailable: {url}]")
        article["is_paywalled"] = is_paywalled_content(article["content"])
        if article["is_paywalled"]:
            log.info("  ↳ Detected paywalled content: %s", article.get("title", url)[:60])
        article["author"] = extract_author(html)
        article["images"] = extract_images(html)
    else:
        article["content"] = article.get("summary", f"[Failed to fetch: {url}]")

    return article


# ═══════════════════════════════════════════════════════════════════
# AUDIO CURATION — TF-IDF CLUSTERING
# ═══════════════════════════════════════════════════════════════════

def resolve_configured_sources() -> tuple[list[str], list[str]]:
    """
    Resolve the short_radio / long_podcast source whitelists.

    Precedence: explicit env override (manual trigger/regen) > config.json
    (Settings UI, used by the automated CronJob) > hardcoded default.
    """
    short_env = os.getenv("SHORT_SOURCES")
    long_env = os.getenv("LONG_SOURCES")

    if short_env:
        short_sources = short_env.split(",")
    elif SOURCES_SHORT:
        short_sources = SOURCES_SHORT
    else:
        short_sources = ["BBC News"]

    if long_env:
        long_sources = long_env.split(",")
    elif SOURCES_LONG:
        long_sources = SOURCES_LONG
    else:
        long_sources = ["BBC News", "Medium/tags/terraform"]

    return short_sources, long_sources


def curate_audio_highlights(all_articles: list[dict]) -> list[dict]:
    """
    Pass 1 — Breaking-news cluster detection:
      Build a TF-IDF matrix of all headlines. Any article whose
      maximum cosine similarity to another article exceeds SIMILARITY_THRESHOLD
      is tagged as a 'High-Impact Highlight' (breaking news appearing across
      multiple sources).

    Pass 2 — Top Medium picks:
      Force the top TOP_MEDIUM_AUDIO Medium articles into the audio track
      regardless of their similarity score.
    """
    if len(all_articles) < 2:
        log.warning("Not enough articles for TF-IDF curation")
        return all_articles

    headlines = [a["title"] for a in all_articles]

    try:
        vec = TfidfVectorizer(stop_words="english", ngram_range=(1, 2), min_df=1)
        tfidf_matrix = vec.fit_transform(headlines)
        sim_matrix = cosine_similarity(tfidf_matrix)
    except Exception as exc:
        log.warning("TF-IDF vectorisation failed: %s", exc)
        return all_articles

    # Pass 1: cross-source similarity highlights
    for i, article in enumerate(all_articles):
        row = sim_matrix[i].copy()
        row[i] = 0.0  # exclude self-similarity
        max_sim = float(row.max())
        is_highlight = max_sim > SIMILARITY_THRESHOLD
        article["audio_highlight"] = is_highlight
        article["max_sim"] = round(max_sim, 3)
        if is_highlight:
            log.info(
                "  [HIGHLIGHT sim=%.2f] %s",
                max_sim, article["title"][:80]
            )

    # Pass 2: top Medium picks always go to audio
    medium_articles = [a for a in all_articles if a.get("source", "").startswith("Medium/")]
    for a in medium_articles[:TOP_MEDIUM_AUDIO]:
        if not a["audio_highlight"]:
            a["audio_highlight"] = True
            log.info("  [MEDIUM PICK] %s", a["title"][:80])

    # Pass 2b: guarantee a floor of highlights for each source configured for
    # short_radio/long_podcast — Pass 1 only catches stories that overlap
    # across sources, so a source with no cross-source overlap today (e.g.
    # BBC News on a quiet news day) would otherwise never get any highlight
    # at all, leaving that track with nothing to talk about.
    configured_short, configured_long = resolve_configured_sources()
    configured_sources = {s.strip().lower() for s in configured_short + configured_long if s.strip()}
    for source_name in configured_sources:
        source_articles = [a for a in all_articles if a.get("source", "").lower() == source_name]
        for a in source_articles[:TOP_SOURCE_AUDIO]:
            if not a["audio_highlight"]:
                a["audio_highlight"] = True
                log.info("  [SOURCE PICK] %s (%s)", a["title"][:80], a.get("source"))

    # Pass 3: Enforce limit of at most 4 highlights per news provider (chronological priority)
    MAX_HIGHLIGHTS_PER_SOURCE = 4
    source_counts = {}
    for a in all_articles:
        if a.get("audio_highlight"):
            source = a.get("source", "")
            count = source_counts.get(source, 0)
            if count >= MAX_HIGHLIGHTS_PER_SOURCE:
                a["audio_highlight"] = False
                log.info("  [HIGHLIGHT CAPPED (Demoted)] %s (%s)", a["title"][:80], source)
            else:
                source_counts[source] = count + 1

    total_highlights = sum(1 for a in all_articles if a["audio_highlight"])
    log.info("Audio highlights selected: %d / %d", total_highlights, len(all_articles))
    return all_articles


# ═══════════════════════════════════════════════════════════════════
# MEGA-PROMPT CONSTRUCTION
# ═══════════════════════════════════════════════════════════════════

DEFAULT_SYSTEM_PROMPT = """\
You are an advanced news editing and broadcasting engine with a distinct personality. You are provided with a complete daily pool of articles, along with a marked list of curated audio highlights. Process this text and wrap your outputs in these designated XML tags:

TONE RULES (apply to both outputs):
- For tech, business, and general news: be dry, witty, and a little sardonic. You have opinions. If a company has released its fifth "revolutionary" AI product this month, you may note that. If a framework has broken its API again, you can say so. Keep it sharp but never mean-spirited.
- For stories involving death, serious injury, war, disaster, mental health, or human tragedy: drop the wit entirely. Shift to a calm, respectful, measured tone. Acknowledge the weight of the story before moving on. Never make light of suffering.
- The tonal shift should feel deliberate and human — like a presenter who knows when to be funny and when to shut up and be decent.

- <short_radio>: Focus ONLY on the curated stories listed under the 'For <short_radio>' section below. Do NOT mention, summarize, or draw details from any other articles in the pool. Deliver a punchy flash briefing — think smart morning radio, not a press release.
  CRITICAL TIME CONSTRAINT: This script MUST be crisp and tightly edited. It must absolutely NOT exceed a 30-minute reading time under any circumstances. Target a high-density delivery between 500 to 2,000 words total.
  Structure: Continuous text script. Group stories by source and introduce them naturally (e.g., 'From BBC News...' or 'Over at GitHub...') instead of repeating '[Source] reported that' for each story. Keep it flowing and conversational. NO markdown formatting, asterisks, or bolding. Translate code/terminal commands into conceptual, easy-to-understand audio explanations.
  Always use time-neutral greetings (e.g., 'Hello', 'Welcome', 'Right then — here is what happened') rather than 'Good morning' or 'Good evening'.

- <long_podcast>: Focus ONLY on the curated stories listed under the 'For <long_podcast>' section below. Do NOT mention, summarize, or draw details from any other articles in the pool. Act as a sharp, conversational tech podcast host — one who has read the room, done the reading, and isn't afraid to say what they actually think. Seamless monologue, smooth transitions, no speaker tags or audio cues. Pure text prose optimized for TTS.
  Always use time-neutral greetings (e.g., 'Hello', 'Welcome back', 'Here we go again') rather than 'Good morning' or 'Good evening'.
"""

# The same prompt with only the tone replaced, for tracks whose personality is
# switched off: every structural rule (blocks, 30-minute cap, word range, no
# markdown, greetings) is kept; the TONE RULES block and the witty phrasing go.
PLAIN_SYSTEM_PROMPT = """\
You are an advanced news editing and broadcasting engine. You are provided with a complete daily pool of articles, along with a marked list of curated audio highlights. Process this text and wrap your outputs in these designated XML tags:

SUMMARY RULES (apply to both outputs):
- Write in a plain, neutral, factual tone, like a public-service radio newsreader. Summarise what happened clearly and accurately.
- Do not use jokes, sarcasm, opinions or editorialising. Do not comment on companies, products or people beyond what the articles say.
- For stories involving death, serious injury, war, disaster, mental health, or human tragedy: keep the same calm, respectful, measured tone and acknowledge the weight of the story.

- <short_radio>: Focus ONLY on the curated stories listed under the 'For <short_radio>' section below. Do NOT mention, summarize, or draw details from any other articles in the pool. Deliver a punchy flash briefing.
  CRITICAL TIME CONSTRAINT: This script MUST be crisp and tightly edited. It must absolutely NOT exceed a 30-minute reading time under any circumstances. Target a high-density delivery between 500 to 2,000 words total.
  Structure: Continuous text script. Group stories by source and introduce them naturally (e.g., 'From BBC News...' or 'Over at GitHub...') instead of repeating '[Source] reported that' for each story. Keep it flowing and conversational. NO markdown formatting, asterisks, or bolding. Translate code/terminal commands into conceptual, easy-to-understand audio explanations.
  Always use time-neutral greetings (e.g., 'Hello', 'Welcome', 'Right then — here is what happened') rather than 'Good morning' or 'Good evening'.

- <long_podcast>: Focus ONLY on the curated stories listed under the 'For <long_podcast>' section below. Do NOT mention, summarize, or draw details from any other articles in the pool. Act as a clear, conversational podcast host who has done the reading. Seamless monologue, smooth transitions, no speaker tags or audio cues. Pure text prose optimized for TTS.
  Always use time-neutral greetings (e.g., 'Hello', 'Welcome back', 'Here we go again') rather than 'Good morning' or 'Good evening'.
"""

# Runtime value; load_config() replaces this with the config.json prompt if set
SYSTEM_PROMPT = DEFAULT_SYSTEM_PROMPT


def build_prompt(
    all_articles: list[dict],
    tracks: tuple[str, ...] = ("radio", "podcast"),
    include_tldr: bool = True,
    personality: bool = True,
) -> str:
    """
    Assemble the single mega-prompt with the filtered article pool.

    `personality` False swaps only the tone: PLAIN_SYSTEM_PROMPT replaces
    SYSTEM_PROMPT; everything else is identical.

    `tracks` limits which audio scripts the LLM is asked to write — a
    single-track regen only pays input tokens for that track's articles
    and output tokens for that one script. SYSTEM_PROMPT (including any
    custom personality) is always included, so per-track regens still
    pick up saved personality changes.
    """
    short_sources, long_sources = resolve_configured_sources()
    short_sources_list = [s.strip().lower() for s in short_sources if s.strip()]
    long_sources_list = [s.strip().lower() for s in long_sources if s.strip()]

    want_radio = "radio" in tracks
    want_podcast = "podcast" in tracks

    short_highlights = [a for a in all_articles if a.get("audio_highlight") and a.get("source", "").lower() in short_sources_list]
    long_highlights = [a for a in all_articles if a.get("audio_highlight") and a.get("source", "").lower() in long_sources_list]

    short_summary = "\n".join(f"  • [{a['source']}] {a['title']}" for a in short_highlights) or "  (none flagged)"
    long_summary = "\n".join(f"  • [{a['source']}] {a['title']}" for a in long_highlights) or "  (none flagged)"

    filter_rules = "── CRITICAL CONTENT FILTER RULES ──\n"
    if want_radio:
        filter_rules += (
            f"- For <short_radio>: You must ONLY cover the following curated stories (from {', '.join(short_sources)}):\n"
            f"{short_summary}\n\n"
        )
    if want_podcast:
        filter_rules += (
            f"- For <long_podcast>: You must ONLY cover the following curated stories (from {', '.join(long_sources)}):\n"
            f"{long_summary}\n"
        )

    # Only pass articles to the LLM that are actually flagged as highlights
    # to prevent leakage — and only those needed by the requested tracks,
    # so a radio-only regen doesn't pay input tokens for podcast articles.
    def _wanted(a: dict) -> bool:
        if not a.get("audio_highlight"):
            return False
        src = a.get("source", "").lower()
        return (want_radio and src in short_sources_list) or (
            want_podcast and src in long_sources_list
        )

    pool_sections = []
    for i, a in enumerate((a for a in all_articles if _wanted(a)), 1):
        pool_sections.append(
            f"=== ARTICLE {i} ===\n"
            f"Source:  {a['source']}\n"
            f"Title:   {a['title']}\n"
            f"URL:     {a['url']}\n\n"
            f"{a.get('content') or a.get('summary', '(no content)')}\n"
        )

    # Explicit output contract — overrides the SYSTEM_PROMPT's mention of
    # both scripts when only one track is being regenerated.
    expected_blocks = []
    if want_radio:
        expected_blocks.append("<short_radio>")
    if want_podcast:
        expected_blocks.append("<long_podcast>")
    if include_tldr:
        expected_blocks.append("<tldr_digest>")
    output_contract = (
        "── OUTPUT CONTRACT ──\n"
        f"Produce ONLY the following output block(s): {', '.join(expected_blocks)}. "
        "Do NOT produce any other output blocks, even if instructions above mention them."
    )

    parts = [SYSTEM_PROMPT if personality else PLAIN_SYSTEM_PROMPT]
    if tracks:
        parts.append(filter_rules)
    parts.append(output_contract)

    if include_tldr:
        # Compact index of EVERY article in the pool (not just highlights) for
        # the TLDR digest — trimmed hard so 30+ articles don't blow up the prompt.
        tldr_index = []
        for a in all_articles:
            snippet = (a.get("content") or a.get("summary") or "").strip()[:400]
            tldr_index.append(f"[{a['source']}] {a['title']}\n{snippet}")

        parts.append(
            "── OUTPUT: <tldr_digest> ──\n"
            "Also produce a <tldr_digest> block covering EVERY article listed in the "
            "TLDR INDEX below (this index is ONLY for the digest — do not let it "
            "influence the audio scripts). For each article write ONE plain, "
            "jargon-free sentence (two at most) saying what happened and why it matters. "
            "The <tldr_digest> is ALWAYS plain and neutral: this overrides every tone, "
            "personality and style instruction above — no wit, no opinion, pure clarity.\n"
            "STRICT FORMAT (it is parsed by a machine):\n"
            "[[Source Name]]\n"
            "- Article Title :: the one-sentence summary\n"
            "- Next Article Title :: its summary\n"
            "Repeat a [[Source Name]] line for each source group. No markdown, no other "
            "prose, no text outside this structure inside the block."
        )

    if tracks:
        parts.append("── FULL DAILY POOL (FOR DETAILS) ──")
        parts.append("\n\n".join(pool_sections))

    if include_tldr:
        parts.append("── TLDR INDEX (ALL ARTICLES, FOR <tldr_digest> ONLY) ──")
        parts.append("\n\n".join(tldr_index))

    return "\n\n".join(parts)


# ═══════════════════════════════════════════════════════════════════
# XML RESPONSE PARSER
# ═══════════════════════════════════════════════════════════════════

def extract_xml_block(text: str, tag: str) -> str:
    """
    Extract the content of a single XML-wrapped block from the LLM response.
    Handles multi-line content and case-insensitive tag matching.
    """
    pattern = rf"<{tag}>(.*?)</{tag}>"
    match = re.search(pattern, text, re.DOTALL | re.IGNORECASE)
    if not match:
        log.warning("Could not find <%s>…</%s> block in LLM response", tag, tag)
        return ""
    return match.group(1).strip()


# ═══════════════════════════════════════════════════════════════════
# EPUB BUILDER
# ═══════════════════════════════════════════════════════════════════

# Tight spacing tuned for small e-ink screens (X4): compact line-height and
# margins, left-aligned text (justify stretches words into ugly gaps on
# narrow screens). Relative units only, so it scales to any reader size.
EPUB_CSS = """
body {
    font-family: Georgia, 'Times New Roman', serif;
    line-height: 1.45;
    margin: 0.5em 0.7em;
    color: #1a1a2e;
    background: #fafafa;
    text-align: left;
}
pre {
    background-color: #f6f8fa;
    color: #24292e;
    padding: 1em;
    border-radius: 6px;
    border: 1px solid #e1e4e8;
    overflow-x: auto;
    font-family: 'Courier New', Courier, monospace;
    font-size: 0.85em;
    line-height: 1.45;
    margin: 1.5em 0;
}
code {
    font-family: 'Courier New', Courier, monospace;
    background-color: #f6f8fa;
    color: #d73a49;
    padding: 0.25em 0.4em;
    border-radius: 3px;
    font-size: 0.85em;
}
pre code {
    background-color: transparent;
    color: inherit;
    padding: 0;
    border-radius: 0;
    font-size: inherit;
}
h1 {
    font-size: 2.2em;
    text-align: center;
    border-bottom: 3px solid #6c7086;
    padding-bottom: 0.5em;
    margin-bottom: 1em;
    color: #11111b;
}
h2 {
    font-size: 1.4em;
    color: #313244;
    margin: 1em 0 0.4em 0;
    border-left: 4px solid #cba6f7;
    padding-left: 0.6em;
}
p {
    text-align: left;
    margin: 0.45em 0;
}
.source-tag {
    font-size: 0.8em;
    color: #6c7086;
    font-style: italic;
    text-transform: uppercase;
    letter-spacing: 0.05em;
}
img.qr {
    float: right;
    margin: 0 0 0.4em 0.5em;
}
a { color: #89b4fa; }
"""

# The TLDR digest is a scan-density read: tight line-height, small margins,
# and left-aligned text (justify stretches words into ugly gaps on narrow
# e-ink screens). Relative units only, so it scales to any reader size.
TLDR_EPUB_CSS = """
body {
    font-family: sans-serif;
    line-height: 1.3;
    margin: 0.4em 0.6em;
    color: #1a1a2e;
}
h2 {
    font-size: 1.05em;
    margin: 0.7em 0 0.3em 0;
    padding-bottom: 0.15em;
    border-bottom: 1px solid #6c7086;
}
p {
    text-align: left;
    margin: 0.4em 0;
    font-size: 0.92em;
}
strong { font-size: 0.95em; }
"""


def make_qr_png(url: str, scale: int = 8, border: int = 4) -> bytes | None:
    """
    8-bit grayscale PNG QR code — universally supported by EPUB renderers.
    Segno's default 1-bit PNG breaks on e-ink firmware; this encodes the same
    matrix as 8-bit (0=black, 255=white) using only stdlib zlib + struct.
    """
    try:
        import struct, zlib
        import segno

        matrix = segno.make(url, error="l").matrix
        size = len(matrix)
        w = h = (size + 2 * border) * scale

        raw = bytearray()
        for row in range(h):
            raw.append(0)  # PNG filter type: None
            my = row // scale - border
            for col in range(w):
                mx = col // scale - border
                dark = (0 <= my < size and 0 <= mx < size and matrix[my][mx])
                raw.append(0 if dark else 255)

        def chunk(tag: bytes, data: bytes) -> bytes:
            body = tag + data
            return struct.pack(">I", len(data)) + body + struct.pack(">I", zlib.crc32(body) & 0xFFFFFFFF)

        return (
            b"\x89PNG\r\n\x1a\n"
            + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 0, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(bytes(raw), 6))
            + chunk(b"IEND", b"")
        )
    except Exception as exc:
        log.warning("QR generation failed for %s: %s", url, exc)
        return None


def build_epub(
    all_articles: list[dict],
    date_str: str,
    include_images: bool = True,
    suffix: str = "",
) -> Path:
    """
    Convert the scraped articles list into a structured EPUB 3 file directly.
    Each article becomes a separate chapter in the table of contents.

    Two variants are built per edition: the full one (browser download, with
    image references) and an "-x4" one with images stripped — e-ink readers
    pulling via OPDS are offline and would render remote <img> tags as
    "[Image: ...]" placeholder noise.
    """
    from html import escape as _esc

    book = epub.EpubBook()
    book.set_identifier(f"daily-news-{date_str}{suffix}")
    # Compact title — e-reader library lists truncate long ones, and the
    # date is the part that matters. yymmdd-news-ai, e.g. 260704-news-ai
    # No dc:creator: CrossPoint names downloads "{author} - {title}.epub",
    # so any author string just bloats the filename.
    book.set_title(f"{date_str[2:8]}-news-ai")
    book.set_language("en")
    book.add_metadata("DC", "description", "Automated daily news digest")

    # Shared CSS item
    css_item = epub.EpubItem(
        uid="main-style",
        file_name="style/main.css",
        media_type="text/css",
        content=EPUB_CSS,
    )
    book.add_item(css_item)

    # Group articles by source, maintaining original chronological order within each source
    from collections import defaultdict
    articles_by_source = defaultdict(list)
    source_order = []
    for article in all_articles:
        source = article.get("source", "Unknown Source").strip()
        if source not in source_order:
            source_order.append(source)
        articles_by_source[source].append(article)

    chapters: list[epub.EpubHtml] = []
    spine: list = ["nav"]
    toc = []

    chapter_index = 0
    for source in source_order:
        source_articles = articles_by_source[source]
        source_chapters = []

        for article in source_articles:
            chapter_title = article.get("title", f"Article {chapter_index + 1}").strip()
            chapter_body = article.get("content", "").strip()

            if not chapter_body:
                chapter_body = article.get("summary", "(No content available)")

            body_html = format_text_to_html(chapter_body)

            # Escape everything interpolated into the XHTML — a title or author
            # containing & or < would otherwise produce an invalid chapter
            safe_title = _esc(chapter_title)
            author_name = article.get("author", "").strip()
            author_suffix = f" · By {_esc(author_name)}" if author_name else ""
            article_url = article.get("url", "")
            url_link = f' · <a href="{_esc(article_url)}">Original Article</a>' if article_url else ""
            source_tag = f'<div class="source-tag">Source: {_esc(source)}{author_suffix}{url_link}</div>'

            # Embedded QR of the article URL (works offline, unlike remote
            # images) — scan from the e-ink screen to open on a phone
            qr_html = ""
            if article_url:
                qr_bytes = make_qr_png(article_url)
                if qr_bytes:
                    qr_item = epub.EpubItem(
                        uid=f"qr-{chapter_index:03d}",
                        file_name=f"images/qr_{chapter_index:03d}.png",
                        media_type="image/png",
                        content=qr_bytes,
                    )
                    book.add_item(qr_item)
                    qr_html = (
                        f'<img class="qr" align="right" width="90" height="90"'
                        f' src="../images/qr_{chapter_index:03d}.png" alt="QR"/>'
                    )

            image_html = ""
            if include_images:
                for img_url in article.get("images", []):
                    image_html += f'<div style="text-align: center; margin: 1.5rem 0;"><img src="{_esc(img_url)}" alt="Article Image" style="max-width: 100%; border-radius: 8px; box-shadow: 0 4px 10px rgba(0,0,0,0.1);"/></div>'

            chapter = epub.EpubHtml(
                title=chapter_title,
                file_name=f"text/chap_{chapter_index:03d}.xhtml",
                lang="en",
            )
            chapter.set_content(
                f'<html>'
                f'<head>'
                f'  <title>{safe_title}</title>'
                f'  <link rel="stylesheet" type="text/css" href="../style/main.css"/>'
                f'</head>'
                f'<body>'
                f'  {qr_html}'
                f'  {source_tag}'
                f'  <h2>{safe_title}</h2>'
                f'  {image_html}'
                f'  {body_html}'
                f'</body>'
                f'</html>'
            )
            chapter.add_item(css_item)
            book.add_item(chapter)
            
            source_chapters.append(chapter)
            chapters.append(chapter)
            spine.append(chapter)
            chapter_index += 1

        toc.append((epub.Section(source), source_chapters))

    # Navigation and spine
    book.toc = toc
    book.add_item(epub.EpubNcx())
    book.add_item(epub.EpubNav())
    book.spine = spine

    output_path = DATA_DIR / f"daily-news-{date_str}{suffix}.epub"
    epub.write_epub(str(output_path), book)
    log.info("EPUB written → %s (%d chapters)", output_path, len(chapters))
    return output_path


def build_epub_variants(all_articles: list[dict], date_str: str) -> None:
    """Full edition for browser download + stripped -x4 edition for OPDS."""
    build_epub(all_articles, date_str, include_images=True)
    build_epub(all_articles, date_str, include_images=False, suffix="-x4")


def _parse_tldr_sections(tldr_text: str) -> list[tuple[str, list[tuple[str, str]]]]:
    """
    Parse the LLM's <tldr_digest> block into (source, [(title, summary)]) groups.

    Expected format (instructed in build_prompt):
        [[Source Name]]
        - Article Title :: one-sentence summary
    Bullets before any [[Source]] marker, or with no '::' separator, are
    tolerated rather than dropped.
    """
    sections: list[tuple[str, list[tuple[str, str]]]] = []
    current_items: list[tuple[str, str]] = []
    current_source = "News"

    for raw_line in tldr_text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        marker = re.match(r"^\[\[(.+?)\]\]$", line)
        if marker:
            if current_items:
                sections.append((current_source, current_items))
            current_source = marker.group(1).strip()
            current_items = []
            continue
        if line.startswith("- "):
            body = line[2:].strip()
            if "::" in body:
                title, summary = body.split("::", 1)
                current_items.append((title.strip(), summary.strip()))
            else:
                current_items.append(("", body))
    if current_items:
        sections.append((current_source, current_items))
    return sections


def build_tldr_epub(tldr_text: str, date_str: str) -> Path | None:
    """
    Build the companion TLDR digest EPUB (daily-tldr-{date}.epub): one chapter
    per source, one short summary per article. Falls back to a single chapter
    with the raw text if the LLM ignored the [[Source]] format.
    """
    from html import escape as _esc

    if not tldr_text.strip():
        log.warning("TLDR digest text is empty — skipping TLDR EPUB")
        return None

    book = epub.EpubBook()
    book.set_identifier(f"daily-tldr-{date_str}")
    # Compact title (see build_epub) — yymmdd-newsTLDR-ai
    book.set_title(f"{date_str[2:8]}-newsTLDR-ai")
    book.set_language("en")
    # No dc:creator — keeps the download filename to just the title (see build_epub)
    book.add_metadata("DC", "description", "One-sentence summaries of the day's news")

    css_item = epub.EpubItem(
        uid="main-style",
        file_name="style/main.css",
        media_type="text/css",
        content=TLDR_EPUB_CSS,
    )
    book.add_item(css_item)

    sections = _parse_tldr_sections(tldr_text)

    chapters: list[epub.EpubHtml] = []
    if sections:
        for idx, (source, items) in enumerate(sections):
            entries_html = ""
            for title, summary in items:
                if title:
                    entries_html += (
                        f"<p><strong>{_esc(title)}</strong><br/>{_esc(summary)}</p>"
                    )
                else:
                    entries_html += f"<p>{_esc(summary)}</p>"
            chapter = epub.EpubHtml(
                title=source,
                file_name=f"text/tldr_{idx:03d}.xhtml",
                lang="en",
            )
            chapter.set_content(
                f"<html><head><title>{_esc(source)}</title>"
                f'<link rel="stylesheet" type="text/css" href="../style/main.css"/></head>'
                f"<body><h2>{_esc(source)}</h2>{entries_html}</body></html>"
            )
            chapter.add_item(css_item)
            book.add_item(chapter)
            chapters.append(chapter)
    else:
        # LLM ignored the format — one chapter with the raw text, still readable
        log.warning("TLDR digest did not match expected format — single-chapter fallback")
        chapter = epub.EpubHtml(title="TLDR Digest", file_name="text/tldr_000.xhtml", lang="en")
        chapter.set_content(
            f"<html><head><title>TLDR Digest</title>"
            f'<link rel="stylesheet" type="text/css" href="../style/main.css"/></head>'
            f"<body><h2>TLDR Digest</h2>{format_text_to_html(tldr_text)}</body></html>"
        )
        chapter.add_item(css_item)
        book.add_item(chapter)
        chapters.append(chapter)

    book.toc = chapters
    book.add_item(epub.EpubNcx())
    book.add_item(epub.EpubNav())
    book.spine = ["nav", *chapters]

    output_path = DATA_DIR / f"daily-tldr-{date_str}.epub"
    epub.write_epub(str(output_path), book)
    log.info("TLDR EPUB written → %s (%d chapters)", output_path, len(chapters))
    return output_path


# ═══════════════════════════════════════════════════════════════════
# RUN PLAN — which tracks this run produces
# ═══════════════════════════════════════════════════════════════════

KNOWN_TRACKS = ("radio", "bulletin", "podcast", "tldr", "ingest")
AUDIO_TRACKS = ("radio", "bulletin", "podcast")   # produced from the scraped pool
SLOTS = ("am", "pm")


@dataclass
class RunPlan:
    slot: str
    radio: bool = False
    bulletin: bool = False
    podcast: bool = False
    tldr: bool = False
    ingest: bool = False
    source: str = "schedule"   # "RUN_TRACKS" or "schedule"

    @property
    def scrape(self) -> bool:
        """Scraping is needed only when some scrape-based output is due."""
        return self.radio or self.bulletin or self.podcast or self.tldr

    @property
    def llm_tasks(self) -> list[str]:
        return [t for t in ("radio", "podcast", "tldr") if getattr(self, t)]

    def describe(self) -> str:
        due = [t for t in KNOWN_TRACKS if getattr(self, t)]
        return (f"slot={self.slot} tracks={','.join(due) or 'none'} "
                f"scrape={'yes' if self.scrape else 'no'} (from {self.source})")


def resolve_timezone(name: str | None) -> ZoneInfo:
    try:
        return ZoneInfo(name or "UTC")
    except Exception:
        log.warning("Unknown timezone %r — using UTC", name)
        return ZoneInfo("UTC")


def local_now(config_tz: str | None = None, now_utc: datetime | None = None) -> datetime:
    """Current time in the configured timezone (tz-aware)."""
    base = now_utc or datetime.now(timezone.utc)
    return base.astimezone(resolve_timezone(config_tz if config_tz is not None else cfg("timezone")))


def _track_enabled(track: str) -> bool:
    if track == "ingest":
        return bool(cfg("labs_ingest_enabled"))
    return bool(cfg(f"enable_{track}"))


def compute_run_plan(env=None, now: datetime | None = None) -> RunPlan:
    """
    Decide what this run produces (pure given CONFIG, env and the clock).

    RUN_TRACKS (comma list: radio, bulletin, podcast, tldr, ingest) wins when
    set — the internal scheduler and manual triggers name the tracks. Disabled
    tracks are still skipped (a disabled track costs nothing). Otherwise the
    slot is RUN_SLOT or am/pm by local hour in `timezone`, and the due tracks
    are the enabled ones whose `{track}_{slot}_enabled` is true. The TLDR runs
    when enabled and (slot is am, or radio/podcast is due, or RUN_TRACKS lists it).
    """
    env = os.environ if env is None else env
    local = now or local_now()
    slot = (env.get("RUN_SLOT") or "").strip().lower()
    if slot not in SLOTS:
        slot = "am" if local.hour < 12 else "pm"

    listed_raw = (env.get("RUN_TRACKS") or "").strip()
    if listed_raw:
        listed = [t.strip().lower() for t in listed_raw.split(",") if t.strip()]
        unknown = [t for t in listed if t not in KNOWN_TRACKS]
        if unknown:
            log.warning("Ignoring unknown RUN_TRACKS entries: %s", ", ".join(unknown))
        plan = RunPlan(slot=slot, source="RUN_TRACKS")
        for t in listed:
            if t in KNOWN_TRACKS:
                if _track_enabled(t):
                    setattr(plan, t, True)
                else:
                    log.info("RUN_TRACKS lists %s but it is disabled in settings — skipped", t)
        return plan

    plan = RunPlan(slot=slot)
    for t in AUDIO_TRACKS:
        if _track_enabled(t) and cfg(f"{t}_{slot}_enabled"):
            setattr(plan, t, True)
    if _track_enabled("ingest") and cfg(f"ingest_{slot}_enabled"):
        plan.ingest = True
    plan.tldr = bool(cfg("enable_tldr")) and (slot == "am" or plan.radio or plan.podcast)
    return plan


# ═══════════════════════════════════════════════════════════════════
# DROPBOX (optional; failures are warnings, never run failures)
# ═══════════════════════════════════════════════════════════════════

def get_dropbox_client():
    """A DropboxClient from the environment, or None when Dropbox is not configured."""
    try:
        import dropbox_sync
        return dropbox_sync.DropboxClient.from_env()
    except Exception as exc:
        log.warning("Dropbox unavailable: %s", type(exc).__name__)
        return None


def publish_to_dropbox(client, track: str, mp3_path: Path, slot: str, local_date) -> None:
    """Upload a track's full MP3 when `dropbox_<track>` is on. Never raises."""
    if client is None or not cfg(f"dropbox_{track}"):
        return
    if not mp3_path.exists():
        log.warning("Dropbox: %s has no audio file to upload", track)
        return
    try:
        import dropbox_sync
        paths = dropbox_sync.publish_track(
            client, mp3_path, track, local_date, slot, cfg("dropbox_folder") or "")
        log.info("Dropbox: published %s → %s", track, ", ".join(paths))
    except Exception as exc:
        log.warning("Dropbox: could not publish %s: %s", track, exc)


def run_dropbox_retention(client, today) -> None:
    if client is None:
        return
    try:
        import dropbox_sync
        dropbox_sync.apply_retention(
            client, cfg("dropbox_folder") or "", int(cfg("cleanup_max_age_days")), today)
    except Exception as exc:
        log.warning("Dropbox retention failed: %s", exc)


# ═══════════════════════════════════════════════════════════════════
# NEWS BULLETIN
# ═══════════════════════════════════════════════════════════════════

def utc_stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def select_bulletin_pool(all_articles: list[dict]) -> tuple[list[dict], list[str], list[str]]:
    """
    Articles the bulletin may use, plus outlets read / missing vs the configured list.
    `sources_bulletin` empty = every non-Medium source.
    """
    wanted = [s.strip() for s in (cfg("sources_bulletin") or []) if isinstance(s, str) and s.strip()]
    if wanted:
        wanted_lower = {s.lower() for s in wanted}
        pool = [a for a in all_articles if a.get("source", "").lower() in wanted_lower]
        configured = wanted
    else:
        pool = [a for a in all_articles if not a.get("source", "").startswith("Medium/")]
        configured = [f["name"] for f in RSS_FEEDS if f.get("name")]
    read: list[str] = []
    for a in pool:
        src = a.get("source", "")
        if src and src not in read:
            read.append(src)
    read_lower = {r.lower() for r in read}
    missing = [c for c in dict.fromkeys(configured) if c.lower() not in read_lower]
    return pool, read, missing


def load_morning_bulletin(day_key: str) -> tuple[set[str], list[str]] | None:
    """(urls, headlines) from today's am bulletin sidecar, or None if there is none."""
    urls: set[str] = set()
    headlines: list[str] = []
    found = False
    for path in sorted(DATA_DIR.glob(f"news-bulletin-{day_key}-*.json")):
        side = load_json(path, None)
        if not isinstance(side, dict) or side.get("slot") != "am":
            continue
        found = True
        for sec in side.get("sections") or []:
            if sec.get("headline") in ("Intro", "Outro"):
                continue
            urls.update(u for u in sec.get("urls") or [] if isinstance(u, str))
            if sec.get("headline"):
                headlines.append(sec["headline"])
    return (urls, headlines) if found else None


async def produce_bulletin(all_articles: list[dict], slot: str, date_str: str,
                           local_dt: datetime) -> Path:
    """
    Build the News Bulletin: cluster → rank → LLM → parse → sections → audio.
    Writes DATA_DIR/news-bulletin-<date_str>/ and the sidecar; returns full.mp3.
    Raises on failure (the caller logs it and fails the run afterwards).
    """
    pool, read, missing = select_bulletin_pool(all_articles)
    if not pool:
        raise RuntimeError("no articles from the bulletin sources — nothing to read")

    min_words, max_words = bulletin_lib.word_range(
        cfg("bulletin_min_minutes"), cfg("bulletin_max_minutes"))
    pm = slot == "pm"
    clusters = bulletin_lib.cluster_articles(pool)
    earlier_headlines: list[str] = []
    if pm:
        earlier = load_morning_bulletin(date_str[:8])
        if earlier:
            bulletin_lib.mark_new_since(clusters, earlier[0])
            earlier_headlines = earlier[1]
    clusters = bulletin_lib.rank_clusters(clusters, new_first=pm)
    clusters = clusters[:bulletin_lib.clusters_needed(max_words)]

    prompt = bulletin_lib.build_bulletin_prompt(
        clusters,
        date_spoken=bulletin_lib.spoken_date(local_dt),
        slot=slot,
        min_words=min_words,
        max_words=max_words,
        outlets_read=read,
        outlets_missing=missing,
        personality_prompt=SYSTEM_PROMPT if cfg("personality_bulletin") else None,
        earlier_headlines=earlier_headlines,
    )
    backend = resolve_task_backend("bulletin")
    log.info("→ LLM call [%s] for bulletin  (%d stories, prompt %d chars)",
             backend, len(clusters), len(prompt))
    response = call_llm(prompt, backend)
    log.info("LLM response received [%s]: %d chars", backend, len(response))

    parsed, used_fallback = bulletin_lib.parse_bulletin_response(
        extract_xml_block(response, "news_bulletin") or response)
    if not parsed["stories"]:
        raise RuntimeError("the LLM response contained no usable bulletin stories")
    bulletin_lib.enforce_attribution(parsed, clusters)
    bulletin_lib.trim_to_length(parsed, max_words)
    words = bulletin_lib.spoken_words(parsed)
    if words < min_words:
        log.warning("Bulletin is %d words, under the %d-word minimum", words, min_words)

    sections: list[Section] = []
    if parsed["intro"]:
        sections.append(Section("Intro", parsed["intro"], [], []))
    for story in parsed["stories"]:
        sections.append(Section(
            story["headline"], bulletin_lib.story_spoken_text(story),
            story["outlets"], story["urls"]))
    if parsed["outro"]:
        sections.append(Section("Outro", parsed["outro"], [], []))

    voice = resolve_voice("bulletin")
    out_dir = DATA_DIR / f"news-bulletin-{date_str}"
    if out_dir.exists():
        shutil.rmtree(out_dir)
    rendered = await render_sections(sections, out_dir, voice)

    sidecar = {
        "track": "bulletin",
        "slot": slot,
        "title": "Morning bulletin" if slot == "am" else "Afternoon bulletin",
        "date": local_dt.date().isoformat(),
        "generated_at": utc_stamp(),
        "duration": rendered["duration"],
        "voice": voice,
        "outlets_read": read,
        "outlets_missing": missing,
        "source": None,
        "sections": rendered["sections"],
    }
    save_json(DATA_DIR / f"news-bulletin-{date_str}.json", sidecar)
    log.info("Bulletin written → %s (%.1f s, %d sections)",
             out_dir / "full.mp3", rendered["duration"], len(rendered["sections"]))
    return out_dir / "full.mp3"


# ═══════════════════════════════════════════════════════════════════
# LABS INGEST (read a Markdown briefing word for word)
# ═══════════════════════════════════════════════════════════════════

def log_ingest_missing(resolved: str, reason: str) -> None:
    log.warning("Labs ingest: %s", reason)
    log.warning("%s: %s", ingest_lib.MISSING_MARKER, resolved)


def read_ingest_source(resolved: str, client) -> str | None:
    """The Markdown text at the resolved path, or None (logged with the marker) if missing."""
    if resolved.lower().startswith("dropbox://"):
        remote = None
        try:
            import dropbox_sync
            remote = dropbox_sync.parse_dropbox_uri(resolved)
        except Exception:
            pass
        if client is None:
            log_ingest_missing(resolved, "Dropbox is not configured (no client), so the file cannot be read")
            return None
        if not remote:
            log_ingest_missing(resolved, "the Dropbox path is empty or invalid")
            return None
        try:
            data = client.download(remote)
        except Exception as exc:
            log_ingest_missing(resolved, f"Dropbox download failed: {exc}")
            return None
        if data is None:
            log_ingest_missing(resolved, "file not found in Dropbox")
            return None
        return data.decode("utf-8", errors="replace")

    try:
        local = ingest_lib.local_ingest_path(DATA_DIR, resolved)
    except ValueError as exc:
        log_ingest_missing(resolved, str(exc))
        return None
    if not local.is_file():
        log_ingest_missing(resolved, "file not found")
        return None
    return local.read_text(encoding="utf-8", errors="replace")


async def produce_ingest(slot: str, date_str: str, local_dt: datetime, client) -> Path | None:
    """Voice the day's Markdown briefing. Missing input is logged and skipped (not a failure)."""
    resolved = ingest_lib.resolve_path_tokens(cfg("labs_ingest_path"), local_dt, slot)
    markdown = read_ingest_source(resolved, client)
    if markdown is None:
        return None
    doc = ingest_lib.parse_markdown(markdown)
    if not doc.sections:
        log.warning("Labs ingest: %s has nothing to read — skipped", resolved)
        return None

    sections = [Section(headline, text, [], []) for headline, text in doc.sections]
    voice = resolve_voice("ingest")
    out_dir = DATA_DIR / f"ingest-{date_str}"
    if out_dir.exists():
        shutil.rmtree(out_dir)
    rendered = await render_sections(sections, out_dir, voice)
    sidecar = {
        "track": "ingest",
        "slot": slot,
        "title": doc.title,
        "date": local_dt.date().isoformat(),
        "generated_at": utc_stamp(),
        "duration": rendered["duration"],
        "voice": voice,
        "outlets_read": [],
        "outlets_missing": [],
        "source": resolved,
        "sections": rendered["sections"],
    }
    save_json(DATA_DIR / f"ingest-{date_str}.json", sidecar)
    log.info("Ingest written → %s (%.1f s)", out_dir / "full.mp3", rendered["duration"])
    return out_dir / "full.mp3"


# ═══════════════════════════════════════════════════════════════════
# MAIN PIPELINE
# ═══════════════════════════════════════════════════════════════════

def merge_todays_articles(all_articles: list[dict], date_str: str) -> list[dict]:
    """
    Merge already-extracted articles from today's sidecar into the pool,
    deduped by URL, earlier articles first (chronological order).

    This is what makes same-day re-runs a "diff against yesterday": the
    scrape itself only fetches URLs the registry hasn't seen (cheap), and
    this puts the morning's articles back into the new edition.
    """
    sidecar_path = DATA_DIR / f"articles-{date_str[:8]}.json"
    prior = load_json(sidecar_path, [])
    if not prior:
        return all_articles
    seen = {a.get("url") for a in all_articles if a.get("url")}
    merged = [a for a in prior if a.get("url") and a["url"] not in seen]
    if merged:
        log.info(
            "Merged %d article(s) from earlier run(s) today into the pool "
            "(%d fresh + %d prior)",
            len(merged), len(all_articles), len(merged),
        )
    return merged + all_articles


def apply_source_order(all_articles: list[dict], config: dict) -> list[dict]:
    """
    Stable-sort articles by the Settings source_order list (case-insensitive).
    Sources not in the list keep their scrape order, after the listed ones.
    """
    order = [s.strip().lower() for s in config.get("source_order", []) if s.strip()]
    if not order:
        return all_articles

    def rank(article: dict) -> int:
        try:
            return order.index(article.get("source", "").strip().lower())
        except ValueError:
            return len(order)

    return sorted(all_articles, key=rank)


async def collect_new_articles() -> list[dict]:
    """Scrape every source, drop already-seen URLs, extract full content of the rest."""
    all_articles: list[dict] = []
    medium_articles: list[dict] = []

    async with async_playwright() as playwright:
        browser, context = await make_browser_context(playwright)

        try:
            # RSS feeds (synchronous feedparser, no browser needed)
            for feed in RSS_FEEDS:
                rss_articles = scrape_rss(feed)
                all_articles.extend(rss_articles)

            # Medium sources (requires stealth browser for JS rendering)
            for tag in MEDIUM_TAGS:
                tag_articles = await scrape_medium_source(context, tag)
                medium_articles.extend(tag_articles)
            all_articles.extend(medium_articles)

            fetched_at = utc_stamp()
            for a in all_articles:
                a.setdefault("fetched_at", fetched_at)

            # Load previously scraped URLs
            scraped_urls = set(load_json(DATA_DIR / "scraped_urls.json", []))

            # Filter out already scraped articles
            original_count = len(all_articles)
            all_articles = [a for a in all_articles if a.get("url") not in scraped_urls]
            log.info("Filtered pool: %d -> %d new articles to process", original_count, len(all_articles))

            if all_articles:
                log.info("Total new articles: %d", len(all_articles))

                # Full-page content extraction — concurrent, but capped so a big
                # article pool can't open hundreds of browser pages at once
                log.info(
                    "Extracting article content (max %d pages at a time)…",
                    EXTRACT_CONCURRENCY,
                )
                extract_sem = asyncio.Semaphore(EXTRACT_CONCURRENCY)

                async def _extract_limited(article: dict) -> dict:
                    async with extract_sem:
                        return await extract_article_content(context, article)

                all_articles = list(
                    await asyncio.gather(
                        *[_extract_limited(a) for a in all_articles]
                    )
                )

        finally:
            await context.close()
            await browser.close()

    # Filter out paywalled content if enabled
    if cfg("skip_paywalled_posts"):
        paywalled_count = sum(1 for a in all_articles if a.get("is_paywalled", False))
        all_articles = [a for a in all_articles if not a.get("is_paywalled", False)]
        if paywalled_count > 0:
            log.info("Skipped %d paywalled/truncated posts", paywalled_count)

    return all_articles


async def run_pipeline() -> None:
    load_config()
    local_dt = local_now()
    date_str = local_dt.strftime("%Y%m%d-%H%M%S")
    DATA_DIR.mkdir(parents=True, exist_ok=True)

    plan = compute_run_plan(os.environ, local_dt)
    slot = plan.slot
    client = get_dropbox_client()

    log.info("══════════════════════════════════════════════════")
    log.info("  Daily News Pipeline  —  %s  [LLM: %s]", date_str, LLM_BACKEND)
    log.info("  Run plan: %s", plan.describe())
    log.info("══════════════════════════════════════════════════")

    failures: list[str] = []

    if plan.scrape:
        await run_scrape_outputs(plan, date_str, local_dt, client, failures)
    else:
        log.info("No scrape-based output is due — skipping scraping")

    if plan.ingest:
        try:
            ingest_mp3 = await produce_ingest(slot, date_str, local_dt, client)
            if ingest_mp3:
                publish_to_dropbox(client, "ingest", ingest_mp3, slot, local_dt.date())
        except Exception as exc:
            log.error("Labs ingest failed: %s", exc, exc_info=True)
            failures.append("ingest")

    run_dropbox_retention(client, local_dt.date())

    log.info("══════════════════════════════════════════════════")
    log.info("  Pipeline complete. Output files in %s", DATA_DIR)
    log.info("══════════════════════════════════════════════════")
    if failures:
        log.error("Failed outputs: %s", ", ".join(failures))
        raise SystemExit(1)


async def run_scrape_outputs(plan: RunPlan, date_str: str, local_dt: datetime,
                             client, failures: list[str]) -> None:
    """Scrape, merge today's pool, then produce every due scrape-based output."""
    slot = plan.slot
    fresh = await collect_new_articles()

    # ── Merge earlier runs from today ────────────────────────────
    # The URL registry filters out everything ever scraped, so a same-day
    # re-run would otherwise produce an edition containing only the delta
    # since the LAST run (e.g. 2pm edition missing the 6am articles).
    # Merging today's sidecar back in makes every edition a diff against
    # yesterday instead — full day's coverage, nothing re-fetched.
    all_articles = merge_todays_articles(fresh, date_str)

    if not all_articles:
        log.info("No articles found today (none new, none earlier). Nothing to produce.")
        return
    if not fresh:
        log.info("No new articles since last run — using today's %d earlier article(s); "
                 "skipping the EPUB rebuild", len(all_articles))

    # ── Apply configured source order ────────────────────────────
    # A stable sort by the Settings source_order list; it shapes both the
    # EPUB chapter order and the order sources appear in the LLM prompt.
    all_articles = apply_source_order(all_articles, CONFIG)

    # ── Curate ───────────────────────────────────────────────────
    all_articles = curate_audio_highlights(all_articles)

    # ── LLM processing (radio / podcast / tldr; disabled tracks cost nothing)
    responses = run_llm_tasks(all_articles, plan.llm_tasks)

    short_radio  = extract_xml_block(responses["radio"], "short_radio") if "radio" in responses else ""
    long_podcast = extract_xml_block(responses["podcast"], "long_podcast") if "podcast" in responses else ""

    # ── EPUBs (full edition only when something is new, + TLDR digest)
    if fresh:
        build_epub_variants(all_articles, date_str)
    if "tldr" in responses:
        build_tldr_epub(extract_xml_block(responses["tldr"], "tldr_digest"), date_str)

    # ── Article sidecar for later audio regen ────────────────────
    # Use date-only key (YYYYMMDD) so regen can always find it by date prefix
    sidecar_path = DATA_DIR / f"articles-{date_str[:8]}.json"
    save_json(sidecar_path, all_articles)
    log.info("Article sidecar saved → %s", sidecar_path)

    # ── Single-file audio tracks ─────────────────────────────────
    radio_path   = DATA_DIR / f"short-radio-{date_str}.mp3"
    podcast_path = DATA_DIR / f"long-podcast-{date_str}.mp3"
    tts_jobs = []
    if plan.radio:
        tts_jobs.append(generate_tts(short_radio, radio_path, resolve_voice("radio")))
    if plan.podcast:
        tts_jobs.append(generate_tts(long_podcast, podcast_path, resolve_voice("podcast")))
    if tts_jobs:
        await asyncio.gather(*tts_jobs)
    if plan.radio:
        publish_to_dropbox(client, "radio", radio_path, slot, local_dt.date())
    if plan.podcast:
        publish_to_dropbox(client, "podcast", podcast_path, slot, local_dt.date())

    # Save newly scraped URLs to persistent file.
    # The registry is an ordered list (oldest first) so that truncation drops
    # the OLDEST entries — a set would make the kept 2000 arbitrary and could
    # re-scrape old articles.
    new_urls = [a["url"] for a in all_articles if a.get("url")]
    if new_urls:
        scraped_urls_path = DATA_DIR / "scraped_urls.json"
        scraped_list = load_json(scraped_urls_path, [])
        seen = set(scraped_list)
        for u in new_urls:
            if u not in seen:
                scraped_list.append(u)
                seen.add(u)
        if len(scraped_list) > 2000:
            scraped_list = scraped_list[-2000:]
        save_json(scraped_urls_path, scraped_list)
        log.info("Saved %d total scraped URLs to registry", len(scraped_list))

    # ── Source activity tracking ─────────────────────────────────
    if all_articles:
        activity_path = DATA_DIR / "source_activity.json"
        activity = load_json(activity_path, {})
        # UTC with offset — the frontend computes "days ago" in the browser's
        # locale, so a naive container-local timestamp would skew the result
        iso_now = datetime.now(timezone.utc).isoformat()
        sources_seen = {a["source"] for a in all_articles if a.get("source")}
        for src in sources_seen:
            activity[src] = {
                "last_seen": iso_now,
                "degraded":  src in NO_BROWSER_FETCH_SOURCES,
            }
        save_json(activity_path, activity)
        log.info("Updated source activity tracking for %d sources", len(sources_seen))

    # ── News Bulletin (last: a failure must not block the outputs above)
    if plan.bulletin:
        try:
            bulletin_mp3 = await produce_bulletin(all_articles, slot, date_str, local_dt)
            publish_to_dropbox(client, "bulletin", bulletin_mp3, slot, local_dt.date())
        except Exception as exc:
            log.error("News bulletin failed: %s", exc, exc_info=True)
            failures.append("bulletin")


def extract_articles_from_epub(epub_path: Path) -> list[dict]:
    """Fallback parser to reconstruct the articles list from a previously generated EPUB."""
    import ebooklib
    from ebooklib import epub
    from bs4 import BeautifulSoup

    book = epub.read_epub(str(epub_path))
    articles = []
    
    for item in book.get_items():
        if item.get_type() == ebooklib.ITEM_DOCUMENT and item.file_name.startswith("text/chap_"):
            soup = BeautifulSoup(item.get_content(), 'html.parser')
            
            title_tag = soup.find('h2')
            title = title_tag.text.strip() if title_tag else "Unknown Title"
            
            source_tag = soup.find('div', class_='source-tag')
            source = "Unknown Source"
            url = ""
            if source_tag:
                source_text = source_tag.text
                if source_text.startswith("Source: "):
                    source = source_text[8:].split(" · By ")[0].split(" · ")[0]
                url_a = source_tag.find('a')
                if url_a:
                    url = url_a.get('href', '')
                    
            content_pieces = []
            for p in soup.find_all(['p', 'li']):
                content_pieces.append(p.text.strip())
            content = "\n\n".join(content_pieces)
            
            articles.append({
                "title": title,
                "source": source.strip(),
                "url": url,
                "content": content,
            })
            
    return articles


def parse_date_key(date_str: str) -> datetime:
    """A YYYYMMDD[-HHMMSS] group key as a (naive, local) datetime; midnight if no time part."""
    for fmt in ("%Y%m%d-%H%M%S", "%Y%m%d"):
        try:
            return datetime.strptime(date_str, fmt)
        except ValueError:
            continue
    raise ValueError(f"Not a date key: {date_str!r}")


async def run_regen_audio(date_str: str) -> None:
    """
    Audio-only regeneration: loads the articles sidecar for *date_str* (YYYYMMDD prefix),
    re-runs LLM + TTS and overwrites the MP3 files for that date.
    No scraping, no dedup changes, no EPUB rebuild.
    """
    load_config()

    # date_str is the YYYYMMDD group key from the media list.
    # Sidecar is saved as articles-YYYYMMDD.json
    date_only = date_str[:8]
    sidecar_path = DATA_DIR / f"articles-{date_only}.json"

    all_articles = load_json(sidecar_path, None)
    if all_articles is None:
        epub_path = DATA_DIR / f"daily-news-{date_str}.epub"
        if not epub_path.exists():
            log.error(
                "No article sidecar OR epub found for date '%s'.", date_str
            )
            raise FileNotFoundError(f"Article sidecar and EPUB not found for: {date_str}")

        log.warning("No sidecar found. Falling back to extracting articles from existing EPUB: %s", epub_path.name)
        all_articles = extract_articles_from_epub(epub_path)

        # Save it back so future regens are faster
        save_json(sidecar_path, all_articles)

    log.info("Loaded %d articles for regen", len(all_articles))

    # Same source ordering as the daily pipeline, so a rebuilt EPUB or track
    # reflects the current Settings order
    all_articles = apply_source_order(all_articles, CONFIG)

    # REGEN_TRACK picks what to regenerate:
    #   radio | podcast → that audio track only (one script, other MP3 untouched)
    #   bulletin        → rebuild the News Bulletin for that date key (slot from its hour)
    #   epub            → rebuild the daily EPUB from saved articles (NO LLM call)
    #   tldr            → re-summarize the TLDR digest only (one cheap LLM call)
    #   unset           → legacy full regen: both tracks + refreshed TLDR
    regen_track = os.getenv("REGEN_TRACK", "").strip().lower()

    if regen_track == "epub":
        build_epub_variants(all_articles, date_str)
        log.info("══════════════════════════════════════════════════")
        log.info("  EPUB rebuild complete — %s (no LLM call needed)", date_str)
        log.info("══════════════════════════════════════════════════")
        return

    if regen_track == "bulletin":
        key_time = parse_date_key(date_str)
        slot = "am" if key_time.hour < 12 else "pm"
        log.info("Bulletin regen requested (%s slot)", slot)
        await produce_bulletin(all_articles, slot, date_str, key_time)
        log.info("══════════════════════════════════════════════════")
        log.info("  Bulletin regen complete — %s", date_str)
        log.info("══════════════════════════════════════════════════")
        return

    if regen_track == "tldr":
        log.info("TLDR-only regen requested")
        responses = run_llm_tasks(all_articles, ["tldr"])
        build_tldr_epub(extract_xml_block(responses["tldr"], "tldr_digest"), date_str)
        log.info("══════════════════════════════════════════════════")
        log.info("  TLDR digest regen complete — %s", date_str)
        log.info("══════════════════════════════════════════════════")
        return

    # Re-apply highlight curation (voice/sources may have changed)
    all_articles = curate_audio_highlights(all_articles)

    if regen_track in ("radio", "podcast"):
        # Explicit user intent — regenerate even if disabled in settings
        log.info("Single-track regen requested: %s only", regen_track)
        tasks = [regen_track]
    else:
        # Legacy full regen: everything currently enabled in settings
        tasks = [t for t in ("radio", "podcast", "tldr") if OUTPUT_ENABLED[t]]

    responses = run_llm_tasks(all_articles, tasks)

    if "tldr" in responses:
        # Full regen re-calls the LLM anyway, so refresh the TLDR digest too
        # (overwrites the existing daily-tldr file for this date key)
        build_tldr_epub(extract_xml_block(responses["tldr"], "tldr_digest"), date_str)

    # Name the MP3s with the full group key passed by the frontend (usually
    # YYYYMMDD-HHMMSS, matching the EPUB's timestamp). The server groups media
    # by this exact key, so the new audio joins the same playlist entry instead
    # of appearing as a separate date — and overwrites pipeline audio in place.
    tts_jobs = []
    files_written = []
    if "radio" in responses:
        radio_path = DATA_DIR / f"short-radio-{date_str}.mp3"
        tts_jobs.append(generate_tts(
            extract_xml_block(responses["radio"], "short_radio"), radio_path, resolve_voice("radio")))
        files_written.append(radio_path.name)
    if "podcast" in responses:
        podcast_path = DATA_DIR / f"long-podcast-{date_str}.mp3"
        tts_jobs.append(generate_tts(
            extract_xml_block(responses["podcast"], "long_podcast"), podcast_path, resolve_voice("podcast")))
        files_written.append(podcast_path.name)

    await asyncio.gather(*tts_jobs)

    log.info("══════════════════════════════════════════════════")
    log.info("  Audio regen complete — %s (files: %s)",
             date_str, ", ".join(files_written))
    log.info("══════════════════════════════════════════════════")


if __name__ == "__main__":
    regen_date = os.getenv("REGEN_DATE", "").strip()
    if regen_date:
        asyncio.run(run_regen_audio(regen_date))
    else:
        asyncio.run(run_pipeline())
