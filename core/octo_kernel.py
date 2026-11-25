#!/usr/bin/env python3
"""Octo Core Effect Kernel — canonical Policy Gate, Locking, Idempotency & Event Ledger.

Zero domain hardcoding. Every runner (octo-queue-worker, octo-chat-daemon, connectors)
routes side-effects and autonomy transitions through this module.
"""
from __future__ import annotations

import dataclasses
import fcntl
import hashlib
import json
import os
import pathlib
import re
import shlex
import time
from datetime import datetime, timezone
from typing import Any, Iterable

VALID_SLUG_RE = re.compile(r"^[a-zA-Z0-9._-]{1,64}$")
VALID_ACTION_CLASSES = ("self_heal", "reversible", "external", "destructive")


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


@dataclasses.dataclass(frozen=True)
class Decision:
    mode: str   # "AUTO" | "CARD" | "DENY"
    reason: str


class WorkerLock:
    """Non-blocking fcntl.flock guard preventing concurrent worker runs."""

    def __init__(self, lock_path: pathlib.Path):
        self.lock_path = lock_path
        self._fh = None
        self.acquired = False

    def __enter__(self) -> "WorkerLock":
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        self._fh = open(self.lock_path, "a+", encoding="utf-8")
        try:
            fcntl.flock(self._fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            self._fh.seek(0)
            self._fh.truncate()
            self._fh.write(f"{os.getpid()} {now_iso()}\n")
            self._fh.flush()
            self.acquired = True
        except BlockingIOError:
            self.acquired = False
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        if self._fh is not None:
            try:
                if self.acquired:
                    fcntl.flock(self._fh.fileno(), fcntl.LOCK_UN)
            finally:
                self._fh.close()
                self._fh = None


def active_stopps_from_docs(docs: Iterable[dict]) -> set[str]:
    names: set[str] = set()
    for s in docs:
        if not isinstance(s, dict):
            continue
        if (
            s.get("aufgehoben")
            or s.get("aktiv") is False
            or str(s.get("status") or "").lower() in ("aufgehoben", "inactive", "done")
        ):
            continue
        name = str(s.get("name") or "").strip().lower()
        if name:
            names.add(name)
    return names


def is_stopped(stops: set[str], scope: str = "all") -> bool:
    if {"all", "global", "octo"} & stops:
        return True
    sc = (scope or "").strip().lower()
    return bool(sc and sc != "all" and sc in stops)


def decide(
    job_key: str,
    action_class: str,
    autonomy_state: dict[str, Any],
    job_max_stage: dict[str, int],
    stops: set[str],
    scope: str | None = None,
    *,
    has_explicit_rule: bool = False,
) -> Decision:
    """Canonical Policy Gate: returns AUTO, CARD, or DENY in strict priority order.

    Explicit owner-confirmed reversible rules take effect immediately (click #1) without a
    5x routine counter, while hard boundaries (`external`, `destructive`) ALWAYS require 1-click.
    """
    if is_stopped(stops, scope or job_key):
        return Decision("DENY", f"emergency_stop:{scope or job_key}")
    ac = (action_class or "external").strip().lower()
    if ac not in VALID_ACTION_CLASSES:
        return Decision("CARD", f"unknown_action_class:{ac}")
    if ac in ("external", "destructive"):
        return Decision("CARD", f"hard_class_limit:{ac}")
    if ac == "self_heal":
        return Decision("AUTO", "internal_self_heal")
    if has_explicit_rule and ac == "reversible":
        return Decision("AUTO", "explicit_owner_rule")
    entry = autonomy_state.get(job_key) or {}
    stage = int(entry.get("stage") or 1)
    max_stage = int(job_max_stage.get(job_key, entry.get("max_stage") or 2))
    if stage >= 3 and max_stage >= 3 and ac == "reversible":
        return Decision("AUTO", f"stage={stage}/max={max_stage}")
    return Decision("CARD", f"human_in_loop:stage={stage}/max={max_stage}")


class EffectLedger:
    """Two-phase atomic local idempotency store (claimed -> done | released) + append-only event ledger."""

    def __init__(self, base_dir: pathlib.Path):
        self.base_dir = base_dir
        self.effects_dir = base_dir / "effects"
        self.events_file = base_dir / "events.jsonl"

    def _target(self, idempotency_key: str) -> pathlib.Path:
        digest = hashlib.sha256(idempotency_key.encode("utf-8")).hexdigest()[:32]
        return self.effects_dir / f"{digest}.json"

    def claim_effect(self, idempotency_key: str, meta: dict[str, Any] | None = None) -> bool:
        """Atomically claim an idempotency key (O_CREAT|O_EXCL). Returns False if already claimed/done."""
        self.effects_dir.mkdir(parents=True, exist_ok=True)
        target = self._target(idempotency_key)
        payload = json.dumps(
            {"key": idempotency_key, "status": "claimed", "claimed_at": now_iso(), "meta": meta or {}},
            ensure_ascii=False,
        ) + "\n"
        try:
            fd = os.open(str(target), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            return False
        try:
            os.write(fd, payload.encode("utf-8"))
        finally:
            os.close(fd)
        self.append_event("effect_claimed", {"key": idempotency_key, **(meta or {})})
        return True

    def commit_effect(self, idempotency_key: str, result: str = "ok") -> None:
        target = self._target(idempotency_key)
        try:
            data = json.loads(target.read_text(encoding="utf-8")) if target.exists() else {"key": idempotency_key}
            data["status"] = "done"
            data["done_at"] = now_iso()
            data["result"] = str(result)[:200]
            tmp = target.with_suffix(".tmp")
            tmp.write_text(json.dumps(data, ensure_ascii=False) + "\n", encoding="utf-8")
            os.replace(tmp, target)
        except Exception:
            pass
        self.append_event("effect_committed", {"key": idempotency_key, "result": str(result)[:200]})

    def release_effect(self, idempotency_key: str, error: str = "") -> None:
        """Rollback a transient claim on failure so a subsequent retry can succeed."""
        target = self._target(idempotency_key)
        try:
            if target.exists():
                target.unlink()
        except Exception:
            pass
        self.append_event("effect_released", {"key": idempotency_key, "error": str(error)[:200]})

    def append_event(self, event_type: str, payload: dict[str, Any]) -> None:
        self.base_dir.mkdir(parents=True, exist_ok=True)
        line = json.dumps({"ts": now_iso(), "type": event_type, **payload}, ensure_ascii=False) + "\n"
        with open(self.events_file, "a", encoding="utf-8") as fh:
            fh.write(line)


class StateFileLock:
    """Short blocking flock guard shared between octo-chat-daemon and octo-queue-worker for JSON state files."""

    def __init__(self, lock_path: pathlib.Path, timeout_s: float = 5.0):
        self.lock_path = lock_path
        self.timeout_s = timeout_s
        self._fh = None
        self.acquired = False

    def __enter__(self) -> "StateFileLock":
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        self._fh = open(self.lock_path, "a+", encoding="utf-8")
        deadline = time.monotonic() + self.timeout_s
        while True:
            try:
                fcntl.flock(self._fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                self.acquired = True
                return self
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    return self
                time.sleep(0.05)

    def __exit__(self, exc_type, exc, tb) -> None:
        if self._fh is not None:
            try:
                if self.acquired:
                    fcntl.flock(self._fh.fileno(), fcntl.LOCK_UN)
            finally:
                self._fh.close()
                self._fh = None


def truncate_at_word(text: str, max_len: int = 600) -> str:
    """Normalize whitespace and truncate cleanly at a word boundary (never mid-word)."""
    s = re.sub(r"\s+", " ", str(text or "").strip())
    if len(s) <= max_len:
        return s
    cut = s[: max(1, max_len - 1)]
    sp = cut.rfind(" ")
    if sp >= max_len // 2:
        cut = cut[:sp]
    return cut.rstrip(" ,;:-") + "…"


def build_job_rules_payload(rules: list[dict[str, Any]], job_policy: dict[str, Any] | None = None) -> dict[str, Any]:
    """Build canonical `system/job_rules` payload preserving BOTH configured policies and dynamic learned keys."""
    by_job: dict[str, list[dict[str, str]]] = {}
    for r in rules or []:
        if not isinstance(r, dict):
            continue
        jk = str(r.get("job") or "general").strip() or "general"
        w = str(r.get("when") or "").strip()
        t = str(r.get("then") or "").strip()
        if w and t:
            by_job.setdefault(jk, []).append({"when": w, "then": t})
    jobs_map: dict[str, Any] = {}
    for k, v in (job_policy or {}).items():
        if isinstance(v, dict):
            jobs_map[k] = {
                "auto": v.get("auto", ""),
                "click": v.get("click", ""),
                "sources": list(v.get("sources") or []),
                "learned_rules": by_job.get(k, []),
            }
    for jk, jrules in by_job.items():
        if jk not in jobs_map:
            jobs_map[jk] = {
                "auto": "Explizit vom Owner bestätigte reversible Regeln (ab Klick #1 aktiv)",
                "click": "Externe Nachrichten, Löschen, Zahlungen & neue Situationen",
                "sources": ["learned_rules.json"],
                "learned_rules": jrules,
            }
    return {"updated_at": now_iso(), "jobs": jobs_map}


def save_learned_rule_locked(
    rules_json_path: pathlib.Path,
    rules_md_path: pathlib.Path,
    job_key: str,
    when_txt: str,
    then_txt: str,
    *,
    org_name: str = "Octo",
    source: str = "",
    max_len: int = 600,
    lock_path: pathlib.Path | None = None,
) -> tuple[list[dict[str, Any]], str, str]:
    """Atomically upsert a learned rule under a shared flock (prevents chat/worker dual-writer races)."""
    w = truncate_at_word(when_txt, max_len=max_len)
    t = truncate_at_word(then_txt, max_len=max_len)
    jk = (job_key or "general").strip() or "general"
    if not w or not t:
        return [], w, t
    lp = lock_path or (rules_json_path.parent / "state.lock")
    with StateFileLock(lp):
        existing: list[dict[str, Any]] = []
        if rules_json_path.is_file():
            try:
                raw = json.loads(rules_json_path.read_text(encoding="utf-8"))
                if isinstance(raw, list):
                    existing = [
                        r for r in raw
                        if isinstance(r, dict) and r.get("when") and r.get("then")
                    ]
            except Exception:
                existing = []
        existing = [
            r for r in existing
            if not (str(r.get("job") or "general") == jk and str(r.get("when") or "").lower() == w.lower())
        ]
        rec: dict[str, Any] = {"job": jk, "when": w, "then": t, "updated_at": now_iso()}
        if source:
            rec["source"] = source
        existing.append(rec)

        rules_json_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_j = rules_json_path.with_suffix(".json.tmp")
        tmp_j.write_text(json.dumps(existing, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp_j, rules_json_path)

        header = (
            f"# Gelernte Regeln — {org_name} ({len(existing)} aktive Regeln)\n\n"
            "Strukturierte Quelle: `learned_rules.json` (kein stilles Abschneiden, Wortgrenze 600 Zeichen).\n\n"
        )
        body = "\n".join(
            f"- **[{r.get('job', 'general')}] WENN:** {r['when']} → **DANN:** {r['then']}"
            for r in existing
        ) + "\n"
        rules_md_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_m = rules_md_path.with_suffix(".md.tmp")
        tmp_m.write_text(header + body, encoding="utf-8")
        os.replace(tmp_m, rules_md_path)
    return existing, w, t


def execute_effect(
    ledger: EffectLedger,
    job_key: str,
    action_class: str,
    idempotency_key: str,
    autonomy_state: dict[str, Any],
    job_max_stage: dict[str, int],
    stops: set[str],
    fn,
    *,
    scope: str | None = None,
    owner_approved: bool = False,
    has_explicit_rule: bool = False,
    meta: dict[str, Any] | None = None,
) -> tuple[str, Any]:
    """Canonical Effect Execution Gate: Policy -> 2-Phase Idempotency -> Execute -> Commit/Rollback."""
    dec = decide(
        job_key, action_class, autonomy_state, job_max_stage, stops,
        scope=scope, has_explicit_rule=has_explicit_rule,
    )
    if dec.mode == "DENY":
        ledger.append_event("effect_denied", {"job_key": job_key, "key": idempotency_key, "reason": dec.reason})
        return "DENY", dec.reason
    if dec.mode == "CARD" and not owner_approved:
        ledger.append_event("effect_requires_card", {"job_key": job_key, "key": idempotency_key, "reason": dec.reason})
        return "CARD", dec.reason
    if not ledger.claim_effect(idempotency_key, {"job_key": job_key, "action_class": action_class, **(meta or {})}):
        return "DUPLICATE", "already_executed"
    try:
        res = fn()
        ledger.commit_effect(idempotency_key, str(res)[:200])
        return "EXECUTED", res
    except Exception as exc:
        ledger.release_effect(idempotency_key, str(exc))
        raise


def update_autonomy_state(
    state: dict[str, Any],
    job_key: str,
    event_type: str,
    max_stage: int = 3,
    routine_target: int = 5,
) -> tuple[dict[str, Any], bool, bool]:
    """Pure Earned-Autonomy state machine.

    Separates `verifier_green` (automated health checks, NEVER grants promotion)
    from `human_approved` (real owner approvals that earn Autopilot).
    Returns `(updated_entry, promo_ready, demoted)`.
    """
    entry = dict(state.get(job_key) or {
        "stage": 1,
        "streak": 0,
        "max_stage": max_stage,
        "human_clean": 0,
        "verifier_green": 0,
        "golden_tests": 0,
        "learned_rules": 0,
    })
    entry["max_stage"] = max_stage
    entry.setdefault("human_clean", int(entry.get("golden_tests") or 0))
    entry.setdefault("verifier_green", 0)
    demoted = False
    promo_ready = False

    if event_type == "verifier_green":
        entry["verifier_green"] = int(entry.get("verifier_green") or 0) + 1
    elif event_type == "new_situation":
        entry["learned_rules"] = int(entry.get("learned_rules") or 0) + 1
        entry["golden_tests"] = int(entry.get("golden_tests") or 0) + 1
    elif event_type == "human_approved":
        entry["human_clean"] = int(entry.get("human_clean") or 0) + 1
        entry["golden_tests"] = int(entry.get("golden_tests") or 0) + 1
        entry["streak"] = int(entry.get("streak") or 0) + 1
        if int(entry.get("stage") or 1) < max_stage and entry["streak"] >= routine_target:
            promo_ready = True
    else:  # human_corrected | error
        entry["golden_tests"] = int(entry.get("golden_tests") or 0) + 1
        entry["streak"] = 0
        if int(entry.get("stage") or 1) >= 3:
            entry["stage"] = 2
            demoted = True

    entry["updated_at"] = now_iso()
    state[job_key] = entry
    return entry, promo_ready, demoted


def build_promotion_card(
    job_key: str,
    entry: dict[str, Any],
    next_stage: int,
    policy_entry: dict[str, Any] | None = None,
    ts: str | None = None,
) -> dict[str, Any]:
    """Generic promotion card for ANY goal (zero hardcoded domain names)."""
    pol = policy_entry or {}
    what_changes = str(
        pol.get("auto")
        or f"Reversible Routine-Schritte für '{job_key}' laufen künftig im Autopilot (On-the-Loop)."
    )
    stays_click = str(
        pol.get("click")
        or "Externe & destruktive Aktionen bleiben IMMER 1-Klick. Bei einem Fehler erfolgt sofortige Rückstufung auf Stufe 2."
    )
    return {
        "arm": "Ops",
        "job_key": job_key,
        "thema": f"Autopilot bereit: '{job_key}' → Stufe {next_stage}",
        "status": "offen",
        "braucht": "klick",
        "signiert": True,
        "erstellt": ts or now_iso(),
        "quelle": "autonomy-promo",
        "karte": {
            "typ": "text",
            "signiert": True,
            "text": (
                f"Job '{job_key}' lief {entry.get('streak', 0)}× in Folge sauber ohne Korrektur "
                f"({entry.get('human_clean', entry.get('golden_tests', 0))} menschlich geprüfte Fälle).\n\n"
                f"Was ändert sich real nach deiner Freigabe:\n{what_changes}\n\n"
                f"Was bleibt sicher 1-Klick:\n{stays_click}"
            ),
            "knoepfe": ["ja", "nein"],
            "warum": "5/5 saubere menschlich geprüfte Routinen erreicht",
            "haengt_daran": what_changes,
        },
    }


def whitelisted_goal_argv(
    check_cmd: str,
    allowlist: list[dict[str, Any]] | None,
    goal_bin: str,
) -> list[str] | None:
    """Strict argv allowlist for goal verifiers (no substring tricks, no hardcoded slugs)."""
    s = (check_cmd or "").strip()
    if not s:
        return None
    try:
        tokens = shlex.split(s)
    except ValueError:
        return None
    if not tokens:
        return None

    # 1. Universal `octo-goal-check <valid-slug>`
    if len(tokens) == 2 and tokens[0] in (goal_bin, "octo-goal-check"):
        slug = tokens[1]
        if VALID_SLUG_RE.fullmatch(slug):
            return [goal_bin, slug]
        return None

    # 2. Exact argv matching against configured allowlist (supports optional_flags explicitly)
    norm_tokens = [os.path.expanduser(t) for t in tokens]
    for entry in (allowlist or []):
        if not isinstance(entry, dict):
            continue
        base_argv = [os.path.expanduser(str(a)) for a in (entry.get("argv") or [])]
        if not base_argv:
            continue
        if norm_tokens == base_argv:
            return base_argv
        opt_flags = {str(fl) for fl in (entry.get("optional_flags") or [])}
        if (
            opt_flags
            and len(norm_tokens) > len(base_argv)
            and norm_tokens[:len(base_argv)] == base_argv
            and all(t in opt_flags for t in norm_tokens[len(base_argv):])
        ):
            return norm_tokens
    return None


def is_lease_expired(doc: dict[str, Any], now_epoch: float | None = None) -> bool:
    """Return True if a `running` queue job's lease_until timestamp has expired."""
    lease = str(doc.get("lease_until") or "").strip()
    if not lease:
        started = str(doc.get("started_at") or "").strip()
        if not started:
            return True
        try:
            st_ts = datetime.fromisoformat(started.replace("Z", "+00:00")).timestamp()
            return (now_epoch if now_epoch is not None else time.time()) - st_ts > 600
        except ValueError:
            return True
    try:
        le_ts = datetime.fromisoformat(lease.replace("Z", "+00:00")).timestamp()
        return (now_epoch if now_epoch is not None else time.time()) >= le_ts
    except ValueError:
        return True
