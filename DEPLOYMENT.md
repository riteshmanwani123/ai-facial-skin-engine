# Deployment, pipeline & runbook

```
Browser ──► Vercel (Next.js: pages + /api gateway) ──► Railway (FastAPI) ──► Railway PostgreSQL
              ai-facial-skin-engine.vercel.app          ai-facial-skin-engine-production.up.railway.app
```

**One source of truth:** the FastAPI backend and its PostgreSQL database. The gateway in
`frontend/app/api/[...path]/route.ts` is a plain proxy. It never answers from its own memory and never invents data.
(An earlier version did — it returned canned "AI results", accepted any password for an email containing "doctor"/"admin", and
kept cases in per-instance memory, so what a patient saw and what the doctor saw could differ. That is gone.)

## Current hosting (since 2026-12-30): Railway
The sections below that mention Render describe the previous host.

* Project `adventurous-bravery`: service `ai-facial-skin-engine` (builds the Dockerfile from `main`) and `Postgres`.
  The `calm-stillness` project in the same workspace is a different application; leave it alone.
* Service variables: `DATABASE_URL=${{Postgres.DATABASE_URL}}`, `PORT=8010`, `CLARITY_TEMPORARY_DB=0`,
  `CLARITY_MODEL_MIN_FREE_MB=100000` (keeps the lighter engine; lower it and use a bigger plan to run the trained model).
* Healthcheck path `/health`. No sleeping, so the keep-awake job is not needed.
* Vercel's gateway defaults to the Railway address; `CLARITY_API_BASE` overrides it.
* A trial workspace has a one-time $5 credit for 30 days, shared by every project in it. Upgrade to Hobby before it runs out,
  or everything in the workspace stops.

## What the gateway does for you
- **Sleeping backend** (free Render spins down after ~15 min): it polls `/health` and waits up to ~30 s per attempt, and the browser
  layer (`public/js/clarity-net.js`) keeps retrying for up to ~100 s while showing *"Waking up the clinic server…"*.
- **Never repeats a write by accident:** reads are retried freely; a write is retried only when it provably never reached the app
  (connection refused, or an error page from Render's edge). Otherwise the browser is told to *check*, and the patient page asks the
  server where the patient is (`/api/me/journey`) instead of guessing.
- **Always JSON errors**, so Safari never shows *"The string did not match the expected pattern"*.
- `GET /api/health` is real: 200 only if the backend answers and its database is connected; otherwise 503.

## Settings you must have
**Vercel** (Project → Settings → Environment Variables)
| Name | Value |
|---|---|
| `CLARITY_API_BASE` | `https://ai-facial-skin-engine.onrender.com` (no trailing slash) |
| `NEXT_PUBLIC_DEMO_BUTTONS` | optional. `0` removes the one-click demo sign-in buttons from `/login` (redeploy after changing) |
| *Automatically expose System Environment Variables* | **on** — lets the pipeline see which commit is live |

**Render** (Environment)
| Name | Value |
|---|---|
| `DATABASE_URL` | your PostgreSQL connection string (required) |
| `CLARITY_JWT_SECRET` | any long random string. Optional: if unset, a secret is generated once and stored in the database, so logins survive restarts |
| Health check path | `/health` |

Both hosts auto-deploy from `main`.

## Keeping the demo awake
Free Render sleeps after 15 minutes without traffic; the first visitor then waits ~1 minute. The wake-up handling above makes that
wait look like a loading screen, but for a client demo avoid it altogether:
1. **Best:** use a paid Render instance (no sleeping). It also has the memory for the real AI model (see below).
2. **Free, one click:** GitHub → Actions → **Keep demo awake** → *Run workflow*. It pings the site every 4 minutes for 5 hours, then starts
   the next run by itself, so once started the demo stays awake continuously (no account or secret needed). To stop it, set the repository
   variable `KEEP_AWAKE_CHAIN` to `off` (Settings → Secrets and variables → Actions → Variables) or pick `keep_going: no` for a one-off run.
   If the chain is ever broken (run cancelled, Actions disabled) its schedule restarts it within hours, or just run it again.
3. **Free, set-and-forget:** an external monitor (UptimeRobot / cron-job.org, 5-minute interval) on `https://ai-facial-skin-engine.vercel.app/api/health`.
4. The scheduled *Keep warm & monitor* workflow also pings, but GitHub delays scheduled runs (often by hours on quiet repos), so don't rely on it alone.

## If the database is unreachable
The container then starts its own small PostgreSQL (`tools/start_server.py`) so the demo keeps working. `/health` shows
`database_storage: temporary`, and **everything saved there is lost on each restart or redeploy**. The built-in demo, doctor and
admin accounts are recreated every time. The configured database is not touched. To go back to it, fix `DATABASE_URL` (or upgrade
the expired database) and redeploy. Free Render PostgreSQL expires 30 days after creation, so use a paid or non-expiring one.
`CLARITY_TEMPORARY_DB=0` turns the fallback off.

## Which AI engine is serving scans?
`GET /api/health` → `engine`:
- `trained-model` — the DINOv2 model is loaded (needs roughly 1 GB of free memory).
- `cv-fallback` — it could not be loaded here (on a 512 MB instance this is expected), so scores come from the lighter
  computer-vision engine. `model_error` says why. Every scan response carries the same label in `diagnostics.engine`.
Set `CLARITY_MODEL_MIN_FREE_MB` to change the memory the loader insists on (default 700).

## The pipeline (`.github/workflows`)
| Workflow | When | What it proves |
|---|---|---|
| **CI** | every push / PR | builds the site, starts PostgreSQL + FastAPI + the production Next.js server, runs the full client flow *through the gateway* (`tools/live_probe.py --mode full`) and all regression tests (`tests/run_all.py`) |
| **Verify deployment** | every push to `main` | waits until Vercel **and** Render run that commit, then runs the full client flow on the live site |
| **Keep demo awake** | on demand, then it renews itself (plus a best-effort schedule) | pings the site every 4 min and starts the next run before it ends, so Render does not sleep |
| **Keep warm & monitor** | about every 10 min, plus a daily full run | read-only probe of the live site (health, sign-in, schedule rules, doctor queue, admin lists); a red run = something is wrong now |

Two further tools run in CI and can be pointed at any deployment:
- `tools/api_audit.py` calls **every backend endpoint** (read from `/openapi.json`) as signed-out / patient / doctor / admin, with real ids, unknown ids and
  hostile bodies (wrong types, huge, invalid JSON), and fails on any 5xx, any non-JSON error, any data returned to a signed-out caller or any role leak.
- `tools/site_audit.py` fetches every page and every script / stylesheet / image the pages use, plus the camera's face-detection files, and checks that every
  `/api/...` call in the shipped JavaScript maps to a real backend route.

`tools/live_probe.py` checks what actually went wrong in this project before: canned or fabricated results, accounts that can be entered
without the password, a schedule that breaks the clinic rules (Mon–Fri 10:00–19:00, 20-minute slots, lunch + tea break), data one
person can see and another cannot (patient → doctor → admin), missing photos, uncovered eyes, double bookings. The full mode creates one
patient named *"ZZ Probe (automated test)"* and deletes it (with its login, scans, case and appointment) when it finishes.

Run it yourself:
```bash
python3 tools/live_probe.py --base https://ai-facial-skin-engine.vercel.app --mode light   # read-only, safe any time
python3 tools/live_probe.py --base https://ai-facial-skin-engine.vercel.app --mode full    # whole flow, cleans up after itself
```
If you change the demo doctor/admin passwords, add repository secrets `CLARITY_PROBE_DOCTOR` and `CLARITY_PROBE_ADMIN` (`email:password`).

## Runbook
| Symptom | Likely cause | What to do |
|---|---|---|
| "Waking up the clinic server…" for a minute | Render was asleep | wait; see *Keeping the demo awake* |
| Everything fails with 503 `backend_waking` for minutes | Render is down or `DATABASE_URL` is wrong | open `https://…onrender.com/health` and the Render logs |
| `/api/health` says `degraded`, `database: unreachable_or_not_configured` | `DATABASE_URL` missing/wrong or the database is paused | fix it in Render → Environment |
| Scans work but `engine` is `cv-fallback` | not enough memory for the model | bigger Render instance (≥ 2 GB) |
| Logged out unexpectedly | the session key changed | set `CLARITY_JWT_SECRET` in Render (and keep it) |
| A deploy broke the demo | — | the *Verify deployment* run on that commit is red; revert it (`git revert <sha> && git push`) |

## Security notes for a public demo
- The repository is public and `docs`/`login.js` list the demo accounts (`doctor@…`, `admin@…`, and the demo patient). Anyone can sign in
  as them. Fine for dummy data — **do not put real patient photos or details into this deployment**, or change those passwords and set
  `NEXT_PUBLIC_DEMO_BUTTONS=0`.
- Scan photos are served only to the patient they belong to and to signed-in staff.
- The model never learns from user data (`CLARITY_LEARNING` is off).
