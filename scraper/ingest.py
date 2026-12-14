"""
Labs: ingest a daily briefing — read a Markdown file and voice it word for word.

No LLM call. Input contract: a `# Title` line, then `## Section` headings with
plain spoken text under them. Each `##` heading starts one section, read as
"heading. text". Markdown syntax is stripped and links read as their text only.
Any text between the title and the first `##` is read at the start of the first
section, after the title, so nothing in the file is skipped.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

DEFAULT_INGEST_PATH = "dropbox://inbox/{yyyy}-{mm}-{dd}-{slot}.md"
MISSING_MARKER = "INGEST_MISSING"   # the server scans run logs for this (optional ntfy alert)


@dataclass
class IngestDoc:
    title: str
    sections: list[tuple[str, str]]   # (headline, spoken text)


def resolve_path_tokens(template: str, when: datetime, slot: str) -> str:
    """Fill {yyyy} {mm} {dd} {slot} (and {yy}) in an ingest path template."""
    return (
        template.replace("{yyyy}", f"{when.year:04d}")
        .replace("{yy}", f"{when.year % 100:02d}")
        .replace("{mm}", f"{when.month:02d}")
        .replace("{dd}", f"{when.day:02d}")
        .replace("{slot}", slot)
    )


def local_ingest_path(data_dir: Path, relative: str) -> Path:
    """A local ingest path, which must stay inside the data volume."""
    base = data_dir.resolve()
    candidate = (base / relative.lstrip("/")).resolve()
    if candidate != base and base not in candidate.parents:
        raise ValueError(f"Ingest path {relative!r} points outside the data directory")
    return candidate


_LINK = re.compile(r"!?\[([^\]]*)\]\([^)]*\)")
_REF_LINK = re.compile(r"\[([^\]]+)\]\[[^\]]*\]")
_AUTOLINK = re.compile(r"<(https?://[^>]+)>")
_HTML_TAG = re.compile(r"</?[a-zA-Z][^>]*>")
_EMPHASIS = re.compile(r"(\*\*|__|\*|_|~~)(?=\S)(.+?)(?<=\S)\1")
_INLINE_CODE = re.compile(r"`([^`]*)`")


def strip_inline_markdown(text: str) -> str:
    """Remove inline Markdown, keeping the words a listener should hear."""
    text = re.sub(r"!\[[^\]]*\]\([^)]*\)", "", text)        # images: nothing to read
    text = _LINK.sub(r"\1", text)                           # [text](url) → text
    text = _REF_LINK.sub(r"\1", text)
    text = _AUTOLINK.sub("", text)                          # bare <url> → nothing
    text = _HTML_TAG.sub("", text)
    text = _INLINE_CODE.sub(r"\1", text)
    for _ in range(3):                                      # nested emphasis
        text = _EMPHASIS.sub(r"\2", text)
    return re.sub(r"[ \t]+", " ", text).strip()


def _clean_block_line(line: str) -> str:
    line = re.sub(r"^\s{0,3}>\s?", "", line)                # blockquote
    line = re.sub(r"^\s*([-*+]|\d+[.)])\s+", "", line)      # list markers
    if re.fullmatch(r"\s*([-*_]\s*){3,}", line):            # horizontal rule
        return ""
    return strip_inline_markdown(line)


def _join_paragraphs(lines: list[str]) -> str:
    """Lines → spoken text: blank lines split paragraphs, a missing full stop is added."""
    paragraphs: list[str] = []
    current: list[str] = []
    for raw in lines + [""]:
        cleaned = _clean_block_line(raw)
        if cleaned:
            current.append(cleaned)
        elif current:
            paragraphs.append(" ".join(current))
            current = []
    out = []
    for p in paragraphs:
        p = p.strip()
        if p and p[-1] not in ".!?:;…\"'”’)":
            p += "."
        out.append(p)
    return " ".join(out)


def _with_stop(text: str) -> str:
    text = text.strip()
    return text if not text or text[-1] in ".!?:;…" else text + "."


def parse_markdown(markdown: str) -> IngestDoc:
    """Parse the ingest Markdown into a title and (headline, spoken text) sections."""
    text = markdown.replace("\r\n", "\n").replace("\r", "\n")
    text = re.sub(r"^---\n.*?\n---\n", "", text, flags=re.DOTALL)   # YAML front matter
    text = re.sub(r"```.*?```", "", text, flags=re.DOTALL)          # code blocks (not expected)
    text = re.sub(r"<!--.*?-->", "", text, flags=re.DOTALL)

    title = ""
    preamble: list[str] = []
    raw_sections: list[tuple[str, list[str]]] = []
    for line in text.split("\n"):
        h1 = re.match(r"^#\s+(.*?)\s*#*\s*$", line)
        h2 = re.match(r"^##\s+(.*?)\s*#*\s*$", line)
        h3 = re.match(r"^#{3,6}\s+(.*?)\s*#*\s*$", line)
        if h2:
            raw_sections.append((strip_inline_markdown(h2.group(1)), []))
        elif h1 and not title and not raw_sections:
            title = strip_inline_markdown(h1.group(1))
        elif h3:
            # Deeper headings are read as their own sentence inside the section
            target = raw_sections[-1][1] if raw_sections else preamble
            target.extend(["", _with_stop(strip_inline_markdown(h3.group(1))), ""])
        elif raw_sections:
            raw_sections[-1][1].append(line)
        else:
            preamble.append(line)

    intro = _join_paragraphs(preamble)
    sections: list[tuple[str, str]] = []
    for i, (heading, lines) in enumerate(raw_sections):
        body = _join_paragraphs(lines)
        spoken = " ".join(p for p in (_with_stop(heading), body) if p)
        if i == 0:
            lead = " ".join(p for p in (_with_stop(title), intro) if p)
            spoken = " ".join(p for p in (lead, spoken) if p)
        sections.append((heading or f"Part {i + 1}", spoken))

    if not sections:
        spoken = " ".join(p for p in (_with_stop(title), intro) if p)
        if spoken:
            sections.append((title or "Briefing", spoken))
    return IngestDoc(title=title or "Daily briefing", sections=sections)
