---
name: Canada fork setup
overview: Treat each Canadian province as its own PyVWF region, starting with Ontario (IESO) as a turbine-level region named for upstream contribution. Do not use Ontario as the template for later provinces, whose data regimes differ.
todos:
  - id: licence-ieso
    content: "Phase 0: IESO row in docs/guides/data-sources.md; human confirms licence and redistribution"
    status: pending
  - id: config-ca-on
    content: "Phase 1: configs/regions/ca_on.toml + harness region test pins; human reviews seasons/years/box/clusters"
    status: pending
  - id: fetch-process-adapter
    content: "Phases 2-4: fetch/process/adapter for ieso-on (NZ template), stop at each gate"
    status: pending
  - id: runs-writeup
    content: "Phases 5-6: locked train/evaluate, curve audit, findings-doc + runbook; propose commits only"
    status: pending
isProject: false
---

# Canada fork: province regions, Ontario first

## How PyVWF maps onto Canada

PyVWF already models "one data regime = one region." AU-NEM is one market; US is one national EIA source. Canada is not one regime, so **do not add a Canada-wide region**. Add one region per province (or per distinct source), each with its own config, adapter, runbook and findings.

Ontario sets the **first** region only. Later provinces pick their own pipeline branch from their data:

| Province data | Pipeline | Example |
|---|---|---|
| Hourly per-unit generation (IESO, AESO) | Turbine-level (`obs_level = "turbine"`), `obs_unit` = turbine / farm / plant as the series actually measures | Ontario, Alberta |
| Province-wide monthly aggregate only | Still its own region, but the country-level branch (`obs_level = "country"`): one series over a provincial grid. That branch means "one aggregate series," not "all of Canada." | Later provinces |

Ontario is **not** copied as the adapter or processing template for those later cases. NZ (`emi-nz`) remains the turbine-level copy template for Ontario; ENTSO-E remains the template if a later province only has aggregates.

```mermaid
flowchart TD
  fork[Fork keeps upstream regions]
  on[CA-ON turbine-level IESO]
  ab[CA-AB later AESO]
  other[Later provinces own branch]
  fork --> on
  on -.->|same naming pattern only| ab
  on -.->|do not copy adapter| other
```

## Fork hygiene (keep upstream contribution open)

- **Keep the full upstream tree.** Do not delete existing regions, adapters or tests. Upstream PRs stay small and reviewable if Canada files are additive.
- **Track upstream.** Add `upstream` remote; rebase or merge periodically. Work on topic branches, never rewrite `main` history you may push as a PR base.
- **Branch per region:** `region/ca-on`, then `region/ca-ab`, etc. One concern per branch / PR, matching [AGENTS.md](AGENTS.md).
- **Commit nothing under `input/`.** Raw IESO downloads, processed observations and ERA5 stay under a git-ignored input root (`PYVWF_INPUT`). Licence and redistribution gates stay human-owned.
- **Do not push, merge to upstream `main`, tag or release.** Propose; stop.

## Naming (locked for Ontario and later provinces)

Mirror `AU-NEM` / `au_nem`: Canada-prefixed codes so short province codes never collide and upstream can accept the files as-is.

| Item | Value |
|---|---|
| Region stem | `ca_on` |
| Region code | `CA-ON` |
| Config | [configs/regions/ca_on.toml](configs/regions/ca_on.toml) |
| Adapter module | `ieso_on` |
| Registry name | `ieso-on` |
| `countries` on the adapter | `("CA-ON",)` |
| Observations path | `input/observations/turbine/CA-ON/` |
| ERA5 | `era5/CA_ON`, `file_tag = "CA_ON"`, bbox = Ontario only (not a Canada-wide box) |
| Runbook / findings | `docs/runbooks/ca_on.md`, `docs/findings/region-ca_on.md` |

Later: `ca_ab` / `CA-AB` / `aeso_ab`, and so on. Shared helpers only when two provinces truly share transforms; no premature `canada.py` god-module.

## What to add for Ontario (in order)

Follow the gated `new-region` skill and [docs/guides/adding-a-region.md](docs/guides/adding-a-region.md). **Stop for human sign-off after every phase.** Template to copy: NZ (`emi_nz` / `nz.toml`); Chile as cross-check. Do not invent a parallel file list.

1. **Licence** — Row in [docs/guides/data-sources.md](docs/guides/data-sources.md) for IESO (access route + open / mixed / confidential). Human confirms redistribution before any committed curation cells.
2. **Config** — `configs/regions/ca_on.toml`: `source = "ieso-on"`, `obs_level = "turbine"`, explicit NH season months, train/test years, Ontario bbox, conservative `cluster_list` (ceiling = units that reach the clusterer in training years). Raise counts / pins in [tests/test_harness_regions.py](tests/test_harness_regions.py).
3. **Fetch** — `scripts/fetch/ieso_on.py` → `<input-root>/raw/ieso/`; ERA5 via `scripts/fetch/era5.py --region ca_on` (combine if the box needs it).
4. **Process** — Curated tables under `configs/curation/ca_on_*.csv` with per-row source columns; `src/pyvwf/datasets/ieso_on.py` (frame transforms only); `scripts/process/ieso_on.py` writing `ca_on_md.csv`, `ca_on_obs.csv`, `join_report.md`. Curve assignment via `assign_curves_from_library` as NZ does. State the capacity-factor denominator in the runbook.
5. **Adapter** — `src/pyvwf/sources/ieso_on.py` + import in `sources/__init__.py`; processing/adapter tests; built-in adapters table row.
6. **Runs** — Clean-tree train/evaluate through `scripts/dev/run_locked.py`; curve-match audit entry; full metrics table before any prose.
7. **Write-up** — Findings + scorecard via `findings-doc` skill; finish runbook.

## Fork-only orientation (optional, small)

If you want a single place that says "Canada = one region per province, Ontario first, later provinces choose their branch," add a short design note under `docs/design/` (e.g. canada provinces) that links to CONTEXT terms and the adding-a-region guide. Do **not** put strategy prose in README or the scorecard. Skip this file until after phase 0 if you prefer zero extra docs.

## Explicit non-goals for this setup

- No Canada-wide config or ENTSO-E-style Canada country region.
- No shared ERA5 Canada box yet (per-province boxes; revisit only for transfer studies).
- No Alberta/AESO work until Ontario has completed its licence and config stops.
- No assumption that monthly aggregate provinces copy IESO code.
