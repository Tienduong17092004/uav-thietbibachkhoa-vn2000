"""Production tiled inference: Convert DJI Phantom 4 RTK RGB (single JPG/GeoTIFF OR raw flight folder)
-> Virtual 4-band Mavic 3M (for BOTH per-image pixel analysis AND orthomosaic stitching vs satellite).

Outputs (depending on --export_mode {both,stitch_m3m,analysis_4band}):
  1. Stitch package (M3M_Stitch_4Files/):
     - <stem>_MS_G.TIF   (Uint16, Green 560 nm, FWHM 16 nm + XMP Tag 700 & DJI GPS/RTK)
     - <stem>_MS_R.TIF   (Uint16, Red 650 nm, FWHM 16 nm + XMP Tag 700 & DJI GPS/RTK)
     - <stem>_MS_RE.TIF  (Uint16, RedEdge 730 nm, FWHM 16 nm + XMP Tag 700 & DJI GPS/RTK)
     - <stem>_MS_NIR.TIF (Uint16, NIR 860 nm, FWHM 26 nm + XMP Tag 700 & DJI GPS/RTK)
  2. Per-image analysis package (M3M_Analysis_Float32/):
     - <stem>_virtual_M3M_4band.tif   (Float32 [G 560, R 650, RE 730, NIR 860], preserves GeoTIFF CRS/transform if present)
     - <stem>_virtual_NDVI.tif + <stem>_virtual_NDRE.tif (+ optional PNG previews)
  3. Satellite comparison table:
     - batch_spectral_summary.csv (GPS/RTK, Sentinel-2 aligned G/R/RE/NIR means, NDVI/NDRE stats, optional GT companion MAE)
"""
from __future__ import annotations

import argparse
import csv
import os
import re
import time
from pathlib import Path
from typing import Dict, List, Optional, Tuple
from xml.sax.saxutils import escape as xml_escape

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
import onnxruntime as ort
import tifffile
from PIL import Image, ExifTags

from spectral_physics import calibrate_p4rtk_rgb


M3M_BAND_SPECS = [
    {"idx": 0, "suffix": "_MS_G.TIF", "band_name": "Green", "wavelength": 560, "fwhm": 16, "s2_band": "B3_560nm"},
    {"idx": 1, "suffix": "_MS_R.TIF", "band_name": "Red", "wavelength": 650, "fwhm": 16, "s2_band": "B4_665nm"},
    {"idx": 2, "suffix": "_MS_RE.TIF", "band_name": "RedEdge", "wavelength": 730, "fwhm": 16, "s2_band": "B6_740nm"},
    {"idx": 3, "suffix": "_MS_NIR.TIF", "band_name": "NIR", "wavelength": 860, "fwhm": 26, "s2_band": "B8A_865nm"},
]

_COMPANION_PATTERNS = {
    "G": re.compile(r"(_ms_g|_green)\.tiff?$", re.IGNORECASE),
    "R": re.compile(r"(_ms_r|_red)\.tiff?$", re.IGNORECASE),
    "RE": re.compile(r"(_ms_re|_rededge)\.tiff?$", re.IGNORECASE),
    "NIR": re.compile(r"(_ms_nir|_nir)\.tiff?$", re.IGNORECASE),
}
_DERIVED_PATTERN = re.compile(r"(_virtual_m3m|_m3m_4band|_ndvi|_ndre|_gndvi)(_[^.]*)?\.tiff?$", re.IGNORECASE)
_PREFIX_STRIP_PATTERN = re.compile(
    r"(_MS_(G|R|RE|NIR)|_virtual_M3M.*|_M3M_4Band.*|_NDVI.*|_NDRE.*|_GNDVI.*|_D)$",
    re.IGNORECASE,
)


def _hann2d(tile: int) -> np.ndarray:
    w = np.hanning(tile).astype(np.float32)
    w = np.maximum(w, 1e-3)
    return np.outer(w, w)


def extract_shot_prefix(filename: str) -> str:
    stem = Path(filename).stem
    return _PREFIX_STRIP_PATTERN.sub("", stem)


def detect_companion_band(filename: str) -> Optional[str]:
    lower = filename.lower()
    if not (lower.endswith(".tif") or lower.endswith(".tiff")):
        return None
    if _DERIVED_PATTERN.search(lower):
        return "DERIVED"
    for band_key, pat in _COMPANION_PATTERNS.items():
        if pat.search(lower):
            return band_key
    return None


def _dms_to_deg(dms_val) -> Optional[float]:
    try:
        d, m, s = [float(x) for x in dms_val]
        return d + m / 60.0 + s / 3600.0
    except Exception:
        return None


def extract_jpg_exif_and_dji_xmp(path: str) -> Dict[str, object]:
    meta: Dict[str, object] = {
        "gps_lat": None,
        "gps_lon": None,
        "abs_alt": None,
        "rel_alt": None,
        "rtk_flag": "",
        "gimbal_roll": None,
        "gimbal_pitch": None,
        "gimbal_yaw": None,
        "make": "DJI",
        "model": "",
        "datetime": "",
    }
    p = Path(path)
    if p.suffix.lower() not in (".jpg", ".jpeg"):
        return meta

    try:
        raw_head = p.read_bytes()[:524288]
        xmp_start = raw_head.find(b"<x:xmpmeta")
        xmp_end = raw_head.find(b"</x:xmpmeta>")
        if xmp_start != -1 and xmp_end != -1:
            xmp_text = raw_head[xmp_start : xmp_end + 12].decode("utf-8", errors="ignore")

            def _pick_str(key: str) -> Optional[str]:
                m1 = re.search(rf'drone-dji:{key}\s*=\s*"([^"]+)"', xmp_text, re.IGNORECASE)
                if m1:
                    return m1.group(1).strip()
                m2 = re.search(rf"<drone-dji:{key}[^>]*>([^<]+)</drone-dji:{key}>", xmp_text, re.IGNORECASE)
                return m2.group(1).strip() if m2 else None

            def _pick_float(key: str) -> Optional[float]:
                s = _pick_str(key)
                if s is None:
                    return None
                try:
                    return float(s)
                except ValueError:
                    return None

            lat = _pick_float("GpsLatitude")
            if lat is None:
                lat = _pick_float("GPSLatitude")
            lon = _pick_float("GpsLongitude")
            if lon is None:
                lon = _pick_float("GPSLongitude")
            if lat is not None:
                meta["gps_lat"] = lat
            if lon is not None:
                meta["gps_lon"] = lon
            meta["abs_alt"] = _pick_float("AbsoluteAltitude")
            meta["rel_alt"] = _pick_float("RelativeAltitude")
            rtk_flag = _pick_str("RtkFlag")
            if rtk_flag is not None:
                meta["rtk_flag"] = rtk_flag
            meta["gimbal_roll"] = _pick_float("GimbalRollDegree")
            meta["gimbal_pitch"] = _pick_float("GimbalPitchDegree")
            meta["gimbal_yaw"] = _pick_float("GimbalYawDegree")
    except Exception:
        pass

    try:
        with Image.open(path) as im:
            exif = im.getexif()
            if exif:
                if 271 in exif:
                    meta["make"] = str(exif[271]).strip()
                if 272 in exif:
                    meta["model"] = str(exif[272]).strip()
                if 306 in exif:
                    meta["datetime"] = str(exif[306]).strip()
                gps_ifd = exif.get_ifd(34853) if hasattr(exif, "get_ifd") else {}
                if isinstance(gps_ifd, dict) and gps_ifd:
                    gps_named = {ExifTags.GPSTAGS.get(k, k): v for k, v in gps_ifd.items()}
                    if meta["gps_lat"] is None and "GPSLatitude" in gps_named:
                        v = _dms_to_deg(gps_named["GPSLatitude"])
                        if v is not None:
                            ref = str(gps_named.get("GPSLatitudeRef", "N")).upper()
                            meta["gps_lat"] = -v if ref.startswith("S") else v
                    if meta["gps_lon"] is None and "GPSLongitude" in gps_named:
                        v = _dms_to_deg(gps_named["GPSLongitude"])
                        if v is not None:
                            ref = str(gps_named.get("GPSLongitudeRef", "E")).upper()
                            meta["gps_lon"] = -v if ref.startswith("W") else v
                    if meta["abs_alt"] is None and "GPSAltitude" in gps_named:
                        try:
                            alt = float(gps_named["GPSAltitude"])
                            ref = int(gps_named.get("GPSAltitudeRef", 0))
                            meta["abs_alt"] = -alt if ref == 1 else alt
                        except Exception:
                            pass
    except Exception:
        pass
    return meta


def build_m3m_xmp_bytes(band_spec: dict, width: int, height: int, exif_meta: Dict[str, object]) -> bytes:
    attrs = [
        f'Camera:BandName="{xml_escape(str(band_spec["band_name"]))}"',
        f'Camera:CentralWavelength="{band_spec["wavelength"]}"',
        f'Camera:WavelengthFWHM="{band_spec["fwhm"]}"',
        'Camera:BandSensitivity="1.0"',
        'Camera:ReflectanceScale="65535"',
        f'Camera:Sentinel2Analog="{band_spec["s2_band"]}"',
        'drone-dji:ImageSource="VirtualM3M_PhenoPhysSpectralNet_v2"',
        f'drone-dji:SourceWidth="{width}"',
        f'drone-dji:SourceHeight="{height}"',
    ]
    if isinstance(exif_meta.get("gps_lat"), (int, float)):
        attrs.append(f'drone-dji:GpsLatitude="{float(exif_meta["gps_lat"]):.9f}"')
    if isinstance(exif_meta.get("gps_lon"), (int, float)):
        attrs.append(f'drone-dji:GpsLongitude="{float(exif_meta["gps_lon"]):.9f}"')
    if isinstance(exif_meta.get("abs_alt"), (int, float)):
        attrs.append(f'drone-dji:AbsoluteAltitude="{float(exif_meta["abs_alt"]):.3f}"')
    if isinstance(exif_meta.get("rel_alt"), (int, float)):
        attrs.append(f'drone-dji:RelativeAltitude="{float(exif_meta["rel_alt"]):.3f}"')
    if exif_meta.get("rtk_flag"):
        attrs.append(f'drone-dji:RtkFlag="{xml_escape(str(exif_meta["rtk_flag"]))}"')
    if isinstance(exif_meta.get("gimbal_roll"), (int, float)):
        attrs.append(f'drone-dji:GimbalRollDegree="{float(exif_meta["gimbal_roll"]):.3f}"')
    if isinstance(exif_meta.get("gimbal_pitch"), (int, float)):
        attrs.append(f'drone-dji:GimbalPitchDegree="{float(exif_meta["gimbal_pitch"]):.3f}"')
    if isinstance(exif_meta.get("gimbal_yaw"), (int, float)):
        attrs.append(f'drone-dji:GimbalYawDegree="{float(exif_meta["gimbal_yaw"]):.3f}"')

    joined = "\n   ".join(attrs)
    xmp = (
        '<?xpacket begin="\ufeff" id="W5M0MpCehiHzreSzNTczkc9d"?>\n'
        '<x:xmpmeta xmlns:x="adobe:ns:meta/">\n'
        ' <rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">\n'
        '  <rdf:Description rdf:about=""\n'
        '   xmlns:Camera="http://pix4d.com/camera/1.0/"\n'
        '   xmlns:drone-dji="http://www.dji.com/drone-dji/1.0/"\n'
        f"   {joined}/>\n"
        " </rdf:RDF>\n"
        "</x:xmpmeta>\n"
        '<?xpacket end="w"?>'
    )
    return xmp.encode("utf-8")


def create_onnx_session(onnx_path: str) -> ort.InferenceSession:
    return ort.InferenceSession(onnx_path, providers=["CUDAExecutionProvider", "CPUExecutionProvider"])


def run_tiled_onnx(
    rgb_hwc: np.ndarray,
    onnx_path: str,
    tile_size: int = 256,
    overlap: int = 48,
    session: Optional[ort.InferenceSession] = None,
) -> np.ndarray:
    """Seamless Hann-blended sliding-window inference for arbitrarily large UAV/GeoTIFF images."""
    sess = session if session is not None else create_onnx_session(onnx_path)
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


def _compare_with_companion_gt(
    pred_ndvi: np.ndarray,
    pred_ndre: np.ndarray,
    companions: Dict[str, str],
) -> Tuple[Optional[float], Optional[float]]:
    if not all(k in companions for k in ("R", "RE", "NIR")):
        return None, None
    try:
        r_gt = tifffile.imread(companions["R"]).astype(np.float32)
        re_gt = tifffile.imread(companions["RE"]).astype(np.float32)
        nir_gt = tifffile.imread(companions["NIR"]).astype(np.float32)
        h, w = pred_ndvi.shape
        if r_gt.shape[:2] != (h, w):
            r_gt = np.asarray(Image.fromarray(r_gt).resize((w, h), Image.BILINEAR), dtype=np.float32)
            re_gt = np.asarray(Image.fromarray(re_gt).resize((w, h), Image.BILINEAR), dtype=np.float32)
            nir_gt = np.asarray(Image.fromarray(nir_gt).resize((w, h), Image.BILINEAR), dtype=np.float32)
        scale = 65535.0 if max(float(r_gt.max()), float(nir_gt.max())) > 255.0 else (255.0 if float(nir_gt.max()) > 1.5 else 1.0)
        r_gt = np.clip(r_gt / scale, 0.0, 1.0)
        re_gt = np.clip(re_gt / scale, 0.0, 1.0)
        nir_gt = np.clip(nir_gt / scale, 0.0, 1.0)
        gt_ndvi = (nir_gt - r_gt) / (nir_gt + r_gt + 1e-5)
        gt_ndre = (nir_gt - re_gt) / (nir_gt + re_gt + 1e-5)
        return float(np.abs(pred_ndvi - gt_ndvi).mean()), float(np.abs(pred_ndre - gt_ndre).mean())
    except Exception:
        return None, None


def infer_image(
    input_path: str,
    onnx_path: str,
    out_dir: str,
    tile_size: int = 256,
    overlap: int = 48,
    auto_calibrate: bool = False,
    export_mode: str = "both",
    max_side: int = 0,
    save_png: bool = True,
    session: Optional[ort.InferenceSession] = None,
    companions: Optional[Dict[str, str]] = None,
) -> dict:
    t0 = time.perf_counter()
    os.makedirs(out_dir, exist_ok=True)
    stem = Path(input_path).stem
    ext = Path(input_path).suffix.lower()
    exif_meta = extract_jpg_exif_and_dji_xmp(input_path)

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
        im = Image.open(input_path).convert("RGB")
        if max_side > 0 and max(im.size) > max_side:
            scale = max_side / float(max(im.size))
            im = im.resize((max(64, int(round(im.size[0] * scale))), max(64, int(round(im.size[1] * scale)))), Image.LANCZOS)
        rgb = np.asarray(im, dtype=np.float32) / 255.0

    rgb_in = calibrate_p4rtk_rgb(rgb) if auto_calibrate else rgb
    ms4 = run_tiled_onnx(rgb_in, onnx_path, tile_size=tile_size, overlap=overlap, session=session)
    h, w = int(ms4.shape[1]), int(ms4.shape[2])
    g, r, re_b, nir = ms4[0], ms4[1], ms4[2], ms4[3]
    ndvi = (nir - r) / (nir + r + 1e-5)
    ndre = (nir - re_b) / (nir + re_b + 1e-5)
    gndvi = (nir - g) / (nir + g + 1e-5)

    stitch_files: List[str] = []
    if export_mode in ("stitch_m3m", "both"):
        stitch_dir = os.path.join(out_dir, "M3M_Stitch_4Files")
        os.makedirs(stitch_dir, exist_ok=True)
        for spec in M3M_BAND_SPECS:
            band_u16 = np.clip(np.round(ms4[spec["idx"]] * 65535.0), 0, 65535).astype(np.uint16)
            xmp_bytes = build_m3m_xmp_bytes(spec, w, h, exif_meta)
            out_single = os.path.join(stitch_dir, f"{stem}{spec['suffix']}")
            tifffile.imwrite(
                out_single,
                band_u16,
                photometric="minisblack",
                extratags=[
                    (271, "s", 0, str(exif_meta.get("make") or "DJI"), False),
                    (272, "s", 0, "M3M_Virtual_PhenoPhys", False),
                    (700, "B", len(xmp_bytes), xmp_bytes, True),
                ],
            )
            stitch_files.append(out_single)

    out_ms4 = ""
    if export_mode in ("analysis_4band", "both"):
        analysis_dir = os.path.join(out_dir, "M3M_Analysis_Float32") if export_mode == "both" else out_dir
        os.makedirs(analysis_dir, exist_ok=True)
        out_ms4 = os.path.join(analysis_dir, f"{stem}_virtual_M3M_4band.tif")
        out_ndvi = os.path.join(analysis_dir, f"{stem}_virtual_NDVI.tif")
        out_ndre = os.path.join(analysis_dir, f"{stem}_virtual_NDRE.tif")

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

        if save_png:
            save_colormap(ndvi, os.path.join(analysis_dir, f"{stem}_virtual_NDVI_color.png"), f"{stem} - Virtual M3M NDVI")
            save_colormap(ndre, os.path.join(analysis_dir, f"{stem}_virtual_NDRE_color.png"), f"{stem} - Virtual M3M NDRE")
            cir = np.stack([nir, r, g], axis=-1)
            cir_u8 = np.clip(cir * 255.0, 0, 255).astype(np.uint8)
            Image.fromarray(cir_u8).save(os.path.join(analysis_dir, f"{stem}_virtual_CIR_NIR_R_G.png"))

    gt_ndvi_mae, gt_ndre_mae = _compare_with_companion_gt(ndvi, ndre, companions or {})
    elapsed = time.perf_counter() - t0
    stats = {
        "file_name": Path(input_path).name,
        "width": w,
        "height": h,
        "gps_lat": exif_meta.get("gps_lat"),
        "gps_lon": exif_meta.get("gps_lon"),
        "abs_alt_m": exif_meta.get("abs_alt"),
        "rel_alt_m": exif_meta.get("rel_alt"),
        "rtk_flag": exif_meta.get("rtk_flag", ""),
        "companion_spectral_files": len(companions or {}),
        "mean_G_560nm_S2B3": round(float(g.mean()), 5),
        "mean_R_650nm_S2B4": round(float(r.mean()), 5),
        "mean_RE_730nm_S2B6": round(float(re_b.mean()), 5),
        "mean_NIR_860nm_S2B8A": round(float(nir.mean()), 5),
        "ndvi_mean": round(float(ndvi.mean()), 5),
        "ndvi_std": round(float(ndvi.std()), 5),
        "ndvi_p10": round(float(np.percentile(ndvi, 10)), 5),
        "ndvi_p50": round(float(np.percentile(ndvi, 50)), 5),
        "ndvi_p90": round(float(np.percentile(ndvi, 90)), 5),
        "ndre_mean": round(float(ndre.mean()), 5),
        "ndre_std": round(float(ndre.std()), 5),
        "ndre_p50": round(float(np.percentile(ndre, 50)), 5),
        "gndvi_mean": round(float(gndvi.mean()), 5),
        "veg_cover_pct_ndvi_ge_035": round(float((ndvi >= 0.35).mean() * 100.0), 2),
        "gt_ndvi_mae": round(gt_ndvi_mae, 5) if gt_ndvi_mae is not None else "",
        "gt_ndre_mae": round(gt_ndre_mae, 5) if gt_ndre_mae is not None else "",
        "elapsed_sec": round(elapsed, 2),
        "stitch_files_count": len(stitch_files),
        "virtual_M3M_4band_tif": out_ms4,
    }
    print(
        f"[DONE] {Path(input_path).name} ({w}x{h}) -> NDVI={stats['ndvi_mean']:.3f}±{stats['ndvi_std']:.3f} "
        f"NDRE={stats['ndre_mean']:.3f} veg={stats['veg_cover_pct_ndvi_ge_035']}% ({elapsed:.2f}s)",
        flush=True,
    )
    return stats


def collect_flight_inputs(input_path: str) -> List[Tuple[str, Dict[str, str]]]:
    p = Path(input_path)
    if p.is_file():
        return [(str(p), {})]

    all_files = sorted(
        [f for f in p.iterdir() if f.is_file() and f.suffix.lower() in (".jpg", ".jpeg", ".png", ".webp", ".tif", ".tiff")],
        key=lambda x: x.name.lower(),
    )
    companions_by_prefix: Dict[str, Dict[str, str]] = {}
    rgb_list: List[Path] = []
    for f in all_files:
        tag = detect_companion_band(f.name)
        if tag == "DERIVED":
            continue
        if tag is not None:
            pref = extract_shot_prefix(f.name).lower()
            companions_by_prefix.setdefault(pref, {})[tag] = str(f)
        else:
            rgb_list.append(f)

    return [(str(f), companions_by_prefix.get(extract_shot_prefix(f.name).lower(), {})) for f in rgb_list]


def write_batch_summary_csv(rows: List[dict], out_csv: str) -> None:
    if not rows:
        return
    fieldnames = [
        "file_name",
        "width",
        "height",
        "gps_lat",
        "gps_lon",
        "abs_alt_m",
        "rel_alt_m",
        "rtk_flag",
        "companion_spectral_files",
        "mean_G_560nm_S2B3",
        "mean_R_650nm_S2B4",
        "mean_RE_730nm_S2B6",
        "mean_NIR_860nm_S2B8A",
        "ndvi_mean",
        "ndvi_std",
        "ndvi_p10",
        "ndvi_p50",
        "ndvi_p90",
        "ndre_mean",
        "ndre_std",
        "ndre_p50",
        "gndvi_mean",
        "veg_cover_pct_ndvi_ge_035",
        "gt_ndvi_mae",
        "gt_ndre_mae",
        "elapsed_sec",
    ]
    with open(out_csv, "w", encoding="utf-8-sig", newline="") as fp:
        writer = csv.DictWriter(fp, fieldnames=fieldnames, extrasaction="ignore")
        writer.writeheader()
        for r in rows:
            writer.writerow(r)


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Convert Phantom 4 RTK RGB (single image OR raw JPG flight folder) -> Virtual 4-band Mavic 3M"
    )
    parser.add_argument("--input", required=True, help="Path to 1 RGB JPG/GeoTIFF OR a folder of raw flight JPGs")
    parser.add_argument("--onnx", required=True, help="Path to phenophys_rgb_to_m3m.onnx")
    parser.add_argument("--out_dir", default="./virtual_m3m_output")
    parser.add_argument("--export_mode", choices=("both", "stitch_m3m", "analysis_4band"), default="both")
    parser.add_argument("--max_side", type=int, default=0, help="0 = 100% Full Native resolution (recommended for stitching)")
    parser.add_argument("--tile_size", type=int, default=256)
    parser.add_argument("--overlap", type=int, default=48)
    parser.add_argument("--auto_calibrate", action="store_true", help="Per-image exposure calibration (OFF by default to preserve radiometric consistency for stitching)")
    parser.add_argument("--no_png", action="store_true", help="Skip PNG preview generation for faster large batches")
    args = parser.parse_args()

    os.makedirs(args.out_dir, exist_ok=True)
    jobs = collect_flight_inputs(args.input)
    if not jobs:
        raise SystemExit(f"No RGB input images found at: {args.input}")

    sess = create_onnx_session(args.onnx)
    rows: List[dict] = []
    for idx, (img_path, comp_map) in enumerate(jobs, start=1):
        print(f"[{idx}/{len(jobs)}] Processing {Path(img_path).name} (companions={len(comp_map)})...", flush=True)
        row = infer_image(
            input_path=img_path,
            onnx_path=args.onnx,
            out_dir=args.out_dir,
            tile_size=args.tile_size,
            overlap=args.overlap,
            auto_calibrate=args.auto_calibrate,
            export_mode=args.export_mode,
            max_side=args.max_side,
            save_png=not args.no_png,
            session=sess,
            companions=comp_map,
        )
        rows.append(row)

    csv_path = os.path.join(args.out_dir, "batch_spectral_summary.csv")
    write_batch_summary_csv(rows, csv_path)
    print(f"[BATCH COMPLETE] {len(rows)} image(s) -> {csv_path}", flush=True)


if __name__ == "__main__":
    main()
