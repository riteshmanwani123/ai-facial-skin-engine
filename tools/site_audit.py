#!/usr/bin/env python3
"""
site_audit.py — static + wiring audit of a deployed Clarity site (no sign-in, nothing is created or changed).

    python3 tools/site_audit.py --base https://ai-facial-skin-engine.vercel.app
    python3 tools/site_audit.py --base http://localhost:3101 --openapi http://127.0.0.1:8110/openapi.json

For every page it fetches the HTML and then EVERY script, stylesheet, image and font the page (and its scripts) refer to, plus the
face-detection files the camera needs (MediaPipe model + WebAssembly), and checks status, content type and size. It then reads every
`/api/...` call in the shipped JavaScript and checks that the backend really has that route — a renamed or removed endpoint shows up
here instead of as a button that "does nothing" in front of the client.

Exit code 0 = clean, 1 = problems (listed at the end). Standard library only.
"""
import argparse
import json
import re
import sys
import urllib.error
import urllib.parse
import urllib.request

PAGES = ["/", "/login", "/signup", "/patient", "/doctor", "/admin"]
MUST_HAVE = {   # files a working scan cannot do without, and what they must be served as
    "/vendor/mediapipe/vision_bundle.mjs": ("javascript", 50_000),
    "/vendor/mediapipe/face_landmarker.task": ("", 1_000_000),
    "/vendor/mediapipe/wasm/vision_wasm_internal.wasm": ("wasm", 1_000_000),
    "/vendor/mediapipe/wasm/vision_wasm_internal.js": ("javascript", 10_000),
    "/vendor/mediapipe/wasm/vision_wasm_nosimd_internal.wasm": ("wasm", 1_000_000),
    "/vendor/mediapipe/wasm/vision_wasm_nosimd_internal.js": ("javascript", 10_000),
    "/images/clarity_logo.jpg": ("image", 1_000),
    "/js/clarity-net.js": ("javascript", 500),
}
ATTR = re.compile(r'(?:src|href)=["\']([^"\'#]+)["\']')
CSS_URL = re.compile(r'url\(["\']?([^)"\']+)["\']?\)')
ID_LOOKUP = re.compile(r"""getElementById\(\s*['"]([A-Za-z0-9_\-]+)['"]\s*\)""")
ID_DEFINED = re.compile(r"""\bid=\\?["']([A-Za-z0-9_\-]+)\\?["']|\.id\s*=\s*['"]([A-Za-z0-9_\-]+)['"]|\bid:\s*['"]([A-Za-z0-9_\-]+)['"]""")
API_LITERAL = re.compile(r"""['"`](/api/[A-Za-z0-9_\-/${}.:?=&]*)""")


def get(url, timeout=60):
    req = urllib.request.Request(url, headers={"User-Agent": "ClaritySiteAudit/1.0", "Accept": "*/*"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, dict(r.headers), r.read()
    except urllib.error.HTTPError as e:
        return e.code, dict(e.headers), e.read()
    except Exception as e:
        return 0, {}, str(e).encode()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default="https://ai-facial-skin-engine.vercel.app")
    ap.add_argument("--openapi", default=None, help="URL of the backend's openapi.json (to check the frontend's API calls)")
    a = ap.parse_args()
    base = a.base.rstrip("/")
    problems, seen, js_files, ok = [], {}, set(), 0
    page_html, page_js = {}, {}

    def check(path, expect_type=None, min_size=1, where=""):
        nonlocal ok
        url = urllib.parse.urljoin(base + "/", path.lstrip("/")) if not path.startswith("http") else path
        if not url.startswith(base) or url in seen:
            return seen.get(url)
        s, h, body = get(url)
        ctype = (h.get("Content-Type") or h.get("content-type") or "").lower()
        bad = s != 200 or len(body) < min_size or (expect_type and expect_type not in ctype)
        seen[url] = body if not bad else None
        if bad:
            problems.append(f"{url}  (HTTP {s}, {ctype or 'no type'}, {len(body)} bytes){'  referenced by ' + where if where else ''}")
        else:
            ok += 1
        return body if not bad else None

    print(f"Auditing {base}")
    for p in PAGES:
        body = check(p, "text/html", 2_000)
        if body is None:
            continue
        html = body.decode("utf-8", "replace")
        page_html[p] = html
        page_js[p] = sorted({r.split("?")[0] for r in ATTR.findall(html) if r.startswith("/js/") and r.split("?")[0].endswith(".js")})
        for ref in set(ATTR.findall(html)):
            if ref.startswith(("http://", "https://")) and not ref.startswith(base):
                continue                                   # third-party (Google Fonts, Font Awesome) are not ours to serve
            if ref.startswith(("mailto:", "tel:", "javascript:", "data:")):
                continue
            if ref.startswith("/api/") or ref in PAGES or ref in ("/login", "/signup", "/patient", "/doctor", "/admin", "/"):
                continue
            if "?" in ref and ref.split("?")[0] in PAGES:
                continue
            clean = ref
            exp = "javascript" if clean.split("?")[0].endswith((".js", ".mjs")) else "css" if clean.split("?")[0].endswith(".css") else None
            data = check(clean, exp, 1, where=p)
            if clean.split("?")[0].endswith(".js") and data:
                js_files.add(urllib.parse.urljoin(base + "/", clean.lstrip("/")))
            if clean.split("?")[0].endswith(".css") and data:
                for u in CSS_URL.findall(data.decode("utf-8", "replace")):
                    if not u.startswith(("data:", "http")):
                        check(urllib.parse.urljoin(clean, u), None, 1, where=clean)
    for path, (typ, size) in MUST_HAVE.items():
        check(path, typ or None, size, where="camera / shared files")

    # ---- every element a page's scripts look up by id must exist in the page (or be created by the scripts themselves)
    looked_up = 0
    for page, scripts in page_js.items():
        html_ids = set(re.findall(r'\bid="([^"]+)"', page_html[page]))
        sources = {sc: seen.get(urllib.parse.urljoin(base + "/", sc.lstrip("/")) + "") for sc in scripts}
        sources = {sc: seen.get(next((u for u in seen if u.split("?")[0].endswith(sc)), "")) for sc in scripts}
        made = set()
        for src in sources.values():
            if src:
                for m in ID_DEFINED.findall(src.decode("utf-8", "replace")):
                    made.update(x for x in m if x)
        for sc, src in sources.items():
            if not src:
                continue
            for el in sorted(set(ID_LOOKUP.findall(src.decode("utf-8", "replace")))):
                looked_up += 1
                if el not in html_ids and el not in made:
                    problems.append(f"{page}: {sc.rsplit('/', 1)[-1]} looks up element #{el}, which the page does not contain")

    print(f"  checked {looked_up} element lookups across {len(page_js)} pages")
    # ---- the frontend's API calls versus the backend's real routes
    routes = None
    openapi = a.openapi                                  # --openapi "" skips the check
    if openapi is None and "vercel.app" in base:         # ask the gateway which backend it is using
        s, _, body = get(base + "/api/health")
        try:
            openapi = "https://" + json.loads(body)["gateway"]["backend"] + "/openapi.json"
        except Exception:
            print(f"  (could not learn the backend address from {base}/api/health: HTTP {s} — API wiring check skipped)")
    if openapi:
        s, _, body = get(openapi)
        if s == 200:
            routes = list(json.loads(body)["paths"].keys())
        else:
            print(f"  (could not read {openapi}: HTTP {s} — API wiring check skipped)")
    if routes is not None:
        def to_re(route):
            return re.compile("^" + re.sub(r"\\\{[^}]+\\\}", r"[^/]+", re.escape(route)) + "$")
        patterns = [to_re(r) for r in routes]
        missing = {}
        for url in sorted(js_files):
            if "/_next/" in url or "/vendor/" in url:
                continue
            src = seen.get(url)
            if not src:
                continue
            for lit in API_LITERAL.findall(src.decode("utf-8", "replace")):
                path = re.sub(r"\$\{[^}]*\}", "X", lit.split("?")[0]).rstrip("/")
                path = re.sub(r"X[^/]*$", "X", path) if "X" in path else path
                if path in ("/api", ""):
                    continue
                if not any(p.match(path) or p.match(path + "/") for p in patterns):
                    # a literal like '/api/scans/' + id builds a longer path: accept when some route starts with it
                    if not any(r.startswith(path.rstrip("X").rstrip("/")) for r in routes):
                        missing.setdefault(path, set()).add(url.rsplit("/", 1)[-1])
        for path, files in sorted(missing.items()):
            problems.append(f"frontend calls {path} (in {', '.join(sorted(files))}) but the backend has no such route")
        print(f"  checked the frontend's API calls against {len(routes)} backend routes")

    print(f"  {ok} files fine, {len(problems)} problem(s)")
    for p in problems:
        print("  PROBLEM:", p)
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
