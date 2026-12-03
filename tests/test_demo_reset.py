"""The admin's 'reset demo patient' must work on the pre-made demo patient and be impossible on anyone else."""
import httpx, os, uuid
from tests._helpers import body as BODY
B = os.environ.get("CLARITY_TEST_API", "http://127.0.0.1:8010")
fails = []
def ok(c, m):
    print(("PASS " if c else "FAIL ") + m)
    if not c: fails.append(m)
def login(e, p):
    c = httpx.Client(timeout=120); r = c.post(B + "/api/auth/login", json={"email": e, "password": p}); assert r.status_code == 200, (e, r.text); return c

adm = login("admin@clarity.local", "Admin12345"); doc = login("doctor@clarity.local", "Doctor12345")
demo = login("amantadikademo@gmail.com", "12345678")
pid = adm.get(B + "/api/admin/demo-patients").json()["demo_patients"][0]["patient_id"]
ok(adm.post(B + f"/api/admin/patients/{pid}/reset-journey").status_code == 200, "reset works on a fresh demo patient")
ok(demo.get(B + "/api/me/journey").json()["stage"] == "new", "demo patient starts fresh")
r = demo.post(B + "/api/analyze", json=BODY()); ok(r.status_code == 200, f"demo patient scans -> {r.status_code}")
ok(demo.post(B + "/api/analyze", json=BODY()).status_code == 403, "a second scan is refused (one scan per cycle)")
ok(adm.get(B + "/api/admin/demo-patients").json()["demo_patients"][0]["stage"] == "report", "admin sees the demo patient mid-journey")
r = adm.post(B + f"/api/admin/patients/{pid}/reset-journey"); ok(r.status_code == 200 and r.json()["scans_removed"] == 1, f"reset removes the scan -> {r.status_code} {r.text[:80]}")
ok(demo.get(B + "/api/me/journey").json()["stage"] == "new", "after the reset the demo patient can scan again")
ok(demo.post(B + "/api/analyze", json=BODY()).status_code == 200, "scan works again")
adm.post(B + f"/api/admin/patients/{pid}/reset-journey")

# a real (non-demo) patient is protected
real = httpx.Client(timeout=120); u = real.post(B + "/api/auth/signup", json={"full_name": "ZZ Reset Guard", "email": f"zz.guard.{uuid.uuid4().hex[:6]}@example.com", "password": "TestPass123!"}).json()
real.post(B + "/api/analyze", json=BODY())
r = adm.post(B + f"/api/admin/patients/{u['patient_id']}/reset-journey"); ok(r.status_code == 403, f"a real patient cannot be reset -> {r.status_code}")
ok(real.get(B + "/api/me/journey").json()["stage"] == "report", "and their scan is still there")
ok(demo.post(B + f"/api/admin/patients/{pid}/reset-journey").status_code == 403, "a patient cannot reset anything")
ok(doc.post(B + f"/api/admin/patients/{pid}/reset-journey").status_code == 403, "a doctor cannot reset anything")
ok(httpx.post(B + f"/api/admin/patients/{pid}/reset-journey").status_code == 401, "signed out cannot reset anything")
ok(adm.post(B + f"/api/admin/patients/{uuid.uuid4()}/reset-journey").status_code == 404, "unknown patient -> 404")
adm.delete(B + f"/api/patients/{u['patient_id']}")
print("\nFAILED:", fails or "none")
