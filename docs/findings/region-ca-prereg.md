# Proposal: one Canada region, provinces as clusters

**Date:** 2026-12-05. Registered before any fit, and before the test year is
read for skill. No correction has been run.

**Scope:** a country-level region for the ten provinces, on the shared Canada
ERA5 archive. Training years 2020-23, test year 2024. Terms follow
`../CONTEXT.md`.

**Question.** Does an affine correction fitted per province, on Statistics
Canada wind generation, all producer classes, and the Canadian Wind Turbine
Database, lower the capacity-weighted national error in the test year relative to both the
uncorrected run and a single national cluster, with no degenerate fit?

This document is the proposal. It does not change
[`../design/canada-provinces.md`](../design/canada-provinces.md), which still
says there is no Canada-wide region. That sentence is revised only if the
gates below pass and the region is adopted.

## Why this shape

[`../design/canada-provinces.md`](../design/canada-provinces.md) maps each
province to its own region. Ontario is turbine-level, because IESO publishes
hourly plant output. The other provinces were going to be country-level
regions, one provincial series each, or turbine-level where a plant series
exists. Alberta was the example.

The inputs now in hand are the same two for every province: the turbine
register, and one monthly generation series per province. That is one region
with ten clusters, not ten regions. The precedent is Sweden per bidding zone
(`SE-BZ`, `configs/regions/se_bz.toml`). There the country-level path is given
one observation per cluster, and
`country_obs_is_per_cluster` sends the fit to the per-cluster solver. Each
offset then has one constraint. A single Canada total would instead be the
joint national fit, which is under-determined
([`../design/limitations.md`](../design/limitations.md)) and whose skill
figures were later withdrawn
([`../results.md`](../results.md#the-country-level-estimator)).

`SE-BZ` stands in for the fleet with ERA5 grid points and one representative
power curve. This region does not. The fleet is the register's turbines, each
with its own coordinates, hub height, rotor and model key. The country-level
loader already keeps a per-unit model key when the fleet supplies one
(`prepare_country_fleet`). No shipped region has used that on real turbines.
The run refuses a model key that is missing from `power_curves.csv`, where a
turbine-level run would substitute one.

`CA-ON` stays a turbine-level region. Its observations are IESO plants of
20 MW and above, and they exclude embedded wind. A later turbine-level
Alberta region is a separate decision. This proposal does not build the
per-province country-level regions that page describes.

## Observations

Statistics Canada table 25-10-0015-01, *Electric power generation, monthly
generation by type of electricity*. The bulk file is
`25100015-eng.zip`. The extract read for this registration has file time
2026-11-30 and months 2008-01 through 2026-09. The processing selects on
column names, which in that file sit at the stated letters:

| Column | Letter in this extract | Kept value |
|---|---|---|
| `Class of electricity producer` | D | `Total all classes of electricity producer` |
| `Type of electricity generation` | E | `Wind power turbine` |
| `UOM` | F | `Megawatt hours` only. Any other unit fails the processing step. |
| `VALUE` | L | Monthly generation. `SCALAR_FACTOR` is `units`. |

The table is published with no access gate. Redistribution follows the
Statistics Canada Open Licence, which requires the source to be acknowledged:
"Source: Statistics Canada, Table 25-10-0015-01." Nothing from the file is
committed. A fetch script writes it under the input root.

`GEO` is Canada, the ten provinces and the three territories. The region uses
the ten provinces. The Canada row equals the provinces plus the territories
in the years checked (2020, 2023, 2024), so it is not an independent
measurement and is not the national series. The national series, for the
single-cluster fit and for the national metric, is the ten provinces summed.

Months with `STATUS` of `x` or `..` have no `VALUE`. They stay missing. They
are not filled with zero. In this extract those months for the total class
are Manitoba and New Brunswick in 2008-09, Newfoundland and Labrador in
2008-09, and Yukon. British Columbia's series starts at 2016-01, so every
province has a series through this window. The suppressed months fall
outside it. The rule stays in the processing anyway.

The register includes industrial turbines, and it records no owner class that
could separate them. The generation series is therefore the total producer
class, utilities and industries together. A utilities-only series would leave
industrial generation out of the observations while those turbines stayed in
the capacity-factor denominator.

Territorial wind on this series is 16,994 MWh in 2023 and 23,919 MWh in 2024,
under 0.06% of the Canada total in 2024. The territories stay out of the
region, as [`../design/canada-provinces.md`](../design/canada-provinces.md)
already says.

The series is metered generation, so curtailment is in it. The correction
absorbs curtailment, the same caveat the Australian regions carry.

## Fleet and the capacity-factor denominator

The fleet is the `WTD` sheet of the Canadian Wind Turbine Database, already
committed at `input/reference/cwtd/` under the Open Government Licence –
Canada. The record date and the file hash live in that directory's README and
are not restated here. One row per turbine: `Province_Territory`,
`Turbine Rated Capacity (kW)`, `Rotor Diameter (m)`, `Hub Height (m)`,
`Manufacturer`, `Model`, `Commissioning`, `Latitude`, `Longitude`.

The capacity-factor denominator for a province-month is the sum of turbine
ratings in that province that are in service for that month, times the hours
in the month. `Total Project Capacity (MW)` is not used: the register's own
README says it can disagree with the sum of ratings because of derating, and
it is repeated on every turbine of a project.

`Commissioning` is a year, or a span such as `2019/2021`. Of 7,841 rows,
957 (1,916 MW) are spans. A single year counts as in service for the whole
of that year and after. A span counts from 1 January of its last year. The
partial-year bias is then low: a turbine that commissioned in June is in the
denominator from January. The bias is largest in a province that is building
quickly. The alternative, holding a turbine out for its whole commissioning
year, biases the other way by a full year and throws out the only date the
register has. The span rule is the conservative reading of "complete".

Amended 2026-12-06. A project with a row in
`configs/curation/ca_commissioning_months.csv` takes that month instead of
the register date. The month counts from its first day, and the months
before it are not in service. A project with no row keeps the year rule.

**The harness cannot apply that rule today.** A country-level training split
loads one fleet, the fleet at the end of the training window
(`EntsoeFileSource.fleet_year`), and simulates it for every training year.
That compares a later fleet's winds with an earlier fleet's generation.
Alberta shows why that fails here. Counting only single-year commissioning,
Alberta is about 1,373 MW at the end of 2019 and about 3,595 MW at the end
of 2023, so the growth sits inside this window. A scalar fitted on that pair
would be absorbing fleet growth. This
is the frozen-denominator failure already on record for Ireland and the
Netherlands. The per-year weighting study
([`../results.md`](../results.md#per-year-fleet-weighting)) stopped before any
fit and does not answer it.

The region therefore needs one harness change, landed before the region and
gated so a fleet with no commissioning column is unchanged. Where the fleet
carries `commissioning_year`, a turbine is left out of a year's cluster mean
until its in-service year. Observations for that year use the same set in the
denominator. Existing country grids have no such column, so their factors
should not move. `data.py` is on the real-data pin list: the stamp is run,
and any pin that moves stops the change. The test that shows the filter
firing, and the test that shows it leaving a fleet without the column
unchanged, land in the same commit.

Two Quebec turbines at Raglan Mine sit at about 61.7°N, north of the shared
ERA5 box, whose north edge is 60°N. They are excluded, along with every
turbine at latitude above 60. The run does not set `allow_extrapolation`.
Both are 3 MW mine turbines (2014 and 2018). Their generation stays in
Quebec's total, and their 6 MW stays out of the fleet. Territorial turbines,
12 rows and 17.6 MW, are excluded with the territories.

Curve assignment reuses `assign_curves_from_library`, as New Zealand's
processing does. A turbine that cannot be matched is given the default curve
(`model_source` `default-uniform`), which is a real column of
`power_curves.csv`. The country-level run refuses a missing model key, so
processing must not emit one. The substituted share has to be zero. The
default-curve share is reported and is not a gate: it is not known until the
assignment is run.

## Region

| | |
|---|---|
| Region code | `CA` |
| Region stem | `ca` |
| Adapter | `statcan-ca` |
| `obs_level` | `country` |
| `obs_unit` | `country` |

`obs_unit` stays `country` because that is the closed list, and it is what
`SE-BZ` records for a per-cluster series. The cluster is the province. Cluster
ids are fixed, in the order
[`../design/canada-provinces.md`](../design/canada-provinces.md) already uses:
1 British Columbia, 2 Alberta, 3 Saskatchewan, 4 Manitoba, 5 Ontario,
6 Quebec, 7 New Brunswick, 8 Nova Scotia, 9 Prince Edward Island,
10 Newfoundland and Labrador. `cluster_list` is `[1, 10]`. The value 1
collapses every turbine to one cluster. The value 10 keeps the provinces.
Any other value raises, which is the country-level rule.

Processing writes those ids as a `cluster` column on the fleet file and on
the observation files. `Province_Territory` maps onto the list above, and
the same id is written on a turbine and on its province's observations.
The country-level path reads `cluster` from those files and does not assign
one. A fleet file without the column is refused at load, and an observation
file without it is read as one national series. A province outside the ten
fails processing, and no row is written without a `cluster`.

The correction model is `affine-wind`. The time slices in the config are
`fixed` and `season`, with the same month lists as `CA-ON`. The gate reads
`fixed` only. `season` is reported and does not decide.

ERA5 is the shared archive `era5/CA`, which on hand covers 2020-25. Training
observations are 2020-23 and the test observation is 2024. The year 2025 is
not read. The country-level loader reads every year in the archive and keeps
the years that join to the observation file, so those files are what hold the
window. The config box is the ten provinces' fleet with one 0.25° margin,
inside the Canada box `[-140.0, -52.0, 41.5, 60.0]`. The archive is not
fetched with `--region ca`, for the reason that page gives.

The window is the same four years as `CA-ON`, so Ontario's cluster is
reported beside that region's plant-level result. The two measure different
fleets. `CA-ON` is IESO plants of at least 20 MW, and this run is every
in-service register turbine in Ontario against the provincial series, which
includes industrial generation.
The comparison does not choose the cluster count or the time slice.

The series is already monthly, in calendar months, as Argentina's is. There
is no timezone conversion. Simulated capacity factors are UTC month bins. The
two differ by the offset at each edge, a few hours of a month. That caveat is
recorded on the region, as the Australian one is.

## Gates

Read in order. A later gate is not read if an earlier one has already
stopped the study. A province is not dropped and the rest fitted: `cluster_list`
is `[1, 10]`, and any other count raises, so a missing province stops the
study rather than changing the count after the audit.

The national number in every comparison is the capacity-weighted RMSE the
harness writes for a zonal country run. The uncorrected arm, the
single-cluster arm and the ten-cluster arm use the same weights. It is not a
sum of provincial generation.

**Capacity reference.** Statistics Canada table 25-10-0022-01, *Installed
plants, annual generating capacity by type of electricity generation*.
Documentation:
<https://www150.statcan.gc.ca/t1/tbl1/en/tv.action?pid=2510002201>. The bulk
file is `25100022-eng.zip`
(<https://www150.statcan.gc.ca/n1/tbl/csv/25100022-eng.zip>). The extract read
for this registration has file time 2026-10-19 and reference years 2006
through 2025. The audit selects on column names, which in that file sit at
the stated letters:

| Column | Letter in this extract | Kept value |
|---|---|---|
| `GEO` | B | The ten provinces. |
| `Class of electricity producer` | D | `Total all classes of electricity producer` |
| `Type of electricity generation` | E | `Wind power turbine` |
| `UOM` | F | `Kilowatts` only. Any other unit stops the audit. |
| `VALUE` | L | Annual installed capacity. `SCALAR_FACTOR` is `units`. |

The kept series is the same producer class as the generation series. `VALUE`
is kilowatts. The register side of the comparison is the sum of in-service
turbine ratings, also in kilowatts. A province-year with no `VALUE` stops the
study. In this extract every province has a value for each year 2020 through
2024.

The table is the Annual Electric Power Generating Stations Survey (survey
2193). It records plant capacity at the output terminals of the generating
units. It is not taken from the Canadian Wind Turbine Database, which sums
turbine ratings, so the audit is not the register compared with itself. The
Canada row equals the ten provinces plus the territories that report wind, in
each year 2020 through 2024. It is not a provincial figure, and the audit
does not use it. Redistribution follows the Statistics Canada Open Licence:
"Source: Statistics Canada, Table 25-10-0022-01." Nothing from the file is
committed. The fetch script writes it under the input root.

1. **Capacity audit, after the Statistics Canada inputs and before any fit.**
   For each province and each year from 2020 through 2024, the in-service
   register capacity is within 10% of the capacity reference for that
   province and year. The 10% is the tolerance at which the per-year
   weighting study stopped
   ([`../results.md`](../results.md#per-year-fleet-weighting)). A
   province-year outside 10% stops the study. Amended 2026-12-06: the rating
   of a project in `configs/curation/ca_commissioning_months.csv` may explain
   the gap in its commissioning year and the year before, which is a survey
   that booked the project a year early. The gap that remains is still held
   to 10%. In the same pass, each
   province's mean capacity factor over the training years is inside 0.08 to
   0.50 and no month is above 1, the floors in
   `pyvwf.loaders.country_obs_checks`, applied per province because that
   check is wrong on a stacked frame. No correction is fitted.
2. **Uncorrected spread, before any fit.** From the uncorrected run only,
   each province's monthly bias over the training years. The study stops
   when the range of the ten provincial mean biases is smaller than the
   median, across provinces, of the within-province standard deviation of
   the monthly bias. The provinces then do not differ by enough for ten
   clusters to earn a lower error than one.
3. **The stamp.** After the commissioning filter, the real-data stamp is
   unchanged for every existing row. A moved pin stops the study. The filter
   has leaked into a fleet that should not see it.
4. **Skill, on the test year, time slice `fixed`.** Both gains are resolved
   by the country-level resampling in `pyvwf.harness.bootstrap`: 1,000 paired
   draws of the 12 test-year months, seed 0. The gain is a difference of
   RMSE on the same drawn months. The 95% interval on the uncorrected RMSE
   minus the ten-cluster RMSE lies above zero, and so does the interval on
   the single-cluster RMSE minus the ten-cluster RMSE. The single-cluster
   fit is the one `assign_country_clusters` says a per-cluster method has to
   beat. The same fleet, years, curve library and ERA5 files are used for
   every arm.
5. **Fit quality.** No scalar lies outside 0.2 to 3.0, and no cluster's
   factor is refused, except a failure confined to Prince Edward Island,
   Newfoundland and Labrador, or Manitoba. Those three are named before the
   run as small fleets: a failure there is reported as a small-fleet failure
   and does not by itself fail this gate. A failure in any other province
   does. A lower RMSE with a degenerate fit is a negative result, and the
   factors are not reused. This is the rule in
   [`../design/limitations.md`](../design/limitations.md).

The kill criterion is any of gates 4 or 5 failing. The provincial design is
dropped. The single-cluster numbers are still reported.

## How it would be built

Three commits, if the proposal is accepted. Gate 1 is read after the second
and before the third. The training run follows the third commit. This
document is not one of the commits. The audit and the run are not commits.

1. The commissioning filter, with the firing test and the unchanged-fleet
   test. `data.py` is the module. A year is simulated for the turbines in
   service that year, and the same set is used for the scalar and the offset.
   Nothing in this commit is Canada-specific. Then
   `python scripts/dev/stamp.py realdata`.
2. The Statistics Canada inputs: `src/pyvwf/datasets/statcan_ca.py` (filters,
   the capacity factor, the commissioning parse), `scripts/fetch/statcan_ca.py`,
   `scripts/process/statcan_ca.py`, the `statcan-ca` adapter,
   `configs/regions/ca.toml`, and the shipped-config count in
   `tests/test_harness_regions.py`. Processing tests cover the producer-class
   and wind filters, a non-MWh unit, a span, a missing `STATUS`, the
   denominator, and `cluster` on the fleet and observation outputs, with
   British Columbia written as 1. The fast set runs them. The fetch script
   also writes `25100022-eng.zip`. That file is the capacity reference, not an
   observation series, so the processing tests stay on the generation file.
   No training run is in this commit.

   Gate 1 is run after this commit and before commit 3. It compares the
   in-service capacities from this processing with the capacity reference
   the fetch wrote, and it reads the training-year capacity-factor check in
   the same pass. No correction is fitted. If gate 1 stops the study, commit
   3 is not started.
3. One year at a time in `train_set`, which is the code the Canada run will
   call. For `obs_level = "country"` it passes `years=None`, so `prep_era5`
   opens every file in the archive and `.load()`s the whole window before the
   daily mean. The function then keeps monthly capacity factors. Evaluation
   already loads its one test year. `train_set` calls `prep_era5` once per
   calendar year, with the `years` argument it already has, simulates that
   year through the filter from the first commit, keeps the monthly means,
   and drops the year. `prep_era5` documents that one year matches the same
   year cut from a longer read, because derived roughness is filled within
   the calendar year. The fast test shows one call per year, and that the
   concatenated monthly means match one multi-year call on a fixture that
   fits in memory. Then `python scripts/dev/stamp.py realdata`.

The Canada training run comes after these three. It is started from the
repository root, through `scripts/dev/run_locked.py`, and it uses the
year-at-a-time path so the four training years are not in memory together.

`docs/guides/data-sources.md`, a runbook, and the sentence in
`../design/canada-provinces.md` wait until the region is actually added. A
scorecard row waits until the gates have been read.
