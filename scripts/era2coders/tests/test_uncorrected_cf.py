"""Synthetic tests for the uncorrected CODERS capacity-factor export.

No ERA5 download and no reference capacity-factor file. The script is loaded
the way ``tests/test_script_command_lines.py`` loads a driver.
"""

from __future__ import annotations

import importlib.util
import json
import warnings
from pathlib import Path

import numpy as np
import pandas as pd
import pytest
import xarray as xr
from pyvwf.curves import load_power_curves
from pyvwf.wind import interpolate_wind

SCRIPT = Path(__file__).resolve().parents[1] / "uncorrected_cf.py"


@pytest.fixture(scope="module")
def cf():
    spec = importlib.util.spec_from_file_location("era2coders_uncorrected_cf", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _overlap(point: float, point_half: float, cell: float, cell_half: float) -> float:
    left = max(point - point_half, cell - cell_half)
    right = min(point + point_half, cell + cell_half)
    return max(0.0, right - left)


def _wind_field(value, shape) -> np.ndarray:
    array = np.asarray(value, dtype=np.float32)
    if array.ndim == 0:
        return np.full(shape, array, dtype=np.float32)
    if array.shape != shape:
        raise ValueError(f"wind field shape {array.shape} does not match {shape}")
    return array


def write_era5(path: Path, times, lats, lons, u100: float = 8.0, u10: float = 5.0) -> None:
    shape = (len(times), len(lats), len(lons))
    fields = {
        name: (("valid_time", "latitude", "longitude"), values)
        for name, values in (
            ("u100", _wind_field(u100, shape)),
            ("v100", np.zeros(shape, dtype=np.float32)),
            ("u10", _wind_field(u10, shape)),
            ("v10", np.zeros(shape, dtype=np.float32)),
        )
    }
    dataset = xr.Dataset(
        fields,
        coords={
            "valid_time": np.asarray(times),
            "latitude": np.asarray(lats, dtype=float),
            "longitude": np.asarray(lons, dtype=float),
        },
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    dataset.to_netcdf(path)


def write_grid(path: Path) -> None:
    pd.DataFrame(
        {
            "grid_cell": [1, 2, 3],
            "longitude": [-80.0, -79.375, -80.0],
            "latitude": [50.0, 50.0, 49.5],
            "province": ["Ontario", "Quebec", "Ontario"],
        }
    ).to_csv(path, index=False)


def test_longitude_phases(cf):
    """The two CODERS longitude phases overlap 4 and 3 ERA5 columns."""
    lons = np.round(-140.0 + 0.25 * np.arange(353), 5)
    assert lons[0] == -140.0
    assert lons[-1] == -52.0
    half = cf.grid_half_width(lons)
    assert half == pytest.approx(0.125)
    four = lons[cf.candidate_indices(lons, -139.375, half, 0.3125)]
    three = lons[cf.candidate_indices(lons, -138.75, half, 0.3125)]
    assert len(four) == 4
    assert len(three) == 3
    assert -139.75 in four
    assert _overlap(-139.75, half, -139.375, 0.3125) == pytest.approx(0.0625)


def test_overlap_of_0_0625_is_kept_and_0_04_is_not(cf):
    """The 0.05° rule, including the 1e-9° tolerance on either side of it."""
    point_half = 0.125
    cell_half = 0.25
    cases = ((0.0625, True), (0.05 - 5e-10, True), (0.05 - 2e-9, False), (0.04, False))
    for overlap, expect in cases:
        point = cell_half + point_half - overlap
        got = cf.candidate_indices(np.array([point]), 0.0, point_half, cell_half)
        assert (got.size == 1) is expect


def test_the_southern_row_has_fewer_latitude_candidates(cf):
    lats = np.round(60.0 - 0.25 * np.arange(75), 5)
    assert lats[0] == 60.0
    assert lats[-1] == 41.5
    half = cf.grid_half_width(lats)
    assert len(cf.candidate_indices(lats, 59.5, half, 0.25)) == 3
    assert len(cf.candidate_indices(lats, 41.5, half, 0.25)) == 2


def test_a_cell_with_no_overlap_raises_and_a_hit_is_returned(cf):
    with pytest.raises(ValueError, match="no overlapping"):
        cf.candidate_points(
            np.array([50.0]),
            np.array([-80.0]),
            10.0,
            0.0,
            0.125,
            0.125,
            0.25,
            0.3125,
            7,
        )
    lat_index, lon_index = cf.candidate_points(
        np.array([50.0]),
        np.array([-80.0]),
        50.0,
        -80.0,
        0.125,
        0.125,
        0.25,
        0.3125,
        7,
    )
    assert list(lat_index) == [0]
    assert list(lon_index) == [0]


def test_grid_half_width_needs_two_coordinates(cf):
    assert cf.grid_half_width([0.0, 0.25, 0.5]) == pytest.approx(0.125)
    with pytest.raises(ValueError):
        cf.grid_half_width([41.5])


def test_latitude_bands_run_north_to_south(cf):
    bands = cf.latitude_bands([49.5, 50.0, 50.5], 2)
    assert [list(band) for band in bands] == [[50.5, 50.0], [49.5]]
    with pytest.raises(ValueError, match="band_rows"):
        cf.latitude_bands([50.0, 49.5], 0)


def test_band_box_pads_the_cell_edges(cf):
    box = cf.band_bbox([50.0, 49.5], [-80.0, -79.375], 0.25, 0.3125)
    assert box == pytest.approx((-80.5625, -78.8125, 49.0, 50.5))


def _assert_nodes_match(cf, dataset, turbines, nodes):
    got = cf.hub_height_wind(dataset["wnd100m"], dataset["roughness"], cf.HUB_HEIGHT_M)
    expected = interpolate_wind(dataset, turbines)
    for turbine, (lat_i, lon_i) in enumerate(nodes):
        np.testing.assert_allclose(
            got.isel(lat=lat_i, lon=lon_i).values,
            expected.isel(turbine=turbine).values,
            rtol=1e-6,
            atol=1e-6,
            equal_nan=True,
        )


def test_hub_height_matches_interpolate_wind_at_grid_nodes(cf):
    """The on-grid log law matches interpolate_wind at the nodes.

    A single masked node makes the interpolator return NaN at its neighbours
    as well, which is not the log law, so the vanishing-denominator case is a
    uniform field and the clip is one sub-floor value in an otherwise finite field.
    """
    rng = np.random.default_rng(0)
    lats = np.array([50.0, 49.75, 49.5])
    lons = np.array([-80.0, -79.75])
    nodes = ((0, 0), (1, 1), (2, 0))
    turbines = pd.DataFrame(
        {
            "ID": ["a", "b", "c"],
            "lat": [50.0, 49.75, 49.5],
            "lon": [-80.0, -79.75, -80.0],
            "height": cf.HUB_HEIGHT_M,
            "model": "m",
            "capacity": 1.0,
        }
    )
    shape = (6, lats.size, lons.size)
    roughness = rng.uniform(1e-4, 0.5, shape)
    roughness[0, 0, 0] = 1e-8
    finite = xr.Dataset(
        {
            "wnd100m": (("time", "lat", "lon"), rng.uniform(3.0, 15.0, shape)),
            "roughness": (("time", "lat", "lon"), roughness),
        },
        coords={
            "time": pd.date_range("2021-01-01", periods=6, freq="h"),
            "lat": lats,
            "lon": lons,
        },
    )
    _assert_nodes_match(cf, finite, turbines, nodes)

    masked = finite.copy(deep=True)
    masked["roughness"][:] = 100.0
    _assert_nodes_match(cf, masked, turbines, nodes)
    got = cf.hub_height_wind(masked["wnd100m"], masked["roughness"], cf.HUB_HEIGHT_M)
    assert np.isnan(got.values).all()


def test_leap_year_drops_29_february_and_a_common_year_does_not(cf):
    leap = pd.date_range("2024-01-01", "2024-12-31 23:00", freq="h")
    kept = leap[cf.keep_hour_mask(leap)]
    assert len(leap) == 8784
    assert len(kept) == 8760
    assert kept[1416] == pd.Timestamp("2024-03-01")

    common = pd.date_range("2021-01-01", "2021-12-31 23:00", freq="h")
    kept = common[cf.keep_hour_mask(common)]
    assert len(kept) == 8760
    assert kept[1416] == pd.Timestamp("2021-03-01")


def test_a_missing_month_names_the_fetch_command_and_a_complete_year_passes(cf):
    complete = pd.date_range("2021-01-01", "2021-12-31 23:00", freq="h")
    cf.validate_hourly_stamps(complete, 2021)
    missing = complete[complete.month != 6]
    with pytest.raises(cf.Era5YearError, match=r"scripts/fetch/era5_arco\.py") as raised:
        cf.validate_hourly_stamps(missing, 2021)
    message = str(raised.value)
    assert "--years 2021" in message
    assert "https://github.com/jarthorn/PyVWF/tree/region/ca-on" in message

    leap = pd.date_range("2024-01-01", "2024-12-31 23:00", freq="h")
    cf.validate_hourly_stamps(leap, 2024)
    without_leap_day = leap[~((leap.month == 2) & (leap.day == 29))]
    with pytest.raises(cf.Era5YearError):
        cf.validate_hourly_stamps(without_leap_day, 2024)


def test_duplicate_timestamps_fail(cf):
    times = pd.date_range("2021-01-01", "2021-12-31 23:00", freq="h")
    duplicated = pd.DatetimeIndex(list(times) + [times[0]])
    with pytest.raises(cf.Era5YearError, match="duplicate"):
        cf.validate_hourly_stamps(duplicated, 2021)


def test_year_files_read_valid_time_and_skip_other_years(cf, tmp_path):
    write_era5(
        tmp_path / "in_year.nc",
        pd.date_range("2021-06-01", periods=3, freq="h"),
        [50.0, 49.75],
        [-80.0, -79.75],
    )
    write_era5(
        tmp_path / "other.nc",
        pd.date_range("2020-06-01", periods=3, freq="h"),
        [50.0, 49.75],
        [-80.0, -79.75],
    )
    names, stamps = cf.year_files_and_stamps(tmp_path, 2021)
    assert names == ["in_year.nc"]
    assert len(stamps) == 3


def test_selection_keeps_one_series_and_swapping_the_means_swaps_it(cf):
    """An hourly maximum would mix the two series. The annual mean must not."""
    point_a = np.array([0.0, 1.0, 0.0, 1.0])
    point_b = np.array([0.8, 0.0, 0.8, 0.0])
    assert not np.array_equal(np.maximum(point_a, point_b), point_a)
    chosen, index, mean, runner = cf.select_series(
        np.vstack([point_a, point_b]), [50.0, 50.0], [-80.0, -79.0]
    )
    assert index == 0
    assert mean == pytest.approx(0.5)
    assert runner == pytest.approx(0.4)
    np.testing.assert_array_equal(chosen, point_a)

    chosen, index, mean, _runner = cf.select_series(
        np.vstack([point_a * 0.2, point_b]), [50.0, 50.0], [-80.0, -79.0]
    )
    assert index == 1
    assert mean == pytest.approx(0.4)
    np.testing.assert_array_equal(chosen, point_b)


def test_ties_break_north_then_west(cf):
    _chosen, index, mean, runner = cf.select_series(
        np.ones((3, 2)), [49.0, 50.0, 50.0], [-70.0, -79.0, -80.0]
    )
    assert index == 2
    assert mean == 1.0
    assert runner == 1.0


def test_a_nan_speed_excludes_its_point(cf):
    higher = np.array([0.9, np.nan])
    lower = np.array([0.2, 0.2])
    chosen, index, _mean, runner = cf.select_series(
        np.vstack([higher, lower]), [50.0, 40.0], [-80.0, -70.0]
    )
    assert index == 1
    np.testing.assert_array_equal(chosen, lower)
    assert np.isnan(runner)

    # A finite point stays eligible. Both hours of the lower series are finite,
    # and the test above is what shows the NaN point does not win.
    finite, index, mean, _runner = cf.select_series(
        np.vstack([lower, np.array([0.1, 0.1])]), [50.0, 40.0], [-80.0, -70.0]
    )
    assert index == 0
    assert mean == pytest.approx(0.2)
    np.testing.assert_array_equal(finite, lower)


def test_capacity_factor_cutout_nan_and_unknown_curve(cf):
    curves = load_power_curves()
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        out, stats = cf.apply_power_curve(
            np.array([10.0, 40.0, 41.0, np.nan]), cf.CURVE_NAME, curves
        )
        with pytest.raises(ValueError, match="no-such-curve"):
            cf.apply_power_curve(np.array([10.0]), "no-such-curve", curves)
    assert 0.0 < out[0] <= 1.0
    assert out[1] == pytest.approx(0.0)
    assert stats["speeds_above_curve_limit"] == 1
    assert out[2] == 0.0
    assert np.isnan(out[3])
    assert stats["nan_speeds"] == 1
    assert stats["curve_speed_limit_ms"] == 40.0


def test_year_and_band_rows_map_to_main(cf, monkeypatch):
    calls = []

    def record(**kwargs):
        calls.append(kwargs)

    monkeypatch.setattr(cf, "main", record)
    assert cf.run(["--year", "2021", "--band-rows", "8"]) == 0
    assert calls == [
        {
            "year": 2021,
            "band_rows": 8,
            "era5_dir": cf.DEFAULT_ERA5_DIR,
            "grid_path": cf.DEFAULT_GRID,
            "output_root": cf.DEFAULT_OUTPUT_ROOT,
            "overwrite": False,
        }
    ]


def test_end_to_end_on_a_three_cell_grid(cf, tmp_path, capsys):
    """Each cell's windiest overlapping point is the one the file reports.

    The background is 4 m/s. One candidate of each cell is windier for the
    whole year, and a different candidate exceeds it for the first 400 hours,
    so an hourly maximum, or a series taken from the wrong ERA5 point, cannot
    match. The 10 m wind keeps a fixed fraction of the 100 m wind, so the
    roughness is the same at every point and the capacity-factor ranking
    follows the 100 m speed.
    """
    era_dir = tmp_path / "era"
    lats = np.array([50.25, 50.0, 49.75, 49.5, 49.25])
    lons = np.round(-80.5 + 0.25 * np.arange(7), 5)
    times = pd.date_range("2021-01-01", "2021-12-31 23:00", freq="h")
    shear = 0.6
    # (cell, winning lat, winning lon, its constant speed). Each winner overlaps
    # only that cell. The speeds sit on the rising part of the power curve.
    winners = {
        1: (50.25, -80.25, 7.0),
        2: (50.0, -79.0, 8.0),
        3: (49.25, -80.25, 6.0),
    }
    spikes = {
        1: (50.0, -80.0, 10.0),
        2: (50.0, -79.5, 11.0),
        3: (49.5, -80.0, 9.0),
    }
    u100 = np.full((len(times), len(lats), len(lons)), 4.0, dtype=np.float32)

    def _index(lat: float, lon: float) -> tuple[int, int]:
        return int(np.where(lats == lat)[0][0]), int(np.where(lons == lon)[0][0])

    for lat, lon, speed in winners.values():
        lat_i, lon_i = _index(lat, lon)
        u100[:, lat_i, lon_i] = speed
    for lat, lon, speed in spikes.values():
        lat_i, lon_i = _index(lat, lon)
        u100[:400, lat_i, lon_i] = speed
        u100[400:, lat_i, lon_i] = 3.0
    write_era5(era_dir / "era5_2021.nc", times, lats, lons, u100, u100 * shear)
    grid_path = tmp_path / "grid.csv"
    write_grid(grid_path)
    output_root = tmp_path / "out"
    args = [
        "--year",
        "2021",
        "--band-rows",
        "1",
        "--era5-dir",
        str(era_dir),
        "--grid",
        str(grid_path),
        "--output-root",
        str(output_root),
    ]
    assert cf.run(args) == 0
    captured = capsys.readouterr()
    assert "Annual mean CF" in captured.out
    assert "No correction was applied" in captured.out

    out_dir = output_root / "2021"
    cf_path = out_dir / "wind_capacity_factor_2021.csv"
    lines = cf_path.read_text().splitlines()
    assert lines[0] == "h,1,2,3"
    assert len(lines) == 8761
    assert [line.split(",", 1)[0] for line in lines[1:]] == [str(i) for i in range(1, 8761)]
    assert not cf_path.with_name(cf_path.name + ".part").exists()

    frame = pd.read_csv(cf_path)
    values = frame.drop(columns="h").to_numpy(dtype=float)
    assert np.isfinite(values).all()
    assert values.min() >= 0.0
    assert values.max() <= 1.0

    points = pd.read_csv(out_dir / "selected_points.csv")
    assert list(points.columns) == [
        "grid_cell",
        "era5_lat",
        "era5_lon",
        "n_candidates",
        "annual_mean_cf",
        "runner_up_annual_mean_cf",
    ]
    assert len(points) == 3
    # The same shear, passed through the same hub-height and power-curve steps,
    # gives the capacity factor each winning point must produce on its own.
    oracle_speeds = [winners[cell][2] for cell in (1, 2, 3)]
    oracle_u = np.empty((2, 1, 3), dtype=np.float32)
    oracle_u[:] = oracle_speeds
    oracle_dir = tmp_path / "oracle"
    write_era5(
        oracle_dir / "oracle.nc",
        pd.date_range("2021-01-01", periods=2, freq="h"),
        [50.0],
        [0.0, 0.25, 0.5],
        oracle_u,
        oracle_u * shear,
    )
    prepared = cf.prep_era5(
        "CA",
        calc_z0=True,
        bbox=None,
        era5_dir=oracle_dir,
        resample_daily=False,
        roughness="derived",
        years=(2021, 2021),
    )
    hub = cf.hub_height_wind(prepared["wnd100m"], prepared["roughness"], cf.HUB_HEIGHT_M)
    expected_cf, _stats = cf.apply_power_curve(
        np.asarray(hub.isel(time=0, lat=0).values),
        cf.CURVE_NAME,
        load_power_curves(),
    )
    expected_by_cell = {cell: float(expected_cf[i]) for i, cell in enumerate((1, 2, 3))}
    expected_counts = {1: 9, 2: 12, 3: 9}
    for row in points.itertuples(index=False):
        cell = int(row.grid_cell)
        lat, lon, _speed = winners[cell]
        series = frame[str(cell)].to_numpy(dtype=float)
        assert row.era5_lat == pytest.approx(lat)
        assert row.era5_lon == pytest.approx(lon)
        assert int(row.n_candidates) == expected_counts[cell]
        assert np.allclose(series, expected_by_cell[cell], rtol=1e-5, atol=1e-5)
        assert row.annual_mean_cf == pytest.approx(series.mean())
        assert row.runner_up_annual_mean_cf < row.annual_mean_cf

    manifest = json.loads((out_dir / "run_manifest.json").read_text())
    assert manifest["weather_year"] == 2021
    assert manifest["band_rows"] == 1
    assert len(manifest["band_boxes"]) == 2
    assert manifest["hub_height_m"] == 120
    assert manifest["curve_name"] == cf.CURVE_NAME
    assert manifest["overlap_threshold_deg"] == 0.05
    assert manifest["pyvwf_roughness_treatment"] == "derived"
    assert manifest["pyvwf_roughness_fill"]
    assert manifest["correction_applied"] is False
    assert manifest["training_years"] == []
    assert manifest["note"] == cf.NOTE
    assert manifest["era5_files"] == ["era5_2021.nc"]
    for key in (
        "selection_rule",
        "hour_convention",
        "counts",
        "summary",
        "candidate_count_distribution",
        "git_commit",
        "git_dirty",
        "curve_library",
    ):
        assert key in manifest
    summary = manifest["summary"]
    for key in (
        "annual_mean_cf_min",
        "annual_mean_cf_median",
        "annual_mean_cf_max",
        "highest_cells",
        "lowest_cells",
        "speeds_above_curve_limit",
        "nan_speeds",
    ):
        assert key in summary
    assert summary["highest_cells"][0]["grid_cell"] == 2
    assert summary["highest_cells"][0]["province"] == "Quebec"
    assert summary["lowest_cells"][0]["grid_cell"] == 3
    assert sum(manifest["candidate_count_distribution"].values()) == 3
    assert manifest["counts"]["curve_speed_limit_ms"] == 40.0
    assert manifest["counts"]["nan_speeds"] == summary["nan_speeds"]

    first = cf_path.read_bytes()
    assert cf.run(args) == 1
    assert "overwrite" in capsys.readouterr().err
    assert cf_path.read_bytes() == first


def test_an_incomplete_year_exits_before_the_load(cf, tmp_path, monkeypatch, capsys):
    era_dir = tmp_path / "era"
    write_era5(
        era_dir / "jan.nc",
        pd.date_range("2021-01-01", periods=48, freq="h"),
        [50.0, 49.5],
        [-80.0, -79.375],
    )
    grid_path = tmp_path / "grid.csv"
    write_grid(grid_path)

    def boom(*_args, **_kwargs):
        raise AssertionError("prep_era5 ran on an incomplete year")

    monkeypatch.setattr(cf, "prep_era5", boom)
    code = cf.run(
        [
            "--year",
            "2021",
            "--band-rows",
            "1",
            "--era5-dir",
            str(era_dir),
            "--grid",
            str(grid_path),
            "--output-root",
            str(tmp_path / "out"),
        ]
    )
    assert code == 1
    err = capsys.readouterr().err
    assert "scripts/fetch/era5_arco.py" in err
    assert "--years 2021" in err
    assert "region/ca-on" in err
