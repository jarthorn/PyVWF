# Canada as province regions

**Date:** 2026-11-28
**Scope:** How Canada maps onto PyVWF regions, and why its provinces share one
ERA5 archive.

Canada is not one data regime. Each province (or market operator) is its own
[region](../CONTEXT.md): one config, one adapter, one runbook, one findings
document. There is no Canada-wide country-level region. The territories
(Yukon, Northwest Territories, Nunavut) are out of scope.

Ontario (`CA-ON`, adapter `ieso-on`) is the first. It uses the turbine-level
branch with plant units from IESO Generator Output and Capability. Its plant
coordinates and turbine specifications come from the Canadian Wind Turbine
Database (`input/reference/cwtd/`), the Canada-wide turbine register, which a
later province can reuse. Later provinces choose their branch from their own
data: turbine-level where
per-unit series exist (for example Alberta / AESO), or the country-level
branch for a provincial aggregate series
([A country-level region](../guides/adding-a-region.md#a-country-level-region)).
Ontario is not the adapter or processing template for those later cases. The
turbine-level copy template remains New Zealand (`emi-nz`); aggregate
provinces follow the ENTSO-E path.

Naming mirrors `AU-NEM`: region stem `ca_on`, code `CA-ON`, and so on:

| Province | Region code | Region stem |
|---|---|---|
| British Columbia | `CA-BC` | `ca_bc` |
| Alberta | `CA-AB` | `ca_ab` |
| Saskatchewan | `CA-SK` | `ca_sk` |
| Manitoba | `CA-MB` | `ca_mb` |
| Ontario | `CA-ON` | `ca_on` |
| Quebec | `CA-QC` | `ca_qc` |
| New Brunswick | `CA-NB` | `ca_nb` |
| Nova Scotia | `CA-NS` | `ca_ns` |
| Prince Edward Island | `CA-PE` | `ca_pe` |
| Newfoundland and Labrador | `CA-NL` | `ca_nl` |

Acquisition and file order for a new province follow
[adding a region](../guides/adding-a-region.md), with the ERA5 exception
below.

## Shared ERA5 archive

All province configs read one archive, `era5/CA`, fetched once over a
Canada-wide box. Each config crops its own box at load time. This is the
pattern the European regions already use with `era5/EU_2026-09`
([ENTSO-E ERA5](../runbooks/entsoe.md#2-era5)).

The Canada box is `[-140.0, -52.0, 41.5, 60.0]` in config order
(`[lon_min, lon_max, lat_min, lat_max]`):

| Edge | Value | Why |
|---|---|---|
| West | -140.0 | British Columbia's western edge is about -139.1, at the Alaska border. One grid step of margin. |
| East | -52.0 | Cape Spear, Newfoundland, is about -52.6. |
| South | 41.5 | Middle Island, Ontario, is about 41.7. The box edge is the grid row below it. |
| North | 60.0 | The provinces' northern border with the territories. |

The north edge is 60°N because the territories are out of scope. Quebec's
Nunavik and Labrador reach north of that. A unit there stops the run with
`ExtrapolationError` unless excluded
([loaded ERA5 extent](../guides/output-structure.md#loaded-era5-extent-era5_extent)).
Do not set `allow_extrapolation = true` to silence that.

Each province's `[era5]` table points at the shared archive:

```toml
[era5]
path = "era5/CA"
bbox = [-95.5, -74.0, 41.5, 49.0]  # this province's fleet; each province sets its own
file_tag = "CA"
```

`path` and `file_tag` are the same in every province config; only `bbox`
differs. The province box covers the fleet with one grid step (0.25°) of
margin, not the province outline, and must lie inside the Canada box.

Do not run `scripts/fetch/era5.py --region <stem>` for a Canadian province.
That would write the province box into `era5/CA` under the shared file names.
Fetch the Canada archive as the [Ontario runbook](../runbooks/ca_on.md#2-era5)
shows, or check that `era5/CA` already holds the years the province needs.
