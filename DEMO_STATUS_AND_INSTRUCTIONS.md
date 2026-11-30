# Clarity by Dr Tanya — AI Facial Skin Engine: Demo guide

**Live site:** https://ai-facial-skin-engine.vercel.app  
**Health:** https://ai-facial-skin-engine.vercel.app/api/health (200 = site, backend and database are all up)  
How it is deployed, monitored and fixed when something goes wrong: see [DEPLOYMENT.md](DEPLOYMENT.md).

## Demo accounts
| Portal | Role | Email | Password |
|---|---|---|---|
| Doctor Portal | clinician | `doctor@clarity.local` | `Doctor12345` |
| Patient Portal (pre-made) | patient | `amantadikademo@gmail.com` | `12345678` |
| Admin Console / Clinic Dashboard | admin | `admin@clarity.local` | `Admin12345` |

The login page has one-click buttons for these (switch them off with `NEXT_PUBLIC_DEMO_BUTTONS=0`). Anyone can also create their own
patient account at `/signup`. These accounts are published in this repository, so use dummy data only.

## Client walkthrough
1. **Patient:** `/signup` → quick skin questionnaire → create account → guided 5-angle face scan (the camera takes each photo by itself;
   eyes are covered on the device before anything is saved) → instant AI report, score and Dr Tanya routine → pick a 20-minute slot
   (Mon–Fri 10:00–19:00 IST) and confirm the demo booking → appointment confirmation card.
2. **Doctor** (use a private window): `/login` → *Doctor Portal* → open the case → photos, AI biometrics, the patient's questionnaire and
   appointment → adjust the pre-filled diagnosis / prescription → *Submit report*.
3. **Patient:** the waiting screen updates by itself to *Your plan* with the doctor's diagnosis, the regimen, and the Day 15 / 30 / 45
   check-in timeline. Check-in scans open only on those days.
4. **Admin:** `/admin` — doctors, closures, capacity, every appointment (reschedule / cancel), all accounts and IDs.

## Things worth knowing before a demo
- A free Render server sleeps after 15 idle minutes; the first visit then shows *"Waking up the clinic server…"* for up to a minute.
  Visit `/api/health` a minute before the demo, or set up the keep-awake monitor described in DEPLOYMENT.md.
- On a small server the AI report comes from the lighter computer-vision engine instead of the DINOv2 model. `/api/health` →
  `engine` tells you which one is running (`trained-model` or `cv-fallback`).
- The model does not learn from user data.
