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
    curated_capacity,
    filter_generation,
    fleet_from_register,
    gap_within_tolerance,
    load_commissioning_overrides,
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


def test_load_metadata_bins_hub_heights_to_10m(tmp_path):
    """Distinct register heights in one 10 m step collapse; an exact step does not.

    The CSV stays as the register wrote it. A bin that did not run would leave
    82.3 m distinct, and a bin that rewrote the file would fail the second read.
    """
    directory = tmp_path / "ca"
    directory.mkdir()
    rows = []
    for index, height in enumerate((80.0, 82.3, 95.0, 100.0)):
        rows.append(
            {
                "ID": f"1-BC{index}-1",
                "lon": -123.0,
                "lat": 50.0,
                "height": height,
                "capacity": 1000.0,
                "model": "M",
                "type": "onshore",
                "cluster": 1,
                "commissioning_year": 2019,
            }
        )
    pd.DataFrame(rows).to_csv(directory / "ca_md.csv", index=False)
    source = StatcanCaSource("CA", "train", (2020, 2023), 2024, data_dir=tmp_path)
    assert source.load_metadata()["height"].tolist() == [80.0, 80.0, 100.0, 100.0]
    assert pd.read_csv(directory / "ca_md.csv")["height"].tolist() == [80.0, 82.3, 95.0, 100.0]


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


def _override(name: str, year: int, month: int, geo: str = "British Columbia") -> pd.DataFrame:
    return pd.DataFrame(
        [
            {
                "Project Name": name,
                "GEO": geo,
                "commissioning_year": year,
                "month": month,
                "note": "dated from the operator",
                "source_url": "https://example.test/cod",
            }
        ]
    )


def test_override_month_replaces_the_register_date():
    """The curated month wins, including when the register says an earlier year."""
    fleet = fleet_from_register(
        pd.DataFrame(
            [
                turbine(
                    **{
                        "Turbine Identifier": "GSW1",
                        "Project Name": "Golden South",
                        "Commissioning": 2021,
                    }
                ),
                turbine(**{"Project Name": "Other"}),
            ]
        ),
        _override("Golden South", 2022, 3, "British Columbia"),
    )
    curated = fleet.loc[fleet["ID"].str.contains("GSW")].iloc[0]
    assert int(curated["commissioning_year"]) == 2022
    assert int(curated["commissioning_month"]) == 3
    other = fleet.loc[~fleet["ID"].str.contains("GSW")].iloc[0]
    assert int(other["commissioning_year"]) == 2019
    assert pd.isna(other["commissioning_month"])


def test_unknown_override_project_fails():
    register = pd.DataFrame([turbine(**{"Project Name": "Other"})])
    with pytest.raises(ValueError, match="in British Columbia matches no kept turbine"):
        fleet_from_register(register, _override("Missing", 2022, 3))


def test_override_does_not_cross_a_province():
    """The same project name in two provinces is two rows. GEO picks one."""
    fleet = fleet_from_register(
        pd.DataFrame(
            [
                turbine(
                    **{
                        "Turbine Identifier": "AMW1",
                        "Project Name": "Armow",
                        "Province_Territory": "Ontario",
                        "Latitude": 44.0,
                        "Longitude": -81.0,
                    }
                ),
                turbine(
                    **{
                        "Turbine Identifier": "AMW1",
                        "Turbine Number": 2,
                        "Project Name": "Armow",
                        "Province_Territory": "Nova Scotia",
                        "Latitude": 45.0,
                        "Longitude": -63.0,
                    }
                ),
            ]
        ),
        _override("Armow", 2022, 3, "Ontario"),
    )
    ontario = fleet.loc[fleet["cluster"] == 5].iloc[0]
    nova = fleet.loc[fleet["cluster"] == 8].iloc[0]
    assert int(ontario["commissioning_month"]) == 3
    assert pd.isna(nova["commissioning_month"])


def test_a_later_phase_keeps_its_own_commissioning_year():
    """Two phases share a prefix and commission in different years.

    The override names one phase. The other keeps the year on its own row,
    and a year between the two counts only the earlier phase.
    """
    fleet = fleet_from_register(
        pd.DataFrame(
            [
                turbine(
                    **{
                        "Turbine Identifier": "HAL1",
                        "Project Name": "Halkirk Wind",
                        "Commissioning": 2012,
                    }
                ),
                turbine(
                    **{
                        "Turbine Identifier": "HAL2",
                        "Turbine Number": 2,
                        "Project Name": "Halkirk Wind 2",
                        "Commissioning": 2024,
                        "Latitude": 50.2,
                    }
                ),
            ]
        ),
        _override("Halkirk Wind 2", 2025, 3),
    )
    early = fleet.loc[fleet["ID"].str.contains("HAL1")].iloc[0]
    late = fleet.loc[fleet["ID"].str.contains("HAL2")].iloc[0]
    assert int(early["commissioning_year"]) == 2012
    assert pd.isna(early["commissioning_month"])
    assert int(late["commissioning_year"]) == 2025
    assert int(late["commissioning_month"]) == 3
    frame = pd.DataFrame([generation(REF_DATE="2023-01", VALUE=372)])
    out = monthly_capacity_factor(frame, fleet, 2023, 2023)
    assert out["capacity_factor"].iloc[0] == pytest.approx(0.5)


def test_denominator_starts_at_the_commissioning_month():
    """January and February use the 2019 turbine. March adds the curated one."""
    fleet = fleet_from_register(
        pd.DataFrame(
            [
                turbine(**{"Project Name": "Other"}),
                turbine(
                    **{
                        "Turbine Identifier": "GSW1",
                        "Turbine Number": 2,
                        "Project Name": "Golden South",
                        "Commissioning": 2021,
                        "Latitude": 50.1,
                    }
                ),
            ]
        ),
        _override("Golden South", 2022, 3),
    )
    frame = pd.DataFrame(
        [
            generation(REF_DATE="2022-01", VALUE=372),
            generation(REF_DATE="2022-02", VALUE=336),
            generation(REF_DATE="2022-03", VALUE=744),
        ]
    )
    out = monthly_capacity_factor(frame, fleet, 2022, 2022)
    assert out["capacity_factor"].tolist() == pytest.approx([0.5, 0.5, 0.5])


def test_curated_capacity_covers_the_commissioning_year_and_the_year_before():
    fleet = fleet_from_register(
        pd.DataFrame(
            [
                turbine(
                    **{
                        "Turbine Identifier": "GSW1",
                        "Project Name": "Golden South",
                        "Commissioning": 2021,
                    }
                )
            ]
        ),
        _override("Golden South", 2022, 3),
    )
    assert curated_capacity(fleet, 2021) == pytest.approx(1000)
    assert curated_capacity(fleet, 2022) == pytest.approx(1000)
    assert curated_capacity(fleet, 2020) == 0
    assert curated_capacity(fleet, 2023) == 0


def test_gap_allows_the_curated_project_and_still_fires():
    """Saskatchewan 2021 is inside 10% once Golden South's 200 MW is allowed
    to explain the gap. The same gap with nothing waived is not, and neither
    is Alberta 2023, which has no override."""
    assert gap_within_tolerance(240_660, 428_630, 200_000)
    assert not gap_within_tolerance(240_660, 428_630, 0)
    assert not gap_within_tolerance(4_049_340, 3_617_879, 0)


def test_shipped_override_is_golden_south():
    """The first shipped row is Golden South. Later rows are other projects."""
    table = load_commissioning_overrides(
        ROOT / "configs" / "curation" / "ca_commissioning_months.csv"
    )
    first = table.iloc[0]
    assert first["Project Name"] == "Golden South Wind Energy Facility"
    assert first["GEO"] == "Saskatchewan"
    assert int(first["commissioning_year"]) == 2022
    assert int(first["month"]) == 3
    assert "potentiarenewables.com" in first["source_url"]


def test_same_project_name_in_two_geos_loads_and_a_repeat_does_not(tmp_path):
    header = "Project Name,GEO,commissioning_month,note,source_url\n"
    path = tmp_path / "overrides.csv"
    path.write_text(
        header + "Armow,Ontario,2022-03,a note,https://example.test\n"
        "Armow,Nova Scotia,2022-04,a note,https://example.test\n"
    )
    table = load_commissioning_overrides(path)
    assert list(zip(table["Project Name"], table["GEO"], strict=True)) == [
        ("Armow", "Ontario"),
        ("Armow", "Nova Scotia"),
    ]
    path.write_text(header + "Armow,Ontario,2022-03,a note,https://example.test\n" * 2)
    with pytest.raises(ValueError, match="repeats"):
        load_commissioning_overrides(path)


def test_unknown_geo_fails(tmp_path):
    path = tmp_path / "overrides.csv"
    path.write_text(
        "Project Name,GEO,commissioning_month,note,source_url\n"
        "Golden South,Atlantis,2022-03,a note,https://example.test\n"
    )
    with pytest.raises(ValueError, match="not a province or territory"):
        load_commissioning_overrides(path)


def test_override_month_must_be_yyyy_mm(tmp_path):
    path = tmp_path / "overrides.csv"
    path.write_text(
        "Project Name,GEO,commissioning_month,note,source_url\n"
        "Golden South,Saskatchewan,2022,a note,https://example.test\n"
    )
    with pytest.raises(ValueError, match="YYYY-MM"):
        load_commissioning_overrides(path)
