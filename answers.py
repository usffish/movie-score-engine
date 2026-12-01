"""
answers.py
==========
Answers for --manual's questions, read from a CSV file (--answers) so runs
can be scripted.

The file has three columns, one answer per line:

    title,field,value
    Josephine,year,2026
    Josephine,imdb,8.0
    The Strangers: Chapters 3,title,The Strangers: Chapter 3
    Pluto,imdb_id,tt36580813

Fields:
    year        release year (1870-2100), as at the year prompt
    imdb_id     pin the row to one IMDb title (tt1234567)
    title       rename the row (fix a typo); other lines may use either name
    metacritic  Metascore (0-100)
    reviews     critic review count (0+)
    letterboxd  Letterboxd rating (0.0-5.0)
    imdb        IMDb rating (0.0-10.0)

Blank lines and lines whose title starts with # are ignored.
"""

import csv
import re
from dataclasses import dataclass, field
from pathlib import Path


class AnswersError(ValueError):
    """The answers file can't be used; the message lists every problem."""


def _int_in(lo, hi):
    def parse(text):
        try:
            value = int(text)
        except ValueError:
            raise ValueError("is not a whole number") from None
        if not lo <= value <= hi:
            raise ValueError(f"must be {lo}-{hi}")
        return value
    return parse


def _float_in(lo, hi):
    def parse(text):
        try:
            value = float(text)
        except ValueError:
            raise ValueError("is not a number") from None
        if not lo <= value <= hi:
            raise ValueError(f"must be {lo}-{hi}")
        return value
    return parse


def _imdb_id(text):
    if not re.match(r"^tt\d{7,}$", text):
        raise ValueError("must look like tt1234567")
    return text


def _title(text):
    if not text:
        raise ValueError("can't be blank")
    return text


# Field name (and aliases) -> (RawScores field or answer kind, parser).
_FIELDS = {
    "year": ("year", _int_in(1870, 2100)),
    "imdb_id": ("imdb_id", _imdb_id),
    "imdbid": ("imdb_id", _imdb_id),
    "title": ("title", _title),
    "rename": ("title", _title),
    "metacritic": ("metascore", _int_in(0, 100)),
    "metascore": ("metascore", _int_in(0, 100)),
    "reviews": ("review_count", _int_in(0, 100_000)),
    "letterboxd": ("letterboxd_rating", _float_in(0.0, 5.0)),
    "imdb": ("imdb_rating", _float_in(0.0, 10.0)),
}


@dataclass
class Answers:
    renames: dict = field(default_factory=dict)   # old title -> new title
    years: dict = field(default_factory=dict)     # title -> year
    imdb_ids: dict = field(default_factory=dict)  # title -> tt…
    scores: dict = field(default_factory=dict)    # title -> {RawScores field: value}

    def titles(self) -> set:
        """Every title answered for, under its new name when renamed."""
        return set(self.renames.values()) | set(self.years) | set(self.imdb_ids) | set(self.scores)


def load_answers(path) -> Answers:
    """Read and check an answers CSV. Raises AnswersError listing every bad line."""
    path = Path(path)
    try:
        text = path.read_text(encoding="utf-8-sig")
    except OSError as exc:
        raise AnswersError(f"Can't read answers file {path}: {exc}") from None

    reader = csv.reader(text.splitlines())
    rows = [(n, row) for n, row in enumerate(reader, start=1)]
    rows = [(n, [c.strip() for c in row]) for n, row in rows if any(c.strip() for c in row)]
    if not rows or [c.lower() for c in rows[0][1][:3]] != ["title", "field", "value"]:
        raise AnswersError(f"{path}: the first line must be the header: title,field,value")

    answers = Answers()
    seen: dict = {}
    errors = []
    for n, row in rows[1:]:
        if row[0].startswith("#"):
            continue
        if len(row) < 3:
            errors.append(f"line {n}: expected title,field,value")
            continue
        title, name, raw = row[0], row[1].lower(), ",".join(row[2:]).strip()
        if not title:
            errors.append(f"line {n}: title is blank")
            continue
        if name not in _FIELDS:
            errors.append(f"line {n}: unknown field '{row[1]}' "
                          f"(use year, imdb_id, title, metacritic, reviews, letterboxd or imdb)")
            continue
        key, parse = _FIELDS[name]
        try:
            value = parse(raw)
        except ValueError as exc:
            errors.append(f"line {n}: {row[1]} '{raw}' {exc}")
            continue
        if seen.get((title, key), value) != value:
            errors.append(f"line {n}: a different {row[1]} for '{title}' is already given")
            continue
        seen[(title, key)] = value

        if key == "title":
            answers.renames[title] = value
        elif key == "year":
            answers.years[title] = value
        elif key == "imdb_id":
            answers.imdb_ids[title] = value
        else:
            answers.scores.setdefault(title, {})[key] = value

    if errors:
        raise AnswersError(f"{path} has problems:\n  " + "\n  ".join(errors))

    # Lines for a renamed movie may use either name; file them under the new one.
    for old, new in answers.renames.items():
        for table in (answers.years, answers.imdb_ids):
            if old in table:
                table.setdefault(new, table.pop(old))
        if old in answers.scores:
            merged = answers.scores.pop(old)
            merged.update(answers.scores.get(new, {}))
            answers.scores[new] = merged
    return answers
