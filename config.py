import os
import torch
import numpy as np

# ==============================================================================
# 1. مسارات المشروع وحفظ المخرجات
# ==============================================================================
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(BASE_DIR, "data")
ARTIFACTS_DIR = os.path.join(BASE_DIR, "artifacts")
FIGURES_DIR = os.path.join(ARTIFACTS_DIR, "figures")
MODEL_SAVE_PATH = os.path.join(ARTIFACTS_DIR, "unified_3tier_prosthetic_controller.pth")

DEVICE = torch.device("cuda" if torch.cuda.is_available() else "cpu")
SEED = 42

# ==============================================================================
# 2. إعدادات إشارة العضلات (sEMG) والنوافذ الزمنية
# ==============================================================================
SAMPLING_RATE_HZ = 200
NUM_CHANNELS = 8
WINDOW_SIZE = 200        # 500 ms عند تردد 200 Hz
STEP_SIZE = 10           # 50 ms خطوة التحديث اللحظي
EMBEDDING_DIM = 32
NUM_CLASSES = 6

SCALER_SAVE_PATH = os.path.join(ARTIFACTS_DIR, "subject10_scaler.pkl")

PRETRAIN_SUBJECTS = [1, 2, 3, 4, 5, 6, 7, 8, 9]
TARGET_SUBJECT = [10]
TRAIN_REPS = [1, 3, 4]
VAL_REPS = [6]
TEST_REPS = [2, 5]
# ==============================================================================
# 3. معاملات التعلّم المستمر وبوابة الأمان (SLDA & Mahalanobis Gate)
# ==============================================================================
SLDA_SHRINKAGE = 1e-4
ANOMALY_THRESHOLD = 1.0         # حد نسبة الجدة (d / tau)
ANOMALY_TRIGGER_STEPS = 5       # عدد الخطوات المتتالية لتأكيد اكتشاف حركة جديدة
BASE_RADIUS_MULTIPLIER = 2.0
NEW_RADIUS_MULTIPLIER = 3.6
ANCHOR_LOSS_WEIGHT = 20.0
COSINE_SCALE = 16.0

# ==============================================================================
# 4. قاموس أسماء الحركات الست وألوان العرض
# ==============================================================================
GESTURE_NAMES = {
    0: "Neutral Rest (Relaxed)",
    1: "Power Grasp (Fist)",
    2: "Hand Open (Extension)",
    3: "Precision Pinch [User-Named]",
    4: "Tripod Grasp (3-Finger)",
    5: "Lateral Key Grip",
}

GESTURE_COLORS = [
    "#64748b",  # C0: Rest
    "#2563eb",  # C1: Power Grasp
    "#0891b2",  # C2: Hand Open
    "#f59e0b",  # C3: Precision Pinch (Auto-Discovered)
    "#10b981",  # C4: Tripod Grasp
    "#7c3aed",  # C5: Lateral Key Grip
]

# ==============================================================================
# 5. مصفوفة زوايا الأصابع الخمسة [Thumb, Index, Middle, Ring, Pinky] (0..1)
# ==============================================================================
FINGER_NAMES = ["Thumb", "Index", "Middle", "Ring", "Pinky"]

FINGER_KINEMATICS = {
    -1: np.array([0.05, 0.05, 0.05, 0.05, 0.05]),  # Safe Reject (Open Hold)
     0: np.array([0.10, 0.10, 0.10, 0.10, 0.10]),  # Neutral Rest
     1: np.array([0.85, 0.85, 0.12, 0.12, 0.12]),  # Precision Pinch
     2: np.array([0.75, 0.05, 0.90, 0.90, 0.90]),  # Index Point
     3: np.array([0.80, 0.80, 0.80, 0.15, 0.15]),  # Tripod Grasp
     4: np.array([0.15, 0.88, 0.88, 0.88, 0.88]),  # Hook Grip
     5: np.array([0.95, 0.95, 0.95, 0.95, 0.95]),  # Full Power Grasp
}