"""
scraper/titles.py
=================
Fallback search titles for screenings listed under a decorated name, such as
"Dr Seuss' How The Grinch Stole Christmas (2000): 25th Anniversary" or
"Gone with the Wind (2026 Event)".

These are fallbacks only. The title as written is always searched first, and a
variant is tried only for a source that couldn't find it. That keeps films
whose real name contains one of these words ("Anniversary", "The Event",
"Encore") working as before:

- Decorations are removed only from the end of the title, and only after a
  separator (": 25th Anniversary", " - Re-release") or inside brackets
  ("(2026 Event)"). A title that is nothing but the word is left alone.
- Removing a possessive credit ("Lee Cronin's The Mummy" -> "The Mummy") is
  only allowed when the release year is known, so the year check rules out
  older films with the shorter name.
- Every result still goes through the scrapers' usual year checks.
"""

import re
from dataclasses import dataclass
from typing import Optional


@dataclass(frozen=True)
class TitleVariant:
    title: str
    year_hint: Optional[int]  # release year written in the listing, e.g. "(2000)"
    needs_year: bool          # only safe to search when the release year is known


# Words marking a listing as a special screening of an existing film.
_DECORATION = (
    r"(?:"
    r"\d+(?:st|nd|rd|th)\s+anniversary(?:\s+(?:edition|re-?release|screening|event))?"
    r"|(?:\d{4}\s+)?(?:re-?release|re-?issue|special\s+event|fan\s+event|event|encore|screening)"
    r"|(?:4k\s+)?(?:remaster(?:ed)?|restoration|restored)"
    r"|imax(?:\s+3d)?|3d"
    r"|sing-?along"
    r"|director'?s\s+cut|extended\s+(?:edition|cut)"
    r")"
)

_BRACKETED = re.compile(rf"\s*[(\[]\s*{_DECORATION}\s*[)\]]\s*$", re.IGNORECASE)
_AFTER_SEPARATOR = re.compile(rf"\s*(?::|\s[-–—])\s*{_DECORATION}\s*$", re.IGNORECASE)
_BARE_YEAR = re.compile(r"\s*\((\d{4})\)\s*$")
# One to three capitalised words ending in a possessive: "Dr Seuss'", "Lee Cronin's".
_POSSESSIVE = re.compile(
    r"^(?:[A-Z][\w.]*\s+){0,2}[A-Z][\w.]*(?:'s|s'|’s|s’)\s+(?P<rest>.+)$"
)


def title_variants(title: str) -> list[TitleVariant]:
    """
    Shorter titles to search when a source can't find *title*, most
    specific first. Returns [] for a title with no decoration.
    """
    variants: list[TitleVariant] = []
    current = title.strip()
    hint: Optional[int] = None

    # Peel decorations and a bare "(2000)" off the end until none is left.
    while True:
        stripped = _BRACKETED.sub("", current)
        if stripped == current:
            stripped = _AFTER_SEPARATOR.sub("", current)
        if stripped != current and stripped.strip():
            current = stripped.strip()
            continue
        match = _BARE_YEAR.search(current)
        if match and current[:match.start()].strip():
            hint = int(match.group(1))
            current = current[:match.start()].strip()
            continue
        break
    variants.append(TitleVariant(current, hint, False))

    match = _POSSESSIVE.match(current)
    # Keep at least two words, so "Ocean's Eleven" doesn't become "Eleven".
    if match and len(match.group("rest").split()) >= 2:
        variants.append(TitleVariant(match.group("rest").strip(), hint, True))

    seen = {title.strip()}
    unique = []
    for variant in variants:
        if variant.title not in seen:
            seen.add(variant.title)
            unique.append(variant)
    return unique
