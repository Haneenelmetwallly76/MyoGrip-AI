import os
import sys
import time
import copy
import importlib
import numpy as np
import torch
import matplotlib.pyplot as plt
import seaborn as sns
from torch.utils.data import TensorDataset, DataLoader
from sklearn.metrics import roc_auc_score, balanced_accuracy_score, f1_score, confusion_matrix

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
from utils import ensure_dirs, set_seed, majority_vote_smooth, extract_class_prototypes
from core.dataset_handler import load_processed_dataset
from core.architecture import Metric_ContinualNet
from core.continual_algorithms import StreamingLDA, incremental_finetune, mc_dropout_uncertainty_eval

# استيراد دوال التدريب والتقييم من ملف 01_train_offline
train_mod = importlib.import_module("pipelines.01_train_offline")
train_metric_learning = train_mod.train_metric_learning
evaluate_metric_all_tasks = train_mod.evaluate_metric_all_tasks


# ==============================================================================
# 1. Dual Open-Set Safe Rejection Evaluation (Known vs. Unknown OOD Gestures)
# ==============================================================================
def get_nearest_prototype_distances(model, dataloader, prototypes: dict, device=DEVICE):
    """حساب أقصر مسافة إقليدية لكل نافذة إلى البروتوتايبس المخزنة."""
    model.eval()
    sorted_keys = sorted(prototypes.keys())
    proto_tensor = torch.stack([prototypes[k].to(device) for k in sorted_keys])

    all_dists, all_preds, all_trues = [], [], []
    with torch.no_grad():
        for x, y in dataloader:
            embs, _ = model(x.to(device))
            dists = torch.cdist(embs, proto_tensor, p=2.0)
            min_d, min_idx = torch.min(dists, dim=1)
            preds = [sorted_keys[i] for i in min_idx.cpu().tolist()]

            all_dists.extend(min_d.cpu().numpy().tolist())
            all_preds.extend(preds)
            all_trues.extend(y.numpy().tolist())

    return np.array(all_dists), np.array(all_preds), np.array(all_trues)


def evaluate_safe_rejection_suite(model, known_loader, unknown_loader, val_loader, prototypes: dict, device=DEVICE):
    val_dists, _, val_trues = get_nearest_prototype_distances(model, val_loader, prototypes, device)
    known_dists, known_preds, known_trues = get_nearest_prototype_distances(model, known_loader, prototypes, device)
    unk_dists, unk_closest_preds, _ = get_nearest_prototype_distances(model, unknown_loader, prototypes, device)

    # حساب AUROC لاكتشاف الحركات المجهولة (0 = Known, 1 = Unknown)
    ood_labels = np.concatenate([np.zeros(len(known_dists)), np.ones(len(unk_dists))])
    ood_scores = np.concatenate([known_dists, unk_dists])
    auroc = roc_auc_score(ood_labels, ood_scores)

    # حساب العتبات التكيفية لكل حركة من بيانات الـ Validation فقط
    adaptive_thresholds = {}
    for c in sorted(prototypes.keys()):
        c_dists = val_dists[val_trues == c]
        adaptive_thresholds[c] = float(np.mean(c_dists) + 2.0 * np.std(c_dists))

    print("=" * 82)
    print(f" OPEN-SET SAFE REJECTION BENCHMARK | OOD Detection AUROC = {auroc:.4f}")
    print("=" * 82)
    print(f" {'Threshold Mode':<22} | {'Known Accept':<13} | {'Accepted Acc':<13} | {'Unknown Reject':<15}")
    print("-" * 82)

    thresholds_grid = [0.35, 0.45, 0.55, 0.65, 0.75]
    best_youden = -1.0
    optimal_thresh = 0.55

    for th in thresholds_grid:
        acc_mask = known_dists <= th
        known_accept_rate = np.mean(acc_mask) * 100.0
        accepted_acc = np.mean(known_preds[acc_mask] == known_trues[acc_mask]) * 100.0 if np.any(acc_mask) else 0.0
        unk_reject_rate = np.mean(unk_dists > th) * 100.0

        youden_j = (known_accept_rate + unk_reject_rate) / 2.0
        if youden_j > best_youden:
            best_youden = youden_j
            optimal_thresh = th

        print(f" Global th = {th:<10.2f} | {known_accept_rate:>11.1f}% | {accepted_acc:>11.2f}% | {unk_reject_rate:>13.1f}%")

    adap_accept_mask = np.array([known_dists[i] <= adaptive_thresholds[known_preds[i]] for i in range(len(known_dists))])
    adap_unk_reject_mask = np.array([unk_dists[i] > adaptive_thresholds[unk_closest_preds[i]] for i in range(len(unk_dists))])

    adap_known_acc_rate = np.mean(adap_accept_mask) * 100.0
    adap_sel_acc = np.mean(known_preds[adap_accept_mask] == known_trues[adap_accept_mask]) * 100.0 if np.any(adap_accept_mask) else 0.0
    adap_unk_rej_rate = np.mean(adap_unk_reject_mask) * 100.0

    print("-" * 82)
    print(f" {'Adaptive (μ + 2σ)':<22} | {adap_known_acc_rate:>11.1f}% | {adap_sel_acc:>11.2f}% | {adap_unk_rej_rate:>13.1f}%")
    print("=" * 82)

    # رسم توزيع المسافات ومنحنى حساسية العتبة (Figure 12)
    fig, axes = plt.subplots(1, 2, figsize=(14.5, 4.8))
    bins = np.linspace(0, max(known_dists.max(), unk_dists.max()) + 0.05, 35)
    axes[0].hist(known_dists, bins=bins, density=True, alpha=0.65, color="#2563eb", label="Known Gestures (Task 1: 0, 1, 2)")
    axes[0].hist(unk_dists, bins=bins, density=True, alpha=0.65, color="#e11d48", label="Unknown Gestures (Unseen Task 2: 3, 4, 5)")
    axes[0].axvline(optimal_thresh, color="#16a34a", linestyle="--", linewidth=2.2, label=f"Optimal Safety Threshold ({optimal_thresh:.2f})")
    axes[0].set_title(f"Open-Set Distance Separation (AUROC = {auroc:.3f})", fontsize=11.5, fontweight="bold")
    axes[0].set_xlabel("Euclidean Distance to Nearest Stored Prototype", fontsize=10, fontweight="bold")
    axes[0].set_ylabel("Probability Density", fontsize=10, fontweight="bold")
    axes[0].legend(fontsize=8.5)

    sweep_ths = np.linspace(0.15, 1.15, 50)
    k_acc_curve = [np.mean(known_dists <= t) * 100.0 for t in sweep_ths]
    u_rej_curve = [np.mean(unk_dists > t) * 100.0 for t in sweep_ths]

    axes[1].plot(sweep_ths, k_acc_curve, color="#2563eb", linewidth=2.2, label="Known Gesture Acceptance Rate (%)")
    axes[1].plot(sweep_ths, u_rej_curve, color="#e11d48", linewidth=2.2, label="Unknown Gesture Rejection Rate (%)")
    axes[1].axvline(optimal_thresh, color="#16a34a", linestyle="--", linewidth=2.0, label=f"Selected Threshold ({optimal_thresh:.2f})")
    axes[1].set_title("Safe Rejection Operating Trade-Off Curve", fontsize=11.5, fontweight="bold")
    axes[1].set_xlabel("Distance Threshold", fontsize=10, fontweight="bold")
    axes[1].set_ylabel("Rate (%)", fontsize=10, fontweight="bold")
    axes[1].set_ylim(0, 105)
    axes[1].legend(fontsize=8.5)

    plt.tight_layout()
    plt.savefig(os.path.join(FIGURES_DIR, "12_safe_rejection_analysis.png"), dpi=300)
    plt.close(fig)

    return optimal_thresh, adaptive_thresholds, auroc


def evaluate_slda_unified(slda_clf: StreamingLDA, backbone, test_loader, device=DEVICE) -> dict:
    backbone.eval()
    all_preds, all_labels = [], []
    with torch.no_grad():
        for x, y in test_loader:
            feats, _ = backbone(x.to(device))
            preds, _ = slda_clf.predict(feats)
            all_preds.extend(preds.cpu().numpy().tolist())
            all_labels.extend(y.numpy().tolist())

    all_preds = np.array(all_preds)
    all_labels = np.array(all_labels)
    smoothed_preds = majority_vote_smooth(all_preds, window=3)

    overall_acc = np.mean(all_preds == all_labels) * 100.0
    smoothed_acc = np.mean(smoothed_preds == all_labels) * 100.0
    bal_acc = balanced_accuracy_score(all_labels, all_preds) * 100.0
    macro_f1 = f1_score(all_labels, all_preds, average="macro", zero_division=0) * 100.0
    per_class = {int(c): float(np.mean(all_preds[all_labels == c] == c) * 100.0) for c in range(6)}

    return {
        "overall_acc": overall_acc,
        "smoothed_acc": smoothed_acc,
        "bal_acc": bal_acc,
        "macro_f1": macro_f1,
        "per_class_acc": per_class,
        "preds": all_preds,
        "smoothed_preds": smoothed_preds,
        "labels": all_labels,
    }

def evaluate_mc_dropout_suite(model, slda_clf: StreamingLDA, test_loader, device=DEVICE):
    print("\n" + "=" * 82)
    print(" MC DROPOUT EPISTEMIC UNCERTAINTY GATING (20 Stochastic Passes, Classes 0-5)")
    print("=" * 82)

    mc_res = mc_dropout_uncertainty_eval(model, slda_clf, test_loader, num_passes=20, device=device)
    correct_mask = mc_res["preds"] == mc_res["labels"]

    print(f"  Mean Variation Ratio on CORRECT predictions : {mc_res['var_ratio'][correct_mask].mean():.4f}")
    print(f"  Mean Variation Ratio on WRONG predictions   : {mc_res['var_ratio'][~correct_mask].mean():.4f}")
    print("-" * 82)
    print(f" {'Uncertainty Th':<16} | {'Coverage (Accept)':<18} | {'Rejected %':<12} | {'Accepted Acc':<14} | {'Balanced Acc':<12}")
    print("-" * 82)

    for th in [0.05, 0.15, 0.25, 0.35, 0.45, 1.00]:
        acc_mask = mc_res["var_ratio"] <= th
        cov_pct = np.mean(acc_mask) * 100.0
        rej_pct = 100.0 - cov_pct
        sel_acc = np.mean(mc_res["preds"][acc_mask] == mc_res["labels"][acc_mask]) * 100.0 if np.any(acc_mask) else 0.0
        bal_acc = balanced_accuracy_score(mc_res["labels"][acc_mask], mc_res["preds"][acc_mask]) * 100.0 if np.any(acc_mask) else 0.0
        label_th = f"{th:.2f} (No Gate)" if th >= 1.0 else f"{th:.2f}"
        print(f" {label_th:<16} | {cov_pct:>16.2f}% | {rej_pct:>10.2f}% | {sel_acc:>12.2f}% | {bal_acc:>10.2f}%")
    print("=" * 82)

    # رسم توزيع الإنتروبيا ومنحنى Risk-Coverage (Figure 19)
    fig, axes = plt.subplots(1, 2, figsize=(14.5, 4.8))
    bins = np.linspace(0, max(mc_res["entropy"].max(), 0.5), 28)
    axes[0].hist(mc_res["entropy"][correct_mask], bins=bins, density=True, alpha=0.65, color="#10b981", label="Correct Predictions")
    axes[0].hist(mc_res["entropy"][~correct_mask], bins=bins, density=True, alpha=0.65, color="#ef4444", label="Erroneous / Ambiguous Predictions")
    axes[0].set_title("MC Dropout Predictive Entropy (Correct vs. Errors)", fontsize=11.5, fontweight="bold")
    axes[0].set_xlabel("Predictive Entropy H(p)", fontsize=10, fontweight="bold")
    axes[0].set_ylabel("Probability Density", fontsize=10, fontweight="bold")
    axes[0].legend(fontsize=9)

    sweep_u = np.linspace(0.0, 0.75, 40)
    sweep_cov = [np.mean(mc_res["var_ratio"] <= u) * 100.0 for u in sweep_u]
    sweep_acc = [
        np.mean(mc_res["preds"][mc_res["var_ratio"] <= u] == mc_res["labels"][mc_res["var_ratio"] <= u]) * 100.0
        if np.any(mc_res["var_ratio"] <= u) else 100.0
        for u in sweep_u
    ]

    axes[1].plot(sweep_cov, sweep_acc, color="#2563eb", linewidth=2.4, marker="o", markersize=3.5)
    axes[1].axhline(sweep_acc[-1], color="#64748b", linestyle="--", linewidth=1.2, label=f"Ungated Accuracy ({sweep_acc[-1]:.1f}%)")
    axes[1].set_title("Selective Execution Risk-Coverage Trade-Off", fontsize=11.5, fontweight="bold")
    axes[1].set_xlabel("Command Acceptance Coverage (%)", fontsize=10, fontweight="bold")
    axes[1].set_ylabel("Accuracy on Executed Commands (%)", fontsize=10, fontweight="bold")
    axes[1].set_xlim(45, 102)
    axes[1].set_ylim(75, 101)
    axes[1].legend(fontsize=9)

    plt.tight_layout()
    plt.savefig(os.path.join(FIGURES_DIR, "19_mc_dropout_uncertainty.png"), dpi=300)
    plt.close(fig)
    
    
# ==============================================================================
# 2. Main Evaluation & Continual Learning Benchmark Pipeline
# ==============================================================================
def run_evaluation_suite():
    set_seed(SEED)
    ensure_dirs()

    data = load_processed_dataset(batch_size=64)
    loaders = data["loaders"]

    # تحميل النموذج الأساسي المحفوظ من 01_train_offline.py
    base_ckpt_path = os.path.join(ARTIFACTS_DIR, "s10_task1_base.pth")
    pre_ckpt_path = os.path.join(ARTIFACTS_DIR, "pretrained_9subj.pth")
    if not os.path.exists(base_ckpt_path):
        raise FileNotFoundError(f"Base checkpoint not found at {base_ckpt_path}. Run 01_train_offline.py first.")

    ckpt = torch.load(base_ckpt_path, map_location=DEVICE)
    metric_model = Metric_ContinualNet(
        embedding_dim=EMBEDDING_DIM, num_sensors=NUM_CHANNELS, window_size=WINDOW_SIZE
    ).to(DEVICE)
    metric_model.load_state_dict(ckpt["model_state_dict"])
    s10_force_ref = ckpt["force_scale_ref"]
    task1_prototypes = {k: v.to(DEVICE) for k, v in ckpt["task1_prototypes"].items()}

    # 1. تقييم الرفض الآمن (Open-Set Safe Rejection)
    evaluate_safe_rejection_suite(
        metric_model,
        known_loader=loaders["t1_test"],
        unknown_loader=loaders["t2_novel_test"],
        val_loader=loaders["t1_val"],
        prototypes=task1_prototypes,
        device=DEVICE,
    )

    # 2. تقييم طرق التعلّم المستمر الخمسة
    task1_base_res = evaluate_metric_all_tasks(
        metric_model, loaders["t1_test"], task1_prototypes,
        device=DEVICE, force_scale_ref=s10_force_ref, verbose=False
    )
    base_t1_ref = np.mean([task1_base_res["per_class_acc"][c] for c in [0, 1, 2]])
    cl_benchmark = {}

    # Method 1: Naive Fine-Tuning
    print("[1/5] Running Naive Fine-Tuning...")
    naive_model, naive_protos = incremental_finetune(
        metric_model, loaders["t2_train"], loaders["t1_train"], epochs=20, lr=2e-4, lambda_anchor=0.0, device=DEVICE
    )
    cl_benchmark["1. Naive FT (Baseline)"] = evaluate_metric_all_tasks(
        naive_model, loaders["combined_test"], naive_protos, device=DEVICE, force_scale_ref=s10_force_ref, verbose=False
    )

    # Method 2: Anchor-Protected Fine-Tuning
    print("[2/5] Running Anchor-Protected Fine-Tuning...")
    finetuned_model, all_prototypes_finetuned = incremental_finetune(
        metric_model, loaders["t2_train"], loaders["t1_train"], epochs=25, lr=1.5e-4, lambda_anchor=60.0, device=DEVICE
    )
    cl_benchmark["2. Anchor FT (Protected)"] = evaluate_metric_all_tasks(
        finetuned_model, loaders["combined_test"], all_prototypes_finetuned, device=DEVICE, force_scale_ref=s10_force_ref, verbose=False
    )

    # Method 3: Deep SLDA (Edge)
    print("[3/5] Running Deep SLDA (Zero-Backprop Edge Update)...")
    t0_slda = time.perf_counter()
    slda_classifier = StreamingLDA(input_dim=EMBEDDING_DIM, shrinkage_param=1e-3, temperature=1.0, device=DEVICE)
    slda_classifier.fit_base(loaders["t1_train"], metric_model)
    slda_classifier.stream_new_data(loaders["t2_train"], metric_model)
    print(f"      -> Deep SLDA Incremental Update Time: {(time.perf_counter() - t0_slda) * 1000.0:.2f} ms")
    cl_benchmark["3. Deep SLDA (Edge)"] = evaluate_slda_unified(
        slda_classifier, metric_model, loaders["combined_test"], device=DEVICE
    )

    # <-- استدعاء دالة MC Dropout هنا مباشرة بعد تجهيز slda_classifier
    evaluate_mc_dropout_suite(
        metric_model,
        slda_classifier,
        loaders["combined_test"],
        device=DEVICE,
    )

    # Method 4: Hybrid (Anchor FT + Enhanced SLDA)
    print("[4/5] Running Hybrid (Anchor FT + Enhanced SLDA)...")
    hybrid_slda = StreamingLDA(input_dim=EMBEDDING_DIM, shrinkage_param=1e-3, temperature=1.2, device=DEVICE)
    hybrid_slda.fit_base(loaders["t1_train"], finetuned_model)
    hybrid_slda.stream_new_data(loaders["t2_train"], finetuned_model)
    cl_benchmark["4. Hybrid (Anchor+SLDA)"] = evaluate_slda_unified(
        hybrid_slda, finetuned_model, loaders["combined_test"], device=DEVICE
    )

    # Method 5: Joint Training Oracle
    print("[5/5] Running Joint Training Oracle (Upper Bound)...")
    X_t1_tr, Y_t1_tr = data["X_t1_train"], data["Y_t1_train"]
    X_t2_tr, Y_t2_tr = data["X_t2_train"], data["Y_t2_train"]
    X_t1_va, Y_t1_va = data["X_t1_val"], data["Y_t1_val"]
    X_t2_va, Y_t2_va = data["X_t2_val"], data["Y_t2_val"]

    X_joint_tr = np.concatenate([X_t1_tr, X_t2_tr[Y_t2_tr != 0]], axis=0)
    Y_joint_tr = np.concatenate([Y_t1_tr, Y_t2_tr[Y_t2_tr != 0]], axis=0)
    X_joint_va = np.concatenate([X_t1_va, X_t2_va[Y_t2_va != 0]], axis=0)
    Y_joint_va = np.concatenate([Y_t1_va, Y_t2_va[Y_t2_va != 0]], axis=0)

    joint_tr_loader = DataLoader(TensorDataset(torch.tensor(X_joint_tr, dtype=torch.float32), torch.tensor(Y_joint_tr, dtype=torch.long)), batch_size=64, shuffle=True)
    joint_va_loader = DataLoader(TensorDataset(torch.tensor(X_joint_va, dtype=torch.float32), torch.tensor(Y_joint_va, dtype=torch.long)), batch_size=64, shuffle=False)

    joint_model = Metric_ContinualNet(embedding_dim=EMBEDDING_DIM, num_sensors=NUM_CHANNELS, window_size=WINDOW_SIZE).to(DEVICE)
    if os.path.exists(pre_ckpt_path):
        joint_model.load_state_dict(torch.load(pre_ckpt_path, map_location=DEVICE))

    joint_model, _ = train_metric_learning(
        joint_model, joint_tr_loader, joint_va_loader, force_scale_ref=s10_force_ref,
        epochs=25, lr=0.0005, device=DEVICE, patience=6, stage_name="Joint Training Upper Bound (Classes 0-5)"
    )
    joint_protos = extract_class_prototypes(joint_model, joint_tr_loader, device=DEVICE)
    cl_benchmark["5. Joint Oracle (Bound)"] = evaluate_metric_all_tasks(
        joint_model, loaders["combined_test"], joint_protos, device=DEVICE, force_scale_ref=s10_force_ref, verbose=False
    )

    # طباعة جدول المقارنة الشامل
    print("\n" + "=" * 112)
    print(" UNIFIED CONTINUAL LEARNING BENCHMARK (Deduplicated Test Set: Classes 0-5)")
    print("=" * 112)
    print(f" {'Method':<25} | {'Base(0-2)':<9} | {'Novel(3-5)':<10} | {'Bal Acc':<8} | {'Macro F1':<8} | {'Smoothed':<8} | {'Forgetting':<10}")
    print("-" * 112)

    for m_name, res in cl_benchmark.items():
        p_acc = res["per_class_acc"]
        b_acc = np.mean([p_acc[c] for c in [0, 1, 2]])
        n_acc = np.mean([p_acc[c] for c in [3, 4, 5]])
        forgetting = base_t1_ref - b_acc
        print(
            f" {m_name:<25} | {b_acc:>7.2f}% | {n_acc:>8.2f}% | {res['bal_acc']:>6.2f}% | "
            f"{res['macro_f1']:>6.2f}% | {res['smoothed_acc']:>6.2f}% | {forgetting:>+8.2f}%"
        )
    print("=" * 112)

    # رسم المقارنات ومصفوفات الالتباس (Figures 13 & 14)
    fig, axes = plt.subplots(1, 2, figsize=(16, 5.2))
    methods_list = list(cl_benchmark.keys())
    colors_m = ["#94a3b8", "#3b82f6", "#10b981", "#8b5cf6", "#f59e0b"]

    x_cls = np.arange(6)
    bar_w = 0.16
    for idx, (m_name, col) in enumerate(zip(methods_list, colors_m)):
        vals = [cl_benchmark[m_name]["per_class_acc"][c] for c in range(6)]
        axes[0].bar(x_cls + (idx - 2) * bar_w, vals, width=bar_w, label=m_name, color=col)

    axes[0].axvline(2.5, color="#ef4444", linestyle="--", linewidth=1.3)
    axes[0].set_xticks(x_cls)
    axes[0].set_xticklabels(["Rest (0)", "Mov 1", "Mov 2", "Mov 3", "Mov 4", "Mov 5"], fontweight="bold")
    axes[0].set_ylabel("Accuracy (%)", fontweight="bold")
    axes[0].set_ylim(0, 112)
    axes[0].set_title("Per-Class Accuracy Across Continual Learning Strategies", fontsize=11.5, fontweight="bold")
    axes[0].legend(fontsize=8, loc="lower left")

    x_metrics = np.arange(3)
    for idx, (m_name, col) in enumerate(zip(methods_list, colors_m)):
        p_acc = cl_benchmark[m_name]["per_class_acc"]
        m_vals = [
            np.mean([p_acc[c] for c in [0, 1, 2]]),
            np.mean([p_acc[c] for c in [3, 4, 5]]),
            cl_benchmark[m_name]["bal_acc"],
        ]
        axes[1].bar(x_metrics + (idx - 2) * bar_w, m_vals, width=bar_w, label=m_name, color=col)

    axes[1].set_xticks(x_metrics)
    axes[1].set_xticklabels(["Base Retention\n(Task 1: 0-2)", "Plasticity\n(Task 2: 3-5)", "Overall Balanced\nAccuracy (0-5)"], fontweight="bold")
    axes[1].set_ylabel("Accuracy (%)", fontweight="bold")
    axes[1].set_ylim(0, 110)
    axes[1].set_title("Stability-Plasticity Trade-Off Summary", fontsize=11.5, fontweight="bold")

    plt.tight_layout()
    plt.savefig(os.path.join(FIGURES_DIR, "13_continual_learning_comparison.png"), dpi=300)
    plt.close(fig)

    compare_keys = ["1. Naive FT (Baseline)", "2. Anchor FT (Protected)", "3. Deep SLDA (Edge)", "5. Joint Oracle (Bound)"]
    fig, axes = plt.subplots(1, 4, figsize=(18, 4.4))
    cls_labels = ["C0", "C1", "C2", "C3", "C4", "C5"]

    for ax, key in zip(axes, compare_keys):
        cm_norm = confusion_matrix(cl_benchmark[key]["labels"], cl_benchmark[key]["preds"], labels=range(6), normalize="true") * 100.0
        sns.heatmap(
            cm_norm, annot=True, fmt=".0f", cmap="Blues", cbar=False, ax=ax,
            xticklabels=cls_labels, yticklabels=cls_labels, vmin=0, vmax=100,
        )
        ax.set_title(f"{key}\n(Bal Acc: {cl_benchmark[key]['bal_acc']:.1f}%)", fontsize=10, fontweight="bold")
        ax.set_xlabel("Predicted")
        if ax == axes[0]:
            ax.set_ylabel("True Class")

    plt.tight_layout()
    plt.savefig(os.path.join(FIGURES_DIR, "14_normalized_confusion_matrices.png"), dpi=300)
    plt.close(fig)

    print(f"\nEvaluation Suite Complete! Figures saved to: {FIGURES_DIR}")


if __name__ == "__main__":
    run_evaluation_suite()