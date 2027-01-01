"""Windows passive post-game match recorder: crash-resilient MP4 VOD + 1fps frame sampler (v1).

Two silent post-game recording modes (can be run individually or together):
  --record-mp4     Default 12.0 fps (configurable via --fps), piped to ffmpeg using a 1-frame
                   runtime probe for `h264_nvenc` (falling back to `libx264`), written to
                   `recordings/<timestamp>/game.mp4` with `-movflags +frag_keyframe+empty_moov`
                   and graceful stdin close on Ctrl+C.
  --record-frames  Lightweight 1.0 fps sampling to `recordings/<timestamp>/frames/` with a
                   `manifest.json` (timestamps, resolution, backend, applied masks) ready for v2/v3.
"""
from __future__ import annotations

import argparse
from dataclasses import dataclass, field
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import time
from typing import Callable, Sequence

import numpy as np
from PIL import Image

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

from overlay_mask import (  # noqa: E402
    DEFAULT_LAYOUT_PATH,
    MaskRect,
    VALID_MASK_MODES,
    apply_masks,
    load_layout_config,
    load_overlay_masks,
    parse_mask_arg,
    resolve_effective_masks,
)
from win_capture import (  # noqa: E402
    DEFAULT_GAME_WINDOW_TITLE,
    VALID_BACKENDS,
    VALID_WINDOW_MATCH_MODES,
    CapturedFrame,
    FrameSource,
    WindowDebouncer,
    WindowInfo,
    create_frame_source,
    find_game_window,
)

DEFAULT_MP4_FPS = 12.0
DEFAULT_FRAMES_FPS = 1.0


def _candidate_ffmpeg_paths() -> list[Path]:
    """Common Windows FFmpeg installation locations when ffmpeg is not yet on PATH."""
    cands: list[Path] = []
    local = os.environ.get("LOCALAPPDATA")
    user = os.environ.get("USERPROFILE")
    prog = os.environ.get("ProgramFiles")
    if local:
        lp = Path(local)
        winget = lp / "Microsoft" / "WinGet" / "Packages"
        if winget.exists():
            cands.extend(sorted(winget.glob("**/ffmpeg.exe"), reverse=True))
        overwolf = lp / "Overwolf" / "Extensions"
        if overwolf.exists():
            cands.extend(sorted(overwolf.glob("*/*/obs/bin/64bit/ffmpeg.exe"), reverse=True))
    if user:
        up = Path(user)
        cands.append(up / "scoop" / "shims" / "ffmpeg.exe")
    cands.extend([
        Path(r"C:\ProgramData\chocolatey\bin\ffmpeg.exe"),
        Path(r"C:\ffmpeg\bin\ffmpeg.exe"),
    ])
    if prog:
        cands.append(Path(prog) / "ffmpeg" / "bin" / "ffmpeg.exe")
    return cands


def find_ffmpeg(explicit: str | Path | None = None) -> str:
    """Locate `ffmpeg` executable via explicit path, FFMPEG_PATH env, PATH, or standard Windows dirs."""
    for raw in (explicit, os.environ.get("FFMPEG_PATH")):
        if raw:
            p = Path(raw)
            if p.is_file():
                return str(p)
            found = shutil.which(str(raw))
            if found:
                return found
    on_path = shutil.which("ffmpeg")
    if on_path:
        return on_path
    for cand in _candidate_ffmpeg_paths():
        if cand.is_file():
            return str(cand)
    raise FileNotFoundError(
        "ffmpeg executable not found. Install FFmpeg (e.g. `winget install Gyan.FFmpeg`), "
        "add it to PATH, or pass --ffmpeg PATH / set FFMPEG_PATH."
    )


def find_ffprobe(explicit: str | Path | None = None, ffmpeg_path: str | Path | None = None) -> str | None:
    """Locate `ffprobe` executable (sibling of ffmpeg or on PATH)."""
    if explicit:
        p = Path(explicit)
        if p.is_file():
            return str(p)
        w = shutil.which(str(explicit))
        if w:
            return w
    if ffmpeg_path:
        ff = Path(ffmpeg_path)
        sib = ff.with_name("ffprobe.exe" if ff.suffix.lower() == ".exe" else "ffprobe")
        if sib.is_file():
            return str(sib)
    on_path = shutil.which("ffprobe")
    if on_path:
        return on_path
    try:
        ff = Path(find_ffmpeg())
        sib = ff.with_name("ffprobe.exe" if ff.suffix.lower() == ".exe" else "ffprobe")
        if sib.is_file():
            return str(sib)
    except FileNotFoundError:
        pass
    return None


def probe_h264_encoder(
    ffmpeg_path: str,
    width: int = 256,
    height: int = 256,
    timeout: float = 6.0,
    runner: Callable[..., subprocess.CompletedProcess] = subprocess.run,
) -> str:
    """Run a 1-frame runtime encode probe for `h264_nvenc`; fall back to `libx264` if unavailable."""
    req_w = max(2, int(width) & ~1)
    req_h = max(2, int(height) & ~1)
    # Keep actual small dimensions so sizes below NVENC's hardware floor (~145-256px) fall back to libx264;
    # cap large dimensions at 256x256 so the 1-frame probe completes in <50ms even on 4K displays.
    w = req_w if req_w < 256 else 256
    h = req_h if req_h < 256 else 256
    dummy_frame = b"\x00" * (w * h * 3)
    cmd = [
        str(ffmpeg_path),
        "-hide_banner",
        "-loglevel",
        "error",
        "-f",
        "rawvideo",
        "-pix_fmt",
        "rgb24",
        "-s",
        f"{w}x{h}",
        "-r",
        "12",
        "-i",
        "-",
        "-frames:v",
        "1",
        "-c:v",
        "h264_nvenc",
        "-preset",
        "p4",
        "-cq",
        "23",
        "-pix_fmt",
        "yuv420p",
        "-f",
        "null",
        "-",
    ]
    try:
        res = runner(cmd, input=dummy_frame, capture_output=True, timeout=timeout, check=False)
        if res.returncode == 0:
            return "h264_nvenc"
    except Exception:
        pass
    return "libx264"


def ensure_even_rgb(image: np.ndarray, target_size: tuple[int, int] | None = None) -> np.ndarray:
    """Ensure contiguous RGB uint8 frame with even (width, height) matching optional locked target_size."""
    if image.ndim != 3 or image.shape[2] < 3:
        raise ValueError(f"Expected HxWx3 RGB array, got shape {image.shape!r}")
    rgb = image[:, :, :3]
    if target_size is not None:
        tw, th = target_size
        tw = max(2, tw & ~1)
        th = max(2, th & ~1)
        h, w = rgb.shape[:2]
        if (w, h) != (tw, th):
            resized = Image.fromarray(np.ascontiguousarray(rgb, dtype=np.uint8), mode="RGB").resize(
                (tw, th), Image.Resampling.BILINEAR
            )
            return np.ascontiguousarray(np.asarray(resized, dtype=np.uint8))
        return np.ascontiguousarray(rgb, dtype=np.uint8)
    h, w = rgb.shape[:2]
    eh = max(2, h & ~1)
    ew = max(2, w & ~1)
    return np.ascontiguousarray(rgb[:eh, :ew], dtype=np.uint8)


def build_ffmpeg_mp4_cmd(
    ffmpeg_path: str,
    output_path: Path | str,
    width: int,
    height: int,
    fps: float,
    encoder: str,
) -> list[str]:
    """Construct crash-resilient FFmpeg rawvideo -> fragmented MP4 command."""
    gop = max(1, int(round(fps * 2.0)))
    codec_args = (
        ["-c:v", "h264_nvenc", "-preset", "p4", "-cq", "23"]
        if encoder == "h264_nvenc"
        else ["-c:v", "libx264", "-preset", "veryfast", "-crf", "23"]
    )
    return [
        str(ffmpeg_path),
        "-hide_banner",
        "-loglevel",
        "error",
        "-y",
        "-f",
        "rawvideo",
        "-pix_fmt",
        "rgb24",
        "-s",
        f"{width}x{height}",
        "-r",
        f"{fps:g}",
        "-i",
        "-",
        *codec_args,
        "-pix_fmt",
        "yuv420p",
        "-g",
        str(gop),
        "-movflags",
        "+frag_keyframe+empty_moov",
        str(output_path),
    ]


class FfmpegMp4Writer:
    """Crash-resilient rawvideo -> fragmented MP4 pipe writer with graceful stdin close."""

    def __init__(
        self,
        ffmpeg_path: str,
        output_path: Path,
        width: int,
        height: int,
        fps: float = DEFAULT_MP4_FPS,
        encoder: str = "libx264",
    ) -> None:
        self.ffmpeg_path = str(ffmpeg_path)
        self.output_path = Path(output_path)
        self.width = max(2, int(width) & ~1)
        self.height = max(2, int(height) & ~1)
        self.fps = float(fps)
        self.encoder = encoder
        self.frames_written = 0
        self.output_path.parent.mkdir(parents=True, exist_ok=True)
        cmd = build_ffmpeg_mp4_cmd(
            self.ffmpeg_path,
            self.output_path,
            self.width,
            self.height,
            self.fps,
            self.encoder,
        )
        self._proc: subprocess.Popen | None = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
        )

    def write_frame(self, frame_rgb: np.ndarray) -> None:
        if self._proc is None or self._proc.stdin is None:
            raise RuntimeError("FfmpegMp4Writer is already closed")
        if self._proc.poll() is not None:
            err = self._proc.stderr.read().decode("utf-8", errors="replace").strip() if self._proc.stderr else ""
            raise RuntimeError(f"ffmpeg exited early (code {self._proc.returncode}): {err}")
        prepared = ensure_even_rgb(frame_rgb, target_size=(self.width, self.height))
        try:
            self._proc.stdin.write(memoryview(prepared))
        except (BrokenPipeError, OSError) as exc:
            try:
                self._proc.stdin.detach()
            except Exception:
                pass
            self._proc.wait(timeout=2.0)
            err = self._proc.stderr.read().decode("utf-8", errors="replace").strip() if self._proc.stderr else ""
            raise RuntimeError(f"ffmpeg pipe failed (code {self._proc.returncode}): {err or exc}") from exc
        self.frames_written += 1

    def close(self, timeout: float = 10.0) -> None:
        proc, self._proc = self._proc, None
        if proc is None:
            return
        try:
            if proc.stdin is not None and not proc.stdin.closed:
                try:
                    proc.stdin.flush()
                except Exception:
                    pass
                try:
                    proc.stdin.close()
                except Exception:
                    pass
            proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            proc.terminate()
            try:
                proc.wait(timeout=2.0)
            except subprocess.TimeoutExpired:
                proc.kill()
        finally:
            if proc.stderr is not None and not proc.stderr.closed:
                proc.stderr.close()


@dataclass
class RecordingConfig:
    record_mp4: bool = False
    record_frames: bool = False
    mp4_fps: float = DEFAULT_MP4_FPS
    frames_fps: float = DEFAULT_FRAMES_FPS
    backend: str = "auto"
    mask_mode: str = "auto"
    cli_masks: Sequence[MaskRect] = ()
    layout_path: Path = DEFAULT_LAYOUT_PATH
    window_title: str | None = None
    window_match: str = "exact"
    wait_for_game: bool = False
    desktop: bool = False
    monitor_index: int = 1
    start_debounce_sec: float = 3.0
    stop_debounce_sec: float = 9.0
    max_duration_sec: float | None = None
    max_frames: int | None = None
    out_dir: Path | None = None
    ffmpeg_path: str | None = None
    frame_format: str = "jpg"


@dataclass
class RecordingResult:
    out_dir: Path
    manifest_path: Path
    mp4_path: Path | None
    backend: str
    window_scoped: bool
    encoder: str | None
    applied_masks: list[MaskRect]
    mp4_frames: int
    sampled_frames: int
    resolution: tuple[int, int]
    manifest: dict = field(default_factory=dict)


def _write_json_atomic(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


class WinMatchRecorder:
    """Orchestrates passive Windows match capture, masking, MP4 encoding, and 1fps frame sampling."""

    def __init__(
        self,
        config: RecordingConfig,
        frame_source: FrameSource | None = None,
        source_factory: Callable[[str, int | None, int], FrameSource] = create_frame_source,
        window_finder: Callable[[str, str], WindowInfo | None] | None = None,
        clock: Callable[[], float] = time.time,
        sleeper: Callable[[float], None] = time.sleep,
        encoder_prober: Callable[[str, int, int], str] | None = None,
        mp4_writer_cls: type[FfmpegMp4Writer] = FfmpegMp4Writer,
    ) -> None:
        if not config.record_mp4 and not config.record_frames:
            raise ValueError("At least one of record_mp4 or record_frames must be True")
        self.cfg = config
        self._injected_source = frame_source
        self._source_factory = source_factory
        self._window_finder = window_finder or (lambda title, mode: find_game_window(title, mode))
        self._clock = clock
        self._sleeper = sleeper
        self._encoder_prober = encoder_prober
        self._mp4_writer_cls = mp4_writer_cls

    def _resolve_target_window_spec(self, layout_cfg: dict) -> tuple[str, str]:
        title = (
            self.cfg.window_title
            or layout_cfg.get("window_title")
            or DEFAULT_GAME_WINDOW_TITLE
        )
        match_mode = self.cfg.window_match or layout_cfg.get("window_match") or "exact"
        if match_mode not in VALID_WINDOW_MATCH_MODES:
            match_mode = "exact"
        return str(title), str(match_mode)

    def _await_initial_window(self, title: str, match_mode: str, debouncer: WindowDebouncer) -> WindowInfo:
        announced = False
        while True:
            now = self._clock()
            win = self._window_finder(title, match_mode)
            action = debouncer.update(win, now)
            if action == "start" and win is not None:
                print(f"detected '{win.title}' ({win.width}x{win.height}); starting capture")
                return win
            if not announced:
                print(
                    f"waiting for game window '{title}' ({match_mode} match, "
                    f"{self.cfg.start_debounce_sec:g}s debounce) ... Ctrl-C to cancel"
                )
                announced = True
            self._sleeper(0.25)

    def run(self) -> RecordingResult:
        cfg = self.cfg
        layout_cfg = load_layout_config(cfg.layout_path)
        layout_masks = load_overlay_masks(cfg.layout_path)
        target_title, match_mode = self._resolve_target_window_spec(layout_cfg)

        debouncer = WindowDebouncer(
            start_debounce_sec=cfg.start_debounce_sec,
            stop_debounce_sec=cfg.stop_debounce_sec,
        )

        active_hwnd: int | None = None
        source: FrameSource | None = self._injected_source
        owns_source = source is None

        if source is not None:
            source.open()
        elif cfg.desktop:
            source = self._source_factory(cfg.backend, None, cfg.monitor_index)
        elif cfg.wait_for_game:
            win = self._await_initial_window(target_title, match_mode, debouncer)
            active_hwnd = win.hwnd
            source = self._source_factory(cfg.backend, active_hwnd, cfg.monitor_index)
        else:
            win = self._window_finder(target_title, match_mode)
            if win is None or not win.has_valid_rect:
                raise RuntimeError(
                    f"Game window '{target_title}' not found (or minimized). "
                    f"Pass --wait-for-game to wait for match launch, or --desktop for desktop capture."
                )
            active_hwnd = win.hwnd
            debouncer.state = "active"
            source = self._source_factory(cfg.backend, active_hwnd, cfg.monitor_index)

        out_dir = (
            Path(cfg.out_dir)
            if cfg.out_dir is not None
            else ROOT / "recordings" / datetime.now().strftime("%Y%m%d-%H%M%S")
        )
        out_dir.mkdir(parents=True, exist_ok=True)
        frames_dir = out_dir / "frames"
        if cfg.record_frames:
            frames_dir.mkdir(parents=True, exist_ok=True)
        manifest_path = out_dir / "manifest.json"
        mp4_path = out_dir / "game.mp4" if cfg.record_mp4 else None

        mp4_writer: FfmpegMp4Writer | None = None
        encoder: str | None = None
        ffmpeg_exe: str | None = None
        if cfg.record_mp4:
            ffmpeg_exe = find_ffmpeg(cfg.ffmpeg_path or layout_cfg.get("ffmpeg_path"))

        applied_masks = resolve_effective_masks(
            backend=source.backend_name,
            is_window_scoped=source.is_window_scoped,
            mask_mode=cfg.mask_mode,
            layout_masks=layout_masks,
            cli_masks=cfg.cli_masks,
        )

        tick_fps = max(
            cfg.mp4_fps if cfg.record_mp4 else 0.0,
            cfg.frames_fps if cfg.record_frames else 0.0,
            1.0,
        )
        tick_interval = 1.0 / tick_fps
        mp4_interval = 1.0 / cfg.mp4_fps if cfg.record_mp4 else float("inf")
        frame_interval = 1.0 / cfg.frames_fps if cfg.record_frames else float("inf")

        started_ts: float | None = None
        next_mp4_ts = 0.0
        next_frame_ts = 0.0
        locked_size: tuple[int, int] | None = None
        sampled_entries: list[dict] = []
        mp4_frames_count = 0
        total_iterations = 0
        ext = "png" if cfg.frame_format.lower() == "png" else "jpg"
        created_iso = datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")

        def build_manifest(now_ts: float) -> dict:
            st = started_ts if started_ts is not None else now_ts
            w, h = locked_size or (0, 0)
            return {
                "version": "v1",
                "platform": sys.platform,
                "created_at": created_iso,
                "started_ts": round(st, 3),
                "ended_ts": round(now_ts, 3),
                "duration_sec": round(max(0.0, now_ts - st), 3),
                "backend": source.backend_name if source is not None else cfg.backend,
                "window_scoped": bool(source.is_window_scoped) if source is not None else False,
                "window_title": None if cfg.desktop else target_title,
                "resolution": {"width": w, "height": h},
                "mask_mode": cfg.mask_mode,
                "applied_masks": [list(m) for m in applied_masks],
                "modes": {
                    "record_mp4": bool(cfg.record_mp4),
                    "record_frames": bool(cfg.record_frames),
                },
                "mp4": (
                    {
                        "path": "game.mp4",
                        "fps": cfg.mp4_fps,
                        "encoder": encoder,
                        "frame_count": mp4_frames_count,
                    }
                    if cfg.record_mp4
                    else None
                ),
                "frames_fps": cfg.frames_fps if cfg.record_frames else None,
                "frame_count": len(sampled_entries),
                "frames": sampled_entries,
            }

        prev_sigterm = None
        if hasattr(signal, "SIGTERM"):
            try:
                prev_sigterm = signal.getsignal(signal.SIGTERM)
                signal.signal(signal.SIGTERM, lambda *_: (_ for _ in ()).throw(KeyboardInterrupt()))
            except ValueError:
                prev_sigterm = None

        print(
            f"recording to {out_dir} (backend={source.backend_name}, "
            f"window_scoped={source.is_window_scoped}, masks={len(applied_masks)}); Ctrl-C to stop"
        )

        try:
            while True:
                loop_t0 = self._clock()
                if started_ts is not None and cfg.max_duration_sec is not None:
                    if loop_t0 - started_ts >= cfg.max_duration_sec:
                        break
                if cfg.max_frames is not None and total_iterations >= cfg.max_frames:
                    break

                # Window lifecycle & reconnect debounce when tracking a live game window
                if owns_source and not cfg.desktop and cfg.wait_for_game:
                    win = self._window_finder(target_title, match_mode)
                    status = debouncer.update(win, loop_t0)
                    if status == "stop":
                        print(f"game window absent for {cfg.stop_debounce_sec:g}s; stopping recording cleanly")
                        break
                    if status in ("paused", "grace"):
                        self._sleeper(min(0.25, tick_interval))
                        continue
                    if win is not None and active_hwnd is not None and win.hwnd != active_hwnd:
                        # Game reconnected with a new HWND within grace window: rebind seamlessly!
                        source.close()
                        active_hwnd = win.hwnd
                        source = self._source_factory(cfg.backend, active_hwnd, cfg.monitor_index)
                        applied_masks = resolve_effective_masks(
                            backend=source.backend_name,
                            is_window_scoped=source.is_window_scoped,
                            mask_mode=cfg.mask_mode,
                            layout_masks=layout_masks,
                            cli_masks=cfg.cli_masks,
                        )

                captured: CapturedFrame | None = source.grab()
                if captured is None:
                    if not owns_source:
                        # Deterministic mock/file stream exhausted
                        break
                    self._sleeper(min(0.1, tick_interval))
                    continue

                now = captured.timestamp
                if started_ts is None:
                    started_ts = loop_t0
                    next_mp4_ts = loop_t0
                    next_frame_ts = loop_t0
                    init_even = ensure_even_rgb(captured.image)
                    ih, iw = init_even.shape[:2]
                    locked_size = (iw, ih)
                    if cfg.record_mp4 and ffmpeg_exe is not None and mp4_path is not None:
                        prober = self._encoder_prober or (
                            lambda ff, w, h: probe_h264_encoder(ff, width=w, height=h)
                        )
                        encoder = prober(ffmpeg_exe, iw, ih)
                        print(f"  mp4 encoder: {encoder} ({iw}x{ih} @ {cfg.mp4_fps:g} fps)")
                        mp4_writer = self._mp4_writer_cls(
                            ffmpeg_path=ffmpeg_exe,
                            output_path=mp4_path,
                            width=iw,
                            height=ih,
                            fps=cfg.mp4_fps,
                            encoder=encoder,
                        )

                frame_img = ensure_even_rgb(captured.image, target_size=locked_size)
                if applied_masks:
                    frame_img = apply_masks(frame_img, applied_masks, fill_value=0, copy=True)

                due_mp4 = cfg.record_mp4 and mp4_writer is not None and loop_t0 >= next_mp4_ts - 1e-6
                due_frame = cfg.record_frames and loop_t0 >= next_frame_ts - 1e-6

                if due_mp4 and mp4_writer is not None:
                    mp4_writer.write_frame(frame_img)
                    mp4_frames_count = mp4_writer.frames_written
                    next_mp4_ts = max(next_mp4_ts + mp4_interval, loop_t0)

                if due_frame:
                    idx = len(sampled_entries)
                    rel_file = f"frames/frame_{idx:06d}.{ext}"
                    abs_file = out_dir / rel_file
                    pil_im = Image.fromarray(frame_img, mode="RGB")
                    if ext == "jpg":
                        pil_im.save(abs_file, format="JPEG", quality=92)
                    else:
                        pil_im.save(abs_file, format="PNG")
                    sampled_entries.append({
                        "index": idx,
                        "file": rel_file,
                        "ts": round(now, 3),
                        "elapsed_sec": round(max(0.0, loop_t0 - started_ts), 3),
                    })
                    next_frame_ts = max(next_frame_ts + frame_interval, loop_t0)
                    if idx % 10 == 0:
                        _write_json_atomic(manifest_path, build_manifest(loop_t0))

                total_iterations += 1
                if cfg.max_duration_sec is not None and (self._clock() - started_ts) >= cfg.max_duration_sec:
                    break
                if cfg.max_frames is not None and total_iterations >= cfg.max_frames:
                    break

                elapsed = self._clock() - loop_t0
                sleep_for = max(0.0, tick_interval - elapsed)
                if sleep_for > 0:
                    self._sleeper(sleep_for)
        except KeyboardInterrupt:
            print("\nstopping recording gracefully...")
        finally:
            if prev_sigterm is not None:
                try:
                    signal.signal(signal.SIGTERM, prev_sigterm)
                except Exception:
                    pass
            if mp4_writer is not None:
                mp4_writer.close()
                mp4_frames_count = mp4_writer.frames_written
            if source is not None:
                source.close()
            end_now = self._clock()
            final_manifest = build_manifest(end_now)
            _write_json_atomic(manifest_path, final_manifest)

        res_size = locked_size or (0, 0)
        print(
            f"saved recording -> {out_dir} "
            f"(mp4_frames={mp4_frames_count}, sampled_frames={len(sampled_entries)})"
        )
        return RecordingResult(
            out_dir=out_dir,
            manifest_path=manifest_path,
            mp4_path=mp4_path,
            backend=final_manifest["backend"],
            window_scoped=final_manifest["window_scoped"],
            encoder=encoder,
            applied_masks=list(applied_masks),
            mp4_frames=mp4_frames_count,
            sampled_frames=len(sampled_entries),
            resolution=res_size,
            manifest=final_manifest,
        )


def add_cli_args(ap: argparse.ArgumentParser) -> None:
    """Register Windows v1 capture arguments on an ArgumentParser (shared with capture/record.py)."""
    grp = ap.add_argument_group("Windows v1 passive capture")
    grp.add_argument("--record-mp4", action="store_true", help="record crash-resilient game.mp4 via ffmpeg (default 12 fps)")
    grp.add_argument("--record-frames", action="store_true", help="sample 1.0 fps frames + manifest.json to recordings/<ts>/")
    grp.add_argument("--fps", type=float, default=None, help="capture FPS (default: 12.0 for --record-mp4, 1.0 for --record-frames)")
    grp.add_argument("--frames-fps", type=float, default=None, help="frame sampling FPS when combined with --record-mp4 (default: 1.0)")
    grp.add_argument("--backend", choices=VALID_BACKENDS, default="auto", help="capture backend: auto (wgc -> dxcam -> mss)")
    grp.add_argument("--mask-mode", choices=VALID_MASK_MODES, default="auto", help="overlay mask policy (default: auto)")
    grp.add_argument("--layout", default=None, help="path to layout.json (default: repo root layout.json)")
    grp.add_argument("--wait-for-game", action="store_true", help="wait for TFT game window with start/stop debounce")
    grp.add_argument("--window-match", choices=VALID_WINDOW_MATCH_MODES, default="exact", help="window title matching mode (default: exact)")
    grp.add_argument("--desktop", action="store_true", help="capture full monitor instead of a specific game window")
    grp.add_argument("--monitor", type=int, default=1, help="1-based monitor index for desktop/fallback capture (default: 1)")
    grp.add_argument("--start-debounce", type=float, default=3.0, help="seconds window must stay valid before starting (default: 3.0)")
    grp.add_argument("--stop-debounce", type=float, default=9.0, help="seconds window must stay absent before stopping (default: 9.0)")
    grp.add_argument("--duration", type=float, default=None, help="optional max recording duration in seconds")
    grp.add_argument("--out-dir", default=None, help="optional explicit output folder (default: recordings/<timestamp>)")
    grp.add_argument("--ffmpeg", default=None, help="optional path to ffmpeg executable")
    grp.add_argument("--frame-format", choices=("jpg", "png"), default="jpg", help="image format for --record-frames (default: jpg)")


def config_from_args(args: argparse.Namespace) -> RecordingConfig:
    """Build RecordingConfig from parsed CLI args."""
    cli_masks = [parse_mask_arg(m) for m in getattr(args, "mask", []) or []]
    record_mp4 = bool(getattr(args, "record_mp4", False))
    record_frames = bool(getattr(args, "record_frames", False))
    raw_fps = getattr(args, "fps", None)
    raw_frames_fps = getattr(args, "frames_fps", None)
    mp4_fps = float(raw_fps) if raw_fps is not None else DEFAULT_MP4_FPS
    if raw_frames_fps is not None:
        frames_fps = float(raw_frames_fps)
    elif not record_mp4 and raw_fps is not None:
        frames_fps = float(raw_fps)
    else:
        frames_fps = DEFAULT_FRAMES_FPS
    if mp4_fps <= 0 or frames_fps <= 0:
        raise ValueError("FPS values must be positive")
    layout_path = Path(args.layout) if getattr(args, "layout", None) else DEFAULT_LAYOUT_PATH
    out_dir = Path(args.out_dir) if getattr(args, "out_dir", None) else None
    return RecordingConfig(
        record_mp4=record_mp4,
        record_frames=record_frames,
        mp4_fps=mp4_fps,
        frames_fps=frames_fps,
        backend=getattr(args, "backend", "auto"),
        mask_mode=getattr(args, "mask_mode", "auto"),
        cli_masks=cli_masks,
        layout_path=layout_path,
        window_title=getattr(args, "window", None),
        window_match=getattr(args, "window_match", "exact"),
        wait_for_game=bool(getattr(args, "wait_for_game", False)),
        desktop=bool(getattr(args, "desktop", False)),
        monitor_index=int(getattr(args, "monitor", 1)),
        start_debounce_sec=float(getattr(args, "start_debounce", 3.0)),
        stop_debounce_sec=float(getattr(args, "stop_debounce", 9.0)),
        max_duration_sec=getattr(args, "duration", None),
        out_dir=out_dir,
        ffmpeg_path=getattr(args, "ffmpeg", None),
        frame_format=getattr(args, "frame_format", "jpg"),
    )


def maybe_run_cli(args: argparse.Namespace) -> bool:
    """Entry hook for capture/record.py. Returns True if Windows v1 capture handled the invocation."""
    if getattr(args, "record_mp4", False) or getattr(args, "record_frames", False):
        if getattr(args, "vod", None) or getattr(args, "replay", None):
            raise SystemExit("--record-mp4 / --record-frames cannot be combined with --vod or --replay")
        cfg = config_from_args(args)
        WinMatchRecorder(cfg).run()
        return True
    if sys.platform == "win32" and not getattr(args, "vod", None) and not getattr(args, "replay", None):
        if not (HERE / "tftcap").exists():
            raise SystemExit(
                "Windows v1 capture requires --record-mp4 and/or --record-frames "
                "(e.g. `python capture/record.py --record-mp4 --record-frames --wait-for-game`)."
            )
    return False


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--mask", action="append", default=[], help="ignore x1,y1,x2,y2 (frame fractions); repeatable")
    ap.add_argument("--window", default=None, help=f"target window title (default: {DEFAULT_GAME_WINDOW_TITLE!r})")
    add_cli_args(ap)
    args = ap.parse_args(argv)
    if not args.record_mp4 and not args.record_frames:
        ap.error("Specify --record-mp4 and/or --record-frames")
    cfg = config_from_args(args)
    WinMatchRecorder(cfg).run()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
