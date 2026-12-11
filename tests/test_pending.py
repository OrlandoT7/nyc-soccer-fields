import os
import sys
import json
import tempfile
import unittest
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import pending  # noqa: E402


def ts(y, mo, d, h, mi, offset):
    """unix time of a New York wall time with a known UTC offset (hours)."""
    return int(datetime(y, mo, d, h - offset, mi, tzinfo=timezone.utc).timestamp()) if h - offset < 24 else \
        int(datetime(y, mo, d + 1, h - offset - 24, mi, tzinfo=timezone.utc).timestamp())


class Pending(unittest.TestCase):
    def test_new_york_offset_follows_daylight_saving(self):
        self.assertEqual(pending.eastern_offset(datetime(2026, 12, 16, 12, tzinfo=timezone.utc)).total_seconds(), -5 * 3600)
        self.assertEqual(pending.eastern_offset(datetime(2027, 6, 16, 12, tzinfo=timezone.utc)).total_seconds(), -4 * 3600)
        # 2027: DST starts Sun 14 Mar 07:00 UTC
        self.assertEqual(pending.eastern_offset(datetime(2027, 3, 14, 6, 59, tzinfo=timezone.utc)).total_seconds(), -5 * 3600)
        self.assertEqual(pending.eastern_offset(datetime(2027, 3, 14, 7, 0, tzinfo=timezone.utc)).total_seconds(), -4 * 3600)

    def test_only_unissued_in_season_slots_and_home_holders_marked(self):
        doc = {"availability": {
            "1": {"in_season": True, "is_issued": True, "permit_holder": "A", "permit_number": 1},
            "2": {"in_season": True, "is_issued": False, "permit_holder": "GoodRec", "permit_number": 985107},
            "3": {"in_season": False},
            "4": {"in_season": True, "is_issued": False, "permit_holder": "FootyNYC", "permit_number": 9},
            "5": {"in_season": True, "num_pending_permits": 2},
        }}
        self.assertEqual(sorted(pending.unissued(doc, frozenset({"footynyc"}))),
                         [(2, 985107, False, "", "GoodRec"), (4, 9, True, "", "FootyNYC"), (5, "", False, "", "")])

    def test_home_blocks_carry_the_mark_and_request_number(self):
        a = ts(2026, 12, 12, 13, 0, -5)
        got = pending.blocks("B232-SOCCER-1", [(a, 900001, True), (a + 1800, 900001, True), (a + 3600, 5, False)])
        self.assertEqual(sorted(got, key=str), sorted([["B232-SOCCER-1", "2026-12-12", 780, 840, 1, 900001, "", ""],
                                                       ["B232-SOCCER-1", "2026-12-12", 840, 870, 0, 5, "", ""]], key=str))

    def test_saved_file_keeps_marked_rows_and_home_through(self):
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            pending._write(d, [["S", "2026-12-12", 780, 840, 1, 9], ["S", "2026-12-12", 840, 870]],
                           partial="2026-12-14", home_through="2026-12-14")
            rows, home = pending._read_slots(d)
            self.assertEqual(len(rows), 2)
            self.assertEqual(home, "2026-12-14")
            self.assertEqual(pending._covered(d), "2026-12-12")   # an older file: its last slot
            pending._write(d, [], coverage="2027-08-31")
            self.assertEqual(pending._covered(d), "2027-08-31")

    def test_half_hours_merge_into_new_york_blocks(self):
        a = ts(2026, 12, 16, 19, 30, -5)          # Wed 16 Dec 7:30 PM EST
        got = pending.blocks("M038-SOCCER-1", [(a, 985107, False, "A", "Just Play Apps Inc. (GoodRec)"),
                                               (a + 1800, 985107, False, "A", "Just Play Apps Inc. (GoodRec)"),
                                               (a + 3600, 985107, False, "A", "Just Play Apps Inc. (GoodRec)")])
        self.assertEqual(got, [["M038-SOCCER-1", "2026-12-16", 1170, 1260, 0, 985107, "A", "Just Play Apps Inc. (GoodRec)"]])

    def test_restart_mid_read_resumes_after_the_last_saved_week(self):
        import tempfile
        from datetime import date
        weeks = [date(2026, 12, 8), date(2026, 12, 15), date(2026, 12, 22)]
        asked = []
        saved = (pending.targets, pending.fetch)
        pending.targets = lambda d: (["S"], list(weeks))
        pending.fetch = lambda sysid, w, timeout=30: (asked.append(w) or 200, '{"availability":{}}')
        try:
            with tempfile.TemporaryDirectory() as d:
                kept = ["S", "2026-12-12", 780, 840, 1, 7, "Y", "Our Club"]   # as blocks() writes it
                pending._write(d, [kept, ["S", "2027-01-02", 600, 660, 0, 8]], partial="2026-12-14",
                               home_through="2026-12-14", coverage="2026-12-14")
                st = pending.collect(d, delay=0, log=lambda *a: None)
                self.assertTrue(st["ok"])
                self.assertEqual(st["resumedAfter"], "2026-12-14")
                self.assertEqual(asked, weeks[1:])                      # week one is not read again
                with open(d + "/pending.json") as f:
                    doc = json.load(f)
                self.assertIn(kept, doc["slots"])                       # and its slots are kept
                self.assertNotIn("partialThrough", doc)                 # the read is now whole
                asked.clear()
                pending.collect(d, delay=0, log=lambda *a: None)        # a finished read starts over
                self.assertEqual(asked, weeks)
        finally:
            pending.targets, pending.fetch = saved

    def test_a_failed_request_is_retried_and_types_are_saved(self):
        import tempfile
        from datetime import date
        a = ts(2026, 12, 9, 19, 0, -5)
        body = json.dumps({"availability": {str(a): {"in_season": True, "is_issued": True, "permit_number": 1,
                                                     "permit_type": "Sport - Youth"}}})
        calls = []
        saved = (pending.targets, pending.fetch)
        pending.targets = lambda d: (["S"], [date(2026, 12, 8)])
        pending.fetch = lambda sysid, w, timeout=30: (calls.append(w) or (500, "") if len(calls) < 1 else (200, body))
        try:
            with tempfile.TemporaryDirectory() as d:
                st = pending.collect(d, delay=0, log=lambda *a: None)
                self.assertTrue(st["ok"], st)
                self.assertEqual(st["failureKinds"], {"server_error 500": 1})
                with open(d + "/pending.json") as f:
                    doc = json.load(f)
                    self.assertEqual(doc["kinds"], [["S", "2026-12-09", 1140, 1170, "Y", 1, "", 0, 0]])
                    # Refused once, read at the retry: read, not missed.
                    self.assertEqual((doc["readWeeks"], doc["missed"]), (["2026-12-08"], []))
        finally:
            pending.targets, pending.fetch = saved

    def test_issued_permits_keep_their_youth_adult_type(self):
        a = ts(2026, 12, 16, 19, 0, -5)
        doc = {"availability": {
            str(a): {"in_season": True, "is_issued": True, "permit_number": 1, "permit_type": "Sport - Adult"},
            str(a + 1800): {"in_season": True, "is_issued": True, "permit_number": 1, "permit_type": "Sport - Adult"},
            str(a + 3600): {"in_season": True, "is_issued": True, "permit_number": 2, "permit_type": "Sport - Youth"},
            str(a + 5400): {"in_season": True, "is_issued": True, "permit_number": 3, "permit_type": "Special Event"},
            str(a + 7200): {"in_season": True, "is_issued": False, "permit_number": 4, "permit_type": "Sport - Youth"},
        }}
        got = pending.kind_blocks("S", pending.issued_kinds(doc))
        self.assertEqual(sorted(got, key=str), sorted([["S", "2026-12-16", 1140, 1200, "A", 1, "", 0, 0], ["S", "2026-12-16", 1200, 1230, "Y", 2, "", 0, 0],
                                                       ["S", "2026-12-16", 1230, 1260, "Special Event", 3, "", 0, 0]], key=str))
        self.assertEqual(pending.unissued(doc)[0][3], "Y")

    def test_issued_permits_keep_holder_home_and_overlap(self):
        a = ts(2026, 12, 16, 19, 0, -5)
        doc = {"availability": {
            str(a): {"in_season": True, "is_issued": True, "permit_number": 7, "permit_type": "Sport - Adult",
                     "permit_holder": "Our  Club"},
            str(a + 1800): {"in_season": True, "is_issued": True, "permit_number": 7, "permit_type": "Sport - Adult",
                            "permit_holder": "Our  Club"},
            str(a + 3600): {"in_season": True, "is_issued": True, "permit_number": 8, "permit_type": "Sport - Youth",
                            "permit_holder": "Them FC", "permit_is_for_overlapping_field": True},
        }}
        got = pending.kind_blocks("S", pending.issued_kinds(doc, frozenset({"our club"})))
        self.assertEqual(sorted(got, key=str), sorted([["S", "2026-12-16", 1140, 1200, "A", 7, "Our Club", 1, 0],
                                                       ["S", "2026-12-16", 1200, 1230, "Y", 8, "Them FC", 0, 1]], key=str))

    def test_a_field_week_refused_twice_is_missed_never_empty(self):
        from datetime import date
        calls = []
        saved = (pending.targets, pending.fetch)
        pending.targets = lambda d: (["A", "B"], [date(2026, 12, 8)])
        pending.fetch = lambda sysid, w, timeout=30: (calls.append(sysid) or ((500, "") if sysid == "B" else (200, '{"availability":{}}')))
        try:
            with tempfile.TemporaryDirectory() as d:
                st = pending.collect(d, delay=0, log=lambda *a: None)
                self.assertTrue(st["ok"], st)
                with open(d + "/pending.json") as f:
                    doc = json.load(f)
                self.assertEqual(doc["missed"], [["B", "2026-12-08"]])
                self.assertEqual(doc["readWeeks"], ["2026-12-08"])
        finally:
            pending.targets, pending.fetch = saved

    def test_refusals_never_read_as_nothing_pending(self):
        self.assertEqual(pending.classify(403, ""), "refused")
        self.assertEqual(pending.classify(202, "<html>"), "refused")
        self.assertEqual(pending.classify(0, ""), "refused")
        self.assertEqual(pending.classify(200, "<html>"), "bad_json")
        self.assertEqual(pending.classify(200, '{"availability":{}}'), "ok")

    def test_next_run_picks_the_next_time_today_or_tomorrow(self):
        now = datetime(2026, 12, 8, 12, 0)
        self.assertEqual(pending.next_run(now, ["05:00", "17:30"]), datetime(2026, 12, 8, 17, 30))
        self.assertEqual(pending.next_run(datetime(2026, 12, 8, 18, 0), ["05:00", "17:30"]), datetime(2026, 12, 9, 5, 0))

    def test_the_catch_up_runs_during_the_pending_read_and_is_recorded(self):
        """2026-12-10 17:00: the catch-up waited 2 h 46 min for the pending read; it need not."""
        import permits
        import threading
        order, caught = [], threading.Event()
        saved = (permits.collect, permits.catch_up, pending.collect)
        try:
            permits.collect = lambda d, ua, log=print: (order.append("download"), {"started": "x", "blocked": True})[1]

            def catch_up(d, ua, st, log=print, gap=0):
                order.append("catch-up")
                st.update(catchUp={"ok": 1}, blocked=False)
                caught.set()
                return st["catchUp"]
            permits.catch_up = catch_up

            def read(d, log=print, **k):
                order.append("pending started")
                self.assertTrue(caught.wait(5), "the catch-up waited for the pending read")
                order.append("pending finished")
                return {"ok": True}
            pending.collect = read
            with tempfile.TemporaryDirectory() as d:
                st = pending.run_and_record(d, log=lambda *a: None)
            self.assertEqual(order[0], "download")
            self.assertEqual(order[-1], "pending finished")
            self.assertEqual(st["permits"]["catchUp"], {"ok": 1})
        finally:
            permits.collect, permits.catch_up, pending.collect = saved

    def test_a_refused_catch_up_tries_once_more_after_a_longer_gap(self):
        import permits
        gaps = []
        saved = (permits.collect, permits.catch_up, pending.collect)
        try:
            permits.collect = lambda d, ua, log=print: {"started": "x", "blocked": True}

            def catch_up(d, ua, st, log=print, gap=0):
                gaps.append(gap)
                st.update(catchUp={"attempt": len(gaps)}, blocked=True)
                return st["catchUp"]
            permits.catch_up = catch_up
            pending.collect = lambda d, log=print, **k: {"ok": True}
            with tempfile.TemporaryDirectory() as d:
                st = pending.run_and_record(d, log=lambda *a: None)
            self.assertEqual(gaps, list(permits.CATCHUP_GAPS))
            self.assertEqual(len(gaps), 2)
            self.assertGreater(gaps[1], gaps[0])
            self.assertEqual(st["permits"]["catchUp"], {"attempt": 2})
        finally:
            permits.collect, permits.catch_up, pending.collect = saved

    def test_a_catch_up_that_reads_everything_is_not_repeated(self):
        import permits
        calls = []
        saved = (permits.collect, permits.catch_up, pending.collect)
        try:
            permits.collect = lambda d, ua, log=print: {"started": "x", "blocked": True}

            def catch_up(d, ua, st, log=print, gap=0):
                calls.append(gap)
                st.update(catchUp={}, blocked=False)
                return st["catchUp"]
            permits.catch_up = catch_up
            pending.collect = lambda d, log=print, **k: {"ok": True}
            with tempfile.TemporaryDirectory() as d:
                pending.run_and_record(d, log=lambda *a: None)
            self.assertEqual(len(calls), 1)
        finally:
            permits.collect, permits.catch_up, pending.collect = saved

    def test_a_failed_catch_up_never_loses_the_pending_read(self):
        import permits
        saved = (permits.collect, permits.catch_up, pending.collect)
        try:
            permits.collect = lambda d, ua, log=print: {"started": "x", "blocked": True}

            def boom(*a, **k):
                raise OSError("disk")
            permits.catch_up = boom
            pending.collect = lambda d, log=print, **k: {"ok": True}
            with tempfile.TemporaryDirectory() as d:
                st = pending.run_and_record(d, log=lambda *a: None)
            self.assertTrue(st["ok"])
            self.assertEqual(st["permits"]["catchUpError"], "OSError: disk")
        finally:
            permits.collect, permits.catch_up, pending.collect = saved

    def test_a_refused_read_is_picked_up_again_twice(self):
        """Parks stopping the map read waits for no scheduled read: RETRY_GAPS later it carries on."""
        reads, slept = [], []
        answers = [{"ok": False, "error": "stopped after 900 requests: refused (HTTP 202) on S 2026-12-15", "requests": 900},
                   {"ok": False, "error": "stopped after 40 requests: refused (HTTP 202) on S 2026-12-22", "requests": 40,
                    "resumedAfter": "2026-12-14"},
                   {"ok": True, "requests": 5000, "resumedAfter": "2026-12-21"}]
        saved = (pending.collect, pending._sleep, pending._next_slot_utc)
        try:
            pending.collect = lambda d, log=print, stop_at=None: (reads.append(stop_at), dict(answers[len(reads) - 1]))[1]
            pending._sleep = slept.append
            pending._next_slot_utc = lambda: None
            with tempfile.TemporaryDirectory() as d:
                st = pending.run_and_record(d, log=lambda *a: None)
            self.assertEqual(slept, list(pending.RETRY_GAPS))
            self.assertEqual(len(reads), 3)
            self.assertTrue(st["ok"])
            self.assertEqual(st["retry"], 2)
            self.assertEqual([t["requests"] for t in st["tries"]], [900, 40])
        finally:
            pending.collect, pending._sleep, pending._next_slot_utc = saved

    def test_only_a_refused_stop_is_retried(self):
        for st in ({"ok": True}, {"ok": False, "error": "a run is already going"},
                   {"ok": False, "error": "handed over to the next scheduled read after 10 requests"},
                   {"ok": False, "error": "planner.json has no field map ids (sys) yet"}):
            self.assertFalse(pending.refused_stop(st), st)
        self.assertTrue(pending.refused_stop({"ok": False, "error": "stopped after 3 requests: refused (HTTP 202) on S x"}))

    def test_no_retry_runs_into_the_next_scheduled_read(self):
        from datetime import timedelta
        reads = []
        saved = (pending.collect, pending._sleep, pending._next_slot_utc)
        try:
            pending.collect = lambda d, log=print, stop_at=None: (reads.append(stop_at),
                                                                  {"ok": False, "error": "stopped after 3 requests: refused"})[1]
            pending._sleep = lambda s: self.fail("waited for a retry there is no time for")
            soon = datetime.now(timezone.utc) + timedelta(minutes=15)
            pending._next_slot_utc = lambda: soon
            with tempfile.TemporaryDirectory() as d:
                st = pending.run_and_record(d, log=lambda *a: None)
            self.assertEqual(len(reads), 1)
            self.assertEqual(reads[0], soon - timedelta(seconds=pending.HANDOVER))   # the read itself stops in time
            self.assertNotIn("retry", st)
        finally:
            pending.collect, pending._sleep, pending._next_slot_utc = saved

    def test_a_read_hands_over_at_the_next_slot_keeping_its_saved_weeks(self):
        from datetime import date, timedelta
        weeks = [date(2026, 12, 8), date(2026, 12, 15), date(2026, 12, 22)]
        saved = (pending.targets, pending.fetch)
        stop = {"at": None}

        def fetch(sysid, w, timeout=30):
            if w == weeks[1]:   # the clock reaches the handover during week two
                stop["at"] = datetime.now(timezone.utc) - timedelta(seconds=1)
            return 200, '{"availability":{}}'
        pending.targets = lambda d: (["S", "T"], list(weeks))
        pending.fetch = fetch
        try:
            with tempfile.TemporaryDirectory() as d:
                st =pending.collect(d, delay=0, log=lambda *a: None, stop_at=_Deadline(stop))
                self.assertFalse(st["ok"])
                self.assertTrue(st["handedOver"])
                self.assertFalse(pending.refused_stop(st))
                self.assertEqual(st["requests"], 3)   # week one whole, then one of week two
                self.assertEqual(pending._unfinished(d), "2026-12-14")   # the next read carries on after week one
        finally:
            pending.targets, pending.fetch = saved


class _Deadline:
    """A stop_at that arrives when the test says so: `now >= stop_at` asks it."""
    def __init__(self, box):
        self.box = box

    def __le__(self, now):
        return self.box["at"] is not None and self.box["at"] <= now


if __name__ == "__main__":
    unittest.main()
