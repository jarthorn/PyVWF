# Canada as province regions

**Date:** 2026-11-25
**Scope:** How this fork maps Canada onto PyVWF regions.

Canada is not one data regime. Each province (or market operator) is its own
[region](../CONTEXT.md): one config, one adapter, one runbook, one findings
document. There is no Canada-wide country-level region.

Ontario (`CA-ON`, adapter `ieso-on`) is the first. It uses the turbine-level
branch with plant units from IESO Generator Output and Capability. Later
provinces choose their branch from their own data: turbine-level where
per-unit series exist (for example Alberta / AESO), or the country-level
branch for a provincial aggregate series. Ontario is not the adapter or
processing template for those later cases. The turbine-level copy template
remains New Zealand (`emi-nz`); aggregate provinces follow the ENTSO-E path.

Naming mirrors `AU-NEM`: region stem `ca_on`, code `CA-ON`, and so on for
other provinces (`ca_ab` / `CA-AB`). Per-province ERA5 boxes stay separate
until a transfer study needs a shared Canada box.

Acquisition and file order for a new province follow
[adding a region](../guides/adding-a-region.md).
