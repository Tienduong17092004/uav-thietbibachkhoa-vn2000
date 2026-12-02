"""End-to-end training, evaluation, visualization, and ONNX export for RGB (P4 RTK) -> 4-band Mavic 3M."""
from __future__ import annotations

import argparse
import json
import os
import time
from pathlib import Path
from typing import Dict, List, Tuple

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
import onnxruntime as ort
import torch
from torch.utils.data import DataLoader

from dataset_loaders import (
    UnifiedM3MPatchDataset,
    discover_gd_rgbms_samples,
    discover_weedyrice_samples,
)
from losses import BiophysicalSpectralLoss
from models import build_model
from spectral_physics import M3M_BAND_NAMES, evaluate_spectral_metrics


def detect_gd_channel_order(gd_samples: List[Dict]) -> Tuple[int, int, int]:
    """Empirically verify GD-RGBMS-DB 3-channel PNG order -> (G, R, NIR).

    Verified against WeedyRice 4-band M3M from the same An Giang lab:
      ch0 = Green (highest corr with RGB-G, mean ~0.22)
      ch1 = Red   (lowest mean ~0.16, strong corr with RGB-R)
      ch2 = NIR   (highest mean ~0.24, lowest corr with visible RGB)
    """
    if not gd_samples:
        return (0, 1, 2)
    from PIL import Image
    corrs_g = np.zeros(3, dtype=np.float64)
    means = np.zeros(3, dtype=np.float64)
    n_check = min(15, len(gd_samples))
    for s in gd_samples[:n_check]:
        rgb = np.asarray(Image.open(s["rgb_path"]).convert("RGB"), dtype=np.float32) / 255.0
        ms = np.asarray(Image.open(s["ms_paths"][0]), dtype=np.float32) / 255.0
        rgb_g = rgb[:, :, 1].reshape(-1)
        for c in range(3):
            ch = ms[:, :, c].reshape(-1)
            if ch.std() > 1e-6 and rgb_g.std() > 1e-6:
                corrs_g[c] += float(np.corrcoef(rgb_g, ch)[0, 1])
            means[c] += float(ch.mean())
    corrs_g /= n_check
    means /= n_check
    g_ch = int(np.argmax(corrs_g))
    rem = [c for c in range(3) if c != g_ch]
    nir_ch = rem[0] if means[rem[0]] >= means[rem[1]] else rem[1]
    r_ch = rem[1] if nir_ch == rem[0] else rem[0]
    print(
        f"[GD-RGBMS-DB Auto-Calibration] corr(RGB_G, MS_ch)={np.round(corrs_g, 3).tolist()} "
        f"means={np.round(means, 3).tolist()} -> mapped (G={g_ch}, R={r_ch}, NIR={nir_ch})",
        flush=True,
    )
    return (g_ch, r_ch, nir_ch)


@torch.no_grad()
def evaluate_loader(
    model: torch.nn.Module,
    loader: DataLoader,
    device: torch.device,
    criterion: BiophysicalSpectralLoss,
) -> Tuple[float, Dict[str, float], List[Tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]]]:
    model.eval()
    total_loss = 0.0
    n_batches = 0
    preds_all, gts_all, masks_all = [], [], []
    vis_samples = []

    for rgb, ms4, mask in loader:
        rgb = rgb.to(device)
        ms4 = ms4.to(device)
        mask = mask.to(device)
        pred = model(rgb)
        loss, _ = criterion(pred, ms4, mask)
        total_loss += float(loss.item())
        n_batches += 1

        p_np = pred.cpu().numpy()
        g_np = ms4.cpu().numpy()
        m_np = mask.cpu().numpy()
        preds_all.append(p_np)
        gts_all.append(g_np)
        masks_all.append(m_np)

        if len(vis_samples) < 4:
            for i in range(p_np.shape[0]):
                if len(vis_samples) < 4 and m_np[i].sum() >= 3.5:
                    vis_samples.append((rgb[i].cpu().numpy(), g_np[i], p_np[i], m_np[i]))
            if len(vis_samples) < 4:
                for i in range(p_np.shape[0]):
                    if len(vis_samples) < 4:
                        vis_samples.append((rgb[i].cpu().numpy(), g_np[i], p_np[i], m_np[i]))

    pred_cat = np.concatenate(preds_all, axis=0)
    gt_cat = np.concatenate(gts_all, axis=0)
    mask_cat = np.concatenate(masks_all, axis=0)
    metrics = evaluate_spectral_metrics(pred_cat, gt_cat, mask_cat)
    return total_loss / max(n_batches, 1), metrics, vis_samples


def save_comparison_grid(
    vis_samples: List[Tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]],
    out_path: str,
) -> None:
    if not vis_samples:
        return
    rows = len(vis_samples)
    fig, axes = plt.subplots(rows, 7, figsize=(21, 3.1 * rows))
    if rows == 1:
        axes = axes[None, :]
    titles = ["Input RGB", "GT RE (730)", "Pred RE (730)", "GT NIR (860)", "Pred NIR (860)", "GT NDVI/NDRE", "Pred NDVI/NDRE"]

    for r, (rgb, gt, pred, mask) in enumerate(vis_samples):
        rgb_hwc = np.clip(rgb.transpose(1, 2, 0), 0, 1)
        axes[r, 0].imshow(rgb_hwc)
        axes[r, 1].imshow(gt[2], cmap="gray", vmin=0, vmax=0.8)
        axes[r, 2].imshow(pred[2], cmap="gray", vmin=0, vmax=0.8)
        axes[r, 3].imshow(gt[3], cmap="gray", vmin=0, vmax=0.9)
        axes[r, 4].imshow(pred[3], cmap="gray", vmin=0, vmax=0.9)

        if mask[1] > 0.5:
            gt_vi = (gt[3] - gt[1]) / (gt[3] + gt[1] + 1e-5)
            pr_vi = (pred[3] - pred[1]) / (pred[3] + pred[1] + 1e-5)
            lbl = "NDVI"
        else:
            gt_vi = (gt[3] - gt[2]) / (gt[3] + gt[2] + 1e-5)
            pr_vi = (pred[3] - pred[2]) / (pred[3] + pred[2] + 1e-5)
            lbl = "NDRE"

        axes[r, 5].imshow(gt_vi, cmap="RdYlGn", vmin=-0.2, vmax=0.9)
        axes[r, 6].imshow(pr_vi, cmap="RdYlGn", vmin=-0.2, vmax=0.9)
        if r == 0:
            for c, t in enumerate(titles):
                axes[r, c].set_title(t if c < 5 else f"{'GT' if c==5 else 'Pred'} {lbl}", fontsize=10, fontweight="bold")
        for c in range(7):
            axes[r, c].axis("off")

    plt.tight_layout()
    plt.savefig(out_path, dpi=150, bbox_inches="tight")
    plt.close(fig)


def export_verified_onnx(model: torch.nn.Module, onnx_path: str, patch_size: int = 256) -> float:
    model_cpu = model.eval().cpu()
    dummy = torch.rand(1, 3, patch_size, patch_size, dtype=torch.float32)
    with torch.no_grad():
        pt_out = model_cpu(dummy).numpy()

    torch.onnx.export(
        model_cpu,
        dummy,
        onnx_path,
        input_names=["rgb_input"],
        output_names=["m3m_4band_output"],
        dynamic_axes={"rgb_input": {0: "batch", 2: "height", 3: "width"}, "m3m_4band_output": {0: "batch", 2: "height", 3: "width"}},
        opset_version=17,
        dynamo=False,
    )
    sess = ort.InferenceSession(onnx_path, providers=["CPUExecutionProvider"])
    ort_out = sess.run(["m3m_4band_output"], {"rgb_input": dummy.numpy()})[0]
    max_diff = float(np.max(np.abs(pt_out - ort_out)))
    print(f"[ONNX Verified] Saved {onnx_path} ({os.path.getsize(onnx_path)/1e6:.2f} MB) | max_abs_diff={max_diff:.2e}", flush=True)
    return max_diff


def main() -> None:
    parser = argparse.ArgumentParser(description="Train RGB (Phantom 4 RTK) -> 4-band Mavic 3M model")
    parser.add_argument("--weedyrice_dir", type=str, default="", help="Unzipped WeedyRice-RGBMS-DB directory")
    parser.add_argument("--gd_dir", type=str, default="", help="Unzipped GD-RGBMS-DB directory")
    parser.add_argument("--extra_npz_train", type=str, default="", help="Optional cached NPZ train folder")
    parser.add_argument("--extra_npz_val", type=str, default="", help="Optional cached NPZ val folder")
    parser.add_argument("--extra_npz_test", type=str, default="", help="Optional cached NPZ test folder")
    parser.add_argument("--out_dir", type=str, default="./outputs_rgb_to_m3m", help="Output directory")
    parser.add_argument("--resume", type=str, default="", help="Optional checkpoint .pt to resume/fine-tune from")
    parser.add_argument("--arch", type=str, default="phenophys_lite", choices=["phenophys_lite", "phenophys_gpu", "unet_cnn"])
    parser.add_argument("--base_ch", type=int, default=32)
    parser.add_argument("--patch_size", type=int, default=160)
    parser.add_argument("--patches_per_image", type=int, default=2)
    parser.add_argument("--epochs", type=int, default=25)
    parser.add_argument("--batch_size", type=int, default=8)
    parser.add_argument("--max_batches_per_epoch", type=int, default=0, help="0 = full epoch")
    parser.add_argument("--lr", type=float, default=1.5e-3)
    parser.add_argument("--max_train_images", type=int, default=0, help="0 = use all images")
    parser.add_argument("--max_val_images", type=int, default=0, help="0 = use all images")
    parser.add_argument("--num_workers", type=int, default=0)
    parser.add_argument("--seed", type=int, default=42)
    args = parser.parse_args()

    torch.manual_seed(args.seed)
    np.random.seed(args.seed)
    os.makedirs(args.out_dir, exist_ok=True)
    device = torch.device("cuda" if torch.cuda.is_available() else "cpu")
    print(f"=== Training RGB (P4 RTK) -> 4-band Mavic 3M on {device} ===", flush=True)

    train_samples, val_samples, test_samples = [], [], []
    gd_order = (0, 1, 2)

    if args.weedyrice_dir and os.path.isdir(args.weedyrice_dir):
        wr_tr = discover_weedyrice_samples(args.weedyrice_dir, "train")
        wr_va = discover_weedyrice_samples(args.weedyrice_dir, "val")
        wr_te = discover_weedyrice_samples(args.weedyrice_dir, "test")
        print(f"Loaded WeedyRice-RGBMS-DB (4-band M3M): train={len(wr_tr)}, val={len(wr_va)}, test={len(wr_te)}", flush=True)
        train_samples.extend(wr_tr)
        val_samples.extend(wr_va)
        test_samples.extend(wr_te)

    if args.gd_dir and os.path.isdir(args.gd_dir):
        gd_tr = discover_gd_rgbms_samples(args.gd_dir, "train")
        gd_va = discover_gd_rgbms_samples(args.gd_dir, "val")
        gd_te = discover_gd_rgbms_samples(args.gd_dir, "test")
        gd_order = detect_gd_channel_order(gd_tr)
        print(f"Loaded GD-RGBMS-DB (3-band M3M [G,R,NIR]): train={len(gd_tr)}, val={len(gd_va)}, test={len(gd_te)}", flush=True)
        train_samples.extend(gd_tr)
        val_samples.extend(gd_va)
        test_samples.extend(gd_te)

    if args.max_train_images > 0 and len(train_samples) > args.max_train_images:
        rng = np.random.default_rng(args.seed)
        idx = rng.choice(len(train_samples), args.max_train_images, replace=False)
        train_samples = [train_samples[i] for i in sorted(idx)]
    if args.max_val_images > 0 and len(val_samples) > args.max_val_images:
        val_samples = val_samples[: args.max_val_images]
    if args.max_val_images > 0 and len(test_samples) > args.max_val_images:
        test_samples = test_samples[: args.max_val_images]

    train_ds = UnifiedM3MPatchDataset(
        train_samples,
        patch_size=args.patch_size,
        is_train=True,
        patches_per_image=args.patches_per_image,
        enable_p4rtk_aug=True,
        gd_channel_order=gd_order,
        npz_cache_dir=args.extra_npz_train or None,
    )
    val_ds = UnifiedM3MPatchDataset(
        val_samples,
        patch_size=args.patch_size,
        is_train=False,
        patches_per_image=1,
        enable_p4rtk_aug=False,
        gd_channel_order=gd_order,
        npz_cache_dir=args.extra_npz_val or None,
    )
    test_ds = UnifiedM3MPatchDataset(
        test_samples if test_samples else ([] if args.extra_npz_test else val_samples),
        patch_size=args.patch_size,
        is_train=False,
        patches_per_image=1,
        enable_p4rtk_aug=False,
        gd_channel_order=gd_order,
        npz_cache_dir=args.extra_npz_test or None,
    )
    print(f"Dataset sizes: train_patches={len(train_ds)}, val={len(val_ds)}, test={len(test_ds)}", flush=True)
    if len(train_ds) == 0:
        raise RuntimeError("No training samples found! Check --weedyrice_dir / --gd_dir / --extra_npz_train.")

    train_loader = DataLoader(train_ds, batch_size=args.batch_size, shuffle=True, num_workers=args.num_workers, drop_last=False)
    val_loader = DataLoader(val_ds, batch_size=args.batch_size, shuffle=False, num_workers=args.num_workers)
    test_loader = DataLoader(test_ds, batch_size=args.batch_size, shuffle=False, num_workers=args.num_workers)

    model = build_model(args.arch, base_ch=args.base_ch).to(device)
    if args.resume and os.path.isfile(args.resume):
        prev = torch.load(args.resume, map_location=device, weights_only=False)
        model.load_state_dict(prev["model_state_dict"])
        print(f"[Resumed] Loaded weights from {args.resume} (prev epoch={prev.get('epoch')})", flush=True)
    n_params = sum(p.numel() for p in model.parameters())
    print(f"Model: {args.arch} (base_ch={args.base_ch}) | params={n_params:,}", flush=True)

    criterion = BiophysicalSpectralLoss()
    optimizer = torch.optim.AdamW(model.parameters(), lr=args.lr, weight_decay=1e-4)
    scheduler = torch.optim.lr_scheduler.CosineAnnealingLR(optimizer, T_max=args.epochs, eta_min=args.lr * 0.03)
    use_amp = device.type == "cuda"
    scaler = torch.amp.GradScaler("cuda", enabled=use_amp)

    best_val_loss = float("inf")
    best_ckpt_path = os.path.join(args.out_dir, "best_phenophys_rgb_to_m3m.pt")
    history = []

    t_start = time.time()
    for epoch in range(1, args.epochs + 1):
        ep_t0 = time.time()
        model.train()
        tr_loss_sum = 0.0
        n_b = 0
        for rgb, ms4, mask in train_loader:
            rgb = rgb.to(device)
            ms4 = ms4.to(device)
            mask = mask.to(device)
            optimizer.zero_grad(set_to_none=True)
            with torch.amp.autocast("cuda", enabled=use_amp):
                pred = model(rgb)
                loss, _ = criterion(pred, ms4, mask)
            scaler.scale(loss).backward()
            torch.nn.utils.clip_grad_norm_(model.parameters(), 2.0)
            scaler.step(optimizer)
            scaler.update()
            tr_loss_sum += float(loss.item())
            n_b += 1
            if args.max_batches_per_epoch > 0 and n_b >= args.max_batches_per_epoch:
                break

        scheduler.step()
        tr_loss = tr_loss_sum / max(n_b, 1)
        val_loss, val_metrics, val_vis = evaluate_loader(model, val_loader, device, criterion)
        ep_sec = time.time() - ep_t0

        row = {"epoch": epoch, "train_loss": round(tr_loss, 5), "val_loss": round(val_loss, 5), "sec": round(ep_sec, 1), **val_metrics}
        history.append(row)

        marker = ""
        if val_loss < best_val_loss:
            best_val_loss = val_loss
            marker = " *BEST*"
            torch.save(
                {
                    "arch": args.arch,
                    "base_ch": args.base_ch,
                    "band_names": M3M_BAND_NAMES,
                    "epoch": epoch,
                    "val_loss": val_loss,
                    "val_metrics": val_metrics,
                    "model_state_dict": model.state_dict(),
                },
                best_ckpt_path,
            )
            save_comparison_grid(val_vis, os.path.join(args.out_dir, "validation_comparison_grid.png"))

        print(
            f"Epoch {epoch:02d}/{args.epochs} ({ep_sec:.1f}s) | tr={tr_loss:.4f} val={val_loss:.4f} | "
            f"PSNR={val_metrics.get('PSNR_mean',0):.2f}dB SSIM={val_metrics.get('SSIM_mean',0):.4f} "
            f"SAM={val_metrics.get('SAM_deg',0):.2f}deg NDVI_R2={val_metrics.get('NDVI_R2',-1):.3f} "
            f"NDRE_R2={val_metrics.get('NDRE_R2',-1):.3f}{marker}",
            flush=True,
        )

    # Reload best model & evaluate on held-out TEST set
    ckpt = torch.load(best_ckpt_path, map_location=device, weights_only=False)
    model.load_state_dict(ckpt["model_state_dict"])
    test_loss, test_metrics, test_vis = evaluate_loader(model, test_loader, device, criterion)
    save_comparison_grid(test_vis, os.path.join(args.out_dir, "test_comparison_grid.png"))

    onnx_path = os.path.join(args.out_dir, "phenophys_rgb_to_m3m.onnx")
    onnx_diff = export_verified_onnx(model, onnx_path, patch_size=args.patch_size)

    # Save loss & PSNR training curve
    fig, (ax1, ax2) = plt.subplots(1, 2, figsize=(11, 4))
    eps = [h["epoch"] for h in history]
    ax1.plot(eps, [h["train_loss"] for h in history], label="Train Loss")
    ax1.plot(eps, [h["val_loss"] for h in history], label="Val Loss")
    ax1.set_title("Biophysical Spectral Loss")
    ax1.set_xlabel("Epoch")
    ax1.legend()
    ax1.grid(True, alpha=0.3)

    ax2.plot(eps, [h.get("PSNR_mean", 0) for h in history], label="Val PSNR (dB)", color="green")
    ax2.set_title("Validation Mean PSNR (dB)")
    ax2.set_xlabel("Epoch")
    ax2.legend()
    ax2.grid(True, alpha=0.3)
    plt.tight_layout()
    plt.savefig(os.path.join(args.out_dir, "training_curves.png"), dpi=140)
    plt.close(fig)

    summary = {
        "device": str(device),
        "arch": args.arch,
        "base_ch": args.base_ch,
        "params": n_params,
        "total_time_sec": round(time.time() - t_start, 1),
        "band_order": list(M3M_BAND_NAMES),
        "gd_channel_order_detected": list(gd_order),
        "best_epoch": ckpt["epoch"],
        "best_val_metrics": ckpt["val_metrics"],
        "heldout_test_metrics": test_metrics,
        "onnx_max_abs_diff": onnx_diff,
        "history": history,
    }
    report_path = os.path.join(args.out_dir, "training_report.json")
    with open(report_path, "w") as f:
        json.dump(summary, f, indent=2)

    print("\n=== HELD-OUT TEST METRICS ===", flush=True)
    print(json.dumps(test_metrics, indent=2), flush=True)
    print(f"Saved report -> {report_path}", flush=True)


if __name__ == "__main__":
    main()
