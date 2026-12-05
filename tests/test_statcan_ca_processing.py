"""Statistics Canada processing: filters, commissioning, denominator, cluster.

Fixtures are synthetic. The fetch is user-executed, and nothing from the
published table is read here.
"""

from __future__ import annotations

import pandas as pd
import pytest
from support import ROOT

from pyvwf.datasets.statcan_ca import (
    PROVINCES,
    commissioning_year,
    filter_generation,
    fleet_from_register,
    monthly_capacity_factor,
    register_quantity,
    require_province_clusters,
)
from pyvwf.harness.driver import resolve_source
from pyvwf.harness.regions import load_region
from pyvwf.sources.statcan_ca import StatcanCaSource

_WIND = "Wind power turbine"
_TOTAL = "Total all classes of electricity producer"


def generation(**overrides) -> dict:
    row = {
        "REF_DATE": "2020-01",
        "GEO": "British Columbia",
        "Class of electricity producer": _TOTAL,
        "Type of electricity generation": _WIND,
        "UOM": "Megawatt hours",
        "SCALAR_FACTOR": "units",
        "VALUE": 372.0,
        "STATUS": "",
    }
    row.update(overrides)
    return row


def turbine(**overrides) -> dict:
    row = {
        "Province_Territory": "British Columbia",
        "Turbine Identifier": "BC1",
        "Turbine Number": 1,
        "Turbine Rated Capacity (kW)": 1000,
        "Rotor Diameter (m)": 80,
        "Hub Height (m)": 90,
        "Manufacturer": "Vestas",
        "Model": "V90",
        "Commissioning": 2019,
        "Latitude": 50.0,
        "Longitude": -123.0,
    }
    row.update(overrides)
    return row


def test_generation_keeps_total_class_wind():
    frame = pd.DataFrame(
        [
            generation(),
            generation(
                **{"Class of electricity producer": "Electricity producers, electric utilities"}
            ),
            generation(**{"Type of electricity generation": "Hydraulic turbine", "VALUE": 5}),
        ]
    )
    out = filter_generation(frame)
    assert len(out) == 1
    assert out.loc[0, "cluster"] == 1
    assert out.loc[0, "mwh"] == pytest.approx(372.0)
    assert out.loc[0, "year"] == 2020 and out.loc[0, "month"] == 1


def test_non_mwh_unit_fails():
    frame = pd.DataFrame([generation(UOM="Kilowatt hours")])
    with pytest.raises(ValueError, match="Megawatt hours"):
        filter_generation(frame)


def test_scalar_factor_must_be_units():
    frame = pd.DataFrame([generation(SCALAR_FACTOR="thousands")])
    with pytest.raises(ValueError, match="SCALAR_FACTOR"):
        filter_generation(frame)


def test_missing_status_stays_missing():
    """A status of x or .. publishes no generation. A planted VALUE is not used,
    and the month is not filled with zero."""
    fleet = fleet_from_register(pd.DataFrame([turbine()]))
    frame = pd.DataFrame(
        [
            generation(REF_DATE="2020-01", STATUS="x", VALUE=999),
            generation(REF_DATE="2020-02", STATUS="..", VALUE=999),
        ]
    )
    out = monthly_capacity_factor(frame, fleet, 2020, 2020)
    assert out["capacity_factor"].isna().all()
    assert (out["cluster"] == 1).all()


def test_commissioning_span_uses_the_later_year():
    assert commissioning_year(2019) == 2019
    assert commissioning_year("2019") == 2019
    assert commissioning_year("2019/2021") == 2021


def test_rating_span_uses_the_mean():
    assert register_quantity(2100) == pytest.approx(2100)
    assert register_quantity("1800-2300") == pytest.approx(2050)
    assert register_quantity("1815/1950") == pytest.approx(1882.5)
    fleet = fleet_from_register(
        pd.DataFrame([turbine(**{"Turbine Rated Capacity (kW)": "1800-2300"})])
    )
    assert fleet.loc[0, "capacity"] == pytest.approx(2050)


def test_denominator_is_in_service_capacity_times_hours():
    """January uses 31 days and a leap February uses 29. The 2019/2021 turbine
    is out of 2020 and in for 2021, so the 2020 denominator is one turbine."""
    fleet = fleet_from_register(
        pd.DataFrame(
            [
                turbine(),
                turbine(
                    **{
                        "Turbine Identifier": "BC2",
                        "Turbine Number": 2,
                        "Commissioning": "2019/2021",
                        "Latitude": 50.1,
                    }
                ),
            ]
        )
    )
    frame = pd.DataFrame(
        [
            generation(REF_DATE="2020-01", VALUE=372),
            generation(REF_DATE="2020-02", VALUE=348),
            generation(REF_DATE="2021-01", VALUE=744),
        ]
    )
    out = monthly_capacity_factor(frame, fleet, 2020, 2021)
    assert out["capacity_factor"].tolist() == pytest.approx([0.5, 0.5, 0.5])
    assert out["cluster"].tolist() == [1, 1, 1]


def test_generation_with_no_turbine_in_service_fails():
    fleet = fleet_from_register(pd.DataFrame([turbine(Commissioning=2025)]))
    frame = pd.DataFrame([generation(VALUE=10)])
    with pytest.raises(ValueError, match="no turbine is in service"):
        monthly_capacity_factor(frame, fleet, 2020, 2020)


def test_cluster_is_written_on_the_fleet_and_the_observations():
    fleet = fleet_from_register(
        pd.DataFrame(
            [
                turbine(),
                turbine(
                    **{
                        "Province_Territory": "Alberta",
                        "Turbine Identifier": "AB1",
                        "Latitude": 53.0,
                        "Longitude": -114.0,
                    }
                ),
            ]
        )
    )
    frame = pd.DataFrame(
        [
            generation(),
            generation(GEO="Alberta", VALUE=100),
        ]
    )
    out = monthly_capacity_factor(frame, fleet, 2020, 2020)
    british_columbia = fleet.loc[fleet["lat"] == 50.0].iloc[0]
    alberta = fleet.loc[fleet["lat"] == 53.0].iloc[0]
    assert british_columbia["cluster"] == 1
    assert british_columbia["ID"] == "1-BC1-1"
    assert alberta["cluster"] == 2
    assert set(out["cluster"]) == {1, 2}
    assert out.loc[out["cluster"] == 1].index[0] == pd.Timestamp("2020-01-01")


def test_latitude_above_60_is_excluded():
    fleet = fleet_from_register(
        pd.DataFrame(
            [
                turbine(Latitude=60.0),
                turbine(**{"Turbine Identifier": "NORTH", "Turbine Number": 2, "Latitude": 61.7}),
            ]
        )
    )
    assert fleet["lat"].tolist() == [60.0]
    assert len(fleet) == 1


def test_territories_are_excluded_and_an_unknown_province_fails():
    fleet = fleet_from_register(
        pd.DataFrame(
            [
                turbine(),
                turbine(
                    **{
                        "Province_Territory": "Yukon",
                        "Turbine Identifier": "YK1",
                        "Latitude": 61.0,
                    }
                ),
            ]
        )
    )
    assert fleet["cluster"].tolist() == [1]
    with pytest.raises(ValueError, match="outside the ten"):
        fleet_from_register(pd.DataFrame([turbine(Province_Territory="Atlantis")]))


def test_canada_row_is_not_a_province():
    frame = pd.DataFrame([generation(), generation(GEO="Canada", VALUE=9999)])
    out = filter_generation(frame)
    assert out["cluster"].tolist() == [1]
    assert out["mwh"].tolist() == pytest.approx([372.0])
    with pytest.raises(ValueError, match="outside the ten provinces"):
        filter_generation(pd.DataFrame([generation(GEO="Atlantis")]))


def test_ten_province_clusters_pass_and_a_missing_province_fails():
    fleet = pd.DataFrame({"cluster": list(range(1, len(PROVINCES) + 1))})
    observations = fleet.copy()
    require_province_clusters(fleet, observations)
    with pytest.raises(ValueError, match="clusters 1 to 10"):
        require_province_clusters(fleet, observations.loc[observations["cluster"] != 9])


def _months(cluster: int) -> pd.DataFrame:
    index = pd.to_datetime(["2020-01-01", "2020-02-01", "2020-03-01", "2020-04-01"])
    return pd.DataFrame(
        {"capacity_factor": [0.25, 0.30, 0.35, 0.28], "cluster": cluster},
        index=index,
    )


def test_fleet_without_cluster_is_refused(tmp_path):
    directory = tmp_path / "ca"
    directory.mkdir()
    fleet = pd.DataFrame(
        [
            {
                "ID": "1-BC1-1",
                "lon": -123.0,
                "lat": 50.0,
                "height": 90.0,
                "capacity": 1000.0,
                "model": "M",
                "type": "onshore",
                "commissioning_year": 2019,
            }
        ]
    )
    fleet.to_csv(directory / "ca_md.csv", index=False)
    source = StatcanCaSource("CA", "train", (2020, 2023), 2024, data_dir=tmp_path)
    with pytest.raises(ValueError, match="cluster"):
        source.load_metadata()


def test_observations_without_cluster_are_one_national_series(tmp_path):
    directory = tmp_path / "ca"
    directory.mkdir()
    national = _months(1).drop(columns=["cluster"])
    national.to_csv(directory / "ca_train_2020_2023.csv")
    source = StatcanCaSource("CA", "train", (2020, 2023), 2024, data_dir=tmp_path)
    obs = source.load_observations()
    assert "cluster" not in obs.columns
    assert obs["capacity_factor"].iloc[0] == pytest.approx(0.25)
    assert source.obs_report is not None and source.obs_report.ok

    provincial = _months(1)
    provincial.to_csv(directory / "ca_train_2020_2023.csv")
    again = StatcanCaSource("CA", "train", (2020, 2023), 2024, data_dir=tmp_path)
    obs = again.load_observations()
    assert obs["cluster"].tolist() == [1, 1, 1, 1]
    assert again.obs_report is None


def test_harness_reads_a_different_file_per_split():
    spec = load_region(ROOT / "configs" / "regions" / "ca.toml")
    train = resolve_source(spec, "train")
    test = resolve_source(spec, "test")
    assert isinstance(train, StatcanCaSource)
    assert train._obs_path().name == "ca_train_2020_2023.csv"
    assert test._obs_path().name == "ca_test_2024.csv"
    assert train._fleet_path().name == "ca_md.csv"
    with pytest.raises(ValueError, match="split must be"):
        StatcanCaSource("CA", "validation", (2020, 2023), 2024)
