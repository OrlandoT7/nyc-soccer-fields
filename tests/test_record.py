"""The season record keeps each day's approved permits from the last map answer before the day's
window opened (weekdays 17:00 to close, weekends all day), so a day freezes at its final state."""
import json
import os
import sys
import tempfile
import unittest
from datetime import date, datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import pending  # noqa: E402
import record  # noqa: E402


def ts(y, mo, d, h, mi=0):
    """unix time of a New York winter wall time (UTC-5)."""
    return int((datetime(y, mo, d, h, mi, tzinfo=timezone.utc) + timedelta(hours=5)).timestamp())


def answer(*permits, closes=("2026-12-09", "2026-12-10", "2026-12-11", "2026-12-12", "2026-12-13")):
    """A map answer: permits as (y, mo, d, h_from, h_to, holder, number, type)."""
    av = {}
    for y, mo, d, a, b, holder, num, kind in permits:
        t = ts(y, mo, d, a)
        while t < ts(y, mo, d, b):
            av[str(t)] = {"in_season": True, "is_issued": True, "permit_holder": holder,
                          "permit_number": num, "permit_type": kind}
            t += 1800
    return {"availability": av, "close": {c: "10:00 PM" for c in closes}}


class Record(unittest.TestCase):
    def test_a_weekday_keeps_the_answer_before_five_and_then_freezes(self):
        rec = {}
        wed = answer((2026, 12, 9, 15, 19, "Club A", 1, "Sport - Youth"))
        record.update(rec, "S", wed, ts(2026, 12, 9, 5))
        got = rec["Winter 2027"]["2026-12-09"]["S"]
        self.assertEqual(got[1], [[1020, 1140, "Club A", "1", "Y", 0]])       # clipped to 17:00
        changed = answer((2026, 12, 9, 17, 19, "Club B", 2, "Sport - Adult"))
        record.update(rec, "S", changed, ts(2026, 12, 9, 17, 30))             # after it opened
        self.assertEqual(rec["Winter 2027"]["2026-12-09"]["S"], got)          # frozen

    def test_a_weekend_day_comes_from_an_answer_the_day_before(self):
        rec = {}
        sat = answer((2026, 12, 12, 9, 11, "Club A", 1, "Sport - Youth"))
        record.update(rec, "S", sat, ts(2026, 12, 12, 5))                      # Saturday 05:00: too late
        self.assertNotIn("2026-12-12", rec.get("Winter 2027", {}))
        record.update(rec, "S", sat, ts(2026, 12, 11, 17, 30))                 # Friday evening
        self.assertEqual(rec["Winter 2027"]["2026-12-12"]["S"][1], [[540, 660, "Club A", "1", "Y", 0]])

    def test_weekday_daytime_is_outside_the_window_and_an_empty_day_is_an_answer(self):
        rec = {}
        record.update(rec, "S", answer((2026, 12, 10, 9, 12, "School", 3, "Sport - Youth")), ts(2026, 12, 9, 17, 30))
        self.assertEqual(rec["Winter 2027"]["2026-12-10"]["S"][1], [])
        self.assertEqual(rec["Winter 2027"]["2026-12-11"]["S"][1], [])          # in `close`, no permits

    def test_the_home_holder_is_marked_and_unnamed_holders_are_said_so(self):
        rec = {}
        doc = answer((2026, 12, 9, 18, 19, "NYC Footy", 4, "Sport - Adult"), (2026, 12, 9, 20, 21, None, 5, None))
        record.update(rec, "S", doc, ts(2026, 12, 9, 5), frozenset({"nyc footy"}))
        self.assertEqual(rec["Winter 2027"]["2026-12-09"]["S"][1],
                         [[1080, 1140, "NYC Footy", "4", "A", 1], [1200, 1260, "Holder not published", "5", "", 0]])

    def test_nothing_before_the_first_day_and_seasons_by_parks(self):
        rec = {}
        record.update(rec, "S", answer((2026, 11, 30, 18, 19, "X", 1, None), closes=("2026-11-30",)), ts(2026, 11, 29, 17))
        self.assertEqual(rec, {})
        self.assertEqual(record.season_of(date(2026, 12, 31)), "Winter 2027")
        self.assertEqual(record.season_of(date(2027, 4, 1)), "Spring/Summer 2027")
        self.assertEqual(record.season_of(date(2027, 9, 1)), "Fall 2027")

    def test_summary_counts_frozen_days_and_names_a_field_that_is_missing(self):
        rec = {}
        record.update(rec, "S", answer(), ts(2026, 12, 9, 5))
        record.update(rec, "T", answer(), ts(2026, 12, 8, 17, 30))
        sm = record.summary(rec, 2, today=datetime(2026, 12, 9, 18))
        w = sm["Winter 2027"]
        self.assertEqual(w["frozen"], 1)                                       # only the 9th has opened
        self.assertEqual(w["frozenComplete"], 1)
        sm = record.summary({"Winter 2027": {"2026-12-09": {"S": [ts(2026, 12, 9, 5), []]}}}, 2,
                            today=datetime(2026, 12, 9, 18))
        self.assertEqual(sm["Winter 2027"]["missingFields"], {"2026-12-09": 1})
        self.assertEqual(sm["Winter 2027"]["longestHoursBeforeWindow"], 12.0)

    def test_a_read_that_stops_early_still_saves_what_it_recorded(self):
        calls = []
        body = json.dumps(answer((2026, 12, 12, 9, 10, "Club A", 1, None)))
        saved = (pending.targets, pending.fetch, pending.ny_now, record.pending.ny)

        def fetch(sysid, w, timeout=30):
            calls.append(sysid)
            return (200, body) if len(calls) == 1 else (202, "")             # then Parks refuses
        pending.targets = lambda d: (["S", "T", "U", "V"], [date(2026, 12, 7)])
        pending.fetch = fetch
        real_time = pending.time.time
        pending.time.time = lambda: ts(2026, 12, 11, 17, 30)
        try:
            with tempfile.TemporaryDirectory() as d:
                st = pending.collect(d, delay=0, log=lambda *a: None)
                self.assertFalse(st["ok"])
                rec = record.load(d)
                self.assertEqual(rec["Winter 2027"]["2026-12-12"]["S"][1], [[540, 600, "Club A", "1", "", 0]])
        finally:
            pending.time.time = real_time
            pending.targets, pending.fetch = saved[0], saved[1]


if __name__ == "__main__":
    unittest.main()
