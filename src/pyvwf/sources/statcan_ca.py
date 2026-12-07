"""Country-level observations for the ten Canadian provinces.

The fleet is the turbines of the Canadian Wind Turbine Database, one row per
turbine, not a grid of representative points. Observations are one monthly
series per province. Both files carry ``cluster``, the province id, and the
country-level path reads it. A fleet file without that column is refused. An
observation file without it is one national series.

Train and test are different files, so the driver builds one adapter per
split. The files are what hold the window: a year that is not in the file is
not read, including years the ERA5 archive happens to contain.

The generation series is already monthly, in calendar months. Simulated
capacity factors are UTC month bins. The two differ by the offset at each
edge, a few hours of a month.
"""

from __future__ import annotations

from pathlib import Path
from typing import ClassVar, Literal

import pandas as pd

from pyvwf.config import PyVWFPaths, country_obs_stem
from pyvwf.datasets.eia_us import bin_hub_heights
from pyvwf.loaders.country_obs_checks import CountryObsReport, check_country_cf
from pyvwf.sources.base import METADATA_COLUMNS, ObsLevel, ObservationSource, require_columns
from pyvwf.sources.registry import register

Split = Literal["train", "test"]


@register
class StatcanCaSource(ObservationSource):
    """Provincial monthly capacity factors and the register fleet for Canada.

    Reads the files ``scripts/process/statcan_ca.py`` writes under
    ``observations/country/ca/``:

    ``ca_md.csv``
        One turbine per row, including ``cluster`` and ``commissioning_year``.
        ``commissioning_month`` is set where a curated month replaced the
        register year. Hub height is snapped to the nearest 10 m when the
        fleet is loaded. The file itself is left as the register wrote it.
    ``ca_train_<start>_<end>.csv`` and ``ca_test_<year>.csv``
        ``capacity_factor`` and ``cluster``, indexed by month.
    """

    name: ClassVar[str] = "statcan-ca"
    obs_level: ClassVar[ObsLevel] = "country"
    countries: ClassVar[tuple[str, ...]] = ()

    def __init__(
        self,
        country: str,
        split: Split,
        train_years: tuple[int, int],
        test_year: int,
        data_dir: str | Path | None = None,
    ) -> None:
        if country.upper() != "CA":
            raise ValueError(f"StatcanCaSource supports 'CA', got {country!r}")
        if split not in ("train", "test"):
            raise ValueError(f"split must be 'train' or 'test', got {split!r}")
        self.country = "CA"
        self.split: Split = split
        self.train_years = (int(train_years[0]), int(train_years[1]))
        self.test_year = int(test_year)
        root = Path(data_dir) if data_dir is not None else PyVWFPaths.COUNTRY_LEVEL_DATA
        self._dir = root / "ca"
        #: Set when a file without ``cluster`` is loaded. A per-province file
        #: is checked one province at a time, and one report would be the
        #: stacked frame that check gets wrong.
        self.obs_report: CountryObsReport | None = None

    def _fleet_path(self) -> Path:
        return self._dir / "ca_md.csv"

    def _obs_path(self) -> Path:
        years = self.train_years if self.split == "train" else self.test_year
        return self._dir / f"{country_obs_stem('ca', self.split, years)}.csv"

    def load_metadata(self) -> pd.DataFrame:
        """The register fleet, with hub height snapped to the nearest 10 m.

        ``interpolate_wind`` builds one wind level per distinct hub height.
        The register's heights are continuous, and this fleet has about 60 of
        them, which is the array that exhausts memory on the Canada grid. 10 m
        is the same snap the US fleet uses. A height already on a 10 m step is
        unchanged, and the CSV is not rewritten.
        """
        path = self._fleet_path()
        if not path.is_file():
            raise FileNotFoundError(
                f"Canada fleet not found at {path}. Run scripts/process/statcan_ca.py first."
            )
        meta = pd.read_csv(path)
        require_columns(meta, METADATA_COLUMNS | {"cluster", "commissioning_year"}, path)
        meta["ID"] = meta["ID"].astype(str)
        meta["cluster"] = meta["cluster"].astype(int)
        meta["commissioning_year"] = meta["commissioning_year"].astype(int)
        if "commissioning_month" in meta.columns:
            meta["commissioning_month"] = pd.to_numeric(
                meta["commissioning_month"], errors="coerce"
            ).astype("Int64")
        if "type" not in meta.columns:
            meta["type"] = "onshore"
        return bin_hub_heights(meta, 10.0)

    def load_observations(
        self,
        year_start: int | None = None,
        year_end: int | None = None,
    ) -> pd.DataFrame:
        """The split's monthly capacity factors.

        The year arguments are ignored: the split already names the file.
        """
        path = self._obs_path()
        if not path.is_file():
            raise FileNotFoundError(
                f"Canada observations not found at {path}. Run scripts/process/statcan_ca.py first."
            )
        obs = pd.read_csv(path, index_col=0, parse_dates=True)
        if "capacity_factor" not in obs.columns:
            raise ValueError(f"{path} has no 'capacity_factor' column")
        if "cluster" not in obs.columns:
            self.obs_report = check_country_cf(obs, f"CA {self.split} ({path.name})")
            return obs
        obs["cluster"] = obs["cluster"].astype(int)
        self.obs_report = None
        for cluster, group in obs.groupby("cluster"):
            # Per province. The same check on the stacked frame reports the
            # wrong figure for a register that differs between provinces.
            check_country_cf(
                group.drop(columns=["cluster"]),
                f"CA {cluster} {self.split} ({path.name})",
            )
        return obs
