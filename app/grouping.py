"""Group near-identical notices on a results page.

One buyer often puts one framework out per town as separate notices:
Akademiska Hus's "Ramavtal Tak och plåtarbeten Lund Alnarp", "... Karlstad",
"... Uppsala", "... Gävle", "... -Luleå", all with the same deadline, filled
the first screen of a search for "städning" in December 2026. Shown as one
card, with the others as short links under it ("Karlstad · Uppsala · …").

Two notices group when they have the same buyer and the same deadline date
and their titles share their first words: at least MIN_WORDS words and at
least SHARE of the shorter title. Only notices on the same page are grouped,
so paging and counts are unchanged.
"""
from __future__ import annotations

import re

MIN_WORDS = 3
SHARE = 0.6

_WORD = re.compile(r"[0-9A-Za-zÀ-ÿ]+")


def _words(title: str) -> list[str]:
    return _WORD.findall((title or "").casefold())


def _buyer(authority: str) -> str:
    # "Akademiska Hus Aktiebolag, Göteborg" and "…, GÖTEBORG" are one buyer.
    return (authority or "").split(",")[0].strip().casefold()


def _shared(a: list[str], b: list[str]) -> int:
    n = 0
    for x, y in zip(a, b):
        if x != y:
            break
        n += 1
    return n


def _rest(title: str, n_words: int) -> str:
    """The title after its first n words: "Ramavtal Tak och plåtarbeten
    -Luleå" with 4 → "Luleå"."""
    matches = list(_WORD.finditer(title or ""))
    if n_words >= len(matches):
        return ""
    return (title or "")[matches[n_words].start():].strip(" -–—,:;/")


def group_similar(items: list[dict]) -> list[dict]:
    """The items with near-identical ones folded into the first: it gains
    "siblings" [{"id", "label"}] in page order. Order is otherwise kept."""
    out: list[dict] = []
    groups: list[tuple[str, str, list[str], dict]] = []   # buyer, date, shared words, head
    for item in items:
        words = _words(item.get("title"))
        buyer = _buyer(item.get("authority"))
        day = (item.get("deadline") or "")[:10]
        placed = False
        if buyer and day and len(words) >= MIN_WORDS:
            for i, (g_buyer, g_day, g_words, head) in enumerate(groups):
                if g_buyer != buyer or g_day != day:
                    continue
                n = _shared(g_words, words)
                if n >= MIN_WORDS and n >= SHARE * min(len(g_words), len(words)):
                    head.setdefault("siblings", []).append({"id": item.get("id"), "title": item.get("title")})
                    groups[i] = (g_buyer, g_day, g_words[:n], head)
                    placed = True
                    break
        if not placed:
            out.append(item)
            groups.append((buyer, day, words, item))
    # Labels once the shared start is final: what tells each one apart.
    for buyer, day, shared, head in groups:
        sibs = head.get("siblings")
        if not sibs:
            continue
        n = len(shared)
        head["group_label"] = _rest(head.get("title"), n) or head.get("title")
        for s in sibs:
            s["label"] = _rest(s["title"], n) or s["title"]
    return out
