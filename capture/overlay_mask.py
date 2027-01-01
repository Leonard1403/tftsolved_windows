"""Overlay masking utilities and backend-aware mask policy for Windows capture (v1).

Passive post-game privacy & hygiene:
- Masks third-party overlays (Overwolf, Discord, webcams, stream widgets) out of captured frames.
- Auto policy (`--mask-mode auto`):
  * Skips `layout.json` `overlay_masks` on window-scoped `wgc` (Windows Graphics Capture targeting a
    single HWND excludes external transparent overlay windows natively).
  * Applies `layout.json` `overlay_masks` automatically on monitor-capture fallbacks (`dxcam`, `mss`,
    or full-desktop `wgc`).
  * Always applies explicit CLI `--mask x1,y1,x2,y2` rectangles unless `--mask-mode never` is set.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Iterable, Sequence

import numpy as np

MaskRect = tuple[float, float, float, float]
VALID_MASK_MODES = ("auto", "always", "never")
DEFAULT_LAYOUT_PATH = Path(__file__).resolve().parent.parent / "layout.json"


def normalize_mask(rect: Sequence[float]) -> MaskRect:
    """Validate and normalize a [x1, y1, x2, y2] rectangle in [0.0, 1.0] frame fractions."""
    if len(rect) != 4:
        raise ValueError(f"Expected 4 coordinates [x1, y1, x2, y2], got {rect!r}")
    x1, y1, x2, y2 = (float(v) for v in rect)
    if not all(np.isfinite([x1, y1, x2, y2])):
        raise ValueError(f"Mask coordinates must be finite numbers, got {rect!r}")
    x1 = max(0.0, min(1.0, x1))
    y1 = max(0.0, min(1.0, y1))
    x2 = max(0.0, min(1.0, x2))
    y2 = max(0.0, min(1.0, y2))
    if x2 <= x1 or y2 <= y1:
        raise ValueError(f"Mask must have x2 > x1 and y2 > y1 within [0, 1], got {(x1, y1, x2, y2)!r}")
    return (round(x1, 6), round(y1, 6), round(x2, 6), round(y2, 6))


def parse_mask_arg(spec: str) -> MaskRect:
    """Parse a CLI '--mask x1,y1,x2,y2' string into a validated MaskRect."""
    parts = [p.strip() for p in spec.split(",") if p.strip() != ""]
    if len(parts) != 4:
        raise ValueError(f"--mask expects 'x1,y1,x2,y2' in [0, 1], got {spec!r}")
    return normalize_mask([float(p) for p in parts])


def load_layout_config(layout_path: Path | str | None = None) -> dict:
    """Load layout.json if present; return an empty dict when missing."""
    path = Path(layout_path) if layout_path is not None else DEFAULT_LAYOUT_PATH
    if not path.exists():
        return {}
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"Expected JSON object in {path}, got {type(data).__name__}")
    return data


def load_overlay_masks(layout_path: Path | str | None = None) -> list[MaskRect]:
    """Read and validate 'overlay_masks' from layout.json."""
    cfg = load_layout_config(layout_path)
    raw = cfg.get("overlay_masks") or []
    if not isinstance(raw, list):
        raise ValueError("'overlay_masks' in layout.json must be a list of [x1, y1, x2, y2] rectangles")
    return [normalize_mask(item) for item in raw]


def save_overlay_masks(
    layout_path: Path | str | None,
    masks: Iterable[Sequence[float]],
    extra: dict | None = None,
) -> dict:
    """Atomically write 'overlay_masks' into layout.json while preserving existing keys (e.g. v2 board calibration)."""
    path = Path(layout_path) if layout_path is not None else DEFAULT_LAYOUT_PATH
    cfg = load_layout_config(path) if path.exists() else {}
    normalized = [list(normalize_mask(m)) for m in masks]
    if extra:
        cfg.update(extra)
    cfg["overlay_masks"] = normalized
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)
    return cfg


def _dedupe_masks(masks: Iterable[MaskRect]) -> list[MaskRect]:
    seen: set[MaskRect] = set()
    out: list[MaskRect] = []
    for m in masks:
        nm = normalize_mask(m)
        if nm not in seen:
            seen.add(nm)
            out.append(nm)
    return out


def resolve_effective_masks(
    backend: str,
    is_window_scoped: bool,
    mask_mode: str = "auto",
    layout_masks: Sequence[Sequence[float]] = (),
    cli_masks: Sequence[Sequence[float]] = (),
) -> list[MaskRect]:
    """Resolve which normalized mask rectangles apply for a capture session.

    Rules:
    - mask_mode == 'never': apply no masks.
    - mask_mode == 'always': apply layout_masks + cli_masks on every backend.
    - mask_mode == 'auto' (default):
        * Window-scoped WGC (`backend == 'wgc' and is_window_scoped`): skip `layout_masks`,
          apply only explicit `cli_masks` (if any).
        * Monitor-capture backends (`dxcam`, `mss`, or desktop/monitor `wgc`): apply
          `layout_masks` + `cli_masks`.
    """
    mode = (mask_mode or "auto").strip().lower()
    if mode not in VALID_MASK_MODES:
        raise ValueError(f"Invalid mask_mode {mask_mode!r}; expected one of {VALID_MASK_MODES}")
    if mode == "never":
        return []
    norm_layout = [normalize_mask(m) for m in layout_masks]
    norm_cli = [normalize_mask(m) for m in cli_masks]
    if mode == "always":
        return _dedupe_masks([*norm_layout, *norm_cli])
    # mode == "auto"
    if backend.strip().lower() == "wgc" and is_window_scoped:
        return _dedupe_masks(norm_cli)
    return _dedupe_masks([*norm_layout, *norm_cli])


def mask_to_pixels(mask: Sequence[float], width: int, height: int) -> tuple[int, int, int, int]:
    """Convert normalized [x1, y1, x2, y2] mask to integer pixel coordinates (px1, py1, px2, py2)."""
    if width <= 0 or height <= 0:
        raise ValueError(f"Frame dimensions must be positive, got {width}x{height}")
    x1, y1, x2, y2 = normalize_mask(mask)
    px1 = max(0, min(width, int(round(x1 * width))))
    py1 = max(0, min(height, int(round(y1 * height))))
    px2 = max(px1, min(width, int(round(x2 * width))))
    py2 = max(py1, min(height, int(round(y2 * height))))
    return px1, py1, px2, py2


def apply_masks(
    frame: np.ndarray,
    masks: Sequence[Sequence[float]],
    fill_value: int = 0,
    copy: bool = True,
) -> np.ndarray:
    """Paint solid fill_value (default black=0) over normalized mask rectangles on an HxWxC frame."""
    if frame.ndim not in (2, 3):
        raise ValueError(f"Expected 2D or 3D image array, got shape {frame.shape!r}")
    out = frame.copy() if copy else frame
    if not masks:
        return out
    height, width = out.shape[:2]
    for m in masks:
        px1, py1, px2, py2 = mask_to_pixels(m, width, height)
        if px2 > px1 and py2 > py1:
            out[py1:py2, px1:px2] = fill_value
    return out
