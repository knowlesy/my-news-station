"""
News Bulletin — the medium track between the Flash Briefing and the Full Podcast.

News only. The same event reported by several outlets is clustered and sent to
the model as ONE story carrying every outlet's text, ranked by how many outlets
covered it and then by recency. Each article contributes only its opening
paragraphs (the facts are usually there), and only as many clusters as the
length setting needs are sent — this keeps the prompt lean for free-tier models.

The model answers with JSON inside a <news_bulletin> block. It is validated;
anything that is not usable falls back to a plain-text parse with a logged
warning (the same contract style as the TLDR digest). Outlets and URLs the model
names are checked against the articles it was actually given — anything else
is dropped, so a story can never be credited to an outlet that was not in the
prompt.
"""

from __future__ import annotations

import json
import logging
import math
import re
from dataclasses import dataclass, field
from datetime import datetime

log = logging.getLogger("news-station")

WORDS_PER_MINUTE = 150
ARTICLE_OPENING_WORDS = 600       # opening paragraphs per article sent to the model
MAX_OUTLETS_PER_STORY = 4         # cap on articles per cluster in the prompt
CLUSTER_SIMILARITY = 0.35         # TF-IDF cosine on title + lede to call two articles one event
WORDS_PER_STORY_ESTIMATE = 90     # spoken words per story, for sizing the cluster count
INTRO_OUTRO_WORDS = 80


# ═══════════════════════════════════════════════════════════════════
# LENGTH
# ═══════════════════════════════════════════════════════════════════

def word_range(min_minutes: float, max_minutes: float) -> tuple[int, int]:
    """Spoken-word range for a length setting in minutes (~150 words a minute)."""
    lo, hi = sorted((max(1.0, float(min_minutes)), max(1.0, float(max_minutes))))
    return int(lo * WORDS_PER_MINUTE), int(hi * WORDS_PER_MINUTE)


def clusters_needed(max_words: int) -> int:
    """How many stories fit the top of the range, with a little headroom."""
    usable = max(0, max_words - INTRO_OUTRO_WORDS)
    return max(3, min(30, math.ceil(usable / WORDS_PER_STORY_ESTIMATE)))


# ═══════════════════════════════════════════════════════════════════
# CLUSTERING
# ═══════════════════════════════════════════════════════════════════

@dataclass
class Cluster:
    articles: list[dict]
    is_new: bool = False
    outlets: list[str] = field(default_factory=list)

    def __post_init__(self):
        seen: list[str] = []
        for a in self.articles:
            src = a.get("source", "")
            if src and src not in seen:
                seen.append(src)
        self.outlets = seen

    @property
    def latest(self) -> str:
        return max((article_time(a) for a in self.articles), default="")


def article_time(article: dict) -> str:
    """Sortable ISO timestamp: publication time, else when we fetched it."""
    return article.get("published") or article.get("fetched_at") or ""


def opening_words(text: str, limit: int = ARTICLE_OPENING_WORDS) -> str:
    """The first `limit` words, cut at a paragraph or sentence end where possible."""
    text = (text or "").strip()
    words = text.split()
    if len(words) <= limit:
        return text
    paragraphs = [p.strip() for p in re.split(r"\n\s*\n|\n", text) if p.strip()]
    out: list[str] = []
    count = 0
    for p in paragraphs:
        n = len(p.split())
        if count + n > limit:
            if not out:
                out.append(" ".join(p.split()[:limit]))
            break
        out.append(p)
        count += n
    return "\n".join(out)


def _lede(article: dict, words: int = 60) -> str:
    body = article.get("content") or article.get("summary") or ""
    return " ".join(body.split()[:words])


def cluster_articles(articles: list[dict], threshold: float = CLUSTER_SIMILARITY) -> list[Cluster]:
    """
    Union-find over article pairs whose title+lede TF-IDF similarity exceeds
    `threshold`. Separate from curate_audio_highlights on purpose: the Flash
    Briefing and Podcast selection stays exactly as it was.
    """
    if not articles:
        return []
    if len(articles) == 1:
        return [Cluster([articles[0]])]

    from sklearn.feature_extraction.text import TfidfVectorizer
    from sklearn.metrics.pairwise import cosine_similarity

    docs = [f"{a.get('title', '')}. {a.get('title', '')}. {_lede(a)}" for a in articles]
    try:
        matrix = TfidfVectorizer(stop_words="english", ngram_range=(1, 2), sublinear_tf=True).fit_transform(docs)
        sim = cosine_similarity(matrix)
    except ValueError as exc:  # e.g. every doc is stop words
        log.warning("Bulletin clustering failed (%s) — one story per article", exc)
        return [Cluster([a]) for a in articles]

    parent = list(range(len(articles)))

    def find(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    for i in range(len(articles)):
        for j in range(i + 1, len(articles)):
            if sim[i, j] > threshold:
                parent[find(j)] = find(i)

    groups: dict[int, list[dict]] = {}
    for i, a in enumerate(articles):
        groups.setdefault(find(i), []).append(a)
    return [Cluster(members) for members in groups.values()]


def rank_clusters(clusters: list[Cluster], new_first: bool = False) -> list[Cluster]:
    """Most outlets first, then most recent. `new_first` floats new stories to the top."""
    ordered = sorted(clusters, key=lambda c: c.latest, reverse=True)
    ordered = sorted(ordered, key=lambda c: len(c.outlets), reverse=True)
    if new_first:
        ordered = sorted(ordered, key=lambda c: not c.is_new)
    return ordered


def mark_new_since(clusters: list[Cluster], earlier_urls: set[str]) -> None:
    """A cluster is new if any of its articles was not in the earlier bulletin's input."""
    for c in clusters:
        c.is_new = any(a.get("url") and a["url"] not in earlier_urls for a in c.articles)


# ═══════════════════════════════════════════════════════════════════
# PROMPT
# ═══════════════════════════════════════════════════════════════════

PLAIN_TONE = (
    "TONE: plain, neutral and factual, like a public-service radio newsreader. "
    "No jokes, no opinions, no editorialising."
)


def build_bulletin_prompt(
    clusters: list[Cluster],
    *,
    date_spoken: str,
    slot: str,
    min_words: int,
    max_words: int,
    outlets_read: list[str],
    outlets_missing: list[str],
    personality_prompt: str | None = None,
    earlier_headlines: list[str] | None = None,
) -> str:
    """The whole bulletin prompt. `personality_prompt` None = plain tone."""
    afternoon = slot == "pm"
    parts = [
        "You write the script for a spoken NEWS BULLETIN that is read aloud by a text-to-speech voice.",
    ]
    if personality_prompt:
        parts.append(
            "PERSONALITY — use the presenter personality below for TONE ONLY. Ignore any output "
            "blocks, lengths or structures it mentions; the rules after it win.\n"
            "----- personality -----\n" + personality_prompt.strip() + "\n----- end personality -----"
        )
    else:
        parts.append(PLAIN_TONE)

    rules = [
        "News only. Each STORY below is one event, possibly reported by several outlets.",
        "For each story: first say what happened in one or two sentences. Say facts the outlets agree "
        "on ONCE. Then name outlets only where they differ in angle, emphasis or figures "
        "(for example: 'The BBC focuses on …, while Sky News reports …').",
        "Early or disputed figures are given as ranges, e.g. 'initial reports put it at between X and Y'.",
        "Never credit an outlet with anything that is not in its article text below. If only one outlet "
        "covered a story, do not compare.",
        "Written for listening: short sentences, numbers as they are spoken (say 'two point five million', "
        "'twenty twenty-six'), no URLs, no markdown, no bullet points, no stage directions.",
        f"Intro: say it is the news bulletin for {date_spoken} and which outlets were read"
        + (" and which were missing" if outlets_missing else "") + ". Keep the intro under 50 words.",
        "Outro: one or two sentences.",
        f"Length: the whole script (intro + stories + outro) must be between {min_words} and {max_words} words. "
        "Cover the stories in the order given; drop stories from the end rather than going over.",
    ]
    if afternoon:
        rules.append(
            "This is the AFTERNOON edition. Lead with the stories marked [NEW OR CHANGED SINCE THIS MORNING]: "
            "say what is new or has changed. Then give a shorter run-through of the rest of the day's news."
        )
    parts.append("RULES:\n" + "\n".join(f"- {r}" for r in rules))

    parts.append(
        "OUTPUT CONTRACT — reply with ONLY this block, valid JSON inside it, nothing else:\n"
        "<news_bulletin>\n"
        '{"intro": "...", "stories": [{"headline": "...", "text": "...", "outlets": ["..."], "urls": ["..."]}], '
        '"outro": "..."}\n'
        "</news_bulletin>\n"
        "- headline: a short spoken headline (under 12 words).\n"
        "- text: the spoken story, NOT repeating the headline.\n"
        "- outlets: the outlet names exactly as given below for the articles you used; urls: their URLs."
    )

    meta = [f"Date: {date_spoken}", f"Outlets read: {', '.join(outlets_read) or 'none'}"]
    if outlets_missing:
        meta.append(f"Outlets with nothing today: {', '.join(outlets_missing)}")
    if afternoon and earlier_headlines:
        meta.append("This morning's bulletin covered: " + "; ".join(earlier_headlines))
    parts.append("── CONTEXT ──\n" + "\n".join(meta))

    story_blocks = []
    for i, c in enumerate(clusters, 1):
        tag = " [NEW OR CHANGED SINCE THIS MORNING]" if afternoon and c.is_new else ""
        lines = [f"=== STORY {i}{tag} — covered by {len(c.outlets)} outlet(s): {', '.join(c.outlets)} ==="]
        for a in c.articles[:MAX_OUTLETS_PER_STORY]:
            body = opening_words(a.get("content") or a.get("summary") or "")
            lines.append(
                f"--- Outlet: {a.get('source', '')} | {a.get('title', '')}\n"
                f"URL: {a.get('url', '')}\n{body}"
            )
        story_blocks.append("\n".join(lines))
    parts.append("── STORIES (in priority order) ──\n" + "\n\n".join(story_blocks))
    return "\n\n".join(parts)


# ═══════════════════════════════════════════════════════════════════
# RESPONSE PARSING
# ═══════════════════════════════════════════════════════════════════

def _strip_fences(text: str) -> str:
    text = text.strip()
    text = re.sub(r"^```(?:json)?\s*", "", text)
    text = re.sub(r"\s*```$", "", text)
    return text.strip()


def _as_str_list(value) -> list[str]:
    if isinstance(value, str):
        return [value] if value.strip() else []
    if isinstance(value, list):
        return [v.strip() for v in value if isinstance(v, str) and v.strip()]
    return []


def validate_bulletin(obj) -> dict:
    """Raise ValueError unless `obj` matches the contract; return a normalised copy."""
    if not isinstance(obj, dict):
        raise ValueError("bulletin is not an object")
    stories = obj.get("stories")
    if not isinstance(stories, list) or not stories:
        raise ValueError("bulletin has no stories")
    clean = []
    for s in stories:
        if not isinstance(s, dict):
            raise ValueError("story is not an object")
        headline = s.get("headline")
        text = s.get("text")
        if not isinstance(headline, str) or not isinstance(text, str) or not text.strip():
            raise ValueError("story is missing headline/text")
        clean.append({
            "headline": headline.strip(),
            "text": text.strip(),
            "outlets": _as_str_list(s.get("outlets")),
            "urls": _as_str_list(s.get("urls")),
        })
    intro = obj.get("intro") if isinstance(obj.get("intro"), str) else ""
    outro = obj.get("outro") if isinstance(obj.get("outro"), str) else ""
    return {"intro": intro.strip(), "stories": clean, "outro": outro.strip()}


def _fallback_from_text(text: str) -> dict:
    """Best effort when the model ignored JSON: paragraphs become stories."""
    paragraphs = [p.strip() for p in re.split(r"\n\s*\n", text) if p.strip()]
    paragraphs = [re.sub(r"^[#*\-\s]+", "", p) for p in paragraphs]
    if not paragraphs:
        return {"intro": "", "stories": [], "outro": ""}
    intro = paragraphs[0] if len(paragraphs) > 2 else ""
    outro = paragraphs[-1] if len(paragraphs) > 2 else ""
    body = paragraphs[1:-1] if len(paragraphs) > 2 else paragraphs
    stories = []
    for p in body:
        first, _, rest = p.partition(". ")
        headline = first.strip().rstrip(".")
        if len(headline.split()) > 14 or not rest:
            headline, rest = " ".join(p.split()[:8]).rstrip(".,;:"), p
        stories.append({"headline": headline, "text": rest.strip(), "outlets": [], "urls": []})
    return {"intro": intro, "stories": stories, "outro": outro}


def parse_bulletin_response(raw_block: str) -> tuple[dict, bool]:
    """
    Parse the <news_bulletin> block content. Returns (bulletin, used_fallback).
    Tries strict JSON, then the first {...} span, then a plain-text parse.
    """
    text = _strip_fences(raw_block or "")
    candidates = [text]
    match = re.search(r"\{.*\}", text, re.DOTALL)
    if match and match.group(0) != text:
        candidates.append(match.group(0))
    for cand in candidates:
        try:
            return validate_bulletin(json.loads(cand)), False
        except (ValueError, TypeError):
            continue
    log.warning("News bulletin JSON was missing or invalid — falling back to a plain-text parse")
    return _fallback_from_text(text), True


def enforce_attribution(bulletin: dict, clusters: list[Cluster]) -> int:
    """
    Drop outlets/URLs that were not in the prompt. Returns how many were dropped.
    Outlet matching ignores case; URLs must match exactly.
    """
    known_outlets = {}
    known_urls = set()
    for c in clusters:
        for a in c.articles[:MAX_OUTLETS_PER_STORY]:
            if a.get("source"):
                known_outlets[a["source"].lower()] = a["source"]
            if a.get("url"):
                known_urls.add(a["url"])
    dropped = 0
    for s in bulletin.get("stories", []):
        outlets = []
        for o in s.get("outlets", []):
            canonical = known_outlets.get(o.lower())
            if canonical:
                if canonical not in outlets:
                    outlets.append(canonical)
            else:
                dropped += 1
                log.warning("Bulletin story %r credits unknown outlet %r — dropped", s.get("headline"), o)
        urls = []
        for u in s.get("urls", []):
            if u in known_urls:
                urls.append(u)
            else:
                dropped += 1
                log.warning("Bulletin story %r cites a URL that was not in the prompt — dropped", s.get("headline"))
        s["outlets"], s["urls"] = outlets, urls
    return dropped


def spoken_words(bulletin: dict) -> int:
    total = len(bulletin.get("intro", "").split()) + len(bulletin.get("outro", "").split())
    for s in bulletin.get("stories", []):
        total += len(s["headline"].split()) + len(s["text"].split())
    return total


def trim_to_length(bulletin: dict, max_words: int) -> int:
    """Drop stories from the end until the script fits. Returns stories dropped."""
    dropped = 0
    while len(bulletin["stories"]) > 1 and spoken_words(bulletin) > max_words:
        bulletin["stories"].pop()
        dropped += 1
    if dropped:
        log.warning("Bulletin was over %d words — dropped %d story(ies) from the end", max_words, dropped)
    return dropped


def story_spoken_text(story: dict) -> str:
    """Exactly what is read for a story section: 'headline. text'."""
    headline = story["headline"].strip()
    if headline and not headline.endswith((".", "!", "?")):
        headline += "."
    return f"{headline} {story['text'].strip()}".strip()


def spoken_date(dt: datetime) -> str:
    """'Monday the 14th of December 2026'."""
    day = dt.day
    suffix = "th" if 11 <= day % 100 <= 13 else {1: "st", 2: "nd", 3: "rd"}.get(day % 10, "th")
    return f"{dt.strftime('%A')} the {day}{suffix} of {dt.strftime('%B %Y')}"
