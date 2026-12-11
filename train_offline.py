import os
import sys
import time
import copy
import numpy as np
import torch
import torch.nn as nn
import torch.nn.functional as F
import torch.optim as optim
from torch.optim.lr_scheduler import ReduceLROnPlateau
from sklearn.metrics import balanced_accuracy_score, f1_score, mean_absolute_error, mean_squared_error, r2_score
import matplotlib.pyplot as plt

# إضافة المسار الرئيسي للمشروع
ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

from config import (
    ARTIFACTS_DIR,
    FIGURES_DIR,
    EMBEDDING_DIM,
    NUM_CHANNELS,
    WINDOW_SIZE,
    DEVICE,
    SEED,
)
from utils import (
    ensure_dirs,
    set_seed,
    majority_vote_smooth,
    compute_calibrated_force,
    extract_class_prototypes,
)
from core.dataset_handler import load_processed_dataset
from core.architecture import Metric_ContinualNet, plot_neural_signal_flow


# ==============================================================================
# 1. Supervised Contrastive Loss (Two-View SupCon)
# ==============================================================================
class SupConLoss(nn.Module):
    def __init__(self, temperature: float = 0.07):
        super(SupConLoss, self).__init__()
        self.temperature = temperature

    def forward(self, features: torch.Tensor, labels: torch.Tensor) -> torch.Tensor:
        device = features.device
        features = F.normalize(features, p=2, dim=1)
        batch_size = features.shape[0]
        labels = labels.contiguous().view(-1, 1)

        mask = torch.eq(labels, labels.T).float().to(device)
        anchor_dot_contrast = torch.div(torch.matmul(features, features.T), self.temperature)

        logits_max, _ = torch.max(anchor_dot_contrast, dim=1, keepdim=True)
        logits = anchor_dot_contrast - logits_max.detach()

        logits_mask = torch.scatter(
            torch.ones_like(mask),
            1,
            torch.arange(batch_size, device=device).view(-1, 1),
            0,
        )
        mask = mask * logits_mask

        exp_logits = torch.exp(logits) * logits_mask
        log_prob = logits - torch.log(exp_logits.sum(1, keepdim=True) + 1e-9)

        mean_log_prob_pos = (mask * log_prob).sum(1) / (mask.sum(1) + 1e-9)
        loss = -mean_log_prob_pos

        valid_mask = mask.sum(1) > 0
        return loss[valid_mask].mean() if valid_mask.sum() > 0 else loss.mean()


# ==============================================================================
# 2. Physics-Informed sEMG Data Augmentation
# ==============================================================================
def augment_emg_batch(inputs: torch.Tensor) -> torch.Tensor:
    """محاكاة تغيّر مقاومة الجلد، ضوضاء السنسور، وتأخر الاستجابة اللحظي (±25ms)."""
    B, _, C = inputs.shape
    gain_scale = torch.empty(B, 1, C, device=inputs.device).uniform_(0.8, 1.2)
    aug = inputs * gain_scale
    aug = aug + torch.randn_like(aug) * 0.02

    shift = int(torch.randint(-5, 6, (1,)).item())
    if shift != 0:
        aug = torch.roll(aug, shifts=shift, dims=1)
    return aug


# ==============================================================================
# 3. Validation & Evaluation Helpers
# ==============================================================================
def calculate_val_metrics(model: nn.Module, val_loader, device: torch.device):
    model.eval()
    all_embs, all_labels = [], []
    with torch.no_grad():
        for x, y in val_loader:
            embs, _ = model(x.to(device))
            all_embs.append(embs.cpu())
            all_labels.append(y.cpu())

    all_embs = torch.cat(all_embs)
    all_labels = torch.cat(all_labels)

    unique_labels = torch.unique(all_labels)
    protos = torch.stack([all_embs[all_labels == lbl].mean(0) for lbl in unique_labels])
    protos = F.normalize(protos, p=2, dim=1)

    dists = torch.cdist(all_embs, protos)
    preds = unique_labels[dists.argmin(1)]

    overall_acc = (preds == all_labels).float().mean().item() * 100.0
    bal_acc = balanced_accuracy_score(all_labels.numpy(), preds.numpy()) * 100.0
    return overall_acc, bal_acc


def train_metric_learning(
    model: nn.Module,
    train_loader,
    val_loader,
    force_scale_ref: float,
    epochs: int = 30,
    lr: float = 0.001,
    device: torch.device = DEVICE,
    patience: int = 7,
    stage_name: str = "Training",
):
    criterion_metric = SupConLoss(temperature=0.07)
    criterion_reg = nn.MSELoss()

    optimizer = optim.AdamW(model.parameters(), lr=lr, weight_decay=1e-3)
    scheduler = ReduceLROnPlateau(optimizer, mode="min", factor=0.5, patience=4)

    print("\n" + "=" * 78)
    print(f" {stage_name} | LR={lr} | Force Scale Ref={force_scale_ref:.3f}")
    print("=" * 78)

    best_val_loss = float("inf")
    best_model_wts = copy.deepcopy(model.state_dict())
    patience_counter = 0
    history = {"train_loss": [], "val_loss": [], "val_acc": [], "val_bal_acc": []}

    for epoch in range(epochs):
        model.train()
        running_train_loss = 0.0
        train_samples = 0

        for inputs, labels in train_loader:
            inputs, labels = inputs.to(device), labels.to(device)

            view1 = augment_emg_batch(inputs)
            view2 = augment_emg_batch(inputs)

            dual_inputs = torch.cat([view1, view2], dim=0)
            dual_labels = torch.cat([labels, labels], dim=0)
            actual_force = compute_calibrated_force(dual_inputs, force_scale_ref)

            optimizer.zero_grad()
            embeddings, predicted_force = model(dual_inputs)

            loss_metric = criterion_metric(embeddings, dual_labels)
            loss_reg = criterion_reg(predicted_force, actual_force)
            loss = loss_metric + (0.5 * loss_reg)

            loss.backward()
            torch.nn.utils.clip_grad_norm_(model.parameters(), max_norm=1.0)
            optimizer.step()

            running_train_loss += loss.item() * inputs.size(0)
            train_samples += inputs.size(0)

        avg_train_loss = running_train_loss / max(1, train_samples)

        model.eval()
        running_val_loss = 0.0
        val_samples = 0
        with torch.no_grad():
            for v_inputs, v_labels in val_loader:
                v_inputs, v_labels = v_inputs.to(device), v_labels.to(device)
                v_force = compute_calibrated_force(v_inputs, force_scale_ref)

                v_embs, v_pred_force = model(v_inputs)
                v_loss = criterion_metric(v_embs, v_labels) + (0.5 * criterion_reg(v_pred_force, v_force))

                running_val_loss += v_loss.item() * v_inputs.size(0)
                val_samples += v_inputs.size(0)

        avg_val_loss = running_val_loss / max(1, val_samples)
        val_acc, val_bal_acc = calculate_val_metrics(model, val_loader, device)

        history["train_loss"].append(avg_train_loss)
        history["val_loss"].append(avg_val_loss)
        history["val_acc"].append(val_acc)
        history["val_bal_acc"].append(val_bal_acc)

        scheduler.step(avg_val_loss)

        if avg_val_loss < best_val_loss:
            best_val_loss = avg_val_loss
            best_model_wts = copy.deepcopy(model.state_dict())
            patience_counter = 0
            marker = " (New Best!)"
        else:
            patience_counter += 1
            marker = ""

        current_lr = optimizer.param_groups[0]["lr"]
        print(
            f"Epoch [{epoch + 1:02d}/{epochs}] | LR: {current_lr:.6f} | "
            f"Train Loss: {avg_train_loss:.4f} | Val Loss: {avg_val_loss:.4f} | "
            f"Val Acc: {val_acc:.2f}% | Bal Acc: {val_bal_acc:.2f}%{marker}"
        )

        if patience_counter >= patience:
            print(f"\nEarly Stopping triggered at Epoch {epoch + 1}")
            break

    model.load_state_dict(best_model_wts)
    return model, history


def evaluate_metric_all_tasks(
    model: nn.Module,
    test_loader,
    prototypes_dict: dict,
    device: torch.device = DEVICE,
    force_scale_ref: float = 1.5,
    task_name: str = "Evaluation",
    verbose: bool = True,
) -> dict:
    model.eval()
    proto_classes = sorted(prototypes_dict.keys())
    proto_matrix = torch.stack([F.normalize(prototypes_dict[c].to(device), p=2, dim=0) for c in proto_classes])

    all_preds, all_labels, all_min_dists = [], [], []
    all_true_force, all_pred_force = [], []

    with torch.no_grad():
        for x_b, y_b in test_loader:
            x_b = x_b.to(device)
            true_f = compute_calibrated_force(x_b, force_scale_ref).cpu().numpy().flatten()
            embs, pred_f = model(x_b)

            dists = torch.cdist(embs, proto_matrix)
            min_d, min_idx = torch.min(dists, dim=1)
            preds = [proto_classes[idx] for idx in min_idx.cpu().tolist()]

            all_preds.extend(preds)
            all_labels.extend(y_b.numpy().tolist())
            all_min_dists.extend(min_d.cpu().numpy().tolist())
            all_true_force.extend(true_f.tolist())
            all_pred_force.extend(pred_f.cpu().numpy().flatten().tolist())

    all_preds = np.array(all_preds)
    all_labels = np.array(all_labels)
    all_min_dists = np.array(all_min_dists)
    all_true_force = np.array(all_true_force)
    all_pred_force = np.array(all_pred_force)

    smoothed_preds = majority_vote_smooth(all_preds, window=3)

    overall_acc = np.mean(all_preds == all_labels) * 100.0
    smoothed_acc = np.mean(smoothed_preds == all_labels) * 100.0
    bal_acc = balanced_accuracy_score(all_labels, all_preds) * 100.0
    macro_f1 = f1_score(all_labels, all_preds, average="macro", zero_division=0) * 100.0

    per_class_acc = {
        int(c): float(np.mean(all_preds[all_labels == c] == all_labels[all_labels == c]) * 100.0)
        for c in sorted(np.unique(all_labels))
    }

    f_mae = float(mean_absolute_error(all_true_force, all_pred_force))
    f_rmse = float(np.sqrt(mean_squared_error(all_true_force, all_pred_force)))
    f_r2 = float(r2_score(all_true_force, all_pred_force))

    if verbose:
        print(f"\n--- {task_name} Results ---")
        print(f"  Overall Accuracy      : {overall_acc:.2f}% (Smoothed 3-Win: {smoothed_acc:.2f}%)")
        print(f"  Balanced Accuracy     : {bal_acc:.2f}%")
        print(f"  Macro F1-Score        : {macro_f1:.2f}%")
        print("  Per-Class Accuracy    : " + " | ".join([f"C{k}: {v:.1f}%" for k, v in per_class_acc.items()]))
        print(f"  Grip Force Regression : MAE={f_mae:.4f} | RMSE={f_rmse:.4f} | R²={f_r2:.4f}")

    return {
        "overall_acc": overall_acc,
        "smoothed_acc": smoothed_acc,
        "bal_acc": bal_acc,
        "macro_f1": macro_f1,
        "per_class_acc": per_class_acc,
        "force_mae": f_mae,
        "force_rmse": f_rmse,
        "force_r2": f_r2,
        "preds": all_preds,
        "smoothed_preds": smoothed_preds,
        "labels": all_labels,
        "min_dists": all_min_dists,
        "true_force": all_true_force,
        "pred_force": all_pred_force,
    }


def benchmark_cpu_latency(model: nn.Module, window_size: int = WINDOW_SIZE, num_sensors: int = NUM_CHANNELS, n_runs: int = 200) -> float:
    cpu_model = copy.deepcopy(model).cpu().eval()
    dummy = torch.randn(1, window_size, num_sensors)
    with torch.no_grad():
        for _ in range(20):
            _ = cpu_model(dummy)
        start = time.perf_counter()
        for _ in range(n_runs):
            _ = cpu_model(dummy)
        elapsed_ms = ((time.perf_counter() - start) / n_runs) * 1000.0
    status = "REAL-TIME SAFE" if elapsed_ms < 50.0 else "SLOW"
    print(f"  Real-Time CPU Latency : {elapsed_ms:.2f} ms / window (Budget = 50.00 ms -> {status})")
    return elapsed_ms


# ==============================================================================
# 4. Two-Stage Offline Training Pipeline
# ==============================================================================
def run_offline_training():
    set_seed(SEED)
    ensure_dirs()

    data = load_processed_dataset(batch_size=64)
    loaders = data["loaders"]
    X_t1_train = data["X_t1_train"]
    X_t1_test = data["X_t1_test"]
    Y_t1_test = data["Y_t1_test"]
    X_pre_train_s = loaders["pretrain"].dataset.tensors[0].numpy()

    pre_force_ref = float(np.percentile(np.sqrt(np.mean(X_pre_train_s ** 2, axis=(1, 2))), 95))
    s10_force_ref = float(np.percentile(np.sqrt(np.mean(X_t1_train ** 2, axis=(1, 2))), 95))

    # Stage 1: Cross-Subject Pretraining (Subjects 1-9)
    pretrained_backbone = Metric_ContinualNet(
        embedding_dim=EMBEDDING_DIM, num_sensors=NUM_CHANNELS, window_size=WINDOW_SIZE
    ).to(DEVICE)

    pretrained_backbone, pre_history = train_metric_learning(
        pretrained_backbone,
        loaders["pretrain"],
        loaders["pretrain_val"],
        force_scale_ref=pre_force_ref,
        epochs=25,
        lr=0.001,
        device=DEVICE,
        patience=6,
        stage_name="Stage 1: Cross-Subject Pretraining (Subjects 1-9, Classes 0-5)",
    )
    torch.save(pretrained_backbone.state_dict(), os.path.join(ARTIFACTS_DIR, "pretrained_9subj.pth"))

    # Stage 2: Subject 10 Base Adaptation (Task 1: Classes 0, 1, 2)
    metric_model = copy.deepcopy(pretrained_backbone)
    metric_model, t1_history = train_metric_learning(
        metric_model,
        loaders["t1_train"],
        loaders["t1_val"],
        force_scale_ref=s10_force_ref,
        epochs=30,
        lr=0.0005,
        device=DEVICE,
        patience=7,
        stage_name="Stage 2: Subject 10 Base Adaptation (Task 1: Classes 0, 1, 2)",
    )

    task1_prototypes = extract_class_prototypes(metric_model, loaders["t1_train"], device=DEVICE)

    # حفظ الأوزان + مرجع القوة + البروتوتايبس الأساسية لاستخدامها في التعلّم المستمر والهاردوير
    base_checkpoint = {
        "model_state_dict": metric_model.state_dict(),
        "force_scale_ref": s10_force_ref,
        "task1_prototypes": {k: v.cpu() for k, v in task1_prototypes.items()},
    }
    torch.save(base_checkpoint, os.path.join(ARTIFACTS_DIR, "s10_task1_base.pth"))

    task1_base_results = evaluate_metric_all_tasks(
        metric_model,
        loaders["t1_test"],
        task1_prototypes,
        device=DEVICE,
        force_scale_ref=s10_force_ref,
        task_name="Subject 10 Task 1 Base Evaluation (Classes 0, 1, 2)",
    )
    benchmark_cpu_latency(metric_model)

    # ==========================================================================
    # Save Training & Interpretability Figures (07, 09, 11)
    # ==========================================================================
    fig, axes = plt.subplots(1, 2, figsize=(14, 4.8))
    axes[0].plot(pre_history["train_loss"], label="Pretrain Loss (9 Subj)", color="#3498db", linewidth=2)
    axes[0].plot(pre_history["val_loss"], label="Pretrain Val Loss", color="#e74c3c", linestyle="--", linewidth=2)
    axes[0].set_title("Stage 1: Cross-Subject Pretraining Convergence", fontsize=11, fontweight="bold")
    axes[0].set_xlabel("Epoch")
    axes[0].set_ylabel("SupCon + Force Loss")
    axes[0].legend()

    axes[1].plot(t1_history["train_loss"], label="S10 Task 1 Train Loss", color="#2ecc71", linewidth=2)
    axes[1].plot(t1_history["val_loss"], label="S10 Task 1 Val Loss", color="#e67e22", linestyle="--", linewidth=2)
    ax2_twin = axes[1].twinx()
    ax2_twin.plot(t1_history["val_bal_acc"], label="Val Balanced Acc (%)", color="#9b59b6", linewidth=2, marker="o", markersize=3)
    ax2_twin.set_ylabel("Balanced Accuracy (%)", color="#9b59b6")
    axes[1].set_title("Stage 2: Subject 10 Task 1 Fine-Tuning & Accuracy", fontsize=11, fontweight="bold")
    axes[1].set_xlabel("Epoch")
    axes[1].set_ylabel("Loss")
    axes[1].legend(loc="upper left")
    ax2_twin.legend(loc="lower right")

    plt.tight_layout()
    plt.savefig(os.path.join(FIGURES_DIR, "09_training_curves.png"), dpi=300)
    plt.close(fig)

    g1_test_sample = X_t1_test[Y_t1_test == 1][0]
    plot_neural_signal_flow(
        metric_model,
        g1_test_sample,
        true_class=1,
        prototypes_dict=task1_prototypes,
        gesture_names=["Rest (0)", "Gesture 1", "Gesture 2"],
        save_path=os.path.join(FIGURES_DIR, "07_neural_architecture_flow.png"),
        show=False,
    )

    n_show_f = min(150, len(task1_base_results["true_force"]))
    fig = plt.figure(figsize=(12, 4.2))
    plt.plot(task1_base_results["true_force"][:n_show_f], label="Actual Normalized Muscle Force (RMS)", color="#1e293b", linewidth=2)
    plt.plot(task1_base_results["pred_force"][:n_show_f], label="Predicted Grip Force (Regression Head)", color="#10b981", linestyle="--", linewidth=2)
    plt.title(
        f"Continuous Grip Force Estimation — MAE: {task1_base_results['force_mae']:.4f} | R²: {task1_base_results['force_r2']:.4f}",
        fontsize=12,
        fontweight="bold",
    )
    plt.xlabel("Test Window Index (50ms steps)", fontweight="bold")
    plt.ylabel("Normalized Force [0 - 1]", fontweight="bold")
    plt.ylim(-0.05, 1.1)
    plt.legend()
    plt.tight_layout()
    plt.savefig(os.path.join(FIGURES_DIR, "11_task1_force_regression.png"), dpi=300)
    plt.close(fig)

    print(f"\nOffline Base Training Complete! Artifacts saved to: {ARTIFACTS_DIR}")


if __name__ == "__main__":
    run_offline_training()