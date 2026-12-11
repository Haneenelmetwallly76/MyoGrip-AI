import os
import sys
import time
import joblib
import numpy as np

# إضافة المسار الرئيسي للمشروع
ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

from config import (
    MODEL_SAVE_PATH,
    SCALER_SAVE_PATH,
    SAMPLING_RATE_HZ,
    NUM_CHANNELS,
    WINDOW_SIZE,
    STEP_SIZE,
    ANOMALY_THRESHOLD,
    ANOMALY_TRIGGER_STEPS,
    GESTURE_NAMES,
    FINGER_KINEMATICS,
    DEVICE,
)
from core.dataset_handler import LiveEMGBuffer
from core.continual_algorithms import ProstheticAIController
from core.haptic_alif import LIFSensoryEncoder


class ProstheticClosedLoopRunner:
    """
    حلقة التشغيل الحي المغلقة (Closed-Loop Hardware Interface):
    1. تقرأ باكتات sEMG الخام (8 قنوات @ 200Hz) من السوار.
    2. تفك تشفير الحركة وقوة القبضة عبر ProstheticAIController.
    3. تراقب بوابة الأمان لاكتشاف أي حركة جديدة غير مسجلة وإشعار التطبيق.
    4. تحوّل ضغط القبضة إلى نبضات تحفيز حسي عبر LIFSensoryEncoder.
    """

    def __init__(self, model_path: str = MODEL_SAVE_PATH, scaler_path: str = SCALER_SAVE_PATH):
        if not os.path.exists(model_path):
            raise FileNotFoundError(
                f"Trained controller artifact not found at: {model_path}\n"
                "Please ensure 'artifacts/unified_3tier_prosthetic_controller.pth' is present."
            )

        self.scaler = joblib.load(scaler_path) if os.path.exists(scaler_path) else None
        self.emg_buffer = LiveEMGBuffer(
            window_size=WINDOW_SIZE,
            step_size=STEP_SIZE,
            num_channels=NUM_CHANNELS,
            fs=float(SAMPLING_RATE_HZ),
            scaler=self.scaler,
        )
        self.controller = ProstheticAIController.from_checkpoint(model_path, device=DEVICE)
        self.haptic_encoder = LIFSensoryEncoder(dt_ms=5.0)

        self.ood_streak = 0
        self.novel_gesture_alert_active = False

    def process_sensor_packet(self, raw_emg_chunk: np.ndarray, fsr_pressure: float = None):
        """
        تُستدعى كلما وصل باكت جديد من السوار (مثلاً 10 عينات كل 50ms).
        Args:
            raw_emg_chunk: مصفوفة (N, 8) بقراءات الأقطاب الخام.
            fsr_pressure: (اختياري) قراءة حساس الضغط الفعلي على الأصابع [0..1].
                          إذا كانت None يتم استخدام قوة القبضة المتوقعة من الشبكة العصبية.
        Returns:
            dict بأوامر المحركات وإعدادات التحفيز الحسي، أو None إذا لم تكتمل النافذة بعد.
        """
        window_ready = self.emg_buffer.push_samples(raw_emg_chunk)
        if window_ready is None:
            return None

        # 1. Efferent Motor Decoding + Open-Set Safety Gate
        cmd_id, predicted_force, novelty_ratio = self.controller.step_inference(window_ready[0])

        # 2. مراقبة اكتشاف الحركات الجديدة لإرسال إشعار للتطبيق
        if cmd_id == -1 and novelty_ratio > ANOMALY_THRESHOLD:
            self.ood_streak += 1
            if self.ood_streak >= ANOMALY_TRIGGER_STEPS and not self.novel_gesture_alert_active:
                self.novel_gesture_alert_active = True
                print(
                    f"\n[ALERT -> USER APP] Unfamiliar gesture pattern detected (d/τ = {novelty_ratio:.2f}). "
                    "Would you like to name and enroll this gesture?"
                )
        else:
            self.ood_streak = 0
            if cmd_id >= 0:
                self.novel_gesture_alert_active = False

        # 3. حساب زوايا الأصابع الخمسة [Thumb, Index, Middle, Ring, Pinky]
        finger_angles = FINGER_KINEMATICS.get(cmd_id, FINGER_KINEMATICS[-1]).copy()
        if cmd_id > 0:
            # تحجيم انقباض الأصابع تدريجياً حسب قوة القبضة
            rest_pose = FINGER_KINEMATICS[0]
            finger_angles = rest_pose + predicted_force * (finger_angles - rest_pose)

        # 4. Afferent Sensory Feedback (LIF -> TENS / Vibrotactile)
        active_pressure = fsr_pressure if (fsr_pressure is not None and cmd_id > 0) else predicted_force
        haptic_out = self.haptic_encoder.step_control_frame(active_pressure, sub_steps=STEP_SIZE)

        gesture_label = "SAFE REJECT (Hold Open)" if cmd_id == -1 else GESTURE_NAMES.get(cmd_id, f"Gesture {cmd_id}")

        return {
            "command_id": int(cmd_id),
            "gesture_name": gesture_label,
            "grip_force": round(float(predicted_force), 3),
            "novelty_ratio": round(float(novelty_ratio), 3),
            "finger_angles": np.round(finger_angles, 3).tolist(),
            "haptic_tens_freq_hz": haptic_out["tens_freq_hz"],
            "haptic_pulse_width_us": haptic_out["tens_pulse_width_us"],
        }


def run_hardware_loop_demo():
    """
    محاكاة حية لتدفق البيانات من السوار بمعدل 200Hz (باكت كل 50ms)
    لتوضيح طريقة دمج الكود مع Serial / Bluetooth / ROS لزميل الهاردوير.
    """
    print("Initializing Closed-Loop Prosthetic AI Controller...")
    runner = ProstheticClosedLoopRunner()
    print(f"Controller loaded successfully on {DEVICE}! Enrolled classes: {sorted(runner.controller.slda.class_means.keys())}\n")

    rng = np.random.default_rng(42)
    # محاكاة 35 باكت (1.75 ثانية): أول 20 باكت لملء نافذة الـ 200 عينة، ثم 15 خطوة تحكم حية
    for step_idx in range(35):
        t0 = time.perf_counter()

        # استبدل هذا السطر بقراءة 10 عينات حقيقية من السنسور (Serial / BLE)
        simulated_packet = rng.normal(0.0, 0.05 if step_idx < 25 else 1.2, size=(STEP_SIZE, NUM_CHANNELS))

        control_output = runner.process_sensor_packet(simulated_packet)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0

        if control_output is not None:
            print(
                f"[Step {step_idx:02d} | {elapsed_ms:4.1f} ms] "
                f"Cmd: {control_output['command_id']:>2} ({control_output['gesture_name']:<24}) | "
                f"Force: {control_output['grip_force']:.2f} | d/τ: {control_output['novelty_ratio']:.2f} | "
                f"TENS: {control_output['haptic_tens_freq_hz']:>4.1f} Hz / {control_output['haptic_pulse_width_us']:>5.1f} µs"
            )


if __name__ == "__main__":
    run_hardware_loop_demo()