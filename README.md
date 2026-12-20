# Octo Slim — Zero-Cloud Personal AI Control Board (v4-slim)

**Octo Slim** is a zero-cloud, zero-dependency, vendor-neutral personal AI control board for running autonomous agents cleanly on a Linux VM — with strict human-in-the-loop safety and deterministic anti-hallucination verification.

- **Zero Cloud / Zero `pip` / Zero Docker:** Runs 100% locally on Linux using Python 3 stdlib only (`sqlite3` WAL database + built-in WSGI server + vanilla JS/CSS). No cloud account, no credit card, no container stack required.
- **Single Local SQLite WAL Store (`~/.local/share/octo/octo.db`):** Atomic `BEGIN IMMEDIATE` transactions across 9 logical collections (`queue`, `cards`, `goals`, `chat`, `rules`, `memory`, `activity`, `system`, `stopps`). Secrets and OAuth tokens stay strictly outside `octo.db` (`0600` files in `~/.config/octo/secrets/`).
- **1-Click Action Board (`board/app.py`):** Mobile-friendly Swiss-minimal web UI with **1. Actions** (inline editing, Range-streamed media preview, `run_after` scheduling + resource pacing), **2. Calendar** (14-day timeline for goals & scheduled cards), **3. Goals**, **4. System** (unified monitoring catalog, auto rules, skills health, 1-click self-update), **Brain Chat** (multi-thread, live subagent/task status, image paste, voice dictation, `<ACTION_PATCH>`), an interactive Architecture Manifesto at **`/manifest`**, and a global fail-closed **Pause / `E-STOP`** switch.
- **Closed 2-Action MCP-First Schema (`core/octo_policy.py` & `core/octo_mcp.py`):** Only typed `mcp.call` (Streamable HTTP MCP with OAuth PKCE, Form Elicitation `ALLOW_ONCE`, no-redirect guard) and `rule.upsert`. External/destructive actions always require 1-click approval; safe Class 2 actions run `AUTO` only via an explicit owner-confirmed rule + deterministic Post-LLM Safety Airbag (and never auto-retry on `in_flight` failures).
- **Anti-Hallucination Runtime Gates & Skills Catalog (`apps/skills/`):** `gaterun.py` + `probe.py` enforce *No Proof = No GREEN* — goals cannot self-certify green; independent deterministic verifiers + `known_bad` counter-tests + SHA-256 drift checks verify every run.
- **Mechanical Architecture & Quality Guards (`core/octo_guard.py`):** Stdlib-only AST firewall, acyclic layers (`L0`→`L3` + isolated `L4` UI), `<= 1,000 LOC/file` hard cap (with advisory soft targets at `26` files / `10,000` LOC across `core/`+`board/`), `<= 80 LOC` & `CC <= 30` per function, `0` code-golf semicolons, secret/neutrality scans, and a dedicated `--profile workspace` guard for your private `~/octo-workspace/`.

## Clean OSS vs. Private Workspace Boundary

Octo Slim separates the public open-source OS cleanly from your private automations and credentials:

| Location | Scope | Contents |
|---|---|---|
| `octo-slim/` *(this repo)* | **Public OSS Core** | Generic core daemons, WSGI board, policy gate, MCP client, guards, unit tests (`100%` vendor-neutral) |
| `~/octo-workspace/` | **Private (local VM)** | Your own `goals/`, `skills/`, domain SQLite DBs (`data/*.db`), and run artifacts (`runs/`) |
| `~/.config/octo/` (`0700`) | **Private (local VM)** | `config.json`, `secrets/mcp_<slug>.json`, OAuth client JSONs (`0600`), optional custom Brain persona |
| `~/.local/share/octo/octo.db` (`0600`) | **Private (local VM)** | Operational SQLite WAL state (cards, queue, goals, chat, rules, activity, stops) |

## 60-Second Greenfield Quickstart (Fresh Linux VM)

### Prerequisites
- Linux machine with **Python 3.11+** and `git`
- An installed & logged-in local agent CLI (e.g., `agy` or `claude`).
  *Tip:* If you ask your agent CLI interactively to run this setup for you, launch it with `--mode auto` to avoid per-command prompts.

### 1. Clone & initialize (1 command)
```bash
git clone https://github.com/outcircleai/octo.git octo-slim
cd octo-slim
python3 core/octo_setup.py init
```
`init` creates `~/.config/octo/config.json` (`0600`), initializes `~/.local/share/octo/octo.db` (`0600`), auto-detects `agy`/`claude`, and prints your generated one-time **`initial_password`** (or pass `--password "your-passphrase"`).

Change your password anytime:
```bash
python3 core/octo_setup.py set-password --password "your-new-passphrase"
```

### 2. Verify readiness
```bash
python3 core/octo_setup.py doctor
python3 core/octo_verify.py
```

### 3. Install & start the 3 local daemons (`systemd --user`)
```bash
python3 core/octo_setup.py systemd --install
systemctl --user daemon-reload
systemctl --user enable --now octo-board.service octo-worker.service octo-chat.service
systemctl --user status octo-board octo-worker octo-chat
```
Keep background daemons running 24/7 after logout and across reboots:
```bash
sudo loginctl enable-linger "$USER"
```
Live logs for troubleshooting: `journalctl --user -u octo-chat -f` (or `octo-worker`, `octo-board`).

### 4. Open your board & onboard your first goal
- **Directly on the VM:** Open **`http://127.0.0.1:8787`** in your browser and log in with your owner password. Explore the interactive architecture diagram & live Closed-Loop simulation at **`http://127.0.0.1:8787/manifest`**.
- **From a remote laptop (without Tailscale):** Forward port `8787` over SSH, then open `http://127.0.0.1:8787` locally:
  ```bash
  ssh -L 8787:127.0.0.1:8787 <user>@<vm-host>
  ```
- **First chat:** Open **Brain Chat** and tell Brain what you want to monitor or automate — it uses `config/brain_persona.md` to check your VM live (`check-goal`), list exact A/B/C approvals needed, and create your first goal via `core/octo_setup.py add-goal`.

### Optional: Mobile Access & Connectors
- **Mobile Access (Zero Cloud Setup):** Install [Tailscale](https://tailscale.com/) on your VM and phone, then expose your local board privately over HTTPS to your tailnet only:
  ```bash
  tailscale serve --bg http://127.0.0.1:8787
  ```
- **Optional Remote MCP Servers & Voice Dictation:** Connect external services (such as Google Workspace MCP for Gmail/Drive/Calendar, `chrome-devtools-mcp`, or any Streamable HTTP MCP server) directly via **Brain Chat (`+ Onboarding`)** or `python3 core/octo_setup.py mcp-add` / `mcp-login` / `mcp-test` (`0600` tokens stored in `~/.config/octo/secrets/mcp_<slug>.json`). Voice input uses the browser Web Speech API by default (see `config/octo.example.json` and `python3 core/octo_setup.py doctor`).
- **Workspace & Skills Verification:** Guard your private `~/octo-workspace/` with:
  ```bash
  python3 core/octo_guard.py --profile workspace ~/octo-workspace
  python3 apps/skills/probe.py --workspace ~/octo-workspace probe --publish
  ```
- **Custom Brain Persona / Agent Permissions:** Override `chat.persona_file` or `chat.settings_path` in `~/.config/octo/config.json` (defaults: `config/brain_persona.md` and `config/agy_agent_settings.json`).

## Architecture & Verification
- Constitution: [`ARCHITECTURE.md`](ARCHITECTURE.md)
- Guard & unit test suite: `python3 core/octo_verify.py`
- Emergency Pause (`E-STOP`) from CLI:
  ```bash
  python3 core/octo_setup.py stop all
  python3 core/octo_setup.py resume all
  ```

## License
Released under the [MIT License](LICENSE).
