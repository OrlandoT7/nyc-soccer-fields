# NYC Soccer Fields

Find NYC Parks soccer fields that stay free all season, and see who holds the rest.

NYC Parks publishes every issued field permit, but one field at a time. This page puts all 353
fields that allow soccer on one search and one 3D map:

- **Find a field.** Pick a weekday and a time, or a whole day, and see which fields are free on
  that slot every week of the season. Each field shows its day as a bar (free, booked, dark after
  dusk, closed for works) and its weeks as a strip. Hover any part to see who holds it and when.
- **Map.** Every field in the city, coloured by what is happening at the chosen moment. Drag
  through the day, step through the week, pick a borough. The detailed view adds who holds the
  permits in view, filterable by holder, for this week, the rest of the season or next season.
- **Application windows.** When NYC Parks' renewal, new-application and remaining-period windows
  open and close, as cards and as a calendar.
- **Costs.** An estimate per slot from the Parks hourly rates for the surface, plus lights after dusk.

It can also be set up for one organisation (a league, a club) whose own permits and pending
requests the data flags: the page then adds that organisation's time, week and totals. Without
that setting it is a plain finder for anyone.

## How it works

```
scraper (separate, runs on a schedule)
   │  reads the NYC Parks permit calendars and NYC Open Data
   ▼
planner.json + geo.json ──POST /upload──▶ server.py ──▶ public/index.html (all searching in the browser)
```

- `public/index.html` is the whole app: one static page, no build step, no framework. It loads
  `planner.json` (about 1.4 MB: fields, permits, free windows, dusk times) and `geo.json`
  (shoreline, park and field outlines) and does every search client-side.
- `server.py` serves the page and the data, optionally behind Google sign-in limited to one
  Workspace domain, and takes uploads of new data. Standard library only.
- The data is not in this repository. A scraper builds it and uploads it with `scripts/upload.py`.
  [docs/DATA.md](docs/DATA.md) describes the format.

## Run it

```bash
DATA_DIR=./data PUBLIC_ACCESS=1 python3 server.py      # then open http://127.0.0.1:8080
```

`DATA_DIR` needs a `planner.json` and `geo.json`. The server listens on `127.0.0.1` unless `HOST`
says otherwise.

Tests: `python3 -m unittest discover tests`

## Deploy (Railway, or any container host)

The `Dockerfile` runs the server on `0.0.0.0:$PORT`. Mount a volume and point `DATA_DIR` at it.

| Variable | |
|---|---|
| `DATA_DIR` | the volume mount, e.g. `/data` |
| `UPLOAD_KEY` | a long random string; the scraper sends it to upload data |
| `PUBLIC_ACCESS=1` | serve without sign-in, **or** set all of: |
| `GOOGLE_CLIENT_ID`, `GOOGLE_CLIENT_SECRET` | a Google OAuth web client; redirect URI `<PUBLIC_URL>/auth/callback` |
| `SESSION_SECRET` | a long random string |
| `PUBLIC_URL` | the site's address, no trailing slash |
| `ALLOWED_DOMAIN` | the Google Workspace domain allowed to sign in |
| `EXTRA_ALLOWED_EMAILS` | optional, comma-separated outside addresses |
| `SITE_TITLE`, `HOME_ORG`, `HOME_ORG_FULL`, `HOME_SOURCE` | optional, see `server.py` |

Then upload the data:

```bash
SOCCER_FIELDS_URL=https://… SOCCER_FIELDS_UPLOAD_KEY=… python3 scripts/upload.py path/to/data
```

`/status` shows when the data was last uploaded and how old the permits are.

## Sources

NYC Parks issued permits and field availability; NYC Open Data: borough boundaries (`gthc-hcne`),
parks properties (`enfh-gkve`), athletic facilities (`qnem-b8re`), neighbourhood tabulation areas
(`9nt8-h7nd`). Not affiliated with NYC Parks.
