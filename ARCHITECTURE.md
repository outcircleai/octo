# Octo Slim Architecture Constitution (v4-slim)

> **Binding foundation for all core and board code.** Any PR, refactor, or new feature that violates a principle below is an automatic **NO-GO** in Blind Review — regardless of local code quality.

---

## 1. The 7 Non-Negotiable Principles

| # | Principle | Rule | Hard Ban |
|---|---|---|---|
| **1** | **Firestore Single Source of Truth (9 Collections, Zero Local State)** | All operational state lives in 9 core Firestore collections: `queue/*`, `cards/*`, `goals/*`, `chat/*`, `rules/*`, `memory/*`, `activity/*`, `system/*` (including `system/health`, `system/chat_config`, `system/chat_sessions`, `system/push_subs`, `system/systems`, `system/apps`, `system/inventory`), `stopps/*`. Every queue job has a deterministic `idempotency_key` (slot key `briefing-YYYY-MM-DD`, event key `mail-<msg_id>`, card key `card-<cid>`, or heal key `heal-<gid>-<n>`). Mail dedup uses deterministic `cards/mail-<msg_id>` (never `threadId`). | Local `.last`, `state.lock`, `autonomy.json`, `pending-cards/`, or `systemd-run` side channels. |
| **2** | **Dumb 2-Lane Worker + Interactive Brain-Chat Daemon** | `core/octo_worker.py` is a single continuous `Type=simple` daemon with 2 lanes (`fast` `< 90s`, `slow` `1 slot`), atomic `resource` lock, 60s `lease_until` heartbeat, lease reaper, wall-clock daily slot scheduling, and terminal-doc GC. `core/octo_chat.py` is the only other daemon: low-latency interactive chat supporting explicit `readonly` mode (card review + `<ACTION_PATCH>` proposals) and `agent` mode (local CLI co-pilot e.g. `agy` with per-thread sessions, model/effort selection, streaming status, cancel & image context), always checking Pause/`NOT-AUS` fail-closed. Card-triggered external actions still execute exclusively via transactional 1-click approval onto `queue/*`. | Blocking `fast` behind `slow`; goal-specific business logic inside `octo_worker.py`; mutating `cards/*` directly from `octo_chat.py` without owner 1-click apply. |
| **3** | **Closed Action Envelope & Single Card Format** | Every executable action (both `Auto` and 1-click) uses one typed envelope `{op, params, action_class, retry_mode, idempotency_key}` validated against the closed action schema (below). Every pending approval uses **1 single card format** (`Ausführen` · `Ablehnen` · `Chat` — zero `Snooze` clutter) with transactional `open -> executing -> done/failed` transitions and `action_version` hash verification. Briefings go to `chat/*`/`activity/*`; `RED` system/goal failures go to the top error banner with direct **`Im Chat besprechen`** + push (never an `Ausführen`/`Snooze` card). | Freeform LLM shell commands on `Ausführen`; legacy multi-layout card branches (`isTriage`/`isDraft`/`decision`); executing an unpatched/stale `action_version`. |
| **4** | **Honest Status, Visible Queue Execution, Bounded Self-Heal & Cost Guards** | Every job ends cleanly in `GREEN`, `NEEDS_OWNER`, or `RED` (never silent exit 0 on auth/API errors, never showing `0 open cards` as healthy when a connector is `RED`). Every `Auto` action triggered by a goal is enqueued onto `queue/*` and executed by `octo_worker.py` + `octo_actions.py` with an audit receipt in `activity/*`. Optional self-healing runs visibly via `queue/*` with bounded retries only for safe local errors (never for `in_flight` or external actions). Board and worker enforce server-side `where` filters, `ReadCache` + `ETag`/`304`, hidden-tab poll pause, and terminal-doc GC. | Direct execution of `octo_actions.py` bypassing `queue/*`; unbounded collection scans; silent swallowing of HTTP 401/403; hidden autofix daemons masking failures. |
| **5** | **Safety, Fail-Closed Pause (`NOT-AUS`), Policy Gate & Post-LLM Airbag** | Pause / `NOT-AUS` (`stopps/*`, 1-click global toggle in topbar, fail-closed when unreadable) halts all lanes and `octo_chat.py` immediately. The 4-step Policy Gate in `core/octo_policy.py` runs on every job: **(1)** `NOT-AUS` → `DENY`; **(2)** Class 3 (`external`/`destructive`) or `no_auto_retry` → **ALWAYS 1-Click Card**; **(3)** Class 2 (`safe_auto`) AND an active owner-confirmed rule in `rules/*` whose `auto == true`, `action_type == job.action.op`, and `allowed_target` matches → `AUTO`; **(4)** everything else → **1-Click Card**. Pre-commit `in_flight = true` before every `no_auto_retry` call; lease expiry with `in_flight == true` → immediate `NEEDS_OWNER` (0 retries). All mail-triggered `Auto` Class 2 actions pass through the deterministic post-LLM safety airbag (cancellations, dunning, legal/tax, manual transfers, <24h verification codes, unreadable/truncated PDFs → downgrade to 1-Click Card; never auto-executes). | Bypassing Policy Gate or `NOT-AUS`; blind pre-read sender-only auto-archive filters; free-text rules without `action_type`; `rule.upsert` defaulting `auto: true`; hidden 3x/stage autonomy counters. |
| **6** | **Hard Mechanical Complexity Caps (Delete Beats Add)** | Enforced by `core/octo_guard.py` (pre-commit + CI, Exit 1 on breach): **<= 650 LOC per core/board file**, **<= 20 core/board code files**, **<= 7,500 total core/board LOC** (excluding `tests/` and optional `apps/*`). To add beyond the budget, delete or simplify first. | Fake-splitting into helper dumps to dodge the 650 LOC cap; adding moving parts without deleting old ones. |
| **7** | **Least-Privilege Local Connectors & Optional Apps** | Default OSS auth is **Option A**: VM-local OAuth tokens via CLI with separate read/write token scopes (`gmail.readonly` vs `gmail.modify`/`gmail.send`, `drive.readonly` + `drive.file` for Octo-created files only, never full `drive` scope). Tokens are never stored in Firestore. Optional apps (`apps/meeting/`, `Chrome Bridge`, etc.) live cleanly outside the core budget and can be toggled on/off without bloating core files. | Storing OAuth refresh tokens in Firestore; broad `drive` full-access scope; pulling optional apps into the core budget. |

---

## 2. The Closed 7-Action Schema

| `op` | Class | `retry_mode` | Idempotency & Safety Contract |
|---|---|---|---|
| `mail.archive` | **2** *(Auto via matching rule)* | `safe_auto` | Removes `INBOX`, adds `Agent/*` label only (blocks `TRASH`/`SPAM`). |
| `mail.draft` | **2** *(Auto via matching rule)* | `safe_auto` | Creates/updates Gmail draft (never sends). |
| `drive.file_attachment` | **2** *(Auto via matching rule)* | `safe_auto` | Idempotent upload to allowlisted folder ID via `appProperties.octo_key = idempotency_key` pre-check (never overwrites/deletes). |
| `calendar.create_internal` | **2** *(Auto via matching rule)* | `safe_auto` | Creates private event/reminder with **zero** external attendees. |
| `rule.upsert` | **2** *(Always 1-click)* | `safe_auto` | Merge-first upsert/delete in `rules/*`; policy gate always requires `owner_approved`. |
| `mail.send` | **3** *(Always 1-click)* | `no_auto_retry` (`in_flight`) | External send with RFC 2822 threading (`In-Reply-To`/`References`/`threadId`) & CRLF header-injection guard. |
| `calendar.invite` | **3** *(Always 1-click)* | `no_auto_retry` (`in_flight`) | Event with external attendees. |

---

## 3. Mandatory Blind-Review Gate

Every non-trivial change is reviewed by an independent fresh subagent (zero prior chat context) **against this document first**:
1. Does it violate any of the 7 Principles or weaken `NOT-AUS`, the 4-step Policy Gate, `rule.action_type` binding, `in_flight` protection, or the post-LLM safety airbag? → **NO-GO**
2. Does it add a second card layout, an untyped action outside the 7-action schema, local operational state files, or fake-split files to bypass the 650 LOC cap? → **NO-GO**
3. Does `python3 core/octo_guard.py` or `python3 core/octo_verify.py` fail? → **NO-GO**
4. Are there genuine logic, race-condition, or security bugs? → **NO-GO** (minor style/polish belongs in non-blocking notes).
