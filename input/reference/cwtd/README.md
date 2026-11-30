# Canadian Wind Turbine Database

Natural Resources Canada publishes the Canadian Wind Turbine Database: one row
per installed turbine, with its location, hub height, rotor, manufacturer and
model. Ontario plant metadata is taken from the English workbook in this
directory. A later province can use the same file.

NRCan publishes no version number. The Open Government record was modified on
2026-04-24. This copy was fetched on 2026-11-29. Its sha256 is
`e3f7b51dc062b94fd442e41727bc787030534992ce36c70d012fb0662acdd558`.
The record's latest addition is Wild Rose 2, commissioned on 2025-09-16, and
this workbook includes it.

- Record: <https://open.canada.ca/data/en/dataset/79fdad93-9025-49ad-ba16-c26d718cc070>
- Workbook: <https://ftp.cartes.canada.ca/pub/nrcan_rncan/Wind-energy_Energie-eolienne/wind_turbines_database/Wind_Turbine_Database_en.xlsx>
- Licence: <https://open.canada.ca/en/open-government-licence-canada>

The record page states no attribution sentence of its own. Redistributions
therefore carry the licence's statement:

> Contains information licensed under the Open Government Licence – Canada.

Total project capacity on the record is taken from public sources and may not
equal the sum of turbine ratings, because of derating. Turbine numbers in the
workbook are not the developer's asset numbers. A refresh replaces this
workbook and updates the date, the fetch date and the sha256 above in the
same commit.
