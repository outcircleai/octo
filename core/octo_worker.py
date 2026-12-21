#!/usr/bin/env python3
"""octo_worker.py: Dumb 2-lane (fast/slow) local SQLite queue processor daemon for Octo Slim.

Implements ARCHITECTURE.md Principles 1, 2, 4, 5:
- Single continuous Type=simple daemon with fast (<90s) and slow (1 slot) lanes
- Priority-tiered claim (0 -> 1 -> 2) with atomic in-memory resource lock
- 60s lease_until heartbeat + lease reaper (in_flight == True -> immediate NEEDS_OWNER, 0 retries)
- Fail-closed E-STOP (stopps/*) + 4-step Policy Gate + typed action execution via octo_actions
- Wall-clock daily slot scheduling (e.g. 07:30 Europe/Berlin) + interval scheduling + terminal GC
"""
from __future__ import annotations

import argparse
import json
import os
import pathlib
import signal
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

CORE_DIR = pathlib.Path(__file__).resolve().parent
if str(CORE_DIR) not in sys.path:
    sys.path.insert(0, str(CORE_DIR))

from octo_actions import ActionConnectors, execute_action
from octo_goals import (
    collect_red_health, execute_heal_job,
    iter_goal_schedules, maybe_enqueue_heal, sync_goal_outcome,
)
from octo_policy import action_version, active_stopps, evaluate_policy, is_cmd_allowed, is_stopped, validate_action
from octo_store import OctoStore, StoreError, is_safe_doc_id

LEASE_TTL_S = 180
HEARTBEAT_S = 60
MAX_SAFE_RETRIES = 2
LANE_TIMEOUT_S = {"fast": 90, "slow": 900}
POLL_INTERVAL_S = {"fast": 2.0, "slow": 10.0}
REAPER_INTERVAL_S = 60.0
GC_INTERVAL_S = 3600.0
INVENTORY_INTERVAL_S = 600.0
VALID_OUTCOMES = ("GREEN", "NEEDS_OWNER", "RED")


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def iso_utc(dt: datetime | None = None) -> str:
    return (dt or now_utc()).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso(val: str | None) -> datetime | None:
    if not val:
        return None
    try:
        dt = datetime.fromisoformat(str(val).replace("Z", "+00:00"))
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


class SlimWorker:
    """Single-daemon 2-lane queue processor with zero goal business logic."""

    def __init__(
        self, store: Any, cfg: dict[str, Any] | None = None, *, connectors: Any = None,
        heal_runner: Any = None, inventory_collector: Any = None,
        clock=now_utc, lease_ttl_s: int = LEASE_TTL_S, heartbeat_s: int = HEARTBEAT_S,
    ):
        self.store, self.cfg, self.connectors = store, dict(cfg or {}), connectors
        self.heal_runner, self.inventory_collector = heal_runner, inventory_collector
        self.clock, self.lease_ttl_s, self.heartbeat_s = clock, lease_ttl_s, heartbeat_s
        self._lock, self._stop = threading.Lock(), threading.Event()
        self._active_jobs: set[str] = set()
        self._active_resources: set[str] = set()
        self._last_gc_mono, self._last_inv_mono = -1e9, -1e9
        self.allowed_prefixes = list(self.cfg.get("allowed_cmd_prefixes") or [str(CORE_DIR)])

    @property
    def mcp_safe_auto_tools(self) -> set[str]:
        mcp_reg = getattr(self.connectors, "mcp", None)
        return mcp_reg.safe_auto_tools() if mcp_reg is not None and hasattr(mcp_reg, "safe_auto_tools") else set()

    def _now_iso(self) -> str:
        return iso_utc(self.clock())

    def _read_stops(self) -> set[str] | None:
        try:
            return active_stopps(self.store.list_col("stopps"))
        except StoreError:
            return None

    def enqueue_job(self, job: dict[str, Any], *, overwrite: bool = False) -> str:
        key = str(job.get("idempotency_key") or "").strip()
        if not is_safe_doc_id(key):
            raise ValueError(f"invalid idempotency_key: {key}")
        if not overwrite and self.store.get_doc(f"queue/{key}") is not None:
            return key
        self.store.set_doc(f"queue/{key}", {
            "idempotency_key": key, "type": str(job.get("type") or "action"), "status": "queued",
            "lane": str(job.get("lane") or "fast"), "priority": int(job.get("priority", 2)),
            "run_at": str(job.get("run_at") or self._now_iso()), "resource": str(job.get("resource") or ""),
            "scope": str(job.get("scope") or "all"), "retry_mode": str(job.get("retry_mode") or "no_auto_retry"),
            "attempt": int(job.get("attempt") or 0), "in_flight": False,
            "owner_approved": job.get("owner_approved") is True, "updated_at": self._now_iso(),
            **{opt: job[opt] for opt in ("action", "cmd", "card_id", "matched_rule_id", "mail_context", "reason", "timeout_s", "source", "title", "summary", "goal_id", "failed_job_id", "heal_attempt", "repo_dir", "pacing_min_s", "pacing_max_s") if opt in job and job[opt] is not None},
        })
        return key

    def reap_expired_leases(self) -> int:
        try:
            running = self.store.list_col("queue", "status=running")
        except StoreError:
            return 0
        now_dt, now_s, reaped = self.clock(), self._now_iso(), 0
        for job in running:
            jid = str(job.get("id") or "")
            lease_dt = parse_iso(job.get("lease_until"))
            if not jid or (lease_dt is not None and lease_dt >= now_dt):
                continue
            with self._lock:
                if jid in self._active_jobs:
                    continue
            reaped += 1
            if bool(job.get("in_flight")):
                self.store.update_doc(f"queue/{jid}", {"status": "NEEDS_OWNER", "reason": "lease_expired_in_flight", "updated_at": now_s})
                self._mark_card_terminal(job, "failed", "Aborted during execution (in_flight) — please check.")
                if job.get("goal_id"):
                    sync_goal_outcome(self.store, str(job["goal_id"]), outcome="NEEDS_OWNER", summary="Lease expired (in_flight)", job_id=jid, now_iso=now_s)
                self.store.notify(f"Aborted (in_flight): {jid}", "Execution was interrupted — 0 auto-retries.")
                continue
            rm = str(job.get("retry_mode") or "no_auto_retry")
            att = int(job.get("attempt") or 0)
            if rm == "safe_auto" and att < MAX_SAFE_RETRIES:
                backoff = iso_utc(now_dt + timedelta(seconds=60 * (att + 1)))
                self.store.update_doc(f"queue/{jid}", {"status": "queued", "attempt": att + 1, "lease_until": "", "run_at": backoff, "updated_at": now_s})
            else:
                self.store.update_doc(f"queue/{jid}", {"status": "RED", "reason": "lease_expired", "updated_at": now_s})
                self._mark_card_terminal(job, "failed", "Timed out after retry limit.")
                if job.get("goal_id"):
                    sync_goal_outcome(self.store, str(job["goal_id"]), outcome="RED", summary="Job lease expired after retry limit", job_id=jid, now_iso=now_s)
                self.store.notify(f"Error (RED): {jid}", "Job lease expired after retry limit.")
        return reaped

    def claim_next(self, lane: str) -> dict[str, Any] | None:
        if self._stop.is_set():
            return None
        stops = self._read_stops()
        if is_stopped(stops, "all"):
            return None
        try:
            queued = self.store.list_col("queue", "status=queued")
        except StoreError:
            return None
        now_dt, now_s = self.clock(), self._now_iso()
        epoch = datetime.fromtimestamp(0, timezone.utc)
        for prio in (0, 1, 2):
            due_list: list[tuple[datetime, dict[str, Any]]] = []
            for j in queued:
                try:
                    j_prio = int(j.get("priority", 2))
                except (TypeError, ValueError):
                    continue
                if str(j.get("lane") or "fast") == lane and j_prio == prio:
                    run_dt = parse_iso(j.get("run_at")) or epoch
                    if run_dt <= now_dt:
                        due_list.append((run_dt, j))
            due = sorted(due_list, key=lambda pair: pair[0])
            for _, job in due:
                jid = str(job.get("id") or "")
                res = str(job.get("resource") or "").strip()
                if not jid:
                    continue
                with self._lock:
                    if jid in self._active_jobs or (res and res in self._active_resources):
                        continue
                    self._active_jobs.add(jid)
                    if res:
                        self._active_resources.add(res)
                lease = iso_utc(now_dt + timedelta(seconds=self.lease_ttl_s))
                try:
                    self.store.update_doc(f"queue/{jid}", {"status": "running", "lease_until": lease, "started_at": now_s, "updated_at": now_s})
                except Exception:
                    self._release(jid, res)
                    continue
                job["lease_until"], job["started_at"] = lease, now_s
                return job
        return None

    def _release(self, jid: str, res: str) -> None:
        with self._lock:
            self._active_jobs.discard(jid)
            if res:
                self._active_resources.discard(res)

    def _mark_card_terminal(self, job: dict[str, Any], status: str, note: str, receipt_url: str = "") -> None:
        cid = str(job.get("card_id") or "").strip()
        if not cid or not is_safe_doc_id(cid):
            return
        patch = {"status": status, "result_note": note[:240], "updated_at": self._now_iso()}
        if receipt_url:
            patch["receipt_url"] = receipt_url
        try:
            self.store.update_doc(f"cards/{cid}", patch)
        except StoreError:
            pass

    def _create_fallback_card(self, job: dict[str, Any], canonical_action: dict[str, Any], reason: str) -> str:
        cid = str(job.get("card_id") or "").strip()
        if not cid or not is_safe_doc_id(cid):
            raw_id = str(canonical_action.get("idempotency_key") or job.get("id") or "card")
            cid = raw_id if is_safe_doc_id(raw_id) else f"card-{action_version(canonical_action)}"
        if self.store.get_doc(f"cards/{cid}") is None:
            now_s = self._now_iso()
            cdoc: dict[str, Any] = {
                "title": str(job.get("title") or f"{canonical_action['op']}"),
                "summary": str(job.get("summary") or reason)[:800],
                "source": str(job.get("source") or job.get("scope") or "Octo"),
                "source_context": job.get("mail_context") or {}, "action": canonical_action,
                "action_class": canonical_action["action_class"], "action_version": action_version(canonical_action),
                "card_reason": reason[:240], "status": "open", "created_at": now_s, "updated_at": now_s,
            }
            for k in ("resource", "pacing_min_s", "pacing_max_s", "run_after"):
                if job.get(k):
                    cdoc[k] = job[k]
            self.store.set_doc(f"cards/{cid}", cdoc)
        return cid

    def execute_job(self, job: dict[str, Any], lane: str) -> str:
        jid = str(job.get("id") or "")
        res = str(job.get("resource") or "").strip()
        try:
            stops = self._read_stops()
            scope = str(job.get("scope") or "all")
            if stops is None:
                try:
                    self.store.update_doc(f"queue/{jid}", {"status": "queued", "reason": "stopps_unreadable_fail_closed", "updated_at": self._now_iso()})
                except StoreError:
                    pass
                return "DENY"
            if is_stopped(stops, scope):
                self.store.update_doc(f"queue/{jid}", {"status": "denied", "reason": f"not_aus:{scope}", "updated_at": self._now_iso()})
                self._mark_card_terminal(job, "failed", "E-STOP active — not executed.")
                return "DENY"
            jtype = str(job.get("type") or "action")
            if jtype == "goal":
                return self._execute_goal_job(job, lane)
            if jtype == "heal":
                return execute_heal_job(
                    self, job, lane, is_cmd_allowed_fn=is_cmd_allowed,
                    parse_last_json_fn=_parse_last_json, is_stopped_fn=is_stopped,
                )
            return self._execute_action_job(job, stops)
        finally:
            self._release(jid, res)

    def _verify_owner_approval(self, job: dict[str, Any], canonical: dict[str, Any]) -> bool:
        """Accept `owner_approved` ONLY when backed by an `executing` card with matching `action_version`."""
        cid = str(job.get("card_id") or "").strip() if job.get("owner_approved") is True else ""
        card = self.store.get_doc(f"cards/{cid}") if (cid and is_safe_doc_id(cid)) else None
        if not isinstance(card, dict) or str(card.get("status") or "") != "executing":
            return False
        ver = str(card.get("action_version") or "").strip()
        return bool(ver) and ver == action_version(canonical)

    def _precommit_in_flight(self, jid: str, job: dict[str, Any], *, mark_card: bool = False) -> bool:
        try:
            self.store.update_doc(f"queue/{jid}", {"in_flight": True, "updated_at": self._now_iso()})
            job["in_flight"] = True
            return True
        except StoreError:
            try:
                self.store.update_doc(f"queue/{jid}", {"status": "NEEDS_OWNER", "reason": "in_flight_precommit_failed", "updated_at": self._now_iso()})
            except StoreError:
                pass
            if mark_card:
                self._mark_card_terminal(job, "failed", "in_flight pre-commit failed.")
            return False

    def _execute_action_job(self, job: dict[str, Any], stops: set[str]) -> str:
        jid, scope = str(job.get("id") or ""), str(job.get("scope") or "all")
        canonical, err = validate_action(job.get("action"), mcp_safe_auto_tools=self.mcp_safe_auto_tools)
        if err or canonical is None:
            self.store.update_doc(f"queue/{jid}", {"status": "denied", "reason": f"invalid_action:{err}", "updated_at": self._now_iso()})
            self._mark_card_terminal(job, "failed", f"Invalid action: {err}")
            return "DENY"

        approved = self._verify_owner_approval(job, canonical)
        rules = [] if approved else self.store.list_col("rules")
        dec = evaluate_policy(
            canonical, stops=stops, scope=scope, owner_approved=approved, rules=rules,
            matched_rule_id=str(job.get("matched_rule_id") or ""),
            mail_context=job.get("mail_context") if isinstance(job.get("mail_context"), dict) else None,
            reason=str(job.get("reason") or ""),
            mcp_safe_auto_tools=self.mcp_safe_auto_tools, now_ts=self.clock().timestamp(),
        )
        if dec.mode == "DENY":
            self.store.update_doc(f"queue/{jid}", {"status": "denied", "reason": dec.reason, "updated_at": self._now_iso()})
            self._mark_card_terminal(job, "failed", dec.reason)
            return "DENY"
        if dec.mode == "CARD":
            cid = self._create_fallback_card(job, canonical, dec.reason)
            self.store.update_doc(f"queue/{jid}", {"status": "NEEDS_OWNER", "card_id": cid, "reason": dec.reason, "updated_at": self._now_iso()})
            return "NEEDS_OWNER"

        rm = canonical["retry_mode"]
        if rm == "no_auto_retry" and not self._precommit_in_flight(jid, job, mark_card=True):
            return "NEEDS_OWNER"

        try:
            ares = execute_action(
                canonical, store=self.store, connectors=self.connectors, mode=dec.mode, now_iso=self._now_iso(),
                mcp_safe_auto_tools=self.mcp_safe_auto_tools,
            )
        except Exception as exc:
            return self._handle_exec_failure(job, rm, str(exc))

        if not ares.ok:
            return self._handle_exec_failure(job, rm, ares.summary)

        now_s = self._now_iso()
        if dec.mode == "AUTO" and dec.rule_id:
            self._bump_rule_hit(dec.rule_id, now_s)
        self.store.update_doc(f"queue/{jid}", {"status": "GREEN", "in_flight": False, "summary": ares.summary[:240], "updated_at": now_s})
        self._mark_card_terminal(job, "done", ares.summary, ares.receipt_url)
        return "GREEN"

    def _bump_rule_hit(self, rule_id: str, now_s: str) -> None:
        try:
            doc = self.store.get_doc(f"rules/{rule_id}")
            if isinstance(doc, dict):
                self.store.update_doc(f"rules/{rule_id}", {"hits": int(doc.get("hits") or 0) + 1, "last_used": now_s})
        except StoreError:
            pass

    def _surface_orphan_action_failure(self, job: dict[str, Any], outcome: str, summary: str, now_s: str) -> None:
        """Never let a cardless AUTO action die silently in queue/: surface onto its source goal if present."""
        if str(job.get("card_id") or "").strip():
            return
        gid = str(job.get("goal_id") or job.get("source") or "").strip()
        if gid and is_safe_doc_id(gid) and self.store.get_doc(f"goals/{gid}") is not None:
            sync_goal_outcome(
                self.store, gid, outcome=outcome,
                summary=f"Action {job.get('id')}: {summary}"[:240],
                job_id=str(job.get("id") or ""), now_iso=now_s, resolve_red=False,
            )

    def _handle_exec_failure(self, job: dict[str, Any], retry_mode: str, summary: str) -> str:
        jid, now_s, att = str(job.get("id") or ""), self._now_iso(), int(job.get("attempt") or 0)
        if bool(job.get("in_flight")):
            self.store.update_doc(f"queue/{jid}", {"status": "NEEDS_OWNER", "reason": f"failed_in_flight:{summary[:180]}", "updated_at": now_s})
            self._mark_card_terminal(job, "failed", f"Error during execution (in_flight): {summary[:180]}")
            self._surface_orphan_action_failure(job, "NEEDS_OWNER", f"failed_in_flight:{summary}", now_s)
            self.store.notify(f"Aborted (in_flight): {jid}", summary[:200])
            return "NEEDS_OWNER"
        if retry_mode == "safe_auto" and att < MAX_SAFE_RETRIES:
            backoff = iso_utc(self.clock() + timedelta(seconds=60 * (att + 1)))
            self.store.update_doc(f"queue/{jid}", {"status": "queued", "attempt": att + 1, "lease_until": "", "run_at": backoff, "reason": f"retry:{summary[:180]}", "updated_at": now_s})
            return "RETRY"
        self.store.update_doc(f"queue/{jid}", {"status": "RED", "in_flight": False, "reason": summary[:240], "updated_at": now_s})
        self._mark_card_terminal(job, "failed", summary[:240])
        self._surface_orphan_action_failure(job, "RED", summary, now_s)
        self.store.notify(f"Error (RED): {jid}", summary[:200])
        return "RED"

    def _execute_goal_job(self, job: dict[str, Any], lane: str) -> str:
        jid = str(job.get("id") or "")
        gid = str(job.get("goal_id") or "").strip()
        argv = list(job.get("cmd") or [])
        if not is_cmd_allowed(argv, self.allowed_prefixes):
            now_s = self._now_iso()
            self.store.update_doc(f"queue/{jid}", {"status": "denied", "reason": "disallowed_cmd", "updated_at": now_s})
            if gid:
                sync_goal_outcome(self.store, gid, outcome="RED", summary="Command not allowed (allowed_cmd_prefixes).", job_id=jid, now_iso=now_s)
            return "DENY"
        rm = str(job.get("retry_mode") or "no_auto_retry")
        if rm == "no_auto_retry" and not self._precommit_in_flight(jid, job):
            return "NEEDS_OWNER"
        rc, out, err = self._run_subprocess(jid, argv, job, lane)
        if rc == 130 and err == "not_aus_aborted":
            self.store.update_doc(f"queue/{jid}", {"status": "denied", "in_flight": False, "reason": "not_aus_aborted", "updated_at": self._now_iso()})
            return "DENY"
        parsed = _parse_last_json(out)
        outcome = str(parsed.get("outcome") or "").upper()
        summary = str(parsed.get("summary") or err or f"rc={rc}")[:240]
        if rc != 0 or outcome not in VALID_OUTCOMES:
            res = self._handle_exec_failure(job, rm, summary)
            if gid and res in ("RED", "NEEDS_OWNER"):
                sync_goal_outcome(self.store, gid, outcome=res, summary=summary, job_id=jid, now_iso=self._now_iso())
            if gid and res == "RED":
                maybe_enqueue_heal(self, job, error_summary=summary, stderr_tail=err)
            return res
        now_s = self._now_iso()
        self.store.update_doc(f"queue/{jid}", {"status": outcome, "in_flight": False, "summary": summary, "updated_at": now_s})
        if gid:
            sync_goal_outcome(self.store, gid, outcome=outcome, summary=summary, job_id=jid, now_iso=now_s, resolve_red=(outcome in ("GREEN", "NEEDS_OWNER")))
        if outcome == "RED":
            healed = maybe_enqueue_heal(self, job, error_summary=summary, stderr_tail=err) if gid else None
            if not healed:
                self.store.notify(f"Goal RED: {jid}", summary)
        return outcome

    @staticmethod
    def _kill_pg(proc: subprocess.Popen[str]) -> None:
        for sig in (signal.SIGTERM, signal.SIGKILL):
            try:
                os.killpg(proc.pid, sig)
                proc.wait(timeout=5 if sig == signal.SIGTERM else 1)
                return
            except Exception:
                pass

    def _run_subprocess(self, jid: str, argv: list[str], job: dict[str, Any], lane: str) -> tuple[int, str, str]:
        timeout_s, scope = int(job.get("timeout_s") or LANE_TIMEOUT_S.get(lane, 90)), str(job.get("scope") or "all")
        env = dict(os.environ, OCTO_JOB_JSON=json.dumps(job, ensure_ascii=False))
        try:
            proc = subprocess.Popen(argv, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, start_new_session=True)
        except OSError as exc:
            return 127, "", str(exc)
        hb_stop, aborted = threading.Event(), {"stop": False}

        def _hb() -> None:
            tick, last_hb = min(1.0, max(0.05, float(self.heartbeat_s))), time.monotonic()
            while not hb_stop.wait(tick) and proc.poll() is None:
                if is_stopped(self._read_stops(), scope):
                    aborted["stop"] = True
                    self._kill_pg(proc)
                    return
                if (time.monotonic() - last_hb) >= self.heartbeat_s:
                    last_hb = time.monotonic()
                    try:
                        self.store.update_doc(f"queue/{jid}", {"lease_until": iso_utc(self.clock() + timedelta(seconds=self.lease_ttl_s)), "updated_at": self._now_iso()})
                    except StoreError:
                        pass

        t = threading.Thread(target=_hb, daemon=True)
        t.start()
        try:
            out, err = proc.communicate(timeout=timeout_s)
            return (130, "", "not_aus_aborted") if aborted["stop"] else (proc.returncode, out, err)
        except subprocess.TimeoutExpired:
            self._kill_pg(proc)
            return 124, "", f"timeout_after_{timeout_s}s"
        finally:
            hb_stop.set()
            t.join(timeout=1.0)
            for pipe in (proc.stdout, proc.stderr):
                try:
                    if pipe:
                        pipe.close()
                except Exception:
                    pass

    def ensure_scheduled_jobs(self) -> list[str]:
        """Enqueue due interval jobs AND wall-clock daily slot jobs (e.g. 07:30 Europe/Berlin)."""
        stops = self._read_stops()
        if is_stopped(stops, "all"):
            return []
        enqueued: list[str] = []
        now_dt = self.clock()
        static_scheds = [sp for sp in list(self.cfg.get("schedules") or []) if isinstance(sp, dict)]
        seen_names = {str(sp.get("name") or "") for sp in static_scheds if sp.get("name")}
        for sp in static_scheds + iter_goal_schedules(self.store, seen_names):
            scope = str(sp.get("scope") or "all")
            if is_stopped(stops, scope):
                continue
            wdays = sp.get("weekdays")
            if sp.get("daily_at"):
                tz = ZoneInfo(str(sp.get("tz") or "Europe/Berlin"))
                local = now_dt.astimezone(tz)
                if isinstance(wdays, list) and wdays and local.weekday() not in wdays:
                    continue
                hh, mm = (int(x) for x in str(sp["daily_at"]).split(":", 1))
                if (local.hour, local.minute) < (hh, mm):
                    continue
                key = f"{sp['name']}-{local.strftime('%Y-%m-%d')}"
                if self.store.get_doc(f"queue/{key}") is None:
                    self.enqueue_job({**sp, "idempotency_key": key, "run_at": self._now_iso()}, overwrite=False)
                    enqueued.append(key)
            elif sp.get("interval_s"):
                if isinstance(wdays, list) and wdays:
                    if now_dt.astimezone(ZoneInfo(str(sp.get("tz") or "Europe/Berlin"))).weekday() not in wdays:
                        continue
                key = f"per-{sp['name']}"
                prev = self.store.get_doc(f"queue/{key}")
                if isinstance(prev, dict) and prev.get("status") in ("queued", "running"):
                    continue
                prev_ts = parse_iso((prev or {}).get("updated_at"))
                if prev_ts is not None and (now_dt - prev_ts).total_seconds() < max(30, int(sp["interval_s"])):
                    continue
                self.enqueue_job({**sp, "idempotency_key": key, "run_at": self._now_iso()}, overwrite=True)
                enqueued.append(key)
        return enqueued

    def publish_health(self) -> bool:
        try:
            now_dt = self.clock()
            running = self.store.list_col("queue", "status=running")
            queued_all = self.store.list_col("queue", "status=queued")
            due_q = [j for j in queued_all if (parse_iso(j.get("run_at")) or now_dt) <= now_dt]
            red_count, all_red = collect_red_health(self.store)
            self.store.update_doc("system/health", {
                "updated_at": self._now_iso(), "running_count": len(running),
                "queued_count": len(due_q), "scheduled_count": len(queued_all) - len(due_q),
                "red_count": red_count, "red_items": all_red,
            })
            return True
        except StoreError:
            return False

    def _gc_col(self, col: str, ts_field: str, cutoff: str, can_delete, *, page_size: int = 50, max_delete: int = 50, max_pages: int = 10) -> int:
        deleted, cursor = 0, ""
        for _ in range(max_pages):
            if deleted >= max_delete:
                break
            filters = (f"{ts_field}>{cursor}", f"{ts_field}<{cutoff}") if cursor else (f"{ts_field}<{cutoff}",)
            rows = self.store.list_col(col, *filters, limit=page_size)
            if not rows:
                break
            last_ts = ""
            for d in rows:
                ts = str(d.get(ts_field) or "")
                if ts > last_ts:
                    last_ts = ts
                if deleted < max_delete and can_delete(d):
                    self.store.delete_doc(f"{col}/{d['id']}")
                    deleted += 1
            if len(rows) < page_size or not last_ts or last_ts <= cursor:
                break
            cursor = last_ts
        return deleted

    def _queue_doc_deletable(self, d: dict[str, Any]) -> bool:
        jid = str(d.get("id") or "")
        if not jid or jid.startswith("per-"):
            return False
        st = str(d.get("status") or "")
        if st in ("GREEN", "denied"):
            return True
        if st == "NEEDS_OWNER":
            if d.get("resolved_by"):
                return True
            cid = str(d.get("card_id") or "").strip()
            if cid and is_safe_doc_id(cid):
                card = self.store.get_doc(f"cards/{cid}")
                return card is None or str(card.get("status") or "") in ("done", "rejected", "failed")
        return False

    def gc_old_docs(self, *, force: bool = False, retention_days: int = 30) -> dict[str, int]:
        now_m = time.monotonic()
        if not force and (now_m - self._last_gc_mono) < GC_INTERVAL_S:
            return {"queue": 0, "activity": 0, "cards": 0}
        cutoff = iso_utc(self.clock() - timedelta(days=retention_days))
        counts = {"queue": 0, "activity": 0, "cards": 0}
        try:
            counts["queue"] = self._gc_col("queue", "updated_at", cutoff, self._queue_doc_deletable)
            counts["activity"] = self._gc_col("activity", "ts", cutoff, lambda d: bool(d.get("id")))
            counts["cards"] = self._gc_col("cards", "updated_at", cutoff, lambda d: str(d.get("status") or "") in ("done", "rejected"))
            self._last_gc_mono = now_m
        except StoreError:
            pass
        return counts

    def step_lane(self, lane: str) -> str | None:
        job = self.claim_next(lane)
        if not job:
            return None
        res = self.execute_job(job, lane)
        self.publish_health()
        return res

    def publish_inventory(self, *, force: bool = False) -> bool:
        if not self.inventory_collector:
            return False
        now_m = time.monotonic()
        if not force and (now_m - self._last_inv_mono) < INVENTORY_INTERVAL_S:
            return False
        try:
            inv = self.inventory_collector()
            if isinstance(inv, dict):
                self.store.set_doc("system/inventory", inv)
                self._last_inv_mono = now_m
                return True
        except Exception:
            pass
        return False

    def run_once(self) -> dict[str, Any]:
        reaped = self.reap_expired_leases()
        scheduled = self.ensure_scheduled_jobs()
        out = {"reaped": reaped, "scheduled": scheduled, "fast": self.step_lane("fast"), "slow": self.step_lane("slow")}
        self.publish_health()
        self.publish_inventory(force=True)
        return out

    def run_daemon(self) -> int:
        signal.signal(signal.SIGTERM, lambda *_: self._stop.set())
        signal.signal(signal.SIGINT, lambda *_: self._stop.set())

        def _loop(lane: str) -> None:
            while not self._stop.is_set():
                try:
                    if not self.step_lane(lane):
                        self._stop.wait(POLL_INTERVAL_S[lane])
                except Exception as exc:
                    print(f"[octo_worker/{lane}] err: {exc}", file=sys.stderr)
                    self._stop.wait(POLL_INTERVAL_S[lane])

        threads = [threading.Thread(target=_loop, args=(ln,), daemon=True) for ln in ("fast", "slow")]
        for t in threads:
            t.start()
        while not self._stop.is_set():
            try:
                self.reap_expired_leases()
                self.ensure_scheduled_jobs()
                self.publish_health()
                self.publish_inventory()
                self.gc_old_docs()
            except Exception as exc:
                print(f"[octo_worker/reaper] err: {exc}", file=sys.stderr)
            self._stop.wait(REAPER_INTERVAL_S)
        for t in threads:
            t.join(timeout=5.0)
        return 0


def _parse_last_json(out: str) -> dict[str, Any]:
    for line in reversed((out or "").splitlines()):
        s = line.strip()
        if s.startswith("{") and s.endswith("}"):
            try:
                val = json.loads(s)
                if isinstance(val, dict):
                    return val
            except Exception:
                pass
    return {}


def main() -> int:
    ap = argparse.ArgumentParser(description="Octo Slim 2-lane queue worker")
    ap.add_argument("--once", action="store_true")
    args = ap.parse_args()
    store = OctoStore()
    from octo_mcp import build_mcp_registry
    from octo_preflight import collect_live_inventory
    from octo_store import load_config
    cfg_path = os.environ.get("OCTO_CONFIG", "~/.config/octo/config.json")
    conns = ActionConnectors(mcp=build_mcp_registry(store.cfg, config_path=cfg_path))
    worker = SlimWorker(
        store, store.cfg.get("worker") or {}, connectors=conns,
        inventory_collector=lambda: collect_live_inventory(load_config(cfg_path), store=store),
    )
    if args.once:
        print(json.dumps(worker.run_once(), ensure_ascii=False))
        return 0
    return worker.run_daemon()


if __name__ == "__main__":
    raise SystemExit(main())
