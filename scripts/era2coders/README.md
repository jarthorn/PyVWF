# Baseline Instructions

This directory contains a side-task that is not directly related to the main project. I will refer to this side-task as "era2coders" elsewhere in this document. This work will remain in a fork, and never be contributed upstream to the project maintainer. Code and docs in this directory can import and reused code from elsewhere in PyVWF, but never add references to this side-task in the main project documentation and source comments. I want to keep the fork clean by ensuring changes specific to this task live **only** within specific directories. The only other directories that will contain files related to this task:
- `scripts/era2coders/` (this directory) will contain all source code and documentation
- `input/reference/era2coders/` which will contain input and reference data for this task.
- `PyVWF/output/era2coders/` will contain all outputs from this task.

# Goal

The purpose of era2coders is to export wind capacity factor data from PyVWF in the format expected by the [CODERS](https://coders.cme-emh.ca/dashboard) project. CODERS is a shared resource for the entire energy modelling community in Canada. Their goal is to provide datasets that can be used for a variety of academic, commercial, and government energy modelling work.

A major difference between PyVWF and CODERS is the spatial resolution of datasets. CODERS uses MERRA2 cells, which have a horizontal spatial resolution of 0.5° latitude by 0.625° longitude. PyVWF uses the ERA5 spatial resolution, which have a spatial resolution of 0.25° × 0.25°. This does mean that exporting PyVWF capacity factor data will result in a drop in resolution. Based on a core assumption that actual wind farms will select the best available sites, this should be accomplished by selecting the maximum capacity factor from the ERA5 cells that overlap the MERRA2 region by at least 0.05°. The coordinates of the MERRA2 cells used by CODERS are found in the file `input/reference/era2coders/grid_cell_info.csv`

A second major difference is in temporal resolution. For the most part, PyVWF uses daily-mean wind speeds in its calculations. CODERS datasets use hourly temporal resolution. This is important for a number of modelling tasks that use CODERS, such as high resolution energy dispatch models that attempt to match generation and load for all hours of the day. As much as possible, era2coders should maintain hourly temporal resolution. The ERA5 source data starts with hourly resolution, so we should avoid down-sampling to days and the disaggregating back to hourly resolution further down the pipeline.

# Output Format

The output file format is a CSV file. The file contains wind capacity factor readings for an entire calendar year. The last segment of the filename represents the year. Columns in this file are grid cells (as defined in `grid_cell_info.csv`). Grid cells have an id in a contiguous range from [1,2984], representing most of the populated extent of Canada. The rows of the output file are hours of the year, from [1,8760] inclusive. Row 1 is ERA5's 00:00 UTC hour on 1 January. The year is assumed to always have 365 days, so when dealing with a leap year, February 29th should be dropped. Hours are always in the UTC timezone, so the same hour in each cell represents contemporaneous readings across the country. Cells in this file represent a floating point wind capacity factor reading between [0,1] for that spatial grid cell in that hour. The file has a header row and a header column, with the cell (0,0) containing the leter "h". There is a sample of this output file in `input/reference/era2coders/wind_capacity_factor_2021.csv`. Note that this file is quite large, so it should be examined with `head` or `tail`, and streamed rather than processed entirely in memory.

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

# First Milestone: uncorrected capacity factor

As a first milestone, we should produce an output file containing uncorrected wind capacity factor readings, derived from ERA5 wind input data. This can import or reuse any existing code from elsewhere in PyVWF as needed, or copy and modify the code only where necessary to diverge. The expected key divergence is to maintain hourly resolution capacity factors, rather than daily means.
