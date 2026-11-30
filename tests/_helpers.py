"""Shared helpers so the tests run anywhere (CI included): no dataset, no pre-existing rows."""
import base64
import os

import httpx

BASE = os.environ.get("CLARITY_TEST_API", "http://127.0.0.1:8010")
ASSET = os.path.join(os.path.dirname(os.path.abspath(__file__)), "assets", "probe_face.jpg")
IMG = "data:image/jpeg;base64," + base64.b64encode(open(ASSET, "rb").read()).decode()
# eye regions of the synthetic image (what the browser's face mesh would send)
POLY = [[[150, 215], [240, 215], [240, 270], [150, 270]], [[245, 215], [335, 215], [335, 270], [245, 270]]]


def body(**extra):
    """A scan request shaped like the browser's: image + the exact eye polygons it covered."""
    b = {"image_base64": IMG, "client_redaction": {"front": {"polygons": POLY}}}
    b.update(extra)
    return b


def ensure_scan():
    """Any existing scan id (consultations need one to point at); creates one through the API on an empty database."""
    import database as db
    with db.connect() as c:
        r = c.execute("select id from scans limit 1").fetchone()
    if r:
        return r["id"]
    cl = httpx.Client(timeout=180)
    assert cl.post(BASE + "/api/auth/login", json={"email": "admin@clarity.local", "password": "Admin12345"}).status_code == 200
    resp = cl.post(BASE + "/api/analyze", json=body())
    assert resp.status_code == 200, resp.text
    return resp.json()["scan_id"]
