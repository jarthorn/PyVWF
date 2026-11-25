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
raw reports is committed. ERA5 needs your own CDS account. The committed
curation tables are:

- `configs/curation/ca_on_coord_overrides.csv`: hand-curated lon/lat when the
  GWPT name match fails, with a per-row `source_url`.
- `configs/curation/ca_on_fleet_exclusions.csv`: plants dropped from the fleet,
  with reason and `source_url`.
- `configs/curation/ca_on_turbine_specs.csv`: optional turbine specs (rotor,
  count, hub height, manufacturer string) for curve assignment; each row needs
  `source_url` and `confidence`.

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
fleet from max Available Capacity, joins coordinates from GWPT (Canada
operating projects), strips leading near-zero months, and assigns curves from
the active library when `ca_on_turbine_specs.csv` supplies rotor and count,
otherwise the uniform default. An unmatched plant without an override or
exclusion stops the metadata write.

Then read `input/observations/turbine/CA-ON/join_report.md`: check the plant
count, capacity, matched-curve count and any residual list written to
`ca_on_coord_residual.csv`.

**Known exclusions.** Facilities under 20 MW and all distribution-connected
(embedded) wind are outside the Generator Output and Capability report.

### Refresh

- **New months:** re-run `scripts/fetch/ieso_on.py` and
  `scripts/fetch/era5.py --region ca_on`; both skip existing files. A year
  outside 2020-2024 needs `--years` on each fetch and on the processing step.
- **New plants:** fill `ca_on_coord_overrides.csv` (and optionally
  `ca_on_turbine_specs.csv`) from the residual file, then re-process.
- **Dataset changes:** if monthly filenames 404, check the
  [IESO Data Directory](https://www.ieso.ca/power-data/data-directory).

## 2. ERA5

Box `[-95.5, -74.0, 41.5, 49.0]` (Ontario wind footprint, including Bow Lake),
written to `<input root>/era5/CA_ON/`, the config's ERA5 path. A large download
may need `scripts/era5/combine.py --region ca_on`. The rest is in
[Shared inputs](../guides/data-sources.md#3-shared-inputs-all-regions).

```bash
python scripts/fetch/era5.py --region ca_on
```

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
`scripts/analysis/curve_match_audit.py` and map `CA-ON` in `own_manufacturer`
to `ca_on_turbine_specs.csv` (or `true_model` on the fleet) before quoting
curve-match classes.
