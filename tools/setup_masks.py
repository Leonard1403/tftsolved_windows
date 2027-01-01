"""Interactive overlay mask calibration tool for Windows passive capture (v1).

Loads a screenshot (`--image`) or captures a single frame from the TFT window / desktop,
lets you draw, inspect, delete, and preview normalized `[x1, y1, x2, y2]` `overlay_masks`,
and saves them atomically to `layout.json` (preserving unrelated layout keys).

Examples:
    python tools/setup_masks.py --image sample.png
    python tools/setup_masks.py --desktop
    python tools/setup_masks.py --wait-for-game
    python tools/setup_masks.py --image sample.png --add 0.78,0.58,1.0,1.0 --preview-out masked.png --no-gui
"""
from __future__ import annotations

import argparse
from pathlib import Path
import sys
import time
from typing import Sequence

import numpy as np
from PIL import Image

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "capture"))

from overlay_mask import (  # noqa: E402
    DEFAULT_LAYOUT_PATH,
    MaskRect,
    apply_masks,
    load_layout_config,
    load_overlay_masks,
    mask_to_pixels,
    normalize_mask,
    parse_mask_arg,
    save_overlay_masks,
)
from win_capture import (  # noqa: E402
    DEFAULT_GAME_WINDOW_TITLE,
    VALID_BACKENDS,
    VALID_WINDOW_MATCH_MODES,
    FileFrameSource,
    create_frame_source,
    find_game_window,
)


def acquire_calibration_frame(
    image_path: str | Path | None = None,
    desktop: bool = False,
    window_title: str = DEFAULT_GAME_WINDOW_TITLE,
    window_match: str = "exact",
    wait_for_game: bool = False,
    backend: str = "auto",
    monitor_index: int = 1,
) -> np.ndarray:
    """Load an RGB frame from disk or capture a single live frame."""
    if image_path is not None:
        with FileFrameSource(image_path, loop=False) as src:
            frame = src.grab()
            if frame is None:
                raise RuntimeError(f"Could not read image from {image_path}")
            return frame.image

    hwnd: int | None = None
    if not desktop:
        announced = False
        while True:
            win = find_game_window(window_title, match_mode=window_match)
            if win is not None and win.has_valid_rect:
                hwnd = win.hwnd
                break
            if not wait_for_game:
                raise RuntimeError(
                    f"Window '{window_title}' not found. Open the game, pass --wait-for-game, "
                    f"--desktop (full monitor), or --image SCREENSHOT.png."
                )
            if not announced:
                print(f"waiting for window '{window_title}' ... Ctrl-C to cancel")
                announced = True
            time.sleep(0.5)

    with create_frame_source(backend=backend, hwnd=hwnd, monitor_index=monitor_index) as src:
        for _ in range(10):
            frame = src.grab()
            if frame is not None:
                return frame.image
            time.sleep(0.05)
    raise RuntimeError("Failed to capture a calibration frame")


def export_preview_image(
    frame_rgb: np.ndarray,
    masks: Sequence[MaskRect],
    out_path: str | Path,
) -> Path:
    """Render applied solid-black masks onto frame_rgb and save to out_path."""
    dest = Path(out_path)
    dest.parent.mkdir(parents=True, exist_ok=True)
    masked = apply_masks(frame_rgb, masks, fill_value=0, copy=True)
    Image.fromarray(masked, mode="RGB").save(dest)
    return dest


def run_interactive_editor(
    frame_rgb: np.ndarray,
    initial_masks: Sequence[MaskRect],
    layout_path: Path,
    preview_out: str | Path | None = None,
) -> list[MaskRect] | None:
    """Launch Tkinter interactive mask drawing & preview editor.

    Returns the saved list of masks if the user clicked Save, or None if cancelled.
    """
    import tkinter as tk
    from PIL import ImageDraw, ImageTk

    orig_h, orig_w = frame_rgb.shape[:2]
    max_w, max_h = 1360, 765
    scale = min(max_w / orig_w, max_h / orig_h, 1.0)
    disp_w = max(1, int(round(orig_w * scale)))
    disp_h = max(1, int(round(orig_h * scale)))

    base_pil = Image.fromarray(frame_rgb, mode="RGB").resize((disp_w, disp_h), Image.Resampling.BILINEAR)
    masks: list[MaskRect] = [normalize_mask(m) for m in initial_masks]
    saved_result: list[MaskRect] | None = None

    root = tk.Tk()
    root.title(f"TFTSolved Windows v1 — Overlay Mask Setup ({orig_w}x{orig_h})")
    root.resizable(False, False)

    preview_var = tk.BooleanVar(value=False)
    status_var = tk.StringVar(value="")

    toolbar = tk.Frame(root, padx=8, pady=6)
    toolbar.pack(fill=tk.X)

    canvas = tk.Canvas(root, width=disp_w, height=disp_h, highlightthickness=0, cursor="crosshair")
    canvas.pack()

    status_lbl = tk.Label(root, textvariable=status_var, anchor="w", padx=8, pady=4, font=("Consolas", 9))
    status_lbl.pack(fill=tk.X)

    drag_start: tuple[int, int] | None = None
    drag_rect_id: int | None = None
    photo_ref: dict[str, object] = {"img": None}

    def clamp_canvas(x: int, y: int) -> tuple[int, int]:
        return max(0, min(disp_w, int(x))), max(0, min(disp_h, int(y)))

    def update_status(cursor_xy: tuple[int, int] | None = None) -> None:
        mode_txt = "PREVIEW (solid black)" if preview_var.get() else "EDIT (translucent red)"
        coord_txt = ""
        if cursor_xy is not None:
            cx, cy = clamp_canvas(*cursor_xy)
            coord_txt = f" | cursor=({cx / disp_w:.3f}, {cy / disp_h:.3f})"
        boxes = ", ".join(f"[{m[0]:.3f},{m[1]:.3f},{m[2]:.3f},{m[3]:.3f}]" for m in masks[-3:])
        if len(masks) > 3:
            boxes = f"... ({len(masks)} total) " + boxes
        status_var.set(
            f"Mode: {mode_txt} | Masks: {len(masks)}{coord_txt} | "
            f"Left-drag: add  Right-click: delete  [P]review [Z]undo [C]lear [S]ave [Esc]cancel  {boxes}"
        )

    def redraw() -> None:
        if preview_var.get():
            masked_arr = apply_masks(np.asarray(base_pil, dtype=np.uint8), masks, fill_value=0, copy=True)
            composed = Image.fromarray(masked_arr, mode="RGB")
        else:
            overlay = base_pil.convert("RGBA")
            tint = Image.new("RGBA", (disp_w, disp_h), (0, 0, 0, 0))
            draw = ImageDraw.Draw(tint)
            for idx, m in enumerate(masks):
                px1, py1, px2, py2 = mask_to_pixels(m, disp_w, disp_h)
                draw.rectangle([px1, py1, px2, py2], fill=(220, 38, 38, 95), outline=(255, 80, 80, 255), width=2)
                draw.text((px1 + 5, py1 + 4), f"#{idx + 1}", fill=(255, 255, 255, 255))
            composed = Image.alpha_composite(overlay, tint).convert("RGB")
        tk_img = ImageTk.PhotoImage(composed)
        photo_ref["img"] = tk_img
        canvas.delete("all")
        canvas.create_image(0, 0, anchor=tk.NW, image=tk_img)
        update_status()

    def on_left_down(event) -> None:
        nonlocal drag_start, drag_rect_id
        drag_start = clamp_canvas(event.x, event.y)
        if drag_rect_id is not None:
            canvas.delete(drag_rect_id)
        drag_rect_id = canvas.create_rectangle(
            drag_start[0], drag_start[1], drag_start[0], drag_start[1],
            outline="#00ff88", width=2, dash=(4, 2),
        )

    def on_left_drag(event) -> None:
        if drag_start is None or drag_rect_id is None:
            return
        cx, cy = clamp_canvas(event.x, event.y)
        canvas.coords(drag_rect_id, drag_start[0], drag_start[1], cx, cy)
        update_status((cx, cy))

    def on_left_up(event) -> None:
        nonlocal drag_start, drag_rect_id
        if drag_start is None:
            return
        end_x, end_y = clamp_canvas(event.x, event.y)
        sx, sy = drag_start
        drag_start = None
        if drag_rect_id is not None:
            canvas.delete(drag_rect_id)
            drag_rect_id = None
        x0, x1 = min(sx, end_x), max(sx, end_x)
        y0, y1 = min(sy, end_y), max(sy, end_y)
        if x1 - x0 >= 4 and y1 - y0 >= 4:
            rect = normalize_mask([x0 / disp_w, y0 / disp_h, x1 / disp_w, y1 / disp_h])
            masks.append(rect)
            redraw()

    def on_right_click(event) -> None:
        cx, cy = clamp_canvas(event.x, event.y)
        nx, ny = cx / disp_w, cy / disp_h
        for i in range(len(masks) - 1, -1, -1):
            x1, y1, x2, y2 = masks[i]
            if x1 <= nx <= x2 and y1 <= ny <= y2:
                masks.pop(i)
                redraw()
                return

    def on_motion(event) -> None:
        update_status((event.x, event.y))

    def action_undo(*_) -> None:
        if masks:
            masks.pop()
            redraw()

    def action_clear(*_) -> None:
        if masks:
            masks.clear()
            redraw()

    def action_toggle_preview(*_) -> None:
        preview_var.set(not preview_var.get())
        redraw()

    def action_save(*_) -> None:
        nonlocal saved_result
        save_overlay_masks(layout_path, masks)
        if preview_out is not None:
            export_preview_image(frame_rgb, masks, preview_out)
        saved_result = list(masks)
        root.destroy()

    def action_cancel(*_) -> None:
        root.destroy()

    tk.Checkbutton(toolbar, text="Preview Blackout (P)", variable=preview_var, command=redraw).pack(side=tk.LEFT, padx=4)
    tk.Button(toolbar, text="Undo (Z)", command=action_undo).pack(side=tk.LEFT, padx=4)
    tk.Button(toolbar, text="Clear All (C)", command=action_clear).pack(side=tk.LEFT, padx=4)
    tk.Button(toolbar, text="Cancel (Esc)", command=action_cancel).pack(side=tk.RIGHT, padx=4)
    tk.Button(toolbar, text=f"Save to {layout_path.name} (S)", command=action_save, bg="#1f7a3f", fg="white").pack(
        side=tk.RIGHT, padx=4
    )

    canvas.bind("<ButtonPress-1>", on_left_down)
    canvas.bind("<B1-Motion>", on_left_drag)
    canvas.bind("<ButtonRelease-1>", on_left_up)
    canvas.bind("<ButtonPress-3>", on_right_click)
    canvas.bind("<Motion>", on_motion)

    root.bind("p", action_toggle_preview)
    root.bind("P", action_toggle_preview)
    root.bind("z", action_undo)
    root.bind("Z", action_undo)
    root.bind("<BackSpace>", action_undo)
    root.bind("c", action_clear)
    root.bind("C", action_clear)
    root.bind("s", action_save)
    root.bind("S", action_save)
    root.bind("<Return>", action_save)
    root.bind("<Escape>", action_cancel)
    root.bind("q", action_cancel)
    root.bind("Q", action_cancel)

    redraw()
    root.mainloop()
    return saved_result


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--image", default=None, help="existing screenshot/frame PNG or JPG to draw masks on")
    ap.add_argument("--layout", default=str(DEFAULT_LAYOUT_PATH), help="path to layout.json (default: repo root layout.json)")
    ap.add_argument("--desktop", action="store_true", help="capture full desktop monitor instead of game window")
    ap.add_argument("--window", default=None, help=f"target window title (default: {DEFAULT_GAME_WINDOW_TITLE!r})")
    ap.add_argument("--window-match", choices=VALID_WINDOW_MATCH_MODES, default="exact", help="window title match mode")
    ap.add_argument("--wait-for-game", action="store_true", help="wait until target game window is open")
    ap.add_argument("--backend", choices=VALID_BACKENDS, default="auto", help="capture backend when taking a live frame")
    ap.add_argument("--monitor", type=int, default=1, help="1-based monitor index for --desktop / fallback capture")
    ap.add_argument("--add", action="append", default=[], help="add normalized x1,y1,x2,y2 mask rectangle (repeatable)")
    ap.add_argument("--clear", action="store_true", help="start from an empty mask list instead of existing layout.json masks")
    ap.add_argument("--preview-out", default=None, help="optional path to write a masked preview image")
    ap.add_argument("--no-gui", action="store_true", help="apply --clear / --add and save layout.json without opening GUI")
    args = ap.parse_args(argv)

    layout_path = Path(args.layout)
    layout_cfg = load_layout_config(layout_path)
    existing_masks = [] if args.clear else load_overlay_masks(layout_path)
    cli_added = [parse_mask_arg(spec) for spec in args.add]
    combined = [*existing_masks, *cli_added]

    target_window = args.window or layout_cfg.get("window_title") or DEFAULT_GAME_WINDOW_TITLE

    if args.no_gui:
        saved = save_overlay_masks(layout_path, combined)
        print(f"saved {len(saved['overlay_masks'])} overlay mask(s) -> {layout_path}")
        if args.preview_out:
            frame = acquire_calibration_frame(
                image_path=args.image,
                desktop=args.desktop,
                window_title=target_window,
                window_match=args.window_match,
                wait_for_game=args.wait_for_game,
                backend=args.backend,
                monitor_index=args.monitor,
            )
            out = export_preview_image(frame, [normalize_mask(m) for m in saved["overlay_masks"]], args.preview_out)
            print(f"wrote masked preview -> {out}")
        return 0

    frame = acquire_calibration_frame(
        image_path=args.image,
        desktop=args.desktop,
        window_title=target_window,
        window_match=args.window_match,
        wait_for_game=args.wait_for_game,
        backend=args.backend,
        monitor_index=args.monitor,
    )
    result = run_interactive_editor(
        frame_rgb=frame,
        initial_masks=combined,
        layout_path=layout_path,
        preview_out=args.preview_out,
    )
    if result is None:
        print("cancelled; layout.json unchanged")
        return 1
    print(f"saved {len(result)} overlay mask(s) -> {layout_path}")
    for idx, m in enumerate(result, 1):
        print(f"  #{idx}: [{m[0]:.4f}, {m[1]:.4f}, {m[2]:.4f}, {m[3]:.4f}]")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
