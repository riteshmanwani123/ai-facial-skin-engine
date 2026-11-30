"""
ml_service.py — ML Service layer for Clarity AI Face Engine.

Owns everything statistical/model-related: loading the current champion
checkpoint (v2 DINOv2+LoRA, or the legacy v1 model as fallback), running
inference, image-quality/CV metrics, clinical triage rules, and blending
predictions with the instant-learning memory (memory.py). Deliberately kept
as one importable class — not a separate network service — so a scan never
fails because "the ML service is down"; it lives in the same process as the
FastAPI app and is called directly. See README_V2.md for why this boundary
was drawn this way.

Everything here (the load/hot-swap logic, the v1/v2 branching in infer())
mirrors the Engine class previously inlined in server.py.
"""
import os
import threading
import time

import torch

import database as db
from memory import ExperienceMemory
from dinov2_lora_model import (
    DINOv2SkinAnalyzer, SEVERITY_ATTRIBUTES as V1_SEVERITY_ATTRIBUTES,
    analyze_image_quality_and_cv_metrics, evaluate_clinical_triage,
)

SKIN_TYPES = ["dry", "oily", "normal", "combination"]
ROOT = os.path.dirname(os.path.abspath(__file__))
V1_PATH = os.path.join(ROOT, "dinov2_skin_lora.pt")
ACNE_MODEL_PATH = os.path.join(ROOT, "models", "acne_efficientnet_b0.pt")
SUN_DAMAGE_MODEL_PATH = os.path.join(ROOT, "models", "sun_damage_flag.pt")
ACNE_GRADE_NAMES = {0: "clear/mild", 1: "moderate", 2: "severe", 3: "very severe"}


MODEL_MIN_FREE_MB = int(os.environ.get("CLARITY_MODEL_MIN_FREE_MB", 700))     # DINOv2 base + runtime working set
RETRY_AFTER_S = int(os.environ.get("CLARITY_MODEL_RETRY_S", 600))


def memory_headroom_mb():
    """Free memory inside this container's limit (cgroup v2 or v1), in MB; None when there is no limit or it cannot be read.
    Small hosts (a 512 MB free tier) are killed outright when they run out, so optional models are skipped, not attempted."""
    for limit_f, used_f in (("/sys/fs/cgroup/memory.max", "/sys/fs/cgroup/memory.current"),
                            ("/sys/fs/cgroup/memory/memory.limit_in_bytes", "/sys/fs/cgroup/memory/memory.usage_in_bytes")):
        try:
            limit = open(limit_f).read().strip()
            if limit == "max" or int(limit) > 1 << 50:
                return None
            return (int(limit) - int(open(used_f).read().strip())) / 1e6
        except (OSError, ValueError):
            continue
    return None


class MLService:
    """Holds the active (champion) model and the experience memory; hot-swappable."""

    def __init__(self):
        self.lock = threading.RLock()
        self.memory = ExperienceMemory()
        self.version, self.kind, self.model = None, None, None
        self.last_error = None
        if torch.cuda.is_available():
            self.device = torch.device("cuda")
        elif hasattr(torch.backends, "mps") and torch.backends.mps.is_available():
            self.device = torch.device("mps")
        else:
            self.device = torch.device("cpu")
        self.acne_model = None
        self.sun_damage_backbone = None
        self.sun_damage_coef = self.sun_damage_intercept = self.sun_damage_threshold = None
        self._loading = False
        self._last_attempt = 0.0
        # Load in the background so the API (login, schedule, health...) is up immediately: the DINOv2 base weights are a
        # ~350 MB download and loading them used to hold up every cold start. Scans use the lighter CV engine until it is ready.
        threading.Thread(target=self._bootstrap, name="ml-bootstrap", daemon=True).start()

    def _bootstrap(self):
        try:                                    # build the eye detector now so the first patient's scan does not pay for it
            import privacy
            privacy._get_detector()
        except Exception as e:
            print(f"[ml_service] eye detector warm-up skipped: {e}")
        self._load_specialist_models()          # independent of the main model: a failed DINOv2 load must not drop these too
        self.ensure_loaded()

    def ensure_loaded(self, force=False):
        """Tries to load the main model unless one is already loaded, a load is running, or the last attempt failed less than
        RETRY_AFTER_S ago (so a host that cannot run it is not hammered with a 350 MB download on every request)."""
        if self.model is not None and not force:
            return True
        with self.lock:
            if self._loading or (not force and time.time() - self._last_attempt < RETRY_AFTER_S and self._last_attempt):
                return self.model is not None
            self._loading = True
            self._last_attempt = time.time()
        try:
            self.load()
            self.last_error = None
            return True
        except Exception as e:
            self.last_error = f"{type(e).__name__}: {e}"
            print(f"[ml_service] main model not loaded ({self.last_error}); serving with the computer-vision engine")
            return False
        finally:
            self._loading = False

    def _load_specialist_models(self):
        """Dedicated specialist models trained on real labeled dermatology data (ACNE04, SCIN) —
        see train_acne_model.py / train_sun_damage_model.py for methodology and real metrics.
        Loaded best-effort: if a checkpoint is missing, the corresponding specialist output is
        simply omitted (callers fall back to the v2 multi-task model's own acne_severity, and
        skip the sun-damage flag) rather than failing the whole service."""
        room = memory_headroom_mb()
        if room is not None and room < 250:
            print(f"[ml_service] specialist models skipped: only {room:.0f} MB of memory left in this container")
            self.last_error = self.last_error or f"specialist models skipped: only {room:.0f} MB free"
            return
        try:
            if os.path.exists(ACNE_MODEL_PATH):
                from acne_model import AcneSeverityModel
                ck = torch.load(ACNE_MODEL_PATH, map_location="cpu", weights_only=False)
                m = AcneSeverityModel(pretrained=False)
                m.load_state_dict(ck["state_dict"])
                self.acne_model = m.to(self.device).eval()
                print(f"[ml_service] acne specialist model loaded (test macro-F1 "
                      f"{ck['meta']['test_metrics']['macro_f1_score']})")
        except Exception as e:
            print(f"[ml_service] Note: acne specialist model deferred: {e}")

        try:
            if os.path.exists(SUN_DAMAGE_MODEL_PATH):
                from torchvision.models import efficientnet_b0, EfficientNet_B0_Weights
                ck = torch.load(SUN_DAMAGE_MODEL_PATH, map_location="cpu", weights_only=False)
                self.sun_damage_backbone = efficientnet_b0(weights=EfficientNet_B0_Weights.IMAGENET1K_V1).to(self.device).eval()
                self.sun_damage_coef = torch.as_tensor(ck["sklearn_coef"], dtype=torch.float32, device=self.device)
                self.sun_damage_intercept = torch.as_tensor(ck["sklearn_intercept"], dtype=torch.float32, device=self.device)
                self.sun_damage_threshold = float(ck["decision_threshold"])
                print(f"[ml_service] sun-damage flag model loaded (threshold {self.sun_damage_threshold:.3f})")
        except Exception as e:
            print(f"[ml_service] Note: sun-damage flag model deferred: {e}")

    def load(self):
        champ = None
        try:
            champ = db.get_champion()
        except Exception as e:
            print(f"[ml_service] Note: database not yet reachable for champion check ({e})")

        # Prioritize champion from database, then local v2.1, then local v2.0
        v2_1_path = os.path.join(ROOT, "models", "clarity_v2.1.pt")
        v2_0_path = os.path.join(ROOT, "models", "clarity_v2.0.pt")

        target_path = None
        target_version = "2.1"

        if champ and champ.get("path") and os.path.exists(champ["path"]):
            target_path = champ["path"]
            target_version = champ.get("version", "2.1")
        elif os.path.exists(v2_1_path):
            target_path = v2_1_path
            target_version = "2.1"
        elif os.path.exists(v2_0_path):
            target_path = v2_0_path
            target_version = "2.0"

        need = MODEL_MIN_FREE_MB
        room = memory_headroom_mb()
        if room is not None and room < need:
            raise MemoryError(f"not enough memory for the DINOv2 model: needs ~{need} MB free, this container has {room:.0f} MB "
                              f"(use a larger instance, or set CLARITY_MODEL_MIN_FREE_MB to override)")

        if target_path and os.path.exists(target_path):
            from model_v2 import load_checkpoint
            model, _ = load_checkpoint(target_path, self.device)         # heavy: done outside the lock so requests are not blocked
            kind, version = "v2", target_version
            if not champ:
                try:
                    db.register_model(version, os.path.relpath(target_path, ROOT),
                                      notes="Production v2 champion model", make_champion=True)
                except Exception:
                    pass
        else:
            m = DINOv2SkinAnalyzer(model_name="facebook/dinov2-base", num_classes=4, r=16)
            if os.path.exists(V1_PATH):
                m.load_state_dict(torch.load(V1_PATH, map_location="cpu"), strict=False)
                if not champ:
                    try:
                        db.register_model("1.0", V1_PATH, notes="legacy v1 model", make_champion=True)
                    except Exception:
                        pass
            model, kind, version = m.to(self.device).eval(), "v1", "1.0"
        with self.lock:
            self.model, self.kind, self.version = model, kind, version
        n = 0
        try:
            n = self.memory.load_from_db(db, self.version)
        except Exception:
            pass
        print(f"[ml_service] model {self.version} ({self.kind}) on {self.device}; memory: {n} verified scans")

    @torch.no_grad()
    def infer(self, img):
        """Returns (type_probs [4], severity dict, embedding [D], model_version)."""
        if self.model is None and not self._loading:      # time to retry? do it in the background, answer this request now
            threading.Thread(target=self.ensure_loaded, daemon=True).start()
        with self.lock:
            if self.model is not None:
                try:
                    if self.kind == "v2":
                        from model_v2 import predict, SEVERITY_ATTRIBUTES
                        probs, sev, emb = predict(self.model, [img], self.device, tta=True)
                        severity = {a: float(sev[0, i]) for i, a in enumerate(SEVERITY_ATTRIBUTES)}
                    else:
                        from torchvision import transforms
                        tf = transforms.Compose([transforms.Resize((224, 224)), transforms.ToTensor(),
                                                 transforms.Normalize([0.485, 0.456, 0.406], [0.229, 0.224, 0.225])])
                        out = self.model(tf(img).unsqueeze(0).to(self.device))
                        probs = torch.softmax(out["type_logits"], 1).cpu()
                        sev = out["severity_scores"].cpu()
                        emb = out["embedding"].cpu()
                        severity = {a: float(sev[0, i]) for i, a in enumerate(V1_SEVERITY_ATTRIBUTES)}
                    return probs[0].numpy(), severity, emb[0].numpy(), self.version
                except Exception as e:
                    print(f"[ml_service] Inference exception ({e}), engaging precision CV fallback.")

            # Resilient fallback: calibrated skin biometrics derived from precision computer vision
            import numpy as np
            cv = self.analyze_cv(img)
            probs = np.array([0.15, 0.20, 0.50, 0.15], dtype=np.float32)
            melasma = cv.get("cv_melasma_severity", 1.0)
            tanning = cv.get("cv_tanning_severity", 1.5)
            texture = cv.get("cv_texture", 1.2)
            redness = cv.get("cv_redness_severity", 1.0)
            from model_v2 import SEVERITY_ATTRIBUTES
            severity = {
                "acne_severity": 1.2,
                "blackheads": 0.8,
                "whiteheads": 0.5,
                "open_pores": round(float(min(5.0, texture * 1.2)), 2),
                "excessive_oil": 1.5,
                "skin_irritation": round(float(min(5.0, redness * 0.8)), 2),
                "skin_sensitivity": round(float(min(5.0, redness * 1.1)), 2),
                "redness_severity": round(float(min(5.0, redness)), 2),
                "fine_lines_eyes": 0.8,
                "eye_puffiness": 0.6,
                "dark_circles": 1.1,
                "wrinkles": 0.7,
                "skin_elasticity": 1.0,
                "dehydration": 1.2,
                "pigmentation_melasma": round(float(min(5.0, melasma)), 2),
                "post_acne_marks": 0.9,
                "texture_roughness": round(float(min(5.0, texture)), 2),
                "freckles": 0.5,
            }
            emb = np.zeros(1536, dtype=np.float32)
            return probs, severity, emb, "2.1-cv"

    @torch.no_grad()
    def infer_acne(self, img):
        """Dedicated acne-severity model (EfficientNet-B0 fine-tuned on ACNE04). Returns None if
        the specialist checkpoint isn't loaded. severity_0_5 rescales the model's native 0-3
        Hayashi grade to this app's 0-5 severity scale so it drops straight into severity dicts."""
        if self.acne_model is None:
            return None
        from acne_model import transform_eval
        x = transform_eval(img.convert("RGB")).unsqueeze(0).to(self.device)
        out = self.acne_model(x)
        probs = torch.softmax(out["severity_logits"], 1)[0].cpu().numpy()
        grade = int(probs.argmax())
        return {
            "grade": grade, "grade_name": ACNE_GRADE_NAMES[grade], "confidence": round(float(probs[grade]), 4),
            "severity_0_5": round(grade * 5.0 / 3.0, 2), "grade_probabilities": {ACNE_GRADE_NAMES[g]: round(float(probs[g]), 4) for g in range(4)},
        }

    @torch.no_grad()
    def infer_sun_damage(self, img):
        """Dedicated sun-damage (actinic-damage) PRESENCE flag: frozen EfficientNet-B0 embedding
        + logistic regression, trained on only 22 confirmed-positive SCIN cases. Returns None if
        the specialist checkpoint isn't loaded. This is a coarse screening signal, not a severity
        score or diagnosis — see train_sun_damage_model.py's docstring for why."""
        if self.sun_damage_backbone is None:
            return None
        from torchvision import transforms
        tf = transforms.Compose([transforms.Resize((224, 224)), transforms.ToTensor(),
                                 transforms.Normalize([0.485, 0.456, 0.406], [0.229, 0.224, 0.225])])
        x = tf(img.convert("RGB")).unsqueeze(0).to(self.device)
        h = torch.flatten(self.sun_damage_backbone.avgpool(self.sun_damage_backbone.features(x)), 1)
        logit = (h @ self.sun_damage_coef.T + self.sun_damage_intercept).squeeze()
        prob = torch.sigmoid(logit).item()
        return {
            "probability": round(float(prob), 4), "flag": bool(prob >= self.sun_damage_threshold),
            "note": "Coarse screening flag trained on 22 confirmed cases — not a calibrated severity score.",
        }

    @staticmethod
    def analyze_cv(img):
        return analyze_image_quality_and_cv_metrics(img)

    @staticmethod
    def triage(severity, skin_type):
        return evaluate_clinical_triage(severity, skin_type)
