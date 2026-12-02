"""Upgraded v2 Multi-Scale + EMA + Correlation-Enhanced Training for PhenoPhysSpectralNet.

Resumes from v1 best checkpoint, builds a lossless 1:1 native-resolution 256x256 patch cache
(4 spatially diverse native crops per training image + exact 256x256 center crops for all 208
val and 208 held-out test images) for rapid CPU/GPU multi-scale fine-tuning with EMA weights.
"""
from __future__ import annotations

import argparse
import copy
import json
import os
import time
from pathlib import Path
from typing import Dict, List, Tuple

import numpy as np
import onnxruntime as ort
import torch
import torch.nn as nn
from PIL import Image
from torch.utils.data import DataLoader, Dataset

from augmentations import apply_p4rtk_domain_aug
from dataset_loaders import (
    discover_gd_rgbms_samples,
    discover_weedyrice_samples,
    load_sample_arrays,
)
from losses import BiophysicalSpectralLoss
from models import build_model
from spectral_physics import (
    M3M_BAND_NAMES,
    compute_ndre,
    compute_ndvi,
    evaluate_spectral_metrics,
)
from train_rgb_to_m3m import (
    detect_gd_channel_order,
    export_verified_onnx,
    save_comparison_grid,
)


def build_fast_native_cache(
    weedyrice_dir: str,
    gd_dir: str,
    cache_dir: str,
    crops_per_train_img: int = 4,
    patch_size: int = 256,
) -> Dict[str, str]:
    """Build uncompressed uint8/uint16 native 1:1 256x256 arrays once for 15x faster epochs."""
    os.makedirs(cache_dir, exist_ok=True)
    meta_file = os.path.join(cache_dir, "cache_meta.json")
    if os.path.isfile(meta_file):
        with open(meta_file) as f:
            meta = json.load(f)
        if meta.get("version") == 2 and meta.get("crops_per_train_img") == crops_per_train_img and meta.get("patch_size") == patch_size:
            print(f"[Cache Hit] Reusing verified v2 native cache at {cache_dir}", flush=True)
            return meta

    t0 = time.time()
    wr_tr = discover_weedyrice_samples(weedyrice_dir, "train")
    wr_va = discover_weedyrice_samples(weedyrice_dir, "val")
    wr_te = discover_weedyrice_samples(weedyrice_dir, "test")

    gd_tr = discover_gd_rgbms_samples(gd_dir, "train")
    gd_va = discover_gd_rgbms_samples(gd_dir, "val")
    gd_te = discover_gd_rgbms_samples(gd_dir, "test")
    gd_order = detect_gd_channel_order(gd_tr)

    splits = {
        "train": wr_tr + gd_tr,
        "val": wr_va + gd_va,
        "test": wr_te + gd_te,
    }
    print(
        f"[Cache Build v2] Building native {patch_size}x{patch_size} cache: "
        f"train={len(splits['train'])}x{crops_per_train_img}, val={len(splits['val'])}, test={len(splits['test'])}",
        flush=True,
    )

    out_meta: Dict[str, object] = {
        "version": 2,
        "crops_per_train_img": crops_per_train_img,
        "patch_size": patch_size,
        "gd_order": list(gd_order),
        "counts": {},
    }

    for split_name, samples in splits.items():
        n_crops = crops_per_train_img if split_name == "train" else 1
        total_n = len(samples) * n_crops
        rgb_arr = np.empty((total_n, patch_size, patch_size, 3), dtype=np.uint8)
        ms4_arr = np.empty((total_n, patch_size, patch_size, 4), dtype=np.uint16)
        msk_arr = np.empty((total_n, 4), dtype=np.float32)

        idx = 0
        for s_i, s in enumerate(samples):
            rgb, ms4, mask = load_sample_arrays(s, gd_channel_order=gd_order)
            h, w, _ = rgb.shape
            if split_name == "train":
                coords = [
                    (max(0, (h - patch_size) // 6), max(0, (w - patch_size) // 6)),
                    (max(0, (h - patch_size) // 6), max(0, w - patch_size - (w - patch_size) // 6)),
                    (max(0, h - patch_size - (h - patch_size) // 6), max(0, (w - patch_size) // 6)),
                    (max(0, (h - patch_size) // 2), max(0, (w - patch_size) // 2)),
                ][:n_crops]
            else:
                coords = [(max(0, (h - patch_size) // 2), max(0, (w - patch_size) // 2))]

            for y0, x0 in coords:
                rp = rgb[y0 : y0 + patch_size, x0 : x0 + patch_size]
                mp = ms4[y0 : y0 + patch_size, x0 : x0 + patch_size]
                rgb_arr[idx] = np.clip(np.rint(rp * 255.0), 0, 255).astype(np.uint8)
                ms4_arr[idx] = np.clip(np.rint(mp * 65535.0), 0, 65535).astype(np.uint16)
                msk_arr[idx] = mask
                idx += 1

            if (s_i + 1) % 200 == 0 or (s_i + 1) == len(samples):
                print(f"  [{split_name}] {s_i + 1}/{len(samples)} images decoded ({time.time() - t0:.1f}s)", flush=True)

        # Verify physical band means on 4-band WeedyRice entries (use float64 accumulator!)
        has_re = msk_arr[:, 2] > 0.5
        if np.any(has_re):
            b_means = ms4_arr[has_re].mean(axis=(0, 1, 2), dtype=np.float64) / 65535.0
            print(f"  [{split_name}] 4-band M3M physical means [G,R,RE,NIR] = {np.round(b_means, 4).tolist()}", flush=True)
            assert b_means[2] > 0.15 and b_means[3] > 0.15, f"Band calibration failure: {b_means}"

        np.save(os.path.join(cache_dir, f"{split_name}_rgb.npy"), rgb_arr)
        np.save(os.path.join(cache_dir, f"{split_name}_ms4.npy"), ms4_arr)
        np.save(os.path.join(cache_dir, f"{split_name}_mask.npy"), msk_arr)
        out_meta["counts"][split_name] = total_n

    with open(meta_file, "w") as f:
        json.dump(out_meta, f, indent=2)
    print(f"[Cache Ready v2] Built in {time.time() - t0:.1f}s -> {cache_dir}", flush=True)
    return out_meta


class FastCachedPatchDataset(Dataset):
    def __init__(
        self,
        cache_dir: str,
        split: str,
        crop_size: int = 256,
        is_train: bool = True,
        enable_radiometric: bool = True,
        center_only: bool = False,
    ) -> None:
        rgb_all = np.load(os.path.join(cache_dir, f"{split}_rgb.npy"), mmap_mode="r")
        ms4_all = np.load(os.path.join(cache_dir, f"{split}_ms4.npy"), mmap_mode="r")
        mask_all = np.load(os.path.join(cache_dir, f"{split}_mask.npy"))
        if center_only and split == "train":
            # Use un-vignetted center 256x256 regions (crop #3 of 4) where M3M RE/NIR lack corner vignetting
            self.indices = np.arange(3, rgb_all.shape[0], 4, dtype=np.int64)
        else:
            self.indices = np.arange(0, rgb_all.shape[0], dtype=np.int64)
        self.rgb = rgb_all
        self.ms4 = ms4_all
        self.mask = mask_all
        self.crop_size = crop_size
        self.is_train = is_train
        self.enable_radiometric = enable_radiometric

    def __len__(self) -> int:
        return int(len(self.indices))

    def __getitem__(self, idx: int) -> Tuple[torch.Tensor, torch.Tensor, torch.Tensor]:
        real_idx = int(self.indices[idx])
        rgb = self.rgb[real_idx].astype(np.float32) / 255.0
        ms4 = self.ms4[real_idx].astype(np.float32) / 65535.0
        mask = self.mask[real_idx].astype(np.float32)

        h, w, _ = rgb.shape
        ps = self.crop_size
        if ps < h or ps < w:
            if self.is_train:
                y0 = np.random.randint(0, h - ps + 1)
                x0 = np.random.randint(0, w - ps + 1)
            else:
                y0 = (h - ps) // 2
                x0 = (w - ps) // 2
            rgb = rgb[y0 : y0 + ps, x0 : x0 + ps]
            ms4 = ms4[y0 : y0 + ps, x0 : x0 + ps]

        if self.is_train:
            rgb, ms4 = apply_p4rtk_domain_aug(rgb, ms4, enable_radiometric=self.enable_radiometric)

        rgb_t = torch.from_numpy(np.ascontiguousarray(rgb.transpose(2, 0, 1)))
        ms4_t = torch.from_numpy(np.ascontiguousarray(ms4.transpose(2, 0, 1)))
        mask_t = torch.from_numpy(mask)
        return rgb_t, ms4_t, mask_t


class CorrelationEnhancedBiophysicalLoss(nn.Module):
    """BiophysicalSpectralLoss + direct weighted MSE on bands & NDVI/NDRE (directly maximizes PSNR & R2)."""

    def __init__(self, w_mse: float = 4.0, w_vi_mse: float = 1.5) -> None:
        super().__init__()
        self.base = BiophysicalSpectralLoss(w_l1=1.0, w_mrae=0.5, w_sam=0.25, w_grad=0.35, w_vi=0.65)
        self.w_mse = w_mse
        self.w_vi_mse = w_vi_mse

    def forward(
        self,
        pred: torch.Tensor,
        target: torch.Tensor,
        band_mask: torch.Tensor | None = None,
    ) -> Tuple[torch.Tensor, Dict[str, float]]:
        base_loss, parts = self.base(pred, target, band_mask)
        b, _, h, w = pred.shape
        if band_mask is None:
            mask = torch.ones((b, 4), device=pred.device, dtype=pred.dtype)
        else:
            mask = band_mask.to(device=pred.device, dtype=pred.dtype)

        # Direct weighted MSE (boost RE & NIR to lift both PSNR and R^2 without amplitude drift)
        bw = torch.tensor([1.0, 1.0, 1.8, 2.0], device=pred.device, dtype=pred.dtype)[None, :, None, None]
        w_mask4 = mask[:, :, None, None] * bw
        mse = (((pred - target) ** 2) * w_mask4).sum() / (w_mask4.sum() * h * w).clamp(min=1.0)

        vi_mse_terms = []
        ndvi_m = (mask[:, 1] * mask[:, 3])[:, None, None, None]
        if ndvi_m.sum() > 0:
            vi_mse_terms.append((((compute_ndvi(pred) - compute_ndvi(target)) ** 2) * ndvi_m).sum() / (ndvi_m.sum() * h * w))
        ndre_m = (mask[:, 2] * mask[:, 3])[:, None, None, None]
        if ndre_m.sum() > 0:
            vi_mse_terms.append((((compute_ndre(pred) - compute_ndre(target)) ** 2) * ndre_m).sum() / (ndre_m.sum() * h * w))
        vi_mse = sum(vi_mse_terms) / len(vi_mse_terms) if vi_mse_terms else torch.tensor(0.0, device=pred.device)

        total = base_loss + self.w_mse * mse + self.w_vi_mse * vi_mse
        parts["mse"] = float(mse.detach().item())
        parts["vi_mse"] = float(vi_mse.detach().item())
        parts["loss"] = float(total.detach().item())
        return total, parts


@torch.no_grad()
def update_ema(ema_model: nn.Module, model: nn.Module, decay: float = 0.992) -> None:
    for ep, mp in zip(ema_model.parameters(), model.parameters()):
        ep.data.mul_(decay).add_(mp.data, alpha=1.0 - decay)
    for eb, mb in zip(ema_model.buffers(), model.buffers()):
        eb.data.copy_(mb.data)


@torch.no_grad()
def evaluate_model(
    model: nn.Module,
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

    pred_cat = np.concatenate(preds_all, axis=0)
    gt_cat = np.concatenate(gts_all, axis=0)
    mask_cat = np.concatenate(masks_all, axis=0)
    metrics = evaluate_spectral_metrics(pred_cat, gt_cat, mask_cat)
    return total_loss / max(n_batches, 1), metrics, vis_samples


def main() -> None:
    parser = argparse.ArgumentParser(description="v2 Multi-Scale EMA Training for PhenoPhysSpectralNet")
    parser.add_argument("--weedyrice_dir", required=True)
    parser.add_argument("--gd_dir", required=True)
    parser.add_argument("--cache_dir", required=True)
    parser.add_argument("--resume", required=True)
    parser.add_argument("--out_dir", required=True)
    parser.add_argument("--crop_size", type=int, default=192)
    parser.add_argument("--epochs", type=int, default=8)
    parser.add_argument("--batch_size", type=int, default=12)
    parser.add_argument("--max_batches_per_epoch", type=int, default=110)
    parser.add_argument("--lr", type=float, default=7e-4)
    parser.add_argument("--ema_decay", type=float, default=0.990)
    parser.add_argument("--base_ch", type=int, default=24)
    parser.add_argument("--no_radiometric_aug", action="store_true")
    parser.add_argument("--center_only", action="store_true")
    parser.add_argument("--cache_only", action="store_true")
    parser.add_argument("--eval_only", action="store_true")
    parser.add_argument("--seed", type=int, default=102)
    args = parser.parse_args()

    torch.manual_seed(args.seed)
    np.random.seed(args.seed)
    os.makedirs(args.out_dir, exist_ok=True)

    meta = build_fast_native_cache(args.weedyrice_dir, args.gd_dir, args.cache_dir, crops_per_train_img=4, patch_size=256)
    if args.cache_only:
        print("Cache build complete (--cache_only). Exiting.", flush=True)
        return

    device = torch.device("cuda" if torch.cuda.is_available() else "cpu")
    print(f"=== v2 Training on {device} | crop={args.crop_size} | lr={args.lr} | epochs={args.epochs} | center_only={args.center_only} ===", flush=True)

    train_ds = FastCachedPatchDataset(
        args.cache_dir,
        "train",
        crop_size=args.crop_size,
        is_train=True,
        enable_radiometric=not args.no_radiometric_aug,
        center_only=args.center_only,
    )
    val_ds = FastCachedPatchDataset(args.cache_dir, "val", crop_size=256, is_train=False)
    test_ds = FastCachedPatchDataset(args.cache_dir, "test", crop_size=256, is_train=False)

    train_loader = DataLoader(train_ds, batch_size=args.batch_size, shuffle=True, num_workers=0, drop_last=True)
    val_loader = DataLoader(val_ds, batch_size=12, shuffle=False, num_workers=0)
    test_loader = DataLoader(test_ds, batch_size=12, shuffle=False, num_workers=0)

    model = build_model("phenophys_lite", base_ch=args.base_ch).to(device)
    prev = torch.load(args.resume, map_location=device, weights_only=False)
    model.load_state_dict(prev["model_state_dict"])
    ema_model = copy.deepcopy(model).eval()
    print(f"[Resumed] Loaded {args.resume} (params={sum(p.numel() for p in model.parameters()):,})", flush=True)

    eval_criterion = BiophysicalSpectralLoss()
    train_criterion = CorrelationEnhancedBiophysicalLoss(w_mse=4.0, w_vi_mse=1.5)

    base_val_loss, base_val_m, _ = evaluate_model(model, val_loader, device, eval_criterion)
    print(
        f"[Baseline Val @ 256x256] loss={base_val_loss:.4f} | PSNR={base_val_m['PSNR_mean']:.2f}dB "
        f"SSIM={base_val_m['SSIM_mean']:.4f} SAM={base_val_m['SAM_deg']:.2f}deg "
        f"RE_R2={base_val_m['R2_RE_730nm']:.3f} NIR_R2={base_val_m['R2_NIR_860nm']:.3f} "
        f"NDVI_R2={base_val_m['NDVI_R2']:.3f} NDRE_R2={base_val_m['NDRE_R2']:.3f}",
        flush=True,
    )

    best_ckpt_path = os.path.join(args.out_dir, "best_phenophys_rgb_to_m3m_v2.pt")
    best_val_loss = base_val_loss
    torch.save(
        {
            "arch": "phenophys_lite",
            "base_ch": args.base_ch,
            "band_names": M3M_BAND_NAMES,
            "epoch": 0,
            "val_loss": base_val_loss,
            "val_metrics": base_val_m,
            "model_state_dict": model.state_dict(),
        },
        best_ckpt_path,
    )

    history = []
    if not args.eval_only:
        optimizer = torch.optim.AdamW(model.parameters(), lr=args.lr, weight_decay=1e-4)
        scheduler = torch.optim.lr_scheduler.CosineAnnealingLR(optimizer, T_max=args.epochs, eta_min=args.lr * 0.05)

        for epoch in range(1, args.epochs + 1):
            t0 = time.time()
            model.train()
            tr_loss_sum = 0.0
            n_b = 0
            for rgb, ms4, mask in train_loader:
                rgb, ms4, mask = rgb.to(device), ms4.to(device), mask.to(device)
                optimizer.zero_grad(set_to_none=True)
                pred = model(rgb)
                loss, _ = train_criterion(pred, ms4, mask)
                loss.backward()
                torch.nn.utils.clip_grad_norm_(model.parameters(), 1.5)
                optimizer.step()
                update_ema(ema_model, model, decay=args.ema_decay)
                tr_loss_sum += float(loss.item())
                n_b += 1
                if args.max_batches_per_epoch > 0 and n_b >= args.max_batches_per_epoch:
                    break
            scheduler.step()

            if epoch == args.epochs:
                v_live_loss, v_live_m, _ = evaluate_model(model, val_loader, device, eval_criterion)
                v_ema_loss, v_ema_m, _ = evaluate_model(ema_model, val_loader, device, eval_criterion)
                if v_ema_loss <= v_live_loss:
                    cand_loss, cand_m, cand_model, cand_tag = v_ema_loss, v_ema_m, ema_model, "EMA"
                else:
                    cand_loss, cand_m, cand_model, cand_tag = v_live_loss, v_live_m, model, "LIVE"
            else:
                cand_loss, cand_m, _ = evaluate_model(ema_model, val_loader, device, eval_criterion)
                cand_model, cand_tag = ema_model, "EMA"

            ep_sec = time.time() - t0
            marker = ""
            if cand_loss < best_val_loss:
                best_val_loss = cand_loss
                marker = f" *BEST-{cand_tag}*"
                torch.save(
                    {
                        "arch": "phenophys_lite",
                        "base_ch": args.base_ch,
                        "band_names": M3M_BAND_NAMES,
                        "epoch": epoch,
                        "variant": cand_tag,
                        "val_loss": cand_loss,
                        "val_metrics": cand_m,
                        "model_state_dict": cand_model.state_dict(),
                    },
                    best_ckpt_path,
                )

            row = {"epoch": epoch, "sec": round(ep_sec, 1), "tr_loss": round(tr_loss_sum / max(n_b, 1), 5), "val_loss": round(cand_loss, 5), "tag": cand_tag, **cand_m}
            history.append(row)
            print(
                f"Ep {epoch:02d}/{args.epochs} ({ep_sec:.1f}s) | tr={tr_loss_sum/max(n_b,1):.4f} val({cand_tag})={cand_loss:.4f} | "
                f"PSNR={cand_m['PSNR_mean']:.2f}dB SSIM={cand_m['SSIM_mean']:.4f} SAM={cand_m['SAM_deg']:.2f}deg "
                f"RE_R2={cand_m['R2_RE_730nm']:.3f} NIR_R2={cand_m['R2_NIR_860nm']:.3f} "
                f"NDVI_R2={cand_m['NDVI_R2']:.3f} NDRE_R2={cand_m['NDRE_R2']:.3f}{marker}",
                flush=True,
            )

    best_ckpt = torch.load(best_ckpt_path, map_location=device, weights_only=False)
    model.load_state_dict(best_ckpt["model_state_dict"])
    test_loss, test_m, test_vis = evaluate_model(model, test_loader, device, eval_criterion)
    save_comparison_grid(test_vis, os.path.join(args.out_dir, "test_comparison_grid_v2.png"))

    onnx_path = os.path.join(args.out_dir, "phenophys_rgb_to_m3m_v2.onnx")
    onnx_diff = export_verified_onnx(model, onnx_path, patch_size=256)

    report = {
        "best_epoch": best_ckpt["epoch"],
        "best_variant": best_ckpt.get("variant", "BASE"),
        "val_loss": best_ckpt["val_loss"],
        "val_metrics": best_ckpt["val_metrics"],
        "heldout_test_loss": round(test_loss, 5),
        "heldout_test_208_images_256x256": test_m,
        "onnx_max_abs_diff": onnx_diff,
        "history": history,
    }
    rep_path = os.path.join(args.out_dir, "training_report_v2.json")
    with open(rep_path, "w") as f:
        json.dump(report, f, indent=2)
    print("\n=== HELD-OUT TEST METRICS (208 UNSEEN VIETNAM M3M @ 256x256) ===", flush=True)
    print(json.dumps(test_m, indent=2), flush=True)


if __name__ == "__main__":
    main()
