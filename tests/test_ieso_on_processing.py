"""Ontario (IESO) processing: civil-time UTC binning, CF, masks, adapter.

All fixtures are synthetic; real IESO acquisition is user-executed. The
timestamps are Eastern civil time (``America/Toronto``, with daylight saving)
on purpose: how the clock changes are read is part of the contract under test.
"""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from pyvwf.config import PyVWFPaths
from pyvwf.datasets.ieso_on import (
    HOUR_COLS,
    build_on_metadata,
    local_to_utc,
    match_coordinates,
    monthly_cf_from_hourly,
    read_goc_month,
    strip_commissioning_prefix,
    wind_fleet_from_hourly,
    wind_hourly_from_goc,
)
from pyvwf.sources.ieso_on import IESOOntarioSource


def goc_day(generator: str, date: str, *, output: float, available: float) -> pd.DataFrame:
    """One delivery day of Output and Available Capacity for a wind plant."""
    hours = {f"Hour {n}": output for n in range(1, 25)}
    avail = {f"Hour {n}": available for n in range(1, 25)}
    base = {
        "Delivery Date": date,
        "Generator": generator,
        "Fuel Type": "WIND",
    }
    out_row = {**base, "Measurement": "Output", **hours}
    av_row = {**base, "Measurement": "Available Capacity", **avail}
    return pd.DataFrame([out_row, av_row])


def hourly_span(
    plant: str,
    start: str,
    end: str,
    *,
    output: float,
    available: float,
) -> pd.DataFrame:
    """Hourly rows on [start, end) in naive Eastern civil time."""
    times = pd.date_range(start, end, freq="h", inclusive="left")
    return pd.DataFrame(
        {
            "ID": plant,
            "timestamp": times,
            "output_mw": float(output),
            "available_mw": float(available),
        }
    )


def test_read_goc_month_ignores_trailing_comma(tmp_path):
    """IESO rows end with a trailing comma; without index_col=False the date
    becomes the index and Fuel Type shifts onto Measurement values."""
    path = tmp_path / "month.csv"
    path.write_text(
        "\\\\title,\n\\\\created,\n\\\\for,\n"
        "Delivery Date,Generator,Fuel Type,Measurement,"
        + ",".join(f"Hour {n}" for n in range(1, 25))
        + "\n"
        "2024-06-01,ADELAIDE,WIND,Output,"
        + ",".join(["30"] * 24)
        + ",\n"
        "2024-06-01,ADELAIDE,WIND,Available Capacity,"
        + ",".join(["60"] * 24)
        + ",\n"
    )
    month = read_goc_month(path)
    assert list(month.columns[:4]) == ["Delivery Date", "Generator", "Fuel Type", "Measurement"]
    assert month["Fuel Type"].tolist() == ["WIND", "WIND"]
    assert month["Measurement"].tolist() == ["Output", "Available Capacity"]


def test_wind_hourly_melt_joins_output_and_available():
    month = goc_day("ADELAIDE", "2024-06-15", output=30.0, available=60.0)
    hh = wind_hourly_from_goc(month)
    assert len(hh) == 24
    assert (hh["ID"] == "ADELAIDE").all()
    assert (hh["output_mw"] == 30.0).all()
    assert (hh["available_mw"] == 60.0).all()
    assert hh["timestamp"].min() == pd.Timestamp("2024-06-15 00:00")
    assert hh["timestamp"].max() == pd.Timestamp("2024-06-15 23:00")


def test_blank_hour_cells_give_numeric_capacity(tmp_path):
    """IESO leaves unmeasured cells as a single space, which pandas does not
    read as missing, so the hour columns load as strings. Melting those raw
    strings made capacity the lexicographic max ("99" over "100") and crashed
    the capacity check in match_coordinates."""
    path = tmp_path / "month.csv"
    output = ["30"] * 24
    output[2] = " "
    available = ["99"] * 24
    available[1] = "100"
    path.write_text(
        "\\\\title,\n\\\\created,\n\\\\for,\n"
        "Delivery Date,Generator,Fuel Type,Measurement," + ",".join(HOUR_COLS) + "\n"
        "2024-06-01,ADELAIDE,WIND,Output," + ",".join(output) + ",\n"
        "2024-06-01,ADELAIDE,WIND,Available Capacity," + ",".join(available) + ",\n"
    )
    hh = wind_hourly_from_goc(read_goc_month(path))
    assert len(hh) == 23
    fleet = wind_fleet_from_hourly(hh)
    assert fleet.iloc[0]["capacity_mw"] == 100.0

    gwpt = pd.DataFrame(
        {
            "norm": ["ADELAIDE"],
            "cap": [100.0],
            "Latitude": [43.0],
            "Longitude": [-81.0],
            "Project Name": ["Adelaide Wind"],
        }
    )
    coords, residual = match_coordinates(fleet, gwpt, pd.DataFrame(columns=["ID", "lon", "lat"]))
    assert coords["ID"].tolist() == ["ADELAIDE"]
    assert residual.empty


def test_monthly_cf_is_output_over_max_available():
    hh = hourly_span("P1", "2024-06-01", "2024-07-01", output=24.0, available=60.0)
    fleet = wind_fleet_from_hourly(hh)
    assert fleet.iloc[0]["capacity_mw"] == 60.0
    wide = monthly_cf_from_hourly(hh, fleet, 2024, 2024, min_coverage=0.0)
    assert wide.iloc[0]["obs_6"] == pytest.approx(0.4, abs=1e-6)


def test_monthly_bins_are_utc_not_local():
    """In Eastern daylight time (UTC-4) 22:00 on 30 Jun is 02:00 UTC on 1 Jul,
    so it must land in JULY. Local binning would put it in June."""
    hh = hourly_span("P1", "2024-06-30 22:00", "2024-06-30 23:00", output=60.0, available=60.0)
    fleet = wind_fleet_from_hourly(hh)
    wide = monthly_cf_from_hourly(hh, fleet, 2024, 2024, min_coverage=0.0)
    row = wide.iloc[0]
    assert np.isnan(row["obs_6"])
    assert row["obs_7"] == pytest.approx(1.0)


def test_winter_hours_take_the_standard_offset():
    """In Eastern standard time (UTC-5) 20:00 on 15 Jan is 01:00 UTC on 16 Jan,
    still JANUARY for a full hour starting 20:00? 20:00 EST = 01:00 UTC next day.
    Use 18:00 EST = 23:00 UTC same day, still January."""
    hh = hourly_span("P1", "2024-01-15 18:00", "2024-01-15 19:00", output=60.0, available=60.0)
    fleet = wind_fleet_from_hourly(hh)
    wide = monthly_cf_from_hourly(hh, fleet, 2024, 2024, min_coverage=0.0)
    row = wide.iloc[0]
    assert row["obs_1"] == pytest.approx(1.0)
    assert np.isnan(row["obs_2"])


def test_spring_forward_nonexistent_hour_is_dropped():
    """2024-03-10 02:00 America/Toronto does not exist; local_to_utc yields NaT."""
    ts = local_to_utc(pd.Series(["2024-03-10 02:00", "2024-03-10 03:00"]))
    assert pd.isna(ts.iloc[0])
    assert ts.iloc[1] == pd.Timestamp("2024-03-10 07:00")


def test_strip_commissioning_prefix_clears_leading_near_zero():
    # 2023 all near-zero; 2024 operational from March.
    rows = []
    for year, vals in (
        (2023, [0.01] * 12),
        (2024, [0.01, 0.01, 0.35] + [0.35] * 9),
    ):
        rows.append({"ID": "P1", "year": year, **{f"obs_{m}": vals[m - 1] for m in range(1, 13)}})
    wide = pd.DataFrame(rows)
    out = strip_commissioning_prefix(wide)
    assert np.isnan(out.loc[out["year"] == 2023, "obs_1"].iloc[0])
    assert np.isnan(out.loc[out["year"] == 2024, "obs_1"].iloc[0])
    assert out.loc[out["year"] == 2024, "obs_3"].iloc[0] == pytest.approx(0.35)


def test_gwpt_match_keeps_lon_and_lat_in_their_columns():
    fleet = pd.DataFrame({"ID": ["P1"], "site_name": ["ADELAIDE"], "capacity_mw": [60.0]})
    gwpt = pd.DataFrame(
        {
            "norm": ["ADELAIDE"],
            "cap": [60.0],
            "Latitude": [43.0],
            "Longitude": [-81.0],
            "Project Name": ["Adelaide Wind"],
        }
    )
    coords, _ = match_coordinates(fleet, gwpt, pd.DataFrame(columns=["ID", "lon", "lat"]))
    assert coords.iloc[0]["lon"] == -81.0
    assert coords.iloc[0]["lat"] == 43.0


def test_build_on_metadata_requires_coordinates():
    fleet = pd.DataFrame({"ID": ["P1"], "site_name": ["P1"], "capacity_mw": [60.0]})
    coords = pd.DataFrame(columns=["ID", "lon", "lat"])
    with pytest.raises(ValueError, match="no coordinate"):
        build_on_metadata(fleet, coords, height=100.0, model="2019COE_Market_Average_2.6MW_121")


def test_build_on_metadata_assigns_defaults(monkeypatch, tmp_path):
    # Point the curve library at the package resources via default paths.
    fleet = pd.DataFrame({"ID": ["P1"], "site_name": ["P1"], "capacity_mw": [60.0]})
    coords = pd.DataFrame({"ID": ["P1"], "lon": [-81.0], "lat": [43.0]})
    md = build_on_metadata(
        fleet, coords, height=100.0, model="2019COE_Market_Average_2.6MW_121"
    )
    assert md.iloc[0]["capacity"] == 60_000.0
    assert md.iloc[0]["model"] == "2019COE_Market_Average_2.6MW_121"
    assert md.iloc[0]["model_source"] == "default-uniform"


def test_adapter_loads_processed_files(tmp_path, monkeypatch):
    data = tmp_path / "CA-ON"
    data.mkdir()
    pd.DataFrame(
        {
            "ID": ["P1"],
            "site_name": ["P1"],
            "lon": [-81.0],
            "lat": [43.0],
            "height": [100.0],
            "capacity": [60_000.0],
            "model": ["2019COE_Market_Average_2.6MW_121"],
            "type": ["onshore"],
        }
    ).to_csv(data / "ca_on_md.csv", index=False)
    pd.DataFrame(
        {
            "ID": ["P1", "P1"],
            "year": [2022, 2023],
            **{f"obs_{m}": [0.3] * 2 for m in range(1, 13)},
        }
    ).to_csv(data / "ca_on_obs.csv", index=False)

    monkeypatch.setattr(PyVWFPaths, "TURBINE_DATA", tmp_path)
    src = IESOOntarioSource("CA-ON")
    assert len(src.load_metadata()) == 1
    assert src.load_observations(2022, 2022)["year"].tolist() == [2022]


def test_get_source_resolves_ieso_on():
    from pyvwf.sources import available_sources, get_source

    assert "ieso-on" in available_sources()
    src = get_source("ieso-on", "CA-ON")
    assert src.name == "ieso-on"
    assert src.countries == ("CA-ON",)
