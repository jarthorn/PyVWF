"""Synthetic tests for the seasonal CODERS capacity-factor export.

No ERA5 download. The script is loaded the way the uncorrected tests load theirs.
"""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import numpy as np
import pandas as pd
import pytest
from pyvwf.curves import load_power_curves

SCRIPT = Path(__file__).resolve().parents[1] / "era2_coders.py"

SEASONS = {
    "winter": [12, 1, 2],
    "spring": [3, 4, 5],
    "summer": [6, 7, 8],
    "autumn": [9, 10, 11],
}


@pytest.fixture(scope="module")
def ec():
    spec = importlib.util.spec_from_file_location("era2coders_seasonal", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _factors(**overrides: tuple[float, float]) -> pd.DataFrame:
    rows = []
    for cluster in range(1, 11):
        for season in SEASONS:
            scalar, offset = overrides.get((cluster, season), (1.0, 0.0))
            rows.append({"cluster": cluster, "season": season, "scalar": scalar, "offset": offset})
    return pd.DataFrame(rows)


def _write_train(directory: Path, frame: pd.DataFrame, **manifest_overrides) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / "factors_season_10.csv"
    frame.to_csv(path, index=False)
    observations = {"train_years": [2020, 2023], "test_years": [2024]}
    seasons = SEASONS
    if "train_years" in manifest_overrides:
        observations["train_years"] = manifest_overrides.pop("train_years")
    if "test_years" in manifest_overrides:
        observations["test_years"] = manifest_overrides.pop("test_years")
    if "seasons" in manifest_overrides:
        seasons = manifest_overrides.pop("seasons")
    if manifest_overrides.get("manifest", True):
        payload = {"observations": observations, "seasons": seasons}
        (directory / "run_manifest.json").write_text(json.dumps(payload))
    return path


def test_output_timestamps_are_the_kept_hours(ec):
    stamps = ec.grid_export.output_timestamps(2024)
    assert len(stamps) == 8760
    assert stamps[0] == pd.Timestamp("2024-01-01")
    assert stamps[1416] == pd.Timestamp("2024-03-01")
    assert not ((stamps.month == 2) & (stamps.day == 29)).any()
    full = pd.date_range("2024-01-01", periods=8784, freq="h")
    assert int(ec.grid_export.output_hour_mask(full, 2024).sum()) == 8760
    with pytest.raises(ec.grid_export.Era5YearError, match="8,760"):
        ec.grid_export.output_hour_mask(full[:100], 2024)


def test_january_and_july_use_their_own_seasons(ec):
    stamps = ec.grid_export.output_timestamps(2024)
    grid = pd.DataFrame(
        {
            "grid_cell": [1, 2],
            "province": ["British Columbia", "Newfoundland and Labrador"],
        }
    )
    scalars = {
        (1, "winter"): 2.0,
        (1, "spring"): 7.0,
        (1, "summer"): 4.0,
        (10, "winter"): 5.0,
    }
    correction = ec.Correction(
        table={
            (cluster, season): (scalars.get((cluster, season), 1.0), 0.0)
            for cluster in range(1, 11)
            for season in SEASONS
        },
        month_season=ec.month_season_map(SEASONS),
        train_years=[2020, 2023],
        test_years=[2024],
        factors_path=Path("factors_season_10.csv"),
    )
    sampled = np.full((len(stamps), 2), 10.0)
    spans = [(0, 1, 0, 1), (1, 2, 1, 2)]
    corrected, clamped = ec.correct_speeds(
        sampled, spans, grid=grid, correction=correction, timestamps=stamps
    )
    july = int(np.flatnonzero((stamps.month == 7) & (stamps.day == 1) & (stamps.hour == 0))[0])
    assert corrected[0, 0] == pytest.approx(20.0)
    assert corrected[0, 1] == pytest.approx(50.0)
    assert corrected[july, 0] == pytest.approx(40.0)
    assert corrected[1416, 0] == pytest.approx(70.0)
    assert corrected[0, 0] != pytest.approx(corrected[july, 0])
    assert clamped == 0


def test_a_negative_corrected_speed_is_clamped_and_a_positive_one_is_not(ec):
    grid = pd.DataFrame({"grid_cell": [1], "province": ["Ontario"]})
    stamps = pd.to_datetime(["2024-01-01", "2024-07-01"])
    correction = ec.Correction(
        table={
            (cluster, season): (1.0, -5.0 if season == "winter" else 0.0)
            for cluster in range(1, 11)
            for season in SEASONS
        },
        month_season=ec.month_season_map(SEASONS),
        train_years=[2020, 2023],
        test_years=[2024],
        factors_path=Path("factors_season_10.csv"),
    )
    corrected, clamped = ec.correct_speeds(
        np.array([[3.0], [10.0]]),
        [(0, 1, 0, 1)],
        grid=grid,
        correction=correction,
        timestamps=stamps,
    )
    assert corrected[0, 0] == 0.0
    assert corrected[1, 0] == pytest.approx(10.0)
    assert clamped == 1
    capacity, _stats = ec.grid_export.apply_power_curve(
        np.array([0.0]), ec.grid_export.CURVE_NAME, load_power_curves()
    )
    assert capacity[0] == 0.0

    kept, none_clamped = ec.correct_speeds(
        np.array([[10.0], [10.0]]),
        [(0, 1, 0, 1)],
        grid=grid,
        correction=ec.Correction(
            table={(cluster, season): (1.0, 0.0) for cluster in range(1, 11) for season in SEASONS},
            month_season=correction.month_season,
            train_years=[2020, 2023],
            test_years=[2024],
            factors_path=Path("factors_season_10.csv"),
        ),
        timestamps=stamps,
    )
    assert kept[0, 0] == pytest.approx(10.0)
    assert none_clamped == 0


def test_province_order_and_rejected_variants(ec, tmp_path):
    assert ec.CLUSTER_OF["British Columbia"] == 1
    assert ec.CLUSTER_OF["Newfoundland and Labrador"] == 10
    ontario = pd.DataFrame({"province": ["Ontario"]})
    ec.require_provinces(ontario)
    with pytest.raises(ec.FactorsError, match="ten-province order"):
        ec.require_provinces(pd.DataFrame({"province": ["Yukon"]}))

    valid = _write_train(tmp_path / "valid", _factors())
    loaded = ec.load_correction(valid)
    assert loaded.train_years == [2020, 2023]
    assert loaded.test_years == [2024]

    national = _factors()
    national["cluster"] = 0
    with pytest.raises(ec.FactorsError, match="clusters 1 to 10"):
        ec.load_correction(_write_train(tmp_path / "national", national.drop_duplicates()))

    shifted = _factors()
    shifted.loc[shifted["cluster"] == 10, "cluster"] = 11
    with pytest.raises(ec.FactorsError, match="clusters 1 to 10"):
        ec.load_correction(_write_train(tmp_path / "eleven", shifted))

    fixed = _factors().rename(columns={"season": "fixed"})
    fixed["fixed"] = "1/1"
    with pytest.raises(ec.FactorsError, match="season column"):
        ec.load_correction(_write_train(tmp_path / "fixed", fixed))

    with pytest.raises(ec.FactorsError, match="train manifest not found"):
        ec.load_correction(_write_train(tmp_path / "bare", _factors(), manifest=False))

    with pytest.raises(ec.FactorsError, match="train_years"):
        ec.load_correction(_write_train(tmp_path / "noyears", _factors(), train_years=[]))

    gap = {name: months for name, months in SEASONS.items() if name != "winter"}
    gap["winter"] = [1, 2]
    with pytest.raises(ec.FactorsError, match="do not cover every month"):
        ec.load_correction(_write_train(tmp_path / "gap", _factors(), seasons=gap))


def test_summary_states_the_weather_year_and_the_fit_years(ec, capsys):
    correction = ec.Correction(
        table={},
        month_season={},
        train_years=[2020, 2023],
        test_years=[2024],
        factors_path=Path("factors_season_10.csv"),
    )
    summary = {
        "annual_mean_cf_min": 0.1,
        "annual_mean_cf_median": 0.2,
        "annual_mean_cf_max": 0.3,
        "highest_cells": [{"grid_cell": 1, "province": "Ontario", "annual_mean_cf": 0.3}],
        "lowest_cells": [{"grid_cell": 2, "province": "Quebec", "annual_mean_cf": 0.1}],
        "speeds_above_curve_limit": 0,
        "speeds_clamped_below_zero": 4,
        "nan_speeds": 0,
        "candidates_excluded_as_nan": 0,
        "max_cf_overshoot": 0.0,
    }
    ec.print_year_summary(2024, summary, correction, 40.0)
    text = capsys.readouterr().out
    assert "weather year 2024" in text
    assert "Training years 2020 to 2023" in text
    assert "Test year 2024" in text
    assert "clamped up to 0 m/s: 4" in text


def test_year_and_factors_map_to_main(ec, monkeypatch, tmp_path):
    calls = []

    def record(**kwargs):
        calls.append(kwargs)

    monkeypatch.setattr(ec, "main", record)
    factors = tmp_path / "factors_season_10.csv"
    factors.write_text("cluster,season,scalar,offset\n")
    assert ec.run(["--year", "2024", "--factors", str(factors), "--band-rows", "8"]) == 0
    assert calls == [
        {
            "year": 2024,
            "factors": factors,
            "band_rows": 8,
            "era5_dir": ec.DEFAULT_ERA5_DIR,
            "grid_path": ec.DEFAULT_GRID,
            "output_root": ec.DEFAULT_OUTPUT_ROOT,
            "overwrite": False,
        }
    ]
