"""The country-level training path: fleet prep, monthly aggregation, clusters.

These pin the three places the country path used to differ from the
turbine-level path in ways nothing detected:

- ``train_set`` filtered the fleet and ``val_set`` did not, so evaluation could
  score a larger grid than training fitted;
- the monthly observation was a mean of instantaneous ratios rather than energy
  over possible energy, which drifts whenever capacity moves inside a month;
- ``num_clu`` was ignored outright, so a file named ``factors_fixed_5.csv``
  could hold four clusters and a manifest could claim five.

See docs/results.md#the-country-level-estimator.
"""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pandas as pd
import pytest
import xarray as xr

import pyvwf.data as data
from pyvwf.era5 import prep_era5
import pyvwf.harness.corrections as harness_corrections
from pyvwf.data import (
    _country_cluster_means,
    assign_country_clusters,
    cluster_train_set,
    country_cf_to_monthly,
    fleet_in_service,
    prepare_country_fleet,
    train_set,
    val_obs_and_fleet,
)
from pyvwf.harness import get_correction
from pyvwf.sources import InMemoryCountrySource


@pytest.fixture
def curves():
    """Minimal power-curve table: only the column names are consulted here."""
    return pd.DataFrame(
        {
            "data$speed": np.arange(0, 41, 1.0),
            "2019COE_Market_Average_2.6MW_121": np.linspace(0, 1, 41),
        }
    )


@pytest.fixture
def grid_points():
    return pd.DataFrame(
        {
            "ID": ["g0", "g1", "g2", "g3"],
            "lon": [5.0, 5.25, 6.0, 6.25],
            "lat": [52.0, 52.0, 53.0, 53.0],
            "height": [100.0, 100.0, 100.0, 100.0],
            "capacity": [100.0, 300.0, 50.0, 50.0],
            "model": ["M", "M", "M", "M"],
            "cluster": [0, 0, 1, 1],
        }
    )


# ---------------------------------------------------------------------------
# Fleet preparation
# ---------------------------------------------------------------------------


def test_unparseable_fields_are_dropped(grid_points, curves):
    # pandas 3 raises rather than upcasting a float column in place, so widen
    # it first. The point of the test is what prepare_country_fleet does with
    # an unparseable capacity, not how the bad value got there.
    grid_points["capacity"] = grid_points["capacity"].astype(object)
    grid_points.loc[1, "capacity"] = "not a number"
    out = prepare_country_fleet(grid_points, curves)
    assert out["ID"].tolist() == ["g0", "g2", "g3"]
    assert out["capacity"].dtype.kind == "f"


def test_a_grid_without_models_gets_the_default_curve(grid_points, curves):
    grid_points["model"] = np.nan
    out = prepare_country_fleet(grid_points, curves)
    assert out["model"].nunique() == 1
    assert out["model"].iloc[0] in curves.columns


def test_fix_turb_wins_over_the_default(grid_points, curves):
    grid_points["model"] = np.nan
    out = prepare_country_fleet(grid_points, curves, fix_turb="Chosen")
    assert (out["model"] == "Chosen").all()


def test_preparation_does_not_mutate_the_caller(grid_points, curves):
    before = grid_points.copy()
    prepare_country_fleet(grid_points, curves)
    pd.testing.assert_frame_equal(grid_points, before)


# ---------------------------------------------------------------------------
# Monthly aggregation
# ---------------------------------------------------------------------------


def month_of_hours(gen_mw, cap_mw):
    idx = pd.date_range("2015-01-01", periods=len(gen_mw), freq="h", tz="UTC")
    return pd.DataFrame(
        {
            "generation_mw": gen_mw,
            "capacity_mw": cap_mw,
            "capacity_factor": np.asarray(gen_mw) / np.asarray(cap_mw),
        },
        index=idx,
    )


def test_monthly_cf_is_energy_over_possible_energy():
    """Capacity doubles mid-month. The mean of ratios over-weights the small
    early fleet; energy over possible energy is what the fleet actually did."""
    n = 31 * 24
    cap = np.r_[np.full(n // 2, 1000.0), np.full(n - n // 2, 2000.0)]
    gen = np.r_[np.full(n // 2, 400.0), np.full(n - n // 2, 200.0)]
    obs = month_of_hours(gen, cap)

    monthly = country_cf_to_monthly(obs)
    truth = gen.sum() / cap.sum()

    assert monthly["obs"].iloc[0] == pytest.approx(truth)
    assert obs["capacity_factor"].mean() != pytest.approx(truth)


def test_constant_capacity_leaves_the_two_definitions_equal():
    n = 31 * 24
    rng = np.random.default_rng(0)
    gen = rng.uniform(0, 900, n)
    obs = month_of_hours(gen, np.full(n, 1000.0))
    assert country_cf_to_monthly(obs)["obs"].iloc[0] == pytest.approx(obs["capacity_factor"].mean())


def test_falls_back_to_the_ratio_when_generation_is_absent():
    n = 31 * 24
    obs = month_of_hours(np.full(n, 250.0), np.full(n, 1000.0))[["capacity_factor"]]
    assert country_cf_to_monthly(obs)["obs"].iloc[0] == pytest.approx(0.25)


def test_a_gap_deflates_neither_side():
    """A row missing generation must drop out of the denominator too, or the
    month reads as if the fleet produced nothing during the gap."""
    n = 31 * 24
    gen = np.full(n, 250.0)
    gen[:24] = np.nan
    obs = month_of_hours(gen, np.full(n, 1000.0))
    assert country_cf_to_monthly(obs)["obs"].iloc[0] == pytest.approx(0.25)


def test_mixed_offset_index_is_handled():
    n = 31 * 24
    obs = month_of_hours(np.full(n, 250.0), np.full(n, 1000.0))
    obs.index = pd.Index(obs.index.astype(str), dtype=object)
    out = country_cf_to_monthly(obs)
    assert out["obs"].iloc[0] == pytest.approx(0.25)
    assert out["year"].iloc[0] == 2015


# ---------------------------------------------------------------------------
# Cluster resolution
# ---------------------------------------------------------------------------


def test_one_cluster_collapses_the_country(grid_points):
    out = assign_country_clusters(grid_points, 1)
    assert out["cluster"].nunique() == 1


def test_matching_count_keeps_the_grids_own_clusters(grid_points):
    out = assign_country_clusters(grid_points, 2)
    assert out["cluster"].tolist() == [0, 0, 1, 1]


def test_a_mismatched_count_is_refused(grid_points):
    """The old behaviour silently ignored num_clu, so every ENTSO-E config
    asking for 5 clusters produced a factors_*_5.csv holding however many the
    grid happened to define."""
    with pytest.raises(ValueError, match="asked for 5 clusters"):
        assign_country_clusters(grid_points, 5)


def test_the_error_names_both_usable_values(grid_points):
    with pytest.raises(ValueError) as excinfo:
        assign_country_clusters(grid_points, 5)
    message = str(excinfo.value)
    assert "[1]" in message and "[2]" in message


def test_metadata_without_clusters_is_refused(grid_points):
    with pytest.raises(ValueError, match="'cluster' column"):
        assign_country_clusters(grid_points.drop(columns=["cluster"]), 2)


# ---------------------------------------------------------------------------
# Weighted cluster means
# ---------------------------------------------------------------------------


def paired(grid_points, sims, obs=0.22):
    """The frame _country_cluster_means sees: simulations already joined to
    their cluster and capacity, with the one national observation broadcast."""
    return pd.DataFrame(
        {
            "year": 2015,
            "fixed": "1/1",
            "ID": grid_points["ID"],
            "sim": sims,
            "obs": obs,
            "cluster": grid_points["cluster"],
            "capacity": grid_points["capacity"],
        }
    )


def test_cluster_mean_is_capacity_weighted(grid_points):
    frame = paired(grid_points, [0.10, 0.30, 0.20, 0.20])
    out = _country_cluster_means(frame, "fixed")
    # Cluster 0 is 100 MW at 0.10 and 300 MW at 0.30.
    assert out.loc[out["cluster"] == 0, "sim"].iloc[0] == pytest.approx(0.25)
    assert out.loc[out["cluster"] == 1, "sim"].iloc[0] == pytest.approx(0.20)


def test_uniform_capacity_matches_an_unweighted_mean(grid_points):
    grid_points["capacity"] = 3.0
    frame = paired(grid_points, [0.10, 0.30, 0.20, 0.40])
    out = _country_cluster_means(frame, "fixed")
    assert out.loc[out["cluster"] == 0, "sim"].iloc[0] == pytest.approx(0.20)


def test_a_cluster_with_no_fleet_is_dropped(grid_points):
    """Year-specific weights routinely zero out a cluster. Falling back to an
    equal-weight mean there would fit a correction for a region that has no
    turbines in that year."""
    grid_points.loc[grid_points["cluster"] == 1, "capacity"] = 0.0
    out = _country_cluster_means(paired(grid_points, [0.1, 0.3, 0.2, 0.2]), "fixed")
    assert out["cluster"].tolist() == [0]


def test_a_grid_with_no_capacities_at_all_still_works(grid_points):
    frame = paired(grid_points, [0.10, 0.30, 0.20, 0.40]).drop(columns=["capacity"])
    out = _country_cluster_means(frame, "fixed")
    assert out.loc[out["cluster"] == 0, "sim"].iloc[0] == pytest.approx(0.20)


# ---------------------------------------------------------------------------
# End to end through cluster_train_set
# ---------------------------------------------------------------------------


def test_year_specific_capacity_on_the_pairs_is_the_weight(grid_points):
    """The legacy path merges each year's capacity onto the pairs before this
    call. That capacity must weight the cluster mean; merging the grid's static
    capacity as well split it into capacity_x/capacity_y, and the mean fell back
    to equal weights without a word."""
    frame = paired(grid_points, [0.10, 0.30, 0.20, 0.20]).drop(columns=["cluster"])
    frame["capacity"] = [300.0, 100.0, 50.0, 50.0]  # this year's, not the grid's
    factors, _ = cluster_train_set(frame, "fixed", 1, grid_points, obs_level="country")
    weighted = np.average([0.10, 0.30, 0.20, 0.20], weights=[300.0, 100.0, 50.0, 50.0])
    assert factors["scalar"].iloc[0] == pytest.approx(0.22 / weighted)


def test_single_cluster_fit_has_one_row_per_period(grid_points):
    # cluster_train_set joins the cluster and capacity itself, so it receives
    # only the simulation paired with the national observation.
    frame = paired(grid_points, [0.10, 0.30, 0.20, 0.20]).drop(columns=["cluster", "capacity"])
    factors, clus_info = cluster_train_set(frame, "fixed", 1, grid_points, obs_level="country")
    assert len(factors) == 1
    assert clus_info["cluster"].nunique() == 1
    # One observation against one offset: exactly determined, unlike the
    # N-offsets-against-one-number joint fit. The scalar is the national
    # observation over the capacity-weighted national simulation.
    national_sim = np.average([0.10, 0.30, 0.20, 0.20], weights=grid_points["capacity"])
    assert factors["scalar"].iloc[0] == pytest.approx(0.22 / national_sim)


# ---------------------------------------------------------------------------
# Commissioning filter
#
# A country fleet that names a commissioning year is simulated for the
# turbines in service that year. The scalar and the offset use that set. A
# fleet with no such column keeps the factors it has now.
# ---------------------------------------------------------------------------


def _growing_fleet(with_years: bool) -> pd.DataFrame:
    fleet = pd.DataFrame(
        {
            "ID": ["early0", "late0", "early1", "unknown"],
            "lon": [5.0, 5.1, 6.0, 6.1],
            "lat": [52.0, 52.0, 53.0, 53.0],
            "height": [100.0, 100.0, 100.0, 100.0],
            "capacity": [100.0, 300.0, 50.0, 50.0],
            "model": ["M", "M", "M", "M"],
            "cluster": [0, 0, 1, 1],
        }
    )
    if with_years:
        fleet["commissioning_year"] = [2019, 2021, 2019, np.nan]
    return fleet


def _growing_pairs(fleet: pd.DataFrame, obs_by_id: dict[str, float]) -> pd.DataFrame:
    """Two years of pairs. ``late0`` commissions in 2021; ``unknown`` has no year."""
    sims = {"early0": 0.10, "late0": 0.50, "early1": 0.20, "unknown": 0.80}
    rows = []
    for year in (2020, 2021):
        for turbine_id in fleet["ID"]:
            rows.append(
                {
                    "year": year,
                    "fixed": "1/1",
                    "ID": turbine_id,
                    "sim": sims[turbine_id],
                    "obs": obs_by_id[turbine_id],
                }
            )
    return pd.DataFrame(rows)


def _scalar(factors: pd.DataFrame, year: int, cluster: int) -> float:
    row = factors[(factors["year"] == year) & (factors["cluster"] == cluster)]
    assert len(row) == 1
    return float(row["scalar"].iloc[0])


def test_a_turbine_is_out_of_a_years_mean_until_it_is_commissioned():
    """2020 keeps only the turbines already in service. 2021 adds ``late0``.

    A missing commissioning year stays out: it cannot be shown to be in
    service. The 2020 cluster-0 scalar is the early turbine alone, 0.25 / 0.10.
    Including the 300 MW turbine commissioned in 2021 would make it 0.25 / 0.40.
    """
    fleet = _growing_fleet(with_years=True)
    obs = {"early0": 0.25, "late0": 0.25, "early1": 0.40, "unknown": 0.40}
    factors, _ = cluster_train_set(
        _growing_pairs(fleet, obs), "fixed", 2, fleet, obs_level="country"
    )

    assert _scalar(factors, 2020, 0) == pytest.approx(0.25 / 0.10)
    assert _scalar(factors, 2020, 1) == pytest.approx(0.40 / 0.20)
    # The commissioning year itself counts. 100 MW at 0.10 and 300 MW at 0.50.
    assert _scalar(factors, 2021, 0) == pytest.approx(0.25 / 0.40)
    assert _scalar(factors, 2021, 1) == pytest.approx(0.40 / 0.20)
    assert set(factors["cluster"]) == {0, 1}


def test_the_offset_uses_the_turbines_that_years_scalar_used(monkeypatch):
    """Per-cluster and joint fits both solve on the in-service turbines."""
    fleet = _growing_fleet(with_years=True)
    per_cluster = {
        2020: {0: {"early0"}, 1: {"early1"}},
        2021: {0: {"early0", "late0"}, 1: {"early1"}},
    }
    seen: list[tuple[int, int, set[str]]] = []

    def fake_find_offset(row, turb, *args, **kwargs):
        kept = turb.loc[turb["cluster"] == row["cluster"], "ID"]
        seen.append((int(row["year"]), int(row["cluster"]), set(kept)))
        return 0.0

    monkeypatch.setattr(harness_corrections.correction, "find_offset", fake_find_offset)
    obs = {"early0": 0.25, "late0": 0.25, "early1": 0.40, "unknown": 0.40}
    get_correction("affine-wind").fit(
        _growing_pairs(fleet, obs),
        fleet,
        None,
        None,
        num_clusters=2,
        time_res="fixed",
        obs_level="country",
    )
    assert seen
    for year, cluster, ids in seen:
        assert ids == per_cluster[year][cluster]

    joint: list[tuple[int, set[str]]] = []

    def fake_joint(
        year, time_slice, obs_country_cf, scalars_by_cluster, turb_info, *args, **kwargs
    ):
        joint.append((int(year), set(turb_info["ID"])))
        return {int(cluster_id): 0.0 for cluster_id in turb_info["cluster"].unique()}

    monkeypatch.setattr(harness_corrections.correction, "find_offsets_country_level", fake_joint)
    national = {turbine_id: 0.22 for turbine_id in obs}
    get_correction("affine-wind").fit(
        _growing_pairs(fleet, national),
        fleet,
        None,
        None,
        num_clusters=2,
        time_res="fixed",
        obs_level="country",
    )
    assert joint
    in_service = {2020: {"early0", "early1"}, 2021: {"early0", "late0", "early1"}}
    for year, ids in joint:
        assert ids == in_service[year]


def test_a_commissioning_month_drops_the_months_before_it():
    """``late0`` commissions in March 2021, so February is the early turbine alone.

    The fixed mean then mixes February (100 MW at 0.10) with March (that
    turbine plus 300 MW at 0.50). Leaving March's turbine in February as well
    would make the simulated mean 0.40 instead of 0.34.
    """
    fleet = _growing_fleet(with_years=True)
    fleet["commissioning_month"] = pd.array([pd.NA, 3, pd.NA, pd.NA], dtype="Int64")
    rows = []
    for month in (2, 3):
        for turbine_id, sim in (("early0", 0.10), ("late0", 0.50)):
            rows.append(
                {
                    "year": 2021,
                    "month": month,
                    "fixed": "1/1",
                    "ID": turbine_id,
                    "sim": sim,
                    "obs": 0.25,
                }
            )
    factors, _ = cluster_train_set(pd.DataFrame(rows), "fixed", 2, fleet, obs_level="country")
    assert _scalar(factors, 2021, 0) == pytest.approx(0.25 / 0.34)
    assert set(fleet_in_service(fleet, 2021, 2)["ID"]) == {"early0", "early1"}
    assert set(fleet_in_service(fleet, 2021, 3)["ID"]) == {"early0", "late0", "early1"}
    # No month asks who is in service by the end of the year.
    assert set(fleet_in_service(fleet, 2021)["ID"]) == {"early0", "late0", "early1"}


def test_a_fleet_without_commissioning_year_is_unchanged(monkeypatch):
    """No column: the mean is the whole fleet, and the offset receives it.

    The 2020 cluster-0 scalar includes the 300 MW turbine, 0.25 over the
    capacity-weighted 0.10 and 0.50. The same object is returned, which is
    what keeps a shipped grid's factors where they are.
    """
    fleet = _growing_fleet(with_years=False)
    assert fleet_in_service(fleet, 2020) is fleet

    obs = {"early0": 0.25, "late0": 0.25, "early1": 0.40, "unknown": 0.40}
    factors, _ = cluster_train_set(
        _growing_pairs(fleet, obs), "fixed", 2, fleet, obs_level="country"
    )
    weighted = np.average([0.10, 0.50], weights=[100.0, 300.0])
    assert _scalar(factors, 2020, 0) == pytest.approx(0.25 / weighted)
    cluster_1 = np.average([0.20, 0.80], weights=[50.0, 50.0])
    assert _scalar(factors, 2020, 1) == pytest.approx(0.40 / cluster_1)

    seen: list[set[str]] = []

    def fake_find_offset(row, turb, *args, **kwargs):
        seen.append(set(turb["ID"]))
        return 0.0

    monkeypatch.setattr(harness_corrections.correction, "find_offset", fake_find_offset)
    get_correction("affine-wind").fit(
        _growing_pairs(fleet, obs),
        fleet,
        None,
        None,
        num_clusters=2,
        time_res="fixed",
        obs_level="country",
    )
    assert seen
    assert all(ids == set(fleet["ID"]) for ids in seen)


def test_train_set_pairs_follow_the_in_service_set(monkeypatch, reanalysis, power_curve):
    """The training pairs drop a turbine that commissions after the simulated year.

    The returned fleet still carries it: a later year of the same fleet has to
    be able to include it.
    """
    monkeypatch.setattr(data, "prep_era5", lambda *args, **kwargs: reanalysis)
    monkeypatch.setattr(data, "load_power_curves", lambda: power_curve)
    fleet = pd.DataFrame(
        {
            "ID": ["early", "late"],
            "lat": [55.2, 55.8],
            "lon": [8.2, 8.8],
            "height": [100.0, 100.0],
            "model": ["GE.1.5sle", "GE.1.5sle"],
            "capacity": [1000.0, 3000.0],
            "cluster": [0, 0],
            "commissioning_year": [2019, 2021],
        }
    )
    index = pd.date_range("2020-01-01", periods=48, freq="h", tz="UTC")
    observations = pd.DataFrame({"capacity_factor": 0.4}, index=index)
    source = InMemoryCountrySource(fleet, observations)

    gen_cf, turb_info, _, _ = train_set(
        "ZZ", True, obs_level="country", source=source, era5_dir="stubbed"
    )

    assert set(gen_cf["ID"]) == {"early"}
    assert set(turb_info["ID"]) == {"early", "late"}


def test_train_set_without_commissioning_year_keeps_every_pair(
    monkeypatch, reanalysis, power_curve
):
    monkeypatch.setattr(data, "prep_era5", lambda *args, **kwargs: reanalysis)
    monkeypatch.setattr(data, "load_power_curves", lambda: power_curve)
    fleet = pd.DataFrame(
        {
            "ID": ["early", "late"],
            "lat": [55.2, 55.8],
            "lon": [8.2, 8.8],
            "height": [100.0, 100.0],
            "model": ["GE.1.5sle", "GE.1.5sle"],
            "capacity": [1000.0, 3000.0],
            "cluster": [0, 0],
        }
    )
    index = pd.date_range("2020-01-01", periods=48, freq="h", tz="UTC")
    observations = pd.DataFrame({"capacity_factor": 0.4}, index=index)
    source = InMemoryCountrySource(fleet, observations)

    gen_cf, _, _, _ = train_set("ZZ", True, obs_level="country", source=source, era5_dir="stubbed")

    assert set(gen_cf["ID"]) == {"early", "late"}


def test_country_training_reads_one_year_at_a_time(tmp_path, monkeypatch, power_curve):
    """Each calendar year is loaded on its own, and the months match one read.

    The archive holds both years in one file. Derived roughness is filled
    within the calendar year, so the concatenated months equal one multi-year
    call. The late turbine is out of 2015, which is the commissioning filter
    on this path.
    """
    era5_dir = tmp_path / "era5"
    _write_two_year_era5(era5_dir / "era5.nc")
    calls: list = []
    real = prep_era5

    def spy(*args, **kwargs):
        calls.append(kwargs.get("years"))
        return real(*args, **kwargs)

    monkeypatch.setattr(data, "prep_era5", spy)
    monkeypatch.setattr(data, "load_power_curves", lambda: power_curve)
    times = _two_year_times()
    fleet = pd.DataFrame(
        {
            "ID": ["early", "late"],
            "lat": [55.0, 55.5],
            "lon": [8.0, 8.5],
            "height": [100.0, 100.0],
            "model": ["GE.1.5sle", "GE.1.5sle"],
            "capacity": [1000.0, 3000.0],
            "cluster": [0, 0],
            "commissioning_year": [2014, 2016],
        }
    )
    source = InMemoryCountrySource(fleet, pd.DataFrame({"capacity_factor": 0.4}, index=times))

    gen_cf, turb_info, reanalysis, _ = train_set(
        "ZZ", True, obs_level="country", source=source, era5_dir=era5_dir
    )

    assert calls == [(2015, 2015), (2016, 2016)]
    assert set(gen_cf.loc[gen_cf["year"] == 2015, "ID"]) == {"early"}
    assert set(gen_cf.loc[gen_cf["year"] == 2016, "ID"]) == {"early", "late"}

    whole = real("ZZ", True, True, era5_dir=era5_dir, roughness="derived")
    expected = data._country_simulated_months(whole, turb_info, power_curve)
    pd.testing.assert_frame_equal(
        gen_cf[["year", "month", "ID", "sim"]].reset_index(drop=True),
        expected.reset_index(drop=True),
    )
    xr.testing.assert_equal(reanalysis, whole)
    assert reanalysis.attrs == whole.attrs


def _two_year_times() -> pd.DatetimeIndex:
    """The last two days of 2015 and the first two of 2016, with no gap.

    A daily resample of a series that jumps from January to January fills
    every day between them. Real ERA5 does not have that gap, and neither
    does this fixture.
    """
    return pd.date_range("2015-12-30", periods=48, freq="h").append(
        pd.date_range("2016-01-01", periods=48, freq="h")
    )


def _write_two_year_era5(path: Path) -> None:
    times = _two_year_times()
    lats = np.array([55.0, 55.5])
    lons = np.array([8.0, 8.5])
    shape = (len(times), len(lats), len(lons))
    speed = np.where(times.year.to_numpy() == 2016, 10.0, 6.0)
    wind = np.broadcast_to(speed[:, None, None], shape).copy()
    path.parent.mkdir(parents=True)
    # 10 m wind is 0.7 of the 100 m wind, so the log profile has a roughness
    # below 1 m and the derivation keeps it.
    xr.Dataset(
        {
            "u100": (("time", "lat", "lon"), wind),
            "v100": (("time", "lat", "lon"), wind * 0.5),
            "u10": (("time", "lat", "lon"), wind * 0.7),
            "v10": (("time", "lat", "lon"), wind * 0.35),
        },
        coords={"time": times, "lat": lats, "lon": lons},
    ).to_netcdf(path)


def _zonal_observations():
    index = pd.date_range("2020-06-01", periods=4, freq="h", tz="UTC")
    frames = [
        pd.DataFrame({"capacity_factor": cf, "cluster": cluster}, index=index)
        for cluster, cf in ((0, 0.2), (1, 0.5))
    ]
    return pd.concat(frames)


def _eval_fleet(with_years: bool) -> pd.DataFrame:
    fleet = pd.DataFrame(
        {
            "ID": ["a", "b", "c"],
            "lon": [5.0, 6.0, 6.2],
            "lat": [52.0, 53.0, 53.1],
            "height": [100.0, 100.0, 100.0],
            "capacity": [100.0, 300.0, 100.0],
            "model": ["M", "M", "M"],
            "cluster": [0, 1, 1],
        }
    )
    if with_years:
        fleet["commissioning_year"] = [2019, 2021, np.nan]
    return fleet


def test_evaluation_weights_the_year_by_the_turbines_in_service(curves):
    """The national series uses the in-service capacities as its denominator.

    In 2020 only the 100 MW cluster is in service, so the national factor is
    that cluster's 0.2. In 2021 the 300 MW cluster joins and the missing year
    stays out: (0.2 * 100 + 0.5 * 300) / 400. Counting the untimed 100 MW as
    well would make 2021 (0.2 * 100 + 0.5 * 400) / 500.
    """
    source = InMemoryCountrySource(_eval_fleet(True), _zonal_observations())
    obs_2020, fleet_2020 = val_obs_and_fleet(
        "ZZ", 2020, obs_level="country", source=source, power_curves=curves
    )
    obs_2021, fleet_2021 = val_obs_and_fleet(
        "ZZ", 2021, obs_level="country", source=source, power_curves=curves
    )

    assert set(fleet_2020["ID"]) == {"a"}
    assert obs_2020["obs"].unique() == pytest.approx([0.2])
    assert set(fleet_2021["ID"]) == {"a", "b"}
    assert obs_2021["obs"].unique() == pytest.approx([(0.2 * 100 + 0.5 * 300) / 400])


def test_evaluation_accepts_an_index_named_time(curves):
    """A source may name its time index, as the Canada builder does.

    Promoting that index to a column named time must still sort. With the
    name left in place, sort_values refuses a key that is both.
    """
    observations = _zonal_observations()
    observations.index.name = "time"
    source = InMemoryCountrySource(_eval_fleet(False), observations)
    obs, _fleet = val_obs_and_fleet(
        "ZZ", 2020, obs_level="country", source=source, power_curves=curves
    )
    assert list(obs.columns) == ["time", "obs"]
    assert obs["time"].is_monotonic_increasing
    assert obs["obs"].unique() == pytest.approx([(0.2 * 100 + 0.5 * 400) / 500])


def test_evaluation_without_commissioning_year_weights_the_whole_fleet(curves):
    source = InMemoryCountrySource(_eval_fleet(False), _zonal_observations())
    obs, fleet = val_obs_and_fleet(
        "ZZ", 2020, obs_level="country", source=source, power_curves=curves
    )
    assert set(fleet["ID"]) == {"a", "b", "c"}
    assert obs["obs"].unique() == pytest.approx([(0.2 * 100 + 0.5 * 400) / 500])
