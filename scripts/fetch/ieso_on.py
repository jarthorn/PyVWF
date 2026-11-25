#!/usr/bin/env python
"""Fetch IESO Generator Output and Capability Month CSVs for Ontario.

USER-EXECUTED. No registration or credentials are needed: the public reports
site serves the files without a login:

    python scripts/fetch/ieso_on.py             # 2020-2024 by default
    python scripts/fetch/ieso_on.py --dry-run   # list URLs, download nothing
    python scripts/fetch/ieso_on.py --years 2023 2024

What it fetches (verified against reports-public.ieso.ca):

  Monthly Generator Output and Capability CSVs, one file per calendar month
  from May 2019 onward (hourly Output, Available Capacity and Forecast per
  facility ≥20 MW):
    https://reports-public.ieso.ca/public/GenOutputCapabilityMonth/
        PUB_GenOutputCapabilityMonth_<YYYYMM>.csv

  Older hourly archives (2010 to April 2019) live under the Data Directory as
  yearly GOC packs; this script covers the monthly series only.

Output layout (consumed by scripts/process/ieso_on.py):
    <input-root>/raw/ieso/PUB_GenOutputCapabilityMonth_<YYYYMM>.csv
where <input-root> is $PYVWF_INPUT if set, else ./input.

Downloads are resumable: existing files are skipped; partial downloads land
in a .part file and are renamed only on success. Reproductions of IESO
content must carry the IESO copyright notice (Terms of Use).
"""

from __future__ import annotations

import argparse
import http.client
import os
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

BASE = "https://reports-public.ieso.ca/public/GenOutputCapabilityMonth"
FILE = "PUB_GenOutputCapabilityMonth_{yyyymm}.csv"
# Monthly series begins May 2019; default window matches configs/regions/ca_on.toml.
DEFAULT_YEARS = (2020, 2024)


def output_dir() -> Path:
    root = Path(os.environ.get("PYVWF_INPUT", "input"))
    return root / "raw" / "ieso"


def month_stamps(year_start: int, year_end: int) -> list[str]:
    stamps = []
    for year in range(year_start, year_end + 1):
        for month in range(1, 13):
            if year == 2019 and month < 5:
                continue
            stamps.append(f"{year}{month:02d}")
    return stamps


def download(url: str, dest: Path, *, attempts: int = 4) -> None:
    part = dest.with_suffix(dest.suffix + ".part")
    # A browser-like UA: the public host sometimes drops a short script UA mid-body.
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 pyvwf-fetch"})
    last_error: Exception | None = None
    for attempt in range(1, attempts + 1):
        try:
            with urllib.request.urlopen(req, timeout=120) as resp, open(part, "wb") as fh:
                fh.write(resp.read())
            part.rename(dest)
            return
        except (
            urllib.error.URLError,
            TimeoutError,
            ConnectionError,
            OSError,
            http.client.RemoteDisconnected,
            http.client.IncompleteRead,
        ) as exc:
            last_error = exc
            if part.exists():
                part.unlink()
            if attempt == attempts:
                break
            time.sleep(2 * attempt)
    assert last_error is not None
    raise last_error


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument(
        "--years",
        type=int,
        nargs=2,
        default=list(DEFAULT_YEARS),
        metavar=("START", "END"),
        help="Inclusive calendar years to fetch",
    )
    ap.add_argument("--dry-run", action="store_true", help="List URLs only")
    args = ap.parse_args()
    y0, y1 = args.years
    if y0 > y1:
        sys.exit(f"years start {y0} is after end {y1}")

    out = output_dir()
    out.mkdir(parents=True, exist_ok=True)
    stamps = month_stamps(y0, y1)
    ok = skipped = failed = 0
    for stamp in stamps:
        name = FILE.format(yyyymm=stamp)
        url = f"{BASE}/{name}"
        dest = out / name
        if args.dry_run:
            print(url)
            continue
        if dest.is_file():
            skipped += 1
            continue
        try:
            download(url, dest)
            ok += 1
            print(f"fetched {name}")
            time.sleep(0.5)
        except urllib.error.HTTPError as exc:
            failed += 1
            print(f"HTTP {exc.code} for {name}", file=sys.stderr)
        except Exception as exc:  # noqa: BLE001 - report and continue the month loop
            failed += 1
            print(f"error for {name}: {exc}", file=sys.stderr)

    if args.dry_run:
        return
    print(f"done: fetched {ok}, skipped {skipped}, failed {failed} under {out}")
    if failed and not ok and not skipped:
        sys.exit(1)


if __name__ == "__main__":
    main()
