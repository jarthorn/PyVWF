#!/usr/bin/env python
"""Fetch the Statistics Canada tables for the Canada region.

USER-EXECUTED. Both tables are published with no access gate. Nothing from
either file is committed. Redistribution of the generation table follows the
Statistics Canada Open Licence: "Source: Statistics Canada, Table
25-10-0015-01." The capacity table's statement is "Source: Statistics Canada,
Table 25-10-0022-01."

    python scripts/fetch/statcan_ca.py
    python scripts/fetch/statcan_ca.py --dry-run

Writes, under ``<input-root>/raw/statcan/``:

    25100015-eng.zip    monthly generation by type (table 25-10-0015-01)
    25100022-eng.zip    annual installed capacity by type (table 25-10-0022-01)

The capacity file is the capacity reference. It is not an observation series,
and ``scripts/process/statcan_ca.py`` does not read it.
"""

from __future__ import annotations

import urllib.request
from pathlib import Path

from pyvwf.cli.common import add_input_path, make_parser

#: The download was checked with a browser user agent.
_USER_AGENT = "Mozilla/5.0 (compatible; pyvwf-fetch)"

FILES = {
    "25100015-eng.zip": "https://www150.statcan.gc.ca/n1/tbl/csv/25100015-eng.zip",
    "25100022-eng.zip": "https://www150.statcan.gc.ca/n1/tbl/csv/25100022-eng.zip",
}


def download(url: str, dest: Path) -> None:
    part = dest.with_suffix(dest.suffix + ".part")
    request = urllib.request.Request(url, headers={"User-Agent": _USER_AGENT})
    with urllib.request.urlopen(request) as response, open(part, "wb") as handle:
        handle.write(response.read())
    part.rename(dest)


def main(argv: list[str] | None = None) -> None:
    parser = make_parser(__doc__)
    add_input_path(parser, "--out", "raw", "statcan", help="Directory for the two zip files")
    parser.add_argument("--dry-run", action="store_true", help="Print the download plan and exit")
    args = parser.parse_args(argv)

    out = Path(args.out)
    pending = [(url, out / name) for name, url in FILES.items() if not (out / name).is_file()]
    print(f"Output directory: {out}")
    print(
        f"{len(FILES)} file(s), {len(FILES) - len(pending)} already present, {len(pending)} to fetch."
    )
    if args.dry_run:
        for url, path in pending:
            print(f"  would fetch {url} -> {path.name}")
        return
    out.mkdir(parents=True, exist_ok=True)
    for url, path in pending:
        print(f"fetching {path.name}", flush=True)
        download(url, path)
        print(f"  wrote {path}")


if __name__ == "__main__":
    main()
