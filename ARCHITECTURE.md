# Octo Architecture Constitution (Lean, Ultra-Robust Closed-Loop Goal OSS)

> **Binding foundation for all core and goal code.** Any PR, refactor, or new goal that violates a principle below is an automatic **NO-GO** in Blind Review — regardless of local code quality.

---

## 1. The 8 Non-Negotiable Principles

| # | Principle | Rule | Hard Ban (Anti-Patchwork) |
|---|---|---|---|
| **1** | **One Queue + Deterministic Job IDs** | Every unit of work (check, execution, follow-up, card action, deadline alert, Brain run, retry) is a visible document in the single Firestore `queue/*` collection with a deterministic `idempotency_key` (date/slot key for scheduled jobs, event ID for reactive jobs). Goal configs/SLOs live in `goals/*` (never mixed into `queue/*`). Domain DBs hold **only** business facts (e.g., contacted lead IDs); all operational retry/recovery/pacing state lives solely on queue docs. | **Banned:** Local `.last` stamp files, lockfiles, or cooldown JSONs as hidden state; ad-hoc `systemd-run` side channels spawned from goals; hiding retry state in a "domain DB". |
| **2** | **Dumb Processor Daemon, 2 Lanes, Lease Heartbeat & Reaper** | `octo-queue-worker` runs as a single continuous `Type=simple` daemon with 2 worker threads (`fast` `< 90s`, `slow` `1 slot`), an atomic `resource` guard, a 60s `lease_until` heartbeat, and a lease reaper. It pulls the highest-priority due job (`run_at <= now`), executes it, and writes results + optional follow-up jobs back to `queue/*`. Zero business logic in the worker. | **Banned:** `Type=oneshot` timer blocking `fast` behind `slow`; monolithic goal state machines inside the worker; goal-specific branches; `rc=4` "running somewhere" signals. |
| **3** | **Measure Outcome in SLO Window** | Every goal sub-stream runs as its own queue job/SLO record and reports exactly **3 states**: `GREEN` (real business outcome delivered for the current cycle, or *before* the active SLO window opens), `NEEDS_OWNER` (1-click card open), `RED` (outcome missing inside or past the SLO window + plain-text reason). A missed `deadline_at` stays `RED` until delivered or owner-acked. Supports *schedule SLOs* (`deadline_at`) and *event SLAs* (`max_age_min`). | **Banned:** Reporting `rc=0` / `idle_green` when 0 real outcome was produced; auto-clearing `RED` to `GREEN` once a deadline passes; hiding a `RED` supply sub-stream behind `NEEDS_OWNER`. |
| **4** | **Self-Heal = Visible Queue Job, Never Magic** | Recovery is never hidden in a custom `heal.py` side-world. On `RED`, a simple 1:1 recovery rule declared in goal config / job `ctx` (never in the worker) enqueues a normal, visible recovery/refill job according to its retry class (`safe_auto` vs. `no_auto_retry`), then re-checks the outcome. Still `RED` → escalate loudly. | **Banned:** Custom `heal.py` controllers with hidden timeouts, silent cooldowns, or optimistic "repair in progress" masks. |
| **5** | **Hybrid Brain Oversight (Read-Only) + Bounded Goal Autofix** | Brain (`octo-brain-oversight`) monitors **real business outcomes**, not process liveness: **(a)** 1× daily post-batch job enqueued on `queue/*` (zero-noise if all `GREEN` / `NEEDS_OWNER` and moving toward target; flags `GREEN` goals whose `kpi_current < kpi_target` has stagnated for `>= 7d`), and **(b)** event-triggered on hard `RED`, SLO miss, or `prio=0` incident. Rate limits (`1×/goal/6h`, `5/day`, `prio=0` exempt per unique incident key) query recent `queue/brain-*` docs directly. Brain itself is strictly **read-only** (diagnoses from queue trace + logs and creates **1 clear decision card**). Code-level goal repair is allowed **only** via explicit, visible `queue/autofix-*` jobs (`core/octo-goal-autofix`) bounded to goal code, gated by `octo-verify` + Blind Review + strict retry cap, and escalated on failure. | **Banned:** Hourly LLM polling; Brain silently patching code, configs, or queue state in the background; unbounded/unverified self-fix loops; separate Brain cooldown daemons. |
| **6** | **Delete Beats Add (Hard System Boundaries)** | When something breaks, simplify or delete the root cause — never wrap it in another flag, lock, or fallback layer. Work that does not fit a VM queue (e.g., sub-minute SaaS uptime monitoring) belongs in native cloud monitoring, not hacked into the worker. | **Banned:** "Pragmatic" patches that increase moving parts, files, or states without removing older complexity. |
| **7** | **Safety, Idempotency & Read-First Judgment** | `NOT-AUS` (`stopps/*`) halts all lanes immediately. The 4-step Policy Gate runs in the processor for every claimed job: **(1)** `NOT-AUS` → `DENY`; **(2)** `external`/`destructive` or `no_auto_retry` → **ALWAYS 1-Click Card**; **(3)** `safe_auto` AND (`self_heal` or owner-confirmed reversible rule in Firestore `rules/*`) → `AUTO`; **(4)** everything else → **1-Click Card**. Across all triage/routing workers, **Read First, Judge with Rules & Goals as Context** applies: read full content + attachment metadata first, consult goals & learned rules as context (never as blind pre-read sender filters), and apply the **3-Tier Judgment Model** — Tier 1 (handle autonomously: reversible, internal, audited routine only), Tier 2 (prepare & 1-click card when uncertain or goal-relevant), Tier 3 (escalate actively on contracts, cancellations, deadlines, legal/tax, or security). Every job survives crash + restart without double side effects. | **Banned:** Bypassing Policy Gate or `NOT-AUS`; blind pre-read sender-only auto-archive filters (`Absender: <email>`); local `learned_rules.json`; letting `self_heal` auto-execute any `no_auto_retry` action (credit spend, login-lockout risk, external send). |
| **8** | **Strict Goal Onboarding ("Definition of Ready" + Goal Intelligence Gate)** | No goal is activated until 6 items are verified with the owner: **(1)** Objective `GREEN` + structured KPI (`kpi_current`, `kpi_target`, `kpi_unit`) + SLO/SLA window per sub-stream, **(2)** Live-tested credentials/sessions, **(3)** Concrete input source, **(4)** Auto vs. 1-click boundary, **(5)** **1 real end-to-end run** + negative proof test passing on standard queue primitives, and **(6)** **Fail-closed Blind Goal Intelligence Gate (`octo-setup activate-goal`)** rejecting activity-only / Green-Theater / static-list goals. | **Banned:** Activating half-configured or dumb activity-only goals, or adding core worker exceptions for a single goal. |

---

## 2. Architecture on a Napkin

```text
┌─────────────────────────────────────────────────────────────────────────┐
│             FIRESTORE QUEUE queue/* (Single Source of Truth)            │
│  Fields: idempotency_key | lane(fast/slow) | priority(0/1/2) | run_at   │
│          resource(opt)   | lease_until     | retry_mode      | attempt  │
│          in_flight(bool) | ctx                                          │
└────────────────────────────────────┬────────────────────────────────────┘
                                     │ (continuous Type=simple daemon)
                                     ▼
            ┌────────────────────────────────────────────────┐
            │     DUMB QUEUE PROCESSOR DAEMON (2 Threads)    │
            │  fast (<90s) ‖ slow (1 slot, 10–15m chunks)    │
            │  1. Check global NOT-AUS (stopps/*)            │
            │  2. Reap expired leases (in_flight→NEEDS_OWNER)│
            │  3. Claim due job (p=0→1→2, atomic resource)   │
            │  4. Run Job 4-Step Policy Gate                 │
            │  5. Execute + 60s lease heartbeat              │
            │  6. Commit result / follow-up job / card / RED │
            └────────────────────────────────────────────────┘
                                     │
                 ┌───────────────────┴───────────────────┐
                 ▼                                       ▼
     ┌───────────────────────┐               ┌───────────────────────┐
     │  BRAIN (Read-Only)    │               │  EXTERNAL MONITORING    │
     │  - queue/brain-* jobs │               │  (e.g. Cloud Uptime)  │
     │  - 1x post-batch      │               │  - Direct owner push  │
     │  - Event on hard RED  │               │  - Optional prio=0    │
     │  - Cap via queue docs │               │    diagnose job       │
     └───────────────────────┘               └───────────────────────┘
```

---

## 3. The 3 Core Primitives (Zero Special Cases Across All Goal Types)

### Primitive 1: Standard Queue Job Contract, Query Order & Lease Reaper
Every queued job in `queue/*` supports 5 core scheduling/safety fields:
- **`run_at`** *(timestamp, default `now`)* & **Firestore-Safe Priority Claim**: Claim queries priority tiers sequentially (`for p in (0, 1, 2): where status==queued && priority==p && run_at<=now orderBy run_at limit N`) — valid Firestore index, zero priority inversion. Unifies exact publish times (e.g. 12:00), delayed follow-ups (`+2h`, `+72h`), recurring slots, and retry backoff.
- **`priority`** *(`0=customer/incident`, `1=deadline`, `2=background`)* + **Chunking Rule**: Background work exceeding 15 min must self-continue in 10–15 min chunks (`prio=2`) so `prio=0/1` work is never starved on `slow`.
- **`resource`** *(optional lock key, e.g. `"vm-chrome"`)*: Guarded atomically in-memory by the single daemon (or via `locks/<resource>` in the same Firestore claim transaction). `fast` and `slow` **never** run two jobs concurrently with the same `resource` key.
- **`lease_until` + 60s Heartbeat + Safe Lease Reaper**: Worker claims a short lease (`now + 3m`) and renews it every 60s while the child process is alive. The reaper scans `status == running && lease_until < now`:
  - if `in_flight == true` → **immediate `NEEDS_OWNER`** (0 auto-retries);
  - else → re-queue with `run_at` backoff and increment `attempt` (up to retry cap, then `RED`).

### Primitive 2: Context, Retry Safety, Card Outcomes & Deadline Escalation
- **Explicit Handoff Context (`ctx`) & Event IDs**: Multi-step/multi-day chains and cross-goal triggers pass references (`msg_id`, `artifact_uri`, `post_id`) via job `ctx`. Reactive jobs must use event IDs (`onboarding-<msg_id>`), never date IDs.
- **Two Retry Classes (No Sliding-Window Counters)**:
  - `safe_auto` *(idempotent reads/drafts/prep)*: max. 2 retries **per job** (`attempt < 2` on the job doc + `run_at` backoff).
  - `no_auto_retry` + **`in_flight` pre-commit marker** *(credit-spending generation, portal logins with lockout risk, external sends/posts)*: write `in_flight = true` before the call; on crash with open `in_flight` or auth/portal error → **0 auto-retries, immediate `NEEDS_OWNER`**.
- **Three Explicit Card Outcomes**: `approve` (enqueues follow-up job with optional `run_at`), `reject` (closes cleanly as `GREEN`/done), `revise` (re-enqueues draft job with owner feedback in `ctx`).
- **Deadline Escalation as Ordinary Queue Job**: When a card with `deadline_at` is created, an ordinary alert job is enqueued with `run_at = deadline_at - escalation_lead`. If the card is still `NEEDS_OWNER` when that job fires, it escalates to active warning/`RED` + push notification.

### Primitive 3: Hard System Boundary & Escalation Push
- **Realtime Infrastructure Uptime** lives outside the VM queue in native cloud monitoring (direct owner alert + optional `prio=0` diagnosis job). The VM queue only runs non-realtime synthetic end-to-end checks.
- **Active Push on Urgent `RED`**: `prio=0` incidents and imminent deadline misses bypass the routine `1×/goal/6h` Brain cap (once per unique incident key) and trigger an active push notification, not only a silent board card.

---

## 4. Mandatory Blind-Review Gate

Every non-trivial change is reviewed by an independent fresh reviewer **against this document first**:
1. Does it bypass `queue/*`, mix goal configs into `queue/*`, or introduce local stamp/lock/cooldown files or `systemd-run` side channels? → **NO-GO**
2. Does it add a custom `heal.py` layer, `rc=4` mask, or goal-specific branch inside `octo-queue-worker`? → **NO-GO**
3. Does it allow `GREEN` / `rc=0` when 0 real outcome was delivered inside or past an active SLO window? → **NO-GO**
4. Does it add net moving parts/complexity instead of simplifying or deleting? → **NO-GO**
5. Does it weaken `NOT-AUS`, the 4-step Policy Gate, `no_auto_retry` / `in_flight` protection, or atomic `resource` locking? → **NO-GO**
