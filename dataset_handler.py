import os
import re
import glob
import joblib
import scipy.io as sio
import numpy as np
import torch
from torch.utils.data import TensorDataset, DataLoader
from sklearn.preprocessing import StandardScaler
from scipy.signal import butter, lfilter, lfilter_zi, iirnotch

from config import (
    DATA_DIR,
    SCALER_SAVE_PATH,
    SAMPLING_RATE_HZ,
    NUM_CHANNELS,
    WINDOW_SIZE,
    STEP_SIZE,
    PRETRAIN_SUBJECTS,
    TARGET_SUBJECT,
    TRAIN_REPS,
    VAL_REPS,
    TEST_REPS,
    SEED,
)
from utils import ensure_dirs, set_seed


# ==============================================================================
# 1. Real-Time Hardware Filtering, Dynamic Channel Adaptation & Streaming
# ==============================================================================
def build_myo_filter_coeffs(fs: float = float(SAMPLING_RATE_HZ)):
    """Build causal filter coefficients (50 Hz IIR notch + 20-90 Hz 4th-order Butterworth bandpass)."""
    w0 = 50.0 / (fs / 2.0)
    b_notch, a_notch = iirnotch(w0, Q=30.0)

    low = 20.0 / (fs / 2.0)
    high = 90.0 / (fs / 2.0)
    b_band, a_band = butter(4, [low, high], btype="band")
    return (b_notch, a_notch), (b_band, a_band)


def apply_myo_filters(emg_data: np.ndarray, fs: float = float(SAMPLING_RATE_HZ)) -> np.ndarray:
    """Apply causal 50 Hz notch and 20-90 Hz bandpass filtering along the time axis (axis=0)."""
    (b_notch, a_notch), (b_band, a_band) = build_myo_filter_coeffs(fs)
    emg_filtered = lfilter(b_notch, a_notch, emg_data, axis=0)
    emg_filtered = lfilter(b_band, a_band, emg_filtered, axis=0)
    return emg_filtered


def adapt_channels(raw_emg: np.ndarray, target_channels: int = NUM_CHANNELS) -> np.ndarray:
    """
    Dynamically map an incoming sEMG array of shape (T, S_in) from any sensor
    count (S_in >= 1) to the fixed target_channels expected by Metric_ContinualNet.

    Uses vectorized 1D linear spatial interpolation across the sensor axis to
    preserve spatial continuity and avoid zero-padding artifacts.
    """
    arr = np.asarray(raw_emg, dtype=np.float64)
    if arr.ndim == 1:
        arr = arr[None, :]
    if arr.ndim != 2:
        raise ValueError(f"Expected 2D sEMG window (T, C), got shape {arr.shape}")

    _, s_in = arr.shape
    if s_in < 1:
        raise ValueError("Input sEMG window must contain at least 1 sensor channel.")

    if s_in == target_channels:
        return arr

    if s_in == 1:
        return np.repeat(arr, target_channels, axis=1)

    src_pos = np.linspace(0.0, s_in - 1.0, target_channels)
    low = np.floor(src_pos).astype(int)
    high = np.clip(low + 1, 0, s_in - 1)
    weight = (src_pos - low)[None, :]

    return (1.0 - weight) * arr[:, low] + weight * arr[:, high]


def preprocess_runtime_window(
    raw_emg: np.ndarray,
    fs: float = float(SAMPLING_RATE_HZ),
    target_channels: int = NUM_CHANNELS,
    scaler: StandardScaler = None,
    std_floor: float = 1e-3,
) -> np.ndarray:
    """
    Hardware-agnostic preprocessing pipeline for single-window runtime inference
    (e.g., ai_service POST /predict):
    1. Apply causal 50 Hz notch and 20-90 Hz bandpass filtering on native channels.
    2. Dynamically adapt incoming sensor count (S_in -> target_channels).
    3. Standardize amplitude distribution using a calibrated scaler or safe fallback Z-score.
    """
    arr = np.asarray(raw_emg, dtype=np.float64)
    filtered_native = apply_myo_filters(arr, fs=fs)
    adapted = adapt_channels(filtered_native, target_channels=target_channels)

    if scaler is not None:
        return scaler.transform(adapted)

    mean = np.mean(adapted, axis=0, keepdims=True)
    std = np.maximum(np.std(adapted, axis=0, keepdims=True), std_floor)
    return (adapted - mean) / std


class LiveEMGBuffer:
    """
    Hardware-agnostic ring buffer for live sEMG streaming.

    Dynamically adapts any incoming sensor channel count to `num_channels`,
    maintains continuous causal filter states (`zi`) across packets to prevent
    edge artifacts, and emits a standardized window of shape (1, window_size, num_channels)
    every `step_size` samples.
    """

    def __init__(
        self,
        window_size: int = WINDOW_SIZE,
        step_size: int = STEP_SIZE,
        num_channels: int = NUM_CHANNELS,
        fs: float = float(SAMPLING_RATE_HZ),
        scaler: StandardScaler = None,
        std_floor: float = 1e-3,
    ):
        self.window_size = window_size
        self.step_size = step_size
        self.num_channels = num_channels
        self.scaler = scaler
        self.std_floor = std_floor

        (self.b_notch, self.a_notch), (self.b_band, self.a_band) = build_myo_filter_coeffs(fs)
        self.zi_notch = np.tile(lfilter_zi(self.b_notch, self.a_notch)[:, None], (1, num_channels))
        self.zi_band = np.tile(lfilter_zi(self.b_band, self.a_band)[:, None], (1, num_channels))

        self.buffer = np.zeros((window_size, num_channels), dtype=np.float32)
        self.samples_received = 0
        self.samples_since_last_step = 0

    def reset(self):
        """Reset filter states and ring buffer contents."""
        self.zi_notch = np.tile(lfilter_zi(self.b_notch, self.a_notch)[:, None], (1, self.num_channels))
        self.zi_band = np.tile(lfilter_zi(self.b_band, self.a_band)[:, None], (1, self.num_channels))
        self.buffer.fill(0.0)
        self.samples_received = 0
        self.samples_since_last_step = 0

    def push_samples(self, raw_chunk: np.ndarray):
        """
        Push a new sensor packet of shape (N, S_in) or (S_in,) for a single sample.
        Returns a ready window of shape (1, window_size, num_channels) once a step
        completes, or None otherwise.
        """
        # Dynamically map any hardware channel count to the model's fixed channel count
        chunk = adapt_channels(raw_chunk, target_channels=self.num_channels)

        # Continuous causal filtering preserving state (zi) across packets
        filt_chunk, self.zi_notch = lfilter(self.b_notch, self.a_notch, chunk, axis=0, zi=self.zi_notch)
        filt_chunk, self.zi_band = lfilter(self.b_band, self.a_band, filt_chunk, axis=0, zi=self.zi_band)
        filt_chunk = filt_chunk.astype(np.float32)

        n_new = len(filt_chunk)
        if n_new >= self.window_size:
            self.buffer = filt_chunk[-self.window_size :].copy()
        else:
            self.buffer = np.roll(self.buffer, -n_new, axis=0)
            self.buffer[-n_new:] = filt_chunk

        self.samples_received += n_new
        self.samples_since_last_step += n_new

        if self.samples_received >= self.window_size and self.samples_since_last_step >= self.step_size:
            self.samples_since_last_step = 0
            win = self.buffer.copy()
            if self.scaler is not None:
                win = self.scaler.transform(win)
            else:
                mean = np.mean(win, axis=0, keepdims=True)
                std = np.maximum(np.std(win, axis=0, keepdims=True), self.std_floor)
                win = (win - mean) / std
            return win[None, :, :].astype(np.float32)

        return None


def calibrate_live_scaler(
    calibration_raw_emg: np.ndarray,
    fs: float = float(SAMPLING_RATE_HZ),
    target_channels: int = NUM_CHANNELS,
) -> StandardScaler:
    """
    Quick on-device calibration (5-10 seconds of live sEMG upon donning the
    prosthetic sensors) to align per-channel normalization to the current user
    and hardware sensor count.
    """
    filtered = apply_myo_filters(np.asarray(calibration_raw_emg, dtype=np.float64), fs=fs)
    adapted = adapt_channels(filtered, target_channels=target_channels)
    live_scaler = StandardScaler()
    live_scaler.fit(adapted)
    return live_scaler


# ==============================================================================
# 2. Offline NinaPro DB5 Dataset Loading & Zero-Leakage Preprocessing
# ==============================================================================
def resolve_dataset_dir(preferred_paths, keyword: str) -> str:
    for path in preferred_paths:
        if os.path.exists(path):
            return path
    if os.path.exists("/kaggle/input"):
        for root, _, _ in os.walk("/kaggle/input"):
            if keyword.lower() in os.path.basename(root).lower():
                return root
    return preferred_paths[0]


def find_subject_files(base_path: str, subj: int, exercise: str = "E2") -> list:
    if not os.path.exists(base_path):
        return []
    all_mats = glob.glob(os.path.join(base_path, "**", "*.mat"), recursive=True)
    subj_pattern = re.compile(rf"(?:^|[^0-9a-zA-Z])s0?{subj}(?:[^0-9]|$)", re.IGNORECASE)
    ex_pattern = re.compile(rf"(?:^|[^0-9a-zA-Z]){exercise}(?:[^0-9]|$)", re.IGNORECASE)

    matched = [
        fp for fp in all_mats
        if subj_pattern.search(os.path.basename(fp)) and ex_pattern.search(os.path.basename(fp))
    ]
    if not matched:
        matched = [fp for fp in all_mats if subj_pattern.search(os.path.basename(fp))]
    return sorted(matched)


def extract_windows(emg: np.ndarray, label: np.ndarray, window_size: int, step: int):
    windows, labels = [], []
    for i in range(0, len(emg) - window_size + 1, step):
        window = emg[i : i + window_size]
        win_label = np.bincount(label[i : i + window_size].flatten()).argmax()
        windows.append(window)
        labels.append(win_label)
    return np.array(windows), np.array(labels)


def load_ninapro_task(
    base_path: str,
    allowed_classes: list,
    subjects: list,
    allowed_reps: list,
    window_size: int = WINDOW_SIZE,
    step: int = STEP_SIZE,
    num_channels: int = NUM_CHANNELS,
):
    all_x, all_y = [], []
    for subj in subjects:
        file_paths = find_subject_files(base_path, subj, exercise="E2")
        for file_path in file_paths:
            try:
                data = sio.loadmat(file_path)
                emg_raw = data["emg"][:, :num_channels]
                labels = data["restimulus"].flatten()
                reps = data["repetition"].flatten()

                emg_filt = apply_myo_filters(emg_raw, fs=float(SAMPLING_RATE_HZ))

                for r in np.unique(reps):
                    if r not in allowed_reps:
                        continue
                    for c in allowed_classes:
                        segment_mask = (labels == c) & (reps == r)
                        if not np.any(segment_mask):
                            continue
                        segment_emg = emg_filt[segment_mask]
                        segment_label = labels[segment_mask]
                        if len(segment_emg) >= window_size:
                            x_wins, y_wins = extract_windows(segment_emg, segment_label, window_size, step)
                            all_x.append(x_wins)
                            all_y.append(y_wins)
            except Exception as e:
                print(f"Error loading {file_path}: {e}")

    if not all_x:
        return np.array([]), np.array([])

    return np.concatenate(all_x, axis=0), np.concatenate(all_y, axis=0).astype(np.int64)


def balance_classes(X: np.ndarray, Y: np.ndarray, seed: int = SEED):
    if len(Y) == 0:
        return X, Y
    classes, counts = np.unique(Y, return_counts=True)
    rest_idx = np.where(Y == 0)[0]
    move_idx = np.where(Y != 0)[0]

    if len(move_idx) > 0 and len(rest_idx) > 0:
        target_rest = int(np.mean([c for cls, c in zip(classes, counts) if cls != 0]))
        if len(rest_idx) > target_rest:
            rng = np.random.RandomState(seed)
            sel_rest = rng.choice(rest_idx, target_rest, replace=False)
            final_idx = np.concatenate([sel_rest, move_idx])
            rng.shuffle(final_idx)
            X, Y = X[final_idx], Y[final_idx]
    return X, Y


def apply_scaler(X_raw: np.ndarray, scaler: StandardScaler) -> np.ndarray:
    b, w, c = X_raw.shape
    return scaler.transform(X_raw.reshape(-1, c)).reshape(b, w, c)


def make_loader(X: np.ndarray, Y: np.ndarray, batch_size: int = 64, shuffle: bool = True) -> DataLoader:
    dataset = TensorDataset(torch.tensor(X, dtype=torch.float32), torch.tensor(Y, dtype=torch.long))
    return DataLoader(dataset, batch_size=batch_size, shuffle=shuffle)


def load_processed_dataset(batch_size: int = 64) -> dict:
    """Load and preprocess offline NinaPro DB5 splits for training and evaluation scripts (00_eda, 01_train_offline)."""
    set_seed(SEED)
    ensure_dirs()

    train_dir = resolve_dataset_dir(
        [os.path.join(DATA_DIR, "ninapro-9-subjects"), "/kaggle/input/datasets/farahellabban/dataset-ninapro"],
        "ninapro-9-subjects",
    )
    target_dir = resolve_dataset_dir(
        [os.path.join(DATA_DIR, "s10-patient"), "/kaggle/input/datasets/farahellabban/s10-patient"],
        "test-subject",
    )

    X_pre_train, Y_pre_train = load_ninapro_task(train_dir, [0, 1, 2, 3, 4, 5], PRETRAIN_SUBJECTS, TRAIN_REPS, step=20)
    X_pre_val, Y_pre_val = load_ninapro_task(train_dir, [0, 1, 2, 3, 4, 5], PRETRAIN_SUBJECTS, VAL_REPS, step=20)
    if len(X_pre_train) == 0:
        raise FileNotFoundError(f"Offline dataset not found in {train_dir}")

    X_pre_train, Y_pre_train = balance_classes(X_pre_train, Y_pre_train)
    X_pre_val, Y_pre_val = balance_classes(X_pre_val, Y_pre_val)

    pre_scaler = StandardScaler()
    b, w, c = X_pre_train.shape
    X_pre_train_s = pre_scaler.fit_transform(X_pre_train.reshape(-1, c)).reshape(b, w, c)
    X_pre_val_s = apply_scaler(X_pre_val, pre_scaler)

    X_t1_train_raw, Y_t1_train = load_ninapro_task(target_dir, [0, 1, 2], TARGET_SUBJECT, TRAIN_REPS, step=STEP_SIZE)
    X_t1_val_raw, Y_t1_val = load_ninapro_task(target_dir, [0, 1, 2], TARGET_SUBJECT, VAL_REPS, step=STEP_SIZE)
    X_t1_test_raw, Y_t1_test = load_ninapro_task(target_dir, [0, 1, 2], TARGET_SUBJECT, TEST_REPS, step=STEP_SIZE)

    X_t2_train_raw, Y_t2_train = load_ninapro_task(target_dir, [0, 3, 4, 5], TARGET_SUBJECT, TRAIN_REPS, step=STEP_SIZE)
    X_t2_val_raw, Y_t2_val = load_ninapro_task(target_dir, [0, 3, 4, 5], TARGET_SUBJECT, VAL_REPS, step=STEP_SIZE)
    X_t2_test_raw, Y_t2_test = load_ninapro_task(target_dir, [0, 3, 4, 5], TARGET_SUBJECT, TEST_REPS, step=STEP_SIZE)
    X_t2_novel_test_raw, Y_t2_novel_test = load_ninapro_task(target_dir, [3, 4, 5], TARGET_SUBJECT, TEST_REPS, step=STEP_SIZE)

    X_t1_train_raw, Y_t1_train = balance_classes(X_t1_train_raw, Y_t1_train)
    X_t1_val_raw, Y_t1_val = balance_classes(X_t1_val_raw, Y_t1_val)
    X_t2_train_raw, Y_t2_train = balance_classes(X_t2_train_raw, Y_t2_train)
    X_t2_val_raw, Y_t2_val = balance_classes(X_t2_val_raw, Y_t2_val)

    subject_scaler = StandardScaler()
    b1, w1, c1 = X_t1_train_raw.shape
    X_t1_train = subject_scaler.fit_transform(X_t1_train_raw.reshape(-1, c1)).reshape(b1, w1, c1)
    joblib.dump(subject_scaler, SCALER_SAVE_PATH)

    X_t1_val = apply_scaler(X_t1_val_raw, subject_scaler)
    X_t1_test = apply_scaler(X_t1_test_raw, subject_scaler)
    X_t2_train = apply_scaler(X_t2_train_raw, subject_scaler)
    X_t2_val = apply_scaler(X_t2_val_raw, subject_scaler)
    X_t2_test = apply_scaler(X_t2_test_raw, subject_scaler)
    X_t2_novel_test = apply_scaler(X_t2_novel_test_raw, subject_scaler)

    X_all_test = np.concatenate([X_t1_test, X_t2_novel_test], axis=0)
    Y_all_test = np.concatenate([Y_t1_test, Y_t2_novel_test], axis=0)

    return {
        "subject_scaler": subject_scaler,
        "X_t1_train": X_t1_train, "Y_t1_train": Y_t1_train,
        "X_t1_val": X_t1_val, "Y_t1_val": Y_t1_val,
        "X_t1_test": X_t1_test, "Y_t1_test": Y_t1_test,
        "X_t2_train": X_t2_train, "Y_t2_train": Y_t2_train,
        "X_t2_val": X_t2_val, "Y_t2_val": Y_t2_val,
        "X_t2_test": X_t2_test, "Y_t2_test": Y_t2_test,
        "X_t2_novel_test": X_t2_novel_test, "Y_t2_novel_test": Y_t2_novel_test,
        "X_all_test": X_all_test, "Y_all_test": Y_all_test,
        "loaders": {
            "pretrain": make_loader(X_pre_train_s, Y_pre_train, batch_size, True),
            "pretrain_val": make_loader(X_pre_val_s, Y_pre_val, batch_size, False),
            "t1_train": make_loader(X_t1_train, Y_t1_train, batch_size, True),
            "t1_val": make_loader(X_t1_val, Y_t1_val, batch_size, False),
            "t1_test": make_loader(X_t1_test, Y_t1_test, batch_size, False),
            "t2_train": make_loader(X_t2_train, Y_t2_train, batch_size, True),
            "t2_val": make_loader(X_t2_val, Y_t2_val, batch_size, False),
            "t2_test": make_loader(X_t2_test, Y_t2_test, batch_size, False),
            "t2_novel_test": make_loader(X_t2_novel_test, Y_t2_novel_test, batch_size, False),
            "combined_test": make_loader(X_all_test, Y_all_test, batch_size, False),
        },
    }
