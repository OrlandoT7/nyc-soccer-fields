import os
import sys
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

    def test_only_unissued_in_season_slots_and_home_holders_skipped(self):
        doc = {"availability": {
            "1": {"in_season": True, "is_issued": True, "permit_holder": "A", "permit_number": 1},
            "2": {"in_season": True, "is_issued": False, "permit_holder": "GoodRec", "permit_number": 985107},
            "3": {"in_season": False},
            "4": {"in_season": True, "is_issued": False, "permit_holder": "FootyNYC", "permit_number": 9},
            "5": {"in_season": True, "num_pending_permits": 2},
        }}
        self.assertEqual(sorted(pending.unissued(doc, frozenset({"footynyc"}))), [(2, 985107), (5, "")])

    def test_half_hours_merge_into_new_york_blocks(self):
        a = ts(2026, 12, 16, 19, 30, -5)          # Wed 16 Dec 7:30 PM EST
        got = pending.blocks("M038-SOCCER-1", [(a, 985107), (a + 1800, 985107), (a + 3600, 985107)])
        self.assertEqual(got, [["M038-SOCCER-1", "2026-12-16", 1170, 1260]])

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


if __name__ == "__main__":
    unittest.main()
