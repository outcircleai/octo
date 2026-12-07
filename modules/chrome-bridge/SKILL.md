# Octo 24/7 VM Chrome Bridge — Agent Skill

You have live access to the persistent 24/7 Chromium instance on this VM via the local bridge (`127.0.0.1:8792`).
Always prefer official APIs first; use VM Chrome for authenticated web portals without an API.

## Commands
- Check status / list open tabs:
  `octo-chrome-ctl status` / `octo-chrome-ctl tabs`
- Open an allowlisted HTTPS page:
  `octo-chrome-ctl open https://example.com`
- Inspect DOM (returns `o1`, `o2`, ... element IDs + page text):
  `octo-chrome-ctl snapshot [--tab <id>]`
- Interact with elements:
  - `octo-chrome-ctl click <o_id> [--tab <id>]`
  - `octo-chrome-ctl fill <o_id> "<text>" [--tab <id>]`
  - `octo-chrome-ctl native-fill <o_id> "<text>" [--tab <id>]` (real CDP typing for contenteditable/React editors)
  - `octo-chrome-ctl upload-file <path> [css_selector] [--tab <id>]` (CDP file-input upload; VM Chrome only, sensitive paths hard-blocked)
  - `octo-chrome-ctl press Enter [<o_id>] [--tab <id>]`
  - `octo-chrome-ctl native-click <o_id> [--tab <id>]` (real CDP mouse click when synthetic JS click is ignored)
  - `octo-chrome-ctl native-click-text "<button text>" [--tab <id>]`
  - `octo-chrome-ctl scroll 500 [--tab <id>]`
  - Append `--vm-only` to any command to fail closed instead of falling back to laptop Chrome.
- Fast multi-step navigation (uses lightweight nav model):
  `octo-chrome-run "<goal>" [--url https://...] [--tab <id>] [--max-steps 8]`

## Allowlist & Hard Boundaries
- Live domain allowlist: `~/.config/octo/vm-chrome-allowlist.json` (only HTTPS domains on this list can be accessed).
- Password fields and destructive/payment clicks (`delete`, `pay`, `purchase`, `transfer`, `löschen`, `bezahlen`) are hard-blocked by the extension.
- Never submit external messages, posts, or payments without explicit owner approval.
