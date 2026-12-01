# Movie Score Scraper

A Python CLI tool that aggregates film scores from OMDb, Metacritic, and Letterboxd, applies min-max normalisation, and produces a review-count-weighted composite ranking — all written back to your Excel workbook.

![Python](https://img.shields.io/badge/Python-3776AB?style=flat-square&logo=python&logoColor=white)
![BeautifulSoup](https://img.shields.io/badge/BeautifulSoup4-3776AB?style=flat-square&logo=python&logoColor=white)
![openpyxl](https://img.shields.io/badge/openpyxl-3776AB?style=flat-square&logo=python&logoColor=white)
![pytest](https://img.shields.io/badge/pytest-0A9EDC?style=flat-square&logo=pytest&logoColor=white)
![Hypothesis](https://img.shields.io/badge/Hypothesis-3776AB?style=flat-square&logo=python&logoColor=white)

---

## What it does

For every title in a personal Movies.xlsx watchlist, the tool:

1. Fetches **Metascore** and **IMDB rating** from the [OMDb API](http://www.omdbapi.com/), and fills IMDb ratings OMDb doesn't have yet from [IMDb's daily ratings dataset](https://developer.imdb.com/non-commercial-datasets/)
2. Scrapes **critic review count** and **Metascore** from Metacritic:
   - For 4+ reviews: Uses published Metascore
   - For 1-3 reviews: Averages individual critic scores from the reviews page
   - For 0 reviews: Returns `None` (no default value)
3. Scrapes **average community rating** from Letterboxd
4. Checks all three sources matched the **same film** by release year, and records that year in the `Year` column (blank when they disagree)
5. Normalises all three scores column-wide using min-max scaling
6. Computes a **review-count-weighted composite score** grounded in Bayesian statistics
7. Writes results back to Movies.xlsx and opens it (pass `--output` to write to a separate file instead)

---

## Highlights

- **Three-pass pipeline** — fetch → normalise → composite. Normalisation is intentionally separated from the fetch loop because min-max scaling requires the full column to be known before any single value can be computed.
- **Review-count-weighted composite** — Metacritic's contribution to the composite scales with its critic review count. A score backed by 80 reviews carries more weight than the same score backed by 4.
- **Dynamic denominator** — missing scores are dropped from both numerator and denominator rather than substituted with zeros, preserving the relative weighting of whichever sources are available.
- **Resilient scraping** — all HTTP fetches retry up to 3 times with exponential back-off behind a thread-safe per-domain rate limiter. Per-movie failures are logged and skipped; the rest of the batch continues.
- **Cloudflare-safe Metacritic requests** — Metacritic sits behind Cloudflare, which fingerprints the TLS handshake and serves older Python/OpenSSL builds a 403 "Just a moment…" challenge even with browser headers. Metacritic requests go through [`curl_cffi`](https://github.com/lexiforest/curl_cffi) impersonating Chrome, so it works regardless of the local Python build.
- **Letterboxd lookup that survives odd titles** — a film's page is tried by slug first (year-suffixed when the year is known). If that fails, Letterboxd is asked for the film by the IMDb ID OMDb returned, then searched by title through its API (the site's own search pages sit behind a Cloudflare challenge and answer 403). A search result is only used when its title matches, or overlaps and the release year confirms it; a title that finds nothing is searched again without bracketed notes or a subtitle, so a row called `The Paradise (Telugu)` still finds *The Paradise*.
- **Year disambiguation** — an optional `Year` column steers all three sources to the right film when several share a title (e.g. *Parasite* 2019 vs. 1982). Left blank, it's filled with the year the sources matched, or left blank when they disagree; `--manual` asks for it.
- **IMDb ratings for new releases** — OMDb lags weeks behind IMDb on new films. When OMDb knows a film's IMDb ID but has no rating, the rating is read from IMDb's own daily ratings file (about 9 MB, downloaded at most once a day into `.imdb_cache/`; the last copy is used if a download fails). `--no-imdb-dataset` turns this off.
- **Screening listings** — cinema listings like *Gone with the Wind (2026 Event)* or *Dr Seuss' How The Grinch Stole Christmas (2000): 25th Anniversary* find the original film. The title as written is always searched first; only a source that can't find it is retried with the plain film title (see [Screening titles](#screening-titles)).
- **Same title, same year** — when two films share a title *and* a year, `--manual`'s year prompt lists them with their directors so you can pick one. The pick is saved in an `IMDbID` column, so later runs fetch the same film.
- **Typo spotting** — when Gemini finds a film whose title is a few characters off from the row's (*The Strangers: Chapters 3* → *Chapter 3*), the run log lists it, and `--manual` offers to rename the row.
- **Scriptable** — `--answers answers.csv` supplies years, IMDb IDs, renames and scores without prompting, and `--movie` can be repeated to run just a few titles.
- **Data safety** — existing cell values are never overwritten by a missing result, and they still count in the composite when a source returns nothing this run. The workbook is only saved once, at the end of a run, so an interrupted run leaves it as it was, and the version being replaced is copied to `backups/` first (the last 5 are kept).
- **Accurate stability tracking** — `StableWeeks` correctly resets when the composite score shifts by more than ±0.05; the previous value is snapshotted before any writes so the comparison is always against the real old score.
- **Smart scheduling** — `--smart-update` reads `StableWeeks` to skip movies whose scores haven't changed, reducing network requests on repeat runs. A movie stable for N weeks is not re-fetched for N weeks — except movies with a blank or hand-typed score, which are re-checked every run so a source that adds the film later is picked up. (It reads the *input* workbook — see [Usage](#usage) if you write to a separate `--output`.)
- **Manual entry that doesn't repeat itself** — `--manual` only asks about scores that are blank in the workbook, so anything you've typed in (or that was scraped before) is never asked again. Under `--smart-update`, a movie whose scores you left blank at the prompt backs off the same way stable movies do: left blank N times running, it isn't asked about again for N weeks. Typed scores are tagged in a `Manual` column and replaced automatically once a source has the film. Ctrl-C stops the prompting without discarding anything already entered.
- **Correctable prompts** — at a `--manual` prompt, `b` goes back a field and `t` fixes a typo'd title (the row is renamed and re-fetched). Everything typed is listed for review before it's saved, with the option to redo a movie or discard the lot.
- **AI-powered slug resolution** — optional Gemini integration looks up hard-to-find movie pages with Google Search as a last resort, only for sources that couldn't find the film at all, and never asks the AI for scores. Every answer is verified (title + year) before use, and answers are cached between runs.

---

## Project Structure

```
.
├── update_scores.py          # Thin orchestrator: fetch_all, update_workbook, CLI
├── scoring.py                # Data models (RawScores, NormalisedScores), scoring math, year resolution
├── excel.py                  # Workbook I/O, header management, Year column, stability tracking
├── manual.py                 # Interactive prompts for unknown years and missing scores, review before saving
├── answers.py                # --answers CSV: scripted years, IMDb IDs, renames and scores
├── requirements.txt
├── .env.example              # Template for .env (API keys)
├── Movies.xlsx               # Watchlist, updated in place (user-provided, not committed)
├── backups/                  # Last 5 versions of the workbook (generated, not committed)
├── .gemini_cache.json        # Cached Gemini answers (generated, not committed)
├── .imdb_cache/              # IMDb's daily ratings file (generated, not committed)
├── scraper/
│   ├── http.py               # Shared HTTP retry util, RateLimiter, slugify(), title/year matching
│   ├── omdb_client.py        # OMDb API client — Metascore + IMDB rating + release year
│   ├── metacritic_scraper.py # Scrapes critic review count + Metascore (curl_cffi, Cloudflare-safe)
│   ├── letterboxd_scraper.py # Scrapes average community rating
│   ├── imdb_ratings.py       # IMDb's daily ratings dataset, for ratings OMDb lacks
│   ├── titles.py             # Plain film titles for decorated screening listings
│   └── gemini_resolver.py    # Gemini + Google Search slug/ID lookup, answer cache (optional)
└── tests/
    ├── test_omdb_client.py
    ├── test_metacritic_scraper.py
    ├── test_letterboxd_scraper.py
    ├── test_orchestrator.py
    ├── test_normalisation_properties.py  # Property: normalise_column bounds
    ├── test_omdb_properties.py           # Property: OMDb parsing round-trip
    ├── test_composite_properties.py      # Property: formula correctness + safety
    ├── test_scraper_properties.py        # Property: review count, rating range, back-off
    ├── test_orchestrator_properties.py   # Property: input unchanged, output columns
    ├── test_manual.py                    # Manual prompts: progress counter, Ctrl-C handling, back, title fix, review
    ├── test_manual_workbook.py           # Blank-only prompts, Manual column, skip back-off, smart-update re-checks, Table1, title fix
    ├── test_year_disambiguation.py       # Year matching, auto-fill, and manual year prompts
    ├── test_open_output.py               # Auto-open, --no-open, locked-output guards, backups
    ├── test_gemini_validation.py         # Gemini IDs/slugs rejected unless title + year match
    ├── test_gemini_resolver.py           # Prompt, cache, model fallback, OMDb search, targeted retries
    └── test_run_improvements.py          # IMDb dataset, screening titles, typos, same-year picks, --answers
```

---

## Composite score — theory

### The problem: can you trust a 100% rating?

Consider three sellers offering the same product at the same price:

| Seller | Rating | Reviews |
|--------|--------|---------|
| A | 100% positive | 10 |
| B | 96% positive | 50 |
| C | 93% positive | 200 |

Most people instinctively distrust the 100% rating — it comes from so few reviews that it feels fragile. But how do you make that intuition *quantitative*?

This is the central question in [3Blue1Brown's series on Bayesian statistics](https://www.youtube.com/watch?v=8idr1WZ1A7Q), and it is the theoretical foundation for how this project weights the Metacritic score.

### Laplace's rule of succession

When you observe p positive reviews out of n total, your best estimate of the true underlying success rate is not p/n but:

```
(p + 1) / (n + 2)
```

You pretend there were two extra reviews — one positive, one negative — before seeing any data. This is **Laplace's rule of succession** (18th century). It encodes a Bayesian prior of genuine uncertainty: the more real data accumulates, the less those two phantom reviews matter.

Applied to the sellers above:

| Seller | Adjusted estimate | |
|--------|------------------|-|
| A | (10 + 1) / (10 + 2) = **91.7%** | |
| B | (48 + 1) / (50 + 2) = **94.2%** | ← best choice |
| C | (186 + 1) / (200 + 2) = **92.6%** | |

The seller with the highest raw percentage is not the best choice. The one with the most *evidence* behind a strong rating wins.

### Applying this to Metacritic

A Metascore is a weighted average of critic reviews. A score of 85 from 6 critics and a score of 85 from 80 critics are not equally trustworthy.

This project applies the same logic: rather than giving Metacritic a fixed weight, its contribution to the composite is **scaled by its critic review count**. A Metascore backed by 80 reviews carries 80× the influence of a single fixed-weight term; one backed by 4 reviews carries only 4×.

### Step 1 — Min-max normalisation

The three sources use incompatible scales (0–100, 0–10, 0–5). Before combining them, each column is rescaled to [0, 1]:

```
st.X[i] = (X[i] − min(X)) / (max(X) − min(X))
```

min and max are computed across the entire batch after all fetches complete — not per-movie. This is why the pipeline separates fetching from normalisation. The best movie in each column maps to 1.0, the worst to 0.0, and everything else falls proportionally in between.

### Step 2 — Review-count-weighted composite

```
TRUE = ((st.Metacritic × Reviews) + st.Letterboxd + Global_Max + Global_Min + st.IMDB)
       / (Reviews + 4)
```

| Term | Weight | Rationale |
|------|--------|-----------|
| st.Metacritic × Reviews | Reviews | Metacritic's influence scales with critical coverage |
| st.Letterboxd | 1 | Fixed unit weight |
| st.IMDB | 1 | Fixed unit weight |
| Global_Max | 1 | Batch anchor — highest normalised value across all columns |
| Global_Min | 1 | Batch anchor — lowest normalised value across all columns |

The denominator is Reviews + 4 (4 fixed-weight terms plus the variable Metacritic weight).

### Dynamic denominator

Missing scores are dropped from both numerator and denominator, not substituted with zeros.

| Condition | Effect on denominator |
|-----------|----------------------|
| Reviews == 0 | Base denominator is 4 (Metacritic term dropped) |
| st.Letterboxd is None | − 1 |
| st.IMDB is None | − 1 |
| Global anchors unavailable | − 2 |
| All terms missing | Return None |

---

## Setup

**Requirements:** Python 3.10 or newer (Python 3.9 is end-of-life and is not supported by the optional Gemini dependency), and a free [OMDb API key](https://www.omdbapi.com/apikey.aspx).

```bash
# Check that the selected Python is supported
python3 --version

# Create and activate a project virtual environment
python3 -m venv --upgrade-deps .venv-movie-score   # --upgrade-deps installs the latest pip
source .venv-movie-score/bin/activate        # macOS / Linux
# .venv-movie-score\Scripts\Activate.ps1    # Windows PowerShell

# Install dependencies
python -m pip install -r requirements.txt
```

Use Python 3.10 or newer to create the environment. A virtual environment keeps this project's packages separate from system Python. If `venv` reports `No such file or directory` for a path under `.venv/bin`, an existing `.venv` may contain links to a Python installation that has moved or been removed. Create the environment under a new name, such as `.venv-movie-score`, rather than deleting or overwriting the existing environment.

### Environment variables

Copy `.env.example` to `.env` and fill in your API keys:

```bash
cp .env.example .env
```

```env
# Required — OMDb API key (get one free at https://www.omdbapi.com/apikey.aspx)
OMDB_API_KEY=your_key_here

# Optional — Gemini API key for AI-powered slug resolution
GEMINI_API_KEY=your_gemini_key_here
```

The application loads `.env` automatically. You can also set these via environment variables or pass them as CLI flags (`--api-key`, `--gemini-key`).

**Optional:** Set `GEMINI_API_KEY` to enable AI-powered slug resolution for movies a source can't find at all. This uses Gemini with Google Search to find the correct URL slug for Metacritic, Letterboxd, or the IMDb ID for OMDb — but never asks the AI for scores. See [AI-Powered Slug Resolution](#ai-powered-slug-resolution).

---

## Usage

```bash
# Update all movies
python update_scores.py

# Process a single movie (repeat --movie for several)
python update_scores.py --movie "Boogie Nights"
python update_scores.py --movie "Ray Gunn" --movie "Josephine"

# Test with a random sample of 10
python update_scores.py --limit 10

# Process all movies in random order
python update_scores.py --random

# Use a custom input file
python update_scores.py --input my_list.xlsx

# Skip recently-stable movies (see note below)
python update_scores.py --smart-update

# Write to a separate file instead of updating Movies.xlsx in place
python update_scores.py --output Movies_updated.xlsx

# Ask for unknown release years and missing values
python update_scores.py --manual

# Answer those questions from a file instead (for scripts)
python update_scores.py --answers answers.csv

# Adjust request delay (default 1.0s between sources)
python update_scores.py --delay 2.0

# Enable AI-powered slug resolution for hard-to-find movies
python update_scores.py --gemini-key $GEMINI_API_KEY
```

When a run finishes, the output workbook opens in your default spreadsheet app (Excel, Numbers, …). Pass `--no-open` to skip that, e.g. for scheduled runs. Close it before the next run: Excel locks open workbooks on Windows, so the run stops straight away with a message if the workbook is still open, and if it gets opened mid-run the results are saved to a timestamped copy (`Movies_20260923-191500.xlsx`) instead of being lost.

On Windows, run these with the virtual environment's Python — `.venv\Scripts\python update_scores.py …` — or activate it first. A bare `python` may open the Microsoft Store instead.

**`--smart-update` and the output file:** smart-update decides what to skip from the `StableWeeks`, `LastUpdated`, `Manual`, `SkippedOn` and `SkipWeeks` columns of the *input* workbook. By default results are written back to the input, so stability history builds up on its own. If you pass a separate `--output`, the input is never changed and `--smart-update` never skips anything — run each time on the previous output instead (`--input Movies_updated.xlsx --output Movies_updated.xlsx`).

Movies with a blank score, or a score you typed in (listed in `Manual`), are never skipped: they're re-checked every run, so when Metacritic, Letterboxd or OMDb adds the film later, the real score is picked up. Re-checking is silent — with `--manual` you're still only asked about cells that are blank, and a movie whose scores you left blank at the prompt waits before it's asked about again (see [Manual entry](#manual-entry)).

### All CLI options

| Flag | Default | Description |
|------|---------|-------------|
| --input PATH | Movies.xlsx | Path to the input workbook |
| --output PATH | same as --input | Path for the output workbook (default: update the input in place) |
| --api-key KEY | — | OMDb API key (overrides OMDB_API_KEY env var) |
| --limit N | — | Pick N movies at random |
| --movie TITLE | — | Process only this movie, by exact title. Repeat for several |
| --delay SECS | 1.0 | Seconds between requests to each source |
| --verbose | off | Enable debug-level logging |
| --smart-update | off | Skip recently-stable movies |
| --manual | off | Prompt for unknown release years, then for scores blank in the workbook (`b` goes back, `t` fixes the title, Ctrl-C saves and stops) |
| --gemini-key KEY | — | Gemini API key for AI slug resolution (overrides GEMINI_API_KEY env var) |
| --random | off | Process movies in random order |
| --no-rate-limit | off | Disable the adaptive per-domain rate limiter (use the fixed `--delay` only) |
| --no-open | off | Don't open the output workbook when the run finishes |
| --answers CSV | — | Answer `--manual`'s questions from a file (see [Scripted answers](#scripted-answers)) |
| --no-imdb-dataset | off | Don't fill missing IMDb ratings from IMDb's daily ratings dataset |

---

## Input format

Place your watchlist in Movies.xlsx in the project root. The workbook must have a column named **Movies** with one title per row. All other columns are optional — the script adds any missing output columns automatically. The script updates this file in place; pass `--output` to write the results to a separate file and leave it untouched.

Before each save, the version about to be replaced is copied to `backups/Movies_<timestamp>.xlsx`, and the 5 most recent copies are kept. To undo a bad run, close the workbook and copy the latest backup over `Movies.xlsx`.

An optional **Year** column (release year) disambiguates films that share a title. When present, the year is sent to OMDb, and Metacritic and Letterboxd try the year-suffixed slug first (e.g. `/movie/buddy-2026/`, `/film/parasite-2019/`) and skip any page whose release year is more than 2 years off. Without it, `Parasite` resolves to the 1982 film on Letterboxd and `Buddy` to the 2019 film on Metacritic.

The 2-year tolerance exists because sources date the same film differently — a festival premiere and the theatrical release can be a year or two apart. *Without Blood* is 2024 on IMDb and Letterboxd (premiere) but 2026 on Metacritic (US release); either year works. OMDb only knows a film's first release year, so if a search with your year finds nothing, it retries without the year and accepts a match within 2 years.

Leave Year blank and the script fills it in for you (see **Output columns**) — check it to confirm the right film was found.

---

## Output columns

| Column | Description |
|--------|-------------|
| Year | Release year of the film the scores came from. A year you entered is kept as-is. Otherwise it's filled when Metacritic, Letterboxd and OMDb agree within 2 years (OMDb's year is used); left **blank** when they matched different films — the run log lists what each source found |
| Metacritic | Metascore (0–100) — Metacritic scrape, falls back to OMDb |
| st.Metacritic | Min-max normalised Metascore (0.0–1.0) |
| Reviews | Critic review count from Metacritic |
| Letterboxd | Average community rating (0.0–5.0) |
| st.Letterboxd | Min-max normalised Letterboxd rating (0.0–1.0) |
| IMDB | IMDB rating (0.0–10.0) from OMDb |
| st.IMDB | Min-max normalised IMDB rating (0.0–1.0) |
| TRUE | Weighted composite score (0.0–1.0, rounded to 2 dp) |
| LastUpdated | ISO date of last successful fetch (YYYY-MM-DD) |
| StableWeeks | Consecutive weeks the composite stayed within ±0.05 |
| Manual | Scores in this row you typed in with `--manual` (e.g. `IMDB, Letterboxd`). Cleared per score once a source supplies it |
| SkippedOn | ISO date you last left one of this row's scores blank at a `--manual` prompt. Cleared once the row has no blank scores |
| SkipWeeks | Times running you've left it blank. With `--smart-update`, the row isn't asked about again until this many weeks after `SkippedOn` |
| IMDbID | Optional. Pins the row to one IMDb title (`tt1234567`) when several films share its title and year. Added the first time you pick one at the year prompt (or set one with `--answers`). Clear the cell to unpin |

If a source returns nothing for a score this run, the value already in the cell is kept and used in the `st.*` and `TRUE` calculations. To clear a wrong value, delete the cell (and its entry in `Manual`).

If the workbook has an Excel table named `Table1`, it's extended to cover any column the script adds (`Year`, `Manual`, `SkippedOn`, `SkipWeeks`), so sorting the table in Excel keeps each row together.

---

## Manual entry

`--manual` first asks for the release year of any movie whose year is unknown (blank Year, and the sources matched different films), showing what each source found. The movie is re-fetched with the year you enter before any score prompts:

```
  Buddy [1/2 · 1 left]
    found: Metacritic 2019 · Letterboxd 1997 · OMDb 2026
    Release year: 2026
```

It then prompts for scores that are **blank in the workbook** and couldn't be fetched this run. Each prompt shows where you are in the queue:

```
  ── Manual entry for: Nirvana the Band the Show the Movie ── [3/12 · 9 left]
  (Enter skips a field · b goes back · t fixes the title · Ctrl-C stops and saves)

  Metascore (0-100): 74
  IMDB rating (0.0-10.0):
  Critic review count (0+): 12
```

- **Only blank cells are asked about.** A score already in the workbook — typed in on an earlier run, or scraped before — isn't asked again, even if the source still doesn't have it. So once you've filled a movie in, later runs stay quiet about it.
- **A movie you leave blank waits before it's asked about again** — with `--smart-update`, on the same schedule stable movies are re-fetched on. Left blank once, it's asked about again a week later; leave it blank again and the wait is two weeks, then three, and so on (`SkipWeeks`, counted from `SkippedOn`). The sources are still checked every run in the meantime.
- **Critic review count is only asked alongside a Metascore you type in.** A movie with no Metacritic page has no count to know, so it isn't asked on its own.
- **Typed scores are tagged** in the `Manual` column. They count in the composite like any other score, and smart-update keeps re-checking the movie. When a source adds the film, its score replaces yours and the tag is removed.
- **Movies that failed to fetch entirely** are asked about only for the fields their row is missing.

The count covers movies with at least one blank score plus failed movies with blanks — complete movies are never prompted for.

Press Enter to skip a field; the cell stays blank, and under `--smart-update` the movie isn't asked about again until its wait is up. A score that turns up in the meantime is filled in as usual, and once the row has no blanks the wait is cleared. To be asked sooner, run `--manual` without `--smart-update` (it asks about every blank score), or clear the row's `SkippedOn` cell. **Ctrl-C (or end of input) stops the prompting without losing work** — every entry already made is written to the output workbook, including the fields typed for the movie you were on when you interrupted.

### Fixing mistakes

- **Wrong number — type `b`** at the next prompt to go back a field and retype it. It works repeatedly, back to the movie's first field.
- **Typo in the title — type `t`**, then the correct title. The row is renamed in the workbook and the movie is fetched again under the new name; you're then asked only for whatever is still missing, which is often nothing. A title that's already in the workbook is refused. Anything typed for the movie before `t` is dropped.
- **Review before saving.** After the last movie, everything you typed is listed:

  ```
    ── Review: typed scores for 2 movie(s) ──
      1. Nirvana the Band the Show the Movie: Metascore 74 · Reviews 12
      2. Buddy: IMDB 6.5

    Enter to save, a number to redo that movie, d to discard typed scores:
  ```

  A number re-asks that movie from scratch. `d` drops every score typed this run; fetched scores and corrected titles are still saved. The review is skipped when nothing was typed, and after Ctrl-C, which saves straight away.

### Same title, same year

If two films share the title *and* the year you enter, the year can't tell them apart, so they're listed with their directors:

```
  Pluto [2/5 · 3 left]
    found: Metacritic — · Letterboxd 2026 · OMDb 2023
    Release year: 2026
    2 films called 'Pluto' came out in 2026:
      1. Pluto — Jane Doe (tt0000001)
      2. Pluto — John Roe (tt0000002)
    Which one? (number, Enter to leave it to the sources): 2
```

The pick is saved in the `IMDbID` column, and OMDb and Letterboxd are read for that exact film on every later run. Metacritic has no IMDb lookup, so it still matches by title and year. Directors are only shown when the year isn't enough.

### Possible typos

When Gemini finds a film whose title is a few characters off from the row's, it isn't used for scores, because it might be a different film. Instead it's listed at the end of the run log, and `--manual` asks before the score prompts:

```
  ── Possible title typos: 1 ──
  The Strangers: Chapters 3  →  The Strangers: Chapter 3
    Rename? (y/N): y
```

Saying yes renames the row and fetches it again, the same as typing `t` at a prompt. Only differences of a couple of characters count, so a missing or extra word isn't offered.

To fix a typed score after it has been saved, type over the cell in the workbook, or delete it (and its entry in `Manual`) to be asked again.

### Scripted answers

`--answers answers.csv` answers the same questions from a file, for scheduled or scripted runs. One answer per line, under a `title,field,value` header:

```csv
title,field,value
Josephine,year,2026
Josephine,imdb,8.0
Ray Gunn,metacritic,73
Ray Gunn,reviews,22
Pluto,imdb_id,tt36580813
The Strangers: Chapters 3,title,The Strangers: Chapter 3
```

| Field | Value |
|-------|-------|
| `year` | Release year, as at the year prompt |
| `imdb_id` | Pin the row to one IMDb title (written to `IMDbID`) |
| `title` | Rename the row. Other lines can use the old or new name |
| `metacritic` | Metascore, 0–100 |
| `reviews` | Critic review count |
| `letterboxd` | Letterboxd rating, 0.0–5.0 |
| `imdb` | IMDb rating, 0.0–10.0 |

- Scores are tagged in `Manual` like typed ones, and a source that has the score this run wins over the file.
- Movies in the file are always fetched, even when `--smart-update` would skip them.
- The whole file is checked before anything is fetched. Every bad line is reported and the run stops, so a typo can't half-apply.
- A rename onto a title already in the workbook stops the run too, so answers can't land on the wrong row. A rename that was already applied on an earlier run is skipped quietly, so the same file can be reused.
- With `--manual` as well, you're then asked only about what's still blank.

Titles that aren't in the workbook, or aren't among the `--movie` titles, are listed as warnings and ignored.

---

## IMDb ratings dataset

OMDb is often weeks behind IMDb on new releases: it knows the film's IMDb ID but reports no rating. For those movies the rating is read from [IMDb's daily ratings file](https://developer.imdb.com/non-commercial-datasets/) (`title.ratings.tsv.gz`, about 9 MB), which IMDb publishes for personal, non-commercial use.

- **Only when needed.** The file is only used when OMDb found a film but had no rating. If every movie in the run has an OMDb rating, nothing is downloaded or read.
- **At most once every 24 hours.** It's saved to `.imdb_cache/` next to the workbook and reused until it's a day old, counted from the last download. A run downloads it at most once, however many times it looks up ratings.
- **Failures don't stop the run.** If a download fails, the previous copy is used. With no copy at all, the rating stays blank as before.
- **Cost:** about 3 seconds to download, and about a second to read for a run's missing ratings.

A rating from the file counts as scraped: it replaces a score you typed and clears the `Manual` tag. Because the copy can be up to a day old, a film rated on IMDb for the first time today may not appear until the next day. `--no-imdb-dataset` turns this off.

---

## Screening titles

Cinema listings often decorate a film's title. When a source can't find the title as written, the run tries the plain film title for that source only:

| Listing | Also searched as |
|---------|------------------|
| Gone with the Wind (2026 Event) | Gone with the Wind |
| Jaws - 50th Anniversary | Jaws |
| Alien (Director's Cut) | Alien |
| Dr Seuss' How The Grinch Stole Christmas (2000): 25th Anniversary | Dr Seuss' How The Grinch Stole Christmas, then How The Grinch Stole Christmas — both checked against 2000 |

Titles that really contain one of these words are safe:

- **The title as written is always searched first.** *The Anniversary Party* or *The Event* are found under their own names, and no variant is ever tried for them.
- **Words are only removed from the end of the title, after a separator** (`: `, ` - `) **or inside brackets.** A title that's only the word (*Encore*, *Anniversary*), or has it as part of the name (*MET Opera: Cinderella Encore*), produces no variant.
- **Credits are only dropped when the year is known.** *Lee Cronin's The Mummy* → *The Mummy* is only searched with the year (from the `Year` column, a `(2000)` in the listing, or the sources that did find it). The usual year check then rules out the 1999 film. A credit is kept when only one word would remain (*Ocean's Eleven*).
- Each match is logged (`OMDb: found 'Gone with the Wind (2026 Event)' as 'Gone with the Wind' (1939)`), and the year check still applies.

Recognised decorations: *Nth Anniversary* (Edition/Re-release/Screening/Event), *Re-release*, *Re-issue*, *(YYYY) Event*, *Special/Fan Event*, *Encore*, *Screening*, *(4K) Remastered/Restoration/Restored*, *IMAX*, *3D*, *Sing-along*, *Director's Cut*, *Extended Edition/Cut*, and a bare *(YYYY)*.

---

## AI-Powered Slug Resolution

When a movie title doesn't match the URL slug conventions of Metacritic, Letterboxd, or OMDb, the scrapers will fail. The optional `GeminiResolver` uses the Gemini API to find the correct page as a last-resort fallback.

**How it works:**
1. Local slug heuristics are tried first (lowercase, hyphens, remove articles, year suffix, etc.)
2. If that fails, each source's own search is tried. For OMDb that's its search endpoint (`?s=`), which returns real titles with years and IMDb IDs; a result is used only if the title matches and the year is within 2 years (or, with no year, it's the only film by that title)
3. Only when both fail does GeminiResolver kick in, and **only for the sources that couldn't find the film at all**. A film that was found but has no score yet — a new release with no IMDB rating on OMDb, say — isn't sent to Gemini, since a better ID can't fix missing data
4. Gemini is told the release year (from the Year column, or the year the other sources agree on) and looks the identifier up with **Google Search grounding** rather than recalling it. In testing, without grounding every model invented a wrong IMDb ID for *Without Blood*; with grounding all of them returned the right one
5. The AI **never provides scores** — only URL identifiers
6. **Every answer is verified** before its scores are used: the page Gemini points to must match the title (ignoring case, punctuation, a leading "Prefix:", anniversary suffixes, and spacing around numbers) and have a release year within 2 years of the one you entered or the other sources agree on. Anything else is discarded with a `Gemini: rejected …` warning. If the source identifies the mismatched film, Gemini gets one targeted retry on the stronger model with the mismatch details; the title and year checks still apply.
7. **Answers are cached** in `.gemini_cache.json` next to your workbook (git-ignored), keyed by title and year, for 30 days. The cache uses a resolver-version namespace; bumping it when models or prompts change makes old answers get ignored. Rejected IDs are remembered and won't be reused.

**Models:** `gemini-3.5-flash-lite` is tried first for lower latency, followed by `gemini-3.5-flash` as a stronger fallback. Both are stable model IDs and support Google Search grounding. A model that's rate limited, unavailable to your key, or doesn't support search grounding is skipped for the rest of the run; a request that times out (90 s) or comes back empty is retried on the next model. A source mismatch gets one targeted retry on the stronger model.

**Cost:** search-grounded requests may be billed separately from ordinary Gemini requests once past any free allowance — check the current Gemini API pricing for your plan. The steps above keep calls to a handful per run.

**Example:**
```python
from scraper import GeminiResolver

resolver = GeminiResolver(api_key="your_gemini_key", cache_path=".gemini_cache.json")
ids = resolver.resolve_all_ids("Without Blood", year=2024, want=("imdb_id",))
# Returns: {"metacritic_slug": None, "letterboxd_slug": None, "imdb_id": "tt18398986"}
```

To enable, set `GEMINI_API_KEY` or pass `--gemini-key` on the CLI. To turn it off, remove the key.

---

## Troubleshooting

| Symptom | Cause and fix |
|---------|---------------|
| `Metacritic: HTTP 403` on every movie, `Reviews` always 0 | Cloudflare is challenging your Python's TLS fingerprint. Make sure `curl_cffi` is installed (`pip install -r requirements.txt`); upgrading to a current Python also helps |
| A movie's scores look wrong, or its `Year` is blank | The sources matched different films with the same title. Check the run log's `Year: sources matched different films` line, then enter the right release year in the `Year` column (or answer the year prompt in `--manual`) |
| `… is open in another program (probably Excel)` at the start of a run | The output workbook from the last run is still open (it opens automatically). Close it and run again |
| A run left bad scores in `Movies.xlsx` | Close the workbook and copy the newest file in `backups/` over `Movies.xlsx` — it's the version from just before that run |
| Results saved to `Movies_<timestamp>.xlsx` instead | The workbook was opened in Excel during the run. Close it and copy the timestamped file over `Movies.xlsx` |
| `GeminiResolver: … API key not valid` | `GEMINI_API_KEY` in `.env` is still the `your_gemini_key_here` placeholder or is wrong. Set a real key, or remove the line to turn Gemini off |
| Letterboxd can't find a movie the other sources have | Check the row's `Year` — a search result from a different year is rejected (more than 2 years off). Rows named for a screening (`… 10th Anniversary Remastered`, `2026 Cat Video Fest`) may need the film's own title |
| A movie's title has a typo | Check the end of the run log for `Possible title typos`. Accept the rename at `--manual`'s prompt, type `t` at one of its score prompts, add a `title` line to `--answers`, or fix the cell in the workbook |
| A movie's scores come from the wrong one of two same-year films | Put the right film's IMDb ID (`tt…`) in the `IMDbID` column, or add an `imdb_id` line to `--answers`. The year prompt only offers the list when the sources disagree about the year |
| A new release has no IMDb rating | OMDb hasn't caught up yet, and IMDb's daily dataset is used instead. If it's still blank, the film has no IMDb rating yet, or OMDb didn't find it (check the `OMDb:` lines in the log) |
| A score you typed in is wrong, or you want to be asked again | During the run, type `b` to go back a field, or redo the movie from the review list. After it's saved: delete the cell (and its entry in the `Manual` column) in the workbook you feed back in; the next `--manual` run asks for it. For a score you left blank at the prompt, run `--manual` without `--smart-update`, or clear the row's `SkippedOn` cell |
| A Gemini answer looks wrong or stale | Delete `.gemini_cache.json` to clear cached answers (they also expire after 30 days) |
| IMDB rating differs slightly from imdb.com | OMDb's copy of IMDb ratings lags a few days, most noticeably for new releases still gaining votes. The film is right; the number catches up |

---

## Running the tests

```bash
# Full test suite
python -m pytest

# Verbose output
python -m pytest -v

# Property-based tests only
python -m pytest tests/test_normalisation_properties.py tests/test_composite_properties.py tests/test_scraper_properties.py tests/test_omdb_properties.py tests/test_orchestrator_properties.py
```

All network calls (OMDb, Metacritic, Letterboxd, Gemini) are mocked, so the suite runs offline and needs no API keys.

---

## Author

**Ismail Jhaveri** — [LinkedIn](https://www.linkedin.com/in/ismail-jhaveri-2021/) · [ismailj@usf.edu](mailto:ismailj@usf.edu)
