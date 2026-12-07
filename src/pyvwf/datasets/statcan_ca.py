"""Statistics Canada generation and the Canadian Wind Turbine Database.

Frame-to-frame transforms for the Canada region. They select the monthly wind
series, turn a register row into a turbine the country-level path can
simulate, and divide provincial generation by the in-service ratings. Nothing
here reads or writes a file.

Cluster ids are the province order in :data:`PROVINCES`, starting at 1 for
British Columbia. The same id is written on a turbine and on its province's
observations. The country-level path reads that column and does not assign one.
"""

from __future__ import annotations

import calendar
import numbers
import re
from pathlib import Path

import pandas as pd

from pyvwf.time_utils import commissioned_by

#: Province order already used for the provincial region codes. The cluster
#: id is the position in this tuple, starting at 1.
PROVINCES: tuple[str, ...] = (
    "British Columbia",
    "Alberta",
    "Saskatchewan",
    "Manitoba",
    "Ontario",
    "Quebec",
    "New Brunswick",
    "Nova Scotia",
    "Prince Edward Island",
    "Newfoundland and Labrador",
)

#: Named so a territory is dropped rather than treated as an unknown province.
TERRITORIES: frozenset[str] = frozenset({"Yukon", "Northwest Territories", "Nunavut"})

#: The Canada total is the provinces plus the territories. It is not a
#: provincial measurement and not the national series.
DROPPED_GEO: frozenset[str] = TERRITORIES | {"Canada"}

#: Turbines north of the shared ERA5 box. The edge itself stays in.
LATITUDE_MAX = 60.0

PRODUCER_CLASS = "Total all classes of electricity producer"
GENERATION_TYPE = "Wind power turbine"
GENERATION_UOM = "Megawatt hours"
SCALAR_UNITS = "units"

#: Statuses that publish no VALUE. The month stays missing.
MISSING_STATUS = frozenset({"x", ".."})

_CLUSTER_OF = {name: index + 1 for index, name in enumerate(PROVINCES)}
_SPAN = re.compile(r"(\d+(?:\.\d+)?)\s*[-/]\s*(\d+(?:\.\d+)?)")

_REGISTER_COLUMNS = (
    "Province_Territory",
    "Turbine Identifier",
    "Turbine Number",
    "Turbine Rated Capacity (kW)",
    "Rotor Diameter (m)",
    "Hub Height (m)",
    "Manufacturer",
    "Model",
    "Commissioning",
    "Latitude",
    "Longitude",
)

_GENERATION_COLUMNS = (
    "REF_DATE",
    "GEO",
    "Class of electricity producer",
    "Type of electricity generation",
    "UOM",
    "SCALAR_FACTOR",
    "VALUE",
    "STATUS",
)


def commissioning_year(value: object) -> int:
    """The year a turbine counts as in service.

    A single year counts for the whole of that year and after. A span such as
    ``2019/2021`` counts from its later year: the register records the period
    over which the turbine was completed, and the later year is the complete
    one. A missing or unparseable value is refused here. The simulation filter
    would otherwise leave the turbine out of every year without saying so.

    Raises:
        ValueError: If ``value`` is missing or not a year or a year span.
    """
    if _is_missing(value):
        raise ValueError(f"missing commissioning year: {value!r}")
    if isinstance(value, bool):
        raise ValueError(f"commissioning year is not a year: {value!r}")
    if isinstance(value, numbers.Real):
        year = float(value)
        if not year.is_integer():
            raise ValueError(f"commissioning year is not a whole year: {value!r}")
        return _checked_year(int(year))
    text = str(value).strip()
    single = re.fullmatch(r"(\d{4})", text)
    if single is not None:
        return _checked_year(int(single.group(1)))
    span = re.fullmatch(r"(\d{4})\s*/\s*(\d{4})", text)
    if span is not None:
        return _checked_year(max(int(span.group(1)), int(span.group(2))))
    raise ValueError(f"commissioning year is not a year or a year span: {value!r}")


def register_quantity(value: object) -> float:
    """A register measurement, in the column's own units.

    A single number is that number. A span such as ``1800-2300`` or
    ``1815/1950`` is two figures the register did not assign to this turbine,
    so the turbine is given their mean. The province sum is then the sum of
    an even split between the two ends, which is what the cell supports. The
    note that says how many turbines sit at each end is not a column, and is
    not read.

    Zero is kept. A decommissioned turbine is stored at 0 kW, and the original
    rating sits in a note rather than in the rating column.

    Raises:
        ValueError: If ``value`` is missing, negative, or not a number or a span.
    """
    if _is_missing(value) or isinstance(value, bool):
        raise ValueError(f"register value is not a number or a span: {value!r}")
    if isinstance(value, numbers.Real):
        quantity = float(value)
    else:
        text = str(value).strip().replace(",", "")
        span = _SPAN.fullmatch(text)
        if span is not None:
            quantity = (float(span.group(1)) + float(span.group(2))) / 2.0
        elif re.fullmatch(r"\d+(?:\.\d+)?", text):
            quantity = float(text)
        else:
            raise ValueError(f"register value is not a number or a span: {value!r}")
    if quantity < 0:
        raise ValueError(f"register value is negative: {value!r}")
    return quantity


def filter_generation(frame: pd.DataFrame) -> pd.DataFrame:
    """The provincial wind series, one row per province-month.

    Keeps total producer class and wind. Any other unit, or a scalar factor
    other than ``units``, fails: a different unit would rescale every capacity
    factor. Canada and the territories are dropped. A geography that is
    neither a province nor one of those is refused. A status of ``x`` or
    ``..`` leaves the generation missing. It is not filled with zero.

    Returns:
        Columns ``year``, ``month``, ``cluster`` and ``mwh``. ``mwh`` is
        missing where the status says the month was not published.

    Raises:
        ValueError: If a required column is absent, the unit or scalar is
            wrong, a geography is unknown, a date is not ``YYYY-MM``, or a
            province-month is repeated.
    """
    _require(frame, _GENERATION_COLUMNS, "generation table")
    kept = frame.loc[
        (frame["Class of electricity producer"].astype(str).str.strip() == PRODUCER_CLASS)
        & (frame["Type of electricity generation"].astype(str).str.strip() == GENERATION_TYPE)
    ].copy()

    units = kept["UOM"].astype(str).str.strip()
    wrong_units = sorted(set(units) - {GENERATION_UOM})
    if wrong_units:
        raise ValueError(f"generation unit must be {GENERATION_UOM!r}, got {wrong_units}")
    scalars = kept["SCALAR_FACTOR"].astype(str).str.strip()
    wrong_scalars = sorted(set(scalars) - {SCALAR_UNITS})
    if wrong_scalars:
        raise ValueError(f"SCALAR_FACTOR must be {SCALAR_UNITS!r}, got {wrong_scalars}")

    geo = kept["GEO"].astype(str).str.strip()
    unknown = sorted(set(geo) - set(PROVINCES) - DROPPED_GEO)
    if unknown:
        raise ValueError(f"geography outside the ten provinces: {unknown}")
    kept = kept.loc[geo.isin(PROVINCES)].copy()
    geo = geo.loc[kept.index]

    status = kept["STATUS"].fillna("").astype(str).str.strip()
    mwh = pd.to_numeric(kept["VALUE"], errors="coerce")
    mwh = mwh.mask(status.isin(MISSING_STATUS))
    when = pd.to_datetime(kept["REF_DATE"], format="%Y-%m", errors="coerce")
    if when.isna().any():
        raise ValueError("REF_DATE must be YYYY-MM")

    out = pd.DataFrame(
        {
            "year": when.dt.year.astype(int).to_numpy(),
            "month": when.dt.month.astype(int).to_numpy(),
            "cluster": geo.map(_CLUSTER_OF).astype(int).to_numpy(),
            "mwh": mwh.to_numpy(),
        }
    )
    if out.duplicated(["cluster", "year", "month"]).any():
        raise ValueError("more than one generation row for a province-month")
    return out.reset_index(drop=True)


_OVERRIDE_COLUMNS = ("Project Name", "GEO", "commissioning_month", "note", "source_url")


def load_commissioning_overrides(path: Path) -> pd.DataFrame:
    """Curated commissioning months, one project phase per row.

    The table is ``configs/curation/ca_commissioning_months.csv``.
    ``Project Name`` is the register column of that name. Phases of one
    development share a turbine-identifier prefix and commission in different
    years, so the name is the phase and the prefix is not. ``GEO`` is the
    ``GEO`` column of the Statistics Canada tables. The month replaces the
    register date for every turbine of that name in that province. ``note``
    and ``source_url`` say why.

    Raises:
        FileNotFoundError: If ``path`` is not a file.
        ValueError: If a column is missing, a month is not ``YYYY-MM``, a
            project name or ``GEO`` is blank, ``GEO`` is not a province or
            territory, a name is repeated in one ``GEO``, or a note or
            source is blank.
    """
    if not path.is_file():
        raise FileNotFoundError(f"commissioning overrides not found at {path}")
    override_table = pd.read_csv(path, dtype=str)
    parsed_commissioning_month = _validate_commissioning_overrides(path, override_table)
    override_table["commissioning_year"] = parsed_commissioning_month.dt.year.astype(int)
    override_table["month"] = parsed_commissioning_month.dt.month.astype(int)
    return override_table.reset_index(drop=True)


def _validate_commissioning_overrides(path: Path, override_table: pd.DataFrame) -> pd.Series:
    missing_columns = [name for name in _OVERRIDE_COLUMNS if name not in override_table.columns]
    if missing_columns:
        raise ValueError(f"{path} is missing {missing_columns}")
    for column in _OVERRIDE_COLUMNS:
        override_table[column] = override_table[column].fillna("").astype(str).str.strip()
    if override_table["Project Name"].eq("").any():
        raise ValueError(f"{path} has a row without a project name")
    if override_table["GEO"].eq("").any():
        raise ValueError(f"{path} has a row without a GEO")
    unknown_geo = sorted(set(override_table["GEO"]) - set(PROVINCES) - TERRITORIES)
    if unknown_geo:
        raise ValueError(f"{path} GEO is not a province or territory: {unknown_geo}")
    if override_table["note"].eq("").any() or override_table["source_url"].eq("").any():
        raise ValueError(f"{path} has a row without a note or a source_url")
    repeated = override_table.loc[
        override_table.duplicated(["Project Name", "GEO"]), ["Project Name", "GEO"]
    ]
    if len(repeated):
        pairs = [
            f"{project} in {geo}"
            for project, geo in zip(repeated["Project Name"], repeated["GEO"], strict=True)
        ]
        raise ValueError(f"{path} repeats {pairs}")
    parsed_commissioning_month = pd.to_datetime(
        override_table["commissioning_month"], format="%Y-%m", errors="coerce"
    )
    if parsed_commissioning_month.isna().any():
        bad = override_table.loc[parsed_commissioning_month.isna(), "commissioning_month"].tolist()
        raise ValueError(f"{path} has a commissioning month that is not YYYY-MM: {bad}")
    return parsed_commissioning_month


def gap_within_tolerance(
    register_kw: float,
    reference_kw: float,
    waived_kw: float,
    *,
    tolerance: float = 0.10,
) -> bool:
    """Whether a province-year survives the capacity audit.

    ``waived_kw`` is the rating of projects whose commissioning month was
    curated. The annual survey can book such a project in the wrong year, so
    that rating may explain the gap. The gap that remains is still held to
    ``tolerance`` of the reference. A zero waiver is the plain comparison.

    Raises:
        ValueError: If ``reference_kw`` is not positive or ``waived_kw`` is
            negative.
    """
    if reference_kw <= 0:
        raise ValueError("capacity reference must be positive")
    if waived_kw < 0:
        raise ValueError("waived capacity must not be negative")
    residual = abs(float(register_kw) - float(reference_kw)) - float(waived_kw)
    if residual < 0:
        residual = 0.0
    return residual <= tolerance * float(reference_kw)


def curated_capacity(fleet: pd.DataFrame, year: int) -> float:
    """Rating whose curated month falls in ``year`` or the following year.

    The following year is a survey that counted the project one year early.
    The commissioning year is a survey that counted the whole of a partial
    year. A fleet with no ``commissioning_month`` waives nothing.
    """
    if "commissioning_month" not in fleet.columns:
        return 0.0
    month = pd.to_numeric(fleet["commissioning_month"], errors="coerce")
    years = pd.to_numeric(fleet["commissioning_year"], errors="coerce")
    hit = month.notna() & years.isin([int(year), int(year) + 1])
    return float(fleet.loc[hit, "capacity"].sum())


def fleet_from_register(
    turbines: pd.DataFrame, overrides: pd.DataFrame | None = None
) -> pd.DataFrame:
    """The ten provinces' turbines, one row per turbine.

    Territories are dropped. A turbine at latitude above :data:`LATITUDE_MAX`
    is dropped, because it sits north of the shared ERA5 box and the run does
    not extrapolate. A province outside the ten fails, and no row is written
    without a cluster. ``ID`` joins the cluster, the turbine identifier and
    the turbine number: the identifier repeats across provinces, and a few
    repeat within a province at different turbine numbers.

    ``capacity`` is the turbine rating in kW. ``Total Project Capacity (MW)``
    is not read. It can disagree with the sum of ratings because of derating,
    and it is repeated on every turbine of a project.

    ``overrides`` is the frame :func:`load_commissioning_overrides` returns.
    A row's month replaces the register date for turbines of that
    ``Project Name`` in that ``GEO``. Another phase, sharing the identifier
    prefix but not the name, keeps the year on its own row. Every turbine is
    written with ``commissioning_month``, empty where the register's year
    stands.

    Raises:
        ValueError: If a required column is missing, a province is unknown,
            a kept measurement does not parse, an ID is repeated, or an
            override matches no kept turbine of that name in its ``GEO``.
    """
    _require(turbines, _REGISTER_COLUMNS, "turbine register")
    frame = turbines.copy()
    lat = pd.to_numeric(frame["Latitude"], errors="coerce")
    lon = pd.to_numeric(frame["Longitude"], errors="coerce")
    if lat.isna().any() or lon.isna().any():
        raise ValueError("turbine register has a missing latitude or longitude")

    province = frame["Province_Territory"].astype(str).str.strip()
    unknown = sorted(set(province) - set(PROVINCES) - TERRITORIES)
    if unknown:
        raise ValueError(f"province outside the ten: {unknown}")
    keep = province.isin(PROVINCES) & (lat <= LATITUDE_MAX)
    frame = frame.loc[keep].copy()
    province = province.loc[frame.index]
    lat = lat.loc[frame.index]
    lon = lon.loc[frame.index]

    capacity = _parsed(frame["Turbine Rated Capacity (kW)"], register_quantity)
    height = _parsed(frame["Hub Height (m)"], register_quantity)
    diameter = _parsed(frame["Rotor Diameter (m)"], register_quantity)
    commissioned = _parsed(frame["Commissioning"], commissioning_year).astype(int)
    if (height <= 1).any():
        raise ValueError("hub height must be greater than 1 m")

    number = pd.to_numeric(frame["Turbine Number"], errors="coerce")
    identifier = frame["Turbine Identifier"].astype(str).str.strip()
    if number.isna().any() or identifier.eq("").any():
        raise ValueError("turbine register has a row without an identifier or turbine number")
    cluster = province.map(_CLUSTER_OF).astype(int)
    identity = cluster.astype(str) + "-" + identifier + "-" + number.astype(int).astype(str)
    if identity.duplicated().any():
        repeated = identity.loc[identity.duplicated()].head(5).tolist()
        raise ValueError(f"turbine identifiers are not unique: {repeated}")

    # Phases share an identifier prefix and commission in different years, so
    # the override names the phase. Each turbine then keeps the year on its
    # own row, which is what the in-service filter reads.
    months = pd.Series(pd.NA, index=frame.index, dtype="Int64")
    if overrides is not None and len(overrides):
        _require(frame, ("Project Name",), "turbine register")
        _require(
            overrides,
            ("Project Name", "GEO", "commissioning_year", "month"),
            "commissioning overrides",
        )
        project_name = frame["Project Name"].astype(str).str.strip()
        projects = overrides["Project Name"].astype(str)
        geos = overrides["GEO"].astype(str)
        years = overrides["commissioning_year"].astype(int)
        override_months = overrides["month"].astype(int)
        for name, geo, year, month in zip(projects, geos, years, override_months, strict=True):
            hit = project_name.eq(name) & province.eq(geo)
            if not bool(hit.any()):
                raise ValueError(f"project {name} in {geo} matches no kept turbine")
            commissioned.loc[hit] = int(year)
            months.loc[hit] = int(month)

    manufacturer = frame["Manufacturer"].fillna("").astype(str).str.strip()
    model_name = frame["Model"].fillna("").astype(str).str.strip()
    out = pd.DataFrame(
        {
            "ID": identity.to_numpy(),
            "lon": lon.to_numpy(),
            "lat": lat.to_numpy(),
            "height": height.to_numpy(),
            "capacity": capacity.to_numpy(),
            "type": "onshore",
            "cluster": cluster.to_numpy(),
            "commissioning_year": commissioned.to_numpy(),
            "commissioning_month": months.to_numpy(),
            "diameter": diameter.to_numpy(),
            "n_turbines": 1,
            "true_model": (manufacturer + " " + model_name).str.strip().to_numpy(),
        }
    )
    return out.reset_index(drop=True)


def monthly_capacity_factor(
    generation: pd.DataFrame,
    fleet: pd.DataFrame,
    year_start: int,
    year_end: int,
) -> pd.DataFrame:
    """Monthly capacity factor per province.

    The denominator for a province-month is the sum of turbine ratings, in
    that province, that are in service that month, times the hours in the
    calendar month. A commissioning year with no month counts for the whole
    of that year. A commissioning month counts from that month. Generation
    with a missing status stays a missing capacity factor. It is not filled
    with zero. A positive generation where no turbine is in service is
    refused: the ratio would be undefined.

    Args:
        generation: The published table, as :func:`filter_generation` reads it.
        fleet: Turbines from :func:`fleet_from_register`.
        year_start: First calendar year, inclusive.
        year_end: Last calendar year, inclusive.

    Returns:
        DatetimeIndexed at the first of each month, with ``capacity_factor``
        and ``cluster``. One row per published province-month in the window.
    """
    _require(fleet, ("cluster", "commissioning_year", "capacity"), "fleet")
    selected = filter_generation(generation)
    selected = selected.loc[
        (selected["year"] >= int(year_start)) & (selected["year"] <= int(year_end))
    ].copy()

    month_known = fleet["commissioning_month"] if "commissioning_month" in fleet.columns else None
    pieces = []
    for year in range(int(year_start), int(year_end) + 1):
        for month in range(1, 13):
            in_service = fleet.loc[
                commissioned_by(fleet["commissioning_year"], year, month, month_known).to_numpy()
            ]
            summed = in_service.groupby("cluster")["capacity"].sum()
            pieces.append(
                pd.DataFrame(
                    {
                        "year": year,
                        "month": month,
                        "cluster": summed.index.astype(int),
                        "kw": summed.to_numpy(),
                    }
                )
            )
    capacity = (
        pd.concat(pieces, ignore_index=True)
        if pieces
        else pd.DataFrame(columns=["year", "month", "cluster", "kw"])
    )
    merged = selected.merge(capacity, on=["year", "month", "cluster"], how="left")
    merged["kw"] = merged["kw"].fillna(0.0)
    hours = [
        calendar.monthrange(int(year), int(month))[1] * 24
        for year, month in zip(merged["year"], merged["month"], strict=True)
    ]
    possible = merged["kw"] / 1000.0 * pd.Series(hours, index=merged.index)
    published = merged["mwh"].notna()
    broken = published & (merged["mwh"] != 0) & (merged["kw"] <= 0)
    if broken.any():
        raise ValueError(
            "generation is present where no turbine is in service: "
            f"{int(broken.sum())} province-months"
        )
    factor = pd.Series(float("nan"), index=merged.index, dtype="float64")
    usable = published & (merged["kw"] > 0)
    factor.loc[usable] = merged.loc[usable, "mwh"].to_numpy() / possible.loc[usable].to_numpy()

    out = pd.DataFrame(
        {
            "time": pd.to_datetime({"year": merged["year"], "month": merged["month"], "day": 1}),
            "capacity_factor": factor.to_numpy(),
            "cluster": merged["cluster"].astype(int).to_numpy(),
        }
    )
    out = out.sort_values(["time", "cluster"]).set_index("time")
    out.index.name = "time"
    return out


def require_province_clusters(fleet: pd.DataFrame, observations: pd.DataFrame) -> None:
    """Refuse a fleet or a series that is not the ten provinces.

    The region's cluster count is 1 or 10, and 10 is these provinces. A
    missing province would change that count after the files were written.

    Raises:
        ValueError: If either frame's clusters are not 1 through 10.
    """
    expected = set(range(1, len(PROVINCES) + 1))
    if "cluster" not in fleet.columns or "cluster" not in observations.columns:
        raise ValueError("fleet and observations both need a cluster column")
    got_fleet = {int(cluster) for cluster in fleet["cluster"]}
    got_obs = {int(cluster) for cluster in observations["cluster"]}
    problems = []
    if got_fleet != expected:
        problems.append(f"fleet clusters {sorted(got_fleet)}")
    if got_obs != expected:
        problems.append(f"observation clusters {sorted(got_obs)}")
    if problems:
        raise ValueError("the ten provinces are clusters 1 to 10; " + "; ".join(problems))


def _checked_year(year: int) -> int:
    if not 1900 <= year <= 2100:
        raise ValueError(f"commissioning year {year} is outside 1900-2100")
    return year


def _is_missing(value: object) -> bool:
    if isinstance(value, str):
        return value.strip() == ""
    return bool(pd.isna(value))


def _parsed(series: pd.Series, parse) -> pd.Series:
    values = []
    bad: list[str] = []
    for raw in series.tolist():
        try:
            values.append(parse(raw))
        except ValueError:
            bad.append(repr(raw))
    if bad:
        raise ValueError(f"{series.name}: {len(bad)} value(s) are not usable, including {bad[:5]}")
    return pd.Series(values, index=series.index)


def _require(frame: pd.DataFrame, columns, where: str) -> None:
    missing = [column for column in columns if column not in frame.columns]
    if missing:
        raise ValueError(f"{where} is missing columns {missing}")
