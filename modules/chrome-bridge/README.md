# Octo Chrome Bridge (`modules/chrome-bridge/`)

Octo supports **two clean, minimal browser modes** (always API-First; use browser automation only for authenticated portals without an official API):

---

## Mode 1: 24/7 VM Chrome Manager (`vm-extension/` · Recommended for Autonomous Runs)

Runs a persistent Chromium instance on your Linux VM paired with a localhost-only bridge (`127.0.0.1:8792`, ~20 ms latency, multi-tab).

### Quick Setup
```bash
octo-setup setup-vm-chrome
```
This installs and enables:
- `octo-vm-chrome-bridge.service` (syncs the unpacked extension to `~/.local/share/octo/vm-extension/` with a `0600` `vm_config.json` outside the git checkout)
- `octo-vm-chrome.service` (persistent Chromium loading `~/.local/share/octo/vm-extension/`)
- `~/.config/octo/vm-chrome-allowlist.json` (live domain allowlist; also merges portal hosts from `~/.config/octo/connectors.json`)

### CLI Usage (also loaded automatically via `modules/chrome-bridge/SKILL.md`)
- `octo-chrome-ctl status` / `octo-chrome-ctl tabs`
- `octo-chrome-ctl open https://example.com`
- `octo-chrome-ctl snapshot [--tab <id>]`
- `octo-chrome-ctl click <o_id> | fill <o_id> "<text>" | native-fill <o_id> "<text>" | upload-file <path> [selector] | press Enter [<o_id>] | native-click <o_id> | native-click-text "<label>"` (pass `--vm-only` to fail closed without laptop fallback)
- `octo-chrome-run "<goal>" [--url https://...] [--tab <id>]` (runs with fail-closed `stopps/*` check & strict no-tools planner)

### Hard Security Guarantees
- **Localhost-only bridge** (`127.0.0.1:8792`) authenticated via constant-time token check (`~/.config/octo/vm-chrome.token`, `0600`).
- **HTTPS Domain Allowlist** (reloaded live on every `/poll`).
- **Unicode Hard-Boundary Guard** blocks destructive/payment/external-send clicks & `Enter` submits (including umlaut words like `überweisen`, `löschen`, `senden`, `abschicken`, `bestellen`, `veröffentlichen`, `kündigen`) and password inputs across light & Shadow DOMs.

---

## Mode 2: Laptop `activeTab` Extension (`extension/` · For Spontaneous 2FA / Passkey Tabs)

Secure, **activeTab-only** Manifest V3 Chrome extension that connects **one user-approved browser tab** on your own laptop to your Octo Board — solving Google Sign-In, Cloudflare Turnstile, 2FA, and Passkey portals cleanly without storing passwords or cookies on a cloud VM.

### Security Guarantees
- **`activeTab` only** (no `<all_urls>`, no background access to banking/mail tabs).
- **Domain-Lock:** Refuses commands if the tab navigates off the approved hostname.
- **Password Field Protection:** Never reads or fills `<input type="password">` fields.
- **Human Confirmation Gate:** Prompts locally in the tab before clicking critical buttons (`Save`, `Create`, `Delete`, `Pay`, `Send`, `Admin`).
- **15-Minute Hard Auto-Stop:** Visible red banner (`🔴 Octo aktiv · [Stopp]`) in the tab at all times.

### 1-Minute Install
1. Download `octo-chrome-bridge.zip` from **`4. RADAR`** (or use `modules/chrome-bridge/extension/` directly from this repo).
2. Open `chrome://extensions` in Chrome → enable **Developer mode** → click **Load unpacked** → select the unzipped folder.
3. In your Octo Board (`4. RADAR`), click **`🔗 Pairing-Code erzeugen`**, open your target website tab, click the **Octo Chrome Bridge** icon, paste your Board URL + Pairing-Code, and click **`🔗 Tab freigeben`**.
