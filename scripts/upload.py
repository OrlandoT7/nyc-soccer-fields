#!/usr/bin/env python3
"""Upload the page's data files to a running server.

    SOCCER_FIELDS_URL=https://… SOCCER_FIELDS_UPLOAD_KEY=… python scripts/upload.py DIR

DIR holds planner.json and geo.json, and optionally logo.png. Each file is sent gzipped to
POST /upload/<name>; the server checks it and swaps it in whole. Exits non-zero if any upload fails.
Standard library only, so it runs from any Python 3.9+.
"""
import gzip
import os
import sys
import urllib.error
import urllib.request

FILES = ("planner.json", "geo.json", "logo.png")


def main(argv):
    if len(argv) != 2:
        sys.exit(__doc__)
    base = os.environ.get("SOCCER_FIELDS_URL", "").rstrip("/")
    key = os.environ.get("SOCCER_FIELDS_UPLOAD_KEY", "")
    if not base or not key:
        sys.exit("Set SOCCER_FIELDS_URL and SOCCER_FIELDS_UPLOAD_KEY.")
    failed = 0
    for name in FILES:
        path = os.path.join(argv[1], name)
        if not os.path.exists(path):
            if name != "logo.png":
                print(f"missing {path}")
                failed += 1
            continue
        with open(path, "rb") as f:
            body = gzip.compress(f.read(), 6)
        req = urllib.request.Request(f"{base}/upload/{name}", data=body, method="POST", headers={
            "X-Upload-Key": key, "Content-Encoding": "gzip", "Content-Type": "application/octet-stream"})
        try:
            with urllib.request.urlopen(req, timeout=120) as r:
                print(f"uploaded {name}: {r.read().decode()}")
        except urllib.error.HTTPError as e:
            print(f"FAILED {name}: {e.code} {e.read().decode()[:200]}")
            failed += 1
        except OSError as e:
            print(f"FAILED {name}: {e}")
            failed += 1
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
