"""
Web server for NYC Soccer Fields: serves the page and its data files, optionally behind Google sign-in.

The page (public/index.html) is static and does all its searching in the browser. Its data is not in
this repository: a scraper uploads it after each run, and the server keeps it on a volume.

Routes
  /                     the page
  /planner.json         the search data (uploaded)
  /geo.json             shorelines, parks and field outlines for the map (uploaded)
  /logo.png             the home organisation's logo, if one was uploaded
  /config.json          who the page is for, built from the environment
  POST /upload/<file>   replace planner.json, geo.json or logo.png, or send club.json (the home
                        organisation's own requests; kept for rebuild.py, never served);
                        header X-Upload-Key: <UPLOAD_KEY>
  /pending.json         slots held by permits Parks has not issued yet (collected here, see pending.py)
  /permits.json         issued permits, downloaded fresh before each pending read (permits.py)
  /record.json          the season record: each day's approved permits, frozen (record.py)
  POST /admin/pending   run the pending read now; X-Upload-Key; ?limit=N&weeks=N&save=0 for a test
  /status               when the data was last uploaded, how old the permits are, how the last
                        pending read went (no sign-in)
  /healthz              ok (no sign-in)
  /login, /auth/callback, /logout   Google sign-in

Environment
  DATA_DIR              where uploads are kept (default ./data; on Railway, the volume mount)
  UPLOAD_KEY            password for uploads; uploads are refused while it is unset
  PORT                  set by Railway (default 8080)
  HOST                  address to listen on (default 127.0.0.1, this machine only; 0.0.0.0 on Railway)

  Access: either sign-in or open access must be set, or the page is not served.
  PUBLIC_ACCESS=1       serve without sign-in (a public deployment, or running it on your own machine)
  GOOGLE_CLIENT_ID, GOOGLE_CLIENT_SECRET, SESSION_SECRET, PUBLIC_URL, ALLOWED_DOMAIN
                        Google sign-in, limited to one Google Workspace domain
  EXTRA_ALLOWED_EMAILS  optional, comma-separated addresses outside that domain

  The page (all optional; without HOME_ORG it is a plain finder and the "our time" features stay hidden)
  SITE_TITLE            title and heading (default "NYC Soccer Fields")
  HOME_ORG              short name of the organisation whose permits and requests the data flags
  HOME_ORG_FULL         its full name, used in the permit holder list
  HOME_SOURCE           one line on where its requests come from, shown under the title
  CITY_TILES=0          leave out the streets and 3D buildings (tiles.openfreemap.org)
  PERMITS_FROM_MAP=1    use the permits read fresh at each pending read: each park's permit download
                        (permits.py) for today on; where a park's download failed, the uploaded
                        permits plus any the pending read's map shows that they lack
  SERVER_BUILD=1        rebuild planner.json's daily half here after each permit download and each
                        club.json upload (rebuild.py): the window, permits, free time, the home
                        organisation's requests. The field catalogue stays as last uploaded.

  Pending requests (pending.py): PENDING_TIMES (default 05:00,11:00,17:00,23:00 New York; "off"),
  PENDING_DELAY (default 0.5 s), HOME_HOLDERS (the home organisation's holder names on Parks' map)
"""
import base64
import gzip
import hashlib
import hmac
import json
import os
import secrets
import tempfile
import threading
import time
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pending
import rebuild
import record

APP = os.path.dirname(os.path.abspath(__file__))
PAGE = os.path.join(APP, "public", "index.html")
DATA = os.environ.get("DATA_DIR", os.path.join(APP, "data"))
PORT = int(os.environ.get("PORT", "8080"))
HOST = os.environ.get("HOST", "127.0.0.1")   # Railway needs 0.0.0.0; the default keeps a local run off the network
UPLOAD_KEY = os.environ.get("UPLOAD_KEY", "")
MAX_UPLOAD = 64 * 1024 * 1024
FILES = {"planner.json": "application/json", "geo.json": "application/json", "logo.png": "image/png"}
# club.json: the club's own requests (rebuild.py), uploaded after each permit sync; never served.
UPLOADS = {**FILES, "club.json": "application/json"}
SERVER_BUILD = os.environ.get("SERVER_BUILD", "").strip().lower() in ("1", "true", "yes")
SERVED = {**FILES, "pending.json": "application/json",   # pending.json, permits.json and
          "record.json": "application/json",             # record.json are written here,
          "permits.json": "application/json"}            # never uploaded

PUBLIC = os.environ.get("PUBLIC_ACCESS", "").strip().lower() in ("1", "true", "yes")
G_ID = os.environ.get("GOOGLE_CLIENT_ID", "")
G_SECRET = os.environ.get("GOOGLE_CLIENT_SECRET", "")
SESSION_SECRET = os.environ.get("SESSION_SECRET", "")
PUBLIC_URL = os.environ.get("PUBLIC_URL", "").rstrip("/")
DOMAIN = os.environ.get("ALLOWED_DOMAIN", "").strip().lower().lstrip("@")
EXTRA = frozenset(e.strip().lower() for e in os.environ.get("EXTRA_ALLOWED_EMAILS", "").split(",") if e.strip())
AUTH_READY = bool(G_ID and G_SECRET and SESSION_SECRET and PUBLIC_URL and DOMAIN)
SESSION_DAYS = 7
COOKIE, STATE_COOKIE = "sf_session", "sf_state"

TITLE = os.environ.get("SITE_TITLE", "").strip() or "NYC Soccer Fields"


def config():
    c = {"title": TITLE, "org": os.environ.get("HOME_ORG", "").strip(),
         "orgFull": os.environ.get("HOME_ORG_FULL", "").strip(), "source": os.environ.get("HOME_SOURCE", "").strip()}
    if os.environ.get("CITY_TILES", "").strip().lower() in ("0", "false", "no"):
        c["cityTiles"] = False      # streets and buildings come from tiles.openfreemap.org
    if os.environ.get("PERMITS_FROM_MAP", "").strip().lower() in ("1", "true", "yes"):
        c["permitsFromMap"] = True
    if os.path.exists(os.path.join(DATA, "logo.png")):
        c["logo"] = "logo.png"
    return c


# ── sessions: a signed cookie holding the email and an expiry ──

def _sign(payload):
    return hmac.new(SESSION_SECRET.encode(), payload.encode(), hashlib.sha256).hexdigest()


def make_session(email, now=None):
    exp = int((now or time.time()) + SESSION_DAYS * 86400)
    payload = base64.urlsafe_b64encode(f"{email}|{exp}".encode()).decode()
    return f"{payload}.{_sign(payload)}"


def allowed_email(email):
    e = str(email or "").strip().lower()
    return bool(DOMAIN) and e.endswith("@" + DOMAIN) or e in EXTRA


def read_session(value, now=None):
    """The signed-in email, or None if the cookie is missing, forged, expired or no longer allowed."""
    try:
        payload, sig = value.rsplit(".", 1)
        if not hmac.compare_digest(sig, _sign(payload)):
            return None
        email, exp = base64.urlsafe_b64decode(payload.encode()).decode().rsplit("|", 1)
        if int(exp) < (now or time.time()) or not allowed_email(email):
            return None
        return email
    except Exception:  # noqa: BLE001
        return None


def check_id_token(claims):
    """Claims from Google's ID token (fetched straight from Google's token endpoint over TLS) -> email or None."""
    if claims.get("aud") != G_ID or claims.get("iss") not in ("https://accounts.google.com", "accounts.google.com"):
        return None
    if int(claims.get("exp", 0)) < time.time() or claims.get("email_verified") not in (True, "true"):
        return None
    email = str(claims.get("email") or "").strip().lower()
    if email in EXTRA:
        return email
    # hd is the Google Workspace domain: a personal Gmail that only looks similar has none, and is refused
    if str(claims.get("hd") or "").lower() != DOMAIN or not allowed_email(email):
        return None
    return email


def decode_jwt_payload(tok):
    part = tok.split(".")[1]
    return json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)))


def message(title, body):
    return f"""<!doctype html><meta charset=utf-8><meta name=viewport content="width=device-width,initial-scale=1"><title>{title}</title>
<body style="font:16px system-ui;max-width:34rem;margin:15vh auto;padding:0 16px;color:#e2e8f0;background:#0b1020">
<h2>{title}</h2>{body}</body>"""


def signin_page(note=""):
    return message(TITLE, f"""<p>Sign in with your <b>@{DOMAIN}</b> Google account to see the page.</p>{note}
<p><a href="/login" style="display:inline-block;background:#15803d;color:#fff;padding:10px 16px;border-radius:8px;text-decoration:none;font-weight:600">Sign in with Google</a></p>""")


def log(*a):
    print(datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S"), *a, flush=True)


# ── files: uploads are written whole and renamed into place, so a reader never sees half a file ──

_gz = {}


def read_file(name, want_gzip):
    path = PAGE if name == "index.html" else os.path.join(DATA, name)
    st = os.stat(path)
    if not want_gzip or name == "logo.png":
        with open(path, "rb") as f:
            return f.read(), False
    hit = _gz.get(name)
    if not hit or hit[0] != st.st_mtime_ns:
        with open(path, "rb") as f:
            hit = (st.st_mtime_ns, gzip.compress(f.read(), 6))
        _gz[name] = hit
    return hit[1], True


def save_upload(name, body):
    if name.endswith(".json"):
        doc = json.loads(body)          # refuse anything that is not whole, valid JSON
        if name == "planner.json" and not all(k in doc for k in ("fields", "parks", "held", "seasons")):
            raise ValueError("planner.json is missing fields, parks, held or seasons")
        if name == "club.json" and not isinstance(doc.get("ours"), list):
            raise ValueError("club.json has no ours list")
    elif not body.startswith(b"\x89PNG"):
        raise ValueError("logo.png is not a PNG")
    os.makedirs(DATA, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=DATA, prefix=".upload-")
    with os.fdopen(fd, "wb") as f:
        f.write(body)
    os.replace(tmp, os.path.join(DATA, name))


def status():
    out = {"access": "open" if PUBLIC else "google" if AUTH_READY else "not set up", "files": {}}
    for name in FILES:
        p = os.path.join(DATA, name)
        if os.path.exists(p):
            out["files"][name] = {"bytes": os.path.getsize(p), "uploaded": datetime.fromtimestamp(
                os.path.getmtime(p), timezone.utc).isoformat(timespec="seconds")}
    try:
        with open(os.path.join(DATA, "planner.json")) as f:
            d = json.load(f)
        out["scrapedAt"], out["generatedAt"] = d.get("scrapedAt"), d.get("generatedAt")
    except Exception:  # noqa: BLE001
        pass
    ps = pending.read_status(DATA)
    last = ps.get("last") or {}
    out["pending"] = {"lastOk": ps.get("lastOk"), "lastRun": {k: last.get(k) for k in (
        "started", "finished", "ok", "fields", "weeks", "requests", "failures", "failureKinds", "slots", "error") if k in last}}
    if pending.PROGRESS:
        out["pending"]["running"] = dict(pending.PROGRESS)
    # What the saved pending.json holds, without holder names or request numbers: how far it
    # reaches and how many slots, so it can be checked without signing in.
    try:
        with open(os.path.join(DATA, "pending.json")) as f:
            doc = json.load(f)
        days = sorted(x[1] for x in doc.get("slots", []))
        out["pending"]["file"] = {k: doc.get(k) for k in (
            "generatedAt", "partialThrough", "homeThrough", "coverageThrough") if doc.get(k)}
        out["pending"]["file"].update(slots=len(days), first=days[0] if days else None,
                                      last=days[-1] if days else None)
    except Exception:  # noqa: BLE001 — no file yet is a state, not an error
        pass
    # The permit download (permits.py): the last attempt, and what the saved permits.json holds,
    # counts only. `blocked`: Parks refused it and parks were still unread after the catch-up
    # (permits.catch_up), so the page fell back to the uploaded permits for those.
    # The download this server ran last, as soon as it ends (permits.STATUS), else the recorded one:
    # the record is written only once the map read after it finishes, hours later.
    import permits
    out["permits"] = {"lastRun": dict(permits.STATUS or last.get("permits") or {})}
    # The server's own rebuild of the page's daily half (rebuild.py), when SERVER_BUILD is on.
    out["rebuild"] = {"on": SERVER_BUILD, "last": dict(rebuild.STATUS)}
    try:
        with open(os.path.join(DATA, "permits.json")) as f:
            doc = json.load(f)
        pk = doc.get("parks") or {}
        out["permits"]["file"] = {"generatedAt": doc.get("generatedAt"), "rows": len(doc.get("rows") or []),
                                  "parks": len(pk), "oldestPark": min(pk.values(), default=None)}
    except Exception:  # noqa: BLE001
        pass
    # The season record (record.py): days written and frozen, and whether every field made it.
    try:
        fields = len(pending.targets(DATA)[0])
        out["record"] = record.summary(record.load(DATA), fields)
    except Exception as e:  # noqa: BLE001
        out["record"] = {"error": f"{type(e).__name__}: {e}"}
    return out


class Handler(BaseHTTPRequestHandler):
    server_version = "soccer-fields"

    def log_message(self, *a):
        pass

    def send(self, code, body, ctype="text/html; charset=utf-8", extra=None):
        b = body if isinstance(body, bytes) else body.encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(b)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(b)

    def cookie(self, name):
        c = SimpleCookie()
        try:
            c.load(self.headers.get("Cookie") or "")
        except Exception:  # noqa: BLE001
            return ""
        return c[name].value if name in c else ""

    @staticmethod
    def set_cookie(name, value, max_age):
        return f"{name}={value}; Path=/; Max-Age={max_age}; HttpOnly; Secure; SameSite=Lax"

    def user(self):
        return read_session(self.cookie(COOKIE)) if AUTH_READY else None

    def auth_routes(self, path, q):
        if path == "/login":
            if not AUTH_READY:
                return self.send(503, message(TITLE, "<p>Sign-in isn't set up yet.</p>")) or True
            st = secrets.token_urlsafe(24)
            url = "https://accounts.google.com/o/oauth2/v2/auth?" + urllib.parse.urlencode({
                "client_id": G_ID, "redirect_uri": PUBLIC_URL + "/auth/callback", "response_type": "code",
                "scope": "openid email", "state": st, "prompt": "select_account", **({} if EXTRA else {"hd": DOMAIN})})
            self.send(302, "", "text/plain", {"Location": url, "Set-Cookie": self.set_cookie(STATE_COOKIE, st, 600)})
            return True
        if path == "/auth/callback":
            st = self.cookie(STATE_COOKIE)
            if not AUTH_READY or not st or not hmac.compare_digest(st, (q.get("state") or [""])[0]) or not q.get("code"):
                self.send(400, signin_page("<p>That sign-in link expired. Try again.</p>"))
                return True
            try:
                body = urllib.parse.urlencode({"code": q["code"][0], "client_id": G_ID, "client_secret": G_SECRET,
                                               "redirect_uri": PUBLIC_URL + "/auth/callback",
                                               "grant_type": "authorization_code"}).encode()
                with urllib.request.urlopen("https://oauth2.googleapis.com/token", body, timeout=20) as r:
                    email = check_id_token(decode_jwt_payload(json.load(r)["id_token"]))
            except Exception as e:  # noqa: BLE001
                log("sign-in failed:", type(e).__name__)
                email = None
            if not email:
                self.send(403, signin_page(f"<p>That account can't open this page. Use an <b>@{DOMAIN}</b> account.</p>"))
                return True
            log("signed in:", email.split("@")[1])
            self.send_response(302)
            self.send_header("Location", "/")
            self.send_header("Set-Cookie", self.set_cookie(COOKIE, make_session(email), SESSION_DAYS * 86400))
            self.send_header("Set-Cookie", self.set_cookie(STATE_COOKIE, "", 0))
            self.send_header("Content-Length", "0")
            self.end_headers()
            return True
        if path == "/logout":
            self.send(200, signin_page("<p>You're signed out.</p>"), extra={"Set-Cookie": self.set_cookie(COOKIE, "", 0)})
            return True
        return False

    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        u = urllib.parse.urlparse(self.path)
        q = urllib.parse.parse_qs(u.query)
        if u.path == "/healthz":
            return self.send(200, "ok", "text/plain")
        if u.path == "/status":
            return self.send(200, json.dumps(status(), indent=2), "application/json")
        if self.auth_routes(u.path, q):
            return
        if not PUBLIC:
            if not AUTH_READY:
                return self.send(503, message(TITLE, "<p>Sign-in isn't set up yet.</p>"))
            if not self.user():
                return self.send(401, signin_page())
        if u.path == "/config.json":
            return self.send(200, json.dumps(config()), "application/json")
        name = "index.html" if u.path in ("/", "/index.html") else u.path.lstrip("/")
        if name != "index.html" and name not in SERVED:
            return self.send(404, "Not found", "text/plain")
        gz = "gzip" in (self.headers.get("Accept-Encoding") or "")
        try:
            body, zipped = read_file(name, gz)
        except FileNotFoundError:
            if name == "planner.json":
                return self.send(404, "No field data has been uploaded yet.", "text/plain")
            return self.send(404, "Not found", "text/plain")
        ctype = "text/html; charset=utf-8" if name == "index.html" else SERVED[name]
        self.send(200, body, ctype, {"Content-Encoding": "gzip", "Vary": "Accept-Encoding"} if zipped else None)

    def do_POST(self):
        u = urllib.parse.urlparse(self.path)
        if u.path == "/admin/pending":
            return self.admin_pending(urllib.parse.parse_qs(u.query))
        if not u.path.startswith("/upload/"):
            return self.send(404, "Not found", "text/plain")
        name = u.path[len("/upload/"):]
        if not UPLOAD_KEY:
            return self.send(503, "Uploads are off: UPLOAD_KEY is not set.", "text/plain")
        if not hmac.compare_digest(self.headers.get("X-Upload-Key") or "", UPLOAD_KEY):
            return self.send(403, "Wrong upload key.", "text/plain")
        if name not in UPLOADS:
            return self.send(400, f"Upload one of: {', '.join(UPLOADS)}", "text/plain")
        size = int(self.headers.get("Content-Length") or 0)
        if not 0 < size <= MAX_UPLOAD:
            return self.send(413, "Empty or too large.", "text/plain")
        body = self.rfile.read(size)
        if (self.headers.get("Content-Encoding") or "").lower() == "gzip":
            body = gzip.decompress(body)
        try:
            save_upload(name, body)
        except Exception as e:  # noqa: BLE001
            return self.send(400, f"Not saved: {e}", "text/plain")
        _gz.pop(name, None)
        log(f"upload {name}: {len(body):,} bytes")
        if name == "club.json" and SERVER_BUILD and not pending.RUN_LOCK.locked():
            threading.Thread(target=rebuild.run, args=(DATA, log), daemon=True).start()
        self.send(200, json.dumps({"saved": name, "bytes": len(body)}), "application/json")


    def admin_pending(self, q):
        if not UPLOAD_KEY or not hmac.compare_digest(self.headers.get("X-Upload-Key") or "", UPLOAD_KEY):
            return self.send(403, "Wrong upload key.", "text/plain")
        num = lambda k: int((q.get(k) or ["0"])[0] or 0)  # noqa: E731
        if (q.get("save") or ["1"])[0] == "0":
            # A test: a few fields and weeks, nothing saved, answered when done.
            st = pending.collect(DATA, limit=min(num("limit") or 5, 50), weeks_limit=min(num("weeks") or 1, 4),
                                 save=False, log=log)
            return self.send(200, json.dumps(st, indent=1), "application/json")
        if pending.RUN_LOCK.locked():
            return self.send(409, json.dumps({"started": False, "why": "a read is already going",
                                              "watch": "/status"}), "application/json")
        threading.Thread(target=pending.run_and_record, args=(DATA, log), daemon=True).start()
        self.send(202, json.dumps({"started": True, "watch": "/status"}), "application/json")


if __name__ == "__main__":
    mode = "open access" if PUBLIC else "Google sign-in" if AUTH_READY else "NOT SERVING (no access mode set)"
    log(f"{TITLE} on {HOST}:{PORT}, data in {DATA}, {mode}, uploads {'on' if UPLOAD_KEY else 'off'}")
    pending.start_timer(DATA, log)
    ThreadingHTTPServer((HOST, PORT), Handler).serve_forever()
