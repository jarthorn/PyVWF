#!/usr/bin/env python
"""Build the StatcanCaSource inputs from Statistics Canada and the turbine register.

Reads (local, not committed):

    <input-root>/raw/statcan/25100015-eng.zip
        Table 25-10-0015-01, monthly generation. The member ``25100015.csv``.
    <input-root>/reference/cwtd/Wind_Turbine_Database_en.xlsx
        The Canadian Wind Turbine Database, sheet ``WTD``.
    configs/curation/ca_commissioning_months.csv
        A commissioning month that replaces the register date for that project.

The capacity zip ``25100022-eng.zip`` is fetched beside the generation file
and is not read here. It is the capacity reference, not an observation series.

Writes, under ``<input-root>/observations/country/ca/``:

    ca_md.csv
        One turbine per row, with ``cluster`` and ``commissioning_year``.
    ca_train_<start>_<end>.csv and ca_test_<year>.csv
        Monthly capacity factor per province. The years are the region
        config's, so the files hold the window the run reads.
    join_report.md

A model key that is not a column of ``power_curves.csv`` stops the write. A
country-level run refuses a missing key, and the substituted share has to be
zero. The default curve, where a turbine cannot be matched, is a real column.

    python scripts/process/statcan_ca.py
"""

from __future__ import annotations

import sys
import zipfile
from pathlib import Path

import pandas as pd

from pyvwf.cli.common import add_input_path, make_parser
from pyvwf.config import country_obs_stem
from pyvwf.curves import load_power_curves
from pyvwf.datasets.curve_assignment import assign_curves_from_library
from pyvwf.datasets.cwtd import FILENAME, load_cwtd
from pyvwf.datasets.statcan_ca import (
    LATITUDE_MAX,
    TERRITORIES,
    fleet_from_register,
    load_commissioning_overrides,
    monthly_capacity_factor,
    require_province_clusters,
)
from pyvwf.harness.regions import load_region

_GENERATION_MEMBER = "25100015.csv"
_DEFAULT_MODEL = "2019COE_Market_Average_2.6MW_121"
_FLEET_COLUMNS = [
    "ID",
    "lon",
    "lat",
    "height",
    "capacity",
    "model",
    "type",
    "cluster",
    "commissioning_year",
    "commissioning_month",
    "diameter",
    "n_turbines",
    "true_model",
    "model_source",
]


def read_generation(path: Path) -> pd.DataFrame:
    """The generation table inside ``25100015-eng.zip``."""
    if not path.is_file():
        sys.exit(f"generation file not found at {path}; run scripts/fetch/statcan_ca.py first.")
    with zipfile.ZipFile(path) as archive:
        if _GENERATION_MEMBER not in archive.namelist():
            found = ", ".join(archive.namelist()) or "(empty)"
            sys.exit(f"{path} has no {_GENERATION_MEMBER}; found {found}")
        with archive.open(_GENERATION_MEMBER) as handle:
            # SYMBOL mixes blanks and letters, so the default chunked read warns.
            return pd.read_csv(handle, encoding="utf-8-sig", low_memory=False)


def main(argv: list[str] | None = None) -> None:
    parser = make_parser(__doc__)
    parser.add_argument("--region", type=Path, default=Path("configs/regions/ca.toml"))
    add_input_path(parser, "--generation", "raw", "statcan", "25100015-eng.zip")
    add_input_path(parser, "--cwtd", "reference", "cwtd", FILENAME)
    add_input_path(parser, "--out", "observations", "country", "ca")
    parser.add_argument(
        "--overrides",
        type=Path,
        default=Path("configs/curation/ca_commissioning_months.csv"),
        help="Curated commissioning months. A row replaces the register date.",
    )
    parser.add_argument(
        "--model",
        default=_DEFAULT_MODEL,
        help="Default curve where a turbine cannot be matched (a column of power_curves.csv)",
    )
    args = parser.parse_args(argv)

    spec = load_region(args.region)
    if spec.code != "CA" or len(spec.test_years) != 1:
        sys.exit(f"{args.region} is not the Canada region with one test year.")

    generation = read_generation(Path(args.generation))
    try:
        register = load_cwtd(Path(args.cwtd))
    except FileNotFoundError as exc:
        sys.exit(str(exc))
    try:
        overrides = load_commissioning_overrides(Path(args.overrides))
    except FileNotFoundError as exc:
        sys.exit(str(exc))
    fleet = fleet_from_register(register, overrides)
    fleet = assign_curves_from_library(fleet, fallback_model=args.model)
    curves = load_power_curves()
    missing = sorted(set(fleet["model"].astype(str)) - set(curves.columns))
    if missing:
        sys.exit(
            "curve assignment emitted a model key missing from power_curves.csv: "
            f"{missing}. A country-level run would refuse it."
        )
    fleet = fleet[_FLEET_COLUMNS]

    train_obs = monthly_capacity_factor(generation, fleet, spec.train_years[0], spec.train_years[1])
    test_year = spec.test_years[0]
    test_obs = monthly_capacity_factor(generation, fleet, test_year, test_year)
    require_province_clusters(fleet, train_obs)
    require_province_clusters(fleet, test_obs)

    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    fleet_path = out / "ca_md.csv"
    train_name = f"{country_obs_stem('ca', 'train', spec.train_years)}.csv"
    test_name = f"{country_obs_stem('ca', 'test', test_year)}.csv"
    fleet.to_csv(fleet_path, index=False)
    train_obs.to_csv(out / train_name)
    test_obs.to_csv(out / test_name)
    (out / "join_report.md").write_text(
        _report(register, fleet, train_obs, test_obs, spec.train_years, test_year)
    )
    print(f"fleet: {len(fleet)} turbines -> {fleet_path}")
    print(f"training observations -> {out / train_name}")
    print(f"test observations -> {out / test_name}")


def _report(register, fleet, train_obs, test_obs, train_years, test_year) -> str:
    north = int((pd.to_numeric(register["Latitude"], errors="coerce") > LATITUDE_MAX).sum())
    territories = int(
        register["Province_Territory"].astype(str).str.strip().isin(TERRITORIES).sum()
    )
    default = fleet["model_source"].astype(str).str.startswith("default-uniform")
    default_kw = float(fleet.loc[default, "capacity"].sum())
    total_kw = float(fleet["capacity"].sum())
    default_share = default_kw / total_kw if total_kw else 0.0
    lines = [
        "# Canada (Statistics Canada) province report",
        "",
        "Source: Statistics Canada, Table 25-10-0015-01.",
        "Turbine register: input/reference/cwtd/README.md.",
        "",
        f"- turbines in the register: {len(register)}; written: {len(fleet)}",
        f"- register rows at latitude above {LATITUDE_MAX}: {north}",
        f"- register rows in the territories: {territories}",
        "  A row can be in both. The written fleet is what remains after both rules.",
        f"- training months {train_years[0]}-{train_years[1]}: {len(train_obs)}; "
        f"test months {test_year}: {len(test_obs)}",
        f"- default curve: {int(default.sum())} turbines, {default_share:.1%} of rating. Not a gate.",
        "",
        "The capacity-factor denominator is the sum of in-service turbine ratings",
        "times the hours in the calendar month. A single commissioning year counts",
        "for the whole of that year. A span counts from its later year. A curated",
        "month replaces the register date and counts from that month. A rating",
        "span is the mean of its two ends. Total project capacity is not used.",
        "Observations are calendar months. Simulated capacity factors are UTC",
        "month bins, so the two differ by a few hours at each edge.",
        "",
    ]
    return "\n".join(lines)


if __name__ == "__main__":
    main()
