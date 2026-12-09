"""rebuild.py: the page's daily half rebuilt on the server. The row-for-row match with the club's
own build (129,392 free rows, 12,880 permits) was checked against real data on 2026-12-09; these
pin the rules on a small made-up park."""
import os
import sys
import unittest
from datetime import date, datetime, timezone

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import rebuild  # noqa: E402

HOURS = {"lit": False, "end": None, "syn": True, "granted": [None] * 12}
NOW = datetime(2098, 6, 2, 16, tzinfo=timezone.utc)


def base(**kw):
    b = {"rangeStart": "2098-06-01", "rangeEnd": "2098-11-30", "scrapedAt": "2098-06-01T10:00",
         "scrapedFrom": "2098-06-01T10:00",
         "parks": [{"code": "A"}, {"code": "B"}],
         "fields": [{"p": 0, "id": "Soccer-01", "lit": True, "hours": dict(HOURS, lit=True, end=1320)},
                    {"p": 1, "id": "Soccer-01", "lit": True, "hours": dict(HOURS, lit=True, end=1320)}],
         "held": [[0, 1, 600, 720, 0, 0, 0, ""], [1, 1, 600, 720, 1, 0, 0, "Y"]],
         "orgs": ["Old Club", "B Club"], "orgKinds": ["", "Y"], "types": ["Soccer"],
         "free": [], "ours": [[1, 3, 1080, 1200, 0, 990001]], "statuses": ["Submitted"]}
    b.update(kw)
    return b


def run(b, permits=None, club=None, today=date(2098, 6, 2)):
    return rebuild.rebuild(b, permits, club, today=today, now=NOW)[0]


class Rebuild(unittest.TestCase):
    def test_a_newer_download_replaces_a_parks_permits_and_frees_the_cancelled_time(self):
        p = {"parks": {"A": "2098-06-02T12:00:00+00:00"},
             "rows": [["A", "Soccer-01", "2098-06-03", 900, 960, "New Club", "Soccer", "", 0]]}
        d = run(base(), p)
        held = {(h[0], h[1], h[2], h[3], d["orgs"][h[4]]) for h in d["held"]}
        # Park A: the old 10-12 permit (day 1 = Jun 2 = new day 0) is gone, the new one is in.
        self.assertIn((0, 1, 900, 960, "New Club"), held)
        self.assertNotIn((0, 0, 600, 720, "Old Club"), held)
        # Park B: no newer download, so its permit is carried and moved to the new window.
        self.assertIn((1, 0, 600, 720, "B Club"), held)
        free_a0 = sorted((s, e) for f, dd, s, e in d["free"] if f == 0 and dd == 0)
        self.assertEqual(free_a0, [(480, 1320)])
        free_b0 = sorted((s, e) for f, dd, s, e in d["free"] if f == 1 and dd == 0)
        self.assertEqual(free_b0, [(480, 600), (720, 1320)])

    def test_an_older_download_changes_nothing(self):
        p = {"parks": {"A": "2098-06-01T13:00:00+00:00"}, "rows": []}   # 09:00 NY, before 10:00
        d = run(base(), p)
        self.assertEqual(len(d["held"]), 2)

    def test_freshness_is_judged_per_park(self):
        # A was read the day before the base's newest park: a download between the two is newer
        # for A, and must replace it, but not for B.
        b = base(parkRead={"A": "2098-05-31T10:00", "B": "2098-06-01T10:00"})
        p = {"parks": {"A": "2098-06-01T12:00:00+00:00", "B": "2098-06-01T12:00:00+00:00"},   # 08:00 NY
             "rows": [["A", "Soccer-01", "2098-06-03", 900, 960, "New Club", "Soccer", "", 0]]}
        d = run(b, p)
        orgs = {d["orgs"][h[4]] for h in d["held"]}
        self.assertEqual(orgs, {"New Club", "B Club"})
        self.assertEqual(d["parkRead"], {"A": "2098-06-01T08:00", "B": "2098-06-01T10:00"})
        self.assertEqual((d["scrapedAt"], d["scrapedFrom"]), ("2098-06-01T10:00", "2098-06-01T08:00"))

    def test_the_window_moves_to_today_and_the_season_after(self):
        d = run(base(), today=date(2098, 9, 1))
        self.assertEqual((d["rangeStart"], d["rangeEnd"]), ("2098-09-01", "2099-03-31"))
        self.assertEqual([s["name"] for s in d["seasons"]], ["Fall 2098", "Winter 2099"])
        self.assertEqual(len(d["dusk"]), 212)
        self.assertEqual(d["held"], [])          # June's permits are past
        self.assertEqual(d["ours"], [])

    def test_the_clubs_upload_replaces_its_requests(self):
        club = {"ours": [["B", "Soccer-01", "2098-06-05", 1080, 1200, "Pending Final Approval", 990002]],
                "seasonRequests": {"Fall 2098": 1}}
        d = run(base(), club=club)
        self.assertEqual(d["ours"], [[1, 3, 1080, 1200, 0, 990002]])
        self.assertEqual(d["statuses"], ["Pending Final Approval"])
        self.assertEqual(d["seasonRequests"], {"Fall 2098": 1})
        # Without one, the last build's requests move with the window.
        self.assertEqual(run(base())["ours"], [[1, 2, 1080, 1200, 0, 990001]])

    def test_grass_closes_in_winter_and_unlit_fields_run_to_dusk(self):
        f = {"lit": False, "hours": dict(HOURS, syn=False)}
        self.assertEqual(rebuild.free_of(f, date(2098, 1, 10), [], 1020), [])
        f = {"lit": False, "hours": dict(HOURS)}
        # December, turf, unlit: the slot finder closes at 4 pm, then free to dusk.
        self.assertEqual(rebuild.free_of(f, date(2098, 12, 10), [[900, 990]], 1020),
                         [[480, 900], [990, 1020]])

    def test_pieces_under_an_hour_are_dropped_and_granted_hours_extend_the_close(self):
        f = {"lit": True, "hours": dict(HOURS, lit=True, end=1320)}
        self.assertEqual(rebuild.free_of(f, date(2098, 6, 10), [[500, 1300]], 0), [])
        g = {"lit": False, "hours": dict(HOURS, granted=[None] * 5 + [1260] + [None] * 6)}
        # Granted to 9 pm in June, past the 8 pm step; then free on to dusk, as the club's build does.
        self.assertEqual(rebuild.free_of(g, date(2098, 6, 10), [], 1300), [[480, 1260], [1260, 1300]])


if __name__ == "__main__":
    unittest.main()
