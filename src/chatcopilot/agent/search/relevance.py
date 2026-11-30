"""Lightweight relevance filtering for noisy search engines."""

from __future__ import annotations

import re
import unicodedata
from typing import Any, Iterable
from urllib.parse import urlparse

_TOKEN_RE = re.compile(r"[a-z0-9]+|[\u3400-\u9fff]+")
_STOP_WORDS = {"the", "and", "for", "with", "latest", "最新", "什么", "如何", "一下", "怎么", "哪些"}
_MAX_ITEMS = 15


def filter_relevant_items(
    items: Iterable[dict[str, Any]],
    *,
    query: str,
    min_score: int = 1,
    max_items: int = _MAX_ITEMS,
) -> list[dict[str, Any]]:
    """Return best search items after cheap token/host scoring."""

    query_tokens = _tokens(query)
    scored: list[tuple[int, int, dict[str, Any]]] = []
    for index, item in enumerate(items):
        score = _score_item(item, query_tokens)
        if score >= min_score:
            enriched = dict(item)
            enriched["relevance_score"] = score
            scored.append((score, -index, enriched))
    scored.sort(reverse=True)
    return [item for _score, _order, item in scored[:max_items]]


def _score_item(item: dict[str, Any], query_tokens: set[str]) -> int:
    title = str(item.get("title") or "")
    snippet = str(item.get("snippet") or "")
    url = str(item.get("url") or "")
    host = urlparse(url).netloc.casefold()
    title = unicodedata.normalize("NFKC", title).casefold()
    haystack = f"{title} {unicodedata.normalize('NFKC', snippet).casefold()} {host}"
    score = 0
    for token in query_tokens:
        if token in haystack:
            score += 1
        if token in title:
            score += 1
        if token in host:
            score += 1
    if url.startswith("http"):
        score += 1
    if _looks_like_noise(title, snippet, host):
        score -= 3
    return score


def _tokens(text: str) -> set[str]:
    tokens: set[str] = set()
    for word in _TOKEN_RE.findall(unicodedata.normalize("NFKC", text).casefold()):
        tokens.add(word)
        if not word.isascii():
            tokens.update(word[i:i + 2] for i in range(len(word) - 1))
    return tokens - _STOP_WORDS


def _looks_like_noise(title: str, snippet: str, host: str) -> bool:
    text = f"{title} {snippet} {host}".casefold()
    noise_markers = (
        "captcha",
        "robot check",
        "unusual traffic",
        "login",
        "sign in",
        "广告",
        "推广",
    )
    return any(marker in text for marker in noise_markers)


__all__ = ["filter_relevant_items"]
