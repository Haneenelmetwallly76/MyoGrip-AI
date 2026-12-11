import numpy as np


class LIFSensoryEncoder:
    """
    محوّل التغذية الراجعة الحسية (Biophysical Leaky Integrate-and-Fire Encoder):
    يحوّل قوة القبضة الآمنة [0, 1] أو قراءة حساس الضغط (FSR) إلى نبضات تحفيز عصبي
    ومعاملات التحفيز الكهربائي عبر الجلد (TENS Frequency Hz & Pulse Width µs).
    """

    def __init__(
        self,
        dt_ms: float = 5.0,
        tau_m: float = 20.0,
        v_rest: float = -65.0,
        v_th: float = -50.0,
        v_reset: float = -70.0,
        r_m: float = 10.0,
        i_base: float = 1.55,
        i_gain: float = 2.45,
        t_ref_ms: float = 5.0,
    ):
        self.dt = dt_ms
        self.tau_m = tau_m
        self.v_rest = v_rest
        self.v_th = v_th
        self.v_reset = v_reset
        self.r_m = r_m
        self.i_base = i_base
        self.i_gain = i_gain
        self.t_ref = t_ref_ms

        self.v = v_rest
        self.ref_timer = 0.0
        self.rate_hz = 0.0

    def reset(self):
        """إعادة ضبط جهد الغشاء العصبي ومعدل النبضات إلى وضع السكون."""
        self.v = self.v_rest
        self.ref_timer = 0.0
        self.rate_hz = 0.0

    def step(self, safe_force: float):
        """
        خطوة تكامل واحدة زمنها 5ms (متزامنة مع تردد 200Hz).
        Returns:
            membrane_v (float): جهد الغشاء العصبي بالملي فولت (mV)
            spike (int): 1 عند إطلاق نبضة تحفيز، 0 خلاف ذلك
            tens_freq_hz (float): تردد التحفيز الحسي بالهرتز (Hz)
            tens_pw_us (float): عرض النبضة بالميكروثانية (µs) [60 - 250 us]
        """
        f_clamped = float(np.clip(safe_force, 0.0, 1.0))

        # حجب التحفيز تماماً أثناء السكون أو الرفض الآمن (SAFE REJECT)
        if f_clamped <= 0.03:
            i_in = 0.0
            tens_pw_us = 0.0
        else:
            i_in = self.i_base + self.i_gain * f_clamped
            tens_pw_us = 60.0 + 190.0 * f_clamped

        spike = 0
        if self.ref_timer > 0.0:
            self.ref_timer -= self.dt
            self.v = self.v_reset
        else:
            dv = (self.dt / self.tau_m) * (-(self.v - self.v_rest) + self.r_m * i_in)
            self.v += dv
            if self.v >= self.v_th:
                spike = 1
                self.v = self.v_reset
                self.ref_timer = self.t_ref

        # تقدير معدل الإطلاق اللحظي بمرشح أسي متحرك
        inst_freq = (1000.0 / self.dt) if spike == 1 else 0.0
        alpha = self.dt / 120.0
        self.rate_hz = (1.0 - alpha) * self.rate_hz + alpha * inst_freq

        return self.v, spike, self.rate_hz, tens_pw_us

    def step_control_frame(self, safe_force: float, sub_steps: int = 10) -> dict:
        """
        تنفيذ دورة تحكم كاملة (50ms = 10 خطوات × 5ms) وإرجاع ملخص جاهز للهاردوير.
        """
        spikes_count = 0
        last_v, last_freq, last_pw = self.v, self.rate_hz, 0.0
        for _ in range(sub_steps):
            last_v, spk, last_freq, last_pw = self.step(safe_force)
            spikes_count += spk

        return {
            "membrane_v_mv": round(last_v, 2),
            "spikes_in_frame": spikes_count,
            "tens_freq_hz": round(last_freq, 1),
            "tens_pulse_width_us": round(last_pw, 1),
        }