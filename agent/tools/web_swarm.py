"""Concurrent web-swarming tool using public RSS/Atom feeds + memory deduplication."""

from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET

from agent.memory import AgentMemory
from config import AgentConfig


USER_AGENT = "MohsinAgenticAutopilot/1.0 (+https://mohsinalvi1-coder.github.io/)"


def _strip_ns(tag: str) -> str:
    return tag.rsplit("}", 1)[-1].lower()


def _fetch_single_feed(source_name: str, url: str, timeout: int = 10) -> list[dict[str, str]]:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read()

    root = ET.fromstring(raw)
    items: list[dict[str, str]] = []

    # Handle RSS (<item>) and Atom (<entry>)
    for elem in root.iter():
        tag = _strip_ns(elem.tag)
        if tag not in ("item", "entry"):
            continue
        title = ""
        link = ""
        published = ""
        summary = ""
        for child in elem:
            ctag = _strip_ns(child.tag)
            text = (child.text or "").strip()
            if ctag == "title" and not title:
                title = text
            elif ctag == "link" and not link:
                link = text or child.attrib.get("href", "").strip()
            elif ctag in ("pubdate", "published", "updated") and not published:
                published = text
            elif ctag in ("description", "summary") and not summary:
                summary = text[:280]
        if title and link:
            items.append(
                {
                    "source": source_name,
                    "title": title,
                    "url": link,
                    "published": published,
                    "summary": summary,
                }
            )
    return items


def swarm_web_updates(
    config: AgentConfig,
    memory: AgentMemory,
    max_items: int = 12,
    deduplicate: bool = True,
    record_seen: bool = True,
) -> dict[str, Any]:
    """Fan out across configured feeds in parallel, score by topic keywords, and deduplicate."""
    all_items: list[dict[str, str]] = []
    errors: list[dict[str, str]] = []

    with ThreadPoolExecutor(max_workers=min(6, max(1, len(config.rss_feeds)))) as pool:
        futures = {
            pool.submit(_fetch_single_feed, name, url): (name, url)
            for name, url in config.rss_feeds.items()
        }
        for future in as_completed(futures):
            name, url = futures[future]
            try:
                all_items.extend(future.result())
            except (urllib.error.URLError, ET.ParseError, TimeoutError, OSError) as exc:
                errors.append({"source": name, "url": url, "error": str(exc)})

    keywords = [k.lower() for k in config.topic_keywords]
    matched: list[dict[str, Any]] = []
    for item in all_items:
        haystack = f"{item['title']} {item['summary']}".lower()
        hits = [kw for kw in keywords if kw in haystack]
        if hits:
            matched.append({**item, "matched_keywords": hits})

    if deduplicate:
        matched = memory.filter_new_items(
            matched, key_field="url", category="web_swarm", record=record_seen
        )

    matched.sort(key=lambda x: len(x["matched_keywords"]), reverse=True)
    return {
        "total_fetched": len(all_items),
        "new_relevant_count": len(matched[:max_items]),
        "items": matched[:max_items],
        "feed_errors": errors,
    }
