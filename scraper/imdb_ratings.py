"""
scraper/imdb_ratings.py
=======================
IMDb ratings from IMDb's own daily dataset (title.ratings.tsv.gz), used when
OMDb knows a film's IMDb ID but has no rating for it yet. OMDb lags behind
IMDb by weeks for new releases.

The file (about 8 MB) is downloaded at most once a day into a cache folder.
If a download fails, the last copy is used. If there is no copy, the lookup
returns nothing and the run carries on.

IMDb publishes these datasets for personal and non-commercial use:
https://developer.imdb.com/non-commercial-datasets/
"""

import gzip
import logging
import os
import time
from pathlib import Path
from typing import Iterable, Optional

import requests

logger = logging.getLogger(__name__)

DATASET_URL = "https://datasets.imdbws.com/title.ratings.tsv.gz"
FILE_NAME = "title.ratings.tsv.gz"
MAX_AGE_SECONDS = 24 * 3600


class ImdbRatings:
    """Look up (rating, votes) by IMDb ID from the cached dataset."""

    def __init__(self, cache_dir: Path, max_age: float = MAX_AGE_SECONDS,
                 url: str = DATASET_URL, session=None):
        self.cache_dir = Path(cache_dir)
        self.max_age = max_age
        self.url = url
        self.session = session or requests.Session()
        self._checked = False
        self._file: Optional[Path] = None
        self._found: dict[str, tuple[float, int]] = {}
        self._missing: set[str] = set()

    @property
    def path(self) -> Path:
        return self.cache_dir / FILE_NAME

    def _ensure_file(self) -> Optional[Path]:
        """Download the dataset when there's no copy from the last day. Runs once."""
        if self._checked:
            return self._file
        self._checked = True

        path = self.path
        fresh = path.exists() and time.time() - path.stat().st_mtime < self.max_age
        if not fresh:
            tmp = path.with_name(path.name + ".tmp")
            try:
                self.cache_dir.mkdir(parents=True, exist_ok=True)
                logger.info("IMDb: downloading today's ratings dataset")
                with self.session.get(self.url, stream=True, timeout=60) as resp:
                    resp.raise_for_status()
                    with open(tmp, "wb") as fh:
                        for chunk in resp.iter_content(chunk_size=1 << 16):
                            fh.write(chunk)
                os.replace(tmp, path)
            except (requests.RequestException, OSError) as exc:
                logger.warning(
                    "IMDb: couldn't download the ratings dataset (%s)%s", exc,
                    " — using the last copy" if path.exists() else "",
                )
                try:
                    tmp.unlink()
                except OSError:
                    pass

        self._file = path if path.exists() else None
        return self._file

    def lookup(self, imdb_ids: Iterable[Optional[str]]) -> dict[str, tuple[float, int]]:
        """Return {imdb_id: (rating, votes)} for the IDs the dataset has a rating for."""
        ids = {i for i in imdb_ids if i}
        wanted = ids - set(self._found) - self._missing
        if wanted:
            path = self._ensure_file()
            if path is not None:
                try:
                    self._scan(path, wanted)
                except (OSError, EOFError, ValueError) as exc:
                    logger.warning("IMDb: couldn't read the ratings dataset (%s)", exc)
            self._missing |= wanted - set(self._found)
        return {i: self._found[i] for i in ids if i in self._found}

    def _scan(self, path: Path, wanted: set) -> None:
        remaining = set(wanted)
        with gzip.open(path, "rt", encoding="utf-8") as fh:
            next(fh, None)  # header: tconst, averageRating, numVotes
            for line in fh:
                imdb_id, _, rest = line.partition("\t")
                if imdb_id not in remaining:
                    continue
                rating, _, votes = rest.rstrip("\n").partition("\t")
                try:
                    self._found[imdb_id] = (float(rating), int(votes))
                except ValueError:
                    pass
                remaining.discard(imdb_id)
                if not remaining:
                    break
