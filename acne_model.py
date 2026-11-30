"""
acne_model.py — the acne-severity network and its image transform, kept free of training-only dependencies.

It lives apart from train_acne_model.py (which needs pandas and scikit-learn) so the API server can load the trained
specialist with nothing but torch + torchvision — the training script was being imported at serving time, which failed on
hosts that don't install the training libraries and silently dropped the specialist model.
"""
import torch
import torch.nn as nn
from torchvision import transforms
from torchvision.models import efficientnet_b0, EfficientNet_B0_Weights

IMAGENET_MEAN = [0.485, 0.456, 0.406]
IMAGENET_STD = [0.229, 0.224, 0.225]
IMG_SIZE = 224

transform_eval = transforms.Compose([
    transforms.Resize((IMG_SIZE, IMG_SIZE)),
    transforms.ToTensor(),
    transforms.Normalize(IMAGENET_MEAN, IMAGENET_STD),
])


class AcneSeverityModel(nn.Module):
    def __init__(self, n_levels=4, dropout=0.3, pretrained=True):
        """pretrained=True starts training from ImageNet weights (downloads them). Serving passes pretrained=False:
        the trained checkpoint overwrites every parameter, so no download is needed."""
        super().__init__()
        backbone = efficientnet_b0(weights=EfficientNet_B0_Weights.IMAGENET1K_V1 if pretrained else None)
        self.features = backbone.features
        self.pool = backbone.avgpool
        feat_dim = backbone.classifier[1].in_features  # 1280
        self.severity_head = nn.Sequential(nn.Dropout(dropout), nn.Linear(feat_dim, n_levels))
        self.count_head = nn.Sequential(nn.Dropout(dropout), nn.Linear(feat_dim, 1))

    def forward(self, x):
        h = torch.flatten(self.pool(self.features(x)), 1)
        return {"severity_logits": self.severity_head(h), "log_count": self.count_head(h).squeeze(-1), "embedding": h}
