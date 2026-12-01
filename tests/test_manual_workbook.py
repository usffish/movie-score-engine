"""
Tests for workbook-aware manual entry and smart-update re-checks.

Covers:
- --manual only asks about scores blank in the workbook; Reviews only
  alongside a Metascore typed in the same prompt
- failed movies: only blank fields are asked; complete rows aren't asked
- the Manual column records typed scores; a scraped score replaces a typed
  one and clears it
- a movie left blank at the prompt waits SkipWeeks weeks under smart-update
- typed/existing scores count in the composite
- rows with a blank or typed score back off like stable rows until those
  gaps change
- Table1 grows to cover added columns (header names + autoFilter)
"""

import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import patch

import openpyxl
from openpyxl.worksheet.filters import AutoFilter
from openpyxl.worksheet.table import Table, TableColumn, TableStyleInfo

from excel import (
    ensure_headers,
    extend_table_to_stability_cols,
    get_header_map,
    read_gap_state,
    read_manual_fields,
    should_update,
    update_stability,
    write_manual_fields,
)
from manual import apply_manual_entry, prompt_failed_movie, prompt_missing_scores
from scoring import RawScores


def scores(title, metascore=None, imdb=None, reviews=0, lb=None, year=None):
    return RawScores(title, metascore, imdb, reviews, lb, year=year)


# ---------------------------------------------------------------------------
# Prompts
# ---------------------------------------------------------------------------

class TestPrompts(unittest.TestCase):

    def ask(self, fn, *args, inputs, **kwargs):
        prompts = []

        def fake_input(prompt):
            prompts.append(prompt.strip())
            return inputs.pop(0) if inputs else ""

        with patch("builtins.input", side_effect=fake_input), patch("builtins.print"):
            result = fn(*args, **kwargs)
        return result, prompts

    def test_reviews_not_asked_when_metascore_already_known(self):
        # Metascore came from OMDb, no Metacritic page: nothing to ask about reviews.
        raw = scores("A", metascore=70, imdb=7.0, reviews=0, lb=None)
        result, prompts = self.ask(prompt_missing_scores, raw, inputs=["3.5"])
        self.assertEqual(prompts, ["Letterboxd rating (0.0-5.0):"])
        self.assertEqual(result.letterboxd_rating, 3.5)

    def test_reviews_asked_after_typed_metascore(self):
        raw = scores("A", imdb=7.0, lb=3.5)
        result, prompts = self.ask(prompt_missing_scores, raw, inputs=["74", "12"])
        self.assertEqual(prompts, ["Metascore (0-100):", "Critic review count (0+):"])
        self.assertEqual((result.metascore, result.review_count), (74, 12))

    def test_reviews_not_asked_when_metascore_skipped(self):
        raw = scores("A", imdb=7.0, lb=3.5)
        _, prompts = self.ask(prompt_missing_scores, raw, inputs=[""])
        self.assertEqual(prompts, ["Metascore (0-100):"])

    def test_movie_missing_only_reviews_is_not_prompted(self):
        raw = scores("A", metascore=70, imdb=7.0, reviews=0, lb=3.5)
        with patch("builtins.input", side_effect=AssertionError("should not prompt")):
            updated, _, _ = apply_manual_entry([raw], [], manual=True)
        self.assertEqual(updated, [raw])

    def test_failed_movie_asks_only_blank_fields(self):
        existing = scores("X", metascore=60, reviews=8, imdb=6.5)
        result, prompts = self.ask(prompt_failed_movie, "X", existing=existing, inputs=["3.1"])
        self.assertEqual(prompts, ["Letterboxd rating (0.0-5.0):"])
        self.assertEqual(result, scores("X", metascore=60, imdb=6.5, reviews=8, lb=3.1))

    def test_complete_failed_movie_is_not_prompted(self):
        existing = {"X": scores("X", metascore=60, imdb=6.5, reviews=8, lb=3.1)}
        with patch("builtins.input", side_effect=AssertionError("should not prompt")):
            updated, failed, _ = apply_manual_entry([], ["X"], manual=True, existing=existing)
        self.assertEqual(failed, ["X"])
        self.assertEqual(updated, [])

    def test_movie_not_due_is_not_prompted(self):
        raw = scores("A", imdb=7.0)
        with patch("builtins.input", side_effect=AssertionError("should not prompt")):
            updated, _, _ = apply_manual_entry([raw], [], manual=True, not_due={"A"})
        self.assertEqual(updated, [raw])

    def test_movie_left_blank_is_reported_as_skipped(self):
        skipped = set()
        self.ask(
            apply_manual_entry, [scores("A"), scores("B")], [], manual=True, skipped=skipped,
            inputs=["", "7.0", "", "70", "7.0", "5", "3.5", ""],
        )
        self.assertEqual(skipped, {"A"})

    def test_interrupted_movie_is_not_reported_as_skipped(self):
        skipped = set()
        with patch("builtins.input", side_effect=["", KeyboardInterrupt]), patch("builtins.print"):
            apply_manual_entry([scores("A")], [], manual=True, skipped=skipped)
        self.assertEqual(skipped, set())

    def test_discarded_scores_are_not_reported_as_skipped(self):
        skipped = set()
        self.ask(
            apply_manual_entry, [scores("A", lb=3.5)], [], manual=True, skipped=skipped,
            inputs=["70", "7.0", "5", "d"],
        )
        self.assertEqual(skipped, set())


# ---------------------------------------------------------------------------
# Workbook helpers
# ---------------------------------------------------------------------------

def _sheet(rows):
    wb = openpyxl.Workbook()
    ws = wb.active
    for row in rows:
        ws.append(row)
    return wb, ws


class TestManualColumn(unittest.TestCase):

    def test_round_trip_in_column_order(self):
        _, ws = _sheet([["Movies", "Manual"], ["A", None]])
        hm = get_header_map(ws)
        write_manual_fields(ws, 2, hm, {"IMDB", "Metacritic"})
        self.assertEqual(ws.cell(2, 2).value, "Metacritic, IMDB")
        self.assertEqual(read_manual_fields(ws, 2, hm), {"Metacritic", "IMDB"})
        write_manual_fields(ws, 2, hm, set())
        self.assertIsNone(ws.cell(2, 2).value)

    def test_unknown_names_ignored(self):
        _, ws = _sheet([["Movies", "Manual"], ["A", "IMDB, nonsense"]])
        self.assertEqual(read_manual_fields(ws, 2, get_header_map(ws)), {"IMDB"})


class TestSmartUpdateRechecks(unittest.TestCase):

    HEADERS = ["Movies", "Metacritic", "Letterboxd", "IMDB", "TRUE", "LastUpdated", "StableWeeks", "Manual"]
    TODAY = date(2026, 9, 23)

    def _row(self, *values):
        _, ws = _sheet([self.HEADERS, list(values)])
        return ws, get_header_map(ws)

    def test_stable_complete_movie_is_skipped(self):
        ws, hm = self._row("A", 70, 3.5, 7.0, 0.6, "2026-09-20", 4, None)
        self.assertFalse(should_update(ws, 2, hm, self.TODAY))

    def test_movie_updated_today_is_skipped(self):
        ws, hm = self._row("A", 70, 3.5, 7.0, 0.6, self.TODAY.isoformat(), 0, None)
        self.assertFalse(should_update(ws, 2, hm, self.TODAY))

    def test_blank_score_updated_today_is_skipped(self):
        ws, hm = self._row("A", None, 3.5, 7.0, 0.6, self.TODAY.isoformat(), 0, "IMDB")
        self.assertFalse(should_update(ws, 2, hm, self.TODAY))

    def test_new_movie_is_updated(self):
        ws, hm = self._row("A", None, None, None, None, None, None, None)
        self.assertTrue(should_update(ws, 2, hm, self.TODAY))

    def test_unstable_movie_updated_yesterday_is_updated(self):
        ws, hm = self._row("A", 70, 3.5, 7.0, 0.6, "2026-09-22", 0, None)
        self.assertTrue(should_update(ws, 2, hm, self.TODAY))

    def test_stable_blank_score_is_skipped(self):
        ws, hm = self._row("A", None, 3.5, 7.0, 0.6, "2026-09-20", 4, None)
        self.assertFalse(should_update(ws, 2, hm, self.TODAY))

    def test_stable_typed_score_is_skipped(self):
        ws, hm = self._row("A", 70, 3.5, 7.0, 0.6, "2026-09-20", 4, "IMDB")
        self.assertFalse(should_update(ws, 2, hm, self.TODAY))

    def test_blank_score_rechecked_once_wait_is_up(self):
        ws, hm = self._row("A", None, 3.5, 7.0, 0.6, "2026-08-01", 4, None)
        self.assertTrue(should_update(ws, 2, hm, self.TODAY))


class TestNewMovieRecalculates(unittest.TestCase):
    """A smart-update run that adds a movie or changes a score rewrites every row's TRUE."""

    DATA = {
        "Alpha": scores("Alpha", 70, 7.0, 20, 3.5, year=2026),
        "Beta": scores("Beta", 80, 8.0, 30, 4.0, year=2026),
        "Gamma": scores("Gamma", 40, 5.0, 25, 2.0, year=2026),
    }

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.book = Path(self._tmp.name) / "Movies.xlsx"
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.append(["Movies", "Year"])
        ws.append(["Alpha", 2026])
        ws.append(["Beta", 2026])
        wb.save(self.book)

    def tearDown(self):
        self._tmp.cleanup()

    def _run(self):
        from update_scores import update_workbook

        fetched = []

        def fetch_all(movies, api_key, delay=0.0, verbose=False, resolver=None,
                      rate_limiter=None, years=None, **kwargs):
            fetched.extend(movies)
            return [self.DATA[m] for m in movies], []

        with patch("update_scores.fetch_all", side_effect=fetch_all):
            update_workbook(self.book, self.book, api_key="k", delay=0.0, smart_update=True)
        ws = openpyxl.load_workbook(self.book).active
        hm = get_header_map(ws)
        rows = {ws.cell(r, hm["Movies"]).value: r for r in range(2, ws.max_row + 1)}
        cell = lambda title, col: ws.cell(rows[title], hm[col]).value
        return fetched, cell

    def _add_gamma(self):
        wb = openpyxl.load_workbook(self.book)
        wb.active.append(["Gamma", 2026])
        wb.save(self.book)

    def test_rerun_fetches_only_the_new_movie_and_recalculates_the_rest(self):
        _, cell = self._run()
        true_before = cell("Alpha", "TRUE")
        stable_before = cell("Alpha", "StableWeeks")

        self._add_gamma()
        fetched, cell = self._run()
        self.assertEqual(fetched, ["Gamma"])
        self.assertIsNotNone(cell("Gamma", "TRUE"))
        self.assertNotEqual(cell("Alpha", "TRUE"), true_before)   # new min/max
        self.assertEqual(cell("Alpha", "StableWeeks"), stable_before)

    def test_changed_score_recalculates_the_rest(self):
        self._add_gamma()
        _, cell = self._run()
        true_before = cell("Gamma", "TRUE")
        wb = openpyxl.load_workbook(self.book)
        hm = get_header_map(wb.active)
        wb.active.cell(2, hm["LastUpdated"]).value = "2000-01-01"   # Alpha due again
        wb.save(self.book)

        # Alpha drops below Gamma, so Gamma is no longer the column minimum.
        self.DATA = dict(self.DATA, Alpha=scores("Alpha", 20, 3.0, 20, 1.0, year=2026))
        fetched, cell = self._run()
        self.assertEqual(fetched, ["Alpha"])
        self.assertNotEqual(cell("Gamma", "TRUE"), true_before)

    def test_rerun_without_new_movies_leaves_true_alone(self):
        _, cell = self._run()
        true_before = cell("Alpha", "TRUE")
        fetched, cell = self._run()
        self.assertEqual(fetched, [])
        self.assertEqual(cell("Alpha", "TRUE"), true_before)


class TestGapStability(unittest.TestCase):

    HEADERS = ["Movies", "Metacritic", "Reviews", "Letterboxd", "IMDB", "TRUE",
               "LastUpdated", "StableWeeks", "Manual"]
    TODAY = date(2026, 9, 23)

    def _run(self, before, change=None):
        """Apply *change* to the row, then update stability; return StableWeeks."""
        _, ws = _sheet([self.HEADERS, before])
        hm = get_header_map(ws)
        prev_gaps = read_gap_state(ws, 2, hm)
        for col, value in (change or {}).items():
            ws.cell(2, hm[col]).value = value
        update_stability(
            ws, 2, hm, 0.6, 0.6, self.TODAY,
            gaps_changed=read_gap_state(ws, 2, hm) != prev_gaps,
        )
        return ws.cell(2, hm["StableWeeks"]).value

    def test_unchanged_blank_counts_as_stable(self):
        self.assertEqual(self._run(["A", None, None, 3.5, 7.0, 0.6, "2026-09-16", 2, None]), 3)

    def test_unchanged_typed_score_counts_as_stable(self):
        self.assertEqual(self._run(["A", 70, 10, 3.5, 7.0, 0.6, "2026-09-16", 2, "IMDB"]), 3)

    def test_filled_blank_resets(self):
        row = ["A", None, None, 3.5, 7.0, 0.6, "2026-09-16", 2, None]
        self.assertEqual(self._run(row, {"Metacritic": 70}), 0)

    def test_changed_typed_score_resets(self):
        row = ["A", 70, 10, 3.5, 7.0, 0.6, "2026-09-16", 2, "IMDB"]
        self.assertEqual(self._run(row, {"IMDB": 7.5}), 0)

    def test_typed_score_replaced_by_scraped_resets(self):
        row = ["A", 70, 10, 3.5, 7.0, 0.6, "2026-09-16", 2, "IMDB"]
        self.assertEqual(self._run(row, {"Manual": None}), 0)

    def test_scraped_score_change_left_to_composite(self):
        row = ["A", 70, 10, 3.5, 7.0, 0.6, "2026-09-16", 2, None]
        self.assertEqual(self._run(row, {"IMDB": 7.1}), 3)


class TestTableGrowth(unittest.TestCase):

    def test_table_covers_appended_columns(self):
        wb, ws = _sheet([["Movies", "Metacritic"], ["A", 70], ["B", 80]])
        table = Table(displayName="Table1", ref="A1:B3")
        table.tableStyleInfo = TableStyleInfo(name="TableStyleMedium9")
        table.autoFilter = AutoFilter(ref="A1:B3")
        table.tableColumns = [TableColumn(id=1, name="Movies"), TableColumn(id=2, name="Metacritic")]
        ws.add_table(table)

        hm = ensure_headers(ws, get_header_map(ws))  # appends Year ... SkipWeeks
        extend_table_to_stability_cols(ws)

        table = ws.tables["Table1"]
        last = hm["SkipWeeks"]
        self.assertEqual(table.ref, f"A1:{openpyxl.utils.get_column_letter(last)}3")
        self.assertEqual(table.autoFilter.ref, table.ref)
        names = [c.name for c in table.tableColumns]
        self.assertEqual(names, [ws.cell(1, c).value for c in range(1, last + 1)])
        ids = [c.id for c in table.tableColumns]
        self.assertEqual(len(ids), len(set(ids)))


# ---------------------------------------------------------------------------
# Several runs of the real workflow
# ---------------------------------------------------------------------------

class TestManualAcrossRuns(unittest.TestCase):
    """
    Run 1: IMDB missing -> typed in, flagged Manual, counted in TRUE.
    Run 2 on that output: still missing -> not asked again, value kept.
    Run 3: the source now has it -> replaces the typed value, flag cleared.
    """

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name)
        self.book = self.dir / "Movies.xlsx"
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.append(["Movies", "Year"])
        ws.append(["Alpha", 2026])
        ws.append(["Beta", 2026])
        wb.save(self.book)

    def tearDown(self):
        self._tmp.cleanup()

    def _run(self, imdb_alpha, inputs, **kwargs):
        from update_scores import update_workbook

        def fetch_all(movies, api_key, delay=0.0, verbose=False, resolver=None,
                      rate_limiter=None, years=None, **kwargs):
            data = {
                "Alpha": scores("Alpha", 70, imdb_alpha, 20, 3.5, year=2026),
                "Beta": scores("Beta", 80, 8.0, 30, 4.0, year=2026),
            }
            return [data[m] for m in movies], []

        prompts = []

        def fake_input(prompt):
            prompts.append(prompt.strip())
            if not inputs:
                raise EOFError
            return inputs.pop(0)

        with patch("update_scores.fetch_all", side_effect=fetch_all), \
             patch("builtins.input", side_effect=fake_input), \
             patch("builtins.print"):
            update_workbook(self.book, self.book, api_key="k", delay=0.0, manual=True, **kwargs)

        ws = openpyxl.load_workbook(self.book).active
        hm = get_header_map(ws)
        row = {ws.cell(r, hm["Movies"]).value: r for r in range(2, ws.max_row + 1)}["Alpha"]
        cell = lambda col: ws.cell(row, hm[col]).value
        return prompts, cell

    def test_workflow(self):
        prompts, cell = self._run(imdb_alpha=None, inputs=["7.0"])
        self.assertEqual(prompts[0], "IMDB rating (0.0-10.0):")
        self.assertEqual(len(prompts), 2)        # the score, then the review
        self.assertTrue(prompts[1].startswith("Enter to save"))
        self.assertEqual(cell("IMDB"), 7.0)
        self.assertEqual(cell("Manual"), "IMDB")
        self.assertIsNotNone(cell("st.IMDB"))  # typed score counts in the composite

        prompts, cell = self._run(imdb_alpha=None, inputs=[])
        self.assertEqual(prompts, [])            # not asked again
        self.assertEqual(cell("IMDB"), 7.0)
        self.assertEqual(cell("Manual"), "IMDB")

        prompts, cell = self._run(imdb_alpha=7.4, inputs=[])
        self.assertEqual(prompts, [])
        self.assertEqual(cell("IMDB"), 7.4)      # real score replaces the typed one
        self.assertIsNone(cell("Manual"))

    def _set_alpha(self, col, value):
        wb = openpyxl.load_workbook(self.book)
        ws = wb.active
        hm = get_header_map(ws)
        row = {ws.cell(r, hm["Movies"]).value: r for r in range(2, ws.max_row + 1)}["Alpha"]
        ws.cell(row, hm[col]).value = value
        wb.save(self.book)

    def _week_passes(self):
        """Age SkippedOn and LastUpdated as if a week went by since the last run."""
        week_ago = (date.today() - timedelta(days=7)).isoformat()
        self._set_alpha("SkippedOn", week_ago)
        self._set_alpha("LastUpdated", week_ago)

    def test_skipped_movie_waits_like_a_stable_one(self):
        prompts, cell = self._run(imdb_alpha=None, inputs=[""], smart_update=True)
        self.assertEqual(prompts, ["IMDB rating (0.0-10.0):"])
        self.assertIsNone(cell("IMDB"))
        self.assertEqual(cell("SkippedOn"), date.today().isoformat())
        self.assertEqual(cell("SkipWeeks"), 1)

        prompts, cell = self._run(imdb_alpha=None, inputs=[], smart_update=True)
        self.assertEqual(prompts, [])            # left blank this week: not asked
        self.assertEqual(cell("SkipWeeks"), 1)

        self._week_passes()
        prompts, cell = self._run(imdb_alpha=None, inputs=[""], smart_update=True)
        self.assertEqual(prompts, ["IMDB rating (0.0-10.0):"])   # a week on: asked again
        self.assertEqual(cell("SkippedOn"), date.today().isoformat())
        self.assertEqual(cell("SkipWeeks"), 2)                     # next wait is two weeks

        self._week_passes()
        prompts, cell = self._run(imdb_alpha=None, inputs=[], smart_update=True)
        self.assertEqual(prompts, [])

        self._set_alpha("LastUpdated", "2000-01-01")    # fetch wait is up
        prompts, cell = self._run(imdb_alpha=7.4, inputs=[], smart_update=True)
        self.assertEqual(prompts, [])
        self.assertEqual(cell("IMDB"), 7.4)      # the source has it now
        self.assertIsNone(cell("SkippedOn"))
        self.assertIsNone(cell("SkipWeeks"))

    def test_typed_score_ends_the_wait(self):
        self._run(imdb_alpha=None, inputs=[""], smart_update=True)
        self._week_passes()
        prompts, cell = self._run(imdb_alpha=None, inputs=["7.0"], smart_update=True)
        self.assertEqual(cell("IMDB"), 7.0)
        self.assertIsNone(cell("SkippedOn"))
        self.assertIsNone(cell("SkipWeeks"))

    def test_manual_without_smart_update_asks_regardless(self):
        self._run(imdb_alpha=None, inputs=[""], smart_update=True)
        prompts, cell = self._run(imdb_alpha=None, inputs=[""])
        self.assertEqual(prompts, ["IMDB rating (0.0-10.0):"])
        self.assertEqual(cell("SkipWeeks"), 2)


class TestTitleFix(unittest.TestCase):
    """Typing "t" at a prompt renames the row and fetches under the new title."""

    def test_fixed_title_is_renamed_and_scored(self):
        with tempfile.TemporaryDirectory() as tmp:
            book = Path(tmp) / "Movies.xlsx"
            wb = openpyxl.Workbook()
            ws = wb.active
            ws.append(["Movies", "Year"])
            ws.append(["Alpah", None])
            ws.append(["Beta", 2026])
            wb.save(book)

            from update_scores import update_workbook

            def fetch_all(movies, api_key, delay=0.0, verbose=False, resolver=None,
                          rate_limiter=None, years=None, **kwargs):
                data = {
                    "Alpha": scores("Alpha", 70, None, 20, 3.5, year=2026),
                    "Beta": scores("Beta", 80, 8.0, 30, 4.0, year=2026),
                }
                return [data[m] for m in movies if m in data], [m for m in movies if m not in data]

            inputs = ["t", "Beta", "t", "Alpha", "7.0", ""]
            with patch("update_scores.fetch_all", side_effect=fetch_all), \
                 patch("builtins.input", side_effect=inputs), \
                 patch("builtins.print"):
                update_workbook(book, book, api_key="k", delay=0.0, manual=True)

            ws = openpyxl.load_workbook(book).active
            hm = get_header_map(ws)
            titles = [ws.cell(r, hm["Movies"]).value for r in range(2, ws.max_row + 1)]
            self.assertEqual(titles, ["Alpha", "Beta"])   # "Beta" was refused as a duplicate
            self.assertEqual(ws.cell(2, hm["Metacritic"]).value, 70)
            self.assertEqual(ws.cell(2, hm["IMDB"]).value, 7.0)
            self.assertEqual(ws.cell(2, hm["Manual"]).value, "IMDB")
            self.assertEqual(ws.cell(2, hm["Year"]).value, 2026)


if __name__ == "__main__":
    unittest.main()
