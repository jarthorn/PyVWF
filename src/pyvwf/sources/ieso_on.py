"""Plant-level observation source for Ontario (IESO public reports).

The unit of observation is the **plant** (``obs_unit = "plant"``): IESO's
Generator Output and Capability report covers facilities of 20 MW or greater.
The processing step reduces the hourly series to monthly capacity factors:
the same design as the CL (plant), US (plant), and NZ (farm) adapters, where
the mechanical ``obs_level`` stays ``"turbine"``.

Decisions baked into the finalisation, documented in the region config:

- **UTC bins from Eastern civil time.** IESO publishes hourly data in
  ``America/Toronto`` clock time, with daylight saving; the processing step
  converts to UTC before binning: ``time_convention = "utc-monthly-bins"``.
- **Nameplate from max Available Capacity.** Monthly CF uses each plant's
  maximum Available Capacity over the window as the denominator.
- **Metadata from the generation stream and the CWTD.** IESO rows carry the
  generator name and Available Capacity. Coordinates, hub height, rotor,
  turbine count and ``true_model`` come from the Canadian Wind Turbine
  Database, through ``configs/curation/ca_on_cwtd_projects.csv``.
"""

from __future__ import annotations

from typing import ClassVar

import pandas as pd

from pyvwf.config import PyVWFPaths
from pyvwf.sources.base import METADATA_COLUMNS, ObsLevel, ObservationSource, require_columns
from pyvwf.sources.registry import register

#: Training window used when no explicit year range is requested. Matches the
#: region config (2020-2023 train, 2024 held out).
DEFAULT_TRAIN_YEARS: tuple[int, int] = (2020, 2023)


@register
class IESOOntarioSource(ObservationSource):
    """Per-plant monthly capacity factors for Ontario.

    Reads pre-processed files from ``input/observations/turbine/CA-ON/``
    (built by ``scripts/process/ieso_on.py``):

    ``ca_on_md.csv``
        Plant metadata: ``ID`` (IESO Generator name), ``lon``, ``lat``,
        ``height``, ``capacity`` (kW), ``model``, ``type``, plus provenance.
    ``ca_on_obs.csv``
        Monthly observations, wide: ``ID``, ``year``, ``obs_1``..``obs_12``.
    """

    name: ClassVar[str] = "ieso-on"
    obs_level: ClassVar[ObsLevel] = "turbine"  # mechanical contract; obs_unit is "plant"
    countries: ClassVar[tuple[str, ...]] = ("CA-ON",)

    def __init__(self, country: str = "CA-ON") -> None:
        country = country.upper()
        if country not in self.countries:
            raise ValueError(f"{type(self).__name__} supports {self.countries}, got {country!r}")
        self.country: str = country

    @property
    def default_train_years(self) -> tuple[int, int]:
        """Inclusive training window."""
        return DEFAULT_TRAIN_YEARS

    def _data_dir(self):
        return PyVWFPaths.TURBINE_DATA / "CA-ON"

    def load_metadata(self) -> pd.DataFrame:
        path = self._data_dir() / "ca_on_md.csv"
        if not path.is_file():
            raise FileNotFoundError(
                f"IESO-ON plant metadata not found at {path}. This adapter reads "
                "pre-processed files; see the class docstring for the schema "
                "(data acquisition is a user-executed step: docs/runbooks/ca_on.md)."
            )
        meta = pd.read_csv(path)
        require_columns(meta, METADATA_COLUMNS, path)
        meta["ID"] = meta["ID"].astype(str)
        if "type" not in meta.columns:
            meta["type"] = "onshore"
        return meta

    def load_observations(
        self,
        year_start: int | None = None,
        year_end: int | None = None,
    ) -> pd.DataFrame:
        """Monthly capacity factors from the pre-processed wide frame."""
        if year_start is None or year_end is None:
            year_start, year_end = self.default_train_years

        path = self._data_dir() / "ca_on_obs.csv"
        if not path.is_file():
            raise FileNotFoundError(
                f"IESO-ON observations not found at {path}. "
                "Run scripts/process/ieso_on.py first (docs/runbooks/ca_on.md)."
            )
        obs = pd.read_csv(path)
        obs["ID"] = obs["ID"].astype(str)
        years = obs["year"].astype(int)
        return obs[(years >= int(year_start)) & (years <= int(year_end))].reset_index(drop=True)
