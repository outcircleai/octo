# Octo Slim — Zero-Cloud Personal AI Control Board (v4-slim)

**Octo Slim** is a zero-cloud, zero-dependency personal AI control board for running autonomous agents cleanly on a Linux VM.

- **Zero Cloud / Zero `pip` / Zero Docker:** Runs 100 % locally on your Linux machine using Python 3 stdlib only (`sqlite3` WAL database + built-in WSGI server). No GCP project, no credit card, no OAuth web-client setup required.
- **Single Local SQLite WAL Store (`~/.local/share/octo/octo.db`):** Atomic `BEGIN IMMEDIATE` transactions across 9 logical collections (`queue`, `cards`, `goals`, `chat`, `rules`, `memory`, `activity`, `system`, `stopps`).
- **1-Click Action Board (`board/app.py`):** Mobile-friendly web UI with **1. Actions**, **2. Brain Chat**, **3. Goals**, **4. Rules & Systems**, and a global fail-closed **Pause / `NOT-AUS`** switch.
- **4-Step Policy Gate & Post-LLM Safety Airbag (`core/octo_policy.py`):** External/destructive actions and `no_auto_retry` jobs always require 1-click approval; safe actions run `AUTO` only via an explicit owner-confirmed rule with matching `action_type`.
- **Mechanical Architecture & Quality Guards (`core/octo_guard.py`):** Stdlib-only AST firewall, acyclic layers (`L0`→`L3` + isolated `L4` UI), `<= 650 LOC/file`, `<= 26 core/board code files`, `<= 10,000 total LOC`, `<= 80 LOC` & `CC <= 30` per function, `0` code-golf semicolons.

## 60-Second Greenfield Quickstart (Fresh Linux VM)

### Prerequisites
- Linux machine with **Python 3.11+** and `git`
- An installed & logged-in local agent CLI (e.g., `agy` or `claude`).
  *Tip:* If you ask your agent CLI interactively to run this setup for you, launch it with `--mode auto` to avoid per-command prompts.

### 1. Clone & initialize (1 command)
```bash
git clone <repo-url> octo-slim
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
- **Directly on the VM:** Open **`http://127.0.0.1:8787`** in your browser and log in with your owner password.
- **From a remote laptop (without Tailscale):** Forward port `8787` over SSH, then open `http://127.0.0.1:8787` locally:
  ```bash
  ssh -L 8787:127.0.0.1:8787 <user>@<vm-host>
  ```
- **First chat:** Open **Brain Chat** and tell Brain what you want to monitor or automate — it uses `config/brain_persona.md` to check your VM live, ask only for missing details (repo/URL/access/criterion), and create your first goal via `core/octo_setup.py add-goal`.

### Optional: Mobile Access & Optional Connectors
- **Mobile Access (Zero Cloud Setup):** Install [Tailscale](https://tailscale.com/) on your VM and phone, then expose your local board privately over HTTPS to your tailnet only:
  ```bash
  tailscale serve --bg http://127.0.0.1:8787
  ```
- **Optional Remote MCP Servers & Voice Dictation:** Connect external services (such as Google Workspace MCP for Gmail/Drive/Calendar, a 24/7 browser MCP connector, or any Streamable HTTP MCP server) directly via **Brain Chat (`+ Onboarding`)** or `python3 core/octo_setup.py mcp-add` / `mcp-login` / `mcp-test` (`0600` tokens stored in `~/.config/octo/secrets/mcp_<slug>.json`). Voice input uses the browser Web Speech API by default (see `config/octo.example.json` and `python3 core/octo_setup.py doctor`).
- **Custom Brain Persona / Agent Permissions:** Override `chat.persona_file` or `chat.settings_path` in `~/.config/octo/config.json` (defaults: `config/brain_persona.md` and `config/agy_agent_settings.json`).

## Architecture & Verification
- Constitution: [`ARCHITECTURE.md`](ARCHITECTURE.md)
- Guard & unit test suite: `python3 core/octo_verify.py`
- Emergency Pause (`NOT-AUS`) from CLI:
  ```bash
  python3 core/octo_setup.py stop all
  python3 core/octo_setup.py resume all
  ```

## License
Released under the [MIT License](LICENSE).
