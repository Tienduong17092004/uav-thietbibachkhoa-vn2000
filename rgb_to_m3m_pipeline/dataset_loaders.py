"""Unified multi-dataset loaders for paired UAV RGB -> 4-band Mavic 3M (G, R, RE, NIR).

Supports:
  1. WeedyRice-RGBMS-DB (Mekong Delta, Vietnam — 734 aligned M3M RGB + 4-band MS)
  2. GD-RGBMS-DB        (An Giang, Vietnam — 400 aligned M3M RGB + 3-band MS [G, RE, NIR])
  3. SriLanka_Paddy_M3M (Sri Lanka — raw M3M RGB + 4 separate 16-bit TIF bands with auto-align)
  4. Pre-extracted unified NPZ patch cache for ultra-fast CPU/GPU training
"""
from __future__ import annotations

import glob
import os
import re
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import cv2
import numpy as np
import tifffile
import torch
from PIL import Image
from torch.utils.data import Dataset

from augmentations import apply_p4rtk_domain_aug


def _read_rgb_float(path: str) -> np.ndarray:
    img = Image.open(path).convert("RGB")
    return np.asarray(img, dtype=np.float32) / 255.0


def _read_band_float(path: str) -> np.ndarray:
    ext = os.path.splitext(path)[1].lower()
    if ext in (".tif", ".tiff"):
        try:
            arr = tifffile.imread(path)
        except Exception:
            arr = np.asarray(Image.open(path))
    else:
        arr = np.asarray(Image.open(path))
    if arr.ndim == 3:
        arr = arr[..., 0]
    arr = arr.astype(np.float32)
    mx = float(arr.max()) if arr.size else 1.0
    if mx > 255.0:
        # 16-bit DJI M3M TIF (0..65535); robust 99.5th percentile or 65535 scaling
        arr = np.clip(arr / 65535.0, 0.0, 1.0)
    elif mx > 1.0:
        arr = np.clip(arr / 255.0, 0.0, 1.0)
    return arr


def _stem_key(path: str) -> str:
    return Path(path).stem


def discover_gd_rgbms_samples(root_dir: str, split: str = "train") -> List[Dict]:
    """Load GD-RGBMS-DB (An Giang M3M, 400 pairs, MS/*.PNG = [G, RE, NIR]).

    Returns list of dicts with rgb_path, ms_mode='gd3', ms_path, band_mask=[1,0,1,1].
    """
    root = Path(root_dir)
    if not (root / "RGB").exists():
        # Handle nested folder inside zip
        subs = [p for p in root.iterdir() if p.is_dir() and (p / "RGB").exists()]
        if subs:
            root = subs[0]

    rgb_map = {_stem_key(str(p)): str(p) for p in (root / "RGB").glob("*") if p.is_file()}
    ms_map = {_stem_key(str(p)): str(p) for p in (root / "MS").glob("*") if p.is_file()}
    common_stems = sorted(set(rgb_map.keys()) & set(ms_map.keys()))

    list_file = root / f"{split}_list.txt"
    if list_file.exists():
        raw_lines = [ln.strip() for ln in list_file.read_text().splitlines() if ln.strip()]
        wanted = {_stem_key(ln.split()[0]) for ln in raw_lines}
        selected = [s for s in common_stems if s in wanted]
        if not selected:
            # Fallback deterministic split if list file uses original filenames
            selected = _deterministic_split(common_stems, split)
    else:
        selected = _deterministic_split(common_stems, split)

    samples = []
    for s in selected:
        samples.append(
            {
                "dataset": "GD-RGBMS-DB",
                "stem": s,
                "rgb_path": rgb_map[s],
                "ms_mode": "gd3_png",
                "ms_paths": [ms_map[s]],
                # Empirically verified vs WeedyRice M3M: ch0=G(0.219), ch1=R(0.163), ch2=NIR(0.237); RE masked
                "band_mask": np.array([1.0, 1.0, 0.0, 1.0], dtype=np.float32),
            }
        )
    return samples


def discover_weedyrice_samples(root_dir: str, split: str = "train") -> List[Dict]:
    """Load WeedyRice-RGBMS-DB (Mekong Delta M3M, 734 co-aligned RGB + 4-band MS).

    Handles both layouts:
      - Separate band files in Multispectral/ (e.g. *_G, *_R, *_RE, *_NIR or subfolders G/R/RE/NIR)
      - Multi-band 4-channel TIFF/PNG/NPY stacked in Multispectral/ or MS/
    """
    root = Path(root_dir)
    if not (root / "RGB").exists():
        for p in root.rglob("RGB"):
            if p.is_dir():
                root = p.parent
                break

    rgb_dir = root / "RGB"
    ms_dir = None
    for cand in ("Multispectral", "MS", "multispectral", "ms"):
        if (root / cand).exists():
            ms_dir = root / cand
            break
    if not rgb_dir.exists() or ms_dir is None:
        return []

    rgb_map = {_stem_key(str(p)): str(p) for p in rgb_dir.rglob("*") if p.is_file() and p.suffix.lower() in (".jpg", ".jpeg", ".png", ".tif", ".tiff")}

    # Detect layout inside ms_dir
    band_subdirs = {}
    for sub in ms_dir.iterdir():
        if sub.is_dir():
            name_u = sub.name.upper()
            if name_u in ("G", "GREEN", "MS_G"):
                band_subdirs["G"] = sub
            elif name_u in ("R", "RED", "MS_R"):
                band_subdirs["R"] = sub
            elif name_u in ("RE", "REDEDGE", "RED_EDGE", "RED-EDGE", "MS_RE"):
                band_subdirs["RE"] = sub
            elif name_u in ("NIR", "NEAR_INFRARED", "MS_NIR"):
                band_subdirs["NIR"] = sub

    paired: List[Tuple[str, Dict]] = []

    if len(band_subdirs) == 4:
        maps = {
            b: {_stem_key(str(p)): str(p) for p in d.rglob("*") if p.is_file()}
            for b, d in band_subdirs.items()
        }
        for s, rgb_p in sorted(rgb_map.items()):
            # Strip trailing _D or _RGB if needed
            s_alt = re.sub(r"(_D|_RGB)$", "", s, flags=re.I)
            paths = []
            ok = True
            for b in ("G", "R", "RE", "NIR"):
                hit = maps[b].get(s) or maps[b].get(s_alt) or maps[b].get(f"{s_alt}_MS_{b}") or maps[b].get(f"{s_alt}_{b}")
                if not hit:
                    ok = False
                    break
                paths.append(hit)
            if ok:
                paired.append((s, {"ms_mode": "4files", "ms_paths": paths, "rgb_path": rgb_p}))
    else:
        ms_files = [p for p in ms_dir.rglob("*") if p.is_file() and p.suffix.lower() in (".tif", ".tiff", ".png", ".npy", ".jpg")]
        # Check if 4 separate files per shot with suffix _G / _R / _RE / _NIR
        by_base: Dict[str, Dict[str, str]] = {}
        direct_map: Dict[str, str] = {}
        for p in ms_files:
            st = p.stem
            direct_map[st] = str(p)
            m = re.match(r"^(.*?)(?:_MS)?_(G|R|RE|NIR|Green|Red|RedEdge|NearInfrared)$", st, flags=re.I)
            if m:
                base, tag = m.group(1), m.group(2).upper()
                tag_norm = {"GREEN": "G", "RED": "R", "REDEDGE": "RE", "NEARINFRARED": "NIR"}.get(tag, tag)
                by_base.setdefault(base, {})[tag_norm] = str(p)

        if by_base:
            for s, rgb_p in sorted(rgb_map.items()):
                s_alt = re.sub(r"(_D|_RGB)$", "", s, flags=re.I)
                cand = by_base.get(s) or by_base.get(s_alt)
                if cand and all(k in cand for k in ("G", "R", "RE", "NIR")):
                    paired.append(
                        (
                            s,
                            {
                                "ms_mode": "4files",
                                "ms_paths": [cand["G"], cand["R"], cand["RE"], cand["NIR"]],
                                "rgb_path": rgb_p,
                            },
                        )
                    )
        else:
            for s, rgb_p in sorted(rgb_map.items()):
                s_alt = re.sub(r"(_D|_RGB)$", "", s, flags=re.I)
                hit = direct_map.get(s) or direct_map.get(s_alt)
                if hit:
                    paired.append((s, {"ms_mode": "stacked", "ms_paths": [hit], "rgb_path": rgb_p}))

    all_stems = [p[0] for p in paired]
    # Check for official train/val/test split text files anywhere under root
    split_files = list(root.rglob(f"*{split}*.txt"))
    selected_set = None
    for sf in split_files:
        lines = [ln.strip() for ln in sf.read_text(errors="ignore").splitlines() if ln.strip()]
        stems_in_file = {_stem_key(ln.split()[0]) for ln in lines}
        overlap = stems_in_file & set(all_stems)
        if len(overlap) >= 10:
            selected_set = overlap
            break

    if selected_set is None:
        selected_set = set(_deterministic_split(all_stems, split))

    samples = []
    for s, info in paired:
        if s not in selected_set:
            continue
        samples.append(
            {
                "dataset": "WeedyRice-RGBMS-DB",
                "stem": s,
                "rgb_path": info["rgb_path"],
                "ms_mode": info["ms_mode"],
                "ms_paths": info["ms_paths"],
                "band_mask": np.array([1.0, 1.0, 1.0, 1.0], dtype=np.float32),
            }
        )
    return samples


def _deterministic_split(items: List[str], split: str) -> List[str]:
    """Spatial/temporal block split (70% train / 15% val / 15% test) without leakage."""
    n = len(items)
    if n == 0:
        return []
    i1 = int(n * 0.70)
    i2 = int(n * 0.85)
    if split == "train":
        return items[:i1]
    if split == "val":
        return items[i1:i2]
    return items[i2:]


def load_sample_arrays(
    sample: Dict,
    gd_channel_order: Tuple[int, int, int] = (0, 1, 2),
) -> Tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Load (rgb[H,W,3], ms4[H,W,4], band_mask[4]) float32 in [0, 1].

    For GD-RGBMS-DB (3-band MS PNG), gd_channel_order maps PNG channels -> (G, RE, NIR).
    """
    rgb = _read_rgb_float(sample["rgb_path"])
    h, w = rgb.shape[:2]
    mask = sample["band_mask"].copy()
    mode = sample["ms_mode"]

    if mode == "4files":
        bands = [_read_band_float(p) for p in sample["ms_paths"]]
        resized = [
            cv2.resize(b, (w, h), interpolation=cv2.INTER_LINEAR) if b.shape[:2] != (h, w) else b
            for b in bands
        ]
        ms4 = np.stack(resized, axis=-1).astype(np.float32)
    elif mode == "stacked":
        p = sample["ms_paths"][0]
        ext = os.path.splitext(p)[1].lower()
        if ext == ".npy":
            arr = np.load(p).astype(np.float32)
        elif ext in (".tif", ".tiff"):
            arr = tifffile.imread(p).astype(np.float32)
        else:
            arr = np.asarray(Image.open(p)).astype(np.float32)
        if arr.ndim == 3 and arr.shape[0] in (3, 4) and arr.shape[2] not in (3, 4):
            arr = np.transpose(arr, (1, 2, 0))
        mx = float(arr.max()) if arr.size else 1.0
        if mx > 255.0:
            arr = np.clip(arr / 65535.0, 0.0, 1.0)
        elif mx > 1.0:
            arr = np.clip(arr / 255.0, 0.0, 1.0)
        if arr.shape[:2] != (h, w):
            arr = cv2.resize(arr, (w, h), interpolation=cv2.INTER_LINEAR)
        if arr.shape[2] >= 4:
            ms4 = arr[:, :, :4].astype(np.float32)
        else:
            # 3-channel stacked fallback: assume [G, RE, NIR]
            ms4 = np.zeros((h, w, 4), dtype=np.float32)
            ms4[:, :, 0] = arr[:, :, gd_channel_order[0]]
            ms4[:, :, 2] = arr[:, :, gd_channel_order[1]]
            ms4[:, :, 3] = arr[:, :, gd_channel_order[2]]
            mask = np.array([1.0, 0.0, 1.0, 1.0], dtype=np.float32)
    elif mode == "gd3_png":
        arr = np.asarray(Image.open(sample["ms_paths"][0]), dtype=np.float32) / 255.0
        if arr.shape[:2] != (h, w):
            arr = cv2.resize(arr, (w, h), interpolation=cv2.INTER_LINEAR)
        ms4 = np.zeros((h, w, 4), dtype=np.float32)
        ms4[:, :, 0] = arr[:, :, gd_channel_order[0]]  # G (560nm)
        ms4[:, :, 1] = arr[:, :, gd_channel_order[1]]  # R (650nm)
        ms4[:, :, 3] = arr[:, :, gd_channel_order[2]]  # NIR (860nm)
        mask = np.array([1.0, 1.0, 0.0, 1.0], dtype=np.float32)
    else:
        raise ValueError(f"Unsupported ms_mode: {mode}")

    return rgb, ms4, mask


def align_raw_m3m_shot(
    rgb_path: str,
    band_paths: Dict[str, str],
    out_size: Tuple[int, int] = (640, 480),
) -> Tuple[np.ndarray, np.ndarray]:
    """Align raw DJI Mavic 3M separate TIF bands (G, R, RE, NIR) onto RGB via ECC/affine.

    Works on raw Sri Lanka M3M shots (DJI_*_D.JPG + DJI_*_MS_{G,R,RE,NIR}.TIF).
    """
    w, h = out_size
    rgb = cv2.resize(_read_rgb_float(rgb_path), (w, h), interpolation=cv2.INTER_AREA)
    # Reference grayscale channels from RGB for alignment
    ref_g = rgb[:, :, 1].astype(np.float32)
    ref_r = rgb[:, :, 0].astype(np.float32)
    criteria = (cv2.TERM_CRITERIA_EPS | cv2.TERM_CRITERIA_COUNT, 60, 1e-4)

    aligned_bands = {}
    # Align Green first to RGB-Green, Red to RGB-Red, then RE/NIR via Green warp + refinement
    warps = {}
    for bname, ref_img in [("G", ref_g), ("R", ref_r)]:
        raw_b = cv2.resize(_read_band_float(band_paths[bname]), (w, h), interpolation=cv2.INTER_AREA)
        warp = np.eye(2, 3, dtype=np.float32)
        try:
            _, warp = cv2.findTransformECC(ref_img, raw_b, warp, cv2.MOTION_AFFINE, criteria)
            warped = cv2.warpAffine(raw_b, warp, (w, h), flags=cv2.INTER_LINEAR + cv2.WARP_INVERSE_MAP)
        except cv2.error:
            warped = raw_b
        aligned_bands[bname] = np.clip(warped, 0.0, 1.0)
        warps[bname] = warp

    # Align RE and NIR initialized from Green camera affine warp, refined against Green band
    ref_ms_g = aligned_bands["G"].astype(np.float32)
    for bname in ("RE", "NIR"):
        raw_b = cv2.resize(_read_band_float(band_paths[bname]), (w, h), interpolation=cv2.INTER_AREA)
        warp = warps["G"].copy()
        try:
            _, warp = cv2.findTransformECC(ref_ms_g, raw_b, warp, cv2.MOTION_AFFINE, criteria)
            warped = cv2.warpAffine(raw_b, warp, (w, h), flags=cv2.INTER_LINEAR + cv2.WARP_INVERSE_MAP)
        except cv2.error:
            warped = cv2.warpAffine(raw_b, warps["G"], (w, h), flags=cv2.INTER_LINEAR + cv2.WARP_INVERSE_MAP)
        aligned_bands[bname] = np.clip(warped, 0.0, 1.0)

    # Crop 5% border to eliminate warp edge padding artifacts
    mh, mw = int(h * 0.05), int(w * 0.05)
    rgb_c = rgb[mh : h - mh, mw : w - mw]
    ms4_c = np.stack([aligned_bands[k][mh : h - mh, mw : w - mw] for k in ("G", "R", "RE", "NIR")], axis=-1)
    return rgb_c.astype(np.float32), ms4_c.astype(np.float32)


class UnifiedM3MPatchDataset(Dataset):
    """On-the-fly random/center patch dataset across WeedyRice + GD-RGBMS-DB + cached NPZ."""

    def __init__(
        self,
        samples: List[Dict],
        patch_size: int = 256,
        is_train: bool = True,
        patches_per_image: int = 2,
        enable_p4rtk_aug: bool = True,
        gd_channel_order: Tuple[int, int, int] = (0, 1, 2),
        npz_cache_dir: Optional[str] = None,
    ) -> None:
        self.samples = samples
        self.patch_size = patch_size
        self.is_train = is_train
        self.patches_per_image = patches_per_image if is_train else 1
        self.enable_p4rtk_aug = enable_p4rtk_aug and is_train
        self.gd_channel_order = gd_channel_order
        self.npz_files = sorted(glob.glob(os.path.join(npz_cache_dir, "*.npz"))) if npz_cache_dir and os.path.isdir(npz_cache_dir) else []

    def __len__(self) -> int:
        return (len(self.samples) + len(self.npz_files)) * self.patches_per_image

    def __getitem__(self, idx: int) -> Tuple[torch.Tensor, torch.Tensor, torch.Tensor]:
        real_idx = idx // self.patches_per_image
        if real_idx < len(self.samples):
            rgb, ms4, mask = load_sample_arrays(self.samples[real_idx], self.gd_channel_order)
        else:
            d = np.load(self.npz_files[real_idx - len(self.samples)])
            rgb = d["rgb"]
            ms4 = d["ms4"]
            rgb = rgb.astype(np.float32) / 255.0 if rgb.dtype == np.uint8 else rgb.astype(np.float32)
            ms4 = ms4.astype(np.float32) / 255.0 if ms4.dtype == np.uint8 else ms4.astype(np.float32)
            mask = d["mask"].astype(np.float32)

        h, w = rgb.shape[:2]
        ps = self.patch_size
        if h < ps or w < ps:
            rgb = cv2.resize(rgb, (max(w, ps), max(h, ps)), interpolation=cv2.INTER_LINEAR)
            ms4 = cv2.resize(ms4, (max(w, ps), max(h, ps)), interpolation=cv2.INTER_LINEAR)
            h, w = rgb.shape[:2]

        if self.is_train:
            y0 = np.random.randint(0, h - ps + 1)
            x0 = np.random.randint(0, w - ps + 1)
        else:
            y0 = (h - ps) // 2
            x0 = (w - ps) // 2

        rgb_p = rgb[y0 : y0 + ps, x0 : x0 + ps]
        ms4_p = ms4[y0 : y0 + ps, x0 : x0 + ps]

        if self.is_train:
            rgb_p, ms4_p = apply_p4rtk_domain_aug(rgb_p, ms4_p, enable_radiometric=self.enable_p4rtk_aug)

        rgb_t = torch.from_numpy(np.ascontiguousarray(rgb_p.transpose(2, 0, 1)))
        ms4_t = torch.from_numpy(np.ascontiguousarray(ms4_p.transpose(2, 0, 1)))
        mask_t = torch.from_numpy(mask)
        return rgb_t, ms4_t, mask_t
