# Octo Architecture Patterns & Field Learnings

> **Binding Constitution:** [`ARCHITECTURE.md`](ARCHITECTURE.md) is the single source of truth for Octo's 8 principles and 3 core primitives. Whenever a pattern below conflicts with `ARCHITECTURE.md`, `ARCHITECTURE.md` wins.

Battle-tested patterns extracted from real production agent loops. Every pattern here comes from a concrete failure mode or architectural insight in live operation and serves as a reusable blueprint for Octo users and future `core/` helpers.

---

## 1. Hybrid Matching (Fast Path + Agent-Resolver, Never Silently Drop)

- **Problem:** Deterministic string matching breaks on messy real-world inputs (abbreviated surnames like `"Jane Doe M."` vs. `"Jane Doe"`, diacritics, middle names, changed titles, or cross-channel handles). Running an LLM on every single event is slow and wasteful.
- **Anti-Pattern:** Permanently sealing unmatched events as `ignored` on the first deterministic miss — causing silent drops with zero visibility.
- **Octo Pattern:**
  1. **Fast Path (deterministic, $0):** Exact normalized match plus safe normalization (strip accents and trailing single-letter initials). Resolves ~80–90% immediately.
  2. **Agent-Resolver ("Looking & Thinking", only on miss):** Pre-filter to top 20–25 candidates and ask an LLM for strict JSON: `matched` (proceed + 1-line note), `unsure` (1-click confirmation card on **1. Actions**), or `not_a_match` (close with 1-sentence reason).
  3. **Fail-Open Retry on Error:** On timeout or unparseable JSON, **defer** (leave out of done-state) so the next poll retries. Never seal an error as `ignored`.
  4. **Single Source of Truth:** Avoid two separate matcher scripts with independent state files for the same inbound stream.
- **OSS Candidate:** Generic `core/octo-resolve` helper.

---

## 2. Monitor Results, Not Workers (Anti-Exit-0-Lie)

- **Problem:** Periodic jobs often exit `0` while producing zero real business output (empty queues, upstream API drift, silent skips).
- **Anti-Pattern:** Checking only `systemctl is-active`, `pgrep`, or process exit codes.
- **Octo Pattern:** Every goal sub-stream measures a real end-state outcome (DB rows, API state, sent count, artifact produced) inside its SLO window (`deadline_at` or `max_age_min`) and reports exactly **3 states**: `GREEN` (real outcome delivered, or before the active SLO window opens), `NEEDS_OWNER` (1-click card open), or `RED` (outcome missing inside/past the window + plain-text reason). Zero-output runs inside an active SLO window can never report `GREEN`.
- **OSS Status:** Enforced by [`ARCHITECTURE.md`](ARCHITECTURE.md) Principle 3, `core/octo-setup` (`activate-goal` lint), and `core/octo-queue-worker`.

---

## 3. 2-Stage Card Quality Gate (Protect Owner Attention)

- **Problem:** Autonomous workers easily flood the owner's board with broken placeholders, raw stack traces, vague actions, or error cards that mistakenly offer `Approve / Reject` buttons.
- **Anti-Pattern:** Letting every worker write raw documents directly to the user-facing action board.
- **Octo Pattern:** Route every card through `core/octo-post-card`:
  1. **Stage 1 (0 ms, deterministic hard check):** Rejects empty/placeholder text, missing impact, or error cards with misleading approval buttons.
  2. **Stage 2 (lightweight AI review):** Evaluates clarity and actionability through the solo-founder lens (`PASS | REWRITE | BLOCK`) and logs every verdict to `card_gate.log`.
- **OSS Status:** Implemented in `core/octo-post-card`.

---

## 4. Rule-Based Autonomy — Real Gates, Never Stage Theater

- **Problem:** Multi-stage counters (`Stage 1/2/3`, `5/5` streaks per job bucket) quickly turn into UI theater: approving 5 trivial notifications does not prove safety for a sensitive lead reply, and one-off items never recur.
- **Anti-Pattern:** Job-wide streak gamification, forced rule creation on one-off cards, truncated prompt files, or dual writers between browser UI and backend.
- **Octo Pattern:**
  - **4-step Policy Gate (`core/octo_kernel.py`):** (1) `NOT-AUS` (`stopps/*`) → `DENY`; (2) `external`/`destructive` or `no_auto_retry` → **ALWAYS 1-Click**; (3) `safe_auto` AND (`self_heal` or explicit owner-confirmed reversible rule in Firestore `rules/*`) → **AUTO from click #1**; (4) everything else → **1-Click**.
  - **Opt-in reusable rules:** Save rules only for recurring categories (never one-off names/incidents) in Firestore `rules/*` — never in local `learned_rules.json` files.
  - **Single counter owner:** Only the backend worker mutates state; the UI is strictly read-only.
- **OSS Status:** Core gate in `core/octo_kernel.py` & `core/octo-queue-worker`.

---

## 5. Single-Writer Ownership & Atomic Claiming

- **Problem:** When two background processes poll the same `status == "open"` collection (e.g., a chat daemon and a queue worker), both pick up the same item — the slower one overwrites a good answer with an error fallback.
- **Anti-Pattern:** Multiple pollers competing on the same collection without atomic state transition.
- **Octo Pattern:** Exactly **one** worker owns each collection/queue. On pickup, immediately transition `open -> in_progress` before starting work, and recover stale `in_progress` items on daemon restart.
- **OSS Status:** Enforced in `core/octo-chat-daemon` and `core/octo-queue-worker`.

---

## 6. Fail Loudly & Preserve Error Context (No Silent Swallowing)

- **Problem:** Swallowed HTTP error bodies (e.g., generic `rc=1` without the upstream 403/401 payload) and frontend helpers that return `null` on `401 Unauthorized` make broken auth or quota exhaustion look like `"All green / Inbox Zero"`.
- **Anti-Pattern:** Returning `ok: true` or empty-list UI states on auth/API failures, or hiding stderr/response bodies.
- **Octo Pattern:**
  - Always surface the upstream error body (truncated safely, zero secrets) on non-2xx responses.
  - Count every worker failure in the cycle error counter (`errors += 1`) — never report `errors=0` after a failed step.
  - In the web UI, treat `401` / network errors as explicit auth/connection banners, never as "0 open items".
- **OSS Candidate:** Shared error-reporting convention across all `core/octo-*` scripts and `board/static/board.html`.

---

## 7. Bounded Polling & Local TTL Caching (Quota & Cost Guard)

- **Problem:** Polling external APIs (Gmail, CRM) or streaming full Firestore collections every 2 minutes quickly triggers API quota spikes (`HTTP 403 Total Query Cost`) and millions of unnecessary DB reads per day.
- **Anti-Pattern:** Full-collection scans or unthrottled API list calls on every fast timer tick.
- **Octo Pattern:**
  - Schedule recurring external API polls and retries via `run_at` on Firestore `queue/*` docs (never via hidden local `.last` stamp or cooldown JSON files).
  - Cache slowly changing read-only reference data in-memory with a short TTL inside the worker daemon (never as durable operational state).
  - Prefer targeted indexed queries (e.g., priority-tiered `where status==queued && priority==p && run_at<=now`) over repeated full-collection reads.
- **OSS Status:** Enforced by [`ARCHITECTURE.md`](ARCHITECTURE.md) Principle 1 & Primitive 1.

---

## 8. Dual-Model Read-Only Review Before "Done"

- **Problem:** A single agent reviewing its own architecture migration or multi-file refactor has blind spots and confirmation bias.
- **Anti-Pattern:** Marking major system changes "green" based solely on the author agent's self-check.
- **Octo Pattern:** Before closing major system, architecture, or migration work, run **two independent read-only reviews in parallel** using different model families, then fix all P0/P1 findings before declaring done.
- **OSS Candidate:** Optional `octo-review` workflow helper.

---

## 9. Clean Core ↔ Private Separation with Fail-Closed Neutrality Guards

- **Problem:** Real-world fixes naturally pull company names, customer data, project IDs, or private paths into shared tooling — making open-sourcing risky or impossible later.
- **Anti-Pattern:** Mixing business logic into core scripts and relying on manual discipline before pushing.
- **Octo Pattern:**
  - Keep all business-specific hooks in a private repo referenced via `core.private_hooks_module` in `~/.config/octo/<instance>.json`.
  - Enforce neutrality automatically via `.githooks/pre-commit` (`tests/test_oss_clean.py`) and `.githooks/pre-push` (`core/octo-guard`, fail-closed against `~/.config/octo/guard-strings.txt` and `guard-remote.txt`).
- **OSS Status:** Implemented in `core/octo-guard`, `tests/test_oss_clean.py`, and `.githooks/`.

---

## 10. Least-Privilege Worker Sandboxes & Verified Emergency Stops

- **Problem:** Over-permissive background agent settings (`command(*)`) create blast radius, while overly restrictive ones silently block read-only tools (`read_file` auto-denied). Separately, emergency kill-switches fail silently if UI and worker disagree on the document schema or if the UI alerts `"✓ stopped"` without checking `res.ok`.
- **Anti-Pattern:** Copy-pasted shell permissions and unverified kill-switch buttons.
- **Octo Pattern:**
  - Separate read-only/queue agent permissions cleanly from interactive admin permissions, and test that required read tools actually work.
  - Define one shared schema for kill-switches (`stopps/*`), verify `res.ok` in the UI, and test the stop-check end-to-end.
- **OSS Status:** Core guardrails in `core/octo-setup` and `board/`.

---

## 11. Resilient Real-Time Streaming (Bidirectional Watchdog, Graceful Flush & Zero Silent Swallowing)

- **Problem:** Browser `MediaRecorder` + WebSocket STT pipelines fail silently in multiple ways: blind `KeepAlive` timers mask dead microphones/OS audio stalls; upstream servers can freeze while sockets stay `OPEN`; double-clicks during async `getUserMedia()` leak live mic tracks; abrupt `stop()` drops the final 250 ms audio chunk and the server's `CloseStream` final flush; and naive reconnect counters loop infinitely on chronic stalls.
- **Anti-Pattern:** Copy-pasted WebSocket handlers per page, blind 5 s `KeepAlive`, overwriting `onerror` with `"Done"`, or silent cross-region data-residency downgrades.
- **Octo Pattern:**
  - **Single Shared Engine (`board/static/stt.js`):** All pages (`board.html`, `meeting.html`, `page.html`) use one `OctoSTT` session controller.
  - **Bidirectional Watchdog:** Monitor BOTH local `MediaRecorder` chunk freshness (`lastAudioAt`) AND upstream server heartbeats (`lastDgMsgAt`), sending `KeepAlive` only when paused or healthy.
  - **Graceful Stop & Container-Safe Reconnect:** Flush the final `MediaRecorder` chunk on `rec.stop()` and keep `onmessage` alive briefly for `CloseStream` finals; on reconnect, always instantiate a brand-new `MediaRecorder` (fresh EBML header) within a sliding-window drop budget.
  - **Region Integrity & Privacy-Safe Diagnostics:** Mint tokens and open streams on the same regional host (`api.eu.deepgram.com` for `europe-*`), never silently downgrade data residency, and log technical-only drop metadata via `POST /api/stt-diag` (zero speech text).
- **OSS Status:** Implemented in `board/static/stt.js`, `board/app.py`, `board/static/board.html`, `board/static/meeting.html`, and `board/page.html`.

---

## 12. Closed-Loop Goal Design (Queue Job → Verify Outcome in SLO Window → Visible Recovery Job → Escalate)

- **Problem:** Multi-agent org charts, hidden side-scripts (`heal.py`), and fire-and-forget cron jobs produce silent false-greens: a worker crashes or returns stale cached data, a verifier reports `exit 0` despite zero output, and the owner loses trust. Conversely, unbounded self-fix loops burn tokens or credits forever without escalating.
- **Anti-Pattern:** Relying on process exit codes alone, custom `heal.py` side-controllers with hidden cooldowns, `rc=4` "running somewhere" signals, local stamp/lock JSONs, or shipping new goal loops directly to production without an end-to-end run.
- **Octo Pattern:** Every Goal runs on the single Firestore `queue/*` + 2-lane (`fast`/`slow`) dumb processor daemon defined in [`ARCHITECTURE.md`](ARCHITECTURE.md):
  1. **Produce (Queue Job with `run_at`, `priority`, `resource`, `lease_until`):** Runs strictly through the 4-step Policy Gate and atomic `resource` lock. Long background work (> 15 min) self-continues in 10–15 min chunks (`prio=2`) so urgent work is never starved.
  2. **Deterministic Outcome Verification in SLO Window:** Measures the **real end-state outcome** (DB rows, API state, sent count, artifact) and reports exactly `GREEN`, `NEEDS_OWNER`, or `RED`. A missed `deadline_at` stays `RED` until delivered or owner-acked.
  3. **Optional Semantic Judge (Read-Only):** Only runs *after* deterministic checks pass, for subjective/visual quality (e.g., layout, copy). Runs read-only (`--sandbox`, minimal env, zero file edits) and can never override a failed deterministic check.
  4. **Visible Recovery Job (Never Hidden `heal.py` Magic):** On `RED`, a simple 1:1 recovery rule declared in goal config / job `ctx` enqueues a normal, visible queue job respecting retry class:
     - `safe_auto`: max 2 retries per job (`attempt < 2` + `run_at` backoff).
     - `no_auto_retry` + `in_flight` pre-commit marker (credit spend, login-lockout risk, external sends): **0 auto-retries → immediate `NEEDS_OWNER`**.
  5. **Hybrid Read-Only Brain Oversight:** Brain monitors real outcomes (1× daily post-batch + event-triggered on hard `RED` / `prio=0`, rate-limited via `queue/brain-*` docs) and produces **1 clear decision card** without silently mutating code or queue state.
  6. **Strict Onboarding & Sandbox-Before-Live:** Every new goal passes the 5-point Definition of Ready in `ARCHITECTURE.md` (including 1 real end-to-end run on standard queue primitives) and every core state-machine change is verified in an isolated sandbox before going live.
  7. **Irreversible Ratchet (Review Finding → Permanent Deterministic Test):** Whenever a blind review uncovers a real P0/P1 bug, immediately codify it as a permanent deterministic unit/gate test so the defect can never regress.
- **OSS Status:** Binding rules in [`ARCHITECTURE.md`](ARCHITECTURE.md); permanent regression suites in `tests/`.

---

## 13. Read First, Judge with Rules & Goals as Context (3-Tier Judgment)

- **Problem:** Blind per-sender auto-archive rules (`WHEN: Absender: noreply@example.com -> THEN: Archive`) silently swallow legally or financially critical emails (cancellation confirmations, contract notices, tax assessments, PDF attachments) because shared provider addresses send both mundane status pings and critical documents.
- **Anti-Pattern:** Executing `learned_rules` as a deterministic pre-read filter on shallow metadata (`from` + `subject` + snippet) or offering 1-click *"Archive & remember sender"* buttons that accumulate brittle sender blocklists.
- **Octo Pattern:**
  1. **Read First (Full Input + Context):** Always fetch full message body, sanitized attachment metadata (`filename`, `mimeType`, `size`), and truncation flags before deciding — and pass active `goals/*`, Tier-0 memory index, and `learned_rules` as **judgment context** (loaded only when pending items exist to keep empty polls at 0 extra DB reads).
  2. **3-Tier Judgment Model:**
     - **Tier 1 — Handle Autonomously:** Full content read, 100% certain safe/reversible/internal routine covered by rules & context → execute with mandatory `reason` and log to the rolling audit trail (`recent_archived`).
     - **Tier 2 — Prepare & 1-Click Card:** Uncertain, goal-relevant, human/lead message, unread PDF without clear routine-receipt context, or new recurring category to train Earned Autonomy → post a concrete recommendation card (respecting `save_rule: false` opt-in).
     - **Tier 3 — Escalate Actively:** Contracts, cancellations, deadlines, legal/tax/collection notices, security/payment incidents → post a high-priority card (`priority: 0`, `save_rule: false`, kept in `INBOX`).
  3. **Hard Guardrails (Code Beats Drift):** Reject blind sender-only rules centrally in `octo_kernel.is_blind_sender_rule()` / `core/octo-card-actions`, audit legacy rules in `core/octo-verify`, and keep a narrow bilingual (DE/EN) emergency airbag + blind-PDF check in `core/octo-mail-triage` that downgrades blocked `archive` decisions into complete, gate-safe fallback cards.
- **OSS Status:** Enforced in `core/octo_kernel.py`, `core/octo-mail-triage`, `core/octo-card-actions`, `board/static/board-core.js`, and `core/octo-verify`.
