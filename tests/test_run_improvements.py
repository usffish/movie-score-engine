"""
Tests for:
- IMDb ratings from IMDb's daily dataset when OMDb has none
- decorated screening titles ("… (2026 Event)") retried as the plain title,
  without touching titles that naturally contain those words
- likely title typos offered as renames
- picking between same-title, same-year films by director (IMDbID column)
- --answers for scripted runs, and several --movie titles
"""

import gzip
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

import openpyxl
import requests

from answers import AnswersError, load_answers
from excel import get_header_map, read_imdb_ids, write_imdb_id
from manual import prompt_title_fixes, prompt_unknown_years
from scoring import RawScores
from scraper.imdb_ratings import ImdbRatings
from scraper.omdb_client import find_films_in_year
from scraper.titles import title_variants


def scores(title, metascore=None, imdb=None, reviews=0, lb=None, year=None, source_years=None):
    return RawScores(title, metascore, imdb, reviews, lb, year=year,
                     source_years=source_years or {})


def write_dataset(path: Path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    with gzip.open(path, "wt", encoding="utf-8") as fh:
        fh.write("tconst\taverageRating\tnumVotes\n")
        for imdb_id, rating, votes in rows:
            fh.write(f"{imdb_id}\t{rating}\t{votes}\n")


# ---------------------------------------------------------------------------
# Title variants
# ---------------------------------------------------------------------------

class TestTitleVariants(unittest.TestCase):

    def titles(self, title):
        return [(v.title, v.year_hint, v.needs_year) for v in title_variants(title)]

    def test_anniversary_listing_with_year_and_credit(self):
        self.assertEqual(
            self.titles("Dr Seuss' How The Grinch Stole Christmas (2000): 25th Anniversary"),
            [("Dr Seuss' How The Grinch Stole Christmas", 2000, False),
             ("How The Grinch Stole Christmas", 2000, True)],
        )

    def test_bracketed_event(self):
        self.assertEqual(self.titles("Gone with the Wind (2026 Event)"),
                         [("Gone with the Wind", None, False)])

    def test_separated_decorations(self):
        self.assertEqual(self.titles("Jaws - 50th Anniversary"), [("Jaws", None, False)])
        self.assertEqual(self.titles("Alien (Director's Cut)"), [("Alien", None, False)])
        self.assertEqual(self.titles("Tron (3D)"), [("Tron", None, False)])

    def test_titles_that_are_just_the_word_are_left_alone(self):
        for title in ("Anniversary", "The Event", "Encore", "Screening", "Restoration"):
            self.assertEqual(title_variants(title), [], title)

    def test_word_inside_the_name_is_left_alone(self):
        # No separator before "Encore": it's part of the name.
        self.assertEqual(title_variants("MET Opera: Cinderella Encore"), [])
        self.assertEqual(title_variants("The Anniversary Party"), [])
        self.assertEqual(title_variants("Death Race 2000"), [])

    def test_possessive_credit_needs_a_year(self):
        self.assertEqual(self.titles("Lee Cronin's The Mummy"), [("The Mummy", None, True)])

    def test_possessive_kept_when_one_word_would_remain(self):
        self.assertEqual(title_variants("Ocean's Eleven"), [])


# ---------------------------------------------------------------------------
# IMDb ratings dataset
# ---------------------------------------------------------------------------

class TestImdbRatings(unittest.TestCase):

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def test_fresh_copy_is_read_without_downloading(self):
        write_dataset(self.dir / "title.ratings.tsv.gz",
                      [("tt0000001", 5.7, 2100), ("tt32321285", 8.0, 1500)])
        session = MagicMock()
        ratings = ImdbRatings(self.dir, session=session)
        self.assertEqual(ratings.lookup(["tt32321285", "tt9999999", None]),
                         {"tt32321285": (8.0, 1500)})
        session.get.assert_not_called()

    def test_stale_copy_is_downloaded_again(self):
        path = self.dir / "title.ratings.tsv.gz"
        write_dataset(path, [("tt1", 1.0, 1)])
        old = time.time() - 2 * 24 * 3600
        os.utime(path, (old, old))

        fresh = self.dir / "fresh.gz"
        write_dataset(fresh, [("tt1", 6.3, 5200)])
        resp = MagicMock()
        resp.__enter__.return_value = resp
        resp.iter_content.return_value = [fresh.read_bytes()]
        session = MagicMock()
        session.get.return_value = resp

        self.assertEqual(ImdbRatings(self.dir, session=session).lookup(["tt1"]),
                         {"tt1": (6.3, 5200)})
        session.get.assert_called_once()

    def test_failed_download_uses_the_last_copy(self):
        path = self.dir / "title.ratings.tsv.gz"
        write_dataset(path, [("tt1", 7.1, 667)])
        old = time.time() - 2 * 24 * 3600
        os.utime(path, (old, old))
        session = MagicMock()
        session.get.side_effect = requests.ConnectionError("offline")
        self.assertEqual(ImdbRatings(self.dir, session=session).lookup(["tt1"]),
                         {"tt1": (7.1, 667)})

    def test_no_copy_and_no_download_returns_nothing(self):
        session = MagicMock()
        session.get.side_effect = requests.ConnectionError("offline")
        self.assertEqual(ImdbRatings(self.dir, session=session).lookup(["tt1"]), {})

    def test_corrupt_copy_returns_nothing(self):
        (self.dir / "title.ratings.tsv.gz").write_bytes(b"not gzip")
        self.assertEqual(ImdbRatings(self.dir, session=MagicMock()).lookup(["tt1"]), {})


# ---------------------------------------------------------------------------
# fetch_all
# ---------------------------------------------------------------------------

def omdb(imdb_id=None, rating=None, year=None, metascore=None):
    return {"imdb_id": imdb_id, "imdb_rating": rating, "year": year, "metascore": metascore}


def mc(url=None, metascore=None, reviews=0, year=None):
    return {"url": url, "metascore": metascore, "review_count": reviews, "year": year}


def lb(url=None, rating=None, year=None):
    return {"url": url, "rating": rating, "year": year}


class TestFetchAll(unittest.TestCase):

    def run_fetch(self, titles, omdb_by_title=None, mc_by_title=None, lb_by_title=None, **kwargs):
        from update_scores import fetch_all
        omdb_calls, mc_calls, lb_calls = [], [], []

        def get_omdb(title, api_key, year=None, **_):
            omdb_calls.append((title, year))
            return (omdb_by_title or {}).get((title, year)) or (omdb_by_title or {}).get(title) or omdb()

        def get_mc(title, year=None, **_):
            mc_calls.append((title, year))
            return (mc_by_title or {}).get((title, year)) or (mc_by_title or {}).get(title) or mc()

        def get_lb(title, year=None, **_):
            lb_calls.append((title, year))
            return (lb_by_title or {}).get((title, year)) or (lb_by_title or {}).get(title) or lb()

        with patch("update_scores.get_omdb_data", side_effect=get_omdb), \
             patch("update_scores.get_metacritic_data", side_effect=get_mc), \
             patch("update_scores.get_letterboxd_data", side_effect=get_lb), \
             patch("update_scores.tqdm", side_effect=lambda it, **_: it):
            raw, failed = fetch_all(titles, api_key="k", delay=0, **kwargs)
        return raw, failed, omdb_calls, mc_calls, lb_calls

    def test_missing_imdb_rating_filled_from_dataset(self):
        dataset = MagicMock()
        dataset.lookup.return_value = {"tt32321285": (8.0, 1500)}
        raw, *_ = self.run_fetch(
            ["Josephine"],
            omdb_by_title={"Josephine": omdb("tt32321285", None, 2026)},
            mc_by_title={"Josephine": mc("u", 86, 31, 2026)},
            lb_by_title={"Josephine": lb("u", 4.05, 2026)},
            imdb_ratings=dataset,
        )
        self.assertEqual(raw[0].imdb_rating, 8.0)
        dataset.lookup.assert_called_once()

    def test_dataset_not_consulted_when_omdb_has_a_rating(self):
        dataset = MagicMock()
        raw, *_ = self.run_fetch(
            ["Inception"], omdb_by_title={"Inception": omdb("tt1375666", 8.8, 2010)},
            imdb_ratings=dataset,
        )
        self.assertEqual(raw[0].imdb_rating, 8.8)
        dataset.lookup.assert_not_called()

    def test_decorated_title_found_as_plain_title(self):
        title = "Gone with the Wind (2026 Event)"
        raw, _, omdb_calls, mc_calls, _ = self.run_fetch(
            [title],
            omdb_by_title={"Gone with the Wind": omdb("tt0031381", 8.2, 1939, 97)},
            mc_by_title={"Gone with the Wind": mc("u", 97, 20, 1939)},
            lb_by_title={"Gone with the Wind": lb("u", 3.8, 1939)},
        )
        self.assertEqual((raw[0].imdb_rating, raw[0].metascore, raw[0].letterboxd_rating),
                         (8.2, 97, 3.8))
        self.assertEqual(raw[0].year, 1939)
        self.assertEqual(omdb_calls[0], (title, None))   # the title as written comes first
        self.assertEqual(omdb_calls[1], ("Gone with the Wind", None))

    def test_title_found_as_written_is_not_retried(self):
        title = "Gone with the Wind (2026 Event)"
        _, _, omdb_calls, _, _ = self.run_fetch(
            [title],
            omdb_by_title={title: omdb("tt1", 8.0, 2026)},
            mc_by_title={title: mc("u", 80, 10, 2026)},
            lb_by_title={title: lb("u", 4.0, 2026)},
        )
        self.assertEqual(omdb_calls, [(title, None)])

    def test_possessive_credit_skipped_without_a_year(self):
        _, _, omdb_calls, _, _ = self.run_fetch(["Lee Cronin's The Mummy"])
        self.assertEqual([t for t, _ in omdb_calls], ["Lee Cronin's The Mummy"])

    def test_possessive_credit_tried_with_the_known_year(self):
        raw, _, omdb_calls, _, _ = self.run_fetch(
            ["Lee Cronin's The Mummy"],
            omdb_by_title={("The Mummy", 2026): omdb("tt2", 6.0, 2026)},
            years={"Lee Cronin's The Mummy": 2026},
        )
        self.assertIn(("The Mummy", 2026), omdb_calls)
        self.assertEqual(raw[0].imdb_rating, 6.0)

    def test_year_in_listing_is_used_for_the_plain_title(self):
        title = "Dr Seuss' How The Grinch Stole Christmas (2000): 25th Anniversary"
        raw, _, omdb_calls, _, _ = self.run_fetch(
            [title],
            omdb_by_title={("How The Grinch Stole Christmas", 2000): omdb("tt0170016", 6.3, 2000)},
        )
        self.assertIn(("How The Grinch Stole Christmas", 2000), omdb_calls)
        self.assertEqual(raw[0].imdb_rating, 6.3)

    def test_pinned_imdb_id_is_fetched_directly(self):
        from update_scores import fetch_all
        with patch("update_scores.get_omdb_data_with_id",
                   return_value={**omdb("tt36580813", 7.0, 2026), "title": "Pluto"}) as by_id, \
             patch("update_scores.get_omdb_data") as by_title, \
             patch("update_scores.get_metacritic_data", return_value=mc()), \
             patch("update_scores.get_letterboxd_data_with_imdb_id",
                   return_value=lb("https://letterboxd.com/film/pluto-2026/", 3.1, 2026)) as lb_id, \
             patch("update_scores.get_letterboxd_data") as lb_title, \
             patch("update_scores.tqdm", side_effect=lambda it, **_: it):
            raw, _ = fetch_all(["Pluto"], api_key="k", delay=0,
                               imdb_ids={"Pluto": "tt36580813"})
        by_id.assert_called_once_with("k", "tt36580813", rate_limiter=None)
        by_title.assert_not_called()
        lb_id.assert_called_once()
        lb_title.assert_not_called()
        self.assertEqual((raw[0].imdb_rating, raw[0].letterboxd_rating), (7.0, 3.1))

    def test_near_identical_gemini_match_is_offered_as_a_typo_fix(self):
        from update_scores import fetch_all
        resolver = MagicMock()
        resolver.resolve_all_ids.return_value = {"imdb_id": "tt28682323"}
        resolver.retry_rejected_id.return_value = None
        suggestions = {}
        with patch("update_scores.get_omdb_data", return_value=omdb()), \
             patch("update_scores.get_metacritic_data", return_value=mc("u", 50, 10, 2026)), \
             patch("update_scores.get_letterboxd_data", return_value=lb("u", 3.0, 2026)), \
             patch("update_scores.get_omdb_data_with_id", return_value={
                 **omdb("tt28682323", 5.0, 2026), "title": "The Strangers: Chapter 3"}), \
             patch("update_scores.tqdm", side_effect=lambda it, **_: it):
            raw, _ = fetch_all(["The Strangers: Chapters 3"], api_key="k", delay=0,
                               resolver=resolver, typo_suggestions=suggestions)
        self.assertEqual(suggestions, {"The Strangers: Chapters 3": "The Strangers: Chapter 3"})
        self.assertIsNone(raw[0].imdb_rating)  # still rejected as a score

    def test_different_film_is_not_offered_as_a_typo_fix(self):
        from update_scores import _looks_like_typo
        self.assertFalse(_looks_like_typo("Dr Seuss' How The Grinch Stole Christmas",
                                          "How the Grinch Stole Christmas!"))
        self.assertFalse(_looks_like_typo("Pluto", "Pluto"))
        self.assertTrue(_looks_like_typo("The Strangers: Chapters 3", "The Strangers: Chapter 3"))


# ---------------------------------------------------------------------------
# Same-title, same-year films
# ---------------------------------------------------------------------------

class TestSameYearFilms(unittest.TestCase):

    def test_lists_only_when_two_films_share_title_and_year(self):
        def fake_fetch(url, params, **_):
            if "s" in params:
                return {"Search": [
                    {"Title": "Pluto", "Year": "2026", "imdbID": "tt1"},
                    {"Title": "Pluto", "Year": "2026", "imdbID": "tt2"},
                    {"Title": "Pluto Nash", "Year": "2026", "imdbID": "tt3"},
                ]}
            return {"tt1": {"Director": "A. One"}, "tt2": {"Director": "N/A"}}[params["i"]]

        with patch("scraper.omdb_client._fetch", side_effect=fake_fetch):
            films = find_films_in_year("Pluto", 2026, "k")
        self.assertEqual(
            [(f["imdb_id"], f["director"]) for f in films], [("tt1", "A. One"), ("tt2", None)],
        )

    def test_single_film_needs_no_pick(self):
        with patch("scraper.omdb_client._fetch",
                   return_value={"Search": [{"Title": "Pluto", "Year": "2026", "imdbID": "tt1"}]}):
            self.assertEqual(find_films_in_year("Pluto", 2026, "k"), [])

    def ask_years(self, inputs, films):
        prompts, pins = [], {}

        def fake_input(prompt):
            prompts.append(prompt.strip())
            return inputs.pop(0) if inputs else ""

        raw = [scores("Pluto", source_years={"OMDb": 2023, "Letterboxd": 2026})]
        with patch("builtins.input", side_effect=fake_input), patch("builtins.print"):
            years, interrupted = prompt_unknown_years(
                raw, candidates_for=lambda t, y: films, pins=pins)
        return years, pins, prompts

    def test_director_pick_is_pinned(self):
        films = [{"imdb_id": "tt1", "title": "Pluto", "director": "A"},
                 {"imdb_id": "tt2", "title": "Pluto", "director": "B"}]
        years, pins, prompts = self.ask_years(["2026", "2"], films)
        self.assertEqual(years, {"Pluto": 2026})
        self.assertEqual(pins, {"Pluto": "tt2"})
        self.assertTrue(prompts[1].startswith("Which one?"))

    def test_no_pick_asked_when_the_year_is_enough(self):
        years, pins, prompts = self.ask_years(["2026"], [])
        self.assertEqual(years, {"Pluto": 2026})
        self.assertEqual(pins, {})
        self.assertEqual(prompts, ["Release year:"])

    def test_imdb_id_column_round_trip(self):
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.append(["Movies"])
        ws.append(["Pluto"])
        ws.append(["Other"])
        hm = get_header_map(ws)
        self.assertEqual(read_imdb_ids(ws, hm, [(2, "Pluto"), (3, "Other")]), {})
        write_imdb_id(ws, 2, hm, "tt36580813")
        ws.cell(3, hm["IMDbID"], value="not an id")
        self.assertEqual(read_imdb_ids(ws, hm, [(2, "Pluto"), (3, "Other")]),
                         {"Pluto": "tt36580813"})


# ---------------------------------------------------------------------------
# Answers file
# ---------------------------------------------------------------------------

class TestLoadAnswers(unittest.TestCase):

    def load(self, text):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "answers.csv"
            path.write_text(text, encoding="utf-8")
            return load_answers(path)

    def test_all_fields(self):
        answers = self.load(
            "title,field,value\n"
            "Josephine,year,2026\n"
            "Josephine,imdb,8.0\n"
            "Ray Gunn,metacritic,73\n"
            "Ray Gunn,reviews,22\n"
            "Ray Gunn,letterboxd,3.69\n"
            "Pluto,imdb_id,tt36580813\n"
            "# comment,ignored,line\n"
            "\n"
            "\"Strangers, The\",imdb,5.5\n"
        )
        self.assertEqual(answers.years, {"Josephine": 2026})
        self.assertEqual(answers.imdb_ids, {"Pluto": "tt36580813"})
        self.assertEqual(answers.scores, {
            "Josephine": {"imdb_rating": 8.0},
            "Ray Gunn": {"metascore": 73, "review_count": 22, "letterboxd_rating": 3.69},
            "Strangers, The": {"imdb_rating": 5.5},
        })

    def test_answers_for_a_renamed_movie_use_the_new_name(self):
        answers = self.load(
            "title,field,value\n"
            "The Strangers: Chapters 3,title,The Strangers: Chapter 3\n"
            "The Strangers: Chapters 3,imdb,5.0\n"
            "The Strangers: Chapter 3,letterboxd,2.4\n"
        )
        self.assertEqual(answers.renames, {"The Strangers: Chapters 3": "The Strangers: Chapter 3"})
        self.assertEqual(answers.scores, {
            "The Strangers: Chapter 3": {"imdb_rating": 5.0, "letterboxd_rating": 2.4},
        })

    def test_every_problem_is_reported(self):
        with self.assertRaises(AnswersError) as ctx:
            self.load(
                "title,field,value\n"
                "A,imdb,11\n"
                "B,metascore,seventy\n"
                "C,stars,4\n"
                "D,imdb_id,12345\n"
                "E,imdb,7\n"
                "E,imdb,8\n"
            )
        message = str(ctx.exception)
        for line in ("line 2", "line 3", "line 4", "line 5", "line 7"):
            self.assertIn(line, message)

    def test_header_is_required(self):
        with self.assertRaises(AnswersError):
            self.load("Josephine,imdb,8.0\n")


# ---------------------------------------------------------------------------
# update_workbook: answers, several --movie titles, typo renames
# ---------------------------------------------------------------------------

class TestWorkbookRuns(unittest.TestCase):

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name)
        self.book = self.dir / "Movies.xlsx"
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.append(["Movies", "Year"])
        ws.append(["Alpha", 2026])
        ws.append(["Beta", 2026])
        ws.append(["Gama", None])
        wb.save(self.book)
        self.fetched = []

    def tearDown(self):
        self._tmp.cleanup()

    def fake_fetch(self, data, suggestions=None):
        def fetch_all(movies, api_key, delay=0.0, verbose=False, resolver=None,
                      rate_limiter=None, years=None, imdb_ids=None, imdb_ratings=None,
                      typo_suggestions=None):
            self.fetched.append((list(movies), dict(years or {}), dict(imdb_ids or {})))
            if typo_suggestions is not None and suggestions:
                typo_suggestions.update({k: v for k, v in suggestions.items() if k in movies})
            return [data[m] for m in movies if m in data], [m for m in movies if m not in data]
        return fetch_all

    def run_book(self, data, inputs=(), suggestions=None, **kwargs):
        from update_scores import update_workbook
        inputs = list(inputs)
        prompts = []

        def fake_input(prompt):
            prompts.append(prompt.strip())
            if not inputs:
                raise EOFError
            return inputs.pop(0)

        with patch("update_scores.fetch_all", side_effect=self.fake_fetch(data, suggestions)), \
             patch("builtins.input", side_effect=fake_input), \
             patch("builtins.print"):
            update_workbook(self.book, self.book, api_key="k", delay=0.0, **kwargs)
        ws = openpyxl.load_workbook(self.book).active
        hm = get_header_map(ws)
        rows = {ws.cell(r, hm["Movies"]).value: r for r in range(2, ws.max_row + 1)}
        return prompts, lambda title, col: ws.cell(rows[title], hm[col]).value if col in hm else None

    def write_answers(self, text):
        path = self.dir / "answers.csv"
        path.write_text(text, encoding="utf-8")
        return load_answers(path)

    def test_several_movie_titles(self):
        data = {t: scores(t, 70, 7.0, 10, 3.5, year=2026) for t in ("Alpha", "Beta", "Gama")}
        self.run_book(data, target_movie=["Alpha", "Gama"])
        self.assertEqual(self.fetched[0][0], ["Alpha", "Gama"])

    def test_answers_fill_scores_without_prompting(self):
        answers = self.write_answers(
            "title,field,value\n"
            "Alpha,imdb,8.0\n"
            "Alpha,metacritic,99\n"          # the source has a Metascore: it wins
            "Gama,title,Gamma\n"
            "Gamma,year,1999\n"
            "Gamma,imdb_id,tt0000042\n"
            "Gamma,letterboxd,3.3\n"
        )
        data = {
            "Alpha": scores("Alpha", 70, None, 10, 3.5, year=2026),
            "Beta": scores("Beta", 80, 8.0, 30, 4.0, year=2026),
            "Gamma": scores("Gamma", 60, 6.0, 5, None, year=1999),
        }
        prompts, cell = self.run_book(data, answers=answers)
        self.assertEqual(prompts, [])
        self.assertEqual(cell("Alpha", "IMDB"), 8.0)
        self.assertEqual(cell("Alpha", "Metacritic"), 70)
        self.assertEqual(cell("Alpha", "Manual"), "IMDB")
        self.assertEqual(cell("Gamma", "Letterboxd"), 3.3)
        self.assertEqual(cell("Gamma", "Manual"), "Letterboxd")
        self.assertEqual(cell("Gamma", "Year"), 1999)
        self.assertEqual(cell("Gamma", "IMDbID"), "tt0000042")
        movies, years, ids = self.fetched[0]
        self.assertIn("Gamma", movies)
        self.assertEqual(years["Gamma"], 1999)
        self.assertEqual(ids, {"Gamma": "tt0000042"})

    def test_answers_for_a_movie_whose_fetch_failed(self):
        answers = self.write_answers("title,field,value\nBeta,imdb,6.6\n")
        data = {"Alpha": scores("Alpha", 70, 7.0, 10, 3.5, year=2026)}
        _, cell = self.run_book(data, answers=answers, target_movie=["Alpha", "Beta"])
        self.assertEqual(cell("Beta", "IMDB"), 6.6)
        self.assertEqual(cell("Beta", "Manual"), "IMDB")

    def test_rename_onto_an_existing_title_stops_the_run(self):
        answers = self.write_answers("title,field,value\nGama,title,Beta\n")
        with self.assertRaises(SystemExit):
            self.run_book({}, answers=answers)
        self.assertEqual(self.fetched, [])

    def test_typo_fix_accepted_at_the_prompt(self):
        data = {
            "Alpha": scores("Alpha", 70, 7.0, 10, 3.5, year=2026),
            "Beta": scores("Beta", 80, 8.0, 30, 4.0, year=2026),
            "Gama": scores("Gama", None, None, 0, None, year=2026),
            "Gamma": scores("Gamma", 60, 6.0, 5, 3.0, year=2026),
        }
        prompts, cell = self.run_book(
            data, inputs=["y"], suggestions={"Gama": "Gamma"}, manual=True,
        )
        self.assertEqual(prompts[0], "Rename? (y/N):")
        self.assertEqual(cell("Gamma", "IMDB"), 6.0)
        self.assertEqual(self.fetched[-1][0], ["Gamma"])

    def test_typo_fix_declined(self):
        data = {t: scores(t, 70, 7.0, 10, 3.5, year=2026) for t in ("Alpha", "Beta", "Gama")}
        prompts, cell = self.run_book(
            data, inputs=["n"], suggestions={"Gama": "Gamma"}, manual=True,
        )
        self.assertEqual(prompts, ["Rename? (y/N):"])
        self.assertEqual(cell("Gama", "IMDB"), 7.0)

    def test_prompt_title_fixes(self):
        with patch("builtins.input", side_effect=["y", ""]), patch("builtins.print"):
            accepted, interrupted = prompt_title_fixes({"A": "AA", "B": "BB"})
        self.assertEqual(accepted, {"A": "AA"})
        self.assertFalse(interrupted)


class TestCli(unittest.TestCase):

    def test_movie_can_be_repeated(self):
        from update_scores import parse_args
        args = parse_args(["--movie", "Ray Gunn", "--movie", "Josephine", "--answers", "a.csv"])
        self.assertEqual(args.movie, ["Ray Gunn", "Josephine"])
        self.assertEqual(args.answers, "a.csv")
        self.assertTrue(args.imdb_dataset)
        self.assertFalse(parse_args(["--no-imdb-dataset"]).imdb_dataset)


if __name__ == "__main__":
    unittest.main()
