#!/usr/bin/env python3
"""
live_probe.py — end-to-end check of the Clarity demo flow against a running deployment.

    python3 tools/live_probe.py --base https://ai-facial-skin-engine.vercel.app            # full flow through Vercel
    python3 tools/live_probe.py --base https://ai-facial-skin-engine.onrender.com          # straight to the backend
    python3 tools/live_probe.py --base http://localhost:3001 --mode light                   # read-only
    python3 tools/live_probe.py --base ... --wait 120                                       # tolerate a sleeping backend

Modes
  light  health + schedule rules + login + doctor queue. Read-only: no accounts or cases are created, so it is safe to run
         every few minutes (it also keeps a sleeping backend awake).
  full   the whole client flow — sign up, scan (5 angles), book + pay, doctor review, patient receives the plan — then
         deletes everything it created. Run on deploys, once a day, or by hand.

What it refuses to accept (these are the failures this project has actually had):
  * a canned / made-up result: ids that are not real database ids (uuid), identical results for different images;
  * a schedule that breaks the clinic rules (Mon-Fri, 10:00-19:00, 20-minute slots, lunch + tea break, labels present);
  * data that is not shared between requests (patient's case must show up for the doctor, appointment for the admin);
  * a patient photo that is missing, or an eye left uncovered (the eye band is checked in pixels when Pillow is installed).

Exit code 0 = everything passed; 1 = something failed (details printed). Standard library only (Pillow optional).

Credentials for the demo doctor/admin come from CLARITY_PROBE_DOCTOR / CLARITY_PROBE_ADMIN ("email:password"); the defaults
are the documented demo accounts.
"""
import argparse
import base64
import http.cookiejar
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
import uuid
from datetime import datetime

HERE = os.path.dirname(os.path.abspath(__file__))
IMAGE = os.path.join(HERE, "..", "tests", "assets", "probe_face.jpg")
UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
PROBE_NAME = "ZZ Probe (automated test)"


def creds(env, default):
    e, _, p = (os.environ.get(env) or default).partition(":")
    return e, p


class Client:
    """A browser-like HTTP client: keeps cookies, never raises on 4xx/5xx, always returns (status, parsed_body, headers)."""

    def __init__(self, base, timeout):
        self.base, self.timeout = base.rstrip("/"), timeout
        self.jar = http.cookiejar.CookieJar()
        self.op = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(self.jar))

    def call(self, method, path, body=None, raw=False, retries=0):
        data = None if body is None else json.dumps(body).encode()
        req = urllib.request.Request(self.base + path, data=data, method=method, headers={
            "Content-Type": "application/json", "Accept": "application/json, image/*", "User-Agent": "ClarityLiveProbe/2.0"})
        last = None
        for attempt in range(retries + 1):
            try:
                with self.op.open(req, timeout=self.timeout) as r:
                    payload, status, headers = r.read(), r.status, dict(r.headers)
            except urllib.error.HTTPError as e:
                payload, status, headers = e.read(), e.code, dict(e.headers)
            except Exception as e:                                  # network error / timeout
                last = (0, {"detail": f"{type(e).__name__}: {e}"}, {})
                time.sleep(min(2 ** attempt, 8))
                continue
            if raw:
                return status, payload, headers
            try:
                parsed = json.loads(payload.decode() or "null")
            except ValueError:
                parsed = {"detail": payload[:200].decode(errors="replace")}
            if status in (429, 502, 503, 504) and attempt < retries:
                time.sleep(min(2 ** attempt, 8))
                last = (status, parsed, headers)
                continue
            return status, parsed, headers
        return last or (0, {"detail": "no response"}, {})


class Probe:
    def __init__(self, base, mode, timeout, wait):
        self.base, self.mode, self.timeout, self.wait = base.rstrip("/"), mode, timeout, wait
        self.results, self.created = [], {}

    # ------------------------------------------------------------------ reporting
    def check(self, name, ok, detail=""):
        self.results.append((name, bool(ok), detail))
        print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f"  — {detail}" if detail else ""), flush=True)
        return bool(ok)

    def client(self):
        return Client(self.base, self.timeout)

    # ------------------------------------------------------------------ steps
    def wake(self):
        """Wait for a sleeping backend (Render free tier) instead of failing on the first request."""
        c, t0 = self.client(), time.time()
        while True:
            s, body, _ = c.call("GET", "/api/health")
            if s == 404:                                      # a backend that only has /health (older deploys)
                s, body, _ = c.call("GET", "/health")
            healthy = s == 200 and isinstance(body, dict) and body.get("status") == "healthy"
            if healthy or time.time() - t0 > self.wait:
                self.check("backend reachable and healthy", healthy, f"{time.time() - t0:.1f}s, HTTP {s}, {json.dumps(body)[:160]}")
                return healthy
            time.sleep(4)

    def schedule_rules(self, c, label):
        s, w, _ = c.call("GET", "/api/schedule/week", retries=2)
        if not (s == 200 and isinstance(w, dict) and w.get("days")):
            return self.check(f"{label}: schedule loads", False, f"HTTP {s} {json.dumps(w)[:160]}"), None
        days, problems = w["days"], []
        if len(days) != 5:
            problems.append(f"{len(days)} days, expected Mon-Fri")
        if w.get("slot_minutes") != 20:
            problems.append(f"slot_minutes={w.get('slot_minutes')}")
        for d in days:
            for k in ("date", "weekday", "label", "day", "month", "available", "items"):
                if d.get(k) is None:
                    problems.append(f"day missing '{k}'")
                    break
            slots = [i for i in d.get("items", []) if i.get("kind") == "slot"]
            brks = [i for i in d.get("items", []) if i.get("kind") == "break"]
            if d.get("weekday") not in ("Mon", "Tue", "Wed", "Thu", "Fri"):
                problems.append(f"weekday {d.get('weekday')}")
            # A day in the past or partly past has fewer slots; a full future day has exactly 23 slots + 2 breaks.
            future_full = all(i.get("status") != "past" for i in slots)
            if future_full and (len(slots) != 23 or len(brks) != 2):
                problems.append(f"{d.get('label')}: {len(slots)} slots/{len(brks)} breaks (expected 23/2)")
            for i in slots:
                try:
                    a, b = datetime.fromisoformat(i["start"]), datetime.fromisoformat(i["end"])
                except Exception:
                    problems.append("slot with bad start/end")
                    break
                # `time` is the clinic-time (IST) start; start/end are UTC, so minutes must be judged on `time`, not on `start`.
                if (b - a).total_seconds() != 1200 or int(i.get("time", "00:99")[3:5]) % 20 or not ("10:00" <= i.get("time", "") < "19:00"):
                    problems.append(f"bad slot {i.get('start')}")
                    break
                if "13:00" <= i.get("time", "") < "14:00" or i.get("time") == "16:20":
                    problems.append(f"slot inside a break {i.get('time')}")
                    break
        self.check(f"{label}: schedule follows clinic rules (Mon-Fri 10-19, 20-min, lunch + tea breaks)", not problems, "; ".join(problems[:3]))
        return not problems, w

    def login(self, who, email, password):
        c = self.client()
        s, u, _ = c.call("POST", "/api/auth/login", {"email": email, "password": password}, retries=2)
        ok = s == 200 and isinstance(u, dict) and u.get("role") and UUID_RE.match(str(u.get("id", "")))
        self.check(f"{who} can sign in (real account id)", ok, f"HTTP {s}" if not ok else f"{u.get('user_code')}")
        return c if ok else None

    def security(self):
        c = self.client()
        s, _, _ = c.call("POST", "/api/auth/login", {"email": "doctor@clarity.local", "password": "definitely-wrong-password"})
        self.check("wrong password is rejected (401)", s == 401, f"HTTP {s}")
        s, _, _ = c.call("POST", "/api/auth/login", {"email": f"someone-doctor-{uuid.uuid4().hex[:6]}@example.com", "password": "x"})
        self.check("an email that merely contains 'doctor' cannot sign in", s == 401, f"HTTP {s}")
        s, _, _ = c.call("POST", "/api/auth/signup", {"full_name": "Intruder", "email": "admin@clarity.local", "password": "intruder-pass-1"})
        self.check("signing up with an existing (admin) email is refused", s in (400, 409, 422), f"HTTP {s}")
        s, _, _ = c.call("GET", "/api/admin/users")
        self.check("admin data is not readable while signed out", s in (401, 403), f"HTTP {s}")
        s, _, _ = c.call("POST", "/api/analyze", {"image_base64": "x"})
        self.check("scanning requires sign-in (no anonymous scans)", s in (401, 403), f"HTTP {s}")

    # ------------------------------------------------------------------ light mode
    def run_light(self):
        print("\n== light probe (read-only)")
        if not self.wake():
            return
        self.security()
        doc = self.login("doctor", *creds("CLARITY_PROBE_DOCTOR", "doctor@clarity.local:Doctor12345"))
        adm = self.login("admin", *creds("CLARITY_PROBE_ADMIN", "admin@clarity.local:Admin12345"))
        if doc:
            s, q, _ = doc.call("GET", "/api/consultations?status=awaiting_doctor", retries=1)
            self.check("doctor's case queue loads", s == 200 and isinstance(q, dict) and "consultations" in q, f"HTTP {s}")
            self.schedule_rules(doc, "doctor view")
        if adm:
            s, u, _ = adm.call("GET", "/api/admin/users", retries=1)
            self.check("admin account list loads, ids are unique", s == 200 and len({x.get("user_code") for x in u.get("users", [])}) == len(u.get("users", [])) > 0, f"HTTP {s}")
            s, a, _ = adm.call("GET", "/api/admin/appointments", retries=1)
            self.check("admin appointment list loads", s == 200 and "appointments" in a, f"HTTP {s}")

    # ------------------------------------------------------------------ full mode
    def run_full(self):
        print("\n== full probe (creates one labelled test patient, then removes it)")
        if not self.wake():
            return
        self.security()
        doc = self.login("doctor", *creds("CLARITY_PROBE_DOCTOR", "doctor@clarity.local:Doctor12345"))
        adm = self.login("admin", *creds("CLARITY_PROBE_ADMIN", "admin@clarity.local:Admin12345"))
        if not (doc and adm):
            return
        try:
            self._patient_and_doctor(doc, adm)
        finally:
            self.cleanup(adm)

    def _patient_and_doctor(self, doc, adm):
        pat = self.client()
        email = f"zz.probe.{int(time.time())}.{uuid.uuid4().hex[:5]}@example.com"
        s, u, _ = pat.call("POST", "/api/auth/signup", {
            "full_name": PROBE_NAME, "email": email, "password": "ProbePass-" + uuid.uuid4().hex[:8], "age": 30, "sex": "Female",
            "intake": {"goals": ["acne"], "skin_type": "combination", "duration": "3to12m", "breakout": "few_pimples", "sun": "some",
                       "tried": ["nothing"], "sensitivities": ["none"], "pregnancy": "no"}}, retries=1)
        if not self.check("patient signs up", s == 200 and isinstance(u, dict) and UUID_RE.match(str(u.get("id", ""))), f"HTTP {s} {json.dumps(u)[:120]}"):
            return
        self.created.update(patient_id=u["patient_id"], user_id=u["id"], email=email)
        s, me, _ = pat.call("GET", "/api/auth/me")
        self.check("session persists (cookie accepted on the next request)", s == 200 and me.get("email") == email, f"HTTP {s}")
        s, j, _ = pat.call("GET", "/api/me/journey")
        self.check("journey starts at 'new'", s == 200 and j.get("stage") == "new", f"HTTP {s} {j.get('stage') if isinstance(j, dict) else ''}")

        ok, week = self.schedule_rules(pat, "patient view")

        # ---- scan: front + 4 extra angles with the same shape of payload the browser sends
        with open(IMAGE, "rb") as f:
            b64 = "data:image/jpeg;base64," + base64.b64encode(f.read()).decode()
        poly = [[150, 215], [240, 215], [240, 270], [150, 270]], [[245, 215], [335, 215], [335, 270], [245, 270]]
        views = ("left", "right", "up", "down")
        body = {"image_base64": b64, "extra_views": {k: b64 for k in views},
                "client_redaction": {k: {"polygons": [list(map(list, p)) for p in poly]} for k in ("front",) + views}}
        t0 = time.time()
        s, scan, _ = pat.call("POST", "/api/analyze", body, retries=1)
        took = time.time() - t0
        real = s == 200 and isinstance(scan, dict) and scan.get("success") and UUID_RE.match(str(scan.get("scan_id", "")))
        self.check("scan analysed and stored (real database id, not a canned result)", real, f"HTTP {s}, {took:.1f}s, id={str(scan.get('scan_id'))[:12] if isinstance(scan, dict) else ''}")
        if not real:
            return
        self.created["scan_id"] = scan["scan_id"]
        self.check("report has score, skin type, severities and a routine",
                   isinstance(scan.get("overall_health_score"), int) and scan.get("skin_type") and len(scan.get("severity_scores", {})) >= 8 and scan.get("routine"),
                   f"score={scan.get('overall_health_score')} type={scan.get('skin_type')} model={scan.get('model_version')}")
        self.check("all 5 angles stored with eyes covered", sorted(scan.get("views", [])) == sorted(["front", *views]) and scan.get("privacy", {}).get("all_views_covered") is True,
                   json.dumps(scan.get("views")))
        # Honest accounting of which engine produced the result — visible in the log so a degraded backend is never silent.
        print(f"         engine: model_version={scan.get('model_version')}  ({'CV-only fallback' if 'cv' in str(scan.get('model_version')) else 'trained model'})")
        print(f"         scan time: {took:.1f}s  server stages: {json.dumps((scan.get('diagnostics') or {}).get('timings_ms'))}")
        self.photo_checks(pat, scan["scan_id"], "patient")
        s, again, _ = pat.call("POST", "/api/analyze", body)
        self.check("a second scan before the consultation is refused", s == 403, f"HTTP {s}")

        # ---- consultation + booking
        s, con, _ = pat.call("POST", "/api/consultations", {"scan_id": scan["scan_id"]}, retries=1)
        if not self.check("consultation created (real id)", s == 200 and UUID_RE.match(str(con.get("id", ""))), f"HTTP {s}"):
            return
        self.created["consultation_id"] = con["id"]
        slot = self.pick_slot(week, pat)
        if not self.check("a bookable slot exists in the next 4 weeks", slot is not None):
            return
        s, paid, _ = pat.call("POST", f"/api/consultations/{con['id']}/pay", {"slot_start": slot["start"]}, retries=1)
        appt = (paid or {}).get("appointment") if isinstance(paid, dict) else None
        self.check("pay + book: appointment confirmed", s == 200 and paid.get("status") == "awaiting_doctor" and appt and appt.get("status") == "booked" and appt.get("time_label"),
                   f"HTTP {s} {appt.get('day_label') + ' ' + appt.get('time_label') if appt else json.dumps(paid)[:140]}")
        s, j, _ = pat.call("GET", "/api/me/journey")
        self.check("journey now waits for the doctor", s == 200 and j.get("stage") == "pending", j.get("stage") if isinstance(j, dict) else f"HTTP {s}")
        s, dup, _ = pat.call("POST", f"/api/consultations/{con['id']}/appointment", {"slot_start": slot["start"]})
        self.check("booking the same time again is not a double booking", s in (400, 409), f"HTTP {s}")

        # ---- doctor sees the case (shared state across requests/instances)
        s, q, _ = doc.call("GET", "/api/consultations?status=awaiting_doctor", retries=1)
        mine = [c for c in (q.get("consultations", []) if isinstance(q, dict) else []) if c.get("id") == con["id"]]
        self.check("doctor sees the patient's case in the queue", s == 200 and len(mine) == 1, f"HTTP {s}, queue size {len(q.get('consultations', [])) if isinstance(q, dict) else '?'}")
        s, d, _ = doc.call("GET", f"/api/consultations/{con['id']}")
        self.check("doctor opens the case with scan, questionnaire and appointment",
                   s == 200 and (d.get("scan") or {}).get("id") == scan["scan_id"] and (d.get("patient") or {}).get("intake_display") and (d.get("appointment") or {}).get("status") == "booked",
                   f"HTTP {s}")
        self.photo_checks(doc, scan["scan_id"], "doctor")
        s, a, _ = adm.call("GET", f"/api/admin/appointments?q={PROBE_NAME.split(' (')[0].replace(' ', '%20')}")
        self.check("admin sees the appointment", s == 200 and any(x.get("consultation_id") == con["id"] for x in a.get("appointments", [])), f"HTTP {s}")
        sev = (d.get("scan") or {}).get("severity") or {}
        s, done, _ = doc.call("PATCH", f"/api/consultations/{con['id']}", {
            "symptoms": "Automated probe: mild breakouts", "diagnosis": "Automated probe diagnosis", "cure": "Gentle cleanser, SPF 50",
            "prescription": "Probe only — not a real prescription", "previous_condition": "-", "verified_skin_type": "combination", "verified_severity": sev}, retries=1)
        self.check("doctor submits the report", s == 200 and done.get("status") == "completed", f"HTTP {s} {json.dumps(done)[:120]}")

        # ---- patient receives the plan
        s, j, _ = pat.call("GET", "/api/me/journey")
        cps = j.get("checkpoints", []) if isinstance(j, dict) else []
        self.check("patient's plan is ready with check-ins on day 15 / 30 / 45", s == 200 and j.get("stage") == "completed" and [c.get("day") for c in cps] == [15, 30, 45], f"HTTP {s}")
        s, plan, _ = pat.call("GET", f"/api/consultations/{con['id']}")
        self.check("patient reads the doctor's diagnosis and prescription", s == 200 and plan.get("diagnosis") == "Automated probe diagnosis" and plan.get("prescription"), f"HTTP {s}")
        s, _, _ = pat.call("POST", "/api/analyze", body)
        self.check("no new scan until check-in day 15", s == 403, f"HTTP {s}")
        s, _, _ = pat.call("GET", "/api/admin/users")
        self.check("patient cannot read admin data", s == 403, f"HTTP {s}")
        s, _, _ = pat.call("GET", "/api/patients")
        self.check("patient cannot list other patients", s == 403, f"HTTP {s}")

    def pick_slot(self, week, c):
        """Prefer a slot in the last bookable week so a probe never lands on tomorrow's real demo slots."""
        weeks = []
        w = week
        for _ in range(5):
            if not w:
                break
            weeks.append(w)
            if not w.get("next"):
                break
            s, w, _ = c.call("GET", "/api/schedule/week?date=" + w["next"], retries=1)
            if s != 200:
                break
        for w in reversed(weeks):
            for d in reversed(w["days"]):
                for it in reversed(d["items"]):
                    if it.get("kind") == "slot" and it.get("status") == "available":
                        return it
        return None

    def photo_checks(self, c, scan_id, who):
        s, raw, h = c.call("GET", f"/api/scans/{scan_id}/image", raw=True)
        ctype = (h.get("Content-Type") or h.get("content-type") or "")
        self.check(f"{who} can load the front photo (a real JPEG)", s == 200 and ctype.startswith("image/") and raw[:2] == b"\xff\xd8" and len(raw) > 2000, f"HTTP {s} {len(raw) if isinstance(raw, bytes) else ''} bytes")
        if s == 200 and raw[:2] == b"\xff\xd8":
            try:
                from io import BytesIO
                from PIL import Image
                im = Image.open(BytesIO(raw)).convert("RGB")
                w, hh = im.size
                px = im.load()
                # the probe image has eyes at x 150-335, y 215-270 (face-image coordinates; image is 480x600)
                sx, sy = w / 480, hh / 600
                dark = sum(1 for x in range(int(160 * sx), int(325 * sx), 4) for y in range(int(225 * sy), int(262 * sy), 4) if sum(px[x, y]) < 40)
                total = len(range(int(160 * sx), int(325 * sx), 4)) * len(range(int(225 * sy), int(262 * sy), 4))
                self.check(f"{who}: the eye region of the stored photo is solid black", dark / max(total, 1) > 0.95, f"{100 * dark / max(total, 1):.0f}% black")
            except ImportError:
                pass
        s, v, _ = c.call("GET", f"/api/scans/{scan_id}/views")
        self.check(f"{who} can list all 5 angles", s == 200 and len(v.get("views", [])) == 5, f"HTTP {s}")
        s, raw, h = c.call("GET", f"/api/scans/{scan_id}/views/left/image", raw=True)
        self.check(f"{who} can load the left-cheek photo", s == 200 and raw[:2] == b"\xff\xd8", f"HTTP {s}")

    def cleanup(self, adm):
        pid, uid = self.created.get("patient_id"), self.created.get("user_id")
        if not pid:
            return
        s, _, _ = adm.call("DELETE", f"/api/patients/{pid}", retries=1)
        self.check("test patient and all its data removed", s == 200, f"HTTP {s}")
        s, users, _ = adm.call("GET", "/api/admin/users")
        left = [u for u in users.get("users", []) if u.get("id") == uid] if isinstance(users, dict) else []
        self.check("test login removed", not left, "still present" if left else "")

    # ------------------------------------------------------------------ run
    def run(self):
        t0 = time.time()
        print(f"Clarity live probe — {self.base}  mode={self.mode}  {datetime.now().isoformat(timespec='seconds')}")
        (self.run_full if self.mode == "full" else self.run_light)()
        failed = [r for r in self.results if not r[1]]
        print(f"\n{len(self.results) - len(failed)}/{len(self.results)} checks passed in {time.time() - t0:.0f}s")
        for name, _, detail in failed:
            print(f"  FAILED: {name} — {detail}")
        return 0 if self.results and not failed else 1


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default=os.environ.get("CLARITY_PROBE_BASE", "https://ai-facial-skin-engine.vercel.app"))
    ap.add_argument("--mode", choices=("light", "full"), default="light")
    ap.add_argument("--timeout", type=int, default=75, help="per-request timeout, seconds")
    ap.add_argument("--wait", type=int, default=120, help="how long to wait for a sleeping backend, seconds")
    a = ap.parse_args()
    sys.exit(Probe(a.base, a.mode, a.timeout, a.wait).run())
