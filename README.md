# Octo — Personal AI Control Board (Open-Source Core)

**Octo** is a lightweight, harness-agnostic control board for solo founders and small teams running autonomous AI agents on a Linux VM. Instead of letting agents run blindly or juggling chat tabs, Octo gives you:

- **1-Click Action Board (`board/`):** Mobile-friendly web UI (`board/static/v2.html`, Cloud Run + Firestore + Google OAuth) with **1. Actions**, **2. Business**, **3. Live Brain Chat**, and **4. Radar**.
- **Earned Autonomy (2-Class Model):** Harmless, reversible routines earn Autopilot after **5/5** clean approvals; new situations & external sends/payments always stay **1-Click** (and never unfairly reset your routine streak).
- **2-Stage Card Quality Gate (`core/octo-post-card`):** Every new board card passes a deterministic hard-check + fast AI self-review (`PASS / REWRITE / BLOCK`) before it reaches the owner's screen.
- **Universal Goal Loops (`core/octo-goal-check`):** Declarative `until_done` loops that check real state (inbox, ops health, content buffer, deadlines) and only alert when action is needed.
- **Clean Core ↔ Private Separation:** Zero company-specific logic in this repo. All personal/business rules, custom connectors, and instance settings live outside the repo in `~/.config/octo/<instance>.json` and an optional `private_hooks_module`.

## Repository Layout

```text
octo/
├── board/      # Cloud Run + Firestore web board (app.py, static/v2.html, deploy.sh, Dockerfile)
├── core/       # v3 agent engine (octo-chat-daemon, octo-queue-worker, octo-post-card, octo-goal-check, octo-schedule-view, tafel, octo-guard)
├── config/     # Neutral instance config template (octo.example.json)
├── tests/      # OSS cleanliness & leak tests (test_oss_clean.py)
├── .githooks/  # Pre-commit & pre-push neutrality guards
└── LICENSE     # MIT
```

## 5-Minute Quickstart (Fresh VM)

1. **Clone & enable the OSS leak guard:**
   ```bash
   git clone <repo-url> octo
   cd octo
   git config core.hooksPath .githooks
   ```
2. **Create your private instance config (outside the repo):**
   ```bash
   mkdir -p ~/.config/octo
   cp config/octo.example.json ~/.config/octo/my-instance.json
   # Edit ~/.config/octo/my-instance.json with your GCP project, allowed_emails, org_name, and optional private_hooks_module
   ```
3. **Install the core scripts:**
   ```bash
   mkdir -p ~/.local/bin
   ln -sfn "$PWD/core"/octo-* ~/.local/bin/
   ln -sfn "$PWD/core/tafel" ~/.local/bin/tafel
   ```
4. **Deploy the board to Cloud Run:**
   ```bash
   ./board/deploy.sh my-instance
   ```
5. **Run the built-in OSS cleanliness check:**
   ```bash
   python3 -m unittest tests/test_oss_clean.py
   ```

## Neutrality & Private Extensions

- **Pre-commit Guard (`.githooks/pre-commit`):** Runs `tests/test_oss_clean.py` on every commit.
- **Pre-push Guard (`.githooks/pre-push` & `core/octo-guard`):** Scans outgoing commits for e-mails, home paths, project numbers, secrets, and your local blocklist (`~/.config/octo/guard-strings.txt`).
- **Private Hooks:** Put all company-specific logic (CRM sync, custom alerts, product health checks) in your own private repo/module and point `core.private_hooks_module` in `~/.config/octo/<instance>.json` to it.

## License

Released under the [MIT License](LICENSE).
