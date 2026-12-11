import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import permits  # noqa: E402

HEAD = '"Start","End","Field","Sport or Event Type","Event Name","Organization","Event Status"\n'
ROW = ('"12/13/2098 12:00 p.m.","12/13/2098 2:00 p.m.","Soccer Full Field"," Soccer - Non Regulation",'
       '"Our Club - Adult","Our Club","Approved"\n')


def planner(d, codes=("A", "B")):
    with open(os.path.join(d, "planner.json"), "w") as f:
        json.dump({"parks": [{"code": c} for c in codes], "rangeEnd": "2099-12-31"}, f)


class Permits(unittest.TestCase):
    def test_a_challenge_page_is_never_no_permits(self):
        self.assertEqual(permits.classify(202, "<html>challenge</html>"), "refused")
        self.assertEqual(permits.classify(200, "<!doctype html><html>"), "refused")
        self.assertEqual(permits.classify(0, ""), "refused")
        self.assertEqual(permits.classify(500, ""), "failed")
        self.assertEqual(permits.classify(200, HEAD + ROW), "ok")

    def test_a_park_with_no_permits_is_empty_not_failed(self):
        self.assertEqual(permits.classify(404, ""), "empty")
        self.assertEqual(permits.classify(200, "  \n"), "empty")

    def test_parks_no_usage_note_is_no_permits_and_nothing_else_is(self):
        note = '"Field and Court Usage Report for Banneker Playground"\n"There is no field usage information for this park."\n'
        self.assertEqual(permits.classify(200, note), "empty")
        self.assertEqual(permits.classify(200, note.replace("There is no", "There is")), "failed")
        self.assertEqual(permits.classify(200, '"Field and Court Usage Report for X"\n'), "failed")
        self.assertEqual(permits.classify(202, note), "refused")

    def test_rows_follow_the_planner_build(self):
        body = HEAD + ROW + ROW + (
            '"12/14/2026 9:00 p.m.","12/15/2026 1:00 a.m.","Soccer-01","Miscellaneous","Turf Construction","",'
            '"Approved"\n')
        body = body.replace("2098", "2026")
        rows = permits.parse("M076", body, "2026-12-01", "2026-12-31", frozenset({"our club"}))
        self.assertEqual(rows, [
            ["M076", "Soccer Full Field", "2026-12-13", 720, 840, "Our Club", "Soccer - Non Regulation", "A", 1],
            ["M076", "Soccer-01", "2026-12-14", 1260, 1440, "Holder not published", "Turf Construction", "", 0]])
        self.assertEqual(permits.parse("M076", body, "2026-12-14", "2026-12-31"), [rows[1]])

    def test_a_refused_park_keeps_its_last_download_and_goes_first_next_time(self):
        saved = permits.fetch
        try:
            with tempfile.TemporaryDirectory() as d:
                planner(d)
                permits.fetch = lambda code, ua, timeout=30: (200, HEAD + ROW)
                permits.collect(d, "ua", delay=0, log=lambda *a: None)
                with open(os.path.join(d, "permits.json")) as f:
                    first = json.load(f)
                self.assertEqual(sorted(first["parks"]), ["A", "B"])
                asked = []
                permits.fetch = lambda code, ua, timeout=30: (asked.append(code) or ((202, "") if code == "B" else (404, "")))
                first["parks"]["B"] = "2000-01-01T00:00:00+00:00"   # B answered longest ago
                with open(os.path.join(d, "permits.json"), "w") as f:
                    json.dump(first, f)
                st = permits.collect(d, "ua", delay=0, log=lambda *a: None)
                self.assertEqual(asked, ["B", "A"])
                self.assertTrue(st["blocked"])
                with open(os.path.join(d, "permits.json")) as f:
                    doc = json.load(f)
                # A: no permits now (its row is gone, its time is new); B: refused, its rows kept.
                self.assertEqual([r[0] for r in doc["rows"]], ["B"])
                self.assertEqual(doc["parks"]["B"], "2000-01-01T00:00:00+00:00")
                self.assertGreater(doc["parks"]["A"], "2001")
        finally:
            permits.fetch = saved

    def test_three_refusals_stop_the_download(self):
        saved = permits.fetch
        try:
            with tempfile.TemporaryDirectory() as d:
                planner(d, codes=("A", "B", "C", "D", "E"))
                permits.fetch = lambda code, ua, timeout=30: (202, "")
                st = permits.collect(d, "ua", delay=0, log=lambda *a: None)
                self.assertEqual((st["refused"], st["skipped"]), (3, 2))
                self.assertFalse(os.path.exists(os.path.join(d, "permits.json")))
        finally:
            permits.fetch = saved


    def test_status_names_what_a_failed_park_got_back(self):
        saved = permits.fetch
        try:
            with tempfile.TemporaryDirectory() as d:
                planner(d, codes=("A", "B"))
                permits.fetch = lambda code, ua, timeout=30: (500, "Internal  error\npage")
                st = permits.collect(d, "ua", delay=0, log=lambda *a: None)
                self.assertEqual(st["answers"], {"500 failed: Internal error page": [2, "A", "B"]})
        finally:
            permits.fetch = saved

    def test_a_second_run_is_turned_away_while_one_is_going(self):
        import pending
        pending.RUN_LOCK.acquire()
        try:
            self.assertEqual(pending.run_and_record("/nowhere", log=lambda *a: None)["error"],
                             "a run is already going")
        finally:
            pending.RUN_LOCK.release()


    def test_parks_with_a_priority_field_go_first(self):
        saved = permits.fetch
        try:
            with tempfile.TemporaryDirectory() as d:
                planner(d, codes=("A", "B", "C"))
                with open(os.path.join(d, "planner.json")) as f:
                    doc = json.load(f)
                doc["fields"] = [{"p": 2, "pri": True}]
                with open(os.path.join(d, "planner.json"), "w") as f:
                    json.dump(doc, f)
                asked = []
                permits.fetch = lambda code, ua, timeout=30: (asked.append(code), (404, ""))[1]
                permits.collect(d, "ua", delay=0, log=lambda *a: None)
                self.assertEqual(asked, ["C", "A", "B"])
        finally:
            permits.fetch = saved

    def test_a_blocked_download_is_caught_up_and_counted_as_one(self):
        """2026-12-10 11:00: Parks refused after 171 of 197 parks and the rest were skipped."""
        saved = permits.fetch
        try:
            with tempfile.TemporaryDirectory() as d:
                planner(d, codes=("A", "B", "C", "D", "E", "F"))
                calls = []
                # First pass: A and B answer, then three refusals stop it (F skipped).
                permits.fetch = lambda code, ua, timeout=30: (calls.append(code), (200, HEAD + ROW) if code in "AB" else (202, ""))[1]
                st = permits.collect(d, "ua", delay=0, log=lambda *a: None)
                self.assertEqual((st["ok"], st["refused"], st["skipped"], st["blocked"]), (2, 3, 1, True))
                self.assertEqual(permits.unread(d, st["started"]), ["C", "D", "E", "F"])
                calls.clear()
                permits.fetch = lambda code, ua, timeout=30: (calls.append(code), (200, HEAD + ROW) if code != "E" else (404, ""))[1]
                slept = []
                cst = permits.catch_up(d, "ua", st, delay=0, log=lambda *a: None, sleep=slept.append)
                self.assertEqual(calls, ["C", "D", "E", "F"])   # only the unread parks, never A or B again
                self.assertEqual((cst["ok"], cst["empty"]), (3, 1))
                self.assertEqual((st["parks"], st["ok"], st["empty"], st["refused"], st["skipped"]), (6, 5, 1, 0, 0))
                self.assertFalse(st["blocked"])
                self.assertEqual(st["firstPass"]["refused"], 3)
                self.assertEqual(permits.STATUS["ok"], 5)
                with open(os.path.join(d, "permits.json")) as f:
                    doc = json.load(f)
                self.assertEqual(sorted(doc["parks"]), ["A", "B", "C", "D", "E", "F"])
                self.assertEqual(sorted(r[0] for r in doc["rows"]), ["A", "B", "C", "D", "F"])
                self.assertEqual(permits.unread(d, st["started"]), [])
        finally:
            permits.fetch = saved

    def test_the_catch_up_waits_out_the_block(self):
        from datetime import datetime, timedelta
        saved = permits.fetch
        try:
            with tempfile.TemporaryDirectory() as d:
                planner(d, codes=("A",))
                permits.fetch = lambda code, ua, timeout=30: (202, "")
                st = permits.collect(d, "ua", delay=0, log=lambda *a: None)
                ended = datetime.fromisoformat(st["finished"])
                slept = []
                permits.catch_up(d, "ua", st, delay=0, log=lambda *a: None, sleep=slept.append,
                                 now=ended + timedelta(minutes=5))
                self.assertEqual(slept, [15 * 60])
                slept.clear()
                permits.catch_up(d, "ua", st, delay=0, log=lambda *a: None, sleep=slept.append,
                                 now=ended + timedelta(hours=2))
                self.assertEqual(slept, [])
        finally:
            permits.fetch = saved

    def test_a_second_catch_up_waits_from_the_first_and_reads_only_what_is_left(self):
        from datetime import datetime, timedelta
        saved = permits.fetch
        try:
            with tempfile.TemporaryDirectory() as d:
                planner(d, codes=("A", "B", "C", "D", "E", "F"))
                permits.fetch = lambda code, ua, timeout=30: (200, HEAD + ROW) if code == "A" else (202, "")
                st = permits.collect(d, "ua", delay=0, log=lambda *a: None)   # A; B-D refused; E, F skipped
                permits.fetch = lambda code, ua, timeout=30: (200, HEAD + ROW) if code == "B" else (202, "")
                permits.catch_up(d, "ua", st, delay=0, log=lambda *a: None, sleep=lambda s: None)
                self.assertTrue(st["blocked"])
                self.assertEqual(st["catchUp"]["attempt"], 1)
                ended = datetime.fromisoformat(st["catchUp"]["finished"])
                asked, slept = [], []
                permits.fetch = lambda code, ua, timeout=30: (asked.append(code), (200, HEAD + ROW))[1]
                permits.catch_up(d, "ua", st, delay=0, log=lambda *a: None, sleep=slept.append,
                                 now=ended + timedelta(minutes=10), gap=permits.CATCHUP_GAPS[1])
                self.assertEqual(slept, [permits.CATCHUP_GAPS[1] - 10 * 60])   # from the first catch-up, not the download
                self.assertEqual(sorted(asked), ["C", "D", "E", "F"])
                self.assertFalse(st["blocked"])
                self.assertEqual(st["catchUp"]["attempt"], 2)
                self.assertEqual(st["firstPass"]["ok"], 1)   # still the download's own counts
                self.assertEqual((st["parks"], st["ok"], st["refused"], st["skipped"]), (6, 6, 0, 0))
        finally:
            permits.fetch = saved

    def test_still_blocked_after_the_catch_up_says_so(self):
        saved = permits.fetch
        try:
            with tempfile.TemporaryDirectory() as d:
                planner(d, codes=("A", "B", "C", "D", "E"))
                permits.fetch = lambda code, ua, timeout=30: (200, HEAD + ROW) if code == "A" else (202, "")
                st = permits.collect(d, "ua", delay=0, log=lambda *a: None)
                permits.fetch = lambda code, ua, timeout=30: (202, "")
                permits.catch_up(d, "ua", st, delay=0, log=lambda *a: None, sleep=lambda s: None)
                self.assertTrue(st["blocked"])
                self.assertEqual((st["parks"], st["ok"], st["refused"], st["skipped"]), (5, 1, 3, 1))
        finally:
            permits.fetch = saved

    def test_nothing_to_catch_up_reads_nothing(self):
        saved = permits.fetch
        try:
            with tempfile.TemporaryDirectory() as d:
                planner(d, codes=("A", "B"))
                permits.fetch = lambda code, ua, timeout=30: (404, "")
                st = permits.collect(d, "ua", delay=0, log=lambda *a: None)
                permits.fetch = lambda code, ua, timeout=30: self.fail("read a park that had answered")
                self.assertIsNone(permits.catch_up(d, "ua", st, delay=0, log=lambda *a: None,
                                                   sleep=lambda s: self.fail("waited for nothing")))
                self.assertNotIn("catchUp", st)
        finally:
            permits.fetch = saved

    def test_a_park_added_by_a_new_planner_is_caught_up(self):
        """2026-12-10: planner.json went 197 -> 205 parks at 11:31, mid-read."""
        saved = permits.fetch
        try:
            with tempfile.TemporaryDirectory() as d:
                planner(d, codes=("A",))
                permits.fetch = lambda code, ua, timeout=30: (404, "")
                st = permits.collect(d, "ua", delay=0, log=lambda *a: None)
                planner(d, codes=("A", "N"))
                asked = []
                permits.fetch = lambda code, ua, timeout=30: (asked.append(code), (404, ""))[1]
                permits.catch_up(d, "ua", st, delay=0, log=lambda *a: None, sleep=lambda s: None)
                self.assertEqual(asked, ["N"])
                self.assertEqual((st["parks"], st["empty"]), (2, 2))
        finally:
            permits.fetch = saved


if __name__ == "__main__":
    unittest.main()
