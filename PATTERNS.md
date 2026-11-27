# Octo Architecture Patterns & Field Learnings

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
- **Octo Pattern:** Every goal verifier (`check.py`) must read a real end-state outcome (DB rows, API state, sent count, file count) and pair it with `max_stagnant_hours` in `core/octo-queue-worker` to escalate a **🟡 Silent-Stall** card when outcomes stop moving.
- **OSS Status:** Implemented in `core/octo-setup` (`activate-goal` lint) and `core/octo-queue-worker`.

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
  - **4-step Policy Gate (`core/octo_kernel.py`):** `Emergency Stop` → `external`/`destructive` always 1-Click → `self_heal` or explicit owner-confirmed reversible rule **AUTO from click #1** → everything else 1-Click.
  - **Opt-in reusable rules:** Save rules only for recurring categories (never one-off names/incidents) and inject the full `learned_rules.md` without truncation.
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
  - Gate external API polls with a local timestamp throttle (e.g., max once per 10 minutes).
  - Cache slowly changing reference collections locally with a short TTL (e.g., 15 minutes).
  - Prefer targeted queries and shared caches over repeated full-collection reads.
- **OSS Candidate:** Lightweight `cache_ttl` / `poll_throttle` helpers in `core/octo_kernel.py`.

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

## 12. Closed-Loop Goal Design (Produce → Verify + Proof → Bounded Self-Fix → Escalate)

![Octo OSS Closed-Loop Goal Architecture](docs/closed-loop-goal-architecture.png)

- **Problem:** Multi-agent org charts and fire-and-forget cron jobs produce silent false-greens: a worker crashes or returns stale cached data, the verifier reads yesterday's artifact and reports green, and the owner loses trust. Conversely, unbounded self-fix loops burn tokens forever without escalating.
- **Anti-Pattern:** Relying on process exit codes alone, letting an LLM judge replace hard deterministic checks, placing quality gates only on escalation cards (blind to autonomous `done`/`idle_green` paths), or shipping new goal loops directly to production without sandbox testing.
- **Octo Pattern:** Every Goal is designed as a single closed loop driven by `core/octo-queue-worker`:
  1. **Produce (`work.py`):** Runs the goal's work step strictly through `octo_kernel.execute_effect` (idempotency ledger, emergency-stop gate, process-group `SIGTERM`→`SIGKILL` timeout cleanup). Never runs during a pending owner-approval card (`rc=2`).
  2. **Deterministic Verify + Fresh Proof (`check.py`):** Inspects the **real end-state outcome** (DB rows, CAD/calculation tolerances, unit tests, API state) with a stable `outcome_sig` and freshness proof — **never** trusts `exit 0` alone.
  3. **Optional Semantic Judge (LLM-as-a-Judge, read-only):** Only runs *after* deterministic checks pass, for subjective/visual quality (e.g., layout, copy, CAD visual inspection). Must run read-only (`--sandbox`, minimal env, zero file edits) and can trigger a bounded self-fix round, never override a failed deterministic check.
  4. **Bounded Self-Fix (`heal.py` / Retry Cap):** On failure (`rc=1`), attempts bounded internal repair (max `2–3` iterations, never external/destructive) and immediately re-verifies.
  5. **Honest Completion or Immediate Escalation:**
     - **Green (`idle_green` / `done`):** Only allowed when `work_errs == 0`, verifier is clean, and outcome is not stagnant (`max_stagnant_hours`).
     - **Escalation (`waiting_for_owner`):** Triggered immediately when `work.py` hits `max_retries` or `heal.py` fails. Stale check-only ticks and `rc=4` (`ASYNC`) runs can **never** wipe work errors or auto-resolve an open escalation. If `octo-post-card` blocks an `rc=2` card, a minimal alarm fallback ensures the owner is never left blind.
  6. **Sandbox-Before-Live Rule:** Every new or modified closed-loop state machine (`work.py`, `check.py`, `heal.py`, `octo-queue-worker`) is verified in an isolated sandbox (mocked DB/mail/emergency-stop, zero production side effects) across failure, escalation, auto-resolve, and emergency-stop paths until 100 % green before going live.
  7. **Irreversible Ratchet (Judge-Finding → Permanent Deterministic Assertion):** Whenever a blind review or LLM-as-a-Judge uncovers a real P0/P1 bug, never rely on fixing it once in prose — immediately codify it as a permanent deterministic unit/gate test (`0 ERRORS` required). Over time, deterministic safety ratchets strictly upward and the same defect can never regress.
- **OSS Status:** Core loop hardened in `core/octo-queue-worker` and `core/octo-post-card` (read-only sandbox + minimal env); permanent regression suite in `tests/test_goal_loop_sandbox.py`; verifier-generated structured `proof` tracked in GitHub Issue `#21`.
