"""The Canadian Wind Turbine Database: the committed turbine register.

Natural Resources Canada's database (Open Government Licence – Canada) is one
row per installed turbine. It supplies coordinates and turbine specifications
where an observation source has none. It is read from
``<input-root>/reference/cwtd/Wind_Turbine_Database_en.xlsx``. The record date,
the file hash and the attribution statement live in that directory's README,
which is the one home for them.

``Turbine Identifier`` begins with a project prefix (``AWE1`` is project
``AWE``). Those prefixes are not unique across Canada, so a caller filters
``Province_Territory`` before matching one.
"""

from __future__ import annotations

from pathlib import Path

import pandas as pd

from pyvwf.config import PyVWFPaths

#: The workbook committed under ``input/reference/cwtd/``.
FILENAME = "Wind_Turbine_Database_en.xlsx"


def default_path() -> Path:
    """Where the workbook lives under the current input root."""
    return PyVWFPaths.INPUT_ROOT / "reference" / "cwtd" / FILENAME


def load_cwtd(path: Path) -> pd.DataFrame:
    """Read the database's ``WTD`` sheet and add a project ``prefix``.

    ``prefix`` is the leading letters of ``Turbine Identifier``. A row whose
    identifier has none gets an empty prefix, which matches no project.

    Raises:
        FileNotFoundError: If ``path`` is not a file.
    """
    if not path.is_file():
        raise FileNotFoundError(
            f"Canadian Wind Turbine Database not found at {path}. "
            "See input/reference/cwtd/README.md."
        )
    turbines = pd.read_excel(path, sheet_name="WTD")
    ident = turbines["Turbine Identifier"].astype(str).str.strip()
    turbines["prefix"] = ident.str.extract(r"^([A-Za-z]+)", expand=False).fillna("")
    return turbines
