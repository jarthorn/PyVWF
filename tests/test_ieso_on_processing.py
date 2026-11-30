"""Ontario (IESO) processing: civil-time UTC binning, CF, masks, adapter.

All fixtures are synthetic; real IESO acquisition is user-executed. The
timestamps are Eastern civil time (``America/Toronto``, with daylight saving)
on purpose: how the clock changes are read is part of the contract under test.
"""

from __future__ import annotations

import importlib.util
import sys

import numpy as np
import pandas as pd
import pytest
from support import load_script

from pyvwf.config import PyVWFPaths
from pyvwf.datasets.cwtd import load_cwtd
from pyvwf.datasets.ieso_on import (
    HOUR_COLS,
    build_on_metadata,
    local_to_utc,
    monthly_cf_from_hourly,
    read_goc_month,
    select_cwtd_plants,
    strip_commissioning_prefix,
    wind_fleet_from_hourly,
    wind_hourly_from_goc,
)
from pyvwf.sources.ieso_on import IESOOntarioSource

#: The default curve key the processing script passes through.
FALLBACK_MODEL = "2019COE_Market_Average_2.6MW_121"


def fleet_of(*plants: tuple[str, float]) -> pd.DataFrame:
    return pd.DataFrame(
        {
            "ID": [plant_id for plant_id, _ in plants],
            "site_name": [plant_id for plant_id, _ in plants],
            "capacity_mw": [capacity for _, capacity in plants],
        }
    )


def cwtd_frame(rows: list[dict]) -> pd.DataFrame:
    """A synthetic CWTD frame with the columns the selection reads."""
    frame = pd.DataFrame(rows)
    defaults = {
        "Province_Territory": "Ontario",
        "Project Name": "Project",
        "Total Project Capacity (MW)": 10.0,
        "Turbine Rated Capacity (kW)": 2000,
        "Rotor Diameter (m)": 100.0,
        "Hub Height (m)": 80.0,
        "Manufacturer": "Maker",
        "Model": "M1",
        "Latitude": 43.0,
        "Longitude": -81.0,
        "prefix": "PRE",
    }
    for column, value in defaults.items():
        if column not in frame.columns:
            frame[column] = value
    return frame


def mapping_of(*rows: tuple[str, str, str]) -> pd.DataFrame:
    return pd.DataFrame(
        [
            {"ID": plant_id, "cwtd_prefix": prefix, "cwtd_model": model}
            for plant_id, prefix, model in rows
        ]
    )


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
        "2024-06-01,ADELAIDE,WIND,Output," + ",".join(["30"] * 24) + ",\n"
        "2024-06-01,ADELAIDE,WIND,Available Capacity," + ",".join(["60"] * 24) + ",\n"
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
    strings made capacity the lexicographic max ("99" over "100") and would
    fail the CWTD capacity check on a plant whose real maximum is 100."""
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


def test_load_cwtd_missing_file_raises(tmp_path):
    with pytest.raises(FileNotFoundError, match="Canadian Wind Turbine Database"):
        load_cwtd(tmp_path / "cwtd.xlsx")


@pytest.mark.skipif(
    importlib.util.find_spec("openpyxl") is None,
    reason="openpyxl is a data extra, absent from the CI test environment",
)
def test_load_cwtd_adds_a_prefix(tmp_path):
    path = tmp_path / "cwtd.xlsx"
    pd.DataFrame(
        {
            "Turbine Identifier": ["AWE1", "GBW12"],
            "Province_Territory": ["Ontario", "Alberta"],
        }
    ).to_excel(path, sheet_name="WTD", index=False)
    loaded = load_cwtd(path)
    assert loaded["prefix"].tolist() == ["AWE", "GBW"]


def test_a_failed_run_removes_an_earlier_join_report(tmp_path, monkeypatch):
    """A run that exits before writing must not leave the previous report."""
    out = tmp_path / "out"
    out.mkdir()
    (out / "join_report.md").write_text("stale\n")
    (out / "ca_on_md.csv").write_text("stale\n")
    monkeypatch.setattr(
        sys, "argv", ["ieso_on.py", "--raw", str(tmp_path / "raw"), "--out", str(out)]
    )
    script = load_script("scripts/process/ieso_on.py")
    with pytest.raises(SystemExit):
        script.main()
    assert not (out / "join_report.md").exists()
    assert not (out / "ca_on_md.csv").exists()


def test_province_filter_keeps_ontario_when_the_prefix_collides():
    """AMW is an Ontario project and a Nova Scotia one. A selection that did
    not filter the province would take the other project's coordinates."""
    fleet = fleet_of(("ARMOW", 10.0))
    mapping = mapping_of(("ARMOW", "AMW", ""))
    other = cwtd_frame(
        [
            {
                "prefix": "AMW",
                "Province_Territory": "Nova Scotia",
                "Project Name": "Amherst",
                "Latitude": 45.8,
                "Longitude": -64.2,
                "Total Project Capacity (MW)": 10.0,
            }
        ]
    )
    specs, residual = select_cwtd_plants(fleet, other, mapping)
    assert specs.empty
    assert "no Ontario CWTD turbines for prefix AMW" in residual.iloc[0]["candidates"]
    with pytest.raises(ValueError, match="no CWTD selection"):
        build_on_metadata(fleet, specs, model=FALLBACK_MODEL)

    ontario = cwtd_frame(
        [
            {
                "prefix": "AMW",
                "Province_Territory": "Ontario",
                "Project Name": "Armow",
                "Latitude": 44.2,
                "Longitude": -81.5,
                "Total Project Capacity (MW)": 10.0,
            }
        ]
    )
    specs, residual = select_cwtd_plants(
        fleet, pd.concat([other, ontario], ignore_index=True), mapping
    )
    assert residual.empty
    assert specs.iloc[0]["lat"] == pytest.approx(44.2)
    assert specs.iloc[0]["lon"] == pytest.approx(-81.5)
    md = build_on_metadata(fleet, specs, model=FALLBACK_MODEL)
    assert md.iloc[0]["lat"] == pytest.approx(44.2)
    assert md.iloc[0]["lon"] == pytest.approx(-81.5)


def test_shared_prefix_splits_the_turbine_count_by_capacity_share():
    turbines = cwtd_frame(
        [
            {
                "prefix": "BOL",
                "Project Name": "Bow Lake",
                "Total Project Capacity (MW)": 40.0,
                "Latitude": 47.0 + i * 0.1,
                "Longitude": -84.0,
            }
            for i in range(4)
        ]
    )
    shared = mapping_of(("BOW LAKE", "BOL", ""), ("BOW LAKE 2", "BOL", ""))
    specs, residual = select_cwtd_plants(
        fleet_of(("BOW LAKE", 10.0), ("BOW LAKE 2", 30.0)), turbines, shared
    )
    assert residual.empty
    by_id = specs.set_index("ID")
    assert by_id.loc["BOW LAKE", "n_turbines"] == pytest.approx(1.0)
    assert by_id.loc["BOW LAKE 2", "n_turbines"] == pytest.approx(3.0)
    assert by_id.loc["BOW LAKE", "lat"] == pytest.approx(47.15)
    assert by_id.loc["BOW LAKE", "capacity_diff"] == pytest.approx(0.0)

    alone, _ = select_cwtd_plants(
        fleet_of(("BOW LAKE", 40.0)), turbines, mapping_of(("BOW LAKE", "BOL", ""))
    )
    assert alone.iloc[0]["n_turbines"] == pytest.approx(4.0)


def test_model_filter_selects_one_model_and_sums_its_ratings():
    turbines = cwtd_frame(
        [
            {
                "prefix": "GVA",
                "Model": "SWT 3.2-113",
                "Manufacturer": "Siemens",
                "Rotor Diameter (m)": 113.0,
                "Turbine Rated Capacity (kW)": 2500,
                "Total Project Capacity (MW)": 60.0,
                "Latitude": 44.0,
            },
            {
                "prefix": "GVA",
                "Model": "SWT 3.2-113",
                "Manufacturer": "Siemens",
                "Rotor Diameter (m)": 113.0,
                "Turbine Rated Capacity (kW)": 2500,
                "Total Project Capacity (MW)": 60.0,
                "Latitude": 44.2,
            },
            {
                "prefix": "GVA",
                "Model": "SWT 2.3-101",
                "Manufacturer": "Siemens",
                "Rotor Diameter (m)": 101.0,
                "Turbine Rated Capacity (kW)": 2300,
                "Total Project Capacity (MW)": 60.0,
                "Latitude": 45.0,
            },
        ]
    )
    fleet = fleet_of(("GRAND VALLEY 3", 5.0))
    filtered, residual = select_cwtd_plants(
        fleet, turbines, mapping_of(("GRAND VALLEY 3", "GVA", "SWT 3.2-113"))
    )
    assert residual.empty
    assert filtered.iloc[0]["n_turbines"] == pytest.approx(2.0)
    assert filtered.iloc[0]["diameter"] == pytest.approx(113.0)
    assert filtered.iloc[0]["cwtd_mw"] == pytest.approx(5.0)
    assert filtered.iloc[0]["true_model"] == "Siemens SWT 3.2-113"
    assert filtered.iloc[0]["lat"] == pytest.approx(44.1)

    whole, _ = select_cwtd_plants(fleet, turbines, mapping_of(("GRAND VALLEY 3", "GVA", "")))
    assert whole.iloc[0]["n_turbines"] == pytest.approx(3.0)
    assert whole.iloc[0]["cwtd_mw"] == pytest.approx(60.0)
    assert whole.iloc[0]["diameter"] == pytest.approx((113.0 + 113.0 + 101.0) / 3.0)


def test_unfiltered_capacity_uses_the_project_total_when_rated_kw_is_a_range():
    """Armow's rated kW cell is the text ``1800-2300``. Summing it would drop
    the plant to zero; the check uses the project's stated total instead."""
    turbines = cwtd_frame(
        [
            {
                "prefix": "AMW",
                "Project Name": "Armow",
                "Total Project Capacity (MW)": 179.0,
                "Turbine Rated Capacity (kW)": "1800-2300",
            }
        ]
    )
    specs, _ = select_cwtd_plants(
        fleet_of(("ARMOW", 180.0)), turbines, mapping_of(("ARMOW", "AMW", ""))
    )
    assert specs.iloc[0]["cwtd_mw"] == pytest.approx(179.0)
    assert specs.iloc[0]["capacity_diff"] == pytest.approx(1.0 / 180.0)


def test_unmapped_plant_raises_until_it_is_mapped():
    turbines = cwtd_frame(
        [
            {
                "prefix": "AWE",
                "Project Name": "Adelaide",
                "Total Project Capacity (MW)": 60.0,
                "Latitude": 43.0,
                "Longitude": -81.7,
            },
            {
                "prefix": "BLU",
                "Project Name": "Bluewater",
                "Total Project Capacity (MW)": 60.0,
                "Latitude": 43.5,
                "Longitude": -81.6,
            },
        ]
    )
    fleet = fleet_of(("ADELAIDE", 60.0), ("BLAKE", 60.0))
    specs, residual = select_cwtd_plants(fleet, turbines, mapping_of(("ADELAIDE", "AWE", "")))
    assert residual["ID"].tolist() == ["BLAKE"]
    assert "Adelaide [AWE]" in residual.iloc[0]["candidates"]
    with pytest.raises(ValueError, match="no CWTD selection"):
        build_on_metadata(fleet, specs, model=FALLBACK_MODEL)

    specs, residual = select_cwtd_plants(
        fleet,
        turbines,
        mapping_of(("ADELAIDE", "AWE", ""), ("BLAKE", "BLU", "")),
    )
    assert residual.empty
    md = build_on_metadata(fleet, specs, model=FALLBACK_MODEL)
    assert set(md["ID"]) == {"ADELAIDE", "BLAKE"}
    assert (md["height_source"] == "cwtd").all()


def test_capacity_mismatch_raises_until_the_capacities_agree():
    fleet = fleet_of(("P", 100.0))
    mapping = mapping_of(("P", "X", ""))
    far = cwtd_frame(
        [{"prefix": "X", "Total Project Capacity (MW)": 10.0, "Latitude": 43.0, "Longitude": -80.0}]
    )
    specs, residual = select_cwtd_plants(fleet, far, mapping)
    assert residual.empty
    assert specs.iloc[0]["capacity_diff"] == pytest.approx(0.9)
    with pytest.raises(ValueError, match="CWTD capacity"):
        build_on_metadata(fleet, specs, model=FALLBACK_MODEL)

    close = cwtd_frame(
        [
            {
                "prefix": "X",
                "Total Project Capacity (MW)": 100.0,
                "Latitude": 43.0,
                "Longitude": -80.0,
            }
        ]
    )
    specs, _ = select_cwtd_plants(fleet, close, mapping)
    assert specs.iloc[0]["capacity_diff"] == pytest.approx(0.0)
    md = build_on_metadata(fleet, specs, model=FALLBACK_MODEL)
    assert len(md) == 1
    assert md.iloc[0]["height_source"] == "cwtd"
    assert md.iloc[0]["capacity"] == 100_000.0


def test_build_on_metadata_keeps_the_cwtd_specification():
    fleet = fleet_of(("P1", 60.0))
    turbines = cwtd_frame(
        [
            {
                "prefix": "AWE",
                "Manufacturer": "General Electric",
                "Model": "GE 1.6-100",
                "Hub Height (m)": 80.0,
                "Rotor Diameter (m)": 100.0,
                "Latitude": 43.0,
                "Longitude": -81.0,
                "Total Project Capacity (MW)": 60.0,
            }
        ]
    )
    specs, _ = select_cwtd_plants(fleet, turbines, mapping_of(("P1", "AWE", "")))
    md = build_on_metadata(fleet, specs, model=FALLBACK_MODEL)
    assert md.iloc[0]["capacity"] == 60_000.0
    assert md.iloc[0]["height"] == pytest.approx(80.0)
    assert md.iloc[0]["height_source"] == "cwtd"
    assert md.iloc[0]["true_model"] == "General Electric GE 1.6-100"
    assert md.iloc[0]["lon"] == pytest.approx(-81.0)
    assert md.iloc[0]["lat"] == pytest.approx(43.0)
    assert md.iloc[0]["model_source"] in {
        "matched-scale-and-specific-power",
        "default-uniform",
        "default-uniform-no-curve-at-scale",
    }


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
