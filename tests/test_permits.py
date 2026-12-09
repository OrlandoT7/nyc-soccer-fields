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


if __name__ == "__main__":
    unittest.main()
