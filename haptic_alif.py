import numpy as np


class ALIFSensoryEncoder:
    """
    Biophysical Adaptive Leaky Integrate-and-Fire (ALIF) Sensory Encoder.

    Converts safety-gated grip force [0, 1] or normalized fingertip FSR pressure
    into neuromorphic spike events and Transcutaneous Electrical Nerve Stimulation
    (TENS) parameters (frequency in Hz and pulse width in microseconds), using an
    adaptive firing threshold to prevent sensory fatigue during sustained grasps.
    """

    def __init__(
        self,
        dt_ms: float = 5.0,
        tau_m: float = 20.0,
        tau_a: float = 200.0,
        v_rest: float = -65.0,
        v_th: float = -50.0,
        v_reset: float = -70.0,
        r_m: float = 10.0,
        i_base: float = 1.55,
        i_gain: float = 2.45,
        t_ref_ms: float = 5.0,
        delta_theta: float = 2.0,
    ):
        self.dt = dt_ms
        self.tau_m = tau_m
        self.tau_a = tau_a
        self.v_rest = v_rest
        self.v_th_0 = v_th
        self.v_reset = v_reset
        self.r_m = r_m
        self.i_base = i_base
        self.i_gain = i_gain
        self.t_ref = t_ref_ms
        self.delta_theta = delta_theta

        self.v = v_rest
        self.theta = 0.0
        self.ref_timer = 0.0
        self.rate_hz = 0.0

    @property
    def v_th_eff(self) -> float:
        """Current effective adaptive firing threshold in millivolts (mV)."""
        return self.v_th_0 + self.theta

    def reset(self):
        """Reset membrane potential, adaptation state, refractory timer, and firing rate."""
        self.v = self.v_rest
        self.theta = 0.0
        self.ref_timer = 0.0
        self.rate_hz = 0.0

    def step(self, safe_force: float):
        """
        Execute a single 5 ms discrete integration step (synchronized with 200 Hz).

        Args:
            safe_force (float): Safety-gated grip force or normalized FSR reading in [0, 1].

        Returns:
            tuple:
                membrane_v (float): Membrane potential in mV.
                spike (int): 1 if a stimulation spike is emitted, 0 otherwise.
                tens_freq_hz (float): Smoothed TENS firing frequency in Hz.
                tens_pw_us (float): TENS pulse width in microseconds (0 or 60-250 us).
        """
        f_clamped = float(np.clip(safe_force, 0.0, 1.0))

        # Enforce complete stimulation lockout during Rest or SAFE REJECT
        if f_clamped <= 0.03:
            i_in = 0.0
            tens_pw_us = 0.0
        else:
            i_in = self.i_base + self.i_gain * f_clamped
            tens_pw_us = 60.0 + 190.0 * f_clamped

        v_th_current = self.v_th_0 + self.theta
        spike = 0

        if self.ref_timer > 0.0:
            self.ref_timer = max(0.0, self.ref_timer - self.dt)
            self.v = self.v_reset
        else:
            dv = (self.dt / self.tau_m) * (-(self.v - self.v_rest) + self.r_m * i_in)
            self.v += dv
            if self.v >= v_th_current:
                spike = 1
                self.v = self.v_reset
                self.ref_timer = self.t_ref

        # Update adaptive threshold offset (exponential decay + post-spike increment)
        self.theta = (1.0 - self.dt / self.tau_a) * self.theta + self.delta_theta * spike

        # Estimate instantaneous firing rate via exponential moving average
        inst_freq = (1000.0 / self.dt) if spike == 1 else 0.0
        alpha = self.dt / 120.0
        self.rate_hz = (1.0 - alpha) * self.rate_hz + alpha * inst_freq

        return self.v, spike, self.rate_hz, tens_pw_us

    def step_control_frame(self, safe_force: float, sub_steps: int = 10) -> dict:
        """
        Execute one full 50 ms control frame (10 sub-steps x 5 ms) and return a
        hardware-ready TENS summary payload.
        """
        spikes_count = 0
        last_v, last_freq, last_pw = self.v, self.rate_hz, 0.0
        for _ in range(sub_steps):
            last_v, spk, last_freq, last_pw = self.step(safe_force)
            spikes_count += spk

        return {
            "membrane_v_mv": round(last_v, 2),
            "adaptive_threshold_mv": round(self.v_th_eff, 2),
            "spikes_in_frame": spikes_count,
            "tens_freq_hz": round(last_freq, 1),
            "tens_pulse_width_us": round(last_pw, 1),
        }


# Backward-compatible alias for existing notebook imports
LIFSensoryEncoder = ALIFSensoryEncoder


class ALIF_Encoder:
    """
    Compatibility wrapper for ai_service/app.py that accepts base_threshold
    and returns a single binary spike (int) until app.py migrates directly
    to ALIFSensoryEncoder.step_control_frame.
    """

    def __init__(self, base_threshold: float = 0.5, **kwargs):
        self.base_threshold = base_threshold
        self.encoder = ALIFSensoryEncoder(**kwargs)

    def reset(self):
        self.encoder.reset()

    def step(self, safe_force: float) -> int:
        _, spike, _, _ = self.encoder.step(safe_force)
        return spike
