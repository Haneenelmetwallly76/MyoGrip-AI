import copy
import time
from itertools import cycle
import numpy as np
import torch
import torch.nn as nn
import torch.nn.functional as F
import torch.optim as optim

from config import (
    EMBEDDING_DIM,
    NUM_CHANNELS,
    WINDOW_SIZE,
    SLDA_SHRINKAGE,
    DEVICE,
)
from core.architecture import Metric_ContinualNet


# ==============================================================================
# 1. Exact Incremental Streaming Linear Discriminant Analysis (Deep SLDA)
# ==============================================================================
class StreamingLDA:
    """
    Exact Incremental Deep SLDA (Zero-Backpropagation Edge Classifier).
    Updates class means and pooled covariance matrix via Chan's parallel formula.
    """

    def __init__(
        self,
        input_dim: int = EMBEDDING_DIM,
        shrinkage_param: float = SLDA_SHRINKAGE,
        temperature: float = 1.0,
        device: torch.device = DEVICE,
    ):
        self.input_dim = input_dim
        self.shrinkage_param = shrinkage_param
        self.temperature = temperature
        self.device = device
        self.class_means = {}
        self.class_counts = {}
        self.scatter_matrix = torch.zeros((input_dim, input_dim), device=device)
        self.total_samples = 0
        self.precision_matrix = None

    def _update_scatter(self, features: torch.Tensor, labels: torch.Tensor):
        for c_tensor in torch.unique(labels):
            c = int(c_tensor.item())
            cls_feats = features[labels == c]
            n_b = cls_feats.size(0)
            if n_b == 0:
                continue

            batch_mean = cls_feats.mean(dim=0)
            centered_b = cls_feats - batch_mean
            scatter_b = torch.matmul(centered_b.T, centered_b)

            if c not in self.class_means:
                self.class_means[c] = batch_mean
                self.class_counts[c] = n_b
                self.scatter_matrix += scatter_b
            else:
                n_a = self.class_counts[c]
                mean_a = self.class_means[c]
                delta = batch_mean - mean_a
                self.scatter_matrix += scatter_b + (n_a * n_b / (n_a + n_b)) * torch.outer(delta, delta)
                self.class_means[c] = (mean_a * n_a + batch_mean * n_b) / (n_a + n_b)
                self.class_counts[c] = n_a + n_b

            self.total_samples += n_b
        self._compute_precision_matrix()

    def _compute_precision_matrix(self):
        k = len(self.class_means)
        if k == 0 or self.total_samples <= k:
            return
        cov = self.scatter_matrix / max(1, (self.total_samples - k))
        eye = torch.eye(self.input_dim, device=self.device)
        cov_shrunk = (1.0 - self.shrinkage_param) * cov + self.shrinkage_param * eye
        self.precision_matrix = torch.linalg.inv(cov_shrunk)

    def fit_base(self, dataloader, backbone: nn.Module):
        backbone.eval()
        with torch.no_grad():
            for x, y in dataloader:
                feats, _ = backbone(x.to(self.device))
                self._update_scatter(feats, y.to(self.device))

    def stream_new_data(self, dataloader, backbone: nn.Module):
        backbone.eval()
        with torch.no_grad():
            for x, y in dataloader:
                feats, _ = backbone(x.to(self.device))
                self._update_scatter(feats, y.to(self.device))

    def predict(self, features: torch.Tensor):
        classes = sorted(self.class_means.keys())
        M = torch.stack([self.class_means[c] for c in classes])  # (K, D)
        W = torch.matmul(self.precision_matrix, M.T)             # (D, K)
        b = -0.5 * torch.sum(M * torch.matmul(M, self.precision_matrix), dim=1)
        scores = (torch.matmul(features, W) + b) / self.temperature
        max_scores, preds_idx = torch.max(scores, dim=1)
        preds = torch.tensor([classes[i] for i in preds_idx.cpu().tolist()], device=self.device)
        return preds, max_scores


# ==============================================================================
# 2. Autonomous Unsupervised Deep CORAL Self-Healing (Domain Shift Compensation)
# ==============================================================================
def compute_coral_loss(source_feats: torch.Tensor, target_feats: torch.Tensor) -> torch.Tensor:
    """مواءمة مصفوفة التباين المشترك بين الجلسة المرجعية والجلسة الحالية بدون تسميات."""
    d = source_feats.size(1)
    ns, nt = source_feats.size(0), target_feats.size(0)
    if ns <= 1 or nt <= 1:
        return torch.tensor(0.0, device=source_feats.device)

    src_centered = source_feats - source_feats.mean(dim=0, keepdim=True)
    tgt_centered = target_feats - target_feats.mean(dim=0, keepdim=True)

    cov_s = torch.matmul(src_centered.T, src_centered) / (ns - 1)
    cov_t = torch.matmul(tgt_centered.T, tgt_centered) / (nt - 1)

    loss = torch.mean((cov_s - cov_t) ** 2) / (4.0 * d * d)
    return loss


def adapt_backbone_coral(
    base_backbone: nn.Module,
    source_loader,
    target_loader,
    epochs: int = 12,
    lambda_coral: float = 15.0,
    lr: float = 5e-5,
    device: torch.device = DEVICE,
) -> nn.Module:
    """تكييف ذاتي غير خاضع للإشراف لتعويض دوران السوار أو تغيّر مقاومة الجلد."""
    adapted = copy.deepcopy(base_backbone).to(device)
    for mod in [adapted.temp_fast, adapted.temp_slow, adapted.depthwise, adapted.pointwise]:
        for p in mod.parameters():
            p.requires_grad = False

    optimizer = optim.AdamW(filter(lambda p: p.requires_grad, adapted.parameters()), lr=lr, weight_decay=1e-4)
    criterion_anchor = nn.MSELoss()

    for _ in range(epochs):
        adapted.train()
        src_cycle = cycle(source_loader)
        for x_tgt, _ in target_loader:
            x_tgt = x_tgt.to(device)
            x_src, _ = next(src_cycle)
            x_src = x_src.to(device)

            emb_src, _ = adapted(x_src)
            emb_tgt, _ = adapted(x_tgt)
            with torch.no_grad():
                ref_src, _ = base_backbone(x_src)

            loss_c = compute_coral_loss(emb_src, emb_tgt)
            loss_a = criterion_anchor(emb_src, ref_src)
            loss = (lambda_coral * loss_c) + loss_a

            optimizer.zero_grad()
            loss.backward()
            torch.nn.utils.clip_grad_norm_(adapted.parameters(), max_norm=1.0)
            optimizer.step()

    adapted.eval()
    return adapted


# ==============================================================================
# 3. Anchor-Protected Incremental Fine-Tuning (Offline Comparison Reference)
# ==============================================================================
def incremental_finetune(
    base_model: nn.Module,
    novel_loader,
    base_loader,
    epochs: int = 25,
    lr: float = 1.5e-4,
    lambda_anchor: float = 60.0,
    device: torch.device = DEVICE,
):
    from pipelines.train_helpers import SupConLoss, augment_emg_batch  # fallback if needed
    anchor_model = copy.deepcopy(base_model).eval()
    for p in anchor_model.parameters():
        p.requires_grad = False

    model = copy.deepcopy(base_model)
    for mod in [model.temp_fast, model.temp_slow, model.depthwise, model.pointwise]:
        for p in mod.parameters():
            p.requires_grad = False

    optimizer = optim.AdamW(filter(lambda p: p.requires_grad, model.parameters()), lr=lr, weight_decay=1e-3)
    criterion_anchor = nn.MSELoss()

    for _ in range(epochs):
        model.train()
        base_cycle = cycle(base_loader)
        for x_nov, y_nov in novel_loader:
            x_nov, y_nov = x_nov.to(device), y_nov.to(device)
            x_bas, _ = next(base_cycle)
            x_bas = x_bas.to(device)

            B, _, C = x_nov.shape
            gain1 = torch.empty(B, 1, C, device=device).uniform_(0.8, 1.2)
            gain2 = torch.empty(B, 1, C, device=device).uniform_(0.8, 1.2)
            v1 = x_nov * gain1 + torch.randn_like(x_nov) * 0.02
            v2 = x_nov * gain2 + torch.randn_like(x_nov) * 0.02

            embs_nov, _ = model(torch.cat([v1, v2], dim=0))
            dual_lbl = torch.cat([y_nov, y_nov], dim=0).view(-1, 1)
            mask = torch.eq(dual_lbl, dual_lbl.T).float()
            logits = torch.matmul(embs_nov, embs_nov.T) / 0.07
            logits = logits - torch.max(logits, dim=1, keepdim=True)[0].detach()
            logits_mask = torch.ones_like(mask) - torch.eye(mask.size(0), device=device)
            mask = mask * logits_mask
            log_prob = logits - torch.log((torch.exp(logits) * logits_mask).sum(1, keepdim=True) + 1e-9)
            loss_novel = -((mask * log_prob).sum(1) / (mask.sum(1) + 1e-9)).mean()

            if lambda_anchor > 0:
                embs_cur_base, _ = model(x_bas)
                with torch.no_grad():
                    embs_anc_base, _ = anchor_model(x_bas)
                loss = loss_novel + (lambda_anchor * criterion_anchor(embs_cur_base, embs_anc_base))
            else:
                loss = loss_novel

            optimizer.zero_grad()
            loss.backward()
            torch.nn.utils.clip_grad_norm_(model.parameters(), max_norm=1.0)
            optimizer.step()

    model.eval()
    all_protos = {}
    for loader, cls_list in [(base_loader, [0, 1, 2]), (novel_loader, [3, 4, 5])]:
        embs_l, lbls_l = [], []
        with torch.no_grad():
            for x, y in loader:
                e, _ = model(x.to(device))
                embs_l.append(e)
                lbls_l.append(y.to(device))
        embs_cat = torch.cat(embs_l)
        lbls_cat = torch.cat(lbls_l)
        for c in cls_list:
            if torch.any(lbls_cat == c):
                all_protos[c] = F.normalize(embs_cat[lbls_cat == c].mean(dim=0), p=2, dim=0)

    return model, all_protos

# ==============================================================================
# 3b. MC Dropout Epistemic Uncertainty Estimation (Tier 3 Secondary Safety Gate)
# ==============================================================================
def enable_dropout_only(model: nn.Module):
    """إبقاء BatchNorm في وضع التقييم مع تفعيل طبقات Dropout لأخذ عينات مونت كارلو."""
    model.eval()
    for m in model.modules():
        if isinstance(m, nn.Dropout):
            m.train()


def mc_dropout_uncertainty_eval(
    model: nn.Module,
    slda_clf: StreamingLDA,
    dataloader,
    num_passes: int = 20,
    device: torch.device = DEVICE,
) -> dict:
    """
    تشغيل T تمريرة عشوائية مع MC Dropout + Deep SLDA لحساب عدم اليقين الإدراكي
    (Variation Ratio & Predictive Entropy) للقرارات المترددة.
    """
    enable_dropout_only(model)
    classes = sorted(slda_clf.class_means.keys())
    M = torch.stack([slda_clf.class_means[c] for c in classes])
    W = torch.matmul(slda_clf.precision_matrix, M.T)
    b = -0.5 * torch.sum(M * torch.matmul(M, slda_clf.precision_matrix), dim=1)

    all_final_preds, all_labels = [], []
    all_var_ratios, all_entropies = [], []

    with torch.no_grad():
        for inputs, labels in dataloader:
            inputs = inputs.to(device)
            B = inputs.size(0)

            pass_preds = torch.zeros((num_passes, B), dtype=torch.long, device=device)
            pass_probs = torch.zeros((num_passes, B, len(classes)), dtype=torch.float32, device=device)

            for p in range(num_passes):
                feats, _ = model(inputs)
                scores = (torch.matmul(feats, W) + b) / slda_clf.temperature
                probs = F.softmax(scores, dim=1)
                preds_idx = torch.argmax(probs, dim=1)

                pass_probs[p] = probs
                pass_preds[p] = torch.tensor([classes[i] for i in preds_idx.cpu().tolist()], device=device)

            mode_res = torch.mode(pass_preds, dim=0)
            final_pred = mode_res.values
            mode_counts = (pass_preds == final_pred.unsqueeze(0)).sum(dim=0).float()
            var_ratio = 1.0 - (mode_counts / float(num_passes))

            mean_probs = pass_probs.mean(dim=0)
            entropy = -torch.sum(mean_probs * torch.log(mean_probs + 1e-8), dim=1)

            all_final_preds.extend(final_pred.cpu().numpy().tolist())
            all_labels.extend(labels.numpy().tolist())
            all_var_ratios.extend(var_ratio.cpu().numpy().tolist())
            all_entropies.extend(entropy.cpu().numpy().tolist())

    model.eval()
    return {
        "preds": np.array(all_final_preds),
        "labels": np.array(all_labels),
        "var_ratio": np.array(all_var_ratios),
        "entropy": np.array(all_entropies),
    }
    
    
# ==============================================================================
# 4. Unified 3-Tier Prosthetic AI Controller (Edge Real-Time Inference & Enrollment)
# ==============================================================================
class ProstheticAIController:
    """
    المتحكم الموحد ثلاثي الطبقات للتشغيل اللحظي على الهاردوير:
    - Tier 1: استخراج الميزات العميقة وتقدير قوة القبضة النسبية.
    - Tier 2: التعلّم المستمر اللحظي بدون إعادة تدريب (Streaming SLDA).
    - Tier 3: بوابة الرفض الآمن (Mahalanobis Open-Set Gate) لحجب الحركات المجهولة.
    """

    def __init__(
        self,
        backbone: nn.Module,
        input_dim: int = EMBEDDING_DIM,
        shrinkage: float = SLDA_SHRINKAGE,
        force_ref: float = 1.86,
        device: torch.device = DEVICE,
    ):
        self.backbone = copy.deepcopy(backbone).to(device).eval()
        self.device = device
        self.force_ref = force_ref

        self.slda = StreamingLDA(
            input_dim=input_dim, shrinkage_param=shrinkage, temperature=1.0, device=device
        )
        self.class_radii = {}
        self.rest_rms_floor = 0.25

        self.pred_buffer = []
        self.current_state = 0

    def _compute_maha_and_scores(self, features: torch.Tensor):
        classes = sorted(self.slda.class_means.keys())
        M = torch.stack([self.slda.class_means[c] for c in classes])      # (K, D)
        prec = self.slda.precision_matrix                                  # (D, D)
        W = torch.matmul(prec, M.T)                                        # (D, K)
        b = -0.5 * torch.sum(M * torch.matmul(M, prec), dim=1)             # (K,)
        scores = torch.matmul(features, W) + b                             # (B, K)

        z_prec_z = torch.sum(torch.matmul(features, prec) * features, dim=1, keepdim=True)
        maha_sq = torch.clamp(z_prec_z - 2.0 * scores, min=0.0)
        return torch.sqrt(maha_sq), scores, classes

    def _calibrate_class_radii(self, loader, std_multiplier: float = 2.0):
        self.backbone.eval()
        class_dists = {c: [] for c in self.slda.class_means.keys() if c > 0}
        classes = sorted(self.slda.class_means.keys())

        with torch.no_grad():
            for x, y in loader:
                feats, _ = self.backbone(x.to(self.device))
                maha_d, _, _ = self._compute_maha_and_scores(feats)
                for i, lbl in enumerate(y.numpy().tolist()):
                    if lbl in class_dists:
                        c_idx = classes.index(lbl)
                        class_dists[lbl].append(float(maha_d[i, c_idx].item()))

        for c, dists in class_dists.items():
            if len(dists) > 2:
                self.class_radii[c] = float(np.mean(dists) + std_multiplier * np.std(dists))

    def initialize_base_skills(self, base_train_loader, X_rest_samples: np.ndarray):
        self.slda.fit_base(base_train_loader, self.backbone)
        self.rest_rms_floor = float(np.percentile(np.sqrt(np.mean(X_rest_samples ** 2, axis=(1, 2))), 90))
        self._calibrate_class_radii(base_train_loader, std_multiplier=2.0)

    def enroll_live_gesture(self, windows_np: np.ndarray, labels_np: np.ndarray, std_multiplier: float = 3.1) -> float:
        """تسجيل حركة جديدة للمريض لحظياً على الهاردوير في أقل من 20 مللي ثانية."""
        t0 = time.perf_counter()
        ds = torch.utils.data.TensorDataset(
            torch.tensor(windows_np, dtype=torch.float32),
            torch.tensor(labels_np, dtype=torch.long),
        )
        loader = torch.utils.data.DataLoader(ds, batch_size=32, shuffle=False)
        self.slda.stream_new_data(loader, self.backbone)
        self._calibrate_class_radii(loader, std_multiplier=std_multiplier)

        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        self.pred_buffer.clear()
        return elapsed_ms

    def step_inference(self, window_np: np.ndarray):
        """
        خطوة الاستدلال اللحظي لنافذة sEMG واحدة (~5 ms).
        Returns:
            command (int): رقم الحركة (0..5) أو (-1) للرفض الآمن.
            safe_force (float): قوة القبضة المعايرة [0..1].
            novelty_ratio (float): نسبة مسافة ماهالانوبيس (d_c / tau_c).
        """
        self.backbone.eval()
        win_rms = float(np.sqrt(np.mean(window_np ** 2)))
        x_t = torch.tensor(window_np[np.newaxis, :, :], dtype=torch.float32).to(self.device)

        if win_rms < self.rest_rms_floor * 0.85:
            self.pred_buffer.clear()
            self.current_state = 0
            return 0, 0.0, 0.0

        with torch.no_grad():
            feats, frc = self.backbone(x_t)
            maha_d, scores, classes = self._compute_maha_and_scores(feats)
            probs = F.softmax(scores / self.slda.temperature, dim=1)
            idx = int(torch.argmax(probs, dim=1).item())
            winner_cls = classes[idx]
            raw_maha = float(maha_d[0, idx].item())
            raw_force = float(frc.item())

        radius_c = self.class_radii.get(winner_cls, 8.0)
        norm_novelty_ratio = raw_maha / max(radius_c, 1e-6)

        if winner_cls > 0 and norm_novelty_ratio > 1.0:
            self.pred_buffer.clear()
            self.current_state = 0
            return -1, 0.0, norm_novelty_ratio

        # 2-Step Confirmation Hysteresis لمنع اهتزاز المحركات
        self.pred_buffer.append(winner_cls)
        if len(self.pred_buffer) > 2:
            self.pred_buffer.pop(0)
        if len(self.pred_buffer) == 2 and self.pred_buffer[-1] == self.pred_buffer[-2]:
            self.current_state = self.pred_buffer[-1]
        elif len(self.pred_buffer) == 1:
            self.current_state = winner_cls

        safe_force = raw_force if self.current_state > 0 else 0.0
        return self.current_state, safe_force, norm_novelty_ratio

    def save_checkpoint(self, save_path: str):
        """حفظ كامل حالة المتحكم المعاير لرفعه على GitHub وتشغيله على الهاردوير."""
        torch.save(
            {
                "backbone_state_dict": self.backbone.state_dict(),
                "slda_class_means": {k: v.cpu() for k, v in self.slda.class_means.items()},
                "slda_precision_matrix": self.slda.precision_matrix.cpu(),
                "class_radii": self.class_radii,
                "rest_rms_floor": self.rest_rms_floor,
                "force_scale_ref": self.force_ref,
            },
            save_path,
        )

    @classmethod
    def from_checkpoint(cls, ckpt_path: str, device: torch.device = DEVICE) -> "ProstheticAIController":
        """تحميل المتحكم المعاير بالكامل في خطوة واحدة على جهاز الهاردوير."""
        ckpt = torch.load(ckpt_path, map_location=device)
        backbone = Metric_ContinualNet(
            embedding_dim=EMBEDDING_DIM, num_sensors=NUM_CHANNELS, window_size=WINDOW_SIZE
        ).to(device)
        backbone.load_state_dict(ckpt["backbone_state_dict"])

        controller = cls(
            backbone=backbone,
            input_dim=EMBEDDING_DIM,
            shrinkage=SLDA_SHRINKAGE,
            force_ref=ckpt.get("force_scale_ref", 1.86),
            device=device,
        )
        controller.slda.class_means = {k: v.to(device) for k, v in ckpt["slda_class_means"].items()}
        controller.slda.precision_matrix = ckpt["slda_precision_matrix"].to(device)
        controller.class_radii = ckpt.get("class_radii", {})
        controller.rest_rms_floor = ckpt.get("rest_rms_floor", 0.25)
        return controller