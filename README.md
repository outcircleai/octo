# Octo — Personal AI Control Board (Open-Source Core)

**Octo** is a lightweight, harness-agnostic control board for solo founders and small teams running autonomous AI agents on a Linux VM.

- **1-Click Action Board (`board/`):** Mobile-friendly web UI (`board/static/board.html`, Cloud Run + Firestore + Google OAuth) with **1. Actions**, **2. Business (Goals)**, **3. Live Brain Chat**, and **4. Radar**.
- **Work-Driven Goals & Rule-Based Autonomy:** Clear 4-step Policy Gate (`NOT-AUS` → `external`/`destructive` or `no_auto_retry` always **1-Click** → `safe_auto` AND (`self_heal` or explicit owner-confirmed reversible rules in Firestore `rules/*`) **AUTO from click #1** → everything else **1-Click**). No artificial 5/5 stage-counter theater. See [`ARCHITECTURE.md`](ARCHITECTURE.md) for the binding 8 Principles and 3 Core Primitives.
- **2-Stage Card Quality Gate (`core/octo-post-card`):** Deterministic hard-check + AI self-review (`PASS / REWRITE / BLOCK`) before any card reaches your screen.
- **Agentic Goal Wizard:** Click `🎯 + Neues Goal starten` in the board chat (or run `octo-setup add-goal`) to create work-driven goals without manual cron setup.
- **Opt-In App Modules (`modules/`):** Core stays minimal by default (`enabled_modules: []`). Optional apps like **`modules/meeting/`** (Live Meeting Companion with 3-slide animated Mermaid deck & voice co-pilot) are enabled only when listed in `enabled_modules`.
- **Clean Core ↔ Private Separation:** Zero company-specific logic in this repo. Runtime state lives outside the repo in `~/.local/share/octo/workspace` and `~/.config/octo/<instance>.json`.

## Repository Layout

```text
octo/
├── board/      # Cloud Run + Firestore web board (app.py, static/board.html, optional module blueprints, deploy.sh)
├── core/       # Agent engine (octo_kernel.py, octo-setup, octo-chat-daemon, octo-queue-worker, octo-card-actions, octo-goal-autofix, octo-brain-oversight, octo-post-card, octo-mail, octo-mail-triage, octo-calendar, octo-drive, octo-connector-check, octo-browser-daemon, octo-vm-chrome-bridge, octo-chrome-ctl, octo-chrome-run, octo-goal-check, octo-schedule-view, octo-store, octo-guard, octo-verify)
├── modules/    # Optional opt-in Octo apps & bridges (modules/meeting/, modules/chrome-bridge/)
├── config/     # Minimal neutral instance config template (octo.example.json)
├── skills/     # Optional reusable agent skills
├── tests/      # OSS cleanliness, kernel, queue, board & connector unit tests (octo-verify)
├── .githooks/      # Pre-commit & pre-push neutrality guards
├── ARCHITECTURE.md # Binding 8 Principles & 3 Core Primitives (single source of truth)
├── PATTERNS.md     # Battle-tested agent architecture patterns & field learnings
└── LICENSE         # MIT
```

## 5-Minute Quickstart (Fresh Linux VM + Empty GCP Project)

### 1. Prerequisites
- Linux VM with `python3` (3.11+), `git`, `gcloud` CLI (authenticated), and an agent CLI (`agy` or `claude`).
- A **fresh, empty GCP project** with billing linked, Firestore (Native Mode), a GCS bucket, and these APIs enabled:
  ```bash
  gcloud services enable \
    run.googleapis.com cloudbuild.googleapis.com firestore.googleapis.com \
    storage.googleapis.com secretmanager.googleapis.com \
    artifactregistry.googleapis.com compute.googleapis.com \
    --project <YOUR_PROJECT_ID>
  ```

### 2. Clone & run the guided installer (`octo-setup init`)
```bash
git clone <repo-url> octo
cd octo
git config core.hooksPath .githooks
./core/octo-setup init
```
`octo-setup init` creates `~/.config/octo/<instance>.json` (and `config.json` symlink), links `core/octo-*` into `~/.local/bin/`, creates an isolated Python venv at `~/.local/share/octo/venv`, writes safe `agy` settings into `~/.local/share/octo/workspace`, and generates the systemd user units.

### 3. Grant minimal service-account roles & deploy the board
```bash
./board/grant-roles.sh <instance> --apply
./board/deploy.sh <instance>
```
`deploy.sh` automatically saves the generated Cloud Run URL (`https://<service>-<projectNumber>.<region>.run.app`) into your config and sets `CANONICAL_URL`. Add that exact URL to your Google OAuth Client's **Authorized JavaScript origins**.

### 4. Start the local daemons
```bash
systemctl --user daemon-reload
systemctl --user enable --now octo-chat-daemon.service octo-queue-worker.service
```

### 5. Verify & create your first Goal
```bash
octo-setup doctor          # 0-token readiness gate (use --fix to scaffold missing starter files)
python3 -m unittest tests/test_oss_clean.py
```
Customize Brain's tone, context, and hard boundaries anytime in `~/.local/share/octo/workspace/persona.md` (auto-created by `octo-setup init` / `octo-setup doctor --fix`, configured via `core.chat_persona_file`).

Open your board URL, log in with Google, and click **`🎯 + Neues Goal starten`** under **2. GOALS** (or run `octo-setup add-goal`).

## Updating an Existing Instance

Your instance config (`~/.config/octo/<instance>.json`), `persona.md`, `goals/`, and Firestore stay outside the repo and are never overwritten. To pull the latest Octo Core, refresh CLI symlinks, redeploy the Cloud Run board, and restart active daemons in one command:

```bash
octo-setup update
```

Use `--no-deploy` to update only local CLI/daemons without redeploying Cloud Run, or `--instance <name>` if you manage multiple configs.

## Design Principle: Measure Outcome in SLO Window (Anti-Exit-0-Lie)

Long-running agent loops fail silently when monitoring checks *whether a worker ran* (`exit 0`) instead of *whether real output moved*. Octo enforces this via [`ARCHITECTURE.md`](ARCHITECTURE.md):

1. **3-State SLO Outcomes:** Every goal sub-stream in `goals/*` reports strictly `GREEN` (real outcome delivered in the current cycle, or before the active SLO window opens), `NEEDS_OWNER` (1-click card open), or `RED` (outcome missing inside/past the SLO window + plain-text reason). Zero-output runs inside an active SLO window never report `GREEN`.
2. **Activation Lint (`octo-setup activate-goal`) & Onboarding DoR:** Refuses verifiers that only check `systemctl is-active` / `pgrep`, and requires 1 real end-to-end run on standard `queue/*` primitives before activation.

## Neutrality & Private Extensions

- **Pre-commit Guard (`.githooks/pre-commit`):** Runs `tests/test_oss_clean.py` on every commit.
- **Pre-push Guard (`.githooks/pre-push` & `core/octo-guard`):** Scans outgoing commits for e-mails, personal paths, project numbers, secrets, and `~/.config/octo/guard-strings.txt`.
- **Private Hooks:** Put all company-specific logic in your own private repo and point `core.private_hooks_module` in `~/.config/octo/<instance>.json` to it.

## License

Released under the [MIT License](LICENSE).
