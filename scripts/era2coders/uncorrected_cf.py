"""Uncorrected hourly capacity factors on the CODERS grid.

One weather year of ERA5 wind, extrapolated to the 120 m hub height and passed
through the NREL 5.5 MW curve. Each CODERS cell reports the overlapping ERA5
point with the highest annual mean. No bias correction and no training years.
"""

from __future__ import annotations

import argparse
import calendar
import sys
from collections import Counter
from collections.abc import Callable
from pathlib import Path
from typing import NamedTuple

import numpy as np
import pandas as pd
import xarray as xr

from pyvwf.curves import load_power_curves
from pyvwf.era5 import prep_era5
from pyvwf.provenance import MANIFEST_NAME, build_manifest, write_manifest
from pyvwf.wind import power_curve_arrays

# The 5.5 MW, 175 m rotor turbine in the README. Its hub height is 120 m.
HUB_HEIGHT_M = 120.0
CURVE_NAME = "2020ATB_NREL_Reference_5.5MW_175"

# An ERA5 point is a candidate when it overlaps the CODERS cell by at least
# this much on each axis. The tolerance keeps an overlap of exactly 0.05°
# from dropping out on floating-point noise.
OVERLAP_MIN_DEG = 0.05
OVERLAP_TOL_DEG = 1e-9

# Padding on a band's cell edges, one ERA5 cell, so a candidate centred on
# the edge is inside the slice.
BAND_PADDING_DEG = 0.25

# The output year always has 365 days. 29 February is dropped after the
# roughness fill, which keeps that day.
HOURS_PER_OUTPUT_YEAR = 8760

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_ERA5_DIR = ROOT / "input" / "era5" / "CA"
DEFAULT_GRID = Path(__file__).resolve().parent / "input" / "grid_cell_info.csv"
DEFAULT_OUTPUT_ROOT = ROOT / "output" / "era2coders" / "uncorrected"

# Measured 2026-12-03 with /usr/bin/time -l: January 2021 (744 hours, all 75
# latitude rows) through prep_era5 peaked at 2164981760 bytes RSS. A year is
# 8760/744 of that, about 24 GB for the full grid. Ten CODERS rows load 23
# ERA5 rows once the cell edges and the 0.25° padding are included, 23/75 of
# the grid, about 7 GB.
DEFAULT_BAND_ROWS = 10

SELECTION_RULE = (
    "highest annual mean capacity factor; ties break to the highest latitude, "
    "then the westernmost point; the chosen point's hourly series is kept unchanged"
)
HOUR_CONVENTION = (
    "row h is the ERA5 value at 00:00 UTC on 1 January of the weather year, "
    "plus (h - 1) hours, with 29 February omitted"
)
NOTE = "No correction was applied and no training years were used."


class Era5YearError(Exception):
    """The ERA5 directory does not hold one continuous year of hourly stamps."""


def _fail(year: int, problem: str) -> None:
    command = (
        "python scripts/fetch/era5_arco.py --code ca --file-tag CA \\\n"
        "    --bbox -140 -52 41.5 60 \\\n"
        f"    --years {year} \\\n"
        "    --chunk-months 1 --workers 2"
    )
    raise Era5YearError(
        f"{problem}\n"
        "Fetch the missing ERA5 year with:\n"
        f"{command}\n"
        "scripts/fetch/era5_arco.py is on the region/ca-on branch at "
        "https://github.com/jarthorn/PyVWF/tree/region/ca-on"
    )


def grid_half_width(values) -> float:
    """Half the median spacing of ``values``, in the same units.

    Candidates are the cells around each coordinate, so the cell size has to
    come from the coordinates in hand rather than from a remembered grid.

    Raises:
        ValueError: Fewer than two distinct coordinates, so the spacing is
            not determined.
    """
    unique = np.unique(np.round(np.asarray(values, dtype=float), 10))
    if unique.size < 2:
        raise ValueError("need at least two coordinates to measure the grid step")
    return float(np.median(np.diff(unique))) / 2.0


def candidate_indices(coords, cell: float, coord_half: float, cell_half: float) -> np.ndarray:
    """Indices of ``coords`` whose cells overlap ``cell`` by at least 0.05°.

    Each interval is the coordinate plus or minus its half-width. Overlap is
    the length of the intersection, compared with a tolerance of 1e-9°.

    Returns:
        Integer indices into ``coords``, in index order.
    """
    coords = np.asarray(coords, dtype=float)
    left = np.maximum(coords - coord_half, cell - cell_half)
    right = np.minimum(coords + coord_half, cell + cell_half)
    overlap = np.maximum(0.0, right - left)
    return np.flatnonzero(overlap + OVERLAP_TOL_DEG >= OVERLAP_MIN_DEG)


def candidate_points(
    era_lats,
    era_lons,
    cell_lat: float,
    cell_lon: float,
    era_lat_half: float,
    era_lon_half: float,
    cell_lat_half: float,
    cell_lon_half: float,
    cell_id: int,
) -> tuple[np.ndarray, np.ndarray]:
    """Latitude and longitude indices of the ERA5 points overlapping one cell.

    Raises:
        ValueError: The cell has no overlapping ERA5 point on one axis.
    """
    lat_index = candidate_indices(era_lats, cell_lat, era_lat_half, cell_lat_half)
    lon_index = candidate_indices(era_lons, cell_lon, era_lon_half, cell_lon_half)
    if lat_index.size == 0 or lon_index.size == 0:
        raise ValueError(f"grid cell {cell_id} has no overlapping ERA5 point")
    return lat_index, lon_index


def latitude_bands(latitudes, band_rows: int) -> list[np.ndarray]:
    """CODERS latitude rows, north to south, in groups of ``band_rows``.

    Raises:
        ValueError: ``band_rows`` is below 1.
    """
    if band_rows < 1:
        raise ValueError(f"band_rows must be at least 1, got {band_rows}")
    rows = np.unique(np.round(np.asarray(latitudes, dtype=float), 10))[::-1]
    return [rows[start : start + band_rows] for start in range(0, rows.size, band_rows)]


def band_bbox(
    lat_rows, longitudes, lat_half: float, lon_half: float
) -> tuple[float, float, float, float]:
    """``(lon_min, lon_max, lat_min, lat_max)`` for one band.

    The box is the band's cell edges, over the whole longitude range, plus
    0.25° so every candidate centre falls inside the ERA5 slice.
    """
    lats = np.asarray(lat_rows, dtype=float)
    lons = np.asarray(longitudes, dtype=float)
    return (
        float(lons.min() - lon_half - BAND_PADDING_DEG),
        float(lons.max() + lon_half + BAND_PADDING_DEG),
        float(lats.min() - lat_half - BAND_PADDING_DEG),
        float(lats.max() + lat_half + BAND_PADDING_DEG),
    )


def keep_hour_mask(times) -> np.ndarray:
    """True for every stamp except 29 February.

    The roughness fill has already seen the leap day. The CODERS year is
    8,760 hours, so the day is removed from the series that is scored and
    written.
    """
    stamps = pd.DatetimeIndex(times)
    if stamps.tz is not None:
        stamps = stamps.tz_convert("UTC").tz_localize(None)
    return ~((stamps.month == 2) & (stamps.day == 29))


def validate_hourly_stamps(times, year: int) -> None:
    """Require one gap-free hourly year, 8,784 hours when ``year`` is a leap year.

    Raises:
        Era5YearError: Hours are missing, duplicated, or not on the hour.
            The message includes the fetch command for ``year``.
    """
    stamps = pd.DatetimeIndex(times)
    if stamps.tz is not None:
        stamps = stamps.tz_convert("UTC").tz_localize(None)
    values = stamps.to_numpy(dtype="datetime64[ns]")
    expected = 8784 if calendar.isleap(year) else 8760
    start = np.datetime64(f"{year}-01-01T00:00:00")
    stop = start + np.timedelta64(expected - 1, "h")
    if values.size != np.unique(values).size:
        _fail(year, f"duplicate timestamps in {year}")
    unique = np.unique(values)
    complete = (
        unique.size == expected
        and unique.size > 0
        and unique[0] == start
        and unique[-1] == stop
        and np.all(np.diff(unique) == np.timedelta64(1, "h"))
    )
    if not complete:
        _fail(
            year,
            f"{year} has {unique.size} distinct hourly stamps; expected {expected} "
            f"from {start} to {stop} with no gaps",
        )


def year_files_and_stamps(era5_dir: Path, year: int) -> tuple[list[str], np.ndarray]:
    """Names of the ``*.nc`` files that contain ``year``, and those hourly stamps.

    Opens the same glob as ``prep_era5`` and reads only the time coordinate,
    so a short year fails before the hourly fields are loaded.

    Returns:
        File names, in name order, and a one-dimensional array of stamps.

    Raises:
        Era5YearError: A file has no time coordinate.
    """
    start = np.datetime64(f"{year}-01-01T00:00:00")
    end = np.datetime64(f"{year + 1}-01-01T00:00:00")
    names: list[str] = []
    chunks: list[np.ndarray] = []
    for path in sorted(Path(era5_dir).glob("*.nc")):
        with xr.open_dataset(path) as dataset:
            if "valid_time" in dataset.coords:
                coord = dataset["valid_time"]
            elif "time" in dataset.coords:
                coord = dataset["time"]
            else:
                _fail(year, f"{path.name} has no time coordinate")
            stamps = pd.to_datetime(np.asarray(coord.values)).to_numpy(dtype="datetime64[ns]")
        in_year = stamps[(stamps >= start) & (stamps < end)]
        if in_year.size:
            names.append(path.name)
            chunks.append(in_year)
    if not chunks:
        return names, np.array([], dtype="datetime64[ns]")
    return names, np.concatenate(chunks)


def hub_height_wind(wnd100m, roughness, height: float):
    """Wind speed at ``height`` from the 100 m wind and the roughness length.

    The floors match ``pyvwf.wind.interpolate_wind``: roughness is clipped at
    1e-6 m, and a log denominator smaller than 1e-12 is masked. Every
    candidate is an ERA5 grid node, so the profile is evaluated on the grid.
    The equality test is what keeps this copy from drifting.

    Returns:
        Wind speed at ``height``, with the dimensions of ``wnd100m``.
    """
    z0 = roughness.clip(min=1e-6)
    denom = np.log(100.0 / z0)
    denom = denom.where(np.abs(denom) > 1e-12)
    return wnd100m * (np.log(float(height) / z0) / denom)


def apply_power_curve(speed, curve_name: str, curves: pd.DataFrame) -> tuple[np.ndarray, dict]:
    """Capacity factor for ``speed``, clipped to [0, 1].

    A speed above the table's last row is 0, beyond cut-out, where the curve
    is already 0. Akima returns NaN there, so the replacement is explicit. A
    NaN speed stays NaN. The lookup checks the column first: a missing name
    would otherwise warn and silently use the table's default curve.

    Returns:
        The clipped capacity factors, and counts of speeds above the table,
        NaN speeds, the table's speed limit, and the largest Akima overshoot
        outside [0, 1] before clipping.

    Raises:
        ValueError: ``curve_name`` is not a column of ``curves``.
    """
    if curve_name not in curves.columns:
        raise ValueError(
            f"power curve {curve_name!r} is not in the loaded table; "
            "refusing to fall back to the default curve"
        )
    limit = float(curves["data$speed"].max())
    _speeds, by_model = power_curve_arrays(curves)
    akima = by_model[curve_name]
    values = np.asarray(speed, dtype=float)
    above = values > limit
    missing = np.isnan(values)
    raw = np.empty(values.shape, dtype=float)
    raw[above] = 0.0
    raw[missing] = np.nan
    compute = ~(above | missing)
    if compute.any():
        raw[compute] = np.asarray(akima(values[compute]), dtype=float)
    computed = raw[compute]
    usable = computed[np.isfinite(computed)] if computed.size else computed
    overshoot = 0.0
    if usable.size:
        overshoot = float(max(0.0, float(usable.max()) - 1.0, -float(usable.min())))
    return np.clip(raw, 0.0, 1.0), {
        "speeds_above_curve_limit": int(above.sum()),
        "nan_speeds": int(missing.sum()),
        "curve_speed_limit_ms": limit,
        "max_cf_overshoot": overshoot,
    }


def select_series(hourly, lats, lons) -> tuple[np.ndarray, int, float, float]:
    """The hourly series of the best candidate, unchanged.

    The best site is the highest annual mean. A candidate with any non-finite
    hour is excluded, so an undefined roughness cannot win on the hours that
    remain. Ties break to the highest latitude, then the westernmost point.

    Args:
        hourly: Capacity factor, shape ``(candidates, hours)``.
        lats: Latitude of each candidate.
        lons: Longitude of each candidate.

    Returns:
        The chosen series, its index, its annual mean, and the runner-up's
        annual mean (NaN when there is no runner-up).

    Raises:
        ValueError: Every candidate was excluded.
    """
    hourly = np.asarray(hourly, dtype=float)
    lats = np.asarray(lats, dtype=float)
    lons = np.asarray(lons, dtype=float)
    invalid = ~np.isfinite(hourly).all(axis=1)
    means = np.where(invalid, np.nan, hourly.mean(axis=1))
    valid = np.isfinite(means)
    if not valid.any():
        raise ValueError("every candidate was excluded because its wind speed is undefined")
    index = np.flatnonzero(valid)
    # lexsort: the last key is primary. Westernmost is the smallest longitude.
    order = np.lexsort((lons[index], -lats[index], -means[index]))
    best = int(index[order[0]])
    runner = float(means[index[order[1]]]) if order.size > 1 else float("nan")
    return hourly[best], best, float(means[best]), runner


def _ranked_cells(points: pd.DataFrame, province: dict[int, str], *, ascending: bool) -> list[dict]:
    ordered = points.sort_values(["annual_mean_cf", "grid_cell"], ascending=[ascending, True])
    rows = []
    for row in ordered.head(5).itertuples(index=False):
        cell = int(row.grid_cell)
        rows.append(
            {
                "grid_cell": cell,
                "province": province[cell],
                "annual_mean_cf": float(row.annual_mean_cf),
            }
        )
    return rows


def _format_cells(rows: list[dict]) -> str:
    return ", ".join(
        f"{row['grid_cell']} ({row['province']}) {row['annual_mean_cf']:.4f}" for row in rows
    )


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """Parse the command line. ``argv`` defaults to the process arguments."""
    parser = argparse.ArgumentParser(
        description=(
            "Uncorrected hourly wind capacity factors on the CODERS grid for one ERA5 weather year."
        )
    )
    parser.add_argument("--year", type=int, required=True, help="weather year, for example 2021")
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


class YearPaths(NamedTuple):
    """The directory and files written for one weather year."""

    directory: Path
    capacity_factor: Path
    selected_points: Path
    manifest: Path


def year_output_paths(output_root: Path, year: int) -> YearPaths:
    """Paths under ``output_root/<year>/`` for the capacity-factor year."""
    directory = Path(output_root) / str(year)
    return YearPaths(
        directory,
        directory / f"wind_capacity_factor_{year}.csv",
        directory / "selected_points.csv",
        directory / MANIFEST_NAME,
    )


def require_output_available(paths: YearPaths, overwrite: bool) -> None:
    """Refuse to replace a finished year unless ``overwrite`` is set.

    Raises:
        FileExistsError: A capacity-factor file, the selected-point table, or
            the manifest is already present.
    """
    existing = [
        path
        for path in (paths.capacity_factor, paths.selected_points, paths.manifest)
        if path.exists()
    ]
    if existing and not overwrite:
        listed = ", ".join(str(path) for path in existing)
        raise FileExistsError(f"refusing to overwrite {listed}; pass --overwrite to replace them")


def load_coders_grid(grid_path: Path) -> tuple[pd.DataFrame, dict[int, str]]:
    """CODERS cells in id order, and each cell's province.

    Raises:
        ValueError: A required column is missing, an id repeats, or the table
            has no cells.
    """
    grid = pd.read_csv(grid_path)
    required = ("grid_cell", "longitude", "latitude", "province")
    missing = [name for name in required if name not in grid.columns]
    if missing:
        raise ValueError(f"grid file is missing columns: {', '.join(missing)}")
    grid["grid_cell"] = grid["grid_cell"].astype(int)
    grid["longitude"] = grid["longitude"].astype(float)
    grid["latitude"] = grid["latitude"].astype(float)
    if grid["grid_cell"].duplicated().any():
        raise ValueError("grid_cell ids are not unique")
    if grid.empty:
        raise ValueError("grid has no cells")
    grid = grid.sort_values("grid_cell").reset_index(drop=True)
    province = dict(zip(grid["grid_cell"].tolist(), grid["province"].astype(str), strict=True))
    return grid, province


def require_complete_era5_year(era5_dir: Path, year: int) -> list[str]:
    """File names that hold ``year``, after checking the hourly stamps.

    The check reads only the time coordinate, so a short year fails before
    the hourly fields load.

    Raises:
        Era5YearError: The year is missing, duplicated, or gapped.
    """
    file_names, stamps = year_files_and_stamps(era5_dir, year)
    validate_hourly_stamps(stamps, year)
    return file_names


def output_timestamps(year: int) -> pd.DatetimeIndex:
    """The 8,760 hours written for ``year``.

    The series starts at 00:00 on 1 January and steps one hour, with 29
    February removed. ``output_hour_mask`` accepts a loaded year only when
    its kept hours equal this series, so a correction and the written rows
    share one clock.
    """
    n_hours = 8784 if calendar.isleap(year) else 8760
    stamps = pd.date_range(pd.Timestamp(year=year, month=1, day=1), periods=n_hours, freq="h")
    return pd.DatetimeIndex(stamps[keep_hour_mask(stamps)])


def output_hour_mask(times: pd.DatetimeIndex, year: int) -> np.ndarray:
    """Hours kept in the CODERS year: every stamp except 29 February.

    Raises:
        Era5YearError: The kept hours are not the series from
            ``output_timestamps`` (8,760 hours, 1 January, row 1417 on 1 March).
    """
    mask = keep_hour_mask(times)
    kept = pd.DatetimeIndex(times)[mask]
    if kept.tz is not None:
        kept = kept.tz_convert("UTC").tz_localize(None)
    if not kept.equals(output_timestamps(year)):
        _fail(
            year,
            f"kept hours for {year} are not 8,760 starting at 1 January "
            f"with row 1417 at 1 March (count {len(kept)})",
        )
    return np.asarray(mask)


def hub_speed_on_output_hours(dataset, year: int):
    """120 m wind on the 8,760 output hours.

    The arrays are copied out so the loaded ERA5 fields can be released
    before the power curve allocates the next band.

    Returns:
        Speed of shape ``(hours, lat, lon)``, the latitude and longitude
        coordinates, the roughness treatment, and the roughness fill.

    Raises:
        ValueError: The loaded roughness was not derived from the shear.
        Era5YearError: Dropping 29 February does not leave the CODERS year.
    """
    seen = dataset.attrs["pyvwf_roughness_treatment"]
    if seen != "derived":
        raise ValueError(f"expected derived roughness, prep_era5 applied {seen!r}")
    fill = dataset.attrs["pyvwf_roughness_fill"]
    hub = hub_height_wind(dataset["wnd100m"], dataset["roughness"], HUB_HEIGHT_M)
    speed_all = np.array(hub.values, dtype=np.float64, copy=True)
    era_lats = np.array(dataset["lat"].values, dtype=float, copy=True)
    era_lons = np.array(dataset["lon"].values, dtype=float, copy=True)
    times = pd.DatetimeIndex(dataset["time"].values)
    dataset.close()
    del dataset, hub
    kept = speed_all[output_hour_mask(times, year)]
    del speed_all
    return kept, era_lats, era_lons, seen, fill


def candidate_index_spans(
    grid: pd.DataFrame,
    positions: np.ndarray,
    era_lats: np.ndarray,
    era_lons: np.ndarray,
    era_lat_half: float,
    era_lon_half: float,
    cell_lat_half: float,
    cell_lon_half: float,
) -> tuple[list[int], list[int], list[tuple[int, int, int, int]]]:
    """Flat ERA5 indices of every candidate, and each cell's slice of that list.

    Each span is ``(grid row, cell id, start, stop)`` into the flat indices.
    """
    lat_is: list[int] = []
    lon_is: list[int] = []
    spans: list[tuple[int, int, int, int]] = []
    for pos in positions:
        row = grid.iloc[int(pos)]
        cell_id = int(row["grid_cell"])
        lat_index, lon_index = candidate_points(
            era_lats,
            era_lons,
            float(row["latitude"]),
            float(row["longitude"]),
            era_lat_half,
            era_lon_half,
            cell_lat_half,
            cell_lon_half,
            cell_id,
        )
        start = len(lat_is)
        for lat_i in lat_index:
            lat_is.extend([int(lat_i)] * lon_index.size)
            lon_is.extend(int(lon_i) for lon_i in lon_index)
        spans.append((int(pos), cell_id, start, len(lat_is)))
    return lat_is, lon_is, spans


def assign_chosen_series(
    capacity: np.ndarray,
    spans: list[tuple[int, int, int, int]],
    lat_is: list[int],
    lon_is: list[int],
    era_lats: np.ndarray,
    era_lons: np.ndarray,
    series: np.ndarray,
    records: list[dict | None],
) -> tuple[int, list[int]]:
    """Store each cell's chosen hourly series.

    Returns:
        How many candidates were excluded for a non-finite hour, and the
        candidate count of each cell in ``spans``.

    Raises:
        ValueError: A cell's every candidate was excluded.
    """
    excluded = 0
    counts: list[int] = []
    for pos, cell_id, start, stop in spans:
        block = capacity[:, start:stop].T
        invalid = ~np.isfinite(block).all(axis=1)
        excluded += int(invalid.sum())
        cand_lats = era_lats[np.asarray(lat_is[start:stop], dtype=int)]
        cand_lons = era_lons[np.asarray(lon_is[start:stop], dtype=int)]
        try:
            chosen, best, mean, runner = select_series(block, cand_lats, cand_lons)
        except ValueError as exc:
            raise ValueError(f"grid cell {cell_id}: {exc}") from exc
        series[:, pos] = chosen
        n_candidates = stop - start
        counts.append(n_candidates)
        records[pos] = {
            "grid_cell": cell_id,
            "era5_lat": float(cand_lats[best]),
            "era5_lon": float(cand_lons[best]),
            "n_candidates": n_candidates,
            "annual_mean_cf": mean,
            "runner_up_annual_mean_cf": runner,
        }
    return excluded, counts


def fill_latitude_band(
    band: np.ndarray,
    *,
    grid: pd.DataFrame,
    rounded_lat: np.ndarray,
    year: int,
    era5_dir: Path,
    curves: pd.DataFrame,
    cell_lat_half: float,
    cell_lon_half: float,
    series: np.ndarray,
    records: list[dict | None],
    adjust_speed: Callable | None = None,
) -> dict:
    """Load one latitude band and keep each of its cells' chosen series.

    Args:
        adjust_speed: Optional correction applied to the sampled 120 m wind
            before the power curve. It receives speeds of shape
            ``(hours, candidates)`` and the cell spans, and returns the
            corrected speeds plus how many values were clamped up to 0 m/s.
            The uncorrected run leaves it unset.
    """
    box = band_bbox(band, grid["longitude"], cell_lat_half, cell_lon_half)
    print(f"band latitudes {band[0]} to {band[-1]}")
    dataset = prep_era5(
        "CA",
        calc_z0=True,
        bbox=box,
        era5_dir=era5_dir,
        resample_daily=False,
        roughness="derived",
        years=(year, year),
    )
    speed, era_lats, era_lons, treatment, fill = hub_speed_on_output_hours(dataset, year)
    lat_is, lon_is, spans = candidate_index_spans(
        grid,
        np.flatnonzero(np.isin(rounded_lat, band)),
        era_lats,
        era_lons,
        grid_half_width(era_lats),
        grid_half_width(era_lons),
        cell_lat_half,
        cell_lon_half,
    )
    sampled = speed[:, np.asarray(lat_is, dtype=int), np.asarray(lon_is, dtype=int)]
    clamped = 0
    if adjust_speed is not None:
        sampled, clamped = adjust_speed(sampled, spans)
    capacity, stats = apply_power_curve(sampled, CURVE_NAME, curves)
    excluded, counts = assign_chosen_series(
        capacity, spans, lat_is, lon_is, era_lats, era_lons, series, records
    )
    return {
        "box": {"lon_min": box[0], "lon_max": box[1], "lat_min": box[2], "lat_max": box[3]},
        "treatment": treatment,
        "fill": fill,
        "stats": stats,
        "candidates_excluded_as_nan": excluded,
        "candidate_counts": counts,
        "speeds_clamped_below_zero": int(clamped),
    }


def select_cells_by_latitude_band(
    grid: pd.DataFrame,
    *,
    year: int,
    band_rows: int,
    era5_dir: Path,
    curves: pd.DataFrame,
    adjust_speed: Callable | None = None,
) -> tuple[np.ndarray, pd.DataFrame, dict]:
    """Hourly series and the chosen ERA5 point for every CODERS cell.

    Cells are loaded in latitude bands so a year of the full grid is not
    resident at once.

    Args:
        adjust_speed: Passed to each band. See ``fill_latitude_band``. The
            uncorrected run leaves it unset, and then the totals omit the
            clamp count so an uncorrected manifest stays as it was.

    Returns:
        The capacity-factor array ``(hours, cells)``, the selected-point
        table, and the band boxes, roughness attributes, counts, and
        candidate-count distribution for the manifest.

    Raises:
        ValueError: A cell was left without a finite series.
    """
    cell_lat_half = grid_half_width(grid["latitude"])
    cell_lon_half = grid_half_width(grid["longitude"])
    rounded_lat = np.round(grid["latitude"].to_numpy(dtype=float), 10)
    series = np.empty((HOURS_PER_OUTPUT_YEAR, len(grid)), dtype=np.float64)
    records: list[dict | None] = [None] * len(grid)
    totals = {
        "speeds_above_curve_limit": 0,
        "nan_speeds": 0,
        "candidates_excluded_as_nan": 0,
        "max_cf_overshoot": 0.0,
        "curve_speed_limit_ms": None,
    }
    if adjust_speed is not None:
        totals["speeds_clamped_below_zero"] = 0
    candidate_counts: list[int] = []
    boxes: list[dict[str, float]] = []
    treatment = None
    fill = None
    for band in latitude_bands(grid["latitude"], band_rows):
        result = fill_latitude_band(
            band,
            grid=grid,
            rounded_lat=rounded_lat,
            year=year,
            era5_dir=era5_dir,
            curves=curves,
            cell_lat_half=cell_lat_half,
            cell_lon_half=cell_lon_half,
            series=series,
            records=records,
            adjust_speed=adjust_speed,
        )
        boxes.append(result["box"])
        stats = result["stats"]
        totals["speeds_above_curve_limit"] += stats["speeds_above_curve_limit"]
        totals["nan_speeds"] += stats["nan_speeds"]
        totals["max_cf_overshoot"] = max(totals["max_cf_overshoot"], stats["max_cf_overshoot"])
        totals["curve_speed_limit_ms"] = stats["curve_speed_limit_ms"]
        totals["candidates_excluded_as_nan"] += result["candidates_excluded_as_nan"]
        if adjust_speed is not None:
            totals["speeds_clamped_below_zero"] += result["speeds_clamped_below_zero"]
        candidate_counts.extend(result["candidate_counts"])
        treatment = result["treatment"]
        fill = result["fill"]
    if any(row is None for row in records) or not np.isfinite(series).all():
        raise ValueError("a grid cell has an undefined capacity factor after selection")
    points = pd.DataFrame(
        records,
        columns=[
            "grid_cell",
            "era5_lat",
            "era5_lon",
            "n_candidates",
            "annual_mean_cf",
            "runner_up_annual_mean_cf",
        ],
    )
    distribution = {
        str(key): int(value) for key, value in sorted(Counter(candidate_counts).items())
    }
    return (
        series,
        points,
        {
            "totals": totals,
            "boxes": boxes,
            "treatment": treatment,
            "fill": fill,
            "distribution": distribution,
        },
    )


def summarize_year(points: pd.DataFrame, province: dict[int, str], totals: dict) -> dict:
    """Minimum, median, and maximum annual means, and the extreme cells."""
    means = points["annual_mean_cf"].to_numpy(dtype=float)
    return {
        "annual_mean_cf_min": float(means.min()),
        "annual_mean_cf_median": float(np.median(means)),
        "annual_mean_cf_max": float(means.max()),
        "highest_cells": _ranked_cells(points, province, ascending=False),
        "lowest_cells": _ranked_cells(points, province, ascending=True),
        "speeds_above_curve_limit": int(totals["speeds_above_curve_limit"]),
        "nan_speeds": int(totals["nan_speeds"]),
        "candidates_excluded_as_nan": int(totals["candidates_excluded_as_nan"]),
        "max_cf_overshoot": float(totals["max_cf_overshoot"]),
    }


def print_year_summary(year: int, summary: dict, speed_limit: float) -> None:
    """Print the sanity check recorded in the manifest."""
    print(f"Uncorrected capacity factor, weather year {year}. {NOTE}")
    print(
        "Annual mean CF: "
        f"min {summary['annual_mean_cf_min']:.4f}, "
        f"median {summary['annual_mean_cf_median']:.4f}, "
        f"max {summary['annual_mean_cf_max']:.4f}"
    )
    print("Highest: " + _format_cells(summary["highest_cells"]))
    print("Lowest: " + _format_cells(summary["lowest_cells"]))
    print(f"Speeds above {speed_limit:g} m/s: {summary['speeds_above_curve_limit']}")
    print(f"NaN speeds: {summary['nan_speeds']}")
    print(f"Candidates excluded for undefined wind: {summary['candidates_excluded_as_nan']}")
    print(f"Largest capacity-factor overshoot before clipping: {summary['max_cf_overshoot']}")


def write_capacity_factor_csv(path: Path, series: np.ndarray, cell_ids) -> None:
    """Write the CODERS year via a ``.part`` file, then rename it.

    A reader that sees the ``.part`` file knows the year was not finished.
    """
    frame = pd.DataFrame(series, columns=[int(cell) for cell in cell_ids])
    frame.insert(0, "h", np.arange(1, HOURS_PER_OUTPUT_YEAR + 1))
    part = path.with_name(path.name + ".part")
    frame.to_csv(part, index=False)
    part.replace(path)


def year_manifest_extra(
    *,
    year: int,
    era5_dir: Path,
    era5_files: list[str],
    band_rows: int,
    summary: dict,
    details: dict,
    speed_limit: float,
) -> dict:
    """Manifest fields that describe this uncorrected year."""
    return {
        "weather_year": int(year),
        "era5_dir": str(Path(era5_dir).resolve()),
        "era5_files": era5_files,
        "band_rows": int(band_rows),
        "band_boxes": details["boxes"],
        "hub_height_m": HUB_HEIGHT_M,
        "curve_name": CURVE_NAME,
        "overlap_threshold_deg": OVERLAP_MIN_DEG,
        "overlap_tolerance_deg": OVERLAP_TOL_DEG,
        "selection_rule": SELECTION_RULE,
        "hour_convention": HOUR_CONVENTION,
        "pyvwf_roughness_treatment": details["treatment"],
        "pyvwf_roughness_fill": details["fill"],
        "counts": {
            "speeds_above_curve_limit": summary["speeds_above_curve_limit"],
            "nan_speeds": summary["nan_speeds"],
            "candidates_excluded_as_nan": summary["candidates_excluded_as_nan"],
            "max_cf_overshoot": summary["max_cf_overshoot"],
            "curve_speed_limit_ms": speed_limit,
        },
        "candidate_count_distribution": details["distribution"],
        "correction_applied": False,
        "training_years": [],
        "note": NOTE,
        "summary": summary,
    }


def write_year_outputs(
    paths: YearPaths,
    *,
    year: int,
    era5_dir: Path,
    era5_files: list[str],
    band_rows: int,
    grid: pd.DataFrame,
    series: np.ndarray,
    points: pd.DataFrame,
    summary: dict,
    details: dict,
) -> None:
    """Write the capacity-factor year, the chosen points, and the manifest."""
    paths.directory.mkdir(parents=True, exist_ok=True)
    write_capacity_factor_csv(paths.capacity_factor, series, grid["grid_cell"])
    points.to_csv(paths.selected_points, index=False)
    speed_limit = float(details["totals"]["curve_speed_limit_ms"])
    extra = year_manifest_extra(
        year=year,
        era5_dir=era5_dir,
        era5_files=era5_files,
        band_rows=band_rows,
        summary=summary,
        details=details,
        speed_limit=speed_limit,
    )
    write_manifest(paths.directory, build_manifest(extra=extra))


def main(
    year: int,
    band_rows: int,
    era5_dir: Path,
    grid_path: Path,
    output_root: Path,
    overwrite: bool,
) -> None:
    """Write the uncorrected capacity-factor year for ``year``.

    Args:
        year: Weather year. It names the output file. No training years are used.
        band_rows: CODERS latitude rows loaded at once.
        era5_dir: Directory of ERA5 ``*.nc`` files.
        grid_path: CODERS grid-cell table.
        output_root: Parent of the ``<year>`` output directory.
        overwrite: Replace an existing output directory for this year.

    Raises:
        FileExistsError: An output file exists and ``overwrite`` is false.
        Era5YearError: The ERA5 year is not one continuous hourly record.
        ValueError: The grid or the curve library cannot support the run.
    """
    paths = year_output_paths(output_root, year)
    require_output_available(paths, overwrite)
    grid, province = load_coders_grid(grid_path)
    era5_files = require_complete_era5_year(era5_dir, year)
    series, points, details = select_cells_by_latitude_band(
        grid,
        year=year,
        band_rows=band_rows,
        era5_dir=era5_dir,
        curves=load_power_curves(),
    )
    summary = summarize_year(points, province, details["totals"])
    print_year_summary(year, summary, float(details["totals"]["curve_speed_limit_ms"]))
    write_year_outputs(
        paths,
        year=year,
        era5_dir=era5_dir,
        era5_files=era5_files,
        band_rows=band_rows,
        grid=grid,
        series=series,
        points=points,
        summary=summary,
        details=details,
    )


def run(argv: list[str] | None = None) -> int:
    """Parse ``argv`` and write one year. Returns 1 when the year or the outputs refuse."""
    args = parse_args(argv)
    try:
        main(
            year=args.year,
            band_rows=args.band_rows,
            era5_dir=args.era5_dir,
            grid_path=args.grid,
            output_root=args.output_root,
            overwrite=args.overwrite,
        )
    except (Era5YearError, FileExistsError) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(run())
