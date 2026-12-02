"""Physics-informed multi-term loss for RGB -> 4-band Mavic 3M reconstruction.

Supports per-sample band masks so datasets with 4 bands (WeedyRice, SriLanka)
and 3 bands (GD-RGBMS-DB: G, RE, NIR) can be trained jointly without corrupting
missing channels.
"""
from __future__ import annotations

import torch
import torch.nn as nn
import torch.nn.functional as F

from spectral_physics import compute_gndvi, compute_ndre, compute_ndvi


class BiophysicalSpectralLoss(nn.Module):
    def __init__(
        self,
        w_l1: float = 1.0,
        w_mrae: float = 0.5,
        w_sam: float = 0.25,
        w_grad: float = 0.35,
        w_vi: float = 0.6,
    ) -> None:
        super().__init__()
        self.w_l1 = w_l1
        self.w_mrae = w_mrae
        self.w_sam = w_sam
        self.w_grad = w_grad
        self.w_vi = w_vi

    def _masked_spatial_grad_l1(
        self, pred: torch.Tensor, target: torch.Tensor, mask4: torch.Tensor
    ) -> torch.Tensor:
        dx_p = pred[:, :, :, 1:] - pred[:, :, :, :-1]
        dx_t = target[:, :, :, 1:] - target[:, :, :, :-1]
        dy_p = pred[:, :, 1:, :] - pred[:, :, :-1, :]
        dy_t = target[:, :, 1:, :] - target[:, :, :-1, :]
        denom = mask4.sum().clamp(min=1.0)
        lx = ((dx_p - dx_t).abs() * mask4).sum() / (denom * dx_p.shape[2] * dx_p.shape[3])
        ly = ((dy_p - dy_t).abs() * mask4).sum() / (denom * dy_p.shape[2] * dy_p.shape[3])
        return 0.5 * (lx + ly)

    def forward(
        self,
        pred: torch.Tensor,
        target: torch.Tensor,
        band_mask: torch.Tensor | None = None,
    ) -> tuple[torch.Tensor, dict[str, float]]:
        b, c, h, w = pred.shape
        if band_mask is None:
            mask = torch.ones((b, c), device=pred.device, dtype=pred.dtype)
        else:
            mask = band_mask.to(device=pred.device, dtype=pred.dtype)
        mask4 = mask[:, :, None, None]
        valid_elems = (mask4.sum() * h * w).clamp(min=1.0)

        # 1. Weighted L1 (slightly boost RE & NIR which are harder than G/R)
        band_weights = torch.tensor([1.0, 1.0, 1.3, 1.5], device=pred.device, dtype=pred.dtype)[None, :, None, None]
        w_mask4 = mask4 * band_weights
        l1 = ((pred - target).abs() * w_mask4).sum() / (w_mask4.sum() * h * w).clamp(min=1.0)

        # 2. Stabilized MRAE (Mean Relative Absolute Error)
        mrae = (((pred - target).abs() / (target.abs() + 0.05)) * mask4).sum() / valid_elems

        # 3. Spectral Angle Mapper (cosine dissimilarity across valid spectral vector)
        vp = pred * mask4
        vt = target * mask4
        dot = (vp * vt).sum(dim=1)
        norm = torch.sqrt((vp * vp).sum(dim=1).clamp(min=1e-8) * (vt * vt).sum(dim=1).clamp(min=1e-8))
        sam = (1.0 - (dot / norm).clamp(-1.0, 1.0)).mean()

        # 4. Spatial Gradient Loss (preserves leaf & panicle micro-textures)
        grad_loss = self._masked_spatial_grad_l1(pred, target, mask4)

        # 5. Biophysical Vegetation Index Consistency (NDVI, NDRE, GNDVI)
        vi_terms = []
        ndvi_m = (mask[:, 1] * mask[:, 3])[:, None, None, None]
        if ndvi_m.sum() > 0:
            vi_terms.append(((compute_ndvi(pred) - compute_ndvi(target)).abs() * ndvi_m).sum() / (ndvi_m.sum() * h * w))
        ndre_m = (mask[:, 2] * mask[:, 3])[:, None, None, None]
        if ndre_m.sum() > 0:
            vi_terms.append(((compute_ndre(pred) - compute_ndre(target)).abs() * ndre_m).sum() / (ndre_m.sum() * h * w))
        gndvi_m = (mask[:, 0] * mask[:, 3])[:, None, None, None]
        if gndvi_m.sum() > 0:
            vi_terms.append(((compute_gndvi(pred) - compute_gndvi(target)).abs() * gndvi_m).sum() / (gndvi_m.sum() * h * w))
        vi_loss = sum(vi_terms) / len(vi_terms) if vi_terms else torch.tensor(0.0, device=pred.device)

        total = (
            self.w_l1 * l1
            + self.w_mrae * mrae
            + self.w_sam * sam
            + self.w_grad * grad_loss
            + self.w_vi * vi_loss
        )
        parts = {
            "loss": float(total.detach().item()),
            "l1": float(l1.detach().item()),
            "mrae": float(mrae.detach().item()),
            "sam": float(sam.detach().item()),
            "grad": float(grad_loss.detach().item()),
            "vi": float(vi_loss.detach().item()),
        }
        return total, parts
