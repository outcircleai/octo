# Octo Live Meeting Companion (`meeting/`)

The local Linux VM backend for Octo's `/meeting` Live Companion:

- **`server.py`** — FastAPI + WebSocket + Firestore bridge (`meeting_live/*`), concurrent tool routing (`ask_neon`, `update_sketch`, `create_octo_card`), 12 s deduplication, and strict `private` vs. `external` scope enforcement.
- **`architect.py`** — Stateful 3-slide visual deck engine (animated Mermaid architecture + `node_details` hover examples, 2×2 Impact/Effort matrix, Pro/Contra compare, KPI/ROI tiles, phased timeline, executive 1-pager) plus open-question tracking and follow-up drafts.
- **`renderer.py`** — Local SVG fallback renderer.
- **`audio_bridge.py`** — Optional PipeWire → Deepgram Nova-3 live audio bridge.
- **`teams_joiner.py`** — Optional Playwright Microsoft Teams Web joiner (always starts a fresh `access_scope="external", scope_locked=True` session with zero access to private data).

## Quick Setup

1. Install dependencies into your Octo venv:
   ```bash
   ~/.local/share/octo/venv/bin/pip install -r meeting/requirements.txt
   ```
2. Create `~/.config/octo/meeting-bot.env`:
   ```env
   DEEPGRAM_API_KEY=<your-deepgram-key>
   OCTO_PROJECT=<your-gcp-project-id>
   OCTO_BOARD_URL=https://<your-board-domain>
   OCTO_OWNER_NAME=<your-name>
   OCTO_ORG_NAME=<your-org>
   OCTO_COPILOT_NAME=Maya
   ```
3. Copy `meeting/meeting-bot.service.example` to `~/.config/systemd/user/meeting-bot.service`, adjust paths if needed, and start:
   ```bash
   systemctl --user daemon-reload
   systemctl --user enable --now meeting-bot.service
   ```
4. Open `https://<your-board-domain>/meeting` (protected behind your Octo Google OAuth login).
