#!/usr/bin/env python3
"""
update_scores.py
================
Reads Movies.xlsx, fetches the latest Metacritic / Letterboxd / IMDB scores
for every movie, recalculates the composite score, and writes the results
back to the same file (pass --output to write to a separate file instead).

Usage
-----
    python update_scores.py                        # update all movies
    python update_scores.py --limit 10             # only 10 random movies (testing)
    python update_scores.py --movie "Boogie Nights" # single movie
    python update_scores.py --input my_list.xlsx   # custom input file
    python update_scores.py --delay 1.5            # seconds between requests
    python update_scores.py --api-key YOUR_KEY     # OMDb API key
    python update_scores.py --smart-update         # skip recently-stable movies
    python update_scores.py --manual               # prompt for missing values
    python update_scores.py --random               # process movies in random order

Output columns added / updated
-------------------------------
    Metacritic      - Metascore (0-100)
    st.Metacritic   - normalised 0-1
    Reviews         - number of critic reviews
    Letterboxd      - average rating (0-5)
    st.Letterboxd   - normalised 0-1
    IMDB            - IMDB rating (0-10)
    st.IMDB         - normalised 0-1
    TRUE            - composite score (weighted average of the three normalised scores)
    LastUpdated     - ISO date of last successful fetch (YYYY-MM-DD)
    StableWeeks     - consecutive weeks the composite score has been within ±0.05
                      and no blank or hand-typed score has changed
    SkippedOn       - ISO date a --manual prompt for the row was last left blank
    SkipWeeks       - times running it was left blank; weeks before asking again
"""

import argparse
import dataclasses
import difflib
import logging
import os
import random
import shutil
import subprocess
import sys
import time
from datetime import date, datetime
from pathlib import Path
from typing import Optional

from dotenv import load_dotenv
from tqdm import tqdm

from excel import (
    MANUAL_FIELDS,
    SCORE_COLUMN_MAP,
    ensure_headers,
    extend_table_to_stability_cols,
    get_header_map,
    load_workbook_from_path,
    migrate_stability_columns,
    read_existing_scores,
    read_gap_state,
    read_imdb_ids,
    read_manual_fields,
    read_prev_composite,
    read_years,
    should_ask,
    should_update,
    update_skip,
    update_stability,
    write_imdb_id,
    write_manual_fields,
)
from answers import Answers, AnswersError, load_answers
from manual import apply_manual_entry, has_blank_scores, prompt_title_fixes, prompt_unknown_years
from scoring import (
    NormalisedScores,
    RawScores,
    compute_all_composites,
    normalise_all,
    normalise_column,
    compute_composite,
    compute_global_anchors,
    format_source_years,
    resolve_year,
)
from scraper.http import RateLimiter, normalise_title, titles_match, years_differ
from scraper.gemini_resolver import GeminiResolver, ID_KEYS as GEMINI_ID_KEYS
from scraper.imdb_ratings import ImdbRatings
from scraper.letterboxd_scraper import (
    get_letterboxd_data,
    get_letterboxd_data_with_imdb_id,
    get_letterboxd_data_with_slug,
)
from scraper.metacritic_scraper import get_metacritic_data, get_metacritic_data_with_slug
from scraper.omdb_client import find_films_in_year, get_omdb_data, get_omdb_data_with_id
from scraper.titles import title_variants

load_dotenv()

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)-8s  %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Pass 1: Fetch all raw scores (with Gemini retry for failures)
# ---------------------------------------------------------------------------

def _gemini_match_ok(source: str, gemini_id: str, title: str,
                     expected_year: Optional[int], result: dict) -> bool:
    """
    Check that the page a Gemini-supplied ID/slug points to is the movie we
    asked about: same title, and release year within tolerance of the
    expected one.  Gemini can invent IDs (e.g. an IMDb ID for an unrelated
    TV episode), and an unchecked one would put another film's score in the
    workbook.
    """
    found_title, found_year = result.get("title"), result.get("year")
    if found_title is None:
        return False  # not found, nothing to use
    # A screening listed as "Film (2026 Event)" is the film's own page.
    names = [title] + [
        v.title for v in title_variants(title)
        if expected_year is not None or not v.needs_year
    ]
    if not any(titles_match(found_title, name) for name in names):
        logger.warning(
            "Gemini: rejected %s '%s' for '%s' — it's '%s' (%s)",
            source, gemini_id, title, found_title, found_year,
        )
        return False
    if expected_year is not None and years_differ(found_year, expected_year):
        logger.warning(
            "Gemini: rejected %s '%s' for '%s' — it's from %s, expected %s",
            source, gemini_id, title, found_year, expected_year,
        )
        return False
    return True


def _looks_like_typo(asked: str, found: str) -> bool:
    """
    True when *found* differs from *asked* by a few characters, like a typo
    ("Chapters 3" / "Chapter 3"): at most 2, or 1 per 10 characters for
    long titles.  A dropped or added word is a different name, not a typo.
    """
    a, b = normalise_title(asked), normalise_title(found)
    if a == b:
        return False
    changed = sum(
        max(i2 - i1, j2 - j1)
        for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(None, a, b).get_opcodes()
        if tag != "equal"
    )
    return changed <= max(2, min(len(a), len(b)) // 10)


def _title_year_hint(title: str) -> Optional[int]:
    """The release year written in a listing like 'Film (2000): 25th Anniversary'."""
    return next((v.year_hint for v in title_variants(title) if v.year_hint), None)


def _try_title_variants(title, year, omdb, mc, lb, api_key, rate_limiter, delay):
    """
    For each source that couldn't find *title*, try the plain film title of
    a decorated screening listing ("Gone with the Wind (2026 Event)" ->
    "Gone with the Wind").  The title as written was already tried, so films
    whose real name contains such a word are unaffected.  Returns the
    (omdb, mc, lb) results, with any found under a shorter title swapped in.
    """
    missing = {
        name for name, found in (
            ("OMDb", omdb.get("imdb_id")),
            ("Metacritic", mc.get("url")),
            ("Letterboxd", lb.get("url")),
        ) if not found
    }
    variants = title_variants(title) if missing else []
    if not variants:
        return omdb, mc, lb

    # Year the sources that did find it agree on, to check shorter titles against.
    agreed = resolve_year(None, {
        "OMDb": omdb.get("year"), "Metacritic": mc.get("year"), "Letterboxd": lb.get("year"),
    })

    def found_as(source, variant, variant_year):
        logger.info("%s: found '%s' as '%s'%s", source, title, variant.title,
                    f" ({variant_year})" if variant_year else "")
        missing.discard(source)

    for variant in variants:
        variant_year = variant.year_hint or year or agreed
        if variant.needs_year and variant_year is None:
            continue  # "Lee Cronin's The Mummy" -> "The Mummy" only with a year to check
        if "OMDb" in missing:
            result = get_omdb_data(variant.title, api_key, year=variant_year, resolver=None,
                                   rate_limiter=rate_limiter)
            time.sleep(delay)
            if result.get("imdb_id"):
                omdb = result
                found_as("OMDb", variant, variant_year)
        if "Metacritic" in missing:
            result = get_metacritic_data(variant.title, year=variant_year, resolver=None,
                                         rate_limiter=rate_limiter)
            time.sleep(delay)
            if result.get("url"):
                mc = result
                found_as("Metacritic", variant, variant_year)
        if "Letterboxd" in missing:
            result = get_letterboxd_data(variant.title, year=variant_year, resolver=None,
                                         rate_limiter=rate_limiter, imdb_id=omdb.get("imdb_id"))
            time.sleep(delay)
            if result.get("url"):
                lb = result
                found_as("Letterboxd", variant, variant_year)
        if not missing:
            break
    return omdb, mc, lb


def fetch_all(
    movies: list[str],
    api_key: str,
    delay: float = 1.0,
    verbose: bool = False,
    resolver=None,
    rate_limiter=None,
    years: Optional[dict] = None,
    imdb_ids: Optional[dict] = None,
    imdb_ratings=None,
    typo_suggestions: Optional[dict] = None,
) -> tuple[list[RawScores], list[str]]:
    """
    Two-pass fetch: first run all scrapers, then retry failed ones with Gemini-resolved slugs.

    Pass 1: Run all scrapers for all movies (no Gemini).  A source that can't
            find a decorated screening title ("… (2026 Event)", "…: 25th
            Anniversary") is retried with the plain film title.
    Pass 2: For movies some source couldn't find at all, ask Gemini (told the
            year) for just those sources' IDs/slugs, verify each answer, and
            retry only those scrapers.  Gemini runs at most once per movie.
    Then IMDb ratings OMDb didn't have are looked up in IMDb's daily dataset
    (*imdb_ratings*, an ImdbRatings), by the IMDb ID OMDb matched.

    years maps title -> release year (from the optional Year column); a known
    year disambiguates films that share a title.  imdb_ids maps title -> the
    IMDb ID the row is pinned to (IMDbID column), for films that share a
    title and a year.  typo_suggestions, when given, is filled with
    title -> a near-identical title Gemini found, for likely typos.

    Returns:
        (raw_scores: list[RawScores], failed: list[str])
        where failed contains titles of movies that still failed after retry.
    """
    years = years or {}
    imdb_ids = imdb_ids or {}
    raw_scores = []
    failed = []
    failed_for_retry: dict = {}  # title -> Gemini ID keys for sources that didn't find it
    found_ids: dict = {}         # title -> IMDb ID OMDb matched, for the IMDb dataset lookup

    for title in tqdm(movies, desc="Fetching scores (pass 1)", unit="movie"):
        year = years.get(title)
        pinned = imdb_ids.get(title)
        logger.info("Fetching: %s%s", title, f" ({year})" if year else "")
        try:
            omdb = None
            if pinned:
                omdb = get_omdb_data_with_id(api_key, pinned, rate_limiter=rate_limiter)
                if omdb.get("imdb_id") is None:
                    logger.warning("OMDb: pinned IMDb ID %s for '%s' not found — searching by title",
                                   pinned, title)
                    omdb = None
            if omdb is None:
                omdb = get_omdb_data(title, api_key, year=year, resolver=None, rate_limiter=rate_limiter)
            time.sleep(delay)

            mc = get_metacritic_data(title, year=year, resolver=None, rate_limiter=rate_limiter)
            time.sleep(delay)

            lb = None
            if pinned:
                lb = get_letterboxd_data_with_imdb_id(pinned, rate_limiter=rate_limiter)
                if lb.get("url") is None:
                    lb = None
            if lb is None:
                lb = get_letterboxd_data(title, year=year, resolver=None, rate_limiter=rate_limiter,
                                         imdb_id=omdb.get("imdb_id"))
            time.sleep(delay)

            omdb, mc, lb = _try_title_variants(
                title, year, omdb, mc, lb, api_key, rate_limiter, delay,
            )
            found_ids[title] = omdb.get("imdb_id")

            scraped_metascore = mc.get("metascore")
            omdb_metascore = omdb.get("metascore") if omdb.get("imdb_id") else None
            metascore = scraped_metascore if scraped_metascore is not None else omdb_metascore

            source_years = {
                "Metacritic": mc.get("year"),
                "Letterboxd": lb.get("year"),
                "OMDb": omdb.get("year"),
            }
            resolved_year = resolve_year(year, source_years)
            if year is None and resolved_year is None and any(source_years.values()):
                logger.warning(
                    "Year: sources matched different films for '%s' (%s) — "
                    "set the Year column to pick one",
                    title, format_source_years(source_years),
                )

            raw_scores.append(RawScores(
                title=title,
                metascore=metascore,
                imdb_rating=omdb.get("imdb_rating"),
                review_count=mc.get("review_count", 0),
                letterboxd_rating=lb.get("rating"),
                year=resolved_year,
                source_years=source_years,
            ))

            if resolver is not None:
                # Only ask Gemini about sources that couldn't find the film.
                # A found page with no score yet (a new release with no IMDB
                # rating on OMDb, say) isn't something a better ID can fix.
                not_found = set()
                if omdb.get("imdb_id") is None:
                    not_found.add("imdb_id")
                if mc.get("url") is None:
                    not_found.add("metacritic_slug")
                if lb.get("url") is None:
                    not_found.add("letterboxd_slug")
                if not_found:
                    failed_for_retry[title] = not_found

        except Exception as exc:
            logger.error("Failed to fetch scores for '%s': %s", title, exc)
            failed.append(title)
            if resolver is not None:
                failed_for_retry[title] = set(GEMINI_ID_KEYS)
            continue

    if failed_for_retry and resolver is not None:
        logger.info("Asking Gemini about %d movie(s) not found on every source", len(failed_for_retry))

        raw_scores_index = {r.title: i for i, r in enumerate(raw_scores)}

        for title, not_found in tqdm(list(failed_for_retry.items()),
                                     desc="Retrying with Gemini", unit="movie"):
            try:
                existing_idx = raw_scores_index.get(title)
                if existing_idx is None:
                    existing_idx = len(raw_scores)
                    raw_scores.append(RawScores(
                        title=title,
                        metascore=None,
                        imdb_rating=None,
                        review_count=0,
                        letterboxd_rating=None,
                    ))
                    raw_scores_index[title] = existing_idx

                existing = raw_scores[existing_idx]
                source_years = dict(existing.source_years)
                # Year to tell Gemini and to check its answers against: the
                # user's, else what the other sources agree on (None = unknown).
                expected_year = resolve_year(
                    years.get(title) or _title_year_hint(title), source_years,
                )

                gemini_ids = resolver.resolve_all_ids(title, year=expected_year, want=not_found)

                def accept(source: str, key: str, candidate: str, result: dict) -> bool:
                    if _gemini_match_ok(source, candidate, title, expected_year, result):
                        logger.info("Gemini: using %s '%s' for '%s' — verified '%s' (%s)",
                                    source, candidate, title,
                                    result.get("title"), result.get("year"))
                        return True
                    return False

                def fetch_verified(source: str, key: str, fetcher):
                    candidate = gemini_ids.get(key)
                    if not candidate:
                        return None

                    result = fetcher(candidate)
                    if accept(source, key, candidate, result):
                        return result

                    # Only retry when the source resolved the candidate to a
                    # different identifiable film. A 404/empty page gives no
                    # evidence that another identifier would be better.
                    found_title = result.get("title")
                    if found_title is None:
                        return None

                    # A near-identical name is more likely a typo in the
                    # workbook than a different film: offer it as a rename.
                    if (typo_suggestions is not None and title not in typo_suggestions
                            and _looks_like_typo(title, found_title)
                            and not years_differ(result.get("year"), expected_year)):
                        typo_suggestions[title] = found_title

                    resolver.mark_rejected(title, expected_year, key, candidate)
                    retry_method = getattr(resolver, "retry_rejected_id", None)
                    if not callable(retry_method):
                        return None
                    retry_id = retry_method(
                        title, expected_year, key, candidate,
                        found_title, result.get("year"),
                    )
                    if not isinstance(retry_id, str) or retry_id == candidate:
                        return None

                    retry_result = fetcher(retry_id)
                    if accept(source, key, retry_id, retry_result):
                        return retry_result
                    if retry_result.get("title") is not None:
                        resolver.mark_rejected(title, expected_year, key, retry_id)
                    return None

                imdb_rating = existing.imdb_rating
                omdb = fetch_verified(
                    "OMDb", "imdb_id",
                    lambda candidate: get_omdb_data_with_id(
                        api_key, candidate, rate_limiter=rate_limiter,
                    ),
                )
                if omdb is not None:
                    imdb_rating = omdb.get("imdb_rating")
                    source_years["OMDb"] = omdb.get("year")
                    found_ids[title] = omdb.get("imdb_id")

                metascore = existing.metascore
                review_count = existing.review_count
                mc = fetch_verified(
                    "Metacritic", "metacritic_slug",
                    lambda candidate: get_metacritic_data_with_slug(
                        candidate, rate_limiter=rate_limiter,
                    ),
                )
                if mc is not None:
                    metascore = mc.get("metascore") if mc.get("metascore") is not None else metascore
                    review_count = mc.get("review_count", 0)
                    source_years["Metacritic"] = mc.get("year")

                letterboxd_rating = existing.letterboxd_rating
                lb = fetch_verified(
                    "Letterboxd", "letterboxd_slug",
                    lambda candidate: get_letterboxd_data_with_slug(
                        candidate, rate_limiter=rate_limiter,
                    ),
                )
                if lb is not None:
                    letterboxd_rating = lb.get("rating")
                    source_years["Letterboxd"] = lb.get("year")

                raw_scores[existing_idx] = RawScores(
                    title=title,
                    metascore=metascore,
                    imdb_rating=imdb_rating,
                    review_count=review_count,
                    letterboxd_rating=letterboxd_rating,
                    year=resolve_year(years.get(title), source_years),
                    source_years=source_years,
                )

            except Exception as exc:
                logger.error("Failed to retry '%s' with Gemini: %s", title, exc)
                if title not in failed:
                    failed.append(title)
                continue

    if imdb_ratings is not None:
        raw_scores = _fill_imdb_from_dataset(raw_scores, found_ids, imdb_ratings)

    return raw_scores, failed


def _fill_imdb_from_dataset(raw_scores: list[RawScores], imdb_ids: dict,
                            imdb_ratings) -> list[RawScores]:
    """
    Fill IMDB ratings OMDb didn't have from IMDb's daily ratings dataset,
    for movies whose IMDb ID is known.  OMDb lags weeks behind on new releases.
    """
    need = {r.title: imdb_ids.get(r.title) for r in raw_scores
            if r.imdb_rating is None and imdb_ids.get(r.title)}
    if not need:
        return raw_scores
    try:
        ratings = imdb_ratings.lookup(need.values())
    except Exception as exc:  # the dataset is a bonus; never fail the run over it
        logger.warning("IMDb: ratings dataset lookup failed: %s", exc)
        return raw_scores

    filled = []
    for raw in raw_scores:
        hit = ratings.get(need.get(raw.title))
        if hit is not None:
            rating, votes = hit
            logger.info("IMDb: '%s' rated %.1f (%d votes) in IMDb's dataset", raw.title, rating, votes)
            raw = dataclasses.replace(raw, imdb_rating=rating)
        filled.append(raw)
    return filled


# ---------------------------------------------------------------------------
# Main orchestration
# ---------------------------------------------------------------------------

def _field_present(raw: RawScores, field: str) -> bool:
    value = getattr(raw, field)
    return value > 0 if field == "review_count" else value is not None


def _scraped_fields(raw: RawScores) -> set:
    """Column names (Metacritic, Reviews, Letterboxd, IMDB) a source supplied for *raw*."""
    return {col for col, field in MANUAL_FIELDS.items() if _field_present(raw, field)}


def _fill_from_existing(raw: RawScores, prev: Optional[RawScores]) -> RawScores:
    """Fill scores the fetch didn't return with the workbook's existing values."""
    if prev is None:
        return raw
    return dataclasses.replace(
        raw,
        metascore=raw.metascore if raw.metascore is not None else prev.metascore,
        imdb_rating=raw.imdb_rating if raw.imdb_rating is not None else prev.imdb_rating,
        letterboxd_rating=raw.letterboxd_rating if raw.letterboxd_rating is not None else prev.letterboxd_rating,
        review_count=raw.review_count or prev.review_count,
    )


def _changed_fields(before: Optional[RawScores], after: RawScores) -> set:
    """Column names whose score differs between *before* and *after* (i.e. typed in)."""
    if before is None:
        return _scraped_fields(after)
    return {
        col for col, field in MANUAL_FIELDS.items()
        if _field_present(after, field) and getattr(after, field) != getattr(before, field)
    }


# Columns that depend on the whole workbook's scores, not just the row's own.
NORMALISED_COLUMNS = ("st.Metacritic", "st.Letterboxd", "st.IMDB", "TRUE")


def _write_normalised(ws, ws_row: int, header_map: dict, ns: NormalisedScores) -> None:
    """Write a row's normalised scores and TRUE; a None value leaves the cell as it was."""
    for col_name in NORMALISED_COLUMNS:
        value = getattr(ns, SCORE_COLUMN_MAP[col_name])
        col_idx = header_map.get(col_name)
        if value is not None and col_idx:
            ws.cell(row=ws_row, column=col_idx, value=value)


def _raw_changed(before: Optional[RawScores], after: RawScores) -> bool:
    """True if any raw score differs from the workbook's value before the run."""
    if before is None:
        return True
    return any(
        getattr(before, f) != getattr(after, f)
        for f in ("metascore", "review_count", "letterboxd_rating", "imdb_rating")
    )


def update_workbook(
    input_path: Path,
    output_path: Path,
    api_key: str,
    limit: Optional[int] = None,
    target_movie=None,
    delay: float = 1.0,
    verbose: bool = False,
    smart_update: bool = False,
    manual: bool = False,
    gemini_key: Optional[str] = None,
    random_order: bool = False,
    rate_limit: bool = True,
    answers: Optional[Answers] = None,
    imdb_dataset: bool = True,
):
    """
    Three-pass pipeline:
      Pass 1 - fetch_all: fetch raw scores for all movies
      Pass 2 - normalise_all: column-wide min-max normalisation
      Pass 3 - compute_all_composites: compute composite scores
    Then write results to output workbook.

    *target_movie* is one title or a list of titles to update (default: all).
    *answers* (from --answers) supplies renames, years, IMDb IDs and scores
    without prompting; scores are tagged Manual like typed ones.
    *imdb_dataset* enables filling IMDb ratings OMDb lacks from IMDb's
    daily ratings dataset, cached in .imdb_cache next to the input.
    """
    answers = answers or Answers()
    resolver = None
    if gemini_key:
        try:
            resolver = GeminiResolver(
                api_key=gemini_key,
                cache_path=Path(input_path).parent / ".gemini_cache.json",
            )
            logger.info("Gemini resolver enabled for slug disambiguation")
        except Exception as exc:
            logger.warning("Could not initialise Gemini resolver: %s", exc)

    rate_limiter = None
    if rate_limit:
        rate_limiter = RateLimiter(base_delay=delay, max_delay=30.0)
        logger.info("Rate limiter enabled with base delay %.1fs", delay)

    # Only downloads on the first lookup, and at most once a day.
    imdb_ratings = ImdbRatings(Path(input_path).parent / ".imdb_cache") if imdb_dataset else None
    typo_suggestions: dict = {}

    wb, ws = load_workbook_from_path(input_path)
    header_map = get_header_map(ws)

    title_col = header_map.get("Movies")
    if title_col is None:
        logger.error("Could not find 'Movies' column in %s", input_path)
        sys.exit(1)

    header_map = ensure_headers(ws, header_map)
    header_map = migrate_stability_columns(ws, header_map)

    today = date.today()

    movie_rows = []
    for row in ws.iter_rows(min_row=2, values_only=False):
        title_cell = row[title_col - 1]
        title = title_cell.value
        if title is None or str(title).strip() == "":
            continue
        movie_rows.append((title_cell.row, str(title).strip()))

    _apply_answer_renames(ws, title_col, movie_rows, answers.renames)

    years = read_years(ws, header_map, movie_rows)
    imdb_ids = read_imdb_ids(ws, header_map, movie_rows)
    row_of = {t: r for r, t in movie_rows}
    for title in answers.titles() - set(row_of):
        logger.warning("Answers: no movie titled '%s' in the workbook — ignored", title)
    years.update({t: y for t, y in answers.years.items() if t in row_of})
    for title, imdb_id in answers.imdb_ids.items():
        if title in row_of:
            imdb_ids[title] = imdb_id
            write_imdb_id(ws, row_of[title], header_map, imdb_id)

    targets = [target_movie] if isinstance(target_movie, str) else list(target_movie or [])
    if targets:
        # A movie renamed by --answers can still be named by its old title.
        wanted = {answers.renames.get(t, t) for t in targets}
        for title in sorted(wanted - set(row_of)):
            logger.error("Movie '%s' not found in spreadsheet.", title)
        movie_rows = [(r, t) for r, t in movie_rows if t in wanted]
        if not movie_rows:
            sys.exit(1)
        for title in sorted(answers.titles() & set(row_of) - wanted):
            logger.warning("Answers: '%s' isn't one of the --movie titles — ignored", title)

    answered = answers.titles() & {t for _, t in movie_rows}

    if random_order:
        random.shuffle(movie_rows)

    if limit:
        if not random_order:
            random.shuffle(movie_rows)
        movie_rows = movie_rows[:limit]

    if smart_update:
        skipped = []
        filtered_rows = []
        for ws_row, title in movie_rows:
            # A movie with answers waiting is always fetched, so they're applied.
            if title in answered or should_update(ws, ws_row, header_map, today):
                filtered_rows.append((ws_row, title))
            else:
                skipped.append(title)
        if skipped:
            logger.info(
                "Smart-update: skipping %d stable movie(s): %s",
                len(skipped), ", ".join(skipped),
            )
        movie_rows = filtered_rows

    if not movie_rows:
        logger.info("Nothing to update.")
        extend_table_to_stability_cols(ws)
        return _save_workbook(wb, output_path)

    movies = [t for _, t in movie_rows]

    existing_scores: dict = {}
    for ws_row, title in movie_rows:
        prev = read_existing_scores(ws, ws_row, header_map)
        prev.title = title
        existing_scores[title] = prev

    # Rows whose scores were left blank at the prompt recently.  Like stable
    # movies, smart-update leaves them alone until their wait is up.
    not_due = {
        title for ws_row, title in movie_rows
        if smart_update and title not in answered
        and not should_ask(ws, ws_row, header_map, today)
    }
    skipped_titles: set = set()

    def fetch(titles: list, fetch_years: dict):
        return fetch_all(
            titles, api_key=api_key, delay=delay, verbose=verbose,
            resolver=resolver, rate_limiter=rate_limiter, years=fetch_years,
            imdb_ids=imdb_ids, imdb_ratings=imdb_ratings,
            typo_suggestions=typo_suggestions,
        )

    raw_scores, failed = fetch(movies, years)

    prompt_scores = manual
    if manual:
        pins: dict = {}
        entered_years, interrupted = prompt_unknown_years(
            raw_scores,
            candidates_for=lambda title, year: find_films_in_year(
                title, year, api_key, rate_limiter=rate_limiter,
            ),
            pins=pins,
        )
        for title, imdb_id in pins.items():
            imdb_ids[title] = imdb_id
            write_imdb_id(ws, row_of[title], header_map, imdb_id)
            logger.info("Pinned '%s' to IMDb %s", title, imdb_id)
        if entered_years:
            years.update(entered_years)
            refetched, _ = fetch(list(entered_years), entered_years)
            by_title = {r.title: r for r in refetched}
            raw_scores = [
                by_title.get(r.title, dataclasses.replace(r, year=entered_years.get(r.title, r.year)))
                for r in raw_scores
            ]
        # Ctrl-C during the year prompts stops all prompting, not just years.
        prompt_scores = not interrupted

    # Which scores a source supplied this run — these replace hand-typed ones.
    scraped_by_title = {r.title: _scraped_fields(r) for r in raw_scores}

    # A score a source didn't return this run keeps its workbook value (typed
    # in earlier, or scraped on a past run): it counts in the composite, and
    # --manual doesn't ask for it again.
    raw_scores = [_fill_from_existing(r, existing_scores.get(r.title)) for r in raw_scores]
    before_manual = {r.title: r for r in raw_scores}

    def retitle(old_title: str, new_title: str) -> Optional[RawScores]:
        """
        Fix a typo'd title from the manual prompt: rename the workbook row and
        everything tracked under the old title, then fetch the movie again.
        """
        taken = {
            str(c.value).strip()
            for (c,) in ws.iter_rows(min_row=2, min_col=title_col, max_col=title_col)
            if c.value is not None
        }
        if new_title in taken:
            raise ValueError(f"'{new_title}' is already in the workbook.")

        index = next(i for i, (_, t) in enumerate(movie_rows) if t == old_title)
        ws_row = movie_rows[index][0]
        ws.cell(row=ws_row, column=title_col, value=new_title)
        movie_rows[index] = (ws_row, new_title)
        existing_scores[new_title] = dataclasses.replace(
            existing_scores.pop(old_title), title=new_title
        )
        if old_title in years:
            years[new_title] = years.pop(old_title)
        if old_title in imdb_ids:
            imdb_ids[new_title] = imdb_ids.pop(old_title)
        typo_suggestions.pop(old_title, None)
        scraped_by_title.pop(old_title, None)
        before_manual.pop(old_title, None)
        logger.info("Renamed '%s' to '%s'; fetching it again", old_title, new_title)

        refetched, _ = fetch([new_title], years)
        if not refetched:
            return None
        scraped_by_title[new_title] = _scraped_fields(refetched[0])
        filled = _fill_from_existing(refetched[0], existing_scores[new_title])
        before_manual[new_title] = filled
        return filled

    # Scores from --answers: filled in like typed ones (and tagged Manual),
    # except where a source supplied the score this run.
    raw_scores, failed = _apply_answer_scores(
        raw_scores, failed, answers.scores, scraped_by_title, existing_scores,
    )

    if prompt_scores and typo_suggestions:
        accepted, interrupted = prompt_title_fixes(dict(typo_suggestions))
        for old, new in accepted.items():
            try:
                refetched = retitle(old, new)
            except ValueError as err:
                print(f"  {err}")
                continue
            raw_scores = [r for r in raw_scores if r.title != old]
            failed = [t for t in failed if t != old]
            if refetched is not None:
                raw_scores.append(refetched)
            else:
                failed.append(new)
        prompt_scores = not interrupted

    raw_scores, failed, manual_unchanged = apply_manual_entry(
        raw_scores, failed, manual=prompt_scores, existing=existing_scores,
        retitle=retitle, not_due=not_due, skipped=skipped_titles,
    )
    year_by_title = {r.title: r.year for r in raw_scores}

    # Which scores were typed in just now, recorded in the Manual column.
    entered_by_title = {
        r.title: _changed_fields(before_manual.get(r.title) or existing_scores.get(r.title), r)
        for r in raw_scores
    }

    fetched_titles = {r.title for r in raw_scores}

    # Pass 2: normalise across ALL movies in the workbook (not just fetched ones)
    # so that min-max scaling uses the full distribution.
    all_movie_rows_full = []
    for row in ws.iter_rows(min_row=2, values_only=False):
        title_cell = row[title_col - 1]
        t = title_cell.value
        if t is None or str(t).strip() == "":
            continue
        all_movie_rows_full.append((title_cell.row, str(t).strip()))

    scores_lookup = {r.title: r for r in raw_scores}
    full_raw: list[RawScores] = []
    for ws_row_i, title_i in all_movie_rows_full:
        if title_i in scores_lookup:
            full_raw.append(scores_lookup[title_i])
        else:
            existing = read_existing_scores(ws, ws_row_i, header_map)
            existing.title = title_i
            full_raw.append(existing)

    normalised = normalise_all(full_raw)

    # Pass 3: compute composite scores
    final_scores = compute_all_composites(normalised)

    scores_by_title = {ns.title: ns for ns in final_scores}

    for ws_row, title in movie_rows:
        if title not in fetched_titles:
            continue
        ns = scores_by_title.get(title)
        if ns is None:
            continue

        # Read before writing — update_stability needs the old value for comparison.
        prev_comp = read_prev_composite(ws, ws_row, header_map)
        prev_gaps = read_gap_state(ws, ws_row, header_map)

        for col_name, field_name in SCORE_COLUMN_MAP.items():
            value = getattr(ns, field_name)
            if value is None:
                continue
            col_idx = header_map.get(col_name)
            if col_idx:
                ws.cell(row=ws_row, column=col_idx, value=value)

        # Record the release year the scores were matched to, so a wrong film
        # is easy to spot.  Unknown years leave the cell as it was.
        year = year_by_title.get(title)
        if year is not None and header_map.get("Year"):
            ws.cell(row=ws_row, column=header_map["Year"], value=year)

        # A scraped score replaces a typed one; newly typed scores are added.
        manual_fields = read_manual_fields(ws, ws_row, header_map)
        manual_fields -= scraped_by_title.get(title, set())
        manual_fields |= entered_by_title.get(title, set())
        write_manual_fields(ws, ws_row, header_map, manual_fields)

        update_skip(
            ws, ws_row, header_map, today,
            has_blank=has_blank_scores(scores_lookup[title]),
            skipped=title in skipped_titles,
        )

        is_unchanged = title in manual_unchanged
        gaps_changed = read_gap_state(ws, ws_row, header_map) != prev_gaps
        update_stability(
            ws, ws_row, header_map, ns.composite, prev_comp, today,
            manual_unchanged=is_unchanged, gaps_changed=gaps_changed,
        )

    # A new movie or a changed score shifts the column-wide min/max, so the
    # rows not fetched this run get their normalised scores and TRUE rewritten
    # too.  Their raw scores, LastUpdated and StableWeeks are left as they are.
    updated_rows = {ws_row for ws_row, title in movie_rows if title in fetched_titles}
    if any(_raw_changed(existing_scores.get(t), scores_lookup[t]) for t in fetched_titles):
        for ws_row, title in all_movie_rows_full:
            if ws_row in updated_rows:
                continue
            ns = scores_by_title.get(title)
            if ns is not None:
                _write_normalised(ws, ws_row, header_map, ns)
        logger.info(
            "Scores changed: recalculated TRUE for %d other movie(s)",
            len(all_movie_rows_full) - len(updated_rows),
        )

    extend_table_to_stability_cols(ws)

    saved_path = _save_workbook(wb, output_path)
    logger.info("Saved updated workbook to %s", saved_path)

    if failed:
        logger.warning("Failed to fetch scores for %d movie(s):", len(failed))
        for t in failed:
            logger.warning("  - %s", t)

    if typo_suggestions:
        logger.warning("Possible title typos (fix with --manual, a 'title' line in "
                       "--answers, or by editing the cell):")
        for old, new in typo_suggestions.items():
            logger.warning("  - '%s' → '%s'", old, new)

    return saved_path


def _apply_answer_renames(ws, title_col: int, movie_rows: list, renames: dict) -> None:
    """Rename rows as the --answers file says, updating *movie_rows* in place."""
    taken = {t for _, t in movie_rows}
    for old, new in renames.items():
        index = next((i for i, (_, t) in enumerate(movie_rows) if t == old), None)
        if index is None:
            if new not in taken:
                logger.warning("Answers: no movie titled '%s' to rename", old)
            continue  # already renamed on an earlier run
        if new in taken:
            # Its answers would land on the other row; stop before fetching anything.
            logger.error("Answers: can't rename '%s' to '%s' — that title is already in "
                         "the workbook. Fix the answers file and run again.", old, new)
            sys.exit(1)
        ws_row = movie_rows[index][0]
        ws.cell(row=ws_row, column=title_col, value=new)
        movie_rows[index] = (ws_row, new)
        taken.discard(old)
        taken.add(new)
        logger.info("Answers: renamed '%s' to '%s'", old, new)


def _apply_answer_scores(raw_scores: list, failed: list, scores: dict,
                         scraped_by_title: dict, existing: dict) -> tuple[list, list]:
    """
    Merge scores from --answers into *raw_scores*.  A score a source supplied
    this run wins over the answer.  A movie whose fetch failed gets a row
    built from its workbook values plus the answers, and leaves *failed*.
    """
    if not scores:
        return raw_scores, failed

    by_title = {r.title: r for r in raw_scores}
    for title, values in scores.items():
        raw = by_title.get(title)
        if raw is None:
            if title not in failed:
                continue  # not part of this run; already warned about
            raw = dataclasses.replace(
                existing.get(title) or RawScores(title, None, None, 0, None), title=title,
            )
            failed = [t for t in failed if t != title]
        scraped = scraped_by_title.get(title, set())
        updates = {}
        for field, value in values.items():
            column = next(col for col, f in MANUAL_FIELDS.items() if f == field)
            if column in scraped:
                logger.info("Answers: kept the fetched %s for '%s' (%s) instead of %s",
                            column, title, getattr(raw, field), value)
                continue
            updates[field] = value
        by_title[title] = dataclasses.replace(raw, **updates)
        if updates:
            logger.info("Answers: filled %s for '%s'",
                        ", ".join(next(c for c, f in MANUAL_FIELDS.items() if f == k)
                                  for k in updates), title)

    order = [r.title for r in raw_scores] + [t for t in by_title if t not in {r.title for r in raw_scores}]
    return [by_title[t] for t in order], failed


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def parse_args(argv=None):
    parser = argparse.ArgumentParser(
        description="Fetch latest Metacritic / Letterboxd / IMDB scores and update Movies.xlsx"
    )
    parser.add_argument(
        "--input", default="Movies.xlsx",
        help="Path to the input Excel file (default: Movies.xlsx)"
    )
    parser.add_argument(
        "--output", default=None,
        help="Path for the output Excel file (default: the input file, updated in place)"
    )
    parser.add_argument(
        "--limit", type=int, default=None,
        help="Pick N movies at random to process (useful for testing)"
    )
    parser.add_argument(
        "--movie", action="append", default=None, metavar="TITLE",
        help="Only update this movie (exact title). Repeat to update several: "
             "--movie \"Ray Gunn\" --movie \"Josephine\""
    )
    parser.add_argument(
        "--answers", default=None, metavar="CSV",
        help=(
            "Answer --manual's questions from a file instead of prompting, for "
            "scripted runs. One answer per line, with the header title,field,value; "
            "fields are year, imdb_id, title (rename), metacritic, reviews, "
            "letterboxd and imdb. Scores are tagged Manual like typed ones. "
            "Works with or without --manual (which then asks only about what's "
            "still blank)."
        )
    )
    parser.add_argument(
        "--no-imdb-dataset", action="store_false", dest="imdb_dataset",
        help=(
            "Don't fill IMDb ratings OMDb is missing from IMDb's daily ratings "
            "dataset (downloaded at most once a day into .imdb_cache)."
        )
    )
    parser.add_argument(
        "--delay", type=float, default=1.0,
        help="Seconds to wait between requests to each source (default: 1.0)"
    )
    parser.add_argument(
        "--verbose", action="store_true",
        help="Enable debug logging"
    )
    parser.add_argument(
        "--api-key", default=None, dest="api_key",
        help=(
            "OMDb API key (overrides OMDB_API_KEY env var). "
            "Prefer setting OMDB_API_KEY in your environment or .env file — "
            "keys passed as CLI arguments are visible in shell history and process listings."
        )
    )
    parser.add_argument(
        "--smart-update", action="store_true", dest="smart_update",
        help=(
            "Skip movies whose scores have been stable recently. "
            "A movie stable for N weeks is skipped for N weeks. "
            "Movies with a blank or hand-typed score are always re-checked, "
            "so a source that adds the film later is picked up. "
            "With --manual, a movie whose scores you left blank at the prompt "
            "N times running isn't asked about again for N weeks. "
            "Reads the input workbook, so with a separate --output run it "
            "on the previous output."
        )
    )
    parser.add_argument(
        "--manual", action="store_true", dest="manual",
        help=(
            "Prompt for unknown release years, then for scores that are blank in "
            "the workbook and couldn't be fetched. Fields already filled (typed "
            "in or scraped on an earlier run) aren't asked again. On its own it "
            "asks about every blank score; with --smart-update, ones you left "
            "blank recently wait their turn. "
            "At a prompt, b goes back a field and t fixes the movie's title; "
            "typed scores are listed for review before saving. "
            "Ctrl-C stops the prompting and saves everything entered so far."
        )
    )
    parser.add_argument(
        "--gemini-key", default=None, dest="gemini_key",
        help=(
            "Gemini API key for slug disambiguation (overrides GEMINI_API_KEY env var). "
            "When provided, Gemini is used as a last-resort fallback when Metacritic, "
            "Letterboxd, and OMDb cannot find a movie by title. "
            "Prefer setting GEMINI_API_KEY in your environment or .env file — "
            "keys passed as CLI arguments are visible in shell history and process listings."
        )
    )
    parser.add_argument(
        "--random", action="store_true", dest="random",
        help=(
            "Process movies in random order. "
            "When combined with --limit, shuffles first then picks N movies."
        )
    )
    parser.add_argument(
        "--no-rate-limit", action="store_true",
        help="Disable adaptive rate limiting (use fixed delay only)"
    )
    parser.add_argument(
        "--no-open", action="store_true", dest="no_open",
        help=(
            "Don't open the output workbook when the run finishes "
            "(it opens in your default spreadsheet app otherwise)."
        )
    )
    return parser.parse_args(argv)


def main(argv=None):
    args = parse_args(argv)

    if args.verbose:
        logging.getLogger().setLevel(logging.DEBUG)

    api_key = args.api_key or os.environ.get("OMDB_API_KEY")
    if not api_key:
        logger.error(
            "No OMDb API key provided. Set OMDB_API_KEY environment variable "
            "or pass --api-key."
        )
        sys.exit(1)
    if args.api_key:
        logger.warning(
            "OMDb API key passed via --api-key. "
            "Prefer setting OMDB_API_KEY in your environment or .env file to "
            "keep it out of shell history and process listings."
        )

    input_path = Path(args.input)
    if not input_path.exists():
        logger.error("Input file not found: %s", input_path)
        sys.exit(1)

    output_path = Path(args.output) if args.output else input_path

    answers = None
    if args.answers:
        try:
            answers = load_answers(args.answers)
        except AnswersError as exc:
            logger.error("%s", exc)
            sys.exit(1)

    logger.info("Input:  %s", input_path)
    logger.info("Output: %s", output_path)

    # Excel locks an open workbook on Windows. Fail now rather than after
    # minutes of fetching and manual entry.
    if _is_locked(output_path):
        logger.error(
            "%s is open in another program (probably Excel). Close it and run again.",
            output_path,
        )
        sys.exit(1)

    gemini_key = args.gemini_key or os.environ.get("GEMINI_API_KEY")
    if args.gemini_key:
        logger.warning(
            "Gemini API key passed via --gemini-key. "
            "Prefer setting GEMINI_API_KEY in your environment or .env file to "
            "keep it out of shell history and process listings."
        )

    saved_path = update_workbook(
        input_path=input_path,
        output_path=output_path,
        api_key=api_key,
        limit=args.limit,
        target_movie=args.movie,
        delay=args.delay,
        verbose=args.verbose,
        smart_update=args.smart_update,
        manual=args.manual,
        gemini_key=gemini_key,
        random_order=args.random,
        rate_limit=not args.no_rate_limit,
        answers=answers,
        imdb_dataset=args.imdb_dataset,
    )

    if not args.no_open:
        open_in_default_app(saved_path if isinstance(saved_path, Path) else output_path)


def _is_locked(path: Path) -> bool:
    """True when *path* exists but can't be opened for writing (e.g. open in Excel)."""
    path = Path(path)
    if not path.exists():
        return False
    try:
        with open(path, "r+b"):
            return False
    except PermissionError:
        return True
    except OSError:
        return False


BACKUP_DIR = "backups"
BACKUPS_KEPT = 5


def _backup_workbook(path: Path, keep: int = BACKUPS_KEPT) -> Optional[Path]:
    """
    Copy *path* to backups/<stem>_<timestamp><suffix> next to it before it is
    overwritten, keeping only the newest *keep* copies.  Returns the backup
    path, or None when there was nothing to back up or the copy failed.
    """
    path = Path(path)
    if not path.exists():
        return None
    backup_dir = path.parent / BACKUP_DIR
    backup = backup_dir / f"{path.stem}_{datetime.now():%Y%m%d-%H%M%S}{path.suffix}"
    try:
        backup_dir.mkdir(exist_ok=True)
        shutil.copy2(path, backup)
    except OSError as exc:
        logger.warning("Could not back up %s before saving: %s", path, exc)
        return None
    # Timestamped names sort oldest first.
    old = sorted(backup_dir.glob(f"{path.stem}_*{path.suffix}"))[:-keep]
    for stale in old:
        try:
            stale.unlink()
        except OSError:
            pass
    return backup


def _save_workbook(wb, output_path: Path) -> Path:
    """
    Save *wb* to *output_path*, backing up the file it replaces first.  If
    that file is locked (opened in Excel mid-run), save to a timestamped copy
    next to it instead so nothing fetched or typed in is lost.  Returns the
    path actually written.
    """
    output_path = Path(output_path)
    backup = _backup_workbook(output_path)
    if backup:
        logger.info("Previous version backed up to %s", backup)
    try:
        wb.save(output_path)
        return output_path
    except PermissionError:
        fallback = output_path.with_name(
            f"{output_path.stem}_{datetime.now():%Y%m%d-%H%M%S}{output_path.suffix}"
        )
        wb.save(fallback)
        logger.error(
            "%s is open in another program, so results were saved to %s instead. "
            "Close the original and copy this file over it.",
            output_path, fallback,
        )
        return fallback


def open_in_default_app(path: Path) -> None:
    """
    Open *path* with the OS default app for .xlsx (Excel, Numbers, …).

    Skipped when the file doesn't exist; any failure (no default app, no
    desktop session) is logged and never fails the run.
    """
    if not Path(path).exists():
        return
    try:
        if sys.platform.startswith("win"):
            os.startfile(str(path))  # type: ignore[attr-defined]  # Windows only
        elif sys.platform == "darwin":
            subprocess.Popen(["open", str(path)])
        else:
            subprocess.Popen(["xdg-open", str(path)],
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        logger.info("Opened %s", path)
    except Exception as exc:
        logger.warning("Could not open %s automatically (%s)", path, exc)


if __name__ == "__main__":
    main()
