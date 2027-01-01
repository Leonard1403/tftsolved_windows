# AGENTS.md — Workspace & Project Rules

All AI agents and contributors working in this repository MUST follow these permanent rules:

1. **No Nested Clones**: Never run `git clone` inside this workspace directory. Always work directly inside the existing repository root (`git rev-parse --show-toplevel`).
2. **Personal Fork Only (`origin`)**: Integrate feature branches (`v1`, `v2`, `v3`, etc.) into `main` on the personal fork (`origin` — `Leonard1403/tftsolved_windows`). **Never** push to or open Pull Requests against upstream (`alexzxiang/tftsolved`).
3. **Preserve `engine/`**: Do not modify anything under `engine/` unless explicitly requested by the user.
4. **Strict Passive Windows Capture (Vanguard & Riot Policy Safe)**:
   - Use strictly passive OS/screen pixel capture only (`wgc`, `dxcam`, `mss`).
   - **No** game process handles or memory reads.
   - **No** DLL injection, graphics API hooks, or driver tampering.
   - **No** synthetic mouse/keyboard inputs or automation.
   - **No** live in-game gameplay overlays or real-time decision assistance (strictly post-game review and planning).
