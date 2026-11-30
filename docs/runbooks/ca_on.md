# Ontario (IESO)

**Data source:** IESO Generator Output and Capability Month report, hourly
facility Output and Available Capacity. **Adapter:** `ieso-on` · turbine-level ·
unit = plant · open, attribution (IESO Terms of Use).

Ontario's transmission-connected wind fleet in the IESO-administered market
(facilities of 20 MW or greater). Training years 2020-23, test year 2024.
Embedded (distribution-connected) wind is outside this report.

## Source and licence

The generation data are public IESO reports, downloaded without registration
from `reports-public.ieso.ca` (the
[source table](../guides/data-sources.md#source-urls)). Reproductions must carry
the IESO copyright notice under the
[IESO Terms of Use](https://www.ieso.ca/en/Terms-of-Use). Nothing from the
raw reports is committed. ERA5 is the shared Canada archive under `era5/CA`
([Canada as province regions](../design/canada-provinces.md)); ARCO needs no
account, CDS needs `~/.cdsapirc`.

Coordinates, hub height, rotor, turbine count and the manufacturer string
come from the Canadian Wind Turbine Database, committed at
`input/reference/cwtd/` under the Open Government Licence – Canada. The record
date, the file hash and the attribution statement are in
[that directory's README](../../input/reference/cwtd/README.md). The one
committed curation table is `configs/curation/ca_on_cwtd_projects.csv`: one
row per IESO plant, naming the CWTD project prefix and, where the plant is
only some of that project's turbines, a model. Each row has a `source_url`.

## Capacity-factor denominator

The monthly capacity factor divides hourly Output (MW) by each plant's
**maximum Available Capacity (MW) over the processing window**, converted to
kW in the metadata.

- **What it is:** IESO's Available Capacity for wind and solar: maximum
  potential output after outages and derates within the hour, before fuel
  availability. The maximum over the window is the nameplate proxy used as a
  static denominator.
- **Where it comes from:** the same GenOutputCapabilityMonth CSVs as the
  Output series (`Measurement == "Available Capacity"`), not a separate
  curated capacity table.
- **Why not the hour's Available Capacity:** dividing by the hour's value
  would absorb outages into the denominator and hide availability loss from
  the capacity factor. A staged-build capacity history remains a follow-up if
  Ontario plants ramp inside the window.

## 1. Observations

```bash
python scripts/fetch/ieso_on.py              # monthly CSVs 2020-2024
python scripts/process/ieso_on.py            # -> input/observations/turbine/CA-ON/
```

Processing keeps `Fuel Type == WIND`, melts Hour 1..24, converts
`America/Toronto` (with daylight saving) to UTC monthly bins, builds the
fleet from max Available Capacity, and selects each plant's turbines from the
Ontario rows of the CWTD workbook. Several plants may share one selection
(a prefix, plus a model when the row names one). Each takes that selection's
centroid, hub height and rotor. Its turbine count is the selection's count
times its share of those plants' IESO capacity. Curves are then assigned from
the active library. A plant keeps the default `--model` when its rotor or
turbine count is not positive, or when no library curve is rated within half
to twice its per-turbine rating. The report's `model_source` line counts each
case. A selection missing coordinates, hub height, rotor or turbine count
stops the metadata write. The capacity-factor denominator stays IESO's maximum
Available Capacity. CWTD capacity is a cross-check: a plant whose IESO
capacity differs from its share of the selection by more than
`CAPACITY_MATCH_TOLERANCE` stops the metadata write.

A plant missing from the mapping also stops the metadata write.
`ca_on_cwtd_residual.csv` lists it with the nearest Ontario CWTD projects by
capacity.

Then read `input/observations/turbine/CA-ON/join_report.md` from this run.
Its plant count is also the stdout line `IESO wind plants`; compare it with
the count you recorded from the previous run, and read the `model_source`
counts. Once its arguments parse, a run removes any earlier report and
metadata before it can exit, and writes the report only after every metadata
check passes. The capacity gate is `CAPACITY_MATCH_TOLERANCE` (35%), which
is wide, so read the differences: a gap of more than a few percent is a
mapping to check before training.

**Known exclusions.** Facilities under 20 MW and all distribution-connected
(embedded) wind are outside the Generator Output and Capability report.

### Refresh

- **New months:** re-run `scripts/fetch/ieso_on.py`; it skips existing files.
  For ERA5, add any missing year to the Canada archive fetch below; never
  fetch with `--region ca_on`. A year outside 2020-2024 also needs `--years`
  on the IESO processing step.
- **New plants:** add a row to `ca_on_cwtd_projects.csv` (the CWTD prefix, an
  optional model, and a `source_url`), then re-process. A plant the mapping
  does not name stops the write.
- **A new CWTD workbook:** replace
  `input/reference/cwtd/Wind_Turbine_Database_en.xlsx` and update that
  directory's README in the same commit (record date, fetch date, sha256).
- **Dataset changes:** if monthly filenames 404, check the
  [IESO Data Directory](https://www.ieso.ca/power-data/data-directory).

## 2. ERA5

Ontario slices the shared Canada box, `era5/CA`, to
`bbox = [-95.5, -74.0, 41.5, 49.0]` (Ontario wind footprint, including Bow
Lake). Fetch once for every Canadian province; do not use `--region ca_on`.
Why provinces share one archive is in [Canada as province regions](../design/canada-provinces.md). Use either
`scripts/fetch/era5.py` or `scripts/fetch/era5_arco.py` with the same
parameters:

```bash
python scripts/fetch/era5_arco.py --code ca --file-tag CA \
    --bbox -140 -52 41.5 60 \
    --years 2020 2021 2022 2023 2024 \
    --chunk-months 1 --workers 4
```

`--years` lists every year; it is not a range. `--chunk-months 1` keeps
memory bounded on the Canada box. Output lands under
`<input-root>/era5/CA/`. Keep any earlier Ontario-only files in `era5/CA_ON`;
never copy them into `era5/CA`.

## 3. Train and evaluate

The maintained `configs/regions/ca_on.toml` sweeps `cluster_list = [1, 5]` over
fixed and season slices. Seasons are Northern-Hemisphere (winter
December-February). Raise the cluster ceiling only after counting units that
reach the clusterer in 2020-2023.

```bash
PYVWF_INPUT=<input root> pyvwf-validate train \
    --region configs/regions/ca_on.toml
PYVWF_INPUT=<input root> pyvwf-validate evaluate \
    --region configs/regions/ca_on.toml \
    --train-run output/validation/CA-ON/train-<stamp>
```

Run both under `scripts/dev/run_locked.py` on a clean tree. Report training
years 2020-2023 and test year 2024 with every result.

## 4. Curve-match audit

After the first clean train run, add the run directory to `RUNS` in
`scripts/analysis/curve_match_audit.py` before quoting curve-match classes.
`CA-ON` is already read from the fleet's `true_model` (the CWTD manufacturer
and model).
