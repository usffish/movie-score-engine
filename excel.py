"""
excel.py
========
Workbook I/O, header management, and stability-tracking helpers.
"""

import logging
import re
import sys
from datetime import date, datetime
from pathlib import Path
from typing import Optional

import openpyxl

from scoring import NormalisedScores, RawScores

logger = logging.getLogger(__name__)

EXPECTED_HEADERS = [
    "Movies", "Year", "Metacritic", "st.Metacritic", "Reviews",
    "Letterboxd", "st.Letterboxd", "IMDB", "st.IMDB", "TRUE",
    "LastUpdated", "StableWeeks", "Manual", "SkippedOn", "SkipWeeks",
]

# Column listing which scores in a row were typed in with --manual rather than
# scraped, e.g. "IMDB, Letterboxd".  A scraped value replaces a typed one and
# clears it from this list.
MANUAL_COLUMN = "Manual"

# Raw-score field behind each column a manual entry can fill.
MANUAL_FIELDS = {
    "Metacritic": "metascore",
    "Reviews": "review_count",
    "Letterboxd": "letterboxd_rating",
    "IMDB": "imdb_rating",
}

# Optional column pinning a row to one IMDb title (tt1234567), for titles
# where several films share a name and a release year.  Only added to the
# workbook the first time a film is picked, then read on every run.
IMDB_ID_COLUMN = "IMDbID"

_TABLE_NAME = "Table1"
_TABLE_CORE_COLS = [
    "Movies", "Metacritic", "st.Metacritic", "Reviews",
    "Letterboxd", "st.Letterboxd", "IMDB", "st.IMDB", "TRUE",
    "LastUpdated", "StableWeeks",
]

SCORE_COLUMN_MAP = {
    "Metacritic": "metascore",
    "st.Metacritic": "st_metacritic",
    "Reviews": "review_count",
    "Letterboxd": "letterboxd_rating",
    "st.Letterboxd": "st_letterboxd",
    "IMDB": "imdb_rating",
    "st.IMDB": "st_imdb",
    "TRUE": "composite",
}

_STABILITY_THRESHOLD = 0.05


def load_workbook_from_path(path: Path):
    wb = openpyxl.load_workbook(path)
    ws = wb.active
    return wb, ws


def get_header_map(ws) -> dict:
    """Return {header_name: col_index} from the first row."""
    headers = {}
    for cell in ws[1]:
        if cell.value:
            headers[str(cell.value).strip()] = cell.column
    return headers


def ensure_headers(ws, header_map: dict) -> dict:
    """Add any missing output columns to the worksheet."""
    max_col = ws.max_column
    for header in EXPECTED_HEADERS:
        if header not in header_map:
            max_col += 1
            ws.cell(row=1, column=max_col, value=header)
            header_map[header] = max_col
    return header_map


def migrate_stability_columns(ws, header_map: dict) -> dict:
    """
    Move LastUpdated and StableWeeks into the columns immediately after TRUE
    so they fall inside Table1 and sort with the rest of the data.

    If they are already adjacent to TRUE (or TRUE is not present), this is a
    no-op.  When a migration is needed the old cells are cleared after copying.
    """
    from openpyxl.utils import get_column_letter
    from openpyxl.worksheet.table import TableColumn

    true_col = header_map.get("TRUE")
    lu_col = header_map.get("LastUpdated")
    sw_col = header_map.get("StableWeeks")

    if true_col is None or lu_col is None or sw_col is None:
        return header_map

    target_lu = true_col + 1
    target_sw = true_col + 2

    if lu_col == target_lu and sw_col == target_sw:
        return header_map

    max_row = ws.max_row

    table = ws.tables.get(_TABLE_NAME)
    if table is not None:
        new_ref = f"A1:{get_column_letter(target_sw)}{max_row}"
        table.ref = new_ref
        existing = {c.name: c for c in table.tableColumns}
        new_cols = []
        for col_name in _TABLE_CORE_COLS:
            if col_name in existing:
                new_cols.append(existing[col_name])
            else:
                col_idx = header_map.get(col_name) or (
                    target_lu if col_name == "LastUpdated" else target_sw
                )
                new_cols.append(TableColumn(id=col_idx, name=col_name))
        table.tableColumns = new_cols

    if lu_col != target_lu:
        ws.cell(row=1, column=target_lu, value="LastUpdated")
        for r in range(2, max_row + 1):
            ws.cell(row=r, column=target_lu, value=ws.cell(row=r, column=lu_col).value)
        for r in range(1, max_row + 1):
            ws.cell(row=r, column=lu_col).value = None
        header_map["LastUpdated"] = target_lu

    if sw_col != target_sw:
        ws.cell(row=1, column=target_sw, value="StableWeeks")
        for r in range(2, max_row + 1):
            ws.cell(row=r, column=target_sw, value=ws.cell(row=r, column=sw_col).value)
        for r in range(1, max_row + 1):
            ws.cell(row=r, column=sw_col).value = None
        header_map["StableWeeks"] = target_sw

    logger.info(
        "Migrated LastUpdated/StableWeeks to cols %d/%d (inside Table1)",
        target_lu, target_sw,
    )
    return header_map


def extend_table_to_stability_cols(ws) -> None:
    """
    Grow Table1 to cover every column the script manages (up to the last of
    EXPECTED_HEADERS present, e.g. an appended Year or SkipWeeks column) and every
    row, so sorting the table in Excel keeps each row's values together.

    Excel requires one tableColumn per column in the ref, named after its
    header cell, and the autoFilter range to match the table's.
    """
    from openpyxl.utils import get_column_letter, range_boundaries
    from openpyxl.worksheet.table import TableColumn

    table = ws.tables.get(_TABLE_NAME)
    if table is None:
        return

    header_map = get_header_map(ws)
    managed = [header_map[h] for h in EXPECTED_HEADERS + [IMDB_ID_COLUMN] if h in header_map]
    if not managed:
        return

    min_col, min_row, max_col, _ = range_boundaries(table.ref)
    last_col = max(max_col, max(managed))
    new_ref = f"{get_column_letter(min_col)}{min_row}:{get_column_letter(last_col)}{ws.max_row}"

    if table.ref == new_ref:
        return

    next_id = max((c.id for c in table.tableColumns), default=0) + 1
    for col in range(max_col + 1, last_col + 1):
        header = ws.cell(row=min_row, column=col).value
        name = str(header) if header not in (None, "") else f"Column{col}"
        table.tableColumns.append(TableColumn(id=next_id, name=name))
        next_id += 1

    table.ref = new_ref
    if table.autoFilter is not None:
        table.autoFilter.ref = new_ref

    logger.debug("Updated %s ref to %s", _TABLE_NAME, new_ref)


def read_manual_fields(ws, ws_row: int, header_map: dict) -> set:
    """Return the set of column names listed in the row's Manual cell."""
    col = header_map.get(MANUAL_COLUMN)
    if col is None:
        return set()
    raw = ws.cell(row=ws_row, column=col).value
    if not raw:
        return set()
    return {part.strip() for part in str(raw).split(",") if part.strip() in MANUAL_FIELDS}


def write_manual_fields(ws, ws_row: int, header_map: dict, fields: set) -> None:
    """Write *fields* to the row's Manual cell in column order; blank when empty."""
    col = header_map.get(MANUAL_COLUMN)
    if col is None:
        return
    ordered = [name for name in MANUAL_FIELDS if name in fields]
    # Assign directly: ws.cell(..., value=None) leaves the old value in place.
    ws.cell(row=ws_row, column=col).value = ", ".join(ordered) if ordered else None


def read_existing_scores(ws, ws_row: int, header_map: dict) -> RawScores:
    """
    Read the current score values from a workbook row into a RawScores object.
    """
    def _int_cell(col_name):
        col = header_map.get(col_name)
        if col is None:
            return None
        val = ws.cell(row=ws_row, column=col).value
        try:
            return int(val) if val is not None else None
        except (ValueError, TypeError):
            return None

    def _float_cell(col_name):
        col = header_map.get(col_name)
        if col is None:
            return None
        val = ws.cell(row=ws_row, column=col).value
        try:
            return float(val) if val is not None else None
        except (ValueError, TypeError):
            return None

    metascore = _int_cell("Metacritic")
    imdb_rating = _float_cell("IMDB")
    review_count_raw = _int_cell("Reviews")
    review_count = review_count_raw if review_count_raw is not None else 0
    letterboxd_rating = _float_cell("Letterboxd")

    return RawScores(
        title="",
        metascore=metascore,
        imdb_rating=imdb_rating,
        review_count=review_count,
        letterboxd_rating=letterboxd_rating,
    )


def read_years(ws, header_map: dict, movie_rows: list) -> dict:
    """
    Return {title: year} from the optional Year column.

    Rows with a blank or unparseable year are left out.  If the workbook has
    no Year column, returns an empty dict.
    """
    year_col = header_map.get("Year")
    if year_col is None:
        return {}

    years = {}
    for ws_row, title in movie_rows:
        raw = ws.cell(row=ws_row, column=year_col).value
        if isinstance(raw, (datetime, date)):
            years[title] = raw.year
            continue
        try:
            year = int(float(str(raw).strip()))
        except (ValueError, TypeError):
            continue
        if 1870 <= year <= 2100:
            years[title] = year
    return years


_IMDB_ID_RE = re.compile(r"^tt\d{7,}$")


def read_imdb_ids(ws, header_map: dict, movie_rows: list) -> dict:
    """
    Return {title: imdb_id} from the optional IMDbID column.  Cells that
    aren't an IMDb title ID (tt followed by digits) are ignored.
    """
    col = header_map.get(IMDB_ID_COLUMN)
    if col is None:
        return {}
    ids = {}
    for ws_row, title in movie_rows:
        raw = ws.cell(row=ws_row, column=col).value
        value = str(raw).strip() if raw is not None else ""
        if _IMDB_ID_RE.match(value):
            ids[title] = value
    return ids


def write_imdb_id(ws, ws_row: int, header_map: dict, imdb_id: str) -> None:
    """Pin a row to *imdb_id*, adding the IMDbID column on first use."""
    col = header_map.get(IMDB_ID_COLUMN)
    if col is None:
        col = ws.max_column + 1
        ws.cell(row=1, column=col, value=IMDB_ID_COLUMN)
        header_map[IMDB_ID_COLUMN] = col
    ws.cell(row=ws_row, column=col, value=imdb_id)


def read_gap_state(ws, ws_row: int, header_map: dict) -> tuple:
    """
    Return which of the row's scores are blank or hand-typed, and the typed
    values — one entry per MANUAL_FIELDS column: None when blank, the value
    when listed in the Manual column, "scraped" otherwise.

    Comparing this before and after a run tells update_stability whether a
    blank got filled or a typed score changed or was replaced by a scraped one.
    """
    manual_fields = read_manual_fields(ws, ws_row, header_map)
    state = []
    for col_name in MANUAL_FIELDS:
        col_idx = header_map.get(col_name)
        value = ws.cell(row=ws_row, column=col_idx).value if col_idx else None
        if value is None:
            state.append(None)
        elif col_name in manual_fields:
            state.append(value)
        else:
            state.append("scraped")
    return tuple(state)


def _read_date_and_weeks(ws, ws_row: int, header_map: dict,
                         date_header: str, weeks_header: str) -> tuple:
    """
    Read (when: date | None, weeks: int) from a date column and its week-count
    column in the workbook row.
    """
    when = None
    date_col = header_map.get(date_header)
    if date_col:
        raw = ws.cell(row=ws_row, column=date_col).value
        if raw:
            try:
                if isinstance(raw, datetime):
                    when = raw.date()
                elif isinstance(raw, date):
                    when = raw
                else:
                    when = date.fromisoformat(str(raw)[:10])
            except (ValueError, TypeError):
                pass

    weeks = 0
    weeks_col = header_map.get(weeks_header)
    if weeks_col:
        raw = ws.cell(row=ws_row, column=weeks_col).value
        try:
            weeks = int(raw) if raw is not None else 0
        except (ValueError, TypeError):
            weeks = 0

    return when, weeks


def _read_stability(ws, ws_row: int, header_map: dict) -> tuple:
    """
    Read (last_updated: date | None, stable_weeks: int) from the workbook row.
    """
    return _read_date_and_weeks(ws, ws_row, header_map, "LastUpdated", "StableWeeks")


def should_update(ws, ws_row: int, header_map: dict, today: date) -> bool:
    """
    Return True if this movie should be fetched in a smart-update run.

    Rules:
      1. Never been updated (no LastUpdated) → always update.
      2. Already updated today → skip, so a second run the same day only
         fetches movies added since (and doesn't inflate StableWeeks).
      3. StableWeeks == 0 → always update.
      4. Otherwise: update only if days since last update >= StableWeeks * 7.

    Rows with blank or hand-typed scores back off the same way: they count as
    stable while those gaps stay the same (see update_stability).
    """
    last_updated, stable_weeks = _read_stability(ws, ws_row, header_map)

    if last_updated is None:
        return True
    if last_updated >= today:
        return False
    if stable_weeks == 0:
        return True

    days_since = (today - last_updated).days
    return days_since >= stable_weeks * 7


def should_ask(ws, ws_row: int, header_map: dict, today: date) -> bool:
    """
    Return True if --manual should ask about this row's blank scores in a
    smart-update run.

    The prompts back off the way fetching does: a row whose scores were left
    blank at the prompt N times running (SkipWeeks) isn't asked about again
    until N weeks after the last time (SkippedOn).  StableWeeks itself can't
    be used — it tracks whether the scores changed, not whether the prompt
    was answered.
    """
    skipped_on, skip_weeks = _read_date_and_weeks(ws, ws_row, header_map, "SkippedOn", "SkipWeeks")

    if skipped_on is None or skip_weeks == 0:
        return True

    days_since = (today - skipped_on).days
    return days_since >= skip_weeks * 7


def update_skip(
    ws,
    ws_row: int,
    header_map: dict,
    today: date,
    has_blank: bool,
    skipped: bool,
) -> None:
    """
    Update SkippedOn and SkipWeeks for a row after the manual prompts.

    *skipped* means the row was asked about this run and a score was left
    blank: SkippedOn becomes today and SkipWeeks goes up by 1.  A row with no
    blank score left (*has_blank* False) has both cleared.  Otherwise the row
    wasn't asked about, and both stay as they are.
    """
    on_col = header_map.get("SkippedOn")
    weeks_col = header_map.get("SkipWeeks")
    if not on_col or not weeks_col:
        return

    if not has_blank:
        # Assign directly: ws.cell(..., value=None) leaves the old value in place.
        ws.cell(row=ws_row, column=on_col).value = None
        ws.cell(row=ws_row, column=weeks_col).value = None
    elif skipped:
        _, prev_skip_weeks = _read_date_and_weeks(ws, ws_row, header_map, "SkippedOn", "SkipWeeks")
        ws.cell(row=ws_row, column=on_col, value=today.isoformat())
        ws.cell(row=ws_row, column=weeks_col, value=prev_skip_weeks + 1)


def read_prev_composite(ws, ws_row: int, header_map: dict) -> Optional[float]:
    """Read the current TRUE composite value from a workbook row (before overwriting)."""
    true_col = header_map.get("TRUE")
    if not true_col:
        return None
    raw = ws.cell(row=ws_row, column=true_col).value
    try:
        return float(raw) if raw is not None else None
    except (ValueError, TypeError):
        return None


def update_stability(
    ws,
    ws_row: int,
    header_map: dict,
    new_composite: Optional[float],
    prev_composite: Optional[float],
    today: date,
    manual_unchanged: bool = False,
    gaps_changed: bool = False,
) -> None:
    """
    Update LastUpdated and StableWeeks for a row after a successful fetch.

    StableWeeks increments by 1 if the new composite is within ±0.05 of the
    previous value; resets to 0 if it changed more than that, or if
    *gaps_changed* (a blank score was filled, or a typed one changed or was
    replaced — compare read_gap_state before and after).

    *prev_composite* must be read from the workbook BEFORE the new scores are
    written — the caller is responsible for this ordering.
    """
    lu_col = header_map.get("LastUpdated")
    sw_col = header_map.get("StableWeeks")

    _, prev_stable_weeks = _read_stability(ws, ws_row, header_map)

    if gaps_changed:
        new_stable_weeks = 0
    elif manual_unchanged:
        new_stable_weeks = prev_stable_weeks + 1
    elif new_composite is None or prev_composite is None:
        new_stable_weeks = 0
    elif abs(new_composite - prev_composite) <= _STABILITY_THRESHOLD:
        new_stable_weeks = prev_stable_weeks + 1
    else:
        new_stable_weeks = 0

    if lu_col:
        ws.cell(row=ws_row, column=lu_col, value=today.isoformat())
    if sw_col:
        ws.cell(row=ws_row, column=sw_col, value=new_stable_weeks)
