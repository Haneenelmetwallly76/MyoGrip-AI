import os
import torch
import torch.nn as nn
import torch.nn.functional as F
import numpy as np
import matplotlib.pyplot as plt

from config import EMBEDDING_DIM, NUM_CHANNELS, WINDOW_SIZE, FIGURES_DIR, DEVICE


# =====================================================================
# 1. Channel Attention Module (Focuses on important frequency/feature maps)
# =====================================================================
class ChannelAttention(nn.Module):
    def __init__(self, in_planes: int, ratio: int = 8):
        super(ChannelAttention, self).__init__()
        self.avg_pool = nn.AdaptiveAvgPool2d(1)
        self.max_pool = nn.AdaptiveMaxPool2d(1)

        self.fc1 = nn.Conv2d(in_planes, in_planes // ratio, 1, bias=False)
        self.relu = nn.ReLU()
        self.fc2 = nn.Conv2d(in_planes // ratio, in_planes, 1, bias=False)
        self.sigmoid = nn.Sigmoid()

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        avg_out = self.fc2(self.relu(self.fc1(self.avg_pool(x))))
        max_out = self.fc2(self.relu(self.fc1(self.max_pool(x))))
        return self.sigmoid(avg_out + max_out) * x


# =====================================================================
# 2. Spatial Attention Module (Focuses on relationships between sensors)
# =====================================================================
class SpatialAttention(nn.Module):
    def __init__(self, kernel_size: int = 3):
        super(SpatialAttention, self).__init__()
        self.conv = nn.Conv2d(2, 1, kernel_size, padding=kernel_size // 2, bias=False)
        self.sigmoid = nn.Sigmoid()

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        avg_out = torch.mean(x, dim=1, keepdim=True)
        max_out, _ = torch.max(x, dim=1, keepdim=True)
        out = torch.cat([avg_out, max_out], dim=1)
        return self.sigmoid(self.conv(out)) * x


# =====================================================================
# 3. Temporal Attention (Focuses on the most important time step)
# =====================================================================
class TemporalAttention(nn.Module):
    def __init__(self, hidden_size: int):
        super(TemporalAttention, self).__init__()
        self.attention = nn.Sequential(
            nn.Linear(hidden_size, hidden_size // 2),
            nn.Tanh(),
            nn.Linear(hidden_size // 2, 1),
        )
        self.last_attention_weights = None

    def forward(self, gru_output: torch.Tensor) -> torch.Tensor:
        attention_weights = F.softmax(self.attention(gru_output), dim=1)
        self.last_attention_weights = attention_weights.detach()
        return torch.sum(attention_weights * gru_output, dim=1)


# =====================================================================
# 4. Metric_ContinualNet (Multi-Scale + Circular CBAM + Bi-GRU + RMS Skip)
# =====================================================================
class Metric_ContinualNet(nn.Module):
    def __init__(
        self,
        embedding_dim: int = EMBEDDING_DIM,
        num_sensors: int = NUM_CHANNELS,
        window_size: int = WINDOW_SIZE,
    ):
        super(Metric_ContinualNet, self).__init__()
        self.num_sensors = num_sensors
        self.window_size = window_size

        # Multi-Scale Temporal Filtering (Fast MUAPs + Envelope)
        self.temp_fast = nn.Conv2d(1, 8, kernel_size=(1, 5), stride=(1, 2), padding=(0, 2))
        self.temp_slow = nn.Conv2d(1, 8, kernel_size=(1, 15), stride=(1, 2), padding=(0, 7))
        self.bn_temp = nn.BatchNorm2d(16)

        # Spatial Circular Depthwise-Separable Conv + CBAM
        self.depthwise = nn.Conv2d(16, 32, kernel_size=(3, 3), padding=0, groups=16)
        self.pointwise = nn.Conv2d(32, 32, kernel_size=1)
        self.bn_spat = nn.BatchNorm2d(32)

        self.ca = ChannelAttention(32)
        self.sa = SpatialAttention()

        self.pool = nn.MaxPool2d(kernel_size=(2, 4))
        self.dropout = nn.Dropout(0.3)

        pooled_sensors = max(1, num_sensors // 2)
        gru_input_dim = 32 * pooled_sensors

        # Bidirectional GRU (Captures Onset & Offset simultaneously)
        self.gru = nn.GRU(
            input_size=gru_input_dim,
            hidden_size=32,  # 32 * 2 directions = 64 features
            num_layers=2,
            batch_first=True,
            dropout=0.3,
            bidirectional=True,
        )
        self.temporal_attention = TemporalAttention(64)

        # LayerNorm in Embedding Head (Prevents Continual Learning Drift)
        self.embedding_head = nn.Sequential(
            nn.Linear(64, 64),
            nn.LayerNorm(64),
            nn.ReLU(),
            nn.Dropout(0.3),
            nn.Linear(64, embedding_dim),
        )

        # Physical Muscle Energy (RMS) Skip-Connection for Force Estimation
        self.regression_head = nn.Sequential(
            nn.Linear(64 + num_sensors, 32),
            nn.ReLU(),
            nn.Linear(32, 1),
            nn.Sigmoid(),
        )

    def forward(self, x: torch.Tensor, return_intermediate: bool = False):
        B, W, S = x.shape

        # حساب الطاقة الفيزيائية المباشرة (RMS) لكل قناة قبل الضغط العميق
        channel_rms = torch.sqrt(torch.mean(x ** 2, dim=1) + 1e-8)  # (B, S)

        x_img = x.permute(0, 2, 1).contiguous().unsqueeze(1)  # (B, 1, S, W)

        # Multi-scale temporal feature extraction
        t_fast = self.temp_fast(x_img)
        t_slow = self.temp_slow(x_img)
        x_feat = F.relu(self.bn_temp(torch.cat([t_fast, t_slow], dim=1)))

        # Circular padding across forearm armband channels
        x_feat = F.pad(x_feat, (1, 1, 0, 0), mode="constant", value=0)
        if S >= 3:
            x_feat = F.pad(x_feat, (0, 0, 1, 1), mode="circular")
        else:
            x_feat = F.pad(x_feat, (0, 0, 1, 1), mode="replicate")

        x_feat = self.depthwise(x_feat)
        x_feat = F.relu(self.bn_spat(self.pointwise(x_feat)))
        x_feat = self.ca(x_feat)
        x_feat = self.sa(x_feat)

        x_feat = self.pool(x_feat)
        x_feat = self.dropout(x_feat)

        B, C, S_new, T_new = x_feat.shape
        x_seq = x_feat.permute(0, 3, 1, 2).contiguous().view(B, T_new, C * S_new)

        gru_out, _ = self.gru(x_seq)
        features = self.temporal_attention(gru_out)  # (B, 64)

        embeddings = self.embedding_head(features)
        embeddings = F.normalize(embeddings, p=2, dim=1)

        # دمج الخصائص العميقة مع الطاقة العضلية الحقيقية لتوقع قوة القبضة
        force_input = torch.cat([features, channel_rms], dim=1)  # (B, 64 + S)
        force = self.regression_head(force_input)

        if return_intermediate:
            return embeddings, force, features
        return embeddings, force


# =====================================================================
# 5. Dark-Mode Neural Signal Flow Visualizer (For Evaluation / Reports)
# =====================================================================
def plot_neural_signal_flow(
    model: nn.Module,
    sample_window: np.ndarray,
    true_class: int,
    prototypes_dict: dict = None,
    gesture_names: list = None,
    save_path: str = None,
    show: bool = False,
):
    model.eval()
    device = next(model.parameters()).device

    if save_path is None:
        os.makedirs(FIGURES_DIR, exist_ok=True)
        save_path = os.path.join(FIGURES_DIR, "07_neural_architecture_flow.png")

    if gesture_names is None:
        gesture_names = ["Rest (0)", "Gesture 1", "Gesture 2", "Gesture 3", "Gesture 4", "Gesture 5"]

    layer_acts_dict = {}
    hooks = []

    def make_hook(layer_label):
        def hook_fn(m, inp, out):
            t_out = out[0] if isinstance(out, tuple) else out
            arr = t_out.detach().cpu().numpy()[0]
            if arr.ndim == 3:
                vec = np.mean(np.abs(arr), axis=(1, 2))
            elif arr.ndim == 2:
                vec = np.mean(np.abs(arr), axis=0)
            else:
                vec = np.abs(arr)
            layer_acts_dict[layer_label] = vec

        return hook_fn

    hooks.append(model.bn_temp.register_forward_hook(make_hook("Multi-Scale Conv\n(16 filters)")))
    hooks.append(model.bn_spat.register_forward_hook(make_hook("Circular DW-Conv\n(32 filters)")))
    hooks.append(model.sa.register_forward_hook(make_hook("CBAM Attention\n(32 maps)")))
    hooks.append(model.temporal_attention.register_forward_hook(make_hook("Bi-GRU + Attn\n(64 units)")))

    x_tensor = torch.tensor(sample_window[np.newaxis, :, :], dtype=torch.float32).to(device)
    with torch.no_grad():
        emb, force = model(x_tensor)

    for h in hooks:
        h.remove()

    emb_np = emb.detach().cpu().numpy()[0]
    force_val = float(force.detach().cpu().numpy().flatten()[0])
    layer_acts_dict["L2 Embedding\n(32-D Vector)"] = np.abs(emb_np)

    num_out = len(gesture_names)
    out_scores = np.zeros(num_out)
    if prototypes_dict is not None and len(prototypes_dict) > 0:
        for cls_id, proto in prototypes_dict.items():
            if cls_id < num_out:
                p_np = proto.detach().cpu().numpy() if torch.is_tensor(proto) else np.array(proto)
                p_np = p_np / (np.linalg.norm(p_np) + 1e-8)
                sim = float(np.dot(emb_np, p_np))
                out_scores[cls_id] = max(0.0, sim)
    else:
        out_scores[true_class] = 1.0

    fig = plt.figure(figsize=(17, 8.5), facecolor="#0b0f19")
    ax = fig.add_axes([0.02, 0.05, 0.96, 0.88], facecolor="#0b0f19")
    ax.set_xlim(-0.05, 1.13)
    ax.set_ylim(-0.08, 1.08)
    ax.axis("off")

    ax.text(
        0.53, 1.04,
        f"Metric_ContinualNet Real-Time Neural Activation Flow — Input: {gesture_names[true_class]}",
        color="white", fontsize=14, fontweight="bold", ha="center",
    )

    ch_y_positions = np.linspace(0.90, 0.10, 8)
    t_wave = np.linspace(-0.02, 0.18, sample_window.shape[0])

    for ch in range(8):
        y_center = ch_y_positions[ch]
        sig = sample_window[:, ch]
        sig_scaled = sig / (np.max(np.abs(sample_window)) + 1e-8) * 0.042
        ax.plot(t_wave, y_center + sig_scaled, color="#38bdf8", linewidth=0.9, alpha=0.9)
        ax.text(-0.045, y_center, f"ch{ch}", color="#94a3b8", fontsize=9, va="center", fontweight="bold")
        ax.plot([0.185, 0.23], [y_center, y_center], color="#475569", linewidth=0.8, alpha=0.6)

    layer_names = ["8 Electrodes"] + list(layer_acts_dict.keys()) + ["Stored Prototypes"]
    layer_x = np.linspace(0.24, 0.93, len(layer_names))

    layer_coords, layer_acts = [], []
    in_energy = np.sqrt(np.mean(sample_window ** 2, axis=0))
    in_energy = in_energy / (np.max(in_energy) + 1e-8)
    layer_coords.append(np.column_stack([np.full(8, layer_x[0]), ch_y_positions]))
    layer_acts.append(in_energy)

    for idx, (_, act_vec) in enumerate(layer_acts_dict.items(), start=1):
        n_show = min(28, len(act_vec))
        indices = np.linspace(0, len(act_vec) - 1, n_show, dtype=int)
        sub_act = act_vec[indices]
        sub_act = sub_act / (np.max(sub_act) + 1e-8)
        y_pos = np.linspace(0.93, 0.07, n_show)
        layer_coords.append(np.column_stack([np.full(n_show, layer_x[idx]), y_pos]))
        layer_acts.append(sub_act)

    out_y = np.linspace(0.85, 0.15, num_out)
    layer_coords.append(np.column_stack([np.full(num_out, layer_x[-1]), out_y]))
    layer_acts.append(out_scores)

    for l in range(len(layer_coords) - 1):
        c1, a1 = layer_coords[l], layer_acts[l]
        c2, a2 = layer_coords[l + 1], layer_acts[l + 1]
        weights = np.outer(a1, a2)
        thresh = np.percentile(weights, 65)
        for i in range(len(c1)):
            for j in range(len(c2)):
                w = weights[i, j]
                if w >= thresh and w > 0.15:
                    line_color = "#facc15" if (l == len(layer_coords) - 2 and j == np.argmax(a2)) else "#38bdf8"
                    ax.plot(
                        [c1[i, 0], c2[j, 0]], [c1[i, 1], c2[j, 1]],
                        color=line_color, alpha=min(0.45, w * 0.45), linewidth=0.6 + w * 0.9, zorder=1,
                    )

    for l, (coords, acts, l_name) in enumerate(zip(layer_coords, layer_acts, layer_names)):
        for i, ((x, y), a) in enumerate(zip(coords, acts)):
            if l == 0:
                color, size = "#f43f5e", 55
            elif l == len(layer_coords) - 1:
                is_winner = i == np.argmax(acts)
                color = "#facc15" if is_winner else "#334155"
                size = 135 if is_winner else 75
                ax.text(
                    x + 0.02, y, f"{gesture_names[i]}   {acts[i]:.2f}",
                    color="#facc15" if is_winner else "#64748b",
                    fontsize=10, fontweight="bold" if is_winner else "normal", va="center",
                )
            else:
                color = plt.cm.plasma(0.25 + 0.75 * a)
                size = 18 + 38 * a
            ax.scatter(
                x, y, s=size, color=color, edgecolors="white" if a > 0.8 else "none",
                linewidth=0.6, alpha=0.35 + 0.65 * a, zorder=3,
            )
        ax.text(layer_x[l], -0.03, l_name, color="#cbd5e1", fontsize=9, ha="center", va="top", fontweight="bold")

    ax.text(
        0.93, 0.96, f"Grip Force Output: {force_val * 100:.1f}%",
        color="#4ade80", fontsize=11, fontweight="bold", ha="center",
        bbox=dict(boxstyle="round,pad=0.4", facecolor="#1e293b", edgecolor="#4ade80"),
    )

    plt.savefig(save_path, dpi=300, facecolor="#0b0f19")
    if show:
        plt.show()
    plt.close(fig)


# =====================================================================
# 6. Architecture Verification (Runs only when executed directly)
# =====================================================================
if __name__ == "__main__":
    test_net = Metric_ContinualNet().to(DEVICE)
    total_params = sum(p.numel() for p in test_net.parameters())
    trainable_params = sum(p.numel() for p in test_net.parameters() if p.requires_grad)
    model_size_kb = (total_params * 4) / 1024.0

    dummy_x = torch.randn(2, WINDOW_SIZE, NUM_CHANNELS).to(DEVICE)
    emb, frc, feat = test_net(dummy_x, return_intermediate=True)

    print(f"Metric_ContinualNet Verified on {DEVICE}!")
    print(f"  Total Parameters  : {total_params:,} (Trainable: {trainable_params:,})")
    print(f"  Model Memory Size : {model_size_kb:.2f} KB ({model_size_kb / 1024:.3f} MB)")
    print(f"  Output Shapes     : Embedding={tuple(emb.shape)}, Force={tuple(frc.shape)}, Intermediate={tuple(feat.shape)}")