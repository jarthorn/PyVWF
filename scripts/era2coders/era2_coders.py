"""Hourly CODERS capacity factors with the Canada seasonal correction.

The wind, the 120 m extrapolation, the power curve, and the best-site
selection are ``uncorrected_cf``. This script loads the 10-cluster seasonal
affine factors and applies them to the 120 m wind before the curve.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import sys
from pathlib import Path
from typing import NamedTuple

import numpy as np
import pandas as pd

from pyvwf.curves import load_power_curves
from pyvwf.provenance import MANIFEST_NAME, build_manifest, write_manifest

# Loaded by path so the command works without making this directory a package.
_SPEC = importlib.util.spec_from_file_location(
    "era2coders_grid_export",
    Path(__file__).resolve().parent / "uncorrected_cf.py",
)
assert _SPEC is not None and _SPEC.loader is not None
grid_export = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(grid_export)

# Cluster ids in factors_season_10.csv follow this order, starting at 1 for
# British Columbia. The Canada region defines the same tuple, on a branch this
# script does not import.
PROVINCES: tuple[str, ...] = (
    "British Columbia",
    "Alberta",
    "Saskatchewan",
    "Manitoba",
    "Ontario",
    "Quebec",
    "New Brunswick",
    "Nova Scotia",
    "Prince Edward Island",
    "Newfoundland and Labrador",
)
CLUSTER_OF = {name: index + 1 for index, name in enumerate(PROVINCES)}
N_CLUSTERS = len(PROVINCES)

DEFAULT_BAND_ROWS = grid_export.DEFAULT_BAND_ROWS
DEFAULT_ERA5_DIR = grid_export.DEFAULT_ERA5_DIR
DEFAULT_GRID = grid_export.DEFAULT_GRID
DEFAULT_OUTPUT_ROOT = grid_export.ROOT / "output" / "era2coders" / "season_10"

NOTE = (
    "Seasonal affine correction for 10 provincial clusters, fit on the existing "
    "fleet and applied to the 120 m wind before the 5.5 MW curve. A corrected "
    "speed below 0 m/s is clamped to 0."
)


class FactorsError(Exception):
    """The factors file or its train manifest is not the seasonal 10-cluster run."""


class Correction(NamedTuple):
    """A checked seasonal factors table and the years recorded beside it."""

    table: dict[tuple[int, str], tuple[float, float]]
    month_season: dict[int, str]
    train_years: list[int]
    test_years: list[int]
    factors_path: Path


def month_season_map(seasons: dict) -> dict[int, str]:
    """Month number to season name, from the train manifest's ``seasons`` block.

    Raises:
        FactorsError: A month is missing, repeated, or outside 1 to 12.
    """
    mapping: dict[int, str] = {}
    for name, months in seasons.items():
        for month in months:
            month = int(month)
            if month < 1 or month > 12 or month in mapping:
                raise FactorsError(f"month {month} is not covered once in seasons")
            mapping[month] = str(name)
    missing = sorted(set(range(1, 13)) - set(mapping))
    if missing:
        raise FactorsError(f"seasons do not cover every month: {missing}")
    return mapping


def require_season_10(frame: pd.DataFrame, season_names: set[str]) -> pd.DataFrame:
    """Require one row per province and season, clusters 1 to 10.

    Raises:
        FactorsError: The file is national, fixed, or otherwise not this variant.
    """
    if "season" not in frame.columns:
        raise FactorsError("factors must have a season column for the seasonal 10-cluster variant")
    missing = {"cluster", "scalar", "offset"} - set(frame.columns)
    if missing:
        raise FactorsError(f"factors are missing columns: {sorted(missing)}")
    clusters = {int(cluster) for cluster in frame["cluster"]}
    if clusters != set(range(1, N_CLUSTERS + 1)):
        raise FactorsError(f"factors must contain clusters 1 to 10, got {sorted(clusters)}")
    seen = {str(season) for season in frame["season"]}
    if seen != season_names:
        raise FactorsError(
            f"factor seasons {sorted(seen)} do not match the train manifest {sorted(season_names)}"
        )
    pairs = frame.assign(cluster=frame["cluster"].astype(int), season=frame["season"].astype(str))
    expected_rows = N_CLUSTERS * len(season_names)
    if pairs.duplicated(["cluster", "season"]).any() or len(pairs) != expected_rows:
        raise FactorsError("factors must have one row for every province and season")
    return pairs


def load_correction(factors_path: Path) -> Correction:
    """Read ``factors_season_10.csv`` and the train manifest beside it.

    The manifest supplies the training years, the test year, and the season
    months. The shape check is what refuses a national or fixed file.

    Raises:
        FactorsError: The manifest or the factors are not this variant.
    """
    path = Path(factors_path)
    manifest_path = path.parent / MANIFEST_NAME
    if not manifest_path.is_file():
        raise FactorsError(f"train manifest not found beside {path.name}: {manifest_path}")
    manifest = json.loads(manifest_path.read_text())
    observations = manifest.get("observations") or {}
    train_years = observations.get("train_years")
    test_years = observations.get("test_years")
    if not train_years or not test_years:
        raise FactorsError(
            f"{manifest_path} has no observations.train_years and observations.test_years"
        )
    seasons = manifest.get("seasons")
    if not isinstance(seasons, dict) or not seasons:
        raise FactorsError(f"{manifest_path} has no seasons")
    month_season = month_season_map(seasons)
    frame = require_season_10(pd.read_csv(path), set(month_season.values()))
    table = {
        (int(row.cluster), str(row.season)): (float(row.scalar), float(row.offset))
        for row in frame.itertuples(index=False)
    }
    return Correction(
        table=table,
        month_season=month_season,
        train_years=[int(year) for year in train_years],
        test_years=[int(year) for year in test_years],
        factors_path=path.resolve(),
    )


def require_provinces(grid: pd.DataFrame) -> None:
    """Refuse a CODERS cell whose province is outside the ten-province order.

    Raises:
        FactorsError: A province name has no cluster id.
    """
    missing = sorted(set(grid["province"].astype(str)) - set(PROVINCES))
    if missing:
        raise FactorsError(f"grid provinces are outside the ten-province order: {missing}")


def correct_speeds(
    sampled: np.ndarray,
    spans: list[tuple[int, int, int, int]],
    *,
    grid: pd.DataFrame,
    correction: Correction,
    timestamps,
) -> tuple[np.ndarray, int]:
    """Apply ``speed * scalar + offset`` and clamp speeds below 0 m/s.

    Each candidate uses its CODERS cell's province. Each hour uses the season
    of that hour in ``timestamps``, which is the series ``output_timestamps``
    builds. A point that two provinces both consider is corrected once per
    province.

    Returns:
        The corrected speeds, and how many values were clamped up to 0 m/s.

    Raises:
        FactorsError: A cell's province is outside the ten-province order.
        ValueError: The speed array and the timestamps have different lengths.
    """
    stamps = pd.DatetimeIndex(timestamps)
    if stamps.tz is not None:
        stamps = stamps.tz_convert("UTC").tz_localize(None)
    if sampled.shape[0] != len(stamps):
        raise ValueError(
            f"sampled hours {sampled.shape[0]} do not match the {len(stamps)} output hours"
        )
    season_of_hour = np.array(
        [correction.month_season[int(month)] for month in stamps.month], dtype=object
    )
    seasons = pd.unique(season_of_hour)
    out = np.array(sampled, dtype=np.float64, copy=True)
    clamped = 0
    for pos, cell_id, start, stop in spans:
        province = str(grid.iloc[int(pos)]["province"])
        try:
            cluster = CLUSTER_OF[province]
        except KeyError as exc:
            raise FactorsError(
                f"grid cell {cell_id} province {province!r} is outside the ten-province order"
            ) from exc
        block = out[:, start:stop]
        for season in seasons:
            scalar, offset = correction.table[(cluster, str(season))]
            hours = season_of_hour == season
            block[hours, :] = block[hours, :] * scalar + offset
        below = block < 0.0
        clamped += int(below.sum())
        block[below] = 0.0
    return out, clamped


def print_year_summary(
    year: int, summary: dict, correction: Correction, speed_limit: float
) -> None:
    """Print the sanity check, including the training years and the test year."""
    train = correction.train_years
    train_text = (
        f"{train[0]} to {train[1]}" if len(train) == 2 else ", ".join(str(y) for y in train)
    )
    test = correction.test_years
    test_text = str(test[0]) if len(test) == 1 else ", ".join(str(y) for y in test)
    print(
        f"Seasonal 10-cluster capacity factor, weather year {year}. "
        f"Training years {train_text}. "
        f"Test year {test_text}."
    )
    print(
        "Annual mean CF: "
        f"min {summary['annual_mean_cf_min']:.4f}, "
        f"median {summary['annual_mean_cf_median']:.4f}, "
        f"max {summary['annual_mean_cf_max']:.4f}"
    )
    ranked = [
        f"{row['grid_cell']} ({row['province']}) {row['annual_mean_cf']:.4f}"
        for row in summary["highest_cells"]
    ]
    print("Highest: " + ", ".join(ranked))
    ranked = [
        f"{row['grid_cell']} ({row['province']}) {row['annual_mean_cf']:.4f}"
        for row in summary["lowest_cells"]
    ]
    print("Lowest: " + ", ".join(ranked))
    print(f"Speeds above {speed_limit:g} m/s: {summary['speeds_above_curve_limit']}")
    print(f"Speeds clamped up to 0 m/s: {summary['speeds_clamped_below_zero']}")
    print(f"NaN speeds: {summary['nan_speeds']}")
    print(f"Candidates excluded for undefined wind: {summary['candidates_excluded_as_nan']}")
    print(f"Largest capacity-factor overshoot before clipping: {summary['max_cf_overshoot']}")


def correction_manifest_extra(
    *,
    year: int,
    era5_dir: Path,
    era5_files: list[str],
    band_rows: int,
    summary: dict,
    details: dict,
    correction: Correction,
    speed_limit: float,
) -> dict:
    """Manifest fields for the seasonal run, on top of the uncorrected fields."""
    extra = grid_export.year_manifest_extra(
        year=year,
        era5_dir=era5_dir,
        era5_files=era5_files,
        band_rows=band_rows,
        summary=summary,
        details=details,
        speed_limit=speed_limit,
    )
    extra["correction_applied"] = True
    extra["training_years"] = list(correction.train_years)
    extra["test_years"] = list(correction.test_years)
    extra["factors_path"] = str(correction.factors_path)
    extra["variant"] = "season_10"
    extra["n_clusters"] = N_CLUSTERS
    extra["time_resolution"] = "season"
    extra["province_cluster_order"] = list(PROVINCES)
    extra["note"] = NOTE
    extra["counts"]["speeds_clamped_below_zero"] = int(summary["speeds_clamped_below_zero"])
    return extra


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """Parse the command line. ``argv`` defaults to the process arguments."""
    parser = argparse.ArgumentParser(
        description=(
            "Hourly wind capacity factors on the CODERS grid, with the Canada "
            "10-cluster seasonal correction applied to the 120 m wind."
        )
    )
    parser.add_argument("--year", type=int, required=True, help="weather year, for example 2024")
    parser.add_argument(
        "--factors",
        type=Path,
        required=True,
        help="factors_season_10.csv from a Canada train directory",
    )
    parser.add_argument(
        "--band-rows",
        type=int,
        default=DEFAULT_BAND_ROWS,
        help="CODERS latitude rows loaded at once (default: %(default)s)",
    )
    parser.add_argument("--era5-dir", type=Path, default=DEFAULT_ERA5_DIR)
    parser.add_argument("--grid", type=Path, default=DEFAULT_GRID)
    parser.add_argument("--output-root", type=Path, default=DEFAULT_OUTPUT_ROOT)
    parser.add_argument(
        "--overwrite",
        action="store_true",
        help="replace an existing output directory for this year",
    )
    return parser.parse_args(argv)


def main(
    year: int,
    factors: Path,
    band_rows: int,
    era5_dir: Path,
    grid_path: Path,
    output_root: Path,
    overwrite: bool,
) -> None:
    """Write one corrected capacity-factor year.

    Args:
        year: Weather year. It names the output file and can differ from the
            factors' test year.
        factors: ``factors_season_10.csv`` beside its train ``run_manifest.json``.
        band_rows: CODERS latitude rows loaded at once.
        era5_dir: Directory of ERA5 ``*.nc`` files.
        grid_path: CODERS grid-cell table.
        output_root: Parent of the ``<year>`` output directory.
        overwrite: Replace an existing output directory for this year.

    Raises:
        FactorsError: The factors are not the seasonal 10-cluster variant, or
            a grid province has no cluster.
        FileExistsError: An output file exists and ``overwrite`` is false.
        grid_export.Era5YearError: The ERA5 year is not one continuous hourly record.
    """
    correction = load_correction(factors)
    paths = grid_export.year_output_paths(output_root, year)
    grid_export.require_output_available(paths, overwrite)
    grid, province = grid_export.load_coders_grid(grid_path)
    require_provinces(grid)
    era5_files = grid_export.require_complete_era5_year(era5_dir, year)
    timestamps = grid_export.output_timestamps(year)

    def adjust_speed(sampled, spans):
        return correct_speeds(
            sampled, spans, grid=grid, correction=correction, timestamps=timestamps
        )

    series, points, details = grid_export.select_cells_by_latitude_band(
        grid,
        year=year,
        band_rows=band_rows,
        era5_dir=era5_dir,
        curves=load_power_curves(),
        adjust_speed=adjust_speed,
    )
    points = points.copy()
    points["cluster"] = [CLUSTER_OF[province[int(cell)]] for cell in points["grid_cell"]]
    summary = grid_export.summarize_year(points, province, details["totals"])
    summary["speeds_clamped_below_zero"] = int(details["totals"]["speeds_clamped_below_zero"])
    speed_limit = float(details["totals"]["curve_speed_limit_ms"])
    print_year_summary(year, summary, correction, speed_limit)
    paths.directory.mkdir(parents=True, exist_ok=True)
    grid_export.write_capacity_factor_csv(paths.capacity_factor, series, grid["grid_cell"])
    points.to_csv(paths.selected_points, index=False)
    extra = correction_manifest_extra(
        year=year,
        era5_dir=era5_dir,
        era5_files=era5_files,
        band_rows=band_rows,
        summary=summary,
        details=details,
        correction=correction,
        speed_limit=speed_limit,
    )
    write_manifest(paths.directory, build_manifest(extra=extra))


def run(argv: list[str] | None = None) -> int:
    """Parse ``argv`` and write one year.

    Returns 1 when the year, the factors, or the outputs refuse.
    """
    args = parse_args(argv)
    try:
        main(
            year=args.year,
            factors=args.factors,
            band_rows=args.band_rows,
            era5_dir=args.era5_dir,
            grid_path=args.grid,
            output_root=args.output_root,
            overwrite=args.overwrite,
        )
    except (grid_export.Era5YearError, FileExistsError, FactorsError) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(run())
