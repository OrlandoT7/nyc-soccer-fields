"""Server tests: sign-in rules, uploads and access. Standard library only: python -m unittest discover tests"""
import gzip
import importlib
import json
import os
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)


def load(**env):
    """A fresh copy of server.py with exactly these settings."""
    for k in ("PUBLIC_ACCESS", "GOOGLE_CLIENT_ID", "GOOGLE_CLIENT_SECRET", "SESSION_SECRET", "PUBLIC_URL",
              "ALLOWED_DOMAIN", "EXTRA_ALLOWED_EMAILS", "UPLOAD_KEY", "HOME_ORG", "SITE_TITLE"):
        os.environ.pop(k, None)
    os.environ.update(env)
    sys.modules.pop("server", None)
    return importlib.import_module("server")


GOOGLE = dict(GOOGLE_CLIENT_ID="cid", GOOGLE_CLIENT_SECRET="x", SESSION_SECRET="s" * 32,
              PUBLIC_URL="https://example.test", ALLOWED_DOMAIN="example.org")


class SignInRules(unittest.TestCase):
    def setUp(self):
        self.s = load(**GOOGLE, EXTRA_ALLOWED_EMAILS="guest@gmail.com")

    def claims(self, **kw):
        c = {"aud": "cid", "iss": "https://accounts.google.com", "exp": time.time() + 60, "email_verified": True,
             "email": "ana@example.org", "hd": "example.org"}
        c.update(kw)
        return c

    def test_workspace_account_allowed(self):
        self.assertEqual(self.s.check_id_token(self.claims()), "ana@example.org")

    def test_lookalike_personal_account_refused(self):
        # a Gmail address cannot carry hd, so one that merely ends in the domain is still refused
        self.assertIsNone(self.s.check_id_token(self.claims(email="ana@example.org.evil.com", hd=None)))
        self.assertIsNone(self.s.check_id_token(self.claims(email="ana@gmail.com", hd=None)))

    def test_other_client_unverified_or_expired_refused(self):
        self.assertIsNone(self.s.check_id_token(self.claims(aud="other")))
        self.assertIsNone(self.s.check_id_token(self.claims(email_verified=False)))
        self.assertIsNone(self.s.check_id_token(self.claims(exp=time.time() - 1)))

    def test_extra_address_allowed(self):
        self.assertEqual(self.s.check_id_token(self.claims(email="guest@gmail.com", hd=None)), "guest@gmail.com")

    def test_session_round_trip_and_tamper(self):
        tok = self.s.make_session("ana@example.org")
        self.assertEqual(self.s.read_session(tok), "ana@example.org")
        self.assertIsNone(self.s.read_session(tok[:-1] + ("0" if tok[-1] != "0" else "1")))
        self.assertIsNone(self.s.read_session(self.s.make_session("ana@example.org", now=time.time() - 8 * 86400)))
        self.assertIsNone(self.s.read_session(self.s.make_session("ana@gmail.com")))


class Running(unittest.TestCase):
    """A real server on a free port."""

    def start(self, **env):
        self.data = tempfile.mkdtemp()
        s = load(DATA_DIR=self.data, **env)
        self.httpd = s.ThreadingHTTPServer(("127.0.0.1", 0), s.Handler)
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        return s

    def tearDown(self):
        if hasattr(self, "httpd"):
            self.httpd.shutdown()
            self.httpd.server_close()

    def get(self, path):
        try:
            with urllib.request.urlopen(self.base + path) as r:
                return r.status, r.read()
        except urllib.error.HTTPError as e:
            with e:
                return e.code, e.read()

    def post(self, path, body, key):
        req = urllib.request.Request(self.base + path, data=body, method="POST", headers={"X-Upload-Key": key})
        try:
            with urllib.request.urlopen(req) as r:
                return r.status, r.read()
        except urllib.error.HTTPError as e:
            with e:
                return e.code, e.read()

    def test_no_access_mode_serves_nothing(self):
        self.start()
        self.assertEqual(self.get("/")[0], 503)
        self.assertEqual(self.get("/planner.json")[0], 503)
        self.assertEqual(self.get("/healthz")[0], 200)

    def test_sign_in_required(self):
        self.start(**GOOGLE)
        self.assertEqual(self.get("/")[0], 401)
        self.assertEqual(self.get("/planner.json")[0], 401)
        self.assertEqual(self.get("/config.json")[0], 401)

    def test_upload_then_serve(self):
        self.start(PUBLIC_ACCESS="1", UPLOAD_KEY="k", HOME_ORG="Ours")
        doc = json.dumps({"fields": [], "parks": [], "held": [], "seasons": [], "scrapedAt": "2027-01-01T09:00"}).encode()
        self.assertEqual(self.post("/upload/planner.json", doc, "wrong")[0], 403)
        self.assertEqual(self.post("/upload/planner.json", b"{not json", "k")[0], 400)
        self.assertEqual(self.post("/upload/planner.json", b'{"a":1}', "k")[0], 400)
        self.assertEqual(self.post("/upload/secrets.txt", doc, "k")[0], 400)
        self.assertEqual(self.post("/upload/planner.json", doc, "k")[0], 200)
        self.assertEqual(json.loads(self.get("/planner.json")[1]), json.loads(doc))
        self.assertEqual(json.loads(self.get("/config.json")[1])["org"], "Ours")
        self.assertEqual(json.loads(self.get("/status")[1])["scrapedAt"], "2027-01-01T09:00")
        self.assertIn(b"<script>", self.get("/")[1])

    def test_status_summarises_pending_without_names(self):
        import os
        self.start(PUBLIC_ACCESS="1")
        with open(os.path.join(self.data, "pending.json"), "w") as f:
            json.dump({"generatedAt": "g", "coverageThrough": "2027-08-31",
                       "slots": [["S", "2026-12-12", 780, 840, 1, 900001], ["S", "2027-01-31", 900, 960, 0, 5]]}, f)
        got = json.loads(self.get("/status")[1])["pending"]["file"]
        self.assertEqual(got, {"generatedAt": "g", "coverageThrough": "2027-08-31", "slots": 2,
                               "first": "2026-12-12", "last": "2027-01-31"})

    def test_gzipped_upload(self):
        self.start(PUBLIC_ACCESS="1", UPLOAD_KEY="k")
        req = urllib.request.Request(self.base + "/upload/geo.json", data=gzip.compress(b'{"type":"x"}'), method="POST",
                                     headers={"X-Upload-Key": "k", "Content-Encoding": "gzip"})
        with urllib.request.urlopen(req) as r:
            self.assertEqual(r.status, 200)
        self.assertEqual(self.get("/geo.json")[1], b'{"type":"x"}')

    def test_uploads_off_without_key(self):
        self.start(PUBLIC_ACCESS="1")
        self.assertEqual(self.post("/upload/planner.json", b"{}", "")[0], 503)

    def test_no_path_escape(self):
        self.start(PUBLIC_ACCESS="1")
        self.assertEqual(self.get("/server.py")[0], 404)
        self.assertEqual(self.get("/../server.py")[0], 404)


if __name__ == "__main__":
    unittest.main()
