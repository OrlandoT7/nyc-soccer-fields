# Data format

The page reads two JSON files. Both are built outside this repository and uploaded to the server.
Times are **minutes after midnight**, New York time. Days are **day offsets from `rangeStart`**
(0 = `rangeStart`). Rows are arrays, not objects, to keep the file small.

## planner.json

| Key | Shape | |
|---|---|---|
| `scrapedAt` | `"2026-12-08T10:30"` | when the permits were read from NYC Parks |
| `generatedAt` | ISO time | when this file was built |
| `rangeStart`, `rangeEnd` | `"YYYY-MM-DD"` | the dates covered |
| `seasons` | `[{name, start, end}]` | Parks seasons inside the range, in order |
| `dusk` | `[minutes]`, one per day | after this, unlit fields count as dark |
| `parks` | `[{code, name, boro, ll, nb, sub, bus}]` | Parks property code, name, borough letter (`M B Q X R`), `[lat, lng]`, neighbourhood. Optional `sub`: `[[station, "A C E", walk minutes]]`, nearest first; `bus`: route names, nearest stop first |
| `fields` | `[{p, id, sport, surf, lit, full, dims, youth, ll}]` | `p` = index into `parks`; `id` as Parks names it (`Soccer-01`); sport code (`SCR`, `FTB`, `FFB`, `MPPA`); surface; floodlit; full-size; dimensions; youth-only; `[lat, lng]` |
| `free` | `[[field, day, start, end]]` | open windows Parks shows as bookable |
| `held` | `[[field, day, start, end, org, type, home]]` | issued permits. `org` indexes `orgs`, `type` indexes `types`. `home` is `1` when the permit belongs to the home organisation, else `0` |
| `pending` | `[[field, day, start, end]]` | optional. Slots with a request Parks has not issued yet (the server also reads these itself into `pending.json`, by field `sys` and date). Shown grey as "Pending request": never free, never counted in any group's hours |
| `orgs` | `[name]` | permit holders as Parks files them |
| `types` | `[name]` | permit types; ones matching `maintenance`, `turf care` or `closure` count as closed for works, not booked |
| `ours` | `[[field, day, start, end, status, request]]` | optional: the home organisation's requests not yet issued. `status` indexes `statuses`; `request` is the Parks request number |
| `statuses` | `[name]` | optional |
| `filed` | `[[kind, "YYYY-MM-DD"]]` | optional: when the home organisation filed each request; `kind` is `renew`, `copy` or `new` |

`home`, `ours`, `statuses` and `filed` matter only when the server sets `HOME_ORG`. Without it the
page treats every permit the same and ignores requests.

## geo.json

Three GeoJSON FeatureCollections, simplified for the web:

| Key | |
|---|---|
| `shore` | borough shorelines (NYC Open Data `gthc-hcne`) |
| `parks` | park outlines (`enfh-gkve`); `properties.p` is the index into `planner.json` `parks` |
| `fields` | field outlines (`qnem-b8re`); `properties.f` is the index into `planner.json` `fields` |
