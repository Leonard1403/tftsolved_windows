# Windows v1 Passive Match Capture — Live Testing Guide

Branch `v1` implements passive post-game match recording on Windows:
- **Primary backend**: Windows Graphics Capture (`wgc` via `windows-capture`) targeting the exact game window `"League of Legends (TM) Client"`.
- **Fallback backends**: Monitor capture (`dxcam` -> `mss`).
- **Anti-cheat & Riot policy compliance**: Strictly passive pixel capture. Never opens game process handles, never reads memory, never hooks graphics APIs, never sends synthetic inputs, and never displays in-game advice or overlays.

---

## 1. One-Time Setup

Run from PowerShell in the repo root:

```powershell
python -m venv .venv
.\.venv\Scripts\pip.exe install -r requirements-windows.txt
```

Verify `ffmpeg` and hardware H.264 (`h264_nvenc` -> `libx264` fallback):

```powershell
.\.venv\Scripts\python.exe -c "import sys; sys.path.insert(0, 'capture'); from win_recorder import find_ffmpeg, probe_h264_encoder; ff = find_ffmpeg(); print('ffmpeg:', ff); print('selected encoder:', probe_h264_encoder(ff, 1920, 1080))"
```

*(If `ffmpeg` is not installed yet, run `winget install Gyan.FFmpeg` and restart PowerShell, or pass `--ffmpeg C:\path\to\ffmpeg.exe`.)*

---

## 2. Optional Overlay Mask Setup (`layout.json`)

When capturing via window-scoped `wgc` (`--mask-mode auto`, default), Windows automatically excludes external transparent overlay windows (Overwolf, Discord, etc.), so `overlay_masks` in `layout.json` are skipped automatically. If capture falls back to monitor capture (`dxcam` or `mss`), `overlay_masks` from `layout.json` are applied automatically.

To draw and preview `overlay_masks` interactively and save them to `layout.json`:

```powershell
# While in a TFT game (or Practice Tool / custom lobby):
.\.venv\Scripts\python.exe tools/setup_masks.py --wait-for-game

# Or from an existing 16:9 screenshot:
.\.venv\Scripts\python.exe tools/setup_masks.py --image path\to\screenshot.png
```

Controls inside the mask editor:
- **Left-click & drag**: Add normalized `[x1, y1, x2, y2]` mask box
- **Right-click inside box**: Delete that box
- **`P`**: Toggle solid-black masked preview
- **`Z` / `C`**: Undo last / Clear all
- **`S` / `Enter`**: Save `overlay_masks` to `layout.json`
- **`Esc`**: Cancel without saving

---

## 3. Quick 3-Second Desktop Sanity Check (Before Queuing)

Test both recording modes on your desktop before starting a match:

```powershell
# 3-second crash-resilient MP4 test (12 fps default)
.\.venv\Scripts\python.exe capture/record.py --record-mp4 --desktop --duration 3

# 3-second lightweight frame sampling test (1 fps default + manifest.json)
.\.venv\Scripts\python.exe capture/record.py --record-frames --desktop --duration 3
```

---

## 4. Recording a Live TFT Match

In TFT video settings, use **Borderless** (recommended) or **Windowed** (both `16:9` e.g. `1920x1080` / `2560x1440` and `21:9` ultrawide e.g. `3440x1440` capture natively in `v1`).

Start the recorder **before** or **during** a match. With `--wait-for-game`, it ignores the Riot/League Lobby client (`"League of Legends"`), waits until `"League of Legends (TM) Client"` has valid non-zero dimensions for `3s`, records silently in the background, tolerates alt-tabs and brief loading/reconnects, and stops cleanly `9s` after the match window closes (or anytime you press `Ctrl+C`):

```powershell
# Recommended: record both crash-resilient 12 fps VOD (game.mp4) and 1 fps frames + manifest.json
.\.venv\Scripts\python.exe capture/record.py --record-mp4 --record-frames --wait-for-game
```

Individual modes:

```powershell
# VOD only (recordings/<timestamp>/game.mp4 @ 12.0 fps)
.\.venv\Scripts\python.exe capture/record.py --record-mp4 --wait-for-game

# 1.0 fps frames + manifest.json only (recordings/<timestamp>/frames/)
.\.venv\Scripts\python.exe capture/record.py --record-frames --wait-for-game
```

Useful flags:
- `--fps 15`: Override MP4 frame rate (default `12.0`).
- `--backend wgc|dxcam|mss`: Force a specific capture backend (`auto` tries `wgc` -> `dxcam` -> `mss`).
- `--mask-mode auto|always|never`: Control `layout.json` mask application (`auto` default).
- `--mask 0.78,0.58,1.0,1.0`: Add an explicit mask rectangle on any backend (repeatable).

---

## 5. Post-Match Output Layout

Each match writes to `recordings/<YYYYMMDD-HHMMSS>/`:
- `game.mp4` — Fragmented H.264 VOD (`-movflags +frag_keyframe+empty_moov`), safe against abrupt stops.
- `frames/frame_000000.jpg ...` — `1.0` fps RGB frames for `v2` board/unit/item calibration and `v3` post-game analysis.
- `manifest.json` — Session metadata (`started_ts`, `ended_ts`, `resolution`, `backend`, `window_scoped`, `applied_masks`, `mp4`, and per-frame timestamps).
