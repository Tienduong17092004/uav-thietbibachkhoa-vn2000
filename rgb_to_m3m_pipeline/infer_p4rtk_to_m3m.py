"""Production tiled inference: Convert DJI Phantom 4 RTK RGB (JPG / GeoTIFF) -> Virtual 4-band Mavic 3M.

Outputs:
  - <name>_virtual_M3M_4band.tif   (Float32 [G 560, R 650, RE 730, NIR 860], preserves GeoTIFF CRS/transform if present)
  - <name>_virtual_NDVI.tif        + <name>_virtual_NDVI_color.png
  - <name>_virtual_NDRE.tif        + <name>_virtual_NDRE_color.png
  - <name>_virtual_CIR_NIR_R_G.png (False-color infrared preview)
"""
from __future__ import annotations

import argparse
import os
from pathlib import Path
from typing import Optional, Tuple

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
import onnxruntime as ort
import tifffile
from PIL import Image

from spectral_physics import calibrate_p4rtk_rgb


def _hann2d(tile: int) -> np.ndarray:
    w = np.hanning(tile).astype(np.float32)
    w = np.maximum(w, 1e-3)
    return np.outer(w, w)


def run_tiled_onnx(
    rgb_hwc: np.ndarray,
    onnx_path: str,
    tile_size: int = 256,
    overlap: int = 48,
) -> np.ndarray:
    """Seamless Hann-blended sliding-window inference for arbitrarily large UAV/GeoTIFF images."""
    sess = ort.InferenceSession(onnx_path, providers=["CUDAExecutionProvider", "CPUExecutionProvider"])
    in_name = sess.get_inputs()[0].name
    out_name = sess.get_outputs()[0].name

    h, w, _ = rgb_hwc.shape
    stride = tile_size - overlap
    pad_h = max(tile_size - h, (stride - (h - tile_size) % stride) % stride if h > tile_size else 0)
    pad_w = max(tile_size - w, (stride - (w - tile_size) % stride) % stride if w > tile_size else 0)
    rgb_pad = np.pad(rgb_hwc, ((0, pad_h), (0, pad_w), (0, 0)), mode="reflect")
    hp, wp, _ = rgb_pad.shape

    accum = np.zeros((4, hp, wp), dtype=np.float32)
    weight = np.zeros((1, hp, wp), dtype=np.float32)
    win = _hann2d(tile_size)[None, :, :]

    ys = list(range(0, hp - tile_size + 1, stride))
    xs = list(range(0, wp - tile_size + 1, stride))
    if ys[-1] != hp - tile_size:
        ys.append(hp - tile_size)
    if xs[-1] != wp - tile_size:
        xs.append(wp - tile_size)

    for y in ys:
        for x in xs:
            patch = rgb_pad[y : y + tile_size, x : x + tile_size, :]
            inp = patch.transpose(2, 0, 1)[None, :, :, :].astype(np.float32)
            pred = sess.run([out_name], {in_name: inp})[0][0]
            accum[:, y : y + tile_size, x : x + tile_size] += pred * win
            weight[:, y : y + tile_size, x : x + tile_size] += win

    ms4 = accum / np.maximum(weight, 1e-6)
    return np.clip(ms4[:, :h, :w], 0.0, 1.0)


def save_colormap(arr2d: np.ndarray, out_png: str, title: str, vmin: float = -0.2, vmax: float = 0.9) -> None:
    fig, ax = plt.subplots(figsize=(8, 6))
    im = ax.imshow(arr2d, cmap="RdYlGn", vmin=vmin, vmax=vmax)
    ax.set_title(title)
    ax.axis("off")
    plt.colorbar(im, ax=ax, fraction=0.046, pad=0.04)
    plt.tight_layout()
    plt.savefig(out_png, dpi=150, bbox_inches="tight")
    plt.close(fig)


def infer_image(
    input_path: str,
    onnx_path: str,
    out_dir: str,
    tile_size: int = 256,
    overlap: int = 48,
    auto_calibrate: bool = True,
) -> dict:
    os.makedirs(out_dir, exist_ok=True)
    stem = Path(input_path).stem
    ext = Path(input_path).suffix.lower()

    geo_profile = None
    if ext in (".tif", ".tiff"):
        try:
            import rasterio
            with rasterio.open(input_path) as src:
                arr = src.read([1, 2, 3]).transpose(1, 2, 0).astype(np.float32)
                geo_profile = src.profile.copy()
        except Exception:
            arr = tifffile.imread(input_path).astype(np.float32)
            if arr.ndim == 3 and arr.shape[0] in (3, 4) and arr.shape[2] not in (3, 4):
                arr = arr[:3].transpose(1, 2, 0)
            else:
                arr = arr[:, :, :3]
        mx = float(arr.max()) if arr.size else 1.0
        rgb = np.clip(arr / (65535.0 if mx > 255.0 else (255.0 if mx > 1.0 else 1.0)), 0.0, 1.0)
    else:
        rgb = np.asarray(Image.open(input_path).convert("RGB"), dtype=np.float32) / 255.0

    if auto_calibrate:
        rgb_in = calibrate_p4rtk_rgb(rgb)
    else:
        rgb_in = rgb

    ms4 = run_tiled_onnx(rgb_in, onnx_path, tile_size=tile_size, overlap=overlap)
    g, r, re, nir = ms4[0], ms4[1], ms4[2], ms4[3]
    ndvi = (nir - r) / (nir + r + 1e-5)
    ndre = (nir - re) / (nir + re + 1e-5)

    out_ms4 = os.path.join(out_dir, f"{stem}_virtual_M3M_4band.tif")
    out_ndvi = os.path.join(out_dir, f"{stem}_virtual_NDVI.tif")
    out_ndre = os.path.join(out_dir, f"{stem}_virtual_NDRE.tif")

    if geo_profile is not None:
        import rasterio
        p4 = geo_profile.copy()
        p4.update(count=4, dtype="float32", compress="deflate")
        with rasterio.open(out_ms4, "w", **p4) as dst:
            dst.write(ms4)
            dst.descriptions = ("Green_560nm", "Red_650nm", "RedEdge_730nm", "NIR_860nm")
        p1 = geo_profile.copy()
        p1.update(count=1, dtype="float32", compress="deflate")
        with rasterio.open(out_ndvi, "w", **p1) as dst:
            dst.write(ndvi[None, :, :].astype(np.float32))
        with rasterio.open(out_ndre, "w", **p1) as dst:
            dst.write(ndre[None, :, :].astype(np.float32))
    else:
        tifffile.imwrite(out_ms4, ms4.astype(np.float32), photometric="minisblack")
        tifffile.imwrite(out_ndvi, ndvi.astype(np.float32))
        tifffile.imwrite(out_ndre, ndre.astype(np.float32))

    save_colormap(ndvi, os.path.join(out_dir, f"{stem}_virtual_NDVI_color.png"), f"{stem} - Virtual M3M NDVI")
    save_colormap(ndre, os.path.join(out_dir, f"{stem}_virtual_NDRE_color.png"), f"{stem} - Virtual M3M NDRE")

    # Color-Infrared (CIR) composite: R=NIR, G=Red, B=Green
    cir = np.stack([nir, r, g], axis=-1)
    cir_u8 = np.clip(cir * 255.0, 0, 255).astype(np.uint8)
    Image.fromarray(cir_u8).save(os.path.join(out_dir, f"{stem}_virtual_CIR_NIR_R_G.png"))

    stats = {
        "input": input_path,
        "shape_hw": [int(rgb.shape[0]), int(rgb.shape[1])],
        "virtual_M3M_4band_tif": out_ms4,
        "ndvi_mean": round(float(ndvi.mean()), 4),
        "ndre_mean": round(float(ndre.mean()), 4),
    }
    print(f"[DONE] {input_path} -> {out_ms4} | NDVI_mean={stats['ndvi_mean']} NDRE_mean={stats['ndre_mean']}", flush=True)
    return stats


def main() -> None:
    parser = argparse.ArgumentParser(description="Convert Phantom 4 RTK RGB -> Virtual 4-band Mavic 3M")
    parser.add_argument("--input", required=True, help="Path to Phantom 4 RTK RGB JPG/PNG/GeoTIFF")
    parser.add_argument("--onnx", required=True, help="Path to phenophys_rgb_to_m3m.onnx")
    parser.add_argument("--out_dir", default="./virtual_m3m_output")
    parser.add_argument("--tile_size", type=int, default=256)
    parser.add_argument("--overlap", type=int, default=48)
    parser.add_argument("--no_calibrate", action="store_true")
    args = parser.parse_args()
    infer_image(args.input, args.onnx, args.out_dir, args.tile_size, args.overlap, auto_calibrate=not args.no_calibrate)


if __name__ == "__main__":
    main()
