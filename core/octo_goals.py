#!/usr/bin/env python3
"""octo_goals.py: Goal contract, dynamic goal scheduling & visible bounded self-heal.

Implements ARCHITECTURE.md Principles 1, 2, 4, 5:
- Single Source of Truth in Firestore `goals/*` (zero standalone Goal timers)
- Honest 3-state outcome sync (`GREEN`, `NEEDS_OWNER`, `RED`) + RED goal health surfacing
- Visible `type="heal"` queue jobs strictly capped at <= 2 attempts for safe local goals only
  (NEVER for `in_flight`, Class 3 external actions, or `no_auto_retry` jobs)
- Honest post-heal verification: re-runs the real goal check; only marks GREEN when check passes
"""
from __future__ import annotations

import hashlib
import os
import pathlib
import re
import shutil
import signal
import subprocess
import threading
import time
from datetime import timedelta
from typing import Any, Callable

from octo_policy import validate_action
from octo_store import StoreError, is_safe_doc_id

MAX_HEAL_CAP = 2
DAILY_AT_RE = re.compile(r"^(?:[01]\d|2[0-3]):[0-5]\d$")
SAFE_SCOPE_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,39}$")
SAFE_MCP_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,47}$")
VALID_EFFORTS = frozenset({"low", "medium", "high", "xhigh"})
VALID_OUTCOMES = frozenset({"GREEN", "NEEDS_OWNER", "RED"})


def sanitize_goal_doc(gid: str, raw: dict[str, Any], *, now_iso: str) -> tuple[dict[str, Any] | None, str]:
    """Validate and normalize a `goals/<gid>` document before writing."""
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
    cmd: list[str] = []
    if cmd_raw is not None:
        if not isinstance(cmd_raw, list) or not all(isinstance(x, str) and x.strip() for x in cmd_raw):
            return None, "invalid_goal_cmd"
        cmd = [x.strip() for x in cmd_raw]
    prompt = str(raw.get("prompt") or "").strip()[:1200]
    mcps_raw = raw.get("mcps")
    mcps: list[str] = []
    if mcps_raw is not None and mcps_raw != "":
        seq = mcps_raw if isinstance(mcps_raw, list) else (str(mcps_raw).split(",") if isinstance(mcps_raw, str) else None)
        if seq is None:
            return None, "invalid_goal_mcps"
        for m in seq:
            ms = str(m or "").strip().lower()
            if not ms:
                continue
            if not SAFE_MCP_RE.fullmatch(ms):
                return None, "invalid_goal_mcps"
            if ms not in mcps:
                mcps.append(ms)
        mcps = mcps[:10]
    if prompt and not cmd:
        lane = "slow"
        retry_mode = "no_auto_retry"
    daily_at = str(raw.get("daily_at") or "").strip()
    if daily_at and not DAILY_AT_RE.fullmatch(daily_at):
        return None, "invalid_daily_at"
    interval_s = raw.get("interval_s")
    clean_interval: int | None = None
    if interval_s is not None and interval_s != "":
        if isinstance(interval_s, bool):
            return None, "invalid_interval_s"
        try:
            clean_interval = int(interval_s)
        except (TypeError, ValueError):
            return None, "invalid_interval_s"
        if clean_interval < 60:
            return None, "interval_s_min_60"
    heal_enabled = raw.get("heal_enabled") is True and retry_mode == "safe_auto" and bool(cmd)
    doc: dict[str, Any] = {
        "name": name, "scope": scope, "lane": lane, "retry_mode": retry_mode, "heal_enabled": heal_enabled,
        "paused": raw.get("paused") is True, "updated_at": now_iso,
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
    for k, v in (("cmd", cmd), ("prompt", prompt), ("mcps", mcps), ("daily_at", daily_at)):
        if v:
            doc[k] = v
    if clean_interval is not None:
        doc["interval_s"] = clean_interval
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
        has_cmd = isinstance(cmd, list) and bool(cmd)
        prompt = str(g.get("prompt") or "").strip()
        if not is_safe_doc_id(gid) or (not has_cmd and not prompt):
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
            "lane": "slow" if (not has_cmd or str(g.get("lane") or "") == "slow") else "fast",
            "priority": 1,
            "retry_mode": "safe_auto" if (has_cmd and str(g.get("retry_mode") or "") == "safe_auto") else "no_auto_retry",
            "tz": str(g.get("tz") or "Europe/Berlin"),
        }
        if has_cmd:
            entry["cmd"] = [str(x) for x in cmd]
        else:
            entry["prompt"] = prompt[:1200]
            if isinstance(g.get("mcps"), list) and g["mcps"]:
                entry["mcps"] = [str(m) for m in g["mcps"][:10]]
        if g.get("daily_at"):
            entry["daily_at"] = str(g["daily_at"])
        if g.get("interval_s"):
            entry["interval_s"] = int(g["interval_s"])
        if g.get("timeout_s"):
            entry["timeout_s"] = int(g["timeout_s"])
        out.append(entry)
    return out


def sync_goal_outcome(
    store: Any, goal_id: str, *, outcome: str, summary: str, job_id: str, now_iso: str, extra: dict[str, Any] | None = None,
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
    if patch["last_status"] == "GREEN":
        patch.update({"heal_attempts": 0, "heal_status": "", "active_heal_job_id": ""})
        resolve_goal_red_jobs(store, gid, resolved_by=job_id, now_iso=now_iso)
    if extra:
        patch.update(extra)
    try:
        if store.get_doc(f"goals/{gid}") is not None:
            store.update_doc(f"goals/{gid}", patch)
    except StoreError:
        pass


def resolve_goal_red_jobs(store: Any, goal_id: str, *, resolved_by: str, now_iso: str) -> int:
    """Resolve prior RED queue jobs for a goal once the goal is honestly verified GREEN."""
    gid, resolved = str(goal_id or "").strip(), 0
    if not is_safe_doc_id(gid):
        return 0
    try:
        red_jobs = store.list_col("queue", "status=RED")
    except StoreError:
        return 0
    for d in red_jobs:
        qid = str(d.get("id") or "").strip()
        if str(d.get("goal_id") or "").strip() != gid or not is_safe_doc_id(qid):
            continue
        try:
            store.update_doc(f"queue/{qid}", {"status": "GREEN", "resolved_by": str(resolved_by or "")[:128], "updated_at": now_iso})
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


def _kill_proc_group(proc: subprocess.Popen[str]) -> None:
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(proc.pid, sig)
            proc.wait(timeout=5 if sig == signal.SIGTERM else 1)
            return
        except Exception:
            pass


def build_agy_heal_runner(
    cfg: dict[str, Any], *, mode: str = "accept-edits", max_out: int = 240
) -> Callable[..., tuple[bool, str]]:
    """Build safe bounded `agy` CLI runner (`accept-edits` for self-heal, `plan` read-only for Klartext-Goals)."""
    binary = str(cfg.get("bin") or shutil.which("agy") or os.path.expanduser("~/.local/bin/agy")).strip() or "agy"
    model = str(cfg.get("model") or "").strip()
    effort = str(cfg.get("effort") or "high").strip().lower()
    timeout_s = max(30, min(900, int(cfg.get("timeout_s") or 300)))
    default_cwd = str(pathlib.Path(str(cfg.get("cwd") or ".")).expanduser())
    safe_mode = "plan" if mode == "plan" else "accept-edits"
    cfg_dir = pathlib.Path(__file__).resolve().parent.parent / "config"
    raw_sp = cfg.get("settings_path") if "settings_path" in cfg else (str(cfg_dir / "agy_readonly_settings.json") if safe_mode == "plan" else "")
    settings_path = os.path.expanduser(str(raw_sp or ""))

    def _run(
        prompt: str,
        *,
        cwd: str = "",
        check_blocked: Callable[[], bool] | None = None,
        on_heartbeat: Callable[[], None] | None = None,
    ) -> tuple[bool, str]:
        if check_blocked and check_blocked():
            return False, "Pause/NOT-AUS aktiv — abgebrochen."
        argv = [binary, "-p", f"Task:\n{prompt}"]
        if model and is_safe_doc_id(model):
            argv += ["--model", model]
        if effort in VALID_EFFORTS:
            argv += ["--effort", effort]
        argv += ["--sandbox", "--disable-slash-commands"] if safe_mode == "plan" else ["--mode", safe_mode]
        if settings_path and os.path.isfile(settings_path):
            argv += ["--settings", settings_path]
        work_dir = cwd if (cwd and os.path.isdir(cwd)) else default_cwd
        try:
            proc = subprocess.Popen(
                argv,
                cwd=work_dir,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                start_new_session=True,
            )
        except OSError as exc:
            return False, f"Heal-Runner fehlgeschlagen: {exc}"
        done_ev = threading.Event()
        abort: dict[str, str] = {}
        err_chunks: list[str] = []

        def _drain_err() -> None:
            if not proc.stderr:
                return
            try:
                for line in proc.stderr:
                    if sum(len(c) for c in err_chunks) < 8192:
                        err_chunks.append(line)
            except Exception:
                pass

        def _watchdog() -> None:
            deadline = time.monotonic() + timeout_s
            last_hb = time.monotonic()
            while not done_ev.wait(1.0) and proc.poll() is None:
                if check_blocked and check_blocked():
                    if not done_ev.is_set() and proc.poll() is None:
                        abort["reason"] = "Pause/NOT-AUS aktiv — Self-Heal abgebrochen."
                        _kill_proc_group(proc)
                    return
                now_m = time.monotonic()
                if on_heartbeat and (now_m - last_hb) >= 45.0:
                    last_hb = now_m
                    try:
                        on_heartbeat()
                    except Exception:
                        pass
                if now_m > deadline:
                    if not done_ev.is_set() and proc.poll() is None:
                        abort["reason"] = f"Self-Heal Timeout nach {timeout_s}s."
                        _kill_proc_group(proc)
                    return

        t_err = threading.Thread(target=_drain_err, daemon=True)
        t_wd = threading.Thread(target=_watchdog, daemon=True)
        t_err.start()
        t_wd.start()
        try:
            out = proc.stdout.read() if proc.stdout else ""
            proc.wait(timeout=5)
        except Exception:
            _kill_proc_group(proc)
            out = ""
        finally:
            done_ev.set()
            t_wd.join(timeout=1.0)
            t_err.join(timeout=1.0)
            for pipe in (proc.stdout, proc.stderr):
                try:
                    if pipe:
                        pipe.close()
                except Exception:
                    pass
        if abort.get("reason"):
            return False, abort["reason"]
        err_txt = "".join(err_chunks).strip()
        if max_out > 240:
            diag = (out.strip() or err_txt)[-max_out:]
        else:
            diag = (out.strip().splitlines()[-1] if out.strip() else err_txt)[:max_out]
        return proc.returncode == 0, diag or f"rc={proc.returncode}"

    return _run


def _make_heartbeat(worker: Any, jid: str) -> Callable[[], None]:
    def _hb() -> None:
        lease = (worker.clock() + timedelta(seconds=worker.lease_ttl_s)).strftime("%Y-%m-%dT%H:%M:%SZ")
        worker.store.update_doc(f"queue/{jid}", {"lease_until": lease, "updated_at": worker._now_iso()})
    return _hb


def execute_prompt_goal_job(
    worker: Any, job: dict[str, Any], *, parse_last_json_fn: Callable[[str], dict[str, Any]], is_stopped_fn: Callable[[set[str] | None, str], bool],
) -> str:
    """Execute a plaintext (Klartext) goal in read-only `plan` mode; proposed actions flow via Policy Gate."""
    jid, gid, scope = str(job.get("id") or ""), str(job.get("goal_id") or "").strip(), str(job.get("scope") or "all")
    prompt_txt, now_s = str(job.get("prompt") or "").strip()[:1200], worker._now_iso()
    if not is_safe_doc_id(gid) or not prompt_txt:
        worker.store.update_doc(f"queue/{jid}", {"status": "denied", "reason": "invalid_prompt_goal", "updated_at": now_s})
        return "DENY"
    _blocked = lambda: is_stopped_fn(worker._read_stops(), scope)
    if _blocked():
        worker.store.update_doc(f"queue/{jid}", {"status": "denied", "reason": f"not_aus:{scope}", "updated_at": now_s})
        return "DENY"
    gdoc = None
    try:
        gdoc = worker.store.get_doc(f"goals/{gid}")
        if isinstance(gdoc, dict) and gdoc.get("paused") is True:
            worker.store.update_doc(f"queue/{jid}", {"status": "denied", "reason": "goal_paused", "updated_at": now_s})
            return "DENY"
    except StoreError:
        pass
    mcps = [str(m) for m in (job.get("mcps") or (gdoc or {}).get("mcps") or [])[:10]]
    green_c, proof = str((gdoc or {}).get("green_criterion") or ""), str((gdoc or {}).get("proof") or "")
    full_prompt = (
        f"Klartext-Goal '{(gdoc or {}).get('name') or gid}' (ID: {gid}, Scope: {scope}).\nAufgabe: {prompt_txt}\n"
        + (f"GRÜN-Kriterium: {green_c}\n" if green_c else "") + (f"Beleg-Quelle: {proof}\n" if proof else "")
        + (f"Bevorzugte MCPs: {', '.join(mcps)}\n" if mcps else "")
        + "REGELN: Nur lesend prüfen! Niemals selbst E-Mails senden, posten, zahlen oder Daten löschen.\n"
        + 'Antworte am Ende mit genau 1 JSON-Zeile: {"outcome":"GREEN|NEEDS_OWNER|RED","summary":"kurzer Klartext","actions":[]}\n'
    )
    pg_cfg = dict(worker.cfg.get("prompt_goals") or {k: v for k, v in (worker.cfg.get("self_heal") or {}).items() if k != "settings_path"})
    runner = worker.prompt_runner or build_agy_heal_runner(pg_cfg, mode="plan", max_out=8192)
    try:
        ok_run, out = runner(full_prompt, cwd=str((gdoc or {}).get("repo_dir") or ""), check_blocked=_blocked, on_heartbeat=_make_heartbeat(worker, jid))
    except Exception as exc:
        ok_run, out = False, f"Prompt-Goal Fehler: {exc}"
    done_s = worker._now_iso()
    if _blocked():
        worker.store.update_doc(f"queue/{jid}", {"status": "denied", "reason": f"not_aus:{scope}", "updated_at": done_s})
        return "DENY"
    parsed = parse_last_json_fn(out) if ok_run else {}
    outcome = str(parsed.get("outcome") or "").upper()
    summary = str(parsed.get("summary") or out or "Kein gültiges Ergebnis")[:240]
    if not ok_run or outcome not in VALID_OUTCOMES:
        outcome = "RED"
    enq_actions = 0
    if outcome in ("GREEN", "NEEDS_OWNER") and isinstance(parsed.get("actions"), list):
        for idx, raw_act in enumerate(parsed["actions"][:3]):
            canonical, err = validate_action(raw_act, allowed_drive_folders=worker.allowed_drive_folders)
            if err or canonical is None:
                continue
            akey = f"goalact-{gid[:40]}-{hashlib.sha256(f'{jid}:{idx}:{canonical}'.encode()).hexdigest()[:10]}"
            canonical["idempotency_key"] = akey
            try:
                worker.enqueue_job({
                    "idempotency_key": akey, "type": "action", "lane": "fast", "priority": 1, "scope": scope,
                    "source": f"goal:{gid}", "title": f"Goal-Vorschlag: {(gdoc or {}).get('name') or gid}"[:100],
                    "summary": summary, "action": canonical, "retry_mode": canonical["retry_mode"], "owner_approved": False,
                }, overwrite=False)
                enq_actions += 1
            except Exception:
                pass
    note = f"{summary} ({enq_actions} Aktion(en) in Queue)"[:240] if enq_actions else summary
    qpatch: dict[str, Any] = {"status": outcome, "in_flight": False, "summary": note, "updated_at": done_s}
    if outcome == "RED":
        qpatch["reason"] = note
    worker.store.update_doc(f"queue/{jid}", qpatch)
    sync_goal_outcome(worker.store, gid, outcome=outcome, summary=note, job_id=jid, now_iso=done_s)
    worker.store.set_doc(f"activity/goal-{jid[:80]}", {"ts": done_s, "mode": "GOAL", "op": "goal.prompt", "summary": f"{gid} ({outcome}): {note}"[:240]})
    if outcome in ("RED", "NEEDS_OWNER"):
        worker.store.notify(f"Goal {outcome}: {gid}", note[:200])
    return outcome


def execute_heal_job(
    worker: Any, job: dict[str, Any], lane: str, *,
    is_cmd_allowed_fn: Callable[[list[str], list[str]], bool],
    parse_last_json_fn: Callable[[str], dict[str, Any]],
    is_stopped_fn: Callable[[set[str] | None, str], bool],
) -> str:
    """Execute a visible bounded `heal` job and honestly re-verify the real goal command."""
    jid, gid, scope, cmd, now_s = str(job.get("id") or ""), str(job.get("goal_id") or "").strip(), str(job.get("scope") or "all"), list(job.get("cmd") or []), worker._now_iso()
    if not is_safe_doc_id(gid) or not is_cmd_allowed_fn(cmd, worker.allowed_prefixes):
        worker.store.update_doc(f"queue/{jid}", {"status": "denied", "reason": "disallowed_heal_cmd", "updated_at": now_s})
        return "DENY"
    _blocked = lambda: is_stopped_fn(worker._read_stops(), scope)
    if _blocked():
        worker.store.update_doc(f"queue/{jid}", {"status": "denied", "reason": f"not_aus:{scope}", "updated_at": now_s})
        return "DENY"
    try:
        gdoc = worker.store.get_doc(f"goals/{gid}")
        if isinstance(gdoc, dict) and gdoc.get("paused") is True:
            worker.store.update_doc(f"queue/{jid}", {"status": "denied", "reason": "goal_paused", "updated_at": now_s})
            worker.store.update_doc(f"goals/{gid}", {"active_heal_job_id": "", "updated_at": now_s})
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
        "Fix only local/reversible bugs. Never send external messages, pay, publish, or delete user data. Reply with a concise 1-line diagnosis."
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
        ok_run, diag = False, f"Heal-Runner Fehler: {exc}"
    if _blocked():
        done_s = worker._now_iso()
        worker.store.update_doc(f"queue/{jid}", {"status": "denied", "reason": f"not_aus:{scope}", "updated_at": done_s})
        sync_goal_outcome(worker.store, gid, outcome="RED", summary="Self-Heal durch Pause gestoppt.", job_id=jid, now_iso=done_s, extra={"heal_status": "escalated", "heal_summary": "Self-Heal durch Pause gestoppt.", "active_heal_job_id": ""})
        return "DENY"
    if ok_run:
        rc, out, err = worker._run_subprocess(jid, cmd, {**job, "type": "goal"}, lane)
        parsed = parse_last_json_fn(out)
        verify_outcome, verify_summary = str(parsed.get("outcome") or "").upper(), str(parsed.get("summary") or err or f"rc={rc}")[:240]
        if rc == 0 and verify_outcome == "GREEN":
            done_s, fix_note = worker._now_iso(), (diag or verify_summary)[:220]
            sync_goal_outcome(worker.store, gid, outcome="GREEN", summary=verify_summary, job_id=jid, now_iso=done_s, extra={"heal_status": "auto_fixed", "heal_summary": fix_note, "heal_attempts": 0, "active_heal_job_id": ""})
            worker.store.set_doc(f"activity/heal-{jid[:80]}", {"ts": done_s, "mode": "HEAL", "op": "goal.heal", "summary": f"Auto-gefixt ({gid}): {fix_note}"[:240]})
            worker.store.update_doc(f"queue/{jid}", {"status": "GREEN", "summary": f"Auto-gefixt: {fix_note}"[:240], "updated_at": done_s})
            return "GREEN"
        diag = f"Fix-Check noch {verify_outcome or f'rc={rc}'}: {verify_summary}"[:240]
    done_s, esc_note = worker._now_iso(), (diag or "Self-Heal konnte Fehler nicht beheben.")[:240]
    sync_goal_outcome(worker.store, gid, outcome="RED", summary=esc_note, job_id=jid, now_iso=done_s, extra={"heal_status": "escalated", "heal_summary": esc_note, "active_heal_job_id": ""})
    worker.store.update_doc(f"queue/{jid}", {"status": "RED", "reason": esc_note, "updated_at": done_s})
    worker.store.notify(f"Goal RED nach Self-Heal: {gid}", esc_note[:200])
    return "RED"
