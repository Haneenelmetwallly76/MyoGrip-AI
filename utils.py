import os
import random
import numpy as np
import torch
from config import ARTIFACTS_DIR, FIGURES_DIR


def ensure_dirs():
    """إنشاء مجلدات حفظ الأوزان والرسومات تلقائياً إذا لم تكن موجودة."""
    os.makedirs(ARTIFACTS_DIR, exist_ok=True)
    os.makedirs(FIGURES_DIR, exist_ok=True)


def set_seed(seed: int = 42):
    """تثبيت البذرة العشوائية لضمان تكرارية النتائج."""
    random.seed(seed)
    np.random.seed(seed)
    torch.manual_seed(seed)
    if torch.cuda.is_available():
        torch.cuda.manual_seed_all(seed)


def majority_vote_smooth(preds: np.ndarray, window: int = 3) -> np.ndarray:
    """فلتر التصويت بالأغلبية لإزالة التذبذبات اللحظية في القرارات."""
    preds = np.asarray(preds, dtype=int)
    smoothed = preds.copy()
    half = window // 2
    for i in range(len(preds)):
        start = max(0, i - half)
        end = min(len(preds), i + half + 1)
        valid = [c for c in preds[start:end] if c >= 0]
        if valid:
            vals, counts = np.unique(valid, return_counts=True)
            smoothed[i] = int(vals[np.argmax(counts)])
    return smoothed


def compute_rms_envelope(sig: np.ndarray, win: int = 15) -> np.ndarray:
    """حساب غلاف الطاقة العضلية (Smooth RMS Envelope) لإشارة sEMG."""
    pad_w = win // 2
    padded = np.pad(sig ** 2, (pad_w, pad_w), mode="edge")
    env = np.sqrt(np.convolve(padded, np.ones(win) / win, mode="valid"))
    return env[: len(sig)]

import torch.nn.functional as F


def compute_calibrated_force(x_tensor: torch.Tensor, force_scale_ref: float) -> torch.Tensor:
    """حساب قيمة قوة القبضة المعايرة في النطاق [0, 1] لمطابقة مخرج Sigmoid."""
    rms = torch.sqrt(torch.mean(x_tensor ** 2, dim=(1, 2)) + 1e-8)
    return torch.clamp(rms / (force_scale_ref + 1e-8), 0.0, 1.0).unsqueeze(1)


def extract_class_prototypes(model: torch.nn.Module, loader, device: torch.device) -> dict:
    """استخراج متجهات التمثيل المرجعية (L2-Normalized Prototypes) لكل حركة."""
    model.eval()
    all_embs, all_labels = [], []
    with torch.no_grad():
        for x, y in loader:
            embs, _ = model(x.to(device))
            all_embs.append(embs.cpu())
            all_labels.append(y.cpu())

    all_embs = torch.cat(all_embs).to(device)
    all_labels = torch.cat(all_labels).to(device)

    prototypes = {}
    for lbl in torch.unique(all_labels).tolist():
        proto = all_embs[all_labels == lbl].mean(dim=0)
        prototypes[int(lbl)] = F.normalize(proto, p=2, dim=0)
    return prototypes