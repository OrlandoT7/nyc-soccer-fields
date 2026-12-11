"""
Pending requests: field slots NYC Parks' map shows taken by a permit it has not issued yet.

The issued-permit downloads the field data is built from list only issued permits, so a slot held
by a permit still on its way through Parks would read as free. Parks' own availability map does
not: it reads a public JSON API (no sign-in), one field and one week per request:

    GET https://www.nycgovparks.org/api/athletic-fields?location=<SYSTEM>&date=<YYYY-MM-DD>
    -> {"availability": {"<unix start of a half hour>": {"in_season": true, "is_issued": false,
                          "num_pending_permits": 0, "permit_holder": ..., "permit_number": ...}}}

A free half hour is absent. Anything in season and not `is_issued` is what this collects. The server
runs it on a timer (PENDING_TIMES, New York time) for every field in planner.json that carries its
Parks map id (`sys`), for every week planner.json covers, and writes pending.json beside it:

    {"generatedAt": ..., "homeThrough": "YYYY-MM-DD", "coverageThrough": "YYYY-MM-DD",
     "slots": [[sys, "YYYY-MM-DD", startMinute, endMinute, home, requestNumber, kind, holder], ...],
     "kinds": [[sys, "YYYY-MM-DD", startMinute, endMinute, kind, permitNumber, holder, home, overlap], ...],
     "readWeeks": ["YYYY-MM-DD", ...], "missed": [[sys, "YYYY-MM-DD"], ...]}

`kinds` is every issued permit the map shows, so the page can take issued permits from the map too
(Orlando, 2026-12-09: permits and pending requests update together, without the Mac). `overlap` is
1 where the permit is on an overlapping field (a full pitch over its halves), which the page draws
from that field's own row. `readWeeks` are the first days of the weeks (seven days each) read with
holders, for every field but the field-weeks in `missed` (refused twice, or awaiting the retry):
those, and every day in no read week, keep the downloaded permits.

`kind` is Parks' map permit type: "Y" Sport - Youth, "A" Sport - Adult, "C" Construction, any
other type as Parks spells it. `kinds` holds it for issued permits, which the issued-permit
download does not say, so the page can tell youth, adult and event bookings apart.

`holder` is the requester as Parks' map names it, "" where it names none (Orlando, 2026-12-08: show
who a request is from when Parks says). The page shows these as pending requests and counts them in
no group's hours. `home` is 1 when the holder is the home organisation (HOME_HOLDERS), so the page shows the
home organisation's pending requests from Parks' public map, the same source as everyone else's.
Parks names no holder on a request still "Submitted", only its number: the page recognises the
home organisation's own by number, from its list of requests. `homeThrough` is the last date read
since slots carry these two fields; past it the page falls back to its own list of requests.
A run that Parks refuses three times in a row stops and keeps the previous pending.json, with the
weeks it had already saved. RETRY_GAPS after it stopped it picks up from the week after the last one
saved, twice at most (Orlando, 2026-12-10: finish the job well before the next read). No read, first
or retried, runs into the next scheduled one: HANDOVER before it, it stops where it is, and the
scheduled read carries on from there.

Environment
  PENDING_TIMES     comma-separated HH:MM, New York time (default 05:00,11:00,17:00,23:00: every six hours
                    from 5 am, Orlando 2026-12-09); "off" disables
  PENDING_DELAY     seconds between requests (default 0.5)
  HOME_HOLDERS      comma-separated holder names of the home organisation, as Parks' map spells
                    them ("Our Club"): their slots are marked as the home organisation's
"""
import json
import os
import tempfile
import threading
import time
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta, timezone

API = "https://www.nycgovparks.org/api/athletic-fields"
UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36")
SLOT = 1800
MAX_WEEKS = 40   # through the end of the next Parks season: up to 39 weeks
LOCK = threading.Lock()
RETRY_GAPS = (20 * 60, 60 * 60)   # before each retry of a refused read, as permits.CATCHUP_GAPS
HANDOVER = 2 * 60                 # a read stops this long before the next scheduled one
_sleep = time.sleep               # tests replace it


def eastern_offset(utc):
    """New York's UTC offset at a UTC datetime: EDT from the 2nd Sunday of March 02:00 to the 1st
    Sunday of November 02:00, else EST. Written out so the server needs no tz database."""
    y = utc.year

    def sunday(month, n):
        d = date(y, month, 1)
        d += timedelta(days=(6 - d.weekday()) % 7)
        return d + timedelta(weeks=n - 1)

    start = datetime.combine(sunday(3, 2), datetime.min.time(), timezone.utc) + timedelta(hours=7)
    end = datetime.combine(sunday(11, 1), datetime.min.time(), timezone.utc) + timedelta(hours=6)
    return timedelta(hours=-4) if start <= utc < end else timedelta(hours=-5)


def ny(ts):
    utc = datetime.fromtimestamp(ts, timezone.utc)
    return (utc + eastern_offset(utc)).replace(tzinfo=None)


def ny_now():
    return ny(time.time())


def classify(status, body):
    """'ok' | 'refused' | 'server_error' | 'bad_json'. A 202, 403 or 429 is Parks saying stop."""
    if status in (0, 202, 403, 429):
        return "refused"
    if status >= 500:
        return "server_error"
    if status != 200:
        return "refused"
    try:
        doc = json.loads(body)
    except ValueError:
        return "bad_json"
    if not isinstance(doc, dict) or not isinstance(doc.get("availability", {}), dict):
        return "bad_json"
    return "ok"


KIND_CODES = {"Sport - Youth": "Y", "Sport - Adult": "A", "Construction": "C"}


def kind_code(permit_type):
    """Parks' map permit type as a short code: Y youth, A adult, C construction; any other type
    (an event, a closure) is kept as Parks spells it, and none as ""."""
    t = (permit_type or "").strip()
    return KIND_CODES.get(t, t)


def issued_kinds(doc, home=frozenset()):
    """[(start_unix, permit_number, kind, holder, is_home, overlap)] for in-season half hours of
    issued permits."""
    out = []
    for ts, v in (doc.get("availability") or {}).items():
        if isinstance(v, dict) and v.get("in_season") and v.get("is_issued") is True:
            who = " ".join(str(v.get("permit_holder") or "").split())
            out.append((int(ts), v.get("permit_number") or "", kind_code(v.get("permit_type")), who,
                        who.lower() in home, bool(v.get("permit_is_for_overlapping_field"))))
    return out


def kind_blocks(sysid, half_hours):
    """Merge consecutive half hours of one issued permit into
    [sys, date, start, end, kind, permit_number, holder, home, overlap]."""
    rows, cur = [], None
    hh = [tuple(x) + ("", False, False)[len(x) - 3:] if len(x) < 6 else tuple(x) for x in half_hours]
    for ts, num, kind, who, mine, ov in sorted(set(hh), key=lambda x: (str(x[1]), x[0])):
        if cur and cur[2] == ts and cur[3] == num:
            cur[2] = ts + SLOT
        else:
            cur and rows.append(cur)
            cur = [ts, ts, ts + SLOT, num, kind, who, mine, ov]
    cur and rows.append(cur)
    out = []
    for a, _, b, num, kind, who, mine, ov in rows:
        s, e = ny(a), ny(b)
        end = 1440 if e.date() != s.date() else e.hour * 60 + e.minute
        out.append([sysid, s.date().isoformat(), s.hour * 60 + s.minute, end, kind, num, who,
                    1 if mine else 0, 1 if ov else 0])
    return out


def unissued(doc, home=frozenset()):
    """[(start_unix, permit_number, is_home, kind, holder)] for in-season half hours held by a permit
    not yet issued. `is_home`: the holder is one of `home` (lower-cased names); `holder` as Parks
    spells it, spaces tidied, "" when Parks names nobody."""
    out = []
    for ts, v in (doc.get("availability") or {}).items():
        if not isinstance(v, dict) or not v.get("in_season") or v.get("is_issued") is True:
            continue
        who = " ".join(str(v.get("permit_holder") or "").split())
        mine = who.lower() in home
        out.append((int(ts), v.get("permit_number") or "", mine, kind_code(v.get("permit_type")), who))
    return out


def blocks(sysid, half_hours):
    """Merge consecutive half hours of one permit into [sys, date, startMinute, endMinute]."""
    rows, cur = [], None
    hh = [(x[0], x[1], x[2] if len(x) > 2 else False, x[3] if len(x) > 3 else "", x[4] if len(x) > 4 else "")
          for x in half_hours]
    for ts, num, mine, kind, who in sorted(set(hh), key=lambda x: (str(x[1]), x[0])):
        if cur and cur[2] == ts and cur[3] == num:
            cur[2] = ts + SLOT
            cur[6] = cur[6] or who
        else:
            cur and rows.append(cur)
            cur = [ts, ts, ts + SLOT, num, mine, kind, who]
    cur and rows.append(cur)
    out = []
    for a, _, b, num, mine, kind, who in rows:
        s, e = ny(a), ny(b)
        end = 1440 if e.date() != s.date() else e.hour * 60 + e.minute
        row = [sysid, s.date().isoformat(), s.hour * 60 + s.minute, end]
        out.append(row + [1 if mine else 0, num, kind, who])
    return out


def fetch(sysid, week, timeout=30):
    url = API + "?" + urllib.parse.urlencode({"location": sysid, "date": week.isoformat()})
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, ""
    except Exception:  # noqa: BLE001 — network trouble reads as a refusal, never as "nothing pending"
        return 0, ""


def targets(data_dir):
    with open(os.path.join(data_dir, "planner.json")) as f:
        d = json.load(f)
    systems = sorted({f["sys"] for f in d.get("fields", []) if f.get("sys")})
    first = ny_now().date()
    last = date.fromisoformat(d["rangeEnd"])
    weeks = []
    w = first
    while w <= last and len(weeks) < MAX_WEEKS:
        weeks.append(w)
        w += timedelta(weeks=1)
    return systems, weeks


PROGRESS = {}   # the run in progress, for /status: requests so far, of total; weeks saved


def _read_slots(data_dir):
    try:
        with open(os.path.join(data_dir, "pending.json")) as f:
            doc = json.load(f)
        return ([x for x in doc.get("slots", []) if isinstance(x, list) and len(x) in (4, 6, 7, 8)],
                doc.get("homeThrough") or "")
    except (OSError, ValueError, AttributeError):
        return [], ""


def _covered(data_dir):
    """The last date any run has read: past it, pending.json knows nothing (not "nothing pending")."""
    try:
        with open(os.path.join(data_dir, "pending.json")) as f:
            doc = json.load(f)
        return doc.get("coverageThrough") or max((x[1] for x in doc.get("slots", [])), default="")
    except (OSError, ValueError, AttributeError, TypeError):
        return ""


def _read_kinds(data_dir):
    try:
        with open(os.path.join(data_dir, "pending.json")) as f:
            return [x for x in json.load(f).get("kinds", []) if isinstance(x, list) and len(x) in (5, 9)]
    except (OSError, ValueError, AttributeError):
        return []


def _read_issued(data_dir):
    """(readWeeks, missed) of the saved pending.json: where it read issued permits with holders."""
    try:
        with open(os.path.join(data_dir, "pending.json")) as f:
            doc = json.load(f)
        return ([x for x in doc.get("readWeeks", []) if isinstance(x, str)],
                [x for x in doc.get("missed", []) if isinstance(x, list) and len(x) == 2])
    except (OSError, ValueError, AttributeError):
        return [], []


def _write(data_dir, slots, partial=None, home_through="", coverage="", kinds=None, issued=None):
    """pending.json, atomically. `partial`: the last date this run has re-read so far.
    `home_through`: the last date whose slots carry the home organisation's mark."""
    doc = {"generatedAt": datetime.now(timezone.utc).isoformat(timespec="seconds"), "slots": slots}
    if partial:
        doc["partialThrough"] = partial
    if home_through:
        doc["homeThrough"] = home_through
    if coverage:
        doc["coverageThrough"] = coverage
    if kinds is not None:
        doc["kinds"] = kinds
    if issued is not None:
        doc.update(readWeeks=issued[0], missed=issued[1])
    fd, tmp = tempfile.mkstemp(dir=data_dir, prefix=".pending-")
    with os.fdopen(fd, "w") as f:
        json.dump(doc, f, separators=(",", ":"))
    os.replace(tmp, os.path.join(data_dir, "pending.json"))


RESUME_HOURS = 14   # an unfinished read younger than this is carried on, not started over


def _unfinished(data_dir):
    """The last date an unfinished read saved, if it saved within RESUME_HOURS; else ""."""
    try:
        with open(os.path.join(data_dir, "pending.json")) as f:
            doc = json.load(f)
        through, gen = doc.get("partialThrough") or "", doc.get("generatedAt") or ""
        if through and gen and (datetime.now(timezone.utc) - datetime.fromisoformat(gen)).total_seconds() < RESUME_HOURS * 3600:
            return through
    except (OSError, ValueError, AttributeError, TypeError):
        pass
    return ""


def collect(data_dir, limit=0, weeks_limit=0, delay=None, save=True, log=print, stop_at=None):
    """One run. Returns its status dict; writes pending.json only for a whole, unrefused run.
    `stop_at` (UTC): stop there, as a refusal does, keeping the weeks saved so far."""
    if not LOCK.acquire(blocking=False):
        return {"ok": False, "error": "a run is already going"}
    try:
        delay = float(os.environ.get("PENDING_DELAY", "0.5")) if delay is None else delay
        home = frozenset(h.strip().lower() for h in os.environ.get("HOME_HOLDERS", "").split(",") if h.strip())
        systems, weeks = targets(data_dir)
        if limit:
            systems = systems[:limit]
        if weeks_limit:
            weeks = weeks[:weeks_limit]
        st = {"started": datetime.now(timezone.utc).isoformat(timespec="seconds"), "fields": len(systems),
              "weeks": len(weeks), "requests": 0, "failures": 0, "ok": False}
        if not systems:
            st["error"] = "planner.json has no field map ids (sys) yet"
            return st
        slots, retry, kinds = [], [], {}
        S = {"refused": 0, "last_bad": ""}
        old, old_home = _read_slots(data_dir) if save else ([], "")
        old_cover = _covered(data_dir) if save else ""
        old_kinds = _read_kinds(data_dir) if save else []
        o_weeks, o_missed = _read_issued(data_dir) if save else ([], [])
        ptypes, missed, read_weeks = [], [], []
        import record  # the season record rides on the same answers (record.py)
        rec = record.load(data_dir) if save else {}
        R_ = {"dirty": False}
        # A deploy or restart mid-read carries on from the week after the last one saved: the
        # weeks before it were read by this same read, so they are kept as they are.
        done_weeks = 0
        resume = _unfinished(data_dir) if save and not (limit or weeks_limit) else ""
        if resume and any(w.isoformat() > resume for w in weeks):
            done_weeks = sum(1 for w in weeks if w.isoformat() <= resume)
            weeks = [w for w in weeks if w.isoformat() > resume]
            slots.extend(x for x in old if x[1] <= resume)
            ptypes.extend(x for x in old_kinds if x[1] <= resume)
            # The weeks before the resume were read by this read: with holders only where it says so.
            read_weeks.extend(x for x in o_weeks if x <= resume)
            missed.extend(x for x in o_missed if x[1] <= resume)
            st["resumedAfter"] = resume
            log(f"pending: resuming after {resume}, {len(weeks)} weeks to go")
        PROGRESS.clear()
        PROGRESS.update(started=st["started"], total=len(systems) * len(weeks), requests=0,
                        weeksDone=done_weeks, weeks=done_weeks + len(weeks))
        if resume and done_weeks:
            PROGRESS["resumedAfter"] = resume

        def issued_now(through, final=False):
            """The weeks read with holders so far, and the last read's weeks that start after them."""
            # Until its retry, a field-week refused once is missed too: never read as "no permits".
            now = missed + ([] if final else [[sy, w.isoformat()] for sy, w in retry])
            if final:
                return sorted(set(read_weeks)), sorted(now)
            return (sorted(set(read_weeks + [x for x in o_weeks if x > through])),
                    sorted(now + [x for x in o_missed if x[1] > through]))

        def one(sysid, w, attempt):
            """Read one field-week. Returns an error string when the run must stop."""
            if stop_at is not None and datetime.now(timezone.utc) >= stop_at:
                st["handedOver"] = True
                return f"handed over to the next scheduled read after {st['requests']} requests"
            fetched = time.time()
            status, body = fetch(sysid, w)
            st["requests"] += 1
            PROGRESS["requests"] = st["requests"]
            verdict = classify(status, body)
            if verdict == "ok":
                S["refused"] = 0
                doc = json.loads(body)
                slots.extend(blocks(sysid, unissued(doc, home)))
                ptypes.extend(kind_blocks(sysid, issued_kinds(doc, home)))
                if save and record.update(rec, sysid, doc, fetched, home):
                    R_["dirty"] = True
            else:
                key = f"{verdict} {status}"
                kinds[key] = kinds.get(key, 0) + 1
                S["last_bad"] = f"{verdict} (HTTP {status}) on {sysid} {w}"
                S["refused"] = S["refused"] + 1 if verdict == "refused" and status != 0 else 0
                if attempt == 1:
                    retry.append((sysid, w))
                else:
                    st["failures"] += 1
                    missed.append([sysid, w.isoformat()])
                if S["refused"] >= 3 or len(retry) + st["failures"] > max(20, len(systems) * len(weeks) // 20):
                    return f"stopped after {st['requests']} requests: {S['last_bad']}"
            time.sleep(delay)
            return None

        # Nearest week first, saved as each week finishes: the page fills in week by week instead of
        # waiting two hours, and weeks not yet re-read keep the last run's slots. A dropped answer is
        # retried once at the end; a refusal three times running stops the run.
        for wi, w in enumerate(weeks):
            for sysid in systems:
                err = one(sysid, w, 1)
                if err:
                    st.update(error=err, failureKinds=kinds)
                    log(f"pending: {err} {kinds}")
                    return st
            PROGRESS["weeksDone"] = done_weeks + wi + 1
            read_weeks.append(w.isoformat())
            if save and R_["dirty"]:
                record.save(data_dir, rec)
                R_["dirty"] = False
            if save:
                through = (w + timedelta(days=6)).isoformat()
                keep = [x for x in old if x[1] > through]
                kkeep = [x for x in old_kinds if x[1] > through]
                _write(data_dir, sorted(slots + keep, key=str), kinds=sorted(ptypes + kkeep, key=str), partial=through,
                       home_through=max(through, old_home), coverage=max(through, old_cover),
                       issued=issued_now(through))
        todo, retry = retry, []
        if todo:
            time.sleep(10)
        for sysid, w in todo:
            err = one(sysid, w, 2)
            if err:
                st.update(error=err, failureKinds=kinds)
                log(f"pending: {err} {kinds}")
                return st
        last_bad = S["last_bad"]
        st["failureKinds"] = kinds
        st.update(ok=True, slots=len(slots), finished=datetime.now(timezone.utc).isoformat(timespec="seconds"))
        if last_bad:
            st["lastFailure"] = last_bad
        if save:
            last = (weeks[-1] + timedelta(days=6)).isoformat()
            # A field-week refused at the first try and read at the second is not missed.
            _write(data_dir, sorted(slots, key=str), home_through=last, coverage=last, kinds=sorted(ptypes, key=str),
                   issued=issued_now(last, final=True))
        else:
            st["sample"] = sorted(slots, key=str)[:10]
        log(f"pending: {st['requests']} requests, {st['failures']} still failed after a retry, "
            f"{len(slots)} blocks, failures seen: {kinds}")
        return st
    except Exception as e:  # noqa: BLE001
        st = locals().get("st") or {}
        st.update(ok=False, error=f"{type(e).__name__}: {e}")
        return st
    finally:
        # Answers already in hand are good whatever ended the run: a refusal at week 9 does not
        # make week 1's answers wrong.
        if locals().get("R_", {}).get("dirty"):
            try:
                record.save(data_dir, rec)
            except OSError as e:
                log(f"pending: record not saved: {e}")
        PROGRESS.clear()
        LOCK.release()


# ── the timer ──

def _record(data_dir, st):
    path = os.path.join(data_dir, "pending_status.json")
    try:
        with open(path) as f:
            prev = json.load(f)
    except Exception:  # noqa: BLE001
        prev = {}
    prev["last"] = st
    if st.get("ok"):
        prev["lastOk"] = st.get("finished")
    fd, tmp = tempfile.mkstemp(dir=data_dir, prefix=".pstatus-")
    with os.fdopen(fd, "w") as f:
        json.dump(prev, f, indent=1)
    os.replace(tmp, path)


def read_status(data_dir):
    try:
        with open(os.path.join(data_dir, "pending_status.json")) as f:
            return json.load(f)
    except Exception:  # noqa: BLE001
        return {}


RUN_LOCK = threading.Lock()   # one download-then-read at a time: two at once doubled the pace
                              # and Parks refused both after ~50 parks (2026-12-09)


def run_and_record(data_dir, log=print):
    # Issued permits first (permits.py: ~200 requests, a few minutes), then the map read.
    if not RUN_LOCK.acquire(blocking=False):
        log("pending: a read is already going; this one is not started")
        return {"error": "a run is already going"}
    try:
        return _run_and_record(data_dir, log)
    finally:
        RUN_LOCK.release()


def _run_and_record(data_dir, log):
    pst = None
    if not LOCK.locked():
        try:
            import permits
            pst = permits.collect(data_dir, UA, log=log)
        except Exception as e:  # noqa: BLE001 — never stops the pending read
            pst = {"error": f"{type(e).__name__}: {e}", "blocked": False}
            log(f"permits: {pst['error']}")
    # The page's daily half rebuilt from those permits (rebuild.py), when the server builds it.
    bst = _rebuild(data_dir, log)
    if pst is not None and bst is not None:
        pst["rebuild"] = bst
    # The parks Parks refused, read again once its block is over (permits.py), alongside the pending
    # read rather than after it: that read takes ~2.75 h (Orlando, 2026-12-10: too long to wait).
    catch = None
    if pst is not None and not pst.get("error"):
        catch = threading.Thread(target=_catch_up, args=(data_dir, pst, log), name="permits-catch-up", daemon=True)
        catch.start()
    stop_at = _next_slot_utc()
    stop_at = stop_at - timedelta(seconds=HANDOVER) if stop_at else None
    st = collect(data_dir, log=log, stop_at=stop_at)
    st = _retry(data_dir, st, stop_at, log)
    if catch is not None:
        catch.join()
    if st.get("error") != "a run is already going":
        if pst is not None:
            st["permits"] = pst
        _record(data_dir, st)
    return st


def refused_stop(st):
    """A read Parks stopped part-way (three refusals, or too many failures): worth a retry."""
    return not st.get("ok") and str(st.get("error", "")).startswith("stopped after")


def _retry(data_dir, st, stop_at, log):
    """Up to len(RETRY_GAPS) retries of a read Parks stopped, each RETRY_GAPS after the last one
    stopped, picking up after the last week saved (collect's resume). None starts when its wait
    would reach `stop_at`, the next scheduled read, which carries on instead. Returns the last
    read's status; the ones before it are kept under `tries`."""
    tries = []
    for n, gap in enumerate(RETRY_GAPS, 1):
        if not refused_stop(st):
            break
        if stop_at is not None and datetime.now(timezone.utc) + timedelta(seconds=gap) >= stop_at:
            log("pending: no time for a retry before the next read, which carries on")
            break
        log(f"pending: {st['error']}; retry {n} in {gap / 60:.0f} min")
        _sleep(gap)
        tries.append({k: st.get(k) for k in ("started", "requests", "failures", "error", "resumedAfter") if st.get(k) is not None})
        st = collect(data_dir, log=log, stop_at=stop_at)
        st["retry"] = n
    if tries:
        st["tries"] = tries
    return st


def _next_slot_utc():
    """When the next scheduled read starts (UTC), or None with the timer off."""
    times = _times()
    if not times:
        return None
    now = ny_now()
    return datetime.now(timezone.utc) + (next_run(now, times) - now)


def _times():
    spec = os.environ.get("PENDING_TIMES", "05:00,11:00,17:00,23:00").strip()
    if spec.lower() in ("off", "0", "no", ""):
        return []
    return [t.strip() for t in spec.split(",") if t.strip()]


def _catch_up(data_dir, pst, log):
    """Up to len(permits.CATCHUP_GAPS) catch-ups of the parks the download `pst` missed, the page
    rebuilt after each one that read something. Stops once none is left unread."""
    try:
        import permits
        for gap in permits.CATCHUP_GAPS:
            if permits.catch_up(data_dir, UA, pst, log=log, gap=gap) is None:
                return
            bst = _rebuild(data_dir, log)
            if bst is not None:
                pst["catchUp"]["rebuild"] = bst
            if not pst.get("blocked"):
                return
    except Exception as e:  # noqa: BLE001 — never loses the pending read going on beside it
        pst["catchUpError"] = f"{type(e).__name__}: {e}"
        log(f"permits: catch-up {pst['catchUpError']}")


def _rebuild(data_dir, log):
    """rebuild.run's status when the server builds the page (SERVER_BUILD), else None."""
    if os.environ.get("SERVER_BUILD", "").strip().lower() not in ("1", "true", "yes"):
        return None
    try:
        import rebuild
        return rebuild.run(data_dir, log=log)
    except Exception as e:  # noqa: BLE001 — never stops the pending read
        log(f"rebuild: {type(e).__name__}: {e}")
        return {"error": f"{type(e).__name__}: {e}"}


def next_run(now, times):
    """The next HH:MM in `times` after `now` (both New York wall time)."""
    cands = []
    for t in times:
        h, m = map(int, t.split(":"))
        c = now.replace(hour=h, minute=m, second=0, microsecond=0)
        cands.append(c if c > now else c + timedelta(days=1))
    return min(cands)


def start_timer(data_dir, log=print):
    times = _times()
    if not times:
        log("pending: timer off")
        return

    def loop():
        # A fresh deploy with no recent read does one soon, so a restart never leaves the page bare.
        last = read_status(data_dir).get("lastOk")
        if not last or (datetime.now(timezone.utc) - datetime.fromisoformat(last)).total_seconds() > 14 * 3600:
            time.sleep(120)
            if os.path.exists(os.path.join(data_dir, "planner.json")):
                run_and_record(data_dir, log)
        while True:
            now = ny_now()
            wait = (next_run(now, times) - now).total_seconds()
            log(f"pending: next read in {wait / 3600:.1f} h")
            time.sleep(max(60, wait))
            if os.path.exists(os.path.join(data_dir, "planner.json")):
                run_and_record(data_dir, log)

    threading.Thread(target=loop, name="pending", daemon=True).start()
