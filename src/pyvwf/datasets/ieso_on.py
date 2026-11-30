"""Transforms for building the Ontario (IESO) inputs from public reports.

Pure frame-to-frame logic for ``scripts/process/ieso_on.py``: melting the
monthly Generator Output and Capability CSVs into hourly rows, converting
Eastern civil time (with daylight saving) to UTC, computing monthly capacity
factors, and emitting the source metadata contract from a Canadian Wind
Turbine Database selection.

Everything here takes and returns DataFrames so it is testable without the
raw IESO files; file I/O lives in the script.

The unit of observation is the **plant** (``obs_unit = "plant"``): IESO's
Generator Output and Capability report covers facilities of 20 MW or greater
registered as market participants. Embedded (distribution-connected) wind is
outside the report. The mechanical ``obs_level`` stays ``"turbine"``.

Two facts shape the design:

- **Eastern civil time, with daylight saving.** ``Delivery Date`` plus
  ``Hour N`` are ``America/Toronto`` clock time. Hour 1 is 00:00-01:00 on the
  delivery date. Hours the clocks skip become NaT and are dropped; the
  repeated autumn hour is read as its first occurrence.
- **The denominator is Available Capacity.** For wind, IESO publishes
  Available Capacity (capability after outages and derates, before fuel)
  rather than Capability. The capacity-factor denominator is each plant's
  **maximum** Available Capacity over the processing window, converted to kW,
  not the hour's Available Capacity (which would absorb outages into the
  denominator). Output is operational metering, net of station use. The
  turbine database's capacity is only a cross-check on that figure.
"""

from __future__ import annotations

from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

from pyvwf.datasets.monthly import (  # noqa: F401 - re-exported names
    DEFAULT_MIN_COVERAGE,
    coverage_mean,
    empty_monthly,
    strip_commissioning_prefix,
    wide_monthly,
)

#: Zone of IESO Delivery Date + Hour N: Eastern civil time, with daylight saving.
ONTARIO_TIMEZONE = ZoneInfo("America/Toronto")

#: CWTD ``Province_Territory`` for Ontario. Prefixes such as ``AMW`` recur in
#: other provinces, so a selection never searches the whole workbook.
CWTD_PROVINCE = "Ontario"

#: Largest fractional gap still accepted between a plant's IESO capacity and
#: its share of the selected turbines' CWTD capacity. A wider gap stops the
#: metadata write: the mapping has the wrong project, or the wrong share of it.
CAPACITY_MATCH_TOLERANCE = 0.35

HOUR_COLS = [f"Hour {n}" for n in range(1, 25)]

_SPEC_COLUMNS = [
    "ID",
    "lon",
    "lat",
    "height",
    "diameter",
    "n_turbines",
    "true_model",
    "cwtd_prefix",
    "cwtd_model",
    "cwtd_mw",
    "capacity_diff",
]
_RESIDUAL_COLUMNS = ["ID", "site_name", "capacity_mw", "candidates"]


def local_to_utc(timestamps: pd.Series) -> pd.Series:
    """Convert naive Eastern civil timestamps to naive UTC.

    An hour the clocks skipped becomes NaT, for the caller to drop. The hour
    the clocks repeat is read as its first, daylight-saving occurrence.

    Raises:
        ValueError: If the timestamps are already timezone-aware.
    """
    civil_times = pd.to_datetime(timestamps)
    if getattr(civil_times.dt, "tz", None) is not None:
        raise ValueError(
            "IESO timestamps must be naive Eastern civil time; got timezone-aware input"
        )
    repeated_hour_is_daylight = np.ones(len(civil_times), dtype=bool)
    ontario_times = civil_times.dt.tz_localize(
        ONTARIO_TIMEZONE, ambiguous=repeated_hour_is_daylight, nonexistent="NaT"
    )
    return ontario_times.dt.tz_convert("UTC").dt.tz_localize(None)


def read_goc_month(path_or_buffer) -> pd.DataFrame:
    """Parse one IESO GenOutputCapabilityMonth CSV.

    The files open with three ``\\\\`` comment lines, then a header. Data rows
    carry a trailing comma (an empty 29th field against 28 headers), which
    makes pandas treat the first column as an index unless ``index_col`` is
    refused.
    """
    return pd.read_csv(path_or_buffer, skiprows=3, index_col=False)


def wind_hourly_from_goc(month: pd.DataFrame) -> pd.DataFrame:
    """Melt one month's GOC frame to hourly wind Output and Available Capacity.

    Args:
        month: Frame with ``Delivery Date``, ``Generator``, ``Fuel Type``,
            ``Measurement``, and ``Hour 1``..``Hour 24``.

    Returns:
        Long frame ``ID``, ``timestamp`` (naive Eastern civil), ``output_mw``,
        ``available_mw``. Rows need both Output and Available Capacity for the
        same generator-hour; hours missing either are dropped.
    """
    wind_rows = month[month["Fuel Type"].astype(str).str.strip().str.upper() == "WIND"].copy()
    if wind_rows.empty:
        return pd.DataFrame(columns=["ID", "timestamp", "output_mw", "available_mw"])

    generator = wind_rows["Generator"].astype(str).str.strip()
    delivery_date = pd.to_datetime(wind_rows["Delivery Date"])
    measurement = wind_rows["Measurement"].astype(str).str.strip()
    hourly_values = wind_rows[HOUR_COLS].apply(pd.to_numeric, errors="coerce")

    hourly_by_measurement = []
    for measurement_label, value_column in (
        ("Output", "output_mw"),
        ("Available Capacity", "available_mw"),
    ):
        measured_days = hourly_values.loc[measurement == measurement_label]
        if measured_days.empty:
            continue
        keyed_days = measured_days.copy()
        keyed_days["ID"] = generator.loc[measured_days.index]
        keyed_days["date"] = delivery_date.loc[measured_days.index]
        measured_hours = keyed_days.melt(
            id_vars=["ID", "date"], value_vars=HOUR_COLS, var_name="hour_label"
        )
        measured_hours["hour"] = (
            measured_hours["hour_label"].str.replace("Hour ", "", regex=False).astype(int)
        )
        # Hour 1 = 00:00 on the delivery date (elapsed hours from local midnight).
        measured_hours["timestamp"] = measured_hours["date"] + pd.to_timedelta(
            measured_hours["hour"] - 1, unit="h"
        )
        measured_hours = measured_hours.rename(columns={"value": value_column})
        hourly_by_measurement.append(measured_hours[["ID", "timestamp", value_column]])

    if len(hourly_by_measurement) != 2:
        return pd.DataFrame(columns=["ID", "timestamp", "output_mw", "available_mw"])

    output_hours, available_hours = hourly_by_measurement
    paired_hours = output_hours.merge(available_hours, on=["ID", "timestamp"], how="inner")
    paired_hours = paired_hours[
        paired_hours["output_mw"].notna() & paired_hours["available_mw"].notna()
    ].copy()
    return paired_hours.reset_index(drop=True)


def wind_fleet_from_hourly(hourly: pd.DataFrame) -> pd.DataFrame:
    """Derive per-plant metadata from the hourly wind frame.

    Capacity is the maximum Available Capacity (MW) over the frame, the
    nameplate proxy used as the CF denominator.

    Returns:
        One row per ``ID`` with ``site_name`` (same as ``ID``) and
        ``capacity_mw``.
    """
    if hourly.empty:
        return pd.DataFrame(columns=["ID", "site_name", "capacity_mw"])
    fleet = (
        hourly.groupby("ID", as_index=False)
        .agg(capacity_mw=("available_mw", "max"))
        .assign(site_name=lambda plants: plants["ID"])
    )
    return fleet[["ID", "site_name", "capacity_mw"]]


def monthly_cf_from_hourly(
    hourly: pd.DataFrame,
    fleet: pd.DataFrame,
    year_start: int,
    year_end: int,
    *,
    min_coverage: float = DEFAULT_MIN_COVERAGE,
) -> pd.DataFrame:
    """Monthly-mean capacity factor from hourly Output over nameplate.

    Each hour's CF is ``output_mw / capacity_mw`` against the fleet nameplate
    (max Available Capacity). Months with less than ``min_coverage`` of their
    expected hourly samples are NaN.
    """
    if hourly.empty or fleet.empty:
        return empty_monthly()
    plant_hours = hourly.merge(fleet[["ID", "capacity_mw"]], on="ID", how="inner")
    capacity_mw = pd.to_numeric(plant_hours["capacity_mw"], errors="coerce")
    plant_hours = plant_hours[capacity_mw.notna() & (capacity_mw > 0)].copy()
    plant_hours["cf"] = (
        pd.to_numeric(plant_hours["output_mw"], errors="coerce")
        / capacity_mw.loc[plant_hours.index]
    )
    plant_hours["timestamp"] = local_to_utc(plant_hours["timestamp"])
    plant_hours = plant_hours.dropna(subset=["timestamp"])
    plant_hours["year"] = plant_hours["timestamp"].dt.year
    plant_hours["month"] = plant_hours["timestamp"].dt.month
    plant_hours = plant_hours[
        (plant_hours["year"] >= int(year_start)) & (plant_hours["year"] <= int(year_end))
    ]
    if plant_hours.empty:
        return empty_monthly()
    return wide_monthly(coverage_mean(plant_hours, samples_per_day=24, min_coverage=min_coverage))


def select_cwtd_plants(
    fleet: pd.DataFrame,
    cwtd: pd.DataFrame,
    mapping: pd.DataFrame,
) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Select each plant's Ontario turbines from the mapping.

    The workbook is filtered to :data:`CWTD_PROVINCE` first, so a prefix that
    also exists in another province cannot match. A mapping row may name a
    model; only turbines of that model are selected. Several plants may share
    one selection. Each takes its centroid, hub height and rotor. Its turbine
    count, and the CWTD capacity it is checked against, are the selection's
    figures times its share of the sharing plants' IESO capacity, which keeps
    the per-turbine rating the same for every plant in the selection.

    A plant with no mapping row, or whose prefix (and model) selects nothing,
    is left out of the specs and listed in the residual with the nearest
    Ontario projects by capacity. :func:`build_on_metadata` then refuses to
    write. The capacity gap itself is checked there, not here, so a caller can
    read every plant's difference before deciding.

    Args:
        fleet: One row per plant, with ``ID``, ``site_name`` and
            ``capacity_mw``.
        cwtd: A frame from :func:`pyvwf.datasets.cwtd.load_cwtd`, including
            ``prefix``.
        mapping: ``ID``, ``cwtd_prefix``, ``cwtd_model``. A blank model means
            the whole prefix.

    Returns:
        ``(specs, residual)``. ``specs`` has one row per selected plant,
        including ``capacity_diff``, the absolute fractional gap. ``residual``
        has the plants that were not selected.
    """
    if "prefix" not in cwtd.columns:
        raise ValueError("CWTD frame has no prefix column; read it with load_cwtd")
    required = {"ID", "cwtd_prefix", "cwtd_model"}
    missing_cols = required - set(mapping.columns)
    if missing_cols:
        raise ValueError(f"CWTD mapping is missing columns: {sorted(missing_cols)}")
    table = mapping.copy()
    table["ID"] = table["ID"].astype(str).str.strip()
    table["cwtd_prefix"] = table["cwtd_prefix"].astype(str).str.strip()
    table["cwtd_model"] = table["cwtd_model"].fillna("").astype(str).str.strip()
    table = table[table["ID"] != ""]
    duplicated = table.loc[table["ID"].duplicated(keep=False), "ID"].unique().tolist()
    if duplicated:
        raise ValueError(f"CWTD mapping lists {duplicated[:10]} more than once. One row per plant.")
    table = table.set_index("ID")
    ontario = cwtd[cwtd["Province_Territory"].astype(str).str.strip() == CWTD_PROVINCE]

    project_rows = []
    for prefix, sub in ontario.groupby("prefix", sort=False):
        totals = pd.to_numeric(sub["Total Project Capacity (MW)"], errors="coerce")
        totals = totals.dropna().drop_duplicates()
        project_rows.append(
            {
                "prefix": str(prefix),
                "project": " | ".join(sorted(set(sub["Project Name"].astype(str)))),
                "cap": float(totals.sum()) if len(totals) else float("nan"),
            }
        )
    projects = pd.DataFrame(project_rows, columns=["prefix", "project", "cap"])

    def nearest(capacity_mw: float, missing: str) -> str:
        parts = [missing] if missing else []
        if len(projects) and pd.notna(capacity_mw):
            ranked = projects.assign(gap=(projects["cap"] - capacity_mw).abs()).nsmallest(3, "gap")
            parts.append(
                "; ".join(
                    f"{row.project} [{row.prefix}] ({row.cap:g} MW)" for row in ranked.itertuples()
                )
            )
        return "; ".join(part for part in parts if part)

    residual_rows = []
    grouped: dict[tuple[str, str], list[dict]] = {}
    for plant in fleet.to_dict("records"):
        plant_id = str(plant["ID"]).strip()
        capacity_mw = plant["capacity_mw"]
        capacity_mw = float(capacity_mw) if pd.notna(capacity_mw) else float("nan")
        if plant_id not in table.index:
            residual_rows.append(
                {
                    "ID": plant_id,
                    "site_name": plant["site_name"],
                    "capacity_mw": capacity_mw,
                    "candidates": nearest(capacity_mw, ""),
                }
            )
            continue
        row = table.loc[plant_id]
        grouped.setdefault((str(row["cwtd_prefix"]), str(row["cwtd_model"])), []).append(
            {"ID": plant_id, "site_name": plant["site_name"], "capacity_mw": capacity_mw}
        )

    spec_rows = []
    for (prefix, model), plants in grouped.items():
        turbines = ontario[ontario["prefix"].astype(str) == prefix]
        if model:
            turbines = turbines[turbines["Model"].astype(str).str.strip() == model]
        if turbines.empty:
            missing = f"no Ontario CWTD turbines for prefix {prefix} {model}".strip()
            for plant in plants:
                residual_rows.append(
                    {
                        "ID": plant["ID"],
                        "site_name": plant["site_name"],
                        "capacity_mw": plant["capacity_mw"],
                        "candidates": nearest(plant["capacity_mw"], missing),
                    }
                )
            continue
        # One geometry for the whole selection. Counts and the capacity check
        # are then scaled, so two plants on identical turbines keep one
        # per-turbine rating between them.
        n_turbines = len(turbines)
        # A model filter sums those turbines' rated kW, because the project
        # total includes the other models (Grand Valley phase 3). Otherwise
        # the project's stated total is the cross-check: derating means it is
        # not the sum of the ratings, and some ratings are ranges (Armow).
        if model:
            rated = pd.to_numeric(turbines["Turbine Rated Capacity (kW)"], errors="coerce")
            cwtd_mw = float(rated.sum()) / 1000.0
        else:
            totals = pd.to_numeric(turbines["Total Project Capacity (MW)"], errors="coerce")
            totals = totals.dropna().drop_duplicates()
            cwtd_mw = float(totals.sum()) if len(totals) else float("nan")
        height = pd.to_numeric(turbines["Hub Height (m)"], errors="coerce").mean()
        diameter = pd.to_numeric(turbines["Rotor Diameter (m)"], errors="coerce").mean()
        # mode() sorts ties, so a mixed project does not depend on row order.
        labels = (
            turbines["Manufacturer"].fillna("").astype(str).str.strip()
            + " "
            + turbines["Model"].fillna("").astype(str).str.strip()
        ).str.strip()
        labels = labels[labels != ""]
        true_model = "" if labels.empty else str(labels.mode().iat[0])
        lon = float(turbines["Longitude"].mean())
        lat = float(turbines["Latitude"].mean())
        share_base = sum(p["capacity_mw"] for p in plants if pd.notna(p["capacity_mw"]))
        for plant in plants:
            cap = plant["capacity_mw"]
            fraction = cap / share_base if share_base and pd.notna(cap) else float("nan")
            count = n_turbines * fraction
            share = cwtd_mw * fraction
            # A zero IESO capacity has no fractional gap to report.
            diff = abs(cap - share) / cap if cap and pd.notna(fraction) else float("nan")
            spec_rows.append(
                {
                    "ID": plant["ID"],
                    "lon": lon,
                    "lat": lat,
                    "height": height,
                    "diameter": diameter,
                    "n_turbines": count,
                    "true_model": true_model,
                    "cwtd_prefix": prefix,
                    "cwtd_model": model,
                    "cwtd_mw": share,
                    "capacity_diff": diff,
                }
            )

    by_id = {row["ID"]: row for row in spec_rows}
    fleet_ids = fleet["ID"].astype(str).str.strip()
    ordered = [by_id[plant_id] for plant_id in fleet_ids if plant_id in by_id]
    specs = pd.DataFrame(ordered, columns=_SPEC_COLUMNS)
    residual = pd.DataFrame(residual_rows, columns=_RESIDUAL_COLUMNS)
    return specs, residual


def build_on_metadata(
    fleet: pd.DataFrame,
    specs: pd.DataFrame,
    *,
    model: str,
) -> pd.DataFrame:
    """Emit the IESOOntarioSource metadata contract from a CWTD selection.

    ``specs`` is the frame :func:`select_cwtd_plants` returns. Every fleet
    plant must have a selection, and each selection's CWTD capacity must agree
    with the plant's IESO capacity within :data:`CAPACITY_MATCH_TOLERANCE`.
    Hub height, rotor, count and ``true_model`` come from the selection.
    ``height_source`` is ``cwtd``. ``model`` is the default curve, replaced by
    :func:`assign_curves_from_library` where the rotor and count can be matched.

    The capacity-factor denominator stays the fleet's maximum Available
    Capacity. The CWTD figure is not written as capacity.
    """
    from pyvwf.datasets.curve_assignment import assign_curves_from_library

    metadata = fleet.copy()
    metadata["ID"] = metadata["ID"].astype(str).str.strip()
    specs = specs.copy()
    if "capacity_diff" not in specs.columns:
        raise ValueError("CWTD specs have no capacity_diff column")
    if "ID" not in specs.columns:
        specs["ID"] = pd.Series(dtype=str)
    specs["ID"] = specs["ID"].astype(str).str.strip()

    missing = metadata.loc[~metadata["ID"].isin(set(specs["ID"])), "site_name"]
    if len(missing):
        raise ValueError(
            f"{len(missing)} Ontario wind plants have no CWTD selection: "
            f"{missing.tolist()[:10]}. Add them to "
            "configs/curation/ca_on_cwtd_projects.csv, or correct the prefix."
        )
    diff = pd.to_numeric(specs["capacity_diff"], errors="coerce")
    bad = specs.loc[diff.isna() | (diff > CAPACITY_MATCH_TOLERANCE)]
    if len(bad):
        detail = ", ".join(f"{row.ID} ({row.capacity_diff:.1%})" for row in bad.itertuples())
        raise ValueError(
            f"{len(bad)} Ontario wind plants differ from their CWTD capacity by more than "
            f"{CAPACITY_MATCH_TOLERANCE:.0%}: {detail}."
        )

    metadata = metadata.merge(
        specs[["ID", "lon", "lat", "height", "diameter", "n_turbines", "true_model"]],
        on="ID",
        how="left",
    )
    incomplete = metadata[
        metadata["lon"].isna()
        | metadata["lat"].isna()
        | metadata["height"].isna()
        | metadata["diameter"].isna()
        | metadata["n_turbines"].isna()
    ]
    if len(incomplete):
        raise ValueError(
            "CWTD selection is missing coordinates, hub height, rotor or count for "
            f"{incomplete['site_name'].tolist()[:10]}."
        )
    metadata["capacity"] = pd.to_numeric(metadata["capacity_mw"], errors="coerce") * 1000.0
    metadata["type"] = "onshore"
    metadata["height_source"] = "cwtd"
    metadata["model"] = model
    metadata["model_source"] = "default-uniform"
    metadata = assign_curves_from_library(metadata, fallback_model=model)
    return metadata[
        [
            "ID",
            "site_name",
            "lon",
            "lat",
            "height",
            "capacity",
            "model",
            "type",
            "height_source",
            "model_source",
            "true_model",
            "n_turbines",
            "diameter",
        ]
    ].reset_index(drop=True)
