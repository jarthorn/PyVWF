"""Transforms for building the Ontario (IESO) inputs from public reports.

Pure frame-to-frame logic for ``scripts/process/ieso_on.py``: melting the
monthly Generator Output and Capability CSVs into hourly rows, converting
Eastern civil time (with daylight saving) to UTC, computing monthly capacity
factors, and emitting the source metadata contract once coordinates are
joined from an external register.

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
- **Nameplate from Available Capacity.** For wind, IESO publishes Available
  Capacity (capability after outages and derates, before fuel) rather than
  Capability. The capacity-factor denominator is each plant's **maximum**
  Available Capacity over the processing window, converted to kW, not the
  hour's Available Capacity (which would absorb outages into the
  denominator). Output is operational metering, net of station use.
"""

from __future__ import annotations

from typing import cast

from collections.abc import Sequence
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

from pyvwf.datasets.gwpt import plant_key
from pyvwf.datasets.monthly import (  # noqa: F401 - re-exported names
    DEFAULT_MIN_COVERAGE,
    coverage_mean,
    empty_monthly,
    strip_commissioning_prefix,
    wide_monthly,
)

#: Zone of IESO Delivery Date + Hour N: Eastern civil time, with daylight saving.
ONTARIO_TIMEZONE = ZoneInfo("America/Toronto")

#: Words ignored when joining IESO generator names to GWPT project names.
IGNORED_NAME_WORDS = frozenset(
    {
        "WIND",
        "FARM",
        "ENERGY",
        "POWER",
        "PROJECT",
        "ONTARIO",
        "LP",
        "INC",
        "LTD",
        "LIMITED",
        "THE",
        "AND",
        "OF",
    }
)

#: Fractional capacity agreement required to confirm a GWPT name match.
CAPACITY_MATCH_TOLERANCE = 0.35

HOUR_COLS = [f"Hour {n}" for n in range(1, 25)]


def on_plant_key(name: str) -> str:
    """The Ontario join key: :func:`plant_key` with :data:`IGNORED_NAME_WORDS`."""
    return plant_key(name, IGNORED_NAME_WORDS)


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


def build_on_metadata(
    fleet: pd.DataFrame,
    coords: pd.DataFrame,
    *,
    height: float,
    model: str,
    exclude: Sequence[str] = (),
    specs: pd.DataFrame | None = None,
) -> pd.DataFrame:
    """Emit the IESOOntarioSource metadata contract from the fleet + coordinates.

    Coordinates are not in the IESO GOC files, so they are joined from
    ``coords`` (GWPT plus overrides). ``height``/``model`` are uniform
    defaults unless ``specs`` supplies rotor, count and hub height for
    :func:`assign_curves_from_library`.

    A plant that survives to here with no coordinate is a hard error.
    """
    from pyvwf.datasets.curve_assignment import assign_curves_from_library

    metadata = fleet.copy()
    metadata["ID"] = metadata["ID"].astype(str)
    coords = coords.copy()
    coords["ID"] = coords["ID"].astype(str)
    metadata = metadata.merge(coords[["ID", "lon", "lat"]], on="ID", how="left")

    uncoordinated = metadata[metadata["lon"].isna() | metadata["lat"].isna()]
    uncoordinated = uncoordinated[~uncoordinated["ID"].isin(set(exclude))]
    if len(uncoordinated):
        raise ValueError(
            f"{len(uncoordinated)} Ontario wind plants have no coordinate after the "
            f"GWPT join and are not in the exclude list: "
            f"{uncoordinated['site_name'].tolist()[:10]}. Add them to "
            "configs/curation/ca_on_coord_overrides.csv or the exclude list."
        )
    metadata = metadata[metadata["lon"].notna() & metadata["lat"].notna()].copy()
    metadata["capacity"] = pd.to_numeric(metadata["capacity_mw"], errors="coerce") * 1000.0
    metadata["type"] = "onshore"
    metadata["height"] = float(height)
    metadata["height_source"] = "default-uniform"
    metadata["model"] = model
    metadata["model_source"] = "default-uniform"
    metadata["true_model"] = ""
    metadata["n_turbines"] = np.nan
    metadata["diameter"] = np.nan

    if specs is not None and len(specs):
        plant_specs = specs.copy()
        plant_specs["ID"] = plant_specs["ID"].astype(str)
        for spec_column, metadata_column in (
            ("rotor_diameter_m", "diameter"),
            ("turbine_count", "n_turbines"),
            ("hub_height_m", "height"),
            ("model_string", "true_model"),
        ):
            if spec_column in plant_specs.columns:
                spec_by_id = plant_specs.set_index("ID")[spec_column]
                has_spec = metadata["ID"].isin(spec_by_id.index)
                metadata.loc[has_spec, metadata_column] = spec_by_id.reindex(
                    metadata.loc[has_spec, "ID"]
                ).to_numpy()
                if metadata_column == "height":
                    metadata.loc[has_spec, "height_source"] = "curated-specs"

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


def match_coordinates(fleet: pd.DataFrame, gwpt: pd.DataFrame, overrides: pd.DataFrame):
    """Match each plant to a GWPT farm for coordinates, confirmed by capacity.

    An override row wins. Otherwise an exact key match, then a substring match
    either way, accepted only when capacities agree within
    :data:`CAPACITY_MATCH_TOLERANCE`.

    Returns:
        ``(coords, residual)`` as for the Chile join.
    """
    override_lonlat = (
        dict(
            zip(
                overrides["ID"].astype(str),
                zip(overrides["lon"].astype(float), overrides["lat"].astype(float)),
            )
        )
        if len(overrides)
        else {}
    )
    matched_rows, residual_rows = [], []
    for f in fleet.itertuples():
        plant_id = str(f.ID)
        capacity_mw = cast(float, f.capacity_mw)
        name_key = on_plant_key(cast(str, f.site_name))
        if plant_id in override_lonlat:
            override_lon, override_lat = override_lonlat[plant_id]
            matched_rows.append((plant_id, override_lon, override_lat, "override"))
            continue
        candidates = gwpt[gwpt["norm"] == name_key]
        if not len(candidates):
            candidates = gwpt[
                gwpt["norm"].apply(lambda x: bool(x) and (x in name_key or name_key in x))
            ]
        if len(candidates) and pd.notna(capacity_mw):
            candidates = candidates.assign(
                dcap=(candidates["cap"] - capacity_mw).abs() / capacity_mw
            )
            best_match = candidates.nsmallest(1, "dcap").iloc[0]
            if best_match["dcap"] <= CAPACITY_MATCH_TOLERANCE:
                matched_rows.append(
                    (
                        plant_id,
                        best_match["Latitude"],
                        best_match["Longitude"],
                        best_match["Project Name"],
                    )
                )
                continue
        nearest_by_capacity = (
            gwpt.assign(dcap=(gwpt["cap"] - capacity_mw).abs()).nsmallest(3, "dcap")
            if pd.notna(capacity_mw)
            else gwpt.head(3)
        )
        residual_rows.append(
            {
                "ID": plant_id,
                "site_name": f.site_name,
                "capacity_mw": capacity_mw,
                "candidates": "; ".join(
                    f"{project['Project Name']} ({project['cap']}MW "
                    f"@{project['Latitude']:.3f},{project['Longitude']:.3f})"
                    for _, project in nearest_by_capacity.iterrows()
                ),
            }
        )
    coords = pd.DataFrame(matched_rows, columns=["ID", "lon", "lat", "gwpt_name"])
    residual = pd.DataFrame(residual_rows, columns=["ID", "site_name", "capacity_mw", "candidates"])
    return coords, residual
