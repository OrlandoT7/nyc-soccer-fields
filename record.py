"""The season record: who held each field, half hour by half hour, as Parks' map had it at the time.

Parks publishes no past. Its map answers for today and the days ahead, never a day gone, and its permit download
drops a day once it has gone, so a finished season has to be written down while it is still
ahead. Every pending read (pending.py, 05:00, 14:00 and 19:00 New York, weekends too) already asks the
map for every field, week by week, nearest week first. This module keeps, for each field and
date, the approved (issued) permits from the latest of those answers that came **before the
half hour began**, so each slot holds whoever held the field at that time. The window:

    Monday to Friday   17:00 to close
    Saturday, Sunday   the whole day

Once a half hour has begun no later answer can change it, so the record freezes slot by slot, and
a day is final once it is over. A read that fails leaves the earlier answer
standing, and every entry carries the time of the answer it came from, so how fresh a day is can
always be checked. Only time inside the window is kept.

data/record.json:

    {"Winter 2027": {"2026-12-09": {"M144-ZN02-SOCCER-1": [beforeOpenUnix, lastUnix,
                                     [[start, end, holder, permit, kind, home], ...]]}}}

`beforeOpenUnix` is the latest answer taken before the window opened (0 if none was), `lastUnix`
the latest applied at all.

`start`/`end` are minutes after midnight, New York; `kind` is pending.kind_code's; `home` is 1
for the home organisation (HOME_HOLDERS). An empty list means Parks' map showed no approved
permit in the window: a real answer, not a gap. A field missing from a date is a gap.
"""
import json
import os
from datetime import date, datetime, timedelta

import pending

FIRST_DAY = date(2026, 12, 1)       # Winter 2027, the first season recorded
WEEKDAY_OPEN = 17 * 60


def season_of(d):
    """Parks' season for a date: Winter Dec-Mar (named by its March), Spring/Summer Apr-Aug, Fall Sep-Nov."""
    if d.month == 12:
        return f"Winter {d.year + 1}"
    if d.month <= 3:
        return f"Winter {d.year}"
    if d.month <= 8:
        return f"Spring/Summer {d.year}"
    return f"Fall {d.year}"


def window_open(d):
    """Minute of the day the recorded window opens: 17:00 on weekdays, midnight at weekends."""
    return 0 if d.weekday() >= 5 else WEEKDAY_OPEN


def _close(doc, d):
    """The field's close that day from the map's own `close` ("10:00 PM"), else midnight."""
    raw = ((doc.get("close") or {}).get(d.isoformat()) or "").strip().upper()
    try:
        t = datetime.strptime(raw, "%I:%M %p")
        return t.hour * 60 + t.minute or 1440
    except ValueError:
        return 1440


def day_blocks(doc, home=frozenset()):
    """{date: [[start, end, holder, permit, kind, home], ...]} for the issued permits in one map answer,
    each permit's consecutive half hours merged."""
    halves = []
    for ts, v in (doc.get("availability") or {}).items():
        if isinstance(v, dict) and v.get("in_season") and v.get("is_issued") is True:
            holder = (v.get("permit_holder") or "").strip() or "Holder not published"
            halves.append((int(ts), str(v.get("permit_number") or ""), holder, pending.kind_code(v.get("permit_type"))))
    out = {}
    cur = None
    for ts, num, holder, kind in sorted(halves, key=lambda x: (x[1], x[2], x[0])):
        if cur and cur[1] == ts and cur[2] == num and cur[3] == holder:
            cur[1] = ts + pending.SLOT
            continue
        cur and _put(out, cur, home)
        cur = [ts, ts + pending.SLOT, num, holder, kind]
    cur and _put(out, cur, home)
    return out


def _put(out, cur, home):
    a, b, num, holder, kind = cur
    s, e = pending.ny(a), pending.ny(b)
    end = 1440 if e.date() != s.date() else e.hour * 60 + e.minute
    out.setdefault(s.date(), []).append([s.hour * 60 + s.minute, end, holder, num, kind,
                                         1 if holder.lower() in home else 0])


def update(rec, sysid, doc, fetched_unix, home=frozenset()):
    """Fold one field-week answer, fetched at `fetched_unix`, into `rec`. Returns the dates written.

    Each half hour keeps the latest answer taken **before it began**: whoever held the field at
    that time. So an answer rewrites a date only from the later of the window's opening and the
    next half hour after it was taken; what came before stays as earlier answers had it. The map
    answers for the whole of today and the days ahead, never the past, so a date it lists is
    whole."""
    when = pending.ny(fetched_unix)
    by_day = day_blocks(doc, home)
    dates = set(by_day) | {date.fromisoformat(d) for d in (doc.get("close") or {}) if _iso(d)}
    written = []
    for d in sorted(dates):
        if d < FIRST_DAY or d < when.date():
            continue
        lo, hi = window_open(d), _close(doc, d)
        cut = lo
        if d == when.date():
            now = when.hour * 60 + when.minute + (1 if when.second else 0)
            cut = max(lo, -(-now // 30) * 30)                 # the next half hour still to begin
        if cut >= hi:
            continue
        day = rec.setdefault(season_of(d), {}).setdefault(d.isoformat(), {})
        prev = day.get(sysid)
        kept = [[s, min(e, cut)] + rest for s, e, *rest in (prev[2] if prev else []) if s < cut]
        new = [[max(s, cut), min(e, hi)] + rest for s, e, *rest in by_day.get(d, []) if e > cut and s < hi]
        before = int(fetched_unix) if cut == lo else (prev[0] if prev else 0)
        day[sysid] = [before, int(fetched_unix), sorted(kept + new)]
        written.append(d)
    return written


def _iso(s):
    try:
        date.fromisoformat(s)
        return True
    except ValueError:
        return False


def path(data_dir):
    return os.path.join(data_dir, "record.json")


def load(data_dir):
    try:
        with open(path(data_dir)) as f:
            doc = json.load(f)
        return doc if isinstance(doc, dict) else {}
    except (OSError, ValueError):
        return {}


def save(data_dir, rec):
    tmp = path(data_dir) + ".tmp"
    with open(tmp, "w") as f:
        json.dump(rec, f, separators=(",", ":"), sort_keys=True)
    os.replace(tmp, path(data_dir))


def summary(rec, fields, today=None):
    """Per season: days recorded, days over (final), how many of those hold every field, and the
    longest a final day's window waited on its last answer from before it opened (about 3 h on a
    weekday, from the 14:00 read, and 5 h on a weekend, from the previous 19:00; much more means
    reads failed and an older answer stood). For /status: the
    check that the record is being written."""
    now = pending.ny_now() if today is None else today
    out = {}
    for season, days in sorted(rec.items()):
        final = {d: v for d, v in days.items() if date.fromisoformat(d) < now.date()}
        short = sorted(d for d, v in final.items() if fields and len(v) < fields)
        gap = max(((datetime.combine(date.fromisoformat(d), datetime.min.time())
                    + timedelta(minutes=window_open(date.fromisoformat(d))) - pending.ny(x[0])).total_seconds()
                   for d, v in final.items() for x in v.values() if x[0]), default=None)
        out[season] = {"days": len(days), "final": len(final), "finalComplete": len(final) - len(short),
                       "missingFields": {d: fields - len(final[d]) for d in short[:10]},
                       "first": min(days) if days else None, "last": max(days) if days else None,
                       "permits": sum(len(x[2]) for v in days.values() for x in v.values())}
        if gap is not None:
            out[season]["longestHoursBeforeWindow"] = round(gap / 3600, 1)
    return out
