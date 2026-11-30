#!/usr/bin/env python
"""Build the IESOOntarioSource inputs from the IESO downloads and the Canada
Wind Turbine Database (CWTD).

Reads (all local): the monthly GenOutputCapabilityMonth CSVs written by
``scripts/fetch/ieso_on.py`` under input/raw/ieso/, the Canadian Wind Turbine
Database workbook, and ``configs/curation/ca_on_cwtd_projects.csv`` (one row
per plant: its generator ID, a CWTD project prefix, and an optional model).

Writes (under <out>, default input/observations/turbine/CA-ON/):
    ca_on_obs.csv            monthly CF wide frame (UTC bins, coverage-screened)
    ca_on_md.csv             IESOOntarioSource metadata contract
    join_report.md           per-plant capacity check
    ca_on_cwtd_residual.csv  plants with no selection, and the nearest projects

IESO carries no coordinates or turbine specifications. Both come from the
Ontario rows of the CWTD, chosen by the mapping. The capacity-factor
denominator stays each plant's maximum Available Capacity. A plant the mapping
does not name, or whose IESO capacity disagrees with its share of the
selection, stops the metadata write.

    python scripts/process/ieso_on.py
    python scripts/process/ieso_on.py --years 2020 2024
"""

from __future__ import annotations

import argparse
import glob
import sys
from pathlib import Path

import pandas as pd

from pyvwf.cli.common import add_input_path
from pyvwf.datasets.cwtd import FILENAME, load_cwtd
from pyvwf.datasets.ieso_on import (
    build_on_metadata,
    monthly_cf_from_hourly,
    read_goc_month,
    select_cwtd_plants,
    strip_commissioning_prefix,
    wind_fleet_from_hourly,
    wind_hourly_from_goc,
)


def load_hourly(raw_dir: Path, y0: int, y1: int) -> pd.DataFrame:
    paths = sorted(glob.glob(str(raw_dir / "PUB_GenOutputCapabilityMonth_*.csv")))
    kept = []
    for path in paths:
        stamp = Path(path).stem.rsplit("_", 1)[-1]
        if len(stamp) != 6 or not stamp.isdigit():
            continue
        year = int(stamp[:4])
        if y0 <= year <= y1:
            kept.append(path)
    if not kept:
        sys.exit(
            f"no PUB_GenOutputCapabilityMonth_*.csv under {raw_dir} for {y0}-{y1}; "
            "run scripts/fetch/ieso_on.py first."
        )
    pieces = [wind_hourly_from_goc(read_goc_month(p)) for p in kept]
    pieces = [p for p in pieces if len(p)]
    if not pieces:
        sys.exit("no WIND Output/Available Capacity rows found in the GOC files.")
    return pd.concat(pieces, ignore_index=True)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    add_input_path(ap, "--raw", "raw", "ieso")
    add_input_path(ap, "--cwtd", "reference", "cwtd", FILENAME)
    ap.add_argument("--mapping", default="configs/curation/ca_on_cwtd_projects.csv")
    ap.add_argument("--years", type=int, nargs=2, default=[2020, 2024], metavar=("START", "END"))
    add_input_path(ap, "--out", "observations", "turbine", "CA-ON")
    ap.add_argument(
        "--model",
        default="2019COE_Market_Average_2.6MW_121",
        help="Default power-curve key where a plant cannot be matched (a column of power_curves.csv)",
    )
    args = ap.parse_args()
    out = Path(args.out)
    # Drop the previous report and metadata before any exit. A failed run must
    # not leave them looking like this run passed.
    (out / "join_report.md").unlink(missing_ok=True)
    (out / "ca_on_md.csv").unlink(missing_ok=True)

    y0, y1 = args.years
    hourly = load_hourly(Path(args.raw), y0, y1)
    fleet = wind_fleet_from_hourly(hourly)
    obs = strip_commissioning_prefix(monthly_cf_from_hourly(hourly, fleet, y0, y1))

    mapping_path = Path(args.mapping)
    if not mapping_path.is_file():
        sys.exit(f"no CWTD mapping at {mapping_path}")
    mapping = pd.read_csv(mapping_path, dtype=str).dropna(how="all")
    specs, residual = select_cwtd_plants(fleet, load_cwtd(Path(args.cwtd)), mapping)

    out.mkdir(parents=True, exist_ok=True)
    obs.to_csv(out / "ca_on_obs.csv", index=False)
    residual.to_csv(out / "ca_on_cwtd_residual.csv", index=False)

    print(
        f"IESO wind plants: {len(fleet)} | CWTD selections: {len(specs)} "
        f"| residual: {len(residual)}"
    )
    if len(residual):
        print(
            "  -> add a row per plant to configs/curation/ca_on_cwtd_projects.csv "
            f"from {out / 'ca_on_cwtd_residual.csv'} then re-run."
        )

    try:
        md = build_on_metadata(fleet, specs, model=args.model)
    except ValueError as exc:
        print(f"\nmetadata NOT written: {exc}", file=sys.stderr)
        sys.exit(2)

    md.to_csv(out / "ca_on_md.csv", index=False)
    report = specs.copy()
    report["ID"] = report["ID"].astype(str)
    cap_by_id = dict(zip(fleet["ID"].astype(str), fleet["capacity_mw"]))
    height_sources = ", ".join(
        f"{name} {count}" for name, count in md["height_source"].value_counts().items()
    )
    model_sources = ", ".join(
        f"{name} {count}" for name, count in md["model_source"].value_counts().items()
    )
    lines = [
        "# Ontario (IESO) join report",
        "",
        f"- wind plants: {len(fleet)}; metadata rows: {len(md)}",
        f"- capacity (max Available Capacity): {md['capacity'].sum() / 1e6:.2f} GW; "
        f"lon {md['lon'].min():.1f}..{md['lon'].max():.1f}; "
        f"lat {md['lat'].min():.1f}..{md['lat'].max():.1f}",
        "- CF denominator: max Available Capacity per plant over the window.",
        "- coordinates, hub height, rotor and turbine count from the CWTD.",
        f"- height_source: {height_sources}",
        f"- model_source: {model_sources}",
        "",
        "## capacity check",
        "",
        "| ID | IESO MW | prefix | model | CWTD share MW | difference |",
        "|---|---|---|---|---|---|",
    ]
    for row in report.itertuples():
        lines.append(
            f"| {row.ID} | {cap_by_id.get(row.ID, '')} | {row.cwtd_prefix} | "
            f"{row.cwtd_model} | {row.cwtd_mw:.3f} | {row.capacity_diff:.2%} |"
        )
    (out / "join_report.md").write_text("\n".join(lines) + "\n")
    print(f"metadata: {len(md)} plants -> {out / 'ca_on_md.csv'}")
    print(f"observations -> {out / 'ca_on_obs.csv'} | join report -> {out / 'join_report.md'}")


if __name__ == "__main__":
    main()
