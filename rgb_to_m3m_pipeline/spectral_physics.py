"""Physical spectral utilities, visible vegetation indices, M3M indices, and evaluation metrics."""
from __future__ import annotations

import math
from typing import Dict, Optional, Tuple

import numpy as np
import torch
import torch.nn as nn


M3M_BAND_NAMES = ("G_560nm", "R_650nm", "RE_730nm", "NIR_860nm")
M3M_CENTER_WAVELENGTHS_NM = (560, 650, 730, 860)


class VisibleVIStem(nn.Module):
    """Differentiable, ONNX-exportable stem deriving 5 visible VIs from RGB.

    Input:  rgb (B, 3, H, W) in [0, 1] ordered [R, G, B]
    Output: feat (B, 8, H, W) ordered [R, G, B, ExG, VARI, GLI, NGRDI, ExR]
    """

    def __init__(self, eps: float = 1e-4) -> None:
        super().__init__()
        self.eps = eps

    def forward(self, rgb: torch.Tensor) -> torch.Tensor:
        r = rgb[:, 0:1, :, :]
        g = rgb[:, 1:2, :, :]
        b = rgb[:, 2:3, :, :]
        eps = self.eps

        exg = 2.0 * g - r - b
        vari = torch.clamp((g - r) / (g + r - b + eps).abs().clamp(min=eps), -2.0, 2.0) * 0.5
        gli = (2.0 * g - r - b) / (2.0 * g + r + b + eps)
        ngrdi = (g - r) / (g + r + eps)
        exr = 1.4 * r - g

        return torch.cat([rgb, exg, vari, gli, ngrdi, exr], dim=1)


def compute_ndvi(ms4: torch.Tensor, eps: float = 1e-5) -> torch.Tensor:
    """Compute NDVI = (NIR - R) / (NIR + R + eps) from [G, R, RE, NIR]."""
    r = ms4[:, 1:2]
    nir = ms4[:, 3:4]
    return (nir - r) / (nir + r + eps)


def compute_ndre(ms4: torch.Tensor, eps: float = 1e-5) -> torch.Tensor:
    """Compute NDRE = (NIR - RE) / (NIR + RE + eps) from [G, R, RE, NIR]."""
    re = ms4[:, 2:3]
    nir = ms4[:, 3:4]
    return (nir - re) / (nir + re + eps)


def compute_gndvi(ms4: torch.Tensor, eps: float = 1e-5) -> torch.Tensor:
    """Compute GNDVI = (NIR - G) / (NIR + G + eps) from [G, R, RE, NIR]."""
    g = ms4[:, 0:1]
    nir = ms4[:, 3:4]
    return (nir - g) / (nir + g + eps)


def calibrate_p4rtk_rgb(
    rgb_float: np.ndarray,
    gray_card_roi: Optional[Tuple[int, int, int, int]] = None,
    gray_card_reflectance: float = 0.18,
    auto_exposure_ref: float = 0.42,
) -> np.ndarray:
    """Normalize Phantom 4 RTK RGB to reduce cross-sensor radiometric shift vs Mavic 3M.

    Args:
        rgb_float: (H, W, 3) float32 image in [0, 1].
        gray_card_roi: Optional (y1, y2, x1, x2) box over an 18% or 50% reflectance panel.
        gray_card_reflectance: Known reflectance of the reference panel (default 0.18).
        auto_exposure_ref: Target luminance median if no gray card is available.
    """
    img = np.clip(rgb_float.astype(np.float32), 0.0, 1.0)
    if gray_card_roi is not None:
        y1, y2, x1, x2 = gray_card_roi
        patch = img[y1:y2, x1:x2, :]
        means = np.maximum(patch.mean(axis=(0, 1)), 1e-4)
        gains = gray_card_reflectance / means
        img = np.clip(img * gains[None, None, :], 0.0, 1.0)
        return img

    # Gentle gray-world + luminance anchor when no calibration panel was captured
    luma = 0.299 * img[..., 0] + 0.587 * img[..., 1] + 0.114 * img[..., 2]
    med = float(np.median(luma))
    if med > 0.05:
        scale = float(np.clip(auto_exposure_ref / med, 0.75, 1.35))
        img = np.clip(img * scale, 0.0, 1.0)
    return img


def _ssim_2d(pred: np.ndarray, target: np.ndarray, data_range: float = 1.0) -> float:
    """Fast box-windowed SSIM on 2D arrays in [0, 1] without heavy dependencies."""
    c1 = (0.01 * data_range) ** 2
    c2 = (0.03 * data_range) ** 2
    mu_x = pred.mean()
    mu_y = target.mean()
    sigma_x = pred.var()
    sigma_y = target.var()
    sigma_xy = ((pred - mu_x) * (target - mu_y)).mean()
    num = (2 * mu_x * mu_y + c1) * (2 * sigma_xy + c2)
    den = (mu_x ** 2 + mu_y ** 2 + c1) * (sigma_x + sigma_y + c2)
    return float(num / max(den, 1e-12))


def _r2_score(pred: np.ndarray, target: np.ndarray) -> float:
    p = pred.reshape(-1).astype(np.float64)
    t = target.reshape(-1).astype(np.float64)
    ss_res = np.sum((t - p) ** 2)
    ss_tot = np.sum((t - t.mean()) ** 2)
    if ss_tot < 1e-12:
        return 0.0
    return float(1.0 - ss_res / ss_tot)


def evaluate_spectral_metrics(
    pred_ms: np.ndarray,
    gt_ms: np.ndarray,
    band_mask: Optional[np.ndarray] = None,
) -> Dict[str, float]:
    """Compute quantitative metrics for predicted 4-band M3M [G, R, RE, NIR] in [0, 1].

    Args:
        pred_ms: (N, 4, H, W) float32 in [0, 1]
        gt_ms:   (N, 4, H, W) float32 in [0, 1]
        band_mask: Optional (N, 4) binary mask indicating valid GT channels per sample.
    """
    pred = np.clip(pred_ms.astype(np.float32), 0.0, 1.0)
    gt = np.clip(gt_ms.astype(np.float32), 0.0, 1.0)
    n = pred.shape[0]
    if band_mask is None:
        mask = np.ones((n, 4), dtype=np.float32)
    else:
        mask = band_mask.astype(np.float32)

    metrics: Dict[str, float] = {}
    psnrs, ssims, mraes, rmses = [], [], [], []

    for b, bname in enumerate(M3M_BAND_NAMES):
        valid_idx = np.where(mask[:, b] > 0.5)[0]
        if len(valid_idx) == 0:
            continue
        pb = pred[valid_idx, b]
        gb = gt[valid_idx, b]
        mse = float(np.mean((pb - gb) ** 2))
        rmse = math.sqrt(max(mse, 1e-12))
        psnr = 20.0 * math.log10(1.0 / max(rmse, 1e-8))
        mrae = float(np.mean(np.abs(pb - gb) / (gb + 0.05)))
        ssim_vals = [_ssim_2d(pb[i], gb[i]) for i in range(len(valid_idx))]
        ssim = float(np.mean(ssim_vals))
        r2 = _r2_score(pb, gb)

        metrics[f"PSNR_{bname}"] = round(psnr, 3)
        metrics[f"SSIM_{bname}"] = round(ssim, 4)
        metrics[f"RMSE_{bname}"] = round(rmse, 5)
        metrics[f"MRAE_{bname}"] = round(mrae, 4)
        metrics[f"R2_{bname}"] = round(r2, 4)
        psnrs.append(psnr)
        ssims.append(ssim)
        mraes.append(mrae)
        rmses.append(rmse)

    if psnrs:
        metrics["PSNR_mean"] = round(float(np.mean(psnrs)), 3)
        metrics["SSIM_mean"] = round(float(np.mean(ssims)), 4)
        metrics["RMSE_mean"] = round(float(np.mean(rmses)), 5)
        metrics["MRAE_mean"] = round(float(np.mean(mraes)), 4)

    # SAM across samples that have all 4 bands (or >=3 valid bands)
    sam_list = []
    for i in range(n):
        valid_b = np.where(mask[i] > 0.5)[0]
        if len(valid_b) < 3:
            continue
        vp = pred[i, valid_b].reshape(len(valid_b), -1)
        vg = gt[i, valid_b].reshape(len(valid_b), -1)
        dot = np.sum(vp * vg, axis=0)
        denom = np.linalg.norm(vp, axis=0) * np.linalg.norm(vg, axis=0) + 1e-8
        cos_sim = np.clip(dot / denom, -1.0, 1.0)
        angles_deg = np.degrees(np.arccos(cos_sim))
        sam_list.append(float(np.mean(angles_deg)))
    if sam_list:
        metrics["SAM_deg"] = round(float(np.mean(sam_list)), 3)

    # NDVI (needs R=1 and NIR=3)
    ndvi_idx = np.where((mask[:, 1] > 0.5) & (mask[:, 3] > 0.5))[0]
    if len(ndvi_idx) > 0:
        p_ndvi = (pred[ndvi_idx, 3] - pred[ndvi_idx, 1]) / (pred[ndvi_idx, 3] + pred[ndvi_idx, 1] + 1e-5)
        g_ndvi = (gt[ndvi_idx, 3] - gt[ndvi_idx, 1]) / (gt[ndvi_idx, 3] + gt[ndvi_idx, 1] + 1e-5)
        metrics["NDVI_MAE"] = round(float(np.mean(np.abs(p_ndvi - g_ndvi))), 4)
        metrics["NDVI_RMSE"] = round(float(np.sqrt(np.mean((p_ndvi - g_ndvi) ** 2))), 4)
        metrics["NDVI_R2"] = round(_r2_score(p_ndvi, g_ndvi), 4)

    # NDRE (needs RE=2 and NIR=3)
    ndre_idx = np.where((mask[:, 2] > 0.5) & (mask[:, 3] > 0.5))[0]
    if len(ndre_idx) > 0:
        p_ndre = (pred[ndre_idx, 3] - pred[ndre_idx, 2]) / (pred[ndre_idx, 3] + pred[ndre_idx, 2] + 1e-5)
        g_ndre = (gt[ndre_idx, 3] - gt[ndre_idx, 2]) / (gt[ndre_idx, 3] + gt[ndre_idx, 2] + 1e-5)
        metrics["NDRE_MAE"] = round(float(np.mean(np.abs(p_ndre - g_ndre))), 4)
        metrics["NDRE_RMSE"] = round(float(np.sqrt(np.mean((p_ndre - g_ndre) ** 2))), 4)
        metrics["NDRE_R2"] = round(_r2_score(p_ndre, g_ndre), 4)

    # GNDVI (needs G=0 and NIR=3)
    gndvi_idx = np.where((mask[:, 0] > 0.5) & (mask[:, 3] > 0.5))[0]
    if len(gndvi_idx) > 0:
        p_gndvi = (pred[gndvi_idx, 3] - pred[gndvi_idx, 0]) / (pred[gndvi_idx, 3] + pred[gndvi_idx, 0] + 1e-5)
        g_gndvi = (gt[gndvi_idx, 3] - gt[gndvi_idx, 0]) / (gt[gndvi_idx, 3] + gt[gndvi_idx, 0] + 1e-5)
        metrics["GNDVI_MAE"] = round(float(np.mean(np.abs(p_gndvi - g_gndvi))), 4)
        metrics["GNDVI_R2"] = round(_r2_score(p_gndvi, g_gndvi), 4)

    return metrics
