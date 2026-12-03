# Plan: era2coders milestone 1, uncorrected hourly capacity factor

This plan is for the agent implementing milestone 1. Delete it once the work is done. The task, the maintainer's decisions and the known limitations are in `README.md` in this directory; read it first. This plan does not repeat them; it says how to implement them.

## Constraints

- **Where files go.** Every new or edited file goes in `scripts/era2coders/`, and outputs go in `output/era2coders/`. Edit nothing in `src/`, `tests/`, `docs/`, the root `README.md` or `CHANGELOG.md`. Nothing outside these directories may mention era2coders.
- **Public names only.** Import only public `pyvwf` names; `tests/test_public_analysis_api.py` scans every script under `scripts/`. The names this work needs are `pyvwf.era5.prep_era5`, `pyvwf.wind.power_curve_arrays`, `pyvwf.wind.interpolate_wind` (in tests only), `pyvwf.curves.load_power_curves`, and `pyvwf.provenance.build_manifest` and `write_manifest`.
- **No `cli()` function.** Name the argument-parsing entry point something else, such as `parse_args`, and read arguments only through `argparse`, never `sys.argv[...]`. The README's Decisions section says why.
- **Never stage or commit.** The human reviews and makes every git commit. Do not run `git add`, `git rm`, `git mv`, `git commit`, `git stash`, `git reset`, `git checkout` or anything else that changes the index, the history or the branch. Read-only git commands (`git status`, `git diff`, `git log`, `git ls-files`) are fine. At each checkpoint in "Order of work", stop and hand over:
  - the paths changed;
  - the diff;
  - a suggested commit message, one concern per commit.
- **Data the human must not commit.** When handing over, point out anything that must stay out of git: `input/reference/era2coders/wind_capacity_factor_2021.csv` (510 MB of CODERS data) and anything under `output/`.
- **Repository rules.** Follow the root `AGENTS.md`:
  - no em dashes;
  - comments say why, not what;
  - no single-caller helper unless it is public or tested;
  - no constant that repeats a default set elsewhere.
- **Tooling.** `.venv` has no `pytest` or `ruff`. Ask the user before running `pip install -e ".[dev]"`, or use `python scripts/dev/ci_local.py`.

## Facts already verified

Do not re-derive these. Re-check one only if something disagrees with it.

- **ERA5 files.** `input/era5/CA/era5_ca_YYYY_MM.nc` hold hourly `u100, v100, u10, v10` on `valid_time × latitude × longitude`.
  - The grid is 0.25°, latitude 60.0 to 41.5 (descending), longitude −140.0 to −52.0.
  - 2020 to 2024 are complete; 2025 has January to March only.
  - A stray `era5_ca_2020_01.cds.nc` exists, and `xr.open_mfdataset` on the whole directory still gives the expected 46,008 hours.
- **CODERS grid.** `scripts/era2coders/input/grid_cell_info.csv` is tracked in git and has 2,984 cells with ids 1 to 2984, all unique. Centres lie on a 0.5° latitude grid (41.5 to 59.5) and on the 0.625° longitude grid that starts at −180 (−139.375 to −53.125).
- **Power curve.** `2020ATB_NREL_Reference_5.5MW_175` is in the bundled `src/pyvwf/resources/power_curves.csv`, on 0 to 40 m/s in 0.01 m/s steps. It peaks at 0.99993 and is 0.0 at 40 m/s. It is not the table's default (first) column, so name it explicitly.
- **Machine.** 32 GB RAM, 10 cores.
- **Sample file.** `input/reference/era2coders/wind_capacity_factor_2021.csv` has 8,761 lines and 2,985 columns, and its first column header is `h`. It was built by CODERS from 2021 MERRA2 wind, not from ERA5 and not by PyVWF. Here it is only the format reference, never expected output.

## Method

### 1. Candidate ERA5 points per CODERS cell

- Apply the per-axis overlap rule from the README with a comparison tolerance of 1e-9.
- Expected candidates per cell:
  - Always 3 latitude rows (overlaps of 0.125, 0.25 and 0.125).
  - 3 or 4 longitude columns, depending on the column's phase. For example, −139.375 gets 4 columns (overlaps of 0.0625, 0.25, 0.25 and 0.0625) and −138.75 gets 3 (0.1875, 0.25 and 0.1875).
  - So 9 or 12 candidates, except the 41.5°N row, which gets 6 or 8.
- Compute candidates from the coordinates of the ERA5 dataset actually loaded, not from assumed ones.
- Fail loudly if any cell has no candidates.

### 2. Load ERA5 hourly, in latitude bands

- Call `prep_era5("CA", calc_z0=True, bbox=band_bbox, era5_dir=..., resample_daily=False, roughness="derived", years=(Y, Y))`. This reuses PyVWF's hourly roughness from shear, filled within the calendar year, and its time and coordinate normalisation. It returns `wnd100m` and `roughness` on `time × lat × lon`.
- Process bands of CODERS latitude rows.
  - Each band's box is the band's cell edges plus 0.25° of padding, so every candidate in the band is loaded.
  - Adjacent bands share their edge ERA5 rows; that is fine.
- **Measure before choosing a band size.** Run one month over the whole box under `/usr/bin/time -l` and record the peak memory. Pick a band size that keeps the peak under about 12 GB, and make it an argument. A rough guess is 6 to 10 CODERS rows per band.
- **Check completeness before the heavy load.**
  - Open the same glob lazily and count the unique hourly stamps in year Y.
  - Require 8,760 (8,784 in a leap year), strictly increasing, with no gaps.
  - If the check fails, exit non-zero and print the README's fetch command with `--years Y`. Say that `scripts/fetch/era5_arco.py` is on the `region/ca-on` branch at `https://github.com/jarthorn/PyVWF/tree/region/ca-on`.

### 3. Hub-height speed at 120 m

- Use `ws120 = wnd100m * ln(120 / z0) / ln(100 / z0)`.
  - Clip `z0` at 1e-6.
  - Mask any denominator whose magnitude is below 1e-12.
  - Both steps copy what `interpolate_wind` does.
- Apply the formula directly on the grid. Every candidate is a grid node, so there is nothing to interpolate. This is the one deliberate copy of PyVWF code.
- A test must show the result equals `interpolate_wind` evaluated at grid nodes, so the copy cannot drift.
- The 120 m hub height is a module constant, taken from the README's turbine description.

### 4. Capacity factor

- Get the Akima interpolator with `power_curve_arrays(load_power_curves())[1]["2020ATB_NREL_Reference_5.5MW_175"]`.
- Check `name in power_curves.columns` first and raise if it is missing. Otherwise `pyvwf.wind`'s lookup warns and silently falls back to the default curve.
- Treat out-of-range speeds as follows:
  - A speed above 40 m/s gets capacity factor 0.0. Akima returns NaN there.
  - A NaN speed (roughness undefined all year in a cell) stays NaN, and that point is excluded from selection.
  - Count both cases, for the manifest.
- Clip results to [0, 1], since Akima can overshoot slightly. Record the largest overshoot.

### 5. Time axis

- Drop 29 February after computing, so the roughness is derived with it included, as PyVWF does.
- Row `h` (1 to 8760) is ERA5 `valid_time` = 1 January Y 00:00 UTC + (h − 1) hours, skipping 29 February in a leap year.

### 6. Site selection

- For each cell, compute the annual mean capacity factor over the 8,760 kept hours at every candidate, and pick the highest.
- Break ties deterministically: highest latitude first, then westernmost.
- Keep the selected point's hourly series.

### 7. Outputs

Write to `output/era2coders/uncorrected/<Y>/`. Refuse to overwrite unless `--overwrite` is given.

- **`wind_capacity_factor_<Y>.csv`**
  - The header is `h,1,2,…,2984`, with columns in grid-cell id order. It must equal the sample's first line byte for byte.
  - The first column holds 1 to 8760, giving 8,761 lines in total.
  - Values use pandas' default float format, as the sample does.
  - Write to a `.part` file, then rename it when complete.
- **`selected_points.csv`**, one row per cell, with columns `grid_cell, era5_lat, era5_lon, n_candidates, annual_mean_cf, runner_up_annual_mean_cf`.
- **`run_manifest.json`**, from `build_manifest(extra=...)` and `write_manifest`, which record the git commit and dirty flag, the environment and the curve library hash. Add:
  - the weather year, the ERA5 directory and the file names read;
  - the band size and band boxes;
  - the hub height, curve name, overlap threshold, selection rule and hour convention;
  - the `pyvwf_roughness_treatment` and `pyvwf_roughness_fill` attributes of the loaded dataset;
  - the counts from step 4 and the distribution of candidate counts;
  - a note that no correction was applied and no training years were used.

### 8. Sanity check

At the end of a run, the script prints a short summary, and records it in the manifest:

- the minimum, median and maximum of the per-cell annual mean capacity factor;
- the five highest and five lowest cells, with their province;
- the counts from step 4.

Do not compare with the reference file beyond checking that the header matches. The user compares the two datasets in a separate project.

## Files

| Path | Change |
|---|---|
| `scripts/era2coders/uncorrected_cf.py` | New: method steps 1 to 8 |
| `scripts/era2coders/tests/test_uncorrected_cf.py` | New: synthetic tests only, no real data |
| `scripts/era2coders/README.md` | Add Usage and Results sections at the end |

- Tests load the script modules with `importlib.util.spec_from_file_location`, as `tests/test_script_command_lines.py` does.
- They are not under `pyproject.toml`'s `testpaths`, so run them explicitly with `pytest scripts/era2coders/tests`.

## Tests

Show that each check fires on a known positive and passes on a known negative.

1. **Candidates.**
   - The two longitude phases give 4 and 3 columns.
   - The 41.5°N row is reduced.
   - An overlap of 0.0625° is included and one of 0.04° is excluded.
2. **Hub-height speed.** It equals `interpolate_wind` at grid nodes on a small synthetic dataset, to floating-point tolerance.
3. **Time axis.**
   - A leap year drops 29 February and gives 8,760 rows, with row 1417 at 1 March 00:00.
   - A non-leap year gives 8,760 rows.
   - A year missing a month fails with a message containing the fetch command; a complete year passes.
   - Duplicate timestamps fail.
4. **Selection.** Build two points where an hourly maximum would mix their series, but one point has the higher annual mean.
   - Its series must be output unchanged.
   - Swapping the means must swap the choice.
5. **Capacity factor.**
   - A speed above 40 m/s gives 0.0.
   - A NaN speed excludes its point.
   - An unknown curve name raises rather than warns.
6. **End to end.** Run on a synthetic ERA5 directory in `tmp_path` with a three-cell grid. Check:
   - the header and the `h` column (1 to 8760);
   - values within [0, 1];
   - the year in the filename;
   - the manifest keys;
   - the refusal to overwrite;
   - the non-zero exit on an incomplete year.
7. **Argument parsing.** `--year 2021 --band-rows 8` maps to the expected `main` call.

Also run these and read their whole output:

- `ruff check scripts/era2coders`
- `pytest tests/test_public_analysis_api.py tests/test_script_command_lines.py tests/test_committed_files.py`
- `pytest scripts/era2coders/tests`

## Order of work and checkpoints

At each checkpoint, stop and hand over to the human as the Constraints describe. Wait until the human says they have committed, then run `git status` to confirm the tree is what you expect before continuing.

1. **Write the code and tests. Checkpoint.** Hand over `uncorrected_cf.py` and its tests, after the memory measurement in method step 2 has set the default band size.
2. **Add usage. Checkpoint.** Add a Usage section to the README and hand it over.
3. **Run 2021,** only once the human has committed everything and `git status` shows a clean tree. Run from the repository root:
   ```bash
   python scripts/dev/run_locked.py -- .venv/bin/python scripts/era2coders/uncorrected_cf.py --year 2021
   ```
   - Edit nothing in the tree while the lock is held.
   - Confirm that the manifest says `git_dirty: false`.
4. **Record the results. Checkpoint.** Add a short Results section to the README: weather year 2021, no correction, no training years, and the sanity-check summary from method step 8. Hand it over.
5. **Run 2025 later.** Wait until the user has fetched April to December 2025. Until then, the script's refusal message is the expected result.

## Acceptance criteria for the 2021 run

- **The output file:**
  - has 8,761 lines;
  - has a header identical to the sample's;
  - has `h` running from 1 to 8760;
  - has 2,984 value columns, all finite and within [0, 1].
- **`selected_points.csv`** has 2,984 rows, and every `n_candidates` is 6, 8, 9 or 12.
- **The manifest** is present, says `git_dirty: false`, and records the counts from method step 4 and the summary from method step 8.
