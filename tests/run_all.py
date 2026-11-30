#!/usr/bin/env python3
"""Runs every regression test against the API on CLARITY_TEST_API (default http://127.0.0.1:8010) and fails loudly.
The individual scripts print PASS/FAIL lines but always exit 0, so this runner is what decides success."""
import glob
import os
import subprocess
import sys

root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
env = dict(os.environ, PYTHONPATH=root)
bad = 0
for path in sorted(glob.glob(os.path.join(root, "tests", "test_*.py"))):
    name = os.path.basename(path)
    p = subprocess.run([sys.executable, path], cwd=root, env=env, capture_output=True, text=True)
    out = p.stdout + p.stderr
    lines = [l for l in out.splitlines() if "WARN" not in l]
    fails = [l for l in lines if l.startswith("FAIL ") or (l.startswith("FAILED:") and "none" not in l)]   # "FAILED: none" is a clean summary
    passes = sum(1 for l in lines if l.startswith("PASS"))
    crashed = p.returncode != 0 or "Traceback" in out
    race_ok = name != "test_booking_race.py" or "exactly one 200: True" in out
    ok = not fails and not crashed and race_ok and (passes > 0 or name == "test_booking_race.py")
    print(f"{'ok  ' if ok else 'FAIL'} {name}: {passes} passed, {len(fails)} failed" + ("  (crashed)" if crashed else ""))
    if not ok:
        bad += 1
        print("\n".join(lines[-25:]))
sys.exit(1 if bad else 0)
