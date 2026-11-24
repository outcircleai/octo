# Octo Chrome Bridge (`modules/chrome-bridge/`)

Secure, **activeTab-only** Manifest V3 Chrome extension that connects **one user-approved browser tab** on your own laptop to your Octo Board — solving Google Sign-In, Cloudflare Turnstile, 2FA, and Passkey portals cleanly without storing passwords or cookies on a cloud VM.

## Security Guarantees
- **`activeTab` only** (no `<all_urls>`, no background access to banking/mail tabs).
- **Domain-Lock:** Refuses commands if the tab navigates off the approved hostname.
- **Password Field Protection:** Never reads or fills `<input type="password">` fields.
- **Human Confirmation Gate:** Prompts locally in the tab before clicking critical buttons (`Save`, `Create`, `Delete`, `Pay`, `Send`, `Admin`).
- **15-Minute Hard Auto-Stop:** Visible red banner (`🔴 Octo aktiv · [Stopp]`) in the tab at all times.

## 1-Minute Install (from Octo OSS)
1. Download `octo-chrome-bridge.zip` from **`4. RADAR`** (or use `modules/chrome-bridge/extension/` directly from this repo).
2. Open `chrome://extensions` in Chrome → enable **Developer mode** → click **Load unpacked** → select the unzipped folder.
3. In your Octo Board (`4. RADAR`), click **`🔗 Pairing-Code erzeugen`**, open your target website tab, click the **Octo Chrome Bridge** icon, paste your Board URL + Pairing-Code, and click **`🔗 Tab freigeben`**.
