#!/usr/bin/env python
"""Build the IESOOntarioSource inputs from the IESO downloads + a GWPT coord join.

Reads (all local): the monthly GenOutputCapabilityMonth CSVs written by
``scripts/fetch/ieso_on.py`` under input/raw/ieso/, and the Global Wind Power
Tracker workbook (coordinates; IESO GOC exposes none).

Writes (under <out>, default input/observations/turbine/CA-ON/):
    ca_on_obs.csv           monthly CF wide frame (UTC bins, coverage-screened)
    ca_on_md.csv            IESOOntarioSource metadata contract
    join_report.md          match evidence
    ca_on_coord_residual.csv  plants not auto-matched, with candidates

Coordinate join. IESO carries no lon/lat, so plants are matched to GWPT
operating Canadian farms by normalised name, confirmed by capacity. Anything
not confidently matched is written to ca_on_coord_residual.csv for hand
curation into configs/curation/ca_on_coord_overrides.csv (ID,lon,lat,source_url);
build_on_metadata then fails loudly on any plant still lacking a coordinate.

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
from pyvwf.datasets.gwpt import load_gwpt, projects_with_keys
from pyvwf.datasets.ieso_on import (
    build_on_metadata,
    match_coordinates,
    monthly_cf_from_hourly,
    on_plant_key,
    read_goc_month,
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
    add_input_path(
        ap, "--gwpt", "reference", "gwpt", "Global-Wind-Power-Tracker-February-2026.xlsx"
    )
    ap.add_argument("--overrides", default="configs/curation/ca_on_coord_overrides.csv")
    ap.add_argument(
        "--exclusions",
        default="configs/curation/ca_on_fleet_exclusions.csv",
        help="Plants dropped from the fleet, one row each with its reason",
    )
    ap.add_argument(
        "--specs",
        default="configs/curation/ca_on_turbine_specs.csv",
        help="Optional turbine specs for curve assignment and hub heights",
    )
    ap.add_argument("--years", type=int, nargs=2, default=[2020, 2024], metavar=("START", "END"))
    add_input_path(ap, "--out", "observations", "turbine", "CA-ON")
    ap.add_argument(
        "--height",
        type=float,
        default=100.0,
        help="Uniform hub-height default, m (IESO GOC has no hub height)",
    )
    ap.add_argument(
        "--model",
        default="2019COE_Market_Average_2.6MW_121",
        help="Uniform power-curve key (a column of power_curves.csv)",
    )
    args = ap.parse_args()

    y0, y1 = args.years
    hourly = load_hourly(Path(args.raw), y0, y1)
    fleet = wind_fleet_from_hourly(hourly)
    obs = strip_commissioning_prefix(monthly_cf_from_hourly(hourly, fleet, y0, y1))

    g = projects_with_keys(load_gwpt(Path(args.gwpt)), "Canada", on_plant_key)
    ov_path = Path(args.overrides)
    overrides = (
        pd.read_csv(ov_path) if ov_path.is_file() else pd.DataFrame(columns=["ID", "lon", "lat"])
    )
    # Header-only curated files have no data rows; drop all-NA rows if present.
    overrides = overrides.dropna(how="all")
    coords, residual = match_coordinates(fleet, g, overrides)

    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    obs.to_csv(out / "ca_on_obs.csv", index=False)
    residual.to_csv(out / "ca_on_coord_residual.csv", index=False)

    print(
        f"IESO wind plants: {len(fleet)} | auto/override-matched: {len(coords)} "
        f"| residual (need curation): {len(residual)}"
    )
    if len(residual):
        print(
            f"  -> fill configs/curation/ca_on_coord_overrides.csv "
            f"(ID,lon,lat,source_url) from {out / 'ca_on_coord_residual.csv'} then re-run."
        )

    excl_path = Path(args.exclusions)
    if excl_path.is_file():
        excl = pd.read_csv(excl_path, dtype=str).dropna(how="all")
        exclude = tuple(excl["ID"]) if len(excl) and "ID" in excl.columns else ()
    else:
        exclude = ()

    specs_path = Path(args.specs)
    specs = None
    if specs_path.is_file():
        specs = pd.read_csv(specs_path).dropna(how="all")
        if not len(specs):
            specs = None

    try:
        md = build_on_metadata(
            fleet,
            coords,
            height=args.height,
            model=args.model,
            exclude=exclude,
            specs=specs,
        )
    except ValueError as exc:
        (out / "ca_on_md.csv").unlink(missing_ok=True)
        print(f"\nmetadata NOT written: {exc}", file=sys.stderr)
        sys.exit(2)

    md.to_csv(out / "ca_on_md.csv", index=False)
    lines = [
        "# Ontario (IESO) join report",
        "",
        f"- wind plants: {len(fleet)}; matched to GWPT: {len(coords)}; metadata rows: {len(md)}",
        f"- capacity (max Available Capacity): {md['capacity'].sum() / 1e6:.2f} GW; "
        f"lon {md['lon'].min():.1f}..{md['lon'].max():.1f}; "
        f"lat {md['lat'].min():.1f}..{md['lat'].max():.1f}",
        "- CF denominator: max Available Capacity per plant over the window.",
        "- coords from GWPT (and overrides); height/model defaults unless specs filled.",
        "",
        "## matches",
        "",
        "| ID | cap MW | GWPT match |",
        "|---|---|---|",
    ]
    cap_by_id = dict(zip(fleet["ID"].astype(str), fleet["capacity_mw"]))
    for r in coords.itertuples():
        lines.append(f"| {r.ID} | {cap_by_id.get(r.ID, '')} | {r.gwpt_name} |")
    (out / "join_report.md").write_text("\n".join(lines) + "\n")
    print(f"metadata: {len(md)} plants -> {out / 'ca_on_md.csv'}")
    print(f"observations -> {out / 'ca_on_obs.csv'} | join report -> {out / 'join_report.md'}")


if __name__ == "__main__":
    main()
