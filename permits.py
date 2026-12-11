"""
Issued permits, downloaded fresh: NYC Parks' "Download Permit Data By Park" spreadsheet, one per park.

    GET https://www.nycgovparks.org/permits/field-and-court/issued/<PARK CODE>/csv
    -> "Start","End","Field","Sport or Event Type","Event Name","Organization","Event Status"

No sign-in: it is the public download under Parks' field map. The uploaded planner.json carries the
same permits as they stood at its last build; this reads them again at every pending read (before
it, see pending.run_and_record), for every park planner.json has, and writes permits.json beside it:

    {"generatedAt": ..., "parks": {"<code>": "<when its download last answered, ISO UTC>"},
     "rows": [[code, field, "YYYY-MM-DD", startMinute, endMinute, holder, type, age, home], ...]}

Each park keeps its last answered download: a refused or failed one keeps the one before, and each
read starts with the parks holding a priority field, then the parks answered longest ago, so even a read Parks cuts short moves every park
along in turn. Where a park's download is newer than planner.json's permits (its scrapedAt), the
page takes that park's permits from today on from these rows (Orlando, 2026-12-09: permits as fresh
as the pending read, without the Mac): a permit gone from the download has been cancelled, and its
hours are free. Any other park keeps planner.json's. A 404, a blank spreadsheet or Parks' "no field usage" note (no_usage) is a park with no
permits, as Parks' own page warns and the Mac's download (pnr-scraper) reads it. Rows follow planner.json's build (pnr-scraper build_planner_data.py): `type` is the
sport or event type, or the event name where the type is blank or "Miscellaneous" (Parks files
closures that way); `holder` is "Holder not published" where Parks gives none; an end past midnight
or on a later day is 1440; `age` is "Y"/"A" from an event name ending "- Youth"/"- Adult"; `home`
is 1 for a holder in HOME_HOLDERS.

Parks' bot protection answers a refused request with a 202 challenge page; from a home address it
cuts in after about 110 quick requests, and here after about 170 (2026-12-10: 171 of 197). Three
refusals in a row stop the download (the rest are "skipped"): those parks keep their last download,
or planner.json's. CATCHUP_GAPS[0] after the download ended (alongside the pending read, which uses
another address on the same site and was never refused for it: 2026-12-10, 13,186 requests straight
after a refused download) catch_up re-reads every park planner.json has that did not answer since the
download started: the skipped and refused ones, and any park a planner.json uploaded meanwhile added.
Refused again, it tries once more CATCHUP_GAPS[1] after that (Orlando, 2026-12-10: finish the job well
before the next full read, 6 h on). /status counts every pass as one, and says the download was blocked
only when parks are still unread after the last catch-up, which the club's morning check reports.

Environment: PERMITS_DELAY seconds between requests (default 3); HOME_HOLDERS as pending.py.
"""
import csv
import io
import json
import os
import re
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timezone

URL = "https://www.nycgovparks.org/permits/field-and-court/issued/{}/csv"
HEADER = ["Start", "End", "Field", "Sport or Event Type", "Event Name", "Organization", "Event Status"]
AGE = re.compile(r"-\s*(Youth|Adult)\b", re.I)
STATUS = {}   # the last download, for /status
COUNTS = ("ok", "empty", "refused", "failed", "skipped")
# Seconds before each catch-up: the first after the download ended, the second after the first
# catch-up ended. On the Mac (pnr-scraper) Parks' block lasted 17-19 minutes after the last request;
# a catch-up inside it reads nothing, and one refused again waits longer before the last try.
CATCHUP_GAPS = (20 * 60, 60 * 60)
CATCHUP_GAP = CATCHUP_GAPS[0]


def fetch(code, ua, timeout=30):
    req = urllib.request.Request(URL.format(urllib.parse.quote(code)),
                                 headers={"User-Agent": ua, "Accept": "text/csv,*/*"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.read().decode("utf-8-sig", "replace")
    except urllib.error.HTTPError as e:
        return e.code, ""
    except Exception:  # noqa: BLE001 — network trouble is a failure, never "no permits"
        return 0, ""


def no_usage(body):
    """Parks' own answer for a park with no permits, as Railway is given it (2026-12-09, all 54
    such parks): a title line and a note, no permit list.
        "Field and Court Usage Report for Banneker Playground"
        "There is no field usage information ..."
    Read strictly, so nothing else can pass for "no permits": short, that title first, that
    note, and no "Start" header anywhere."""
    text = body.strip()
    return (len(text) < 1000 and text.startswith('"Field and Court Usage Report for ')
            and "There is no field usage" in text and '"Start"' not in text)


def classify(status, body):
    """ok (Parks' spreadsheet), empty (a park with no permits: 404 or a blank answer), refused (the
    bot protection, or no answer at all) or failed. A challenge page is never "no permits"."""
    if status in (0, 202, 403, 429):
        return "refused"
    if status == 404 or (status == 200 and not body.strip()):
        return "empty"
    if status == 200 and body.lstrip().startswith('"Start"'):
        return "ok"
    if status == 200 and no_usage(body):
        return "empty"
    if status == 200 and "<html" in body[:500].lower():
        return "refused"
    return "failed"


def minutes(t):
    """'7:30 p.m.' -> minutes after midnight."""
    clock, half = t.strip().lower().replace(".", "").split()
    h, m = (int(x) for x in clock.split(":"))
    return h % 12 * 60 + (720 if half == "pm" else 0) + m


def parse(code, body, lo, hi, home=frozenset()):
    """Rows of one park's spreadsheet dated lo..hi (ISO dates), as permits.json rows."""
    out, seen = [], set()
    for r in csv.DictReader(io.StringIO(body)):
        start, end = (r.get("Start") or "").strip(), (r.get("End") or "").strip()
        if not start or not end:
            continue
        sd, st = start.split(" ", 1)
        ed, et = end.split(" ", 1)
        day = datetime.strptime(sd, "%m/%d/%Y").date().isoformat()
        if not (lo <= day <= hi):
            continue
        s, e = minutes(st), minutes(et)
        if ed != sd or e <= s:
            e = 1440
        org = (r.get("Organization") or "").strip() or "Holder not published"
        kind = (r.get("Sport or Event Type") or "").strip()
        name = (r.get("Event Name") or "").strip()
        if kind in ("", "Miscellaneous") and name:
            kind = name
        m = AGE.search(name)
        row = [code, (r.get("Field") or "").strip(), day, s, e, org, kind or "Permit",
               m.group(1)[0].upper() if m else "", 1 if org.lower() in home else 0]
        if tuple(row) not in seen:   # Parks lists the odd permit twice: count it once
            seen.add(tuple(row))
            out.append(row)
    return out


def _load(data_dir):
    try:
        with open(os.path.join(data_dir, "permits.json")) as f:
            doc = json.load(f)
        if isinstance(doc.get("parks"), dict) and isinstance(doc.get("rows"), list):
            return doc
    except (OSError, ValueError, AttributeError):
        pass
    return {"parks": {}, "rows": []}


def collect(data_dir, ua, delay=None, log=print, codes=None):
    """Download the parks' spreadsheets, longest-answered first, and write permits.json."""
    delay = float(os.environ.get("PERMITS_DELAY", "3")) if delay is None else delay
    home = frozenset(h.strip().lower() for h in os.environ.get("HOME_HOLDERS", "").split(",") if h.strip())
    with open(os.path.join(data_dir, "planner.json")) as f:
        planner = json.load(f)
    old = _load(data_dir)
    want = sorted({p["code"] for p in planner.get("parks", [])})
    codes = codes or _in_order(planner, old, want)
    lo, hi = date.today().isoformat(), planner["rangeEnd"]
    st = {"started": datetime.now(timezone.utc).isoformat(timespec="seconds"), "parks": len(codes)}
    seen, fresh, rows, refused_run, odd = {}, {}, [], 0, {}
    for code in codes:
        if refused_run >= 3:
            seen[code] = "skipped"
            continue
        status, body = fetch(code, ua)
        verdict = classify(status, body)
        if verdict == "ok":
            try:
                rows.extend(parse(code, body, lo, hi, home))
            except (ValueError, KeyError) as e:
                verdict = "failed"
                log(f"permits: {code} unreadable: {e}")
        seen[code] = verdict
        if verdict != "ok":   # what a refused or failed park got back, for /status
            k = f"{status} {verdict}: {' '.join(body[:80].split())}".strip()
            odd.setdefault(k, []).append(code)
        if verdict in ("ok", "empty"):
            fresh[code] = datetime.now(timezone.utc).isoformat(timespec="seconds")
        refused_run = refused_run + 1 if verdict == "refused" else 0
        time.sleep(delay)
    counts = {k: sum(1 for v in seen.values() if v == k) for k in COUNTS}
    st.update(counts, answers={k: [len(v)] + v[:3] for k, v in odd.items()}, rows=len(rows), finished=datetime.now(timezone.utc).isoformat(timespec="seconds"),
              blocked=counts["refused"] + counts["skipped"] > 0)
    if fresh:
        parks = {c: t for c, t in old["parks"].items() if c in want and c not in fresh}
        parks.update(fresh)
        keep = [r for r in old["rows"] if r[0] in parks and r[0] not in fresh and r[2] >= lo]
        doc = {"generatedAt": st["finished"], "parks": parks, "rows": keep + rows}
        fd, tmp = tempfile.mkstemp(dir=data_dir, prefix=".permits-")
        with os.fdopen(fd, "w") as f:
            json.dump(doc, f, separators=(",", ":"))
        os.replace(tmp, os.path.join(data_dir, "permits.json"))
    STATUS.clear()
    STATUS.update(st)
    log(f"permits: {counts} parks, {len(rows)} permits")
    return st


def _in_order(planner, old, codes):
    """Parks holding one of the club's priority fields first (Orlando, 2026-12-09), then the rest;
    within each, the park answered longest ago first."""
    pri = {planner["parks"][f["p"]]["code"] for f in planner.get("fields", []) if f.get("pri")}
    return sorted(codes, key=lambda c: (c not in pri, old["parks"].get(c, ""), c))


def unread(data_dir, since):
    """The parks planner.json has that have not answered since `since` (ISO UTC), in read order."""
    with open(os.path.join(data_dir, "planner.json")) as f:
        planner = json.load(f)
    old = _load(data_dir)
    want = sorted({p["code"] for p in planner.get("parks", [])})
    return _in_order(planner, old, [c for c in want if old["parks"].get(c, "") < since])


def catch_up(data_dir, ua, st, delay=None, log=print, sleep=time.sleep, now=None, gap=CATCHUP_GAP):
    """Re-read the parks the download `st` did not answer, and fold the result into `st`.

    None when every park answered. Otherwise waits until `gap` seconds after the last pass ended
    (the download, or the catch-up before this one), reads the rest, and counts every pass as one:
    ok and empty are the passes' sum, refused, failed and skipped what is still unread, and
    `blocked` is true only if a park still is. The download's own counts are kept under firstPass,
    the latest catch-up's under catchUp (`attempt` says which)."""
    if st.get("error") or not st.get("started"):
        return None
    if not unread(data_dir, st["started"]):
        return None
    now = now or datetime.now(timezone.utc)
    prev = st.get("catchUp") or {}
    ended = datetime.fromisoformat(prev.get("finished") or st.get("finished") or st["started"])
    wait = gap - (now - ended).total_seconds()
    if wait > 0:
        log(f"permits: catch-up in {wait / 60:.0f} min")
        sleep(wait)
    codes = unread(data_dir, st["started"])   # again: a planner.json may have come meanwhile
    if not codes:
        return None
    cst = collect(data_dir, ua, delay=delay, log=log, codes=codes)
    first = {k: st.get(k, 0) for k in COUNTS}
    st.setdefault("firstPass", first)
    st.update(catchUp={k: cst.get(k) for k in ("started", "finished", "parks", *COUNTS, "rows", "answers")},
              parks=first["ok"] + first["empty"] + len(codes),
              ok=first["ok"] + cst["ok"], empty=first["empty"] + cst["empty"],
              refused=cst["refused"], failed=cst["failed"], skipped=cst["skipped"],
              rows=st.get("rows", 0) + cst["rows"], blocked=cst["blocked"])
    st["catchUp"]["attempt"] = prev.get("attempt", 0) + 1
    STATUS.clear()
    STATUS.update(st)
    log(f"permits: catch-up read {cst['ok'] + cst['empty']} of {len(codes)} parks"
        f"{' — still blocked' if cst['blocked'] else ''}")
    return cst
