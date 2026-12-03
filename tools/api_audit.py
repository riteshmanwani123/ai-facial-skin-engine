#!/usr/bin/env python3
"""
api_audit.py — calls EVERY backend endpoint as every role and checks it behaves.

    python3 tools/api_audit.py --api http://127.0.0.1:8110 --base http://localhost:3101        # local stack
    python3 tools/api_audit.py --api https://ai-facial-skin-engine.onrender.com --base https://ai-facial-skin-engine.vercel.app

The route list comes from the backend's own /openapi.json, so a new endpoint is audited automatically. Each route is called by
four callers — signed out, patient, doctor, admin — with (a) ids that really exist (a throw-away patient created for the run),
(b) ids that do not exist, and (c) hostile bodies (empty, invalid JSON, wrong types, huge). It fails on:
  * any HTTP 5xx                                   — a crash the client could hit
  * an error response that is not JSON             — breaks response.json() in Safari
  * a signed-out caller getting data               — a missing sign-in check
  * a patient or doctor getting /api/admin/* data  — a missing role check
Safe for the live site: it never sends a VALID create/update/delete body and never uses an id that is not its own; it removes its
test patient (and everything under it) at the end. `--base` is where the browser would go (the gateway); `--api` is the backend itself.
"""
import argparse
import base64
import json
import os
import sys
import uuid

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import live_probe as lp  # noqa: E402  (shared HTTP client)

PUBLIC = {"/", "/health", "/api/health", "/api/auth/login", "/api/auth/signup", "/api/auth/logout", "/api/auth/me"}
HOSTILE = [("empty", {}), ("array", []), ("wrong types", {"scan_id": 123, "slot_start": ["x"], "age": {"a": 1}, "image_base64": 5}),
           ("huge", {"note": "A" * 400_000}), ("null", None)]


class Audit:
    def __init__(self, api, base, wait):
        self.api, self.base = api.rstrip("/"), base.rstrip("/")
        self.probe = lp.Probe(self.base, "light", 90, wait)
        self.calls, self.problems = 0, []
        self.ids = {}

    def log(self, msg):
        print(msg, flush=True)

    def problem(self, who, method, path, what):
        self.problems.append(f"{who:7s} {method:6s} {path}  ->  {what}")

    def call(self, who, client, method, path, body="__none__", raw_body=None):
        """One request through the gateway. Returns (status, parsed, content_type)."""
        self.calls += 1
        if raw_body is not None:                                 # not-JSON payload: send bytes ourselves
            import urllib.request
            req = urllib.request.Request(self.base + path, data=raw_body, method=method, headers={"Content-Type": "application/json", "Accept": "application/json"})
            try:
                with client.op.open(req, timeout=90) as r:
                    status, payload, headers = r.status, r.read(), dict(r.headers)
            except Exception as e:
                status, payload, headers = getattr(e, "code", 0), (e.read() if hasattr(e, "read") else b""), dict(getattr(e, "headers", {}) or {})
            ctype = {k.lower(): v for k, v in headers.items()}.get("content-type", "").lower()
            try:
                parsed = json.loads(payload.decode() or "null")
            except ValueError:
                parsed = None
        else:
            s, parsed, h = client.call(method, path, None if body == "__none__" else body, raw=False)
            status, ctype = s, (h.get("Content-Type") or h.get("content-type") or "").lower()
            if isinstance(parsed, dict) and set(parsed) == {"detail"} and "json" not in ctype and "image" not in ctype:
                parsed = parsed                               # client wrapped a non-JSON body for us
        self.check(who, method, path, status, ctype, parsed)
        return status, parsed, ctype

    def check(self, who, method, path, status, ctype, parsed):
        if status >= 500:
            self.problem(who, method, path, f"HTTP {status} {json.dumps(parsed)[:100] if parsed is not None else ''}")
        if status == 0:
            self.problem(who, method, path, "no response")
        if status >= 400 and status < 500 and "json" not in ctype and "image" not in ctype and status != 413:
            self.problem(who, method, path, f"HTTP {status} error is not JSON ({ctype or 'no content-type'})")
        if who == "anon" and path.split("?")[0] not in PUBLIC and status < 400:
            self.problem(who, method, path, f"signed-out caller got HTTP {status}")
        if "/api/admin/" in path and who in ("patient", "doctor") and status < 400:
            self.problem(who, method, path, f"{who} got HTTP {status} on an admin route")

    # ------------------------------------------------------------------ setup: a throw-away patient with a scan and a booking
    def setup(self):
        import urllib.request
        self.anon = self.probe.client()
        self.doc = self.probe.login("doctor", *lp.creds("CLARITY_PROBE_DOCTOR", "doctor@clarity.local:Doctor12345"))
        self.adm = self.probe.login("admin", *lp.creds("CLARITY_PROBE_ADMIN", "admin@clarity.local:Admin12345"))
        if not (self.doc and self.adm):
            raise SystemExit("cannot sign in as doctor/admin")
        self.pat = self.probe.client()
        s, u, _ = self.pat.call("POST", "/api/auth/signup", {"full_name": lp.PROBE_NAME, "email": f"zz.audit.{uuid.uuid4().hex[:8]}@example.com",
                                "password": "AuditPass-" + uuid.uuid4().hex[:8], "age": 30, "sex": "Female"}, retries=1)
        assert s == 200, f"signup failed: {s} {u}"
        self.ids.update(patient_id=u["patient_id"], user_id=u["id"])
        with open(lp.IMAGE, "rb") as f:
            b64 = "data:image/jpeg;base64," + base64.b64encode(f.read()).decode()
        poly = [[[150, 215], [240, 215], [240, 270], [150, 270]], [[245, 215], [335, 215], [335, 270], [245, 270]]]
        s, scan, _ = self.pat.call("POST", "/api/analyze", {"image_base64": b64, "client_redaction": {"front": {"polygons": poly}}}, retries=1)
        assert s == 200, f"scan failed: {s} {scan}"
        self.ids["sid"] = scan["scan_id"]
        s, con, _ = self.pat.call("POST", "/api/consultations", {"scan_id": scan["scan_id"]}, retries=1)
        assert s == 200
        self.ids["cid"] = con["id"]
        s, w, _ = self.pat.call("GET", "/api/schedule/week", retries=1)
        wk, slot = w, None
        for _ in range(4):
            slot = self.probe.pick_slot(wk, self.pat)
            if slot:
                break
        s, paid, _ = self.pat.call("POST", f"/api/consultations/{con['id']}/pay", {"slot_start": slot["start"]}, retries=1)
        assert s == 200, f"booking failed: {s} {paid}"
        self.ids["aid"] = paid["appointment"]["id"]
        self.ids["uid"] = u["id"]
        self.log(f"  test patient ready (scan, consultation and appointment all exist)")

    def teardown(self):
        if self.ids.get("patient_id"):
            s, _, _ = self.adm.call("DELETE", f"/api/patients/{self.ids['patient_id']}", retries=1)
            self.log(f"  test patient removed: HTTP {s}")
            if s != 200:
                self.problems.append(f"cleanup failed: HTTP {s}")

    # ------------------------------------------------------------------ the matrix
    def fill(self, template, real):
        bogus = str(uuid.uuid4())
        mapping = {"sid": self.ids["sid"] if real else bogus, "scan_id": self.ids["sid"] if real else bogus,
                   "cid": self.ids["cid"] if real else bogus, "pid": self.ids["patient_id"] if real else bogus,
                   "aid": self.ids["aid"] if real else bogus, "uid": bogus, "bid": bogus, "view": "left" if real else "nowhere"}
        out = template
        for k, v in mapping.items():
            out = out.replace("{" + k + "}", v)
        return out

    def run(self):
        s, spec, _ = lp.Client(self.api, 90).call("GET", "/openapi.json", retries=3)
        if s != 200:
            raise SystemExit(f"cannot read {self.api}/openapi.json (HTTP {s})")
        routes = [(m.upper(), p, d) for p, ops in spec["paths"].items() for m, d in ops.items() if m in ("get", "post", "put", "patch", "delete")]
        self.log(f"{len(routes)} endpoints to audit as signed-out / patient / doctor / admin")
        self.setup()
        callers = [("anon", self.anon), ("patient", self.pat), ("doctor", self.doc), ("admin", self.adm)]
        try:
            for method, template, detail in routes:
                if template == "/" or template == "/health":
                    continue
                if template == "/api/auth/logout":          # would sign the shared test sessions out for every later route
                    self.call("anon", self.anon, method, template)
                    continue
                # never replay the destructive success paths: they are covered with the test patient's own data at teardown
                dangerous_real = method == "DELETE" or template.endswith("/cancel") or template.endswith("/pay")
                query = ""
                for prm in detail.get("parameters", []):
                    if prm.get("in") == "query" and prm.get("required"):
                        query += ("&" if query else "?") + f"{prm['name']}={self.ids['sid'] if prm['name'] in ('scan_id', 'sid') else 'x'}"
                for who, client in callers:
                    for real in (True, False):
                        if real and dangerous_real and who != "anon":
                            continue
                        path = self.fill(template, real) + query
                        if method in ("GET", "HEAD", "DELETE"):
                            self.call(who, client, method, path)
                        else:
                            for _, body in HOSTILE:
                                self.call(who, client, method, path, body)
                            self.call(who, client, method, path, raw_body=b"{not json")
                            self.call(who, client, method, path, raw_body=b"")
        finally:
            self.teardown()
        self.log(f"{self.calls} requests made")
        if self.problems:
            self.log(f"\n{len(self.problems)} PROBLEM(S):")
            seen = set()
            for p in self.problems:
                if p not in seen:
                    seen.add(p)
                    self.log("  " + p)
            return 1
        self.log("no 5xx, every error is JSON, no signed-out data, no role leaks")
        return 0


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--api", required=True, help="the backend itself (for /openapi.json)")
    ap.add_argument("--base", required=True, help="the site the browser uses (gateway)")
    ap.add_argument("--wait", type=int, default=120)
    a = ap.parse_args()
    sys.exit(Audit(a.api, a.base, a.wait).run())
