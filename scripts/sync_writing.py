#!/usr/bin/env python3
"""Sync recent articles from milindu.si and superintelligence.buzz into README.md."""

from __future__ import annotations

import argparse
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import html
from pathlib import Path
import re
import ssl
import sys
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET

START_MARKER = "<!-- WRITING:START -->"
END_MARKER = "<!-- WRITING:END -->"
MAX_TAKEAWAY_CHARS = 165
TOTAL_ITEMS = 4
PER_FEED_TARGET = 2

FEEDS = (
    ("milindu.si", "https://milindu.si/rss.xml"),
    ("superintelligence.buzz", "https://superintelligence.buzz/rss.xml"),
)

ABBREVIATIONS = ("u.s.", "e.g.", "i.e.", "vs.", "dr.", "mr.", "ms.", "prof.")


@dataclass(frozen=True)
class Article:
    """Normalized RSS article entry."""

    source: str
    date_iso: str
    timestamp: float
    title: str
    url: str
    takeaway: str
    tag: str


def build_ssl_context() -> ssl.SSLContext:
    """Create a verified SSL context, falling back to system CA bundles if Python lacks one."""
    paths = ssl.get_default_verify_paths()
    has_default_ca = (paths.cafile and Path(paths.cafile).is_file()) or (
        paths.capath and Path(paths.capath).is_dir()
    )
    if has_default_ca:
        return ssl.create_default_context()

    for candidate in (
        "/etc/ssl/cert.pem",
        "/etc/ssl/certs/ca-certificates.crt",
        "/opt/homebrew/etc/ca-certificates/cert.pem",
    ):
        if Path(candidate).is_file():
            return ssl.create_default_context(cafile=candidate)

    return ssl.create_default_context()


def fetch_xml(url: str, timeout: int = 15) -> bytes:
    """Fetch raw XML bytes from an RSS feed URL."""
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "agentmilindu-profile-sync/1.0 (+https://github.com/agentmilindu/agentmilindu)",
            "Accept": "application/rss+xml, application/xml, text/xml;q=0.9, */*;q=0.8",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout, context=build_ssl_context()) as resp:
        return resp.read()


def clean_text(raw: str | None) -> str:
    """Unescape HTML entities, strip tags, and normalize whitespace."""
    if not raw:
        return ""
    text = html.unescape(raw)
    text = re.sub(r"<[^>]+>", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text


def escape_markdown(text: str) -> str:
    """Escape characters that could disrupt inline Markdown links or emphasis."""
    for ch in ("\\", "[", "]", "*", "|"):
        text = text.replace(ch, f"\\{ch}")
    return text


def parse_pub_date(raw_date: str | None) -> tuple[str, float]:
    """Parse an RSS pubDate string into (YYYY-MM-DD, unix_timestamp)."""
    if not raw_date:
        now = datetime.now(timezone.utc)
        return now.strftime("%Y-%m-%d"), now.timestamp()
    dt = parsedate_to_datetime(raw_date.strip())
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    dt_utc = dt.astimezone(timezone.utc)
    return dt_utc.strftime("%Y-%m-%d"), dt_utc.timestamp()


def extract_first_sentence(text: str, max_chars: int = MAX_TAKEAWAY_CHARS) -> str:
    """Extract the first complete sentence without splitting on decimals or abbreviations."""
    if not text:
        return ""

    split_idx: int | None = None
    for match in re.finditer(r"([.!?])(?=\s|$)", text):
        end_pos = match.end()
        punct_pos = match.start()
        char = text[punct_pos]

        # Skip decimal numbers like 1.5 or 99.99
        if char == "." and punct_pos > 0 and text[punct_pos - 1].isdigit():
            after = text[end_pos:].lstrip()
            if after and after[0].isdigit():
                continue

        # Skip common abbreviations (e.g., U.S., e.g., i.e.)
        prefix = text[:end_pos].lower()
        if any(prefix.endswith(abbr) for abbr in ABBREVIATIONS):
            continue

        # Skip single-letter initials like "K. R. Sterling"
        if char == "." and (punct_pos == 1 or (punct_pos >= 2 and text[punct_pos - 2].isspace())):
            if text[punct_pos - 1].isalpha():
                continue

        split_idx = end_pos
        break

    sentence = text[:split_idx].strip() if split_idx else text.strip()
    if len(sentence) > max_chars:
        truncated = sentence[: max_chars - 1].rsplit(" ", 1)[0].rstrip(",;:-")
        sentence = f"{truncated}…"
    return sentence


def category_to_tag(category: str) -> str:
    """Convert an editorial category label into a compact hashtag."""
    cleaned = category.replace("&", " ")
    tokens = [part for part in re.split(r"[^A-Za-z0-9]+", cleaned) if part]
    if not tokens:
        return "#Essay"
    return "#" + "-".join(tokens)


def normalize_entry(source: str, raw_title: str, url: str, raw_desc: str, raw_date: str) -> Article:
    """Normalize an RSS <item> into an Article record."""
    title = clean_text(raw_title)
    desc = clean_text(raw_desc)
    date_iso, ts = parse_pub_date(raw_date)

    tag = "#Lab-Notes"
    if source == "superintelligence.buzz":
        cat_match = re.match(r"^\[([^\]]+)\]\s*(.+)$", title)
        if cat_match:
            tag = category_to_tag(cat_match.group(1))
            title = cat_match.group(2).strip()
        else:
            tag = "#Essay"
        title = re.sub(r"\s+[—-]\s+By\s+.+$", "", title).strip()
    elif source == "milindu.si":
        lowered = f"{title} {desc}".lower()
        if any(keyword in lowered for keyword in ("token", "a2ui", "judge", "prompt")):
            tag = "#Field-Notes"

    takeaway = extract_first_sentence(desc)
    return Article(
        source=source,
        date_iso=date_iso,
        timestamp=ts,
        title=escape_markdown(title),
        url=url.strip(),
        takeaway=escape_markdown(takeaway),
        tag=tag,
    )


def parse_feed(source: str, xml_bytes: bytes) -> list[Article]:
    """Parse RSS 2.0 XML bytes into a newest-first list of Articles."""
    root = ET.fromstring(xml_bytes)
    items = root.findall("./channel/item")
    articles: list[Article] = []
    for item in items:
        raw_title = item.findtext("title") or ""
        link = (item.findtext("link") or "").strip()
        raw_desc = item.findtext("description") or ""
        raw_date = item.findtext("pubDate") or ""
        if not raw_title or not link:
            continue
        articles.append(normalize_entry(source, raw_title, link, raw_desc, raw_date))
    articles.sort(key=lambda a: a.timestamp, reverse=True)
    return articles


def select_balanced(by_source: dict[str, list[Article]], total: int = TOTAL_ITEMS) -> list[Article]:
    """Select up to PER_FEED_TARGET newest articles per feed, backfill to total, and sort newest-first."""
    chosen: list[Article] = []
    leftovers: list[Article] = []

    for source, _ in FEEDS:
        items = by_source.get(source, [])
        chosen.extend(items[:PER_FEED_TARGET])
        leftovers.extend(items[PER_FEED_TARGET:])

    if len(chosen) < total:
        leftovers.sort(key=lambda a: a.timestamp, reverse=True)
        chosen.extend(leftovers[: total - len(chosen)])

    chosen.sort(key=lambda a: a.timestamp, reverse=True)
    return chosen[:total]


def format_markdown(articles: list[Article]) -> str:
    """Render selected articles as a clean editorial bulleted index."""
    lines = []
    for article in articles:
        takeaway_part = f" — *{article.takeaway}*" if article.takeaway else ""
        lines.append(
            f"- `{article.date_iso}` · **[{article.title}]({article.url})**"
            f"{takeaway_part} (`{article.tag}` · `{article.source}`)"
        )
    return "\n".join(lines)


def update_readme(readme_path: Path, rendered_block: str, dry_run: bool) -> bool:
    """Replace the WRITING section in README.md. Returns True if content changed."""
    content = readme_path.read_text(encoding="utf-8")
    start_idx = content.find(START_MARKER)
    end_idx = content.find(END_MARKER)
    if start_idx == -1 or end_idx == -1 or end_idx < start_idx:
        raise ValueError(f"Missing or invalid {START_MARKER} / {END_MARKER} markers in {readme_path}")

    before = content[: start_idx + len(START_MARKER)]
    after = content[end_idx:]
    updated = f"{before}\n{rendered_block}\n{after}"

    if dry_run:
        print(rendered_block)
        return updated != content

    if updated == content:
        return False

    readme_path.write_text(updated, encoding="utf-8")
    return True


def main() -> int:
    parser = argparse.ArgumentParser(description="Sync latest RSS writing entries into README.md.")
    parser.add_argument(
        "--readme",
        type=Path,
        default=Path(__file__).resolve().parent.parent / "README.md",
        help="Path to target README.md",
    )
    parser.add_argument("--dry-run", action="store_true", help="Print rendered list without editing README.md")
    args = parser.parse_args()

    by_source: dict[str, list[Article]] = {}
    errors: list[str] = []

    for source, url in FEEDS:
        try:
            xml_bytes = fetch_xml(url)
            by_source[source] = parse_feed(source, xml_bytes)
        except (urllib.error.URLError, ET.ParseError, TimeoutError, ValueError) as exc:
            errors.append(f"{source}: {exc}")

    if not any(by_source.values()):
        print("Error: failed to fetch any articles from all RSS feeds:", file=sys.stderr)
        for err in errors:
            print(f"  - {err}", file=sys.stderr)
        return 1

    if errors:
        for err in errors:
            print(f"Warning: partial feed failure ({err})", file=sys.stderr)

    selected = select_balanced(by_source)
    rendered = format_markdown(selected)
    changed = update_readme(args.readme, rendered, dry_run=args.dry_run)

    if args.dry_run:
        return 0

    status = "Updated" if changed else "No changes in"
    print(f"{status} {args.readme} with {len(selected)} articles.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
