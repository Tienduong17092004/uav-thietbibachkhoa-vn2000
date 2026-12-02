"""Cross-sensor Phantom 4 RTK -> Mavic 3M radiometric & geometric augmentations."""
from __future__ import annotations

import random
from typing import Tuple

import cv2
import numpy as np


def apply_p4rtk_domain_aug(
    rgb: np.ndarray,
    ms4: np.ndarray,
    enable_radiometric: bool = True,
) -> Tuple[np.ndarray, np.ndarray]:
    """Apply geometric augs (both RGB & MS4) + cross-sensor P4 RTK ISP augs (RGB only).

    Args:
        rgb: (H, W, 3) float32 in [0, 1]
        ms4: (H, W, 4) float32 in [0, 1]
    """
    # 1. Exact geometric flips & 90-degree rotations (shared)
    if random.random() < 0.5:
        rgb = np.ascontiguousarray(rgb[:, ::-1, :])
        ms4 = np.ascontiguousarray(ms4[:, ::-1, :])
    if random.random() < 0.5:
        rgb = np.ascontiguousarray(rgb[::-1, :, :])
        ms4 = np.ascontiguousarray(ms4[::-1, :, :])
    k = random.randint(0, 3)
    if k > 0:
        rgb = np.ascontiguousarray(np.rot90(rgb, k))
        ms4 = np.ascontiguousarray(np.rot90(ms4, k))

    if not enable_radiometric:
        return rgb, ms4

    rgb_out = rgb.copy()

    # 2. Simulate cross-camera exposure/gamma difference (calibrated Phantom 4 RTK 1" vs M3M 4/3")
    if random.random() < 0.55:
        gain = random.uniform(0.92, 1.08)
        gamma = random.uniform(0.95, 1.05)
        rgb_out = np.clip((rgb_out * gain) ** gamma, 0.0, 1.0)

    # 3. Simulate white-balance & mild Bayer Spectral Response shift
    if random.random() < 0.50:
        wb = np.array(
            [random.uniform(0.96, 1.04), random.uniform(0.97, 1.03), random.uniform(0.95, 1.05)],
            dtype=np.float32,
        )
        rgb_out = np.clip(rgb_out * wb[None, None, :], 0.0, 1.0)

    # 4. Mild cross-channel Bayer mixing matrix (simulates different RGB camera filters)
    if random.random() < 0.30:
        eps = np.random.uniform(-0.025, 0.025, size=(3, 3)).astype(np.float32)
        mat = np.eye(3, dtype=np.float32) + eps
        mat /= mat.sum(axis=1, keepdims=True)
        rgb_out = np.clip(rgb_out @ mat.T, 0.0, 1.0)

    # 5. Mild sensor noise / optical PSF difference
    if random.random() < 0.25:
        sigma = random.uniform(0.002, 0.010)
        rgb_out = np.clip(rgb_out + np.random.normal(0.0, sigma, size=rgb_out.shape).astype(np.float32), 0.0, 1.0)
    if random.random() < 0.20:
        rgb_out = cv2.GaussianBlur(rgb_out, (3, 3), sigmaX=random.uniform(0.3, 0.65))

    return rgb_out.astype(np.float32), ms4.astype(np.float32)
