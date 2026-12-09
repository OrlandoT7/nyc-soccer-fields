"""
Rebuild planner.json's day-to-day half on the server, so the page stays current without the club's
computer (Orlando, 2026-12-09: the Mac needed for nothing but the club's sign-in).

planner.json has two halves. The catalogue (parks, fields, each field's opening hours, map ids,
transit, neighbourhoods; geo.json beside it) changes when Parks' facility list does, a few times a
year, and comes from the last upload. The rest changes daily, and this rebuilds it from what the
server holds:

    the window      today (New York) to the end of the Parks season after this one
    held            each park's permits: permits.json where its download is newer than when
                    planner.json's permits for that park were read (parkRead), else planner.json's
                    own, moved to the new window
    free            pnr-scraper's slot finder (find_available_slots.py) and its dusk step
                    (build_planner_data.py), the rules page's slotFree also follows: open 8 am,
                    close at the seasonal step raised to the latest close Parks has granted the
                    field that month and to its lights-off time when lit, grass closed December to
                    February, pieces under an hour dropped; then an unlit field (or one with
                    portable lights before its own lights come) is free from the plain seasonal
                    close to dusk (portable: 10 pm) on a day with any free piece. A field without
                    `hours` keeps planner.json's free rows.
    the club's own  club.json, when uploaded (upload_club in pnr-scraper), else planner.json's

It matches pnr-scraper's build_planner_data.py row for row given the same permits
(tests/test_rebuild.py). Run after every permit download (pending.run_and_record) when
SERVER_BUILD=1, and after a club.json upload.

club.json (no personal data):
    {"generatedAt": ..., "ours": [[parkCode, field, "YYYY-MM-DD", start, end, status, requestNum]],
     "filed": [[kind, "YYYY-MM-DD"]], "seasonRequests": {...}, "seasonStatus": {...}}
"""
import json
import math
import os
import shutil
import tempfile
import threading
from datetime import date, datetime, timedelta, timezone

import pending

OPEN, MIN_FREE, PORTABLE_CLOSE, LIT_FALLBACK = 480, 60, 1320, 1380
NYC = (40.73, -73.94)
LOCK = threading.Lock()   # a club.json upload and a download can both ask for one
STATUS = {}               # the last rebuild, for /status


def dst_end(y):
    d = date(y, 11, 1)
    return d + timedelta(days=(6 - d.weekday()) % 7)


def step_close(d):
    """The slot finder's seasonal close for an unlit field, minutes (get_close_time)."""
    m = d.month
    if 4 <= m <= 9:
        return 1200
    if m in (3, 10) or (m == 11 and d < dst_end(d.year)):
        return 1140
    return 960


def dusk(day):
    """End of civil twilight in New York, wall-clock minutes to 15 (build_planner_data.dusk)."""
    lat = math.radians(NYC[0])
    g = 2 * math.pi / 365 * (day.timetuple().tm_yday - 1)
    eqt = 229.18 * (0.000075 + 0.001868 * math.cos(g) - 0.032077 * math.sin(g)
                    - 0.014615 * math.cos(2 * g) - 0.040849 * math.sin(2 * g))
    decl = (0.006918 - 0.399912 * math.cos(g) + 0.070257 * math.sin(g)
            - 0.006758 * math.cos(2 * g) + 0.000907 * math.sin(2 * g)
            - 0.002697 * math.cos(3 * g) + 0.00148 * math.sin(3 * g))
    ha = math.degrees(math.acos(math.cos(math.radians(96)) / (math.cos(lat) * math.cos(decl))
                                - math.tan(lat) * math.tan(decl)))
    utc_min = 720 - 4 * (NYC[1] - ha) - eqt
    noon = datetime(day.year, day.month, day.day, 17, tzinfo=timezone.utc)
    off = pending.eastern_offset(noon).total_seconds() / 60
    return int(round((utc_min + off) / 15) * 15)


def parks_season(d):
    y = d.year
    if d.month == 12:
        return f"Winter {y + 1}", date(y, 12, 1), date(y + 1, 3, 31)
    if d.month <= 3:
        return f"Winter {y}", date(y - 1, 12, 1), date(y, 3, 31)
    if d.month <= 8:
        return f"Spring/Summer {y}", date(y, 4, 1), date(y, 8, 31)
    return f"Fall {y}", date(y, 9, 1), date(y, 11, 30)


def parks_horizon(today):
    return parks_season(parks_season(today)[2] + timedelta(days=1))[2]


def free_of(field, day, busy, dusk_min):
    """[[start, end]] free on one field-day around `busy` [[start, end]]; None without hours."""
    h = field.get("hours")
    if not h:
        return None
    m = day.month
    if m in (12, 1, 2) and not h["syn"]:
        return []
    step = step_close(day)
    close = max(step, h["granted"][m - 1] or 0)
    if h["lit"]:
        close = max(close, h["end"] or LIT_FALLBACK)
    if close <= OPEN:
        return []
    out, t = [], OPEN
    for s, e in sorted((max(s, OPEN), min(e, close)) for s, e in busy):
        if s >= e:
            continue
        if s > t and s - t >= MIN_FREE:
            out.append([t, s])
        t = max(t, e)
    if close > t and close - t >= MIN_FREE:
        out.append([t, close])
    portable = field.get("portable")
    if out and not (field["lit"] and not portable) and not (portable and day.isoformat() >= field.get("lightsFrom", "9")):
        b = PORTABLE_CLOSE if portable else dusk_min
        if step < b:
            t, extra = step, []
            for s, e in sorted([tuple(x) for x in out] + [tuple(x) for x in busy]):
                if e <= t or s >= b:
                    continue
                if s > t:
                    extra.append([t, s])
                t = max(t, e)
            if t < b:
                extra.append([t, b])
            out += extra
    return out


def ny_minute(iso_utc):
    """'2026-12-09T13:00:34+00:00' -> '2026-12-09T08:00', New York wall time."""
    utc = datetime.fromisoformat(iso_utc).astimezone(timezone.utc)
    return (utc + pending.eastern_offset(utc)).replace(tzinfo=None).isoformat(timespec="minutes")


def _read(path, default=None):
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def rebuild(base, permits=None, club=None, today=None, now=None):
    """The new planner.json, from the last one (`base`), permits.json and club.json (dicts)."""
    today = today or pending.ny_now().date()
    now = now or datetime.now(timezone.utc)
    permits, club = permits or {"parks": {}, "rows": []}, club or {}
    start, end = today, parks_horizon(today)
    old_start = date.fromisoformat(base["rangeStart"])
    shift = (start - old_start).days
    n_days = (end - start).days + 1
    parks, fields = base["parks"], base["fields"]
    field_ix = {(parks[f["p"]]["code"], f["id"]): i for i, f in enumerate(fields)}

    # Which parks take the download: one newer than that park's permits in the base. parkRead is
    # per park (a sweep spans runs, often two mornings); a base without it has scrapedAt for all.
    built = base["scrapedAt"]
    read = {p["code"]: (base.get("parkRead") or {}).get(p["code"], built) for p in parks}
    fresh = {c: ny_minute(t) for c, t in (permits.get("parks") or {}).items()
             if c in read and ny_minute(t) > read[c]}
    read.update(fresh)

    orgs, org_ix, types, type_ix = [], {}, [], {}

    def ix(table, lookup, v):
        if v not in lookup:
            lookup[v] = len(table)
            table.append(v)
        return lookup[v]

    held, seen = [], set()

    def add(row):
        t = tuple(row)
        if t not in seen:
            seen.add(t)
            held.append(row)

    for h in base["held"]:     # carried: parks without a newer download
        d = h[1] - shift
        if 0 <= d < n_days and parks[fields[h[0]]["p"]]["code"] not in fresh:
            add([h[0], d, h[2], h[3], ix(orgs, org_ix, base["orgs"][h[4]]),
                 ix(types, type_ix, base["types"][h[5]]), h[6], h[7]])
    for code, field, day, s, e, org, kind, age, home in permits.get("rows") or []:
        fi = field_ix.get((code, field))
        if code not in fresh or fi is None:
            continue
        d = (date.fromisoformat(day) - start).days
        if 0 <= d < n_days:
            add([fi, d, s, e, ix(orgs, org_ix, org), ix(types, type_ix, kind), home, age])

    busy = {}
    for h in held:
        busy.setdefault((h[0], h[1]), []).append([h[2], h[3]])
    dusks = [dusk(start + timedelta(days=i)) for i in range(n_days)]
    free = []
    keep_free = {i for i, f in enumerate(fields) if not f.get("hours")}
    for r in base["free"]:
        d = r[1] - shift
        if r[0] in keep_free and 0 <= d < n_days:
            free.append([r[0], d, r[2], r[3]])
    for fi, f in enumerate(fields):
        if fi in keep_free:
            continue
        for d in range(n_days):
            for s, e in free_of(f, start + timedelta(days=d), busy.get((fi, d), []), dusks[d]):
                free.append([fi, d, s, e])

    # The club's own requests not yet issued.
    statuses, status_ix, ours = [], {}, []
    if club.get("ours") is not None:
        for code, field, day, s, e, st, rq in club["ours"]:
            fi = field_ix.get((code, field))
            d = (date.fromisoformat(day) - start).days
            if fi is not None and 0 <= d < n_days:
                ours.append([fi, d, s, e, ix(statuses, status_ix, st), rq])
    else:
        for o in base.get("ours", []):
            if 0 <= o[1] - shift < n_days:
                ours.append([o[0], o[1] - shift, o[2], o[3], ix(statuses, status_ix, base["statuses"][o[4]]), o[5]])

    # A holder's usual youth/adult label: planner.json's where it had the holder, else its permits'.
    kinds_was = dict(zip(base["orgs"], base.get("orgKinds") or []))
    tally = {}
    for code, field, day, s, e, org, kind, age, home in permits.get("rows") or []:
        if age:
            c = tally.setdefault(org, {"Y": 0, "A": 0})
            c[age] += 1

    def kind_of(o):
        if o in kinds_was:
            return kinds_was[o]
        c = tally.get(o, {"Y": 0, "A": 0})
        return "Y" if c["Y"] > c["A"] else "A" if c["A"] > c["Y"] else ""

    seasons, day = [], start
    while day <= end:
        name, a, b = parks_season(day)
        seasons.append({"name": name, "start": max(a, start).isoformat(),
                        "end": min(b, end).isoformat(), "fullEnd": b.isoformat()})
        day = b + timedelta(days=1)

    out = dict(base)
    out.update({
        "generatedAt": (now + pending.eastern_offset(now)).replace(tzinfo=None).isoformat(timespec="minutes")
        + _offset(now),
        "scrapedAt": max(read.values()), "scrapedFrom": min(read.values()), "parkRead": read,
        "rangeStart": start.isoformat(), "rangeEnd": end.isoformat(), "seasons": seasons, "dusk": dusks,
        "free": free, "held": held, "orgs": orgs, "orgKinds": [kind_of(o) for o in orgs], "types": types,
        "ours": ours, "statuses": statuses, "builtOn": "server",
    })
    for k in ("filed", "seasonRequests", "seasonStatus"):
        if k in club:
            out[k] = club[k]
    return out, {"fresh": len(fresh), "held": len(held), "free": len(free), "shift": shift}


def _offset(now):
    m = int(pending.eastern_offset(now).total_seconds() // 60)
    return f"{'-' if m < 0 else '+'}{abs(m) // 60:02d}:{abs(m) % 60:02d}"


def run(data_dir, log=print):
    """Rebuild data_dir/planner.json in place; the old one is kept as planner.prev.json."""
    with LOCK:
        st = _run(data_dir, log)
    STATUS.clear()
    STATUS.update(st, at=datetime.now(timezone.utc).isoformat(timespec="seconds"))
    return st


def _run(data_dir, log):
    base = _read(os.path.join(data_dir, "planner.json"))
    if not base or "fields" not in base:
        return {"error": "no planner.json to rebuild from"}
    if not any(f.get("hours") for f in base["fields"]):
        return {"error": "planner.json has no field hours: upload one built since 2026-12-09"}
    doc, st = rebuild(base, _read(os.path.join(data_dir, "permits.json")),
                      _read(os.path.join(data_dir, "club.json")))
    fd, tmp = tempfile.mkstemp(dir=data_dir, prefix=".planner-")
    with os.fdopen(fd, "w") as f:
        json.dump(doc, f, separators=(",", ":"))
    shutil.copyfile(os.path.join(data_dir, "planner.json"), os.path.join(data_dir, "planner.prev.json"))
    os.replace(tmp, os.path.join(data_dir, "planner.json"))
    log(f"rebuild: {st}")
    return st
