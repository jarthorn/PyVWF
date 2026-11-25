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
ONTARIO = ZoneInfo("America/Toronto")

#: Words ignored when joining IESO generator names to GWPT project names.
DROP_ON = frozenset(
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
CAP_TOL = 0.35

HOUR_COLS = [f"Hour {n}" for n in range(1, 25)]


def on_plant_key(name: str) -> str:
    """The Ontario join key: :func:`plant_key` with :data:`DROP_ON`."""
    return plant_key(name, DROP_ON)


def local_to_utc(timestamps: pd.Series) -> pd.Series:
    """Convert naive Eastern civil timestamps to naive UTC.

    An hour the clocks skipped becomes NaT, for the caller to drop. The hour
    the clocks repeat is read as its first, daylight-saving occurrence.

    Raises:
        ValueError: If the timestamps are already timezone-aware.
    """
    ts = pd.to_datetime(timestamps)
    if getattr(ts.dt, "tz", None) is not None:
        raise ValueError(
            "IESO timestamps must be naive Eastern civil time; got timezone-aware input"
        )
    first = np.ones(len(ts), dtype=bool)
    local = ts.dt.tz_localize(ONTARIO, ambiguous=first, nonexistent="NaT")
    return local.dt.tz_convert("UTC").dt.tz_localize(None)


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
    wind = month[month["Fuel Type"].astype(str).str.strip().str.upper() == "WIND"].copy()
    if wind.empty:
        return pd.DataFrame(columns=["ID", "timestamp", "output_mw", "available_mw"])

    id_col = wind["Generator"].astype(str).str.strip()
    date = pd.to_datetime(wind["Delivery Date"])
    meas = wind["Measurement"].astype(str).str.strip()
    hours = wind[HOUR_COLS].apply(pd.to_numeric, errors="coerce")

    pieces = []
    for label, value_name in (("Output", "output_mw"), ("Available Capacity", "available_mw")):
        block = wind.loc[meas == label, HOUR_COLS]
        if block.empty:
            continue
        long = block.copy()
        long["ID"] = id_col.loc[block.index]
        long["date"] = date.loc[block.index]
        melted = long.melt(id_vars=["ID", "date"], value_vars=HOUR_COLS, var_name="hour_label")
        melted["hour"] = melted["hour_label"].str.replace("Hour ", "", regex=False).astype(int)
        # Hour 1 = 00:00 on the delivery date (elapsed hours from local midnight).
        melted["timestamp"] = melted["date"] + pd.to_timedelta(melted["hour"] - 1, unit="h")
        melted = melted.rename(columns={"value": value_name})
        pieces.append(melted[["ID", "timestamp", value_name]])

    if len(pieces) != 2:
        return pd.DataFrame(columns=["ID", "timestamp", "output_mw", "available_mw"])

    out = pieces[0].merge(pieces[1], on=["ID", "timestamp"], how="inner")
    out = out[out["output_mw"].notna() & out["available_mw"].notna()].copy()
    return out.reset_index(drop=True)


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
        .assign(site_name=lambda d: d["ID"])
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
    frame = hourly.merge(fleet[["ID", "capacity_mw"]], on="ID", how="inner")
    cap = pd.to_numeric(frame["capacity_mw"], errors="coerce")
    frame = frame[cap.notna() & (cap > 0)].copy()
    frame["cf"] = pd.to_numeric(frame["output_mw"], errors="coerce") / cap.loc[frame.index]
    frame["timestamp"] = local_to_utc(frame["timestamp"])
    frame = frame.dropna(subset=["timestamp"])
    frame["year"] = frame["timestamp"].dt.year
    frame["month"] = frame["timestamp"].dt.month
    frame = frame[(frame["year"] >= int(year_start)) & (frame["year"] <= int(year_end))]
    if frame.empty:
        return empty_monthly()
    return wide_monthly(coverage_mean(frame, samples_per_day=24, min_coverage=min_coverage))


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

    md = fleet.copy()
    md["ID"] = md["ID"].astype(str)
    coords = coords.copy()
    coords["ID"] = coords["ID"].astype(str)
    md = md.merge(coords[["ID", "lon", "lat"]], on="ID", how="left")

    missing = md[md["lon"].isna() | md["lat"].isna()]
    missing = missing[~missing["ID"].isin(set(exclude))]
    if len(missing):
        raise ValueError(
            f"{len(missing)} Ontario wind plants have no coordinate after the "
            f"GWPT join and are not in the exclude list: "
            f"{missing['site_name'].tolist()[:10]}. Add them to "
            "configs/curation/ca_on_coord_overrides.csv or the exclude list."
        )
    md = md[md["lon"].notna() & md["lat"].notna()].copy()
    md["capacity"] = pd.to_numeric(md["capacity_mw"], errors="coerce") * 1000.0
    md["type"] = "onshore"
    md["height"] = float(height)
    md["height_source"] = "default-uniform"
    md["model"] = model
    md["model_source"] = "default-uniform"
    md["true_model"] = ""
    md["n_turbines"] = np.nan
    md["diameter"] = np.nan

    if specs is not None and len(specs):
        s = specs.copy()
        s["ID"] = s["ID"].astype(str)
        for col, dest in (
            ("rotor_diameter_m", "diameter"),
            ("turbine_count", "n_turbines"),
            ("hub_height_m", "height"),
            ("model_string", "true_model"),
        ):
            if col in s.columns:
                lut = s.set_index("ID")[col]
                hit = md["ID"].isin(lut.index)
                md.loc[hit, dest] = lut.reindex(md.loc[hit, "ID"]).to_numpy()
                if dest == "height":
                    md.loc[hit, "height_source"] = "curated-specs"

    md = assign_curves_from_library(md, fallback_model=model)
    return md[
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


def match_coordinates(fleet: pd.DataFrame, g: pd.DataFrame, overrides: pd.DataFrame):
    """Match each plant to a GWPT farm for coordinates, confirmed by capacity.

    An override row wins. Otherwise an exact key match, then a substring match
    either way, accepted only when capacities agree within :data:`CAP_TOL`.

    Returns:
        ``(coords, residual)`` as for the Chile join.
    """
    ov = (
        dict(
            zip(
                overrides["ID"].astype(str),
                zip(overrides["lon"].astype(float), overrides["lat"].astype(float)),
            )
        )
        if len(overrides)
        else {}
    )
    rows, residual = [], []
    for f in fleet.itertuples():
        fid, cap, nm = str(f.ID), cast(float, f.capacity_mw), on_plant_key(cast(str, f.site_name))
        if fid in ov:
            rows.append((fid, ov[fid][0], ov[fid][1], "override"))
            continue
        cand = g[g["norm"] == nm]
        if not len(cand):
            cand = g[g["norm"].apply(lambda x: bool(x) and (x in nm or nm in x))]
        if len(cand) and pd.notna(cap):
            cand = cand.assign(dcap=(cand["cap"] - cap).abs() / cap)
            best = cand.nsmallest(1, "dcap").iloc[0]
            if best["dcap"] <= CAP_TOL:
                rows.append((fid, best["Latitude"], best["Longitude"], best["Project Name"]))
                continue
        top = (
            g.assign(dcap=(g["cap"] - cap).abs()).nsmallest(3, "dcap")
            if pd.notna(cap)
            else g.head(3)
        )
        residual.append(
            {
                "ID": fid,
                "site_name": f.site_name,
                "capacity_mw": cap,
                "candidates": "; ".join(
                    f"{r['Project Name']} ({r['cap']}MW @{r['Latitude']:.3f},{r['Longitude']:.3f})"
                    for _, r in top.iterrows()
                ),
            }
        )
    coords = pd.DataFrame(rows, columns=["ID", "lon", "lat", "gwpt_name"])
    residual_df = pd.DataFrame(residual, columns=["ID", "site_name", "capacity_mw", "candidates"])
    return coords, residual_df
