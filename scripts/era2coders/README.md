# Baseline Instructions

This directory contains a side-task that is not directly related to the main project. I will refer to this side-task as "era2coders" elsewhere in this document. This work will remain in a fork, and never be contributed upstream to the project maintainer. Code and docs in this directory can import and reused code from elsewhere in PyVWF, but never add references to this side-task in the main project documentation and source comments. I want to keep the fork clean by ensuring changes specific to this task live **only** within specific directories. The only other directories that will contain files related to this task:
- `scripts/era2coders/` (this directory) will contain all source code and documentation, and the small CODERS grid definition `input/grid_cell_info.csv` (see Decisions for why it lives here)
- `input/reference/era2coders/` which will contain uncommitted input and reference data for this task.
- `PyVWF/output/era2coders/` will contain all outputs from this task.

# Goal

The purpose of era2coders is to export wind capacity factor data from PyVWF in the format expected by the [CODERS](https://coders.cme-emh.ca/dashboard) project. CODERS is a shared resource for the entire energy modelling community in Canada. Their goal is to provide datasets that can be used for a variety of academic, commercial, and government energy modelling work.

A major difference between PyVWF and CODERS is the spatial resolution of datasets. CODERS uses MERRA2 cells, which have a horizontal spatial resolution of 0.5° latitude by 0.625° longitude. PyVWF uses the ERA5 spatial resolution, which have a spatial resolution of 0.25° × 0.25°. This does mean that exporting PyVWF capacity factor data will result in a drop in resolution. Based on a core assumption that actual wind farms will select the best available sites, this should be accomplished by selecting the maximum capacity factor from the ERA5 cells that overlap the MERRA2 region by at least 0.05°. The coordinates of the MERRA2 cells used by CODERS are found in the file `scripts/era2coders/input/grid_cell_info.csv`

A second major difference is in temporal resolution. For the most part, PyVWF uses daily-mean wind speeds in its calculations. CODERS datasets use hourly temporal resolution. This is important for a number of modelling tasks that use CODERS, such as high resolution energy dispatch models that attempt to match generation and load for all hours of the day. As much as possible, era2coders should maintain hourly temporal resolution. The ERA5 source data starts with hourly resolution, so we should avoid down-sampling to days and the disaggregating back to hourly resolution further down the pipeline.

# Output Format

The output file format is a CSV file. The file contains wind capacity factor readings for an entire calendar year. The last segment of the filename represents the year. Columns in this file are grid cells (as defined in `grid_cell_info.csv`). Grid cells have an id in a contiguous range from [1,2984], representing most of the populated extent of Canada. The rows of the output file are hours of the year, from [1,8760] inclusive. Row 1 is ERA5's 00:00 UTC hour on 1 January. The year is assumed to always have 365 days, so when dealing with a leap year, February 29th should be dropped. Hours are always in the UTC timezone, so the same hour in each cell represents contemporaneous readings across the country. Cells in this file represent a floating point wind capacity factor reading between [0,1] for that spatial grid cell in that hour. The file has a header row and a header column, with the cell (0,0) containing the letter "h". There is a sample of this output file in `input/reference/era2coders/wind_capacity_factor_2021.csv`. Note that this file is quite large, so it should be examined with `head` or `tail`, and streamed rather than processed entirely in memory.

# Input Data

The primary input is ERA5 wind reanalysis data, using wind readings from 100m height. This data should be found in `input/era5/CA`. If the input files are not present, instruct the user to fetch them using this command:
```
python scripts/fetch/era5_arco.py --code ca --file-tag CA \
    --bbox -140 -52 41.5 60 \
    --years 2021 \
    --chunk-months 1 --workers 2
```
The scripts `era5_arco.py` may not be released in this branch yet, but it can be found in the branch `https://github.com/jarthorn/PyVWF/tree/region/ca-on`.

Calculations will also required power curve data. Use the power curve from `2020ATB_NREL_Reference_5.5MW_175` in all cells. This model was chosen as representative of new wind energy projects being developed in the future (>2026). This model has a hub height of 120m and a rotor diameter of 175m. While larger than most historical wind farms, this is representative of onshore farms developed since 2020. As a result, this wind capacity factor data should largely be used for modelling future rather than historic wind turbine fleets.

# Milestones

## First Milestone: uncorrected capacity factor

As a first milestone, we produce an output file containing uncorrected wind capacity factor readings, derived from ERA5 wind input data. This reuses existing code from PyVWF as needed, or forks the code only where necessary to diverge. The expected key divergence is to maintain hourly resolution capacity factors, rather than daily means.

## Second Milestone: corrected capacity factor

In the second milestone, we use correction factors from a PyVWF training run, where each cluster represents a province. These corrections are applied to the wind speed before converting to a capacity factor. Wind speed to capacity factor conversion reuses the logic from the first milestone.

Each MERRA2 cell uses the scalar and offset for its province and for the season of that hour: corrected wind is `speed * scalar + offset`, applied to the 120 m wind before the 5.5 MW curve. A corrected speed below 0 m/s is clamped to 0, which is capacity factor 0 on this curve, and the count is printed and stored in the manifest. The printed summary states the weather year, the training years, and the test year.

The factors were fit on the existing fleet, each turbine's own curve and hub height, from daily wind. They are applied here to hourly 120 m wind through the single 5.5 MW curve. That transfer is the product this milestone writes.

# Decisions

These were settled on 2026-12-03, before milestone 1 was implemented.

- **Best site, not hourly maximum.** "Selecting the maximum capacity factor" means: for each CODERS cell, choose the single overlapping ERA5 point with the highest annual mean capacity factor, and output that point's hourly series unchanged. Taking a separate maximum in each hour was rejected, because it mixes series from different sites into one that no real farm could produce, and inflates the capacity factor.
- **Overlap is measured per axis.** An ERA5 point (its centre ±0.125°) is a candidate when it overlaps the CODERS cell (its centre ±0.25° in latitude, ±0.3125° in longitude) by at least 0.05° in latitude and, separately, in longitude. This gives 3 latitude rows and 3 or 4 longitude columns, so 9 or 12 candidates per cell, depending on how the 0.625° CODERS columns fall against the 0.25° ERA5 grid.
- **Hub-height extrapolation.** The 100 m ERA5 wind is extrapolated to the 120 m hub height with PyVWF's log law, using surface roughness derived hourly from the 10 m to 100 m wind shear (the `roughness="derived"` treatment of `pyvwf.era5.prep_era5`, filled within the calendar year).
- **Power curve.** Default to using the bundled open-library curve `2020ATB_NREL_Reference_5.5MW_175`, evaluated with the same interpolation PyVWF simulates with. Speeds above the table's 40 m/s limit are set to capacity factor 0, beyond cut-out, where the curve is already 0. Allow an overriding library of proprietary curves in `input/reference/power_curves.csv` to replace the default curve (this can be accomplished by simply using the default `load_power_curves()` function).
- **No land or sea mask.** Every overlapping ERA5 point is a candidate, including points over the sea.
- **The weather year names the file.** The era2coders output `wind_capacity_factor_2021.csv` is built from 2021 ERA5 wind. The reference file of the same name in `input/reference/era2coders/` is a different dataset, built by CODERS from 2021 MERRA2 wind; it is a format reference and the dataset the output will be compared with, not an example of era2coders output. Outputs go in `output/era2coders/uncorrected/<year>/`, alongside a `selected_points.csv` (the ERA5 point chosen for each cell) and a `run_manifest.json`.
- **Hour convention.** Row 1 is the ERA5 instantaneous value at 00:00 UTC on 1 January. Checked against the 2021 sample: the hourly correlation peaks at zero lag in four of six cells tested, and at one hour in the other two.
- **The grid file lives in this directory.** `input/` is git-ignored, and `tests/test_committed_files.py` rejects any tracked file the ignore rules exclude unless it is allowlisted in that test, which is outside this task's directories. So the grid file is tracked here instead, at `scripts/era2coders/input/grid_cell_info.csv`. The repository's ignore rule covers only the top-level `/input`, so this subdirectory is not ignored.
- **No `cli()` entry point.** `tests/test_script_command_lines.py` requires every script that defines `cli()` to have a recorded case in `tests/`, which this fork does not edit. The era2coders scripts parse arguments with `argparse` under a different function name and test their own parsing.

# Known limitations

These apply to the milestone 1 output, the uncorrected capacity factor.

- **No bias correction.** ERA5 wind speed biases are passed straight through; correcting them is a later milestone.
- **An optimistic power curve.** The curve is idealised and smoothed, with no wake, availability or electrical losses, so capacity factors are higher than a real farm's.
- **Best-site selection biases values upward,** by design: each cell reports its windiest overlapping point.
- **Coastal cells may select sea points.** With no land or sea mask, a coastal CODERS cell can report an offshore ERA5 point, which is usually windier than the onshore area. 229 of the 2,984 cells have only offshore area.
- **The southernmost row has fewer candidates.** The ERA5 download stops at 41.5°N, so cells centred on 41.5°N lack their southern ERA5 row and get 6 or 8 candidates instead of 9 or 12.
- **A future fleet, not a historic one.** The 5.5 MW, 175 m rotor turbine represents projects built since 2020, so the data suits modelling future fleets better than historic ones.

# Usage

## Uncorrected capacity factor

From the repository root, on a clean tree, write one weather year:

```
python scripts/dev/run_locked.py -- .venv/bin/python scripts/era2coders/uncorrected_cf.py --year 2021
```

`scripts/dev/run_locked.py` refuses to start when `git status` reports a dirty tree, so the manifest can record `git_dirty: false`. `--year` is required. The other arguments:

- `--band-rows` defaults to 10, the number of CODERS latitude rows loaded at once. That default is `DEFAULT_BAND_ROWS` in `uncorrected_cf.py`; the comment above it records the memory measurement. A smaller value lowers the memory of each load.
- `--era5-dir` defaults to `input/era5/CA`.
- `--grid` defaults to `scripts/era2coders/input/grid_cell_info.csv`.
- `--output-root` defaults to `output/era2coders/uncorrected`.
- `--overwrite` replaces the year's three output files when they already exist. Without it, an existing year exits with status 1 and the files stay as they are.

The run writes `output/era2coders/uncorrected/<year>/wind_capacity_factor_<year>.csv` (see Output Format), `selected_points.csv` and `run_manifest.json`. It prints the minimum, median and maximum annual mean capacity factor, the five highest and five lowest cells with their province, and the counts of speeds past the curve's limit, undefined speeds, candidates dropped for undefined wind, and the largest capacity-factor overshoot before clipping. The manifest stores the same summary.

A year that is missing, gapped or duplicated exits with status 1 and prints the fetch command under Input Data, with `--years` set to the requested year.

## Corrected capacity factor

From the repository root, on a clean tree, write one weather year with the Canada 10-cluster seasonal correction:

```
python scripts/dev/run_locked.py -- .venv/bin/python scripts/era2coders/era2_coders.py \
  --year 2024 \
  --factors output/validation/CA/train-20261207T201102Z/factors_season_10.csv
```

`--year` is the weather year and `--factors` is required. The file must be the seasonal 10-cluster variant: clusters 1 to 10 and a `season` column, one row per province and season. A national file, a fixed file, or any other cluster set exits with status 1. The train `run_manifest.json` beside the factors supplies the season months, the training years, and the test year. This factors file was trained on 2020 to 2023 and evaluated on 2024. The weather year can be another complete ERA5 year.

The other arguments match the uncorrected command. `--band-rows` still defaults to `DEFAULT_BAND_ROWS` in `uncorrected_cf.py`. `--output-root` defaults to `output/era2coders/season_10`, so the year is written to `output/era2coders/season_10/<year>/` with the same three files. `selected_points.csv` adds a `cluster` column, the province id from the factors.
