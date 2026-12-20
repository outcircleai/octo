#!/usr/bin/env python3
"""octo_goals.py: Goal contract, dynamic goal scheduling & visible bounded self-heal.

Implements ARCHITECTURE.md Principles 1, 2, 4, 5:
- Single Source of Truth in local SQLite `goals/*` (zero standalone Goal timers)
- Honest 3-state outcome sync (`GREEN`, `NEEDS_OWNER`, `RED`) + RED goal health surfacing
- Visible `type="heal"` queue jobs strictly capped at <= 2 attempts for safe local goals only
  (NEVER for `in_flight`, Class 3 external actions, or `no_auto_retry` jobs)
- Honest post-heal verification: re-runs the real goal check; only marks GREEN when check passes
"""
from __future__ import annotations

import hashlib
import re
from datetime import timedelta
from typing import Any, Callable

from octo_agy import VALID_EFFORTS, build_agy_heal_runner, resolve_agy_model
from octo_store import StoreError, is_safe_doc_id

MAX_HEAL_CAP = 2
DAILY_AT_RE = re.compile(r"^(?:[01]\d|2[0-3]):[0-5]\d$")
DATE_KEY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
SAFE_SCOPE_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,39}$")
VALID_OUTCOMES = frozenset({"GREEN", "NEEDS_OWNER", "RED"})
WEEKDAY_MAP = {"mon": 0, "monday": 0, "tue": 1, "tuesday": 1, "wed": 2, "wednesday": 2, "thu": 3, "thursday": 3, "fri": 4, "friday": 4, "sat": 5, "saturday": 5, "sun": 6, "sunday": 6}


def _parse_weekdays(raw_val: Any) -> tuple[list[int] | None, str]:
    if raw_val in (None, "", []):
        return None, ""
    items = [x.strip() for x in raw_val.split(",") if x.strip()] if isinstance(raw_val, str) else raw_val
    if not isinstance(items, list) or not items:
        return None, "invalid_weekdays"
    days: set[int] = set()
    for it in items:
        if isinstance(it, int) and not isinstance(it, bool) and 0 <= it <= 6:
            days.add(it)
        elif isinstance(it, str) and it.strip().lower() in WEEKDAY_MAP:
            days.add(WEEKDAY_MAP[it.strip().lower()])
        elif isinstance(it, str) and it.strip().isdigit() and 0 <= int(it.strip()) <= 6:
            days.add(int(it.strip()))
        else:
            return None, "invalid_weekdays"
    return sorted(days), ""


def _parse_goal_schedule(raw: dict[str, Any]) -> tuple[str, int | None, list[int] | None, str]:
    daily_at = str(raw.get("daily_at") or "").strip()
    if daily_at and not DAILY_AT_RE.fullmatch(daily_at):
        return "", None, None, "invalid_daily_at"
    weekdays, wd_err = _parse_weekdays(raw.get("weekdays"))
    if wd_err:
        return "", None, None, wd_err
    interval_s = raw.get("interval_s")
    if interval_s is None or interval_s == "":
        return daily_at, None, weekdays, ""
    if isinstance(interval_s, bool):
        return "", None, None, "invalid_interval_s"
    try:
        clean_interval = int(interval_s)
    except (TypeError, ValueError):
        return "", None, None, "invalid_interval_s"
    if clean_interval < 60:
        return "", None, None, "interval_s_min_60"
    return daily_at, clean_interval, weekdays, ""


def _validate_goal_fields(gid: str, raw: dict[str, Any]) -> tuple[dict[str, Any] | None, str]:
    if not is_safe_doc_id(gid):
        return None, "invalid_goal_id"
    if not isinstance(raw, dict):
        return None, "goal_must_be_object"
    name = str(raw.get("name") or "").strip()[:120]
    if not name:
        return None, "missing_goal_name"
    scope = str(raw.get("scope") or raw.get("area") or "all").strip().lower()
    if not SAFE_SCOPE_RE.fullmatch(scope):
        return None, "invalid_goal_scope"
    lane = str(raw.get("lane") or "fast").strip().lower()
    if lane not in ("fast", "slow"):
        return None, "invalid_goal_lane"
    retry_mode = str(raw.get("retry_mode") or "no_auto_retry").strip()
    if retry_mode not in ("safe_auto", "no_auto_retry"):
        return None, "invalid_retry_mode"
    cmd_raw = raw.get("cmd")
    if not isinstance(cmd_raw, list) or not cmd_raw or not all(isinstance(x, str) and x.strip() for x in cmd_raw):
        return None, "missing_goal_cmd" if not cmd_raw else "invalid_goal_cmd"
    res = str(raw.get("resource") or "").strip().lower()
    if res and not SAFE_SCOPE_RE.fullmatch(res):
        return None, "invalid_goal_resource"
    out = {"name": name, "scope": scope, "lane": lane, "retry_mode": retry_mode, "cmd": [x.strip() for x in cmd_raw]}
    return ({**out, "resource": res} if res else out), ""


def _sanitize_planned_titles(raw_val: Any) -> dict[str, str]:
    if not isinstance(raw_val, dict):
        return {}
    out: dict[str, str] = {}
    for k in sorted(raw_val):
        dk = str(k or "").strip()
        if not DATE_KEY_RE.fullmatch(dk):
            continue
        title = str(raw_val[k] or "").strip()[:140]
        if title:
            out[dk] = title
            if len(out) >= 31:
                break
    return out


def sanitize_goal_doc(gid: str, raw: dict[str, Any], *, now_iso: str) -> tuple[dict[str, Any] | None, str]:
    """Validate and normalize a `goals/<gid>` document before writing."""
    base, err = _validate_goal_fields(gid, raw)
    if err or base is None:
        return None, err
    daily_at, clean_interval, weekdays, sched_err = _parse_goal_schedule(raw)
    if sched_err:
        return None, sched_err
    doc: dict[str, Any] = {
        **base,
        "heal_enabled": raw.get("heal_enabled") is True and base["retry_mode"] == "safe_auto",
        "paused": raw.get("paused") is True,
        "updated_at": now_iso,
        "green_criterion": str(raw.get("green_criterion") or "").strip()[:240],
        "proof": str(raw.get("proof") or "").strip()[:240],
        "tz": str(raw.get("tz") or "Europe/Berlin").strip()[:64] or "Europe/Berlin",
        "repo_dir": str(raw.get("repo_dir") or "").strip()[:240],
        "last_status": str(raw.get("last_status") or "NEW").upper(),
        "last_summary": str(raw.get("last_summary") or "")[:240],
        "heal_attempts": max(0, int(raw.get("heal_attempts") or 0)),
        "heal_status": str(raw.get("heal_status") or "")[:32],
        "heal_summary": str(raw.get("heal_summary") or "")[:240],
    }
    if daily_at:
        doc["daily_at"] = daily_at
    if clean_interval is not None:
        doc["interval_s"] = clean_interval
    if weekdays:
        doc["weekdays"] = weekdays
    if planned := _sanitize_planned_titles(raw.get("planned_titles")):
        doc["planned_titles"] = planned
    if raw.get("timeout_s"):
        try:
            doc["timeout_s"] = max(10, min(1800, int(raw["timeout_s"])))
        except (TypeError, ValueError):
            pass
    return doc, ""


def iter_goal_schedules(store: Any, existing_names: set[str]) -> list[dict[str, Any]]:
    """Convert active `goals/*` documents into worker schedule entries."""
    try:
        goals = store.list_col("goals", limit=50)
    except StoreError:
        return []
    out: list[dict[str, Any]] = []
    for g in goals:
        if not isinstance(g, dict) or g.get("paused") is True:
            continue
        gid = str(g.get("id") or "").strip()
        cmd = g.get("cmd")
        if not is_safe_doc_id(gid) or not (isinstance(cmd, list) and cmd):
            continue
        if not g.get("daily_at") and not g.get("interval_s"):
            continue
        sched_name = f"goal-{gid}"
        if sched_name in existing_names:
            continue
        existing_names.add(sched_name)
        entry: dict[str, Any] = {
            "name": sched_name,
            "goal_id": gid,
            "type": "goal",
            "scope": str(g.get("scope") or "all"),
            "lane": "slow" if str(g.get("lane") or "") == "slow" else "fast",
            "priority": 1,
            "retry_mode": "safe_auto" if str(g.get("retry_mode") or "") == "safe_auto" else "no_auto_retry",
            "tz": str(g.get("tz") or "Europe/Berlin"),
            "cmd": [str(x) for x in cmd],
        }
        if g.get("daily_at"):
            entry["daily_at"] = str(g["daily_at"])
        if g.get("interval_s"):
            entry["interval_s"] = int(g["interval_s"])
        if isinstance(g.get("weekdays"), list) and g["weekdays"]:
            entry["weekdays"] = [int(d) for d in g["weekdays"] if isinstance(d, int) and not isinstance(d, bool) and 0 <= d <= 6]
        if g.get("timeout_s"):
            entry["timeout_s"] = int(g["timeout_s"])
        if str(g.get("resource") or "").strip():
            entry["resource"] = str(g["resource"]).strip().lower()
        out.append(entry)
    return out


def sync_goal_outcome(
    store: Any, goal_id: str, *, outcome: str, summary: str, job_id: str, now_iso: str, extra: dict[str, Any] | None = None, resolve_red: bool = False,
) -> None:
    """Persist honest goal outcome (`GREEN` / `NEEDS_OWNER` / `RED`) onto `goals/<goal_id>`."""
    gid = str(goal_id or "").strip()
    if not is_safe_doc_id(gid):
        return
    patch: dict[str, Any] = {
        "last_status": outcome if outcome in VALID_OUTCOMES else "RED",
        "last_summary": str(summary or "")[:240], "last_run_at": now_iso,
        "last_job_id": str(job_id or "")[:128], "updated_at": now_iso,
    }
    if patch["last_status"] == "GREEN" or (patch["last_status"] == "NEEDS_OWNER" and resolve_red):
        patch.update({"heal_attempts": 0, "heal_status": "", "active_heal_job_id": ""})
        resolve_goal_red_jobs(store, gid, resolved_by=job_id, now_iso=now_iso, target_status=patch["last_status"])
    if extra:
        patch.update(extra)
    try:
        if store.get_doc(f"goals/{gid}") is not None:
            store.update_doc(f"goals/{gid}", patch)
    except StoreError:
        pass


def resolve_goal_red_jobs(store: Any, goal_id: str, *, resolved_by: str, now_iso: str, target_status: str = "GREEN") -> int:
    """Resolve prior RED queue jobs for a goal once a clean run ends in GREEN or NEEDS_OWNER."""
    gid, resolved = str(goal_id or "").strip(), 0
    status = target_status if target_status in ("GREEN", "NEEDS_OWNER") else "GREEN"
    if not is_safe_doc_id(gid):
        return 0
    try:
        red_jobs = store.list_col("queue", "status=RED")
    except StoreError:
        return 0
    for d in red_jobs:
        qid = str(d.get("id") or "").strip()
        dgid = str(d.get("goal_id") or (qid[9:] if qid.startswith("per-goal-") else "")).strip()
        if dgid != gid or not is_safe_doc_id(qid):
            continue
        try:
            store.update_doc(f"queue/{qid}", {"status": status, "resolved_by": str(resolved_by or "")[:128], "updated_at": now_iso})
            resolved += 1
        except StoreError:
            pass
    return resolved


def collect_red_health(store: Any) -> tuple[int, list[dict[str, str]]]:
    """Compute honest (red_count, red_items) across active RED queue jobs and unpaused RED goals."""
    goals = {str(g.get("id") or "").strip(): g for g in store.list_col("goals", limit=50) if isinstance(g, dict)}
    active_red: list[dict[str, Any]] = []
    for d in store.list_col("queue", "status=RED"):
        qid = str(d.get("id") or "").strip()
        gid = str(d.get("goal_id") or (qid[9:] if qid.startswith("per-goal-") else "")).strip()
        if gid and (gid not in goals or goals[gid].get("paused") is True):
            continue
        active_red.append(d)
    red_items = [{"id": str(d.get("id") or ""), "scope": str(d.get("scope") or ""), "reason": str(d.get("reason") or d.get("summary") or "")[:160]} for d in active_red[:10]]
    seen = {f"goal:{d['goal_id']}" for d in active_red if d.get("goal_id")} | {f"goal:{str(d.get('id') or '')[9:]}" for d in active_red if str(d.get("id") or "").startswith("per-goal-")}
    extra: list[dict[str, str]] = []
    for gid, g in goals.items():
        if not gid or g.get("paused") is True or str(g.get("last_status") or "").upper() != "RED" or f"goal:{gid}" in seen:
            continue
        seen.add(f"goal:{gid}")
        extra.append({"id": f"goal:{gid}", "scope": str(g.get("scope") or "all"), "reason": str(g.get("heal_summary") or g.get("last_summary") or "Goal RED")[:160]})
    return len(active_red) + len(extra), (red_items + extra)[:10]


def sync_red_health(store: Any) -> None:
    """Refresh only red_count/red_items in `system/health` without touching worker heartbeat `updated_at`."""
    core = getattr(store, "core", store)
    if not hasattr(core, "list_col"):
        return
    try:
        if core.get_doc("system/health") is None:
            return
        red_count, red_items = collect_red_health(core)
        core.update_doc("system/health", {"red_count": red_count, "red_items": red_items})
    except StoreError:
        pass


def clear_goal_queue_state(store: Any, goal_id: str, *, now_iso: str, reason: str = "goal_reset") -> int:
    """Clear stale per-goal schedule doc and prior RED queue jobs on goal delete/recreate."""
    gid, core = str(goal_id or "").strip(), getattr(store, "core", store)
    if not is_safe_doc_id(gid) or not hasattr(core, "list_col"):
        return 0
    cleared, per_id = 0, f"per-goal-{gid}"
    try:
        per_doc = core.get_doc(f"queue/{per_id}")
        if isinstance(per_doc, dict) and str(per_doc.get("status") or "") != "running":
            core.delete_doc(f"queue/{per_id}")
            cleared += 1
        for d in core.list_col("queue", "status=RED"):
            qid = str(d.get("id") or "").strip()
            if (str(d.get("goal_id") or "").strip() == gid or qid == per_id) and is_safe_doc_id(qid):
                core.update_doc(f"queue/{qid}", {"status": "denied", "reason": reason[:120], "updated_at": now_iso})
                cleared += 1
    except StoreError:
        pass
    sync_red_health(core)
    return cleared


def _heal_key(gid: str, attempt: int, run_ts: str) -> str:
    ts_tag = re.sub(r"[^0-9]", "", str(run_ts or ""))[:14] or "now"
    raw = f"heal-{gid}-{attempt}-{ts_tag}"
    if is_safe_doc_id(raw) and len(raw) <= 120:
        return raw
    h = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:12]
    prefix = re.sub(r"[^A-Za-z0-9._-]", "-", gid)[:60].strip("-") or "goal"
    return f"heal-{prefix}-{attempt}-{h}"


def can_enqueue_heal(
    job: dict[str, Any],
    goal_doc: dict[str, Any] | None,
    heal_cfg: dict[str, Any] | None,
) -> tuple[bool, int, str]:
    """Fail-closed eligibility check for visible bounded self-heal."""
    cfg = heal_cfg if isinstance(heal_cfg, dict) else {}
    if cfg.get("enabled") is not True:
        return False, 0, "heal_disabled"
    if str(job.get("type") or "") != "goal":
        return False, 0, "not_goal_job"
    if bool(job.get("in_flight")):
        return False, 0, "in_flight_never_healed"
    if str(job.get("retry_mode") or "") != "safe_auto":
        return False, 0, "retry_mode_not_safe_auto"
    if not isinstance(goal_doc, dict) or goal_doc.get("paused") is True:
        return False, 0, "goal_missing_or_paused"
    if goal_doc.get("heal_enabled") is not True or str(goal_doc.get("retry_mode") or "") != "safe_auto" or not goal_doc.get("cmd"):
        return False, 0, "goal_heal_not_enabled"
    raw_cap = cfg.get("max_attempts")
    if raw_cap is None:
        cap = 1
    else:
        try:
            cap = min(MAX_HEAL_CAP, int(raw_cap))
        except (TypeError, ValueError):
            cap = 0
    if cap <= 0:
        return False, 0, "heal_cap_zero"
    try:
        attempts = max(0, int(goal_doc.get("heal_attempts") or 0))
    except (TypeError, ValueError):
        return False, 0, "invalid_heal_attempts"
    if attempts >= cap:
        return False, attempts, f"heal_cap_reached:{attempts}/{cap}"
    return True, attempts + 1, "ok"


def maybe_enqueue_heal(
    worker: Any,
    job: dict[str, Any],
    *,
    error_summary: str,
    stderr_tail: str = "",
) -> str | None:
    """Enqueue a visible `type='heal'` job onto `queue/*` when a safe goal hits RED."""
    gid = str(job.get("goal_id") or "").strip()
    if not is_safe_doc_id(gid):
        return None
    try:
        goal_doc = worker.store.get_doc(f"goals/{gid}")
    except StoreError:
        return None
    ok, next_att, _ = can_enqueue_heal(job, goal_doc, worker.cfg.get("self_heal"))
    if not ok or not isinstance(goal_doc, dict):
        return None
    active_hid = str(goal_doc.get("active_heal_job_id") or "").strip()
    if is_safe_doc_id(active_hid):
        try:
            prev_h = worker.store.get_doc(f"queue/{active_hid}")
            if isinstance(prev_h, dict) and str(prev_h.get("status") or "") in ("queued", "running"):
                return active_hid
        except StoreError:
            return None
    failed_jid = str(job.get("id") or "failed")
    now_s = worker._now_iso()
    key = _heal_key(gid, next_att, str(job.get("started_at") or now_s))
    try:
        if worker.store.get_doc(f"queue/{key}") is not None:
            return None
    except StoreError:
        return None
    heal_job = {
        "idempotency_key": key,
        "type": "heal",
        "lane": "slow",
        "priority": 1,
        "scope": str(job.get("scope") or goal_doc.get("scope") or "all"),
        "resource": f"heal-{gid}",
        "retry_mode": "no_auto_retry",
        "goal_id": gid,
        "failed_job_id": failed_jid,
        "heal_attempt": next_att,
        "cmd": list(job.get("cmd") or goal_doc.get("cmd") or []),
        "repo_dir": str(goal_doc.get("repo_dir") or ""),
        "reason": str(error_summary or "")[:240],
        "summary": str(stderr_tail or "")[:1200],
    }
    try:
        worker.enqueue_job(heal_job, overwrite=False)
        worker.store.update_doc(
            f"goals/{gid}",
            {"heal_attempts": next_att, "heal_status": "queued", "active_heal_job_id": key, "updated_at": now_s},
        )
    except StoreError:
        return None
    return key


def _make_heartbeat(worker: Any, jid: str) -> Callable[[], None]:
    def _hb() -> None:
        lease = (worker.clock() + timedelta(seconds=worker.lease_ttl_s)).strftime("%Y-%m-%dT%H:%M:%SZ")
        worker.store.update_doc(f"queue/{jid}", {"lease_until": lease, "updated_at": worker._now_iso()})
    return _hb


def _clear_active_heal(store: Any, gid: str, now_s: str, status: str = "") -> None:
    try:
        if store.get_doc(f"goals/{gid}") is not None:
            store.update_doc(f"goals/{gid}", {"active_heal_job_id": "", "heal_status": status, "updated_at": now_s})
    except StoreError:
        pass


def _verify_and_record_heal(
    worker: Any,
    job: dict[str, Any],
    lane: str,
    *,
    jid: str,
    gid: str,
    cmd: list[str],
    ok_run: bool,
    diag: str,
    parse_last_json_fn: Callable[[str], dict[str, Any]],
) -> str:
    if ok_run:
        rc, out, err = worker._run_subprocess(jid, cmd, {**job, "type": "goal"}, lane)
        parsed = parse_last_json_fn(out)
        verify_outcome = str(parsed.get("outcome") or "").upper()
        verify_summary = str(parsed.get("summary") or err or f"rc={rc}")[:240]
        if rc == 0 and verify_outcome == "GREEN":
            done_s, fix_note = worker._now_iso(), (diag or verify_summary)[:220]
            extra = {"heal_status": "auto_fixed", "heal_summary": fix_note, "heal_attempts": 0, "active_heal_job_id": ""}
            sync_goal_outcome(worker.store, gid, outcome="GREEN", summary=verify_summary, job_id=jid, now_iso=done_s, extra=extra)
            worker.store.set_doc(f"activity/heal-{jid[:80]}", {"ts": done_s, "mode": "HEAL", "op": "goal.heal", "summary": f"Auto-fixed ({gid}): {fix_note}"[:240]})
            worker.store.update_doc(f"queue/{jid}", {"status": "GREEN", "summary": f"Auto-fixed: {fix_note}"[:240], "updated_at": done_s})
            return "GREEN"
        if rc == 0 and verify_outcome == "NEEDS_OWNER":
            done_s = worker._now_iso()
            extra = {"heal_status": "escalated", "heal_summary": verify_summary, "active_heal_job_id": ""}
            sync_goal_outcome(worker.store, gid, outcome="NEEDS_OWNER", summary=verify_summary, job_id=jid, now_iso=done_s, extra=extra, resolve_red=True)
            worker.store.update_doc(f"queue/{jid}", {"status": "NEEDS_OWNER", "summary": verify_summary, "updated_at": done_s})
            return "NEEDS_OWNER"
        diag = f"Fix check still {verify_outcome or f'rc={rc}'}: {verify_summary}"[:240]
    done_s, esc_note = worker._now_iso(), (diag or "Self-heal could not resolve the error.")[:240]
    extra = {"heal_status": "escalated", "heal_summary": esc_note, "active_heal_job_id": ""}
    sync_goal_outcome(worker.store, gid, outcome="RED", summary=esc_note, job_id=jid, now_iso=done_s, extra=extra)
    worker.store.update_doc(f"queue/{jid}", {"status": "RED", "reason": esc_note, "updated_at": done_s})
    worker.store.notify(f"Goal RED after self-heal: {gid}", esc_note[:200])
    return "RED"


def execute_heal_job(
    worker: Any,
    job: dict[str, Any],
    lane: str,
    *,
    is_cmd_allowed_fn: Callable[[list[str], list[str]], bool],
    parse_last_json_fn: Callable[[str], dict[str, Any]],
    is_stopped_fn: Callable[[set[str] | None, str], bool],
) -> str:
    """Execute a visible bounded `heal` job and honestly re-verify the real goal command."""
    jid, gid = str(job.get("id") or ""), str(job.get("goal_id") or "").strip()
    scope, cmd, now_s = str(job.get("scope") or "all"), list(job.get("cmd") or []), worker._now_iso()
    if not is_safe_doc_id(gid) or not is_cmd_allowed_fn(cmd, worker.allowed_prefixes):
        worker.store.update_doc(f"queue/{jid}", {"status": "denied", "reason": "disallowed_heal_cmd", "updated_at": now_s})
        if is_safe_doc_id(gid):
            _clear_active_heal(worker.store, gid, now_s)
        return "DENY"
    _blocked = lambda: is_stopped_fn(worker._read_stops(), scope)
    if _blocked():
        worker.store.update_doc(f"queue/{jid}", {"status": "denied", "reason": f"not_aus:{scope}", "updated_at": now_s})
        _clear_active_heal(worker.store, gid, now_s)
        return "DENY"
    try:
        gdoc = worker.store.get_doc(f"goals/{gid}")
        if isinstance(gdoc, dict) and gdoc.get("paused") is True:
            worker.store.update_doc(f"queue/{jid}", {"status": "denied", "reason": "goal_paused", "updated_at": now_s})
            _clear_active_heal(worker.store, gid, now_s)
            return "DENY"
        if gdoc is not None:
            worker.store.update_doc(f"goals/{gid}", {"heal_status": "running", "updated_at": now_s})
    except StoreError:
        pass
    runner = worker.heal_runner or build_agy_heal_runner(dict(worker.cfg.get("self_heal") or {}))
    prompt = (
        f"Goal '{gid}' failed and needs a safe, minimal local fix (attempt {job.get('heal_attempt', 1)}).\n"
        f"Command: {' '.join(cmd)}\nError: {str(job.get('reason') or '')[:240]}\n"
        f"Stderr tail:\n{str(job.get('summary') or '')[:1200]}\n"
        "Fix only local/reversible bugs inside this goal repo using read/edit tools. Never modify Octo core, "
        "shared skills, gates/*, or spec.json. Do not run shell commands "
        "(Octo re-runs the goal command automatically to verify). Never send external messages, "
        "pay, publish, or delete user data. Reply with a concise 1-line diagnosis."
    )
    cwd, hb = str(job.get("repo_dir") or ""), _make_heartbeat(worker, jid)
    try:
        try:
            ok_run, diag = runner(prompt, cwd=cwd, check_blocked=_blocked, on_heartbeat=hb)
        except TypeError as te:
            if "on_heartbeat" not in str(te):
                raise
            ok_run, diag = runner(prompt, cwd=cwd, check_blocked=_blocked)
    except Exception as exc:
        ok_run, diag = False, f"Heal runner error: {exc}"
    if _blocked():
        done_s = worker._now_iso()
        worker.store.update_doc(f"queue/{jid}", {"status": "denied", "reason": f"not_aus:{scope}", "updated_at": done_s})
        extra = {"heal_status": "escalated", "heal_summary": "Self-heal stopped by pause.", "active_heal_job_id": ""}
        sync_goal_outcome(worker.store, gid, outcome="RED", summary="Self-heal stopped by pause.", job_id=jid, now_iso=done_s, extra=extra)
        return "DENY"
    return _verify_and_record_heal(
        worker, job, lane, jid=jid, gid=gid, cmd=cmd, ok_run=ok_run, diag=diag, parse_last_json_fn=parse_last_json_fn,
    )
