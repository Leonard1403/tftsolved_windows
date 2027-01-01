# Windows v1 passive capture, overlay mask policy, window debounce, NVENC fallback, and recorder tests.
#   python -I tests/test_win_recorder.py
from __future__ import annotations

import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

import numpy as np
from PIL import Image

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT / "capture"), str(ROOT / "tools"), str(ROOT / "engine")]

from overlay_mask import (  # noqa: E402
    apply_masks,
    load_layout_config,
    load_overlay_masks,
    normalize_mask,
    parse_mask_arg,
    resolve_effective_masks,
    save_overlay_masks,
)
import setup_masks  # noqa: E402
from win_capture import (  # noqa: E402
    DEFAULT_GAME_WINDOW_TITLE,
    FileFrameSource,
    MockFrameSource,
    WindowDebouncer,
    WindowInfo,
    find_game_window,
)
from win_recorder import (  # noqa: E402
    FfmpegMp4Writer,
    RecordingConfig,
    WinMatchRecorder,
    build_ffmpeg_mp4_cmd,
    config_from_args,
    ensure_even_rgb,
    find_ffmpeg,
    find_ffprobe,
    probe_h264_encoder,
)


def test_passive_safety_contract() -> None:
    """Ensure no Windows v1 module references memory-reading, DLL injection, hooking, or synthetic input APIs."""
    forbidden = (
        "OpenProcess",
        "ReadProcessMemory",
        "WriteProcessMemory",
        "VirtualAllocEx",
        "CreateRemoteThread",
        "SetWindowsHookEx",
        "SendInput",
        "mouse_event",
        "keybd_event",
        "PostMessageW",
        "SendMessageW",
        "pymem",
    )
    checked = [
        ROOT / "capture" / "overlay_mask.py",
        ROOT / "capture" / "win_capture.py",
        ROOT / "capture" / "win_recorder.py",
        ROOT / "tools" / "setup_masks.py",
    ]
    for path in checked:
        src = path.read_text(encoding="utf-8")
        for token in forbidden:
            assert token not in src, f"Forbidden token {token!r} found in {path}"


def test_mask_policy_and_pixel_masking() -> None:
    layout_masks = [(0.75, 0.60, 1.0, 1.0)]
    cli_masks = [parse_mask_arg("0.0,0.0,0.2,0.1")]

    # Window-scoped WGC skips layout.json overlay_masks in 'auto' mode, unless --mask or --mask-mode always
    assert resolve_effective_masks("wgc", True, "auto", layout_masks, ()) == []
    assert resolve_effective_masks("wgc", True, "auto", layout_masks, cli_masks) == cli_masks
    assert resolve_effective_masks("wgc", True, "always", layout_masks, ()) == layout_masks

    # Monitor-fallback backends (dxcam, mss, or desktop WGC) auto-apply layout.json masks
    assert resolve_effective_masks("dxcam", False, "auto", layout_masks, ()) == layout_masks
    assert resolve_effective_masks("mss", False, "auto", layout_masks, cli_masks) == [*layout_masks, *cli_masks]
    assert resolve_effective_masks("wgc", False, "auto", layout_masks, ()) == layout_masks
    assert resolve_effective_masks("mss", False, "never", layout_masks, cli_masks) == []

    # Invalid mask coordinates raise ValueError
    for bad in ("0.5,0.5,0.5,0.8", "0.8,0.2,0.3,0.9", "0.1,0.2,0.3"):
        try:
            parse_mask_arg(bad)
            raise AssertionError(f"Expected ValueError for {bad!r}")
        except ValueError:
            pass

    # Pixel masking blacks out target box without mutating input when copy=True
    img = np.full((100, 200, 3), 200, dtype=np.uint8)
    masked = apply_masks(img, [(0.5, 0.2, 1.0, 0.8)], fill_value=0, copy=True)
    assert int(img.min()) == 200
    assert np.all(masked[20:80, 100:200] == 0)
    assert np.all(masked[0:20, :] == 200)
    assert np.all(masked[:, 0:100] == 200)


def test_layout_persistence_and_setup_masks_cli() -> None:
    tmp = Path(tempfile.mkdtemp())
    try:
        layout_file = tmp / "layout.json"
        # Seed a future v2 key to make sure save_overlay_masks preserves unrelated config
        layout_file.write_text(json.dumps({"board_4x7": {"calibrated": True}}), encoding="utf-8")
        sample_img = tmp / "sample.png"
        Image.fromarray(np.full((80, 160, 3), 180, dtype=np.uint8), mode="RGB").save(sample_img)
        preview_img = tmp / "preview.png"

        rc = setup_masks.main([
            "--image", str(sample_img),
            "--layout", str(layout_file),
            "--add", "0.5,0.5,1.0,1.0",
            "--preview-out", str(preview_img),
            "--no-gui",
        ])
        assert rc == 0
        cfg = load_layout_config(layout_file)
        assert cfg["board_4x7"] == {"calibrated": True}
        assert load_overlay_masks(layout_file) == [normalize_mask((0.5, 0.5, 1.0, 1.0))]
        assert preview_img.is_file()
        arr = np.asarray(Image.open(preview_img).convert("RGB"))
        assert np.all(arr[40:80, 80:160] == 0)
        assert np.all(arr[0:35, 0:75] > 150)

        # Updating masks directly preserves extra keys
        save_overlay_masks(layout_file, [(0.1, 0.1, 0.3, 0.3)])
        assert load_layout_config(layout_file)["board_4x7"] == {"calibrated": True}
        assert load_overlay_masks(layout_file) == [(0.1, 0.1, 0.3, 0.3)]
    finally:
        shutil.rmtree(tmp)


def test_window_matching_and_debounce() -> None:
    lobby = WindowInfo(hwnd=101, title="League of Legends", left=100, top=100, width=1280, height=720)
    browser = WindowInfo(hwnd=102, title="League of Legends (TM) Client - Guide", left=0, top=0, width=1920, height=1080)
    game = WindowInfo(hwnd=202, title=DEFAULT_GAME_WINDOW_TITLE, left=0, top=0, width=1920, height=1080)

    # Lobby & browser windows are ignored under exact default title match
    assert find_game_window(window_provider=lambda: [lobby, browser]) is None
    matched = find_game_window(window_provider=lambda: [lobby, browser, game])
    assert matched == game

    # Start debounce (~3s) and stop absence debounce (~9s)
    deb = WindowDebouncer(start_debounce_sec=3.0, stop_debounce_sec=9.0)
    zero_win = WindowInfo(hwnd=202, title=DEFAULT_GAME_WINDOW_TITLE, left=0, top=0, width=0, height=0)
    min_win = WindowInfo(hwnd=202, title=DEFAULT_GAME_WINDOW_TITLE, left=-32000, top=-32000, width=0, height=0, is_minimized=True)

    assert deb.update(None, 0.0) == "waiting"
    assert deb.update(game, 1.0) == "waiting"
    assert deb.update(game, 3.5) == "waiting"      # 2.5s elapsed < 3.0s
    assert deb.update(zero_win, 3.6) == "waiting"  # 0x0 loading blip resets timer
    assert deb.update(game, 4.0) == "waiting"
    assert deb.update(game, 6.9) == "waiting"
    assert deb.update(game, 7.0) == "start"        # 3.0s continuous valid dimensions -> start!
    assert deb.update(game, 8.0) == "active"

    # Fullscreen alt-tab minimizes window for 25s -> paused, never stops or splits match
    assert deb.update(min_win, 10.0) == "paused"
    assert deb.update(min_win, 35.0) == "paused"
    assert deb.update(game, 36.0) == "active"

    # Reconnect / transition absence for 6s (< 9s) recovers cleanly
    assert deb.update(None, 40.0) == "grace"
    assert deb.update(None, 46.0) == "grace"
    reconnected = WindowInfo(hwnd=303, title=DEFAULT_GAME_WINDOW_TITLE, left=0, top=0, width=1920, height=1080)
    assert deb.update(reconnected, 46.5) == "active"

    # Actual match exit: absent for >= 9.0s -> clean stop
    assert deb.update(None, 50.0) == "grace"
    assert deb.update(None, 58.9) == "grace"
    assert deb.update(None, 59.0) == "stop"
    assert deb.update(game, 60.0) == "stopped"


def test_frame_sources_and_nvenc_probe() -> None:
    tmp = Path(tempfile.mkdtemp())
    try:
        img_a = np.full((65, 129, 3), 90, dtype=np.uint8)  # odd dims to test ensure_even_rgb too
        even = ensure_even_rgb(img_a)
        assert even.shape == (64, 128, 3)
        resized = ensure_even_rgb(img_a, target_size=(100, 50))
        assert resized.shape == (50, 100, 3)

        for idx, val in enumerate((40, 120)):
            Image.fromarray(np.full((48, 64, 3), val, dtype=np.uint8), mode="RGB").save(tmp / f"f_{idx}.png")

        with FileFrameSource(tmp, loop=False) as fsrc:
            f0 = fsrc.grab()
            f1 = fsrc.grab()
            f2 = fsrc.grab()
            assert f0 is not None and int(f0.image[0, 0, 0]) == 40
            assert f1 is not None and int(f1.image[0, 0, 0]) == 120
            assert f2 is None

        # NVENC runtime probe succeeds -> h264_nvenc; fails/raises -> libx264 fallback
        ok_runner = lambda *a, **kw: subprocess.CompletedProcess(a[0], 0, b"", b"")  # noqa: E731
        fail_runner = lambda *a, **kw: subprocess.CompletedProcess(a[0], 1, b"", b"No NVENC device")  # noqa: E731
        assert probe_h264_encoder("ffmpeg", runner=ok_runner) == "h264_nvenc"
        assert probe_h264_encoder("ffmpeg", runner=fail_runner) == "libx264"

        cmd_nv = build_ffmpeg_mp4_cmd("ffmpeg", "game.mp4", 1920, 1080, 12.0, "h264_nvenc")
        cmd_sw = build_ffmpeg_mp4_cmd("ffmpeg", "game.mp4", 1920, 1080, 12.0, "libx264")
        assert "+frag_keyframe+empty_moov" in cmd_nv and "h264_nvenc" in cmd_nv
        assert "+frag_keyframe+empty_moov" in cmd_sw and "libx264" in cmd_sw
    finally:
        shutil.rmtree(tmp)


def test_recorder_modes_ctrl_c_and_reconnect() -> None:
    tmp = Path(tempfile.mkdtemp())
    try:
        layout_path = tmp / "layout.json"
        save_overlay_masks(layout_path, [(0.5, 0.0, 1.0, 1.0)])
        raw_frame = np.full((64, 96, 3), 210, dtype=np.uint8)

        # 1. Monitor-fallback backend (mss) auto-applies layout.json masks and writes frames + manifest.json
        fake_now = [1000.0]
        def advance_sleep(dt: float) -> None:
            fake_now[0] += dt

        mss_mock = MockFrameSource([raw_frame], backend_name="mss", is_window_scoped=False, clock=lambda: fake_now[0])
        cfg_mss = RecordingConfig(
            record_frames=True,
            frames_fps=1.0,
            mask_mode="auto",
            layout_path=layout_path,
            max_frames=3,
            out_dir=tmp / "rec_mss",
        )
        res_mss = WinMatchRecorder(cfg_mss, frame_source=mss_mock, clock=lambda: fake_now[0], sleeper=advance_sleep).run()
        assert res_mss.sampled_frames == 3
        assert res_mss.applied_masks == [(0.5, 0.0, 1.0, 1.0)]
        manifest = json.loads(res_mss.manifest_path.read_text(encoding="utf-8"))
        assert manifest["backend"] == "mss"
        assert manifest["resolution"] == {"width": 96, "height": 64}
        assert len(manifest["frames"]) == 3
        saved_px = np.asarray(Image.open(tmp / "rec_mss" / manifest["frames"][0]["file"]).convert("RGB"))
        assert int(saved_px[:, :40].mean()) > 190
        assert int(saved_px[:, 56:].mean()) < 10  # right half masked black

        # 2. Window-scoped WGC skips layout.json masks in 'auto' mode
        fake_now[0] = 2000.0
        wgc_mock = MockFrameSource([raw_frame], backend_name="wgc", is_window_scoped=True, clock=lambda: fake_now[0])
        cfg_wgc = RecordingConfig(
            record_frames=True,
            frames_fps=1.0,
            mask_mode="auto",
            layout_path=layout_path,
            max_frames=2,
            out_dir=tmp / "rec_wgc",
        )
        res_wgc = WinMatchRecorder(cfg_wgc, frame_source=wgc_mock, clock=lambda: fake_now[0], sleeper=advance_sleep).run()
        assert res_wgc.applied_masks == []
        saved_wgc_px = np.asarray(Image.open(tmp / "rec_wgc" / "frames" / "frame_000000.jpg").convert("RGB"))
        assert int(saved_wgc_px[:, 56:].mean()) > 190  # unmasked on window-scoped WGC!

        # 3. Graceful Ctrl+C during --record-mp4 closes writer cleanly and finalizes manifest.json
        closed_writers: list[FakeMp4Writer] = []

        class FakeMp4Writer:
            def __init__(self, ffmpeg_path, output_path, width, height, fps=12.0, encoder="libx264"):
                self.output_path = Path(output_path)
                self.encoder = encoder
                self.frames_written = 0
                self.closed = False
                self.output_path.write_bytes(b"FAKE_FRAG_MP4")
                closed_writers.append(self)

            def write_frame(self, frame_rgb: np.ndarray) -> None:
                self.frames_written += 1
                if self.frames_written >= 4:
                    raise KeyboardInterrupt()

            def close(self, timeout: float = 10.0) -> None:
                self.closed = True

        fake_now[0] = 3000.0
        mp4_mock = MockFrameSource([raw_frame], backend_name="wgc", is_window_scoped=True, clock=lambda: fake_now[0])
        cfg_mp4 = RecordingConfig(
            record_mp4=True,
            mp4_fps=12.0,
            layout_path=layout_path,
            out_dir=tmp / "rec_ctrlc",
            ffmpeg_path=__file__,  # dummy existing file path for find_ffmpeg
        )
        res_mp4 = WinMatchRecorder(
            cfg_mp4,
            frame_source=mp4_mock,
            clock=lambda: fake_now[0],
            sleeper=advance_sleep,
            encoder_prober=lambda _ff, _w, _h: "libx264",
            mp4_writer_cls=FakeMp4Writer,
        ).run()
        assert len(closed_writers) == 1 and closed_writers[0].closed is True
        assert res_mp4.mp4_frames == 4
        assert res_mp4.manifest_path.is_file()
        m_ctrlc = json.loads(res_mp4.manifest_path.read_text(encoding="utf-8"))
        assert m_ctrlc["mp4"]["encoder"] == "libx264" and m_ctrlc["mp4"]["frame_count"] == 4

        # 4. --wait-for-game lifecycle with HWND reconnect inside grace window, then clean stop after 9s absence
        fake_now[0] = 0.0
        opened_hwnds: list[int | None] = []

        def fake_window_finder(_title: str, _mode: str) -> WindowInfo | None:
            t = fake_now[0]
            if t < 1.0:
                return None
            if t < 6.0:
                return WindowInfo(hwnd=500, title=DEFAULT_GAME_WINDOW_TITLE, left=0, top=0, width=96, height=64)
            if t < 9.0:
                return None  # 3s disconnect (< 9s stop debounce)
            if t < 11.0:
                return WindowInfo(hwnd=501, title=DEFAULT_GAME_WINDOW_TITLE, left=0, top=0, width=96, height=64)
            return None      # game ended at t=11.0 -> stops at t=20.0

        def fake_factory(_backend: str, hwnd: int | None, _mon: int):
            opened_hwnds.append(hwnd)
            s = MockFrameSource([raw_frame], backend_name="wgc", is_window_scoped=(hwnd is not None), clock=lambda: fake_now[0])
            s.open()
            return s

        cfg_wait = RecordingConfig(
            record_frames=True,
            frames_fps=1.0,
            wait_for_game=True,
            start_debounce_sec=3.0,
            stop_debounce_sec=9.0,
            layout_path=layout_path,
            out_dir=tmp / "rec_wait",
        )
        res_wait = WinMatchRecorder(
            cfg_wait,
            source_factory=fake_factory,
            window_finder=fake_window_finder,
            clock=lambda: fake_now[0],
            sleeper=advance_sleep,
        ).run()
        assert opened_hwnds == [500, 501], opened_hwnds
        assert res_wait.sampled_frames >= 3

        # 5. CLI FPS defaults check
        import argparse
        ap = argparse.ArgumentParser()
        ap.add_argument("--mask", action="append", default=[])
        ap.add_argument("--window", default=None)
        from win_recorder import add_cli_args
        add_cli_args(ap)
        c1 = config_from_args(ap.parse_args(["--record-mp4"]))
        assert c1.mp4_fps == 12.0
        c2 = config_from_args(ap.parse_args(["--record-frames"]))
        assert c2.frames_fps == 1.0
        c3 = config_from_args(ap.parse_args(["--record-mp4", "--record-frames", "--fps", "15"]))
        assert c3.mp4_fps == 15.0 and c3.frames_fps == 1.0

        # 6. Real FFmpeg fragmented MP4 smoke check (when ffmpeg is installed)
        try:
            ff = find_ffmpeg()
        except FileNotFoundError:
            ff = None
        if ff:
            # Tiny 128x96 automatically falls back past NVENC's minimum frame size to libx264;
            # 320x240 exercises h264_nvenc when an NVIDIA GPU is available (or libx264 otherwise).
            for w, h, name in ((128, 96, "smoke_tiny.mp4"), (320, 240, "smoke_hd.mp4")):
                mp4_out = tmp / name
                enc = probe_h264_encoder(ff, width=w, height=h)
                writer = FfmpegMp4Writer(ff, mp4_out, width=w, height=h, fps=12.0, encoder=enc)
                for k in range(12):
                    frame = np.full((h, w, 3), (k * 15) % 255, dtype=np.uint8)
                    writer.write_frame(frame)
                writer.close()
                assert mp4_out.is_file() and mp4_out.stat().st_size > 200
                fp = find_ffprobe(ffmpeg_path=ff)
                if fp:
                    probe = subprocess.run(
                        [fp, "-v", "error", "-show_entries", "stream=codec_name,width,height", "-of", "json", str(mp4_out)],
                        capture_output=True,
                        text=True,
                        check=True,
                    )
                    streams = json.loads(probe.stdout)["streams"]
                    assert streams[0]["codec_name"] == "h264"
                    assert streams[0]["width"] == w and streams[0]["height"] == h
    finally:
        shutil.rmtree(tmp)


if __name__ == "__main__":
    test_passive_safety_contract()
    test_mask_policy_and_pixel_masking()
    test_layout_persistence_and_setup_masks_cli()
    test_window_matching_and_debounce()
    test_frame_sources_and_nvenc_probe()
    test_recorder_modes_ctrl_c_and_reconnect()
    print("ok")
