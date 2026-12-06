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
GOAL_STATES = ("DONE", "RUNNING", "STUCK", "NEEDS_OWNER")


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
            or s.get("active") is False
            or str(s.get("status") or "").lower() in ("aufgehoben", "inactive", "done")
        ):
            continue
        name = str(s.get("name") or "").strip().lower()
        if name:
            names.add(name)
        for extra_k in ("scope", "arm"):
            val = str(s.get(extra_k) or "").strip().lower()
            if val:
                names.add(val)
        raw_id = str(s.get("id") or "").strip().lower()
        if raw_id:
            names.add(raw_id)
            base_id = re.sub(r"-\d{4}-\d{2}-\d{2}.*$", "", raw_id).strip()
            if base_id:
                names.add(base_id)
    return names


def is_stopped(stops: set[str], scope: str = "all") -> bool:
    if {"all", "alle", "global", "octo"} & stops:
        return True
    sc = (scope or "").strip().lower()
    return bool(sc and sc != "all" and sc in stops)


def decide(
    job_key: str,
    action_class: str,
    autonomy_state: dict[str, Any] | None = None,
    job_max_stage: dict[str, int] | None = None,
    stops: set[str] | None = None,
    scope: str | None = None,
    *,
    has_explicit_rule: bool = False,
    retry_mode: str = "safe_auto",
) -> Decision:
    """Canonical 4-step Policy Gate: returns AUTO, CARD, or DENY in strict priority order.

    1. Emergency stop active -> DENY
    2. Hard action class (`external`, `destructive`) OR `no_auto_retry` -> ALWAYS 1-click CARD
    3. `safe_auto` AND (`self_heal` OR `reversible` with explicit owner-confirmed rule in Firestore `rules/*`) -> AUTO
    4. Everything else -> 1-click CARD
    """
    if is_stopped(stops or set(), scope or job_key) or is_stopped(stops or set(), job_key):
        return Decision("DENY", f"emergency_stop:{scope or job_key}")
    ac = (action_class or "external").strip().lower()
    rm = (retry_mode or "no_auto_retry").strip().lower()
    if ac not in VALID_ACTION_CLASSES:
        return Decision("CARD", f"unknown_action_class:{ac}")
    if ac in ("external", "destructive"):
        return Decision("CARD", f"hard_class_limit:{ac}")
    if rm == "no_auto_retry":
        return Decision("CARD", "retry_mode:no_auto_retry")
    if rm != "safe_auto":
        return Decision("CARD", f"unknown_retry_mode:{rm}")
    if ac == "self_heal":
        return Decision("AUTO", "internal_self_heal")
    if has_explicit_rule and ac == "reversible":
        return Decision("AUTO", "explicit_owner_rule")
    return Decision("CARD", "human_in_loop:no_auto_rule")


RECLAIMABLE_ACTION_CLASSES = frozenset({"self_heal", "reversible"})
DEFAULT_CLAIM_RECLAIM_S = 900.0  # 15 min


def _is_pid_alive(pid: int) -> bool:
    """Return True if process `pid` exists (fail-closed: PermissionError counts as alive)."""
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return True


class EffectLedger:
    """Two-phase atomic local idempotency store (claimed -> done | released) + append-only event ledger."""

    def __init__(self, base_dir: pathlib.Path, reclaim_after_s: float = DEFAULT_CLAIM_RECLAIM_S):
        self.base_dir = base_dir
        self.effects_dir = base_dir / "effects"
        self.events_file = base_dir / "events.jsonl"
        self.reclaim_after_s = float(reclaim_after_s)

    def _target(self, idempotency_key: str) -> pathlib.Path:
        digest = hashlib.sha256(idempotency_key.encode("utf-8")).hexdigest()[:32]
        return self.effects_dir / f"{digest}.json"

    def _try_reclaim_stale_claim(self, target: pathlib.Path, idempotency_key: str) -> bool:
        """Safely reclaim an orphaned claim ONLY if ALL conditions hold:
        1. status == 'claimed' (NEVER reclaim 'done')
        2. action_class in ('self_heal', 'reversible') (NEVER reclaim 'external' / 'destructive' / unknown)
        3. claim age >= reclaim_after_s
        4. recorded PID is dead (if present; live process is NEVER reclaimed)
        Protected by StateFileLock to avoid concurrent double-reclaim races.
        """
        lock_path = self.effects_dir / ".reclaim.lock"
        try:
            with StateFileLock(lock_path, timeout_s=2.0):
                if not target.exists():
                    return True
                try:
                    data = json.loads(target.read_text(encoding="utf-8"))
                except Exception:
                    return False  # Fail-closed on corrupt/unreadable claim file
                if not isinstance(data, dict):
                    return False
                if data.get("status") != "claimed":
                    return False
                meta = data.get("meta") if isinstance(data.get("meta"), dict) else {}
                ac = str(meta.get("action_class") or "").strip().lower()
                if ac not in RECLAIMABLE_ACTION_CLASSES:
                    return False
                claimed_epoch = data.get("claimed_epoch")
                if not isinstance(claimed_epoch, bool) and isinstance(claimed_epoch, (int, float)):
                    age_s = time.time() - float(claimed_epoch)
                else:
                    try:
                        age_s = time.time() - target.stat().st_mtime
                    except OSError:
                        return False
                if age_s < self.reclaim_after_s:
                    return False
                pid = data.get("pid")
                if pid is not None:
                    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0 or _is_pid_alive(pid):
                        return False
                target.unlink()
                self.append_event("effect_reclaimed", {
                    "key": idempotency_key,
                    "action_class": ac,
                    "dead_pid": pid,
                    "age_s": round(age_s, 1),
                })
                return True
        except Exception:
            return False

    def claim_effect(self, idempotency_key: str, meta: dict[str, Any] | None = None) -> bool:
        """Atomically claim an idempotency key (O_CREAT|O_EXCL). Returns False if already claimed/done."""
        self.effects_dir.mkdir(parents=True, exist_ok=True)
        target = self._target(idempotency_key)
        payload = json.dumps(
            {
                "key": idempotency_key,
                "status": "claimed",
                "claimed_at": now_iso(),
                "claimed_epoch": time.time(),
                "pid": os.getpid(),
                "meta": meta or {},
            },
            ensure_ascii=False,
        ) + "\n"
        for attempt in range(2):
            try:
                fd = os.open(str(target), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
                break
            except FileExistsError:
                if attempt == 0 and self._try_reclaim_stale_claim(target, idempotency_key):
                    continue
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
                    self._fh.close()
                    self._fh = None
                    raise TimeoutError(f"Could not acquire lock {self.lock_path} within {self.timeout_s}s")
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
    if not ledger.claim_effect(idempotency_key, {**(meta or {}), "job_key": job_key, "action_class": action_class}):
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
    max_stage: int = 2,
    routine_target: int = 5,
) -> tuple[dict[str, Any], bool, bool]:
    """Pure audit-counter update for rule-based autonomy (no artificial 5/5 stage-promotion theater).

    Separates `verifier_green` (automated health checks) from `human_approved` / `new_situation`
    (owner decisions & explicit rules). Always returns `(updated_entry, False, False)`.
    """
    entry = dict(state.get(job_key) or {
        "mode": "one_click",
        "human_clean": 0,
        "verifier_green": 0,
        "learned_rules": 0,
    })
    entry.setdefault("human_clean", int(entry.get("golden_tests") or 0))
    entry.setdefault("verifier_green", 0)
    entry.setdefault("learned_rules", 0)
    # Clean legacy stage/streak decoration if present
    entry.pop("stage", None)
    entry.pop("streak", None)
    entry.pop("max_stage", None)
    entry.pop("golden_tests", None)

    if event_type == "verifier_green":
        entry["verifier_green"] = int(entry.get("verifier_green") or 0) + 1
    elif event_type == "new_situation":
        entry["learned_rules"] = int(entry.get("learned_rules") or 0) + 1
    elif event_type == "human_approved":
        entry["human_clean"] = int(entry.get("human_clean") or 0) + 1
        entry["clean_streak"] = int(entry.get("clean_streak") or 0) + 1
    elif event_type == "human_corrected":
        entry["human_corrected"] = int(entry.get("human_corrected") or 0) + 1
        entry["clean_streak"] = 0
        entry["last_correction_at"] = now_iso()

    entry.setdefault("human_corrected", 0)
    entry.setdefault("clean_streak", 0)
    entry["mode"] = "rule_autopilot" if int(entry.get("learned_rules") or 0) > 0 else "one_click"
    entry["eligible_for_autopilot"] = (
        entry["mode"] == "one_click"
        and int(max_stage) >= 3
        and int(entry.get("clean_streak") or 0) >= max(1, int(routine_target))
    )
    entry["updated_at"] = now_iso()
    state[job_key] = entry
    return entry, False, False


def parse_goal_check_result(rc: int, out_full: str) -> dict[str, Any]:
    """Parse a goal verifier result into the canonical 4-state JSON contract.

    Requires structured JSON (on the last non-empty line or full stdout) with
    `state` in (`DONE`, `RUNNING`, `STUCK`, `NEEDS_OWNER`), optional
    `blocking` (bool), `reason_code`, `summary`, `last_progress_at`,
    `owner_action` (`{label, url}`).

    Fail-closed: non-JSON or malformed output ALWAYS returns `STUCK`
    (`reason_code="invalid_check_contract"`, `structured=False`) — never
    silently trusts legacy exit codes.
    """
    raw = str(out_full or "").strip()
    non_empty = [ln.strip() for ln in raw.splitlines() if ln.strip()]

    parsed: dict[str, Any] | None = None
    candidates = []
    if non_empty:
        candidates.append(non_empty[-1])
    if raw and raw != (non_empty[-1] if non_empty else ""):
        candidates.append(raw)
    for cand in candidates:
        if not cand.startswith("{"):
            continue
        try:
            obj = json.loads(cand)
        except Exception:
            continue
        if isinstance(obj, dict) and str(obj.get("state") or "").upper() in GOAL_STATES:
            parsed = obj
            break

    if parsed is not None:
        state = str(parsed["state"]).upper()
        default_blocking = state == "NEEDS_OWNER"
        blocking = bool(parsed["blocking"]) if "blocking" in parsed else default_blocking
        if state in ("DONE", "RUNNING"):
            blocking = False
        reason_code = re.sub(r"[^a-zA-Z0-9._-]", "_", str(parsed.get("reason_code") or state.lower()))[:64]
        summary = str(parsed.get("summary") or "").strip()
        if not summary:
            # Prefer non-JSON preamble line if present
            text_lines = [ln for ln in non_empty if not ln.startswith("{")]
            summary = text_lines[0] if text_lines else f"{state} ({reason_code})"
        owner_action = parsed.get("owner_action") if isinstance(parsed.get("owner_action"), dict) else {}
        return {
            "state": state,
            "blocking": blocking,
            "reason_code": reason_code,
            "summary": summary[:220],
            "last_progress_at": str(parsed.get("last_progress_at") or "").strip()[:40],
            "owner_action": {
                "label": str(owner_action.get("label") or "").strip()[:120],
                "url": str(owner_action.get("url") or "").strip()[:400],
            } if owner_action else {},
            "structured": True,
        }

    # Fail-closed: legacy non-JSON output or crash tracebacks never fake DONE/RUNNING
    first_line = non_empty[0] if non_empty else f"rc={rc}"
    summary = f"Non-JSON verifier output (rc={rc}): {first_line}"[:220]
    return {
        "state": "STUCK",
        "blocking": False,
        "reason_code": "invalid_check_contract",
        "summary": summary,
        "last_progress_at": "",
        "owner_action": {},
        "structured": False,
    }


_OWNER_JARGON_PATTERNS = (
    (re.compile(r"\[sha:[0-9a-f]{7,40}\]", re.IGNORECASE), ""),
    (re.compile(r"\b(?:rc|exit[ _]?code)\s*=\s*-?\d+\b", re.IGNORECASE), ""),
    (re.compile(r"\btimeout_after_(\d+)s\b", re.IGNORECASE), r"Zeitlimit (\1 Sek.) überschritten"),
    (re.compile(r"\blease_expired(?:_in_flight)?\b", re.IGNORECASE), "Lauf abgebrochen oder hängengeblieben"),
    (re.compile(r"(?:^|\s)(?:~/|/home/|/usr/|/var/|/tmp/)[^\s,;:)]+"), " (internes Skript)"),
    (re.compile(r"\b(?:chmod|chown|systemctl|journalctl|git\s+(?:commit|push|reset|checkout|status))\b[^\n;]*", re.IGNORECASE), "(interner Schritt)"),
)


def sanitize_owner_text(text: str, *, max_len: int = 420) -> str:
    """Strip terminal commands, VM paths, exit codes, and git SHAs before crossing the owner boundary."""
    s = str(text or "").strip()
    if not s:
        return ""
    for pat, repl in _OWNER_JARGON_PATTERNS:
        s = pat.sub(repl, s)
    s = re.sub(r"\(\s*\)", "", s)
    s = re.sub(r"[ \t]{2,}", " ", s)
    s = re.sub(r"\n{3,}", "\n\n", s).strip()
    return truncate_at_word(s, max_len) if len(s) > max_len else s


def is_autofix_managed_scope(scope: str, workspace_dir: pathlib.Path | str | None) -> bool:
    """Return True iff `scope` is a valid Goal slug inside a git-backed workspace (`goals/<scope>/` + `.git`)."""
    sc = str(scope or "").strip()
    if not sc or sc.lower() in ("all", "brain", "octo", "system") or not VALID_SLUG_RE.fullmatch(sc):
        return False
    if not workspace_dir:
        return False
    try:
        ws = pathlib.Path(workspace_dir).expanduser()
        return (ws / ".git").exists() and (ws / "goals" / sc).is_dir()
    except OSError:
        return False


def format_owner_escalation(
    *,
    scope: str,
    impact: str,
    tried: str,
    decision: str,
    action_url: str = "",
    action_label: str = "",
) -> str:
    """Universal 3-block business-language owner escalation (zero dev jargon, zero VM commands)."""
    clean_scope = str(scope or "System").strip() or "System"
    clean_impact = sanitize_owner_text(impact, max_len=480) or "Ein automatischer Ablauf ist blockiert."
    clean_tried = sanitize_owner_text(tried, max_len=360) or "Automatische Prüfung und Wiederholung wurden durchgeführt."
    clean_decision = sanitize_owner_text(decision, max_len=480) or "Bitte per 1-Klick entscheiden oder kurz Richtung vorgeben."
    parts = [
        f"**Was fehlt fürs Geschäft ({clean_scope}):**\n{clean_impact}",
        f"**Was bereits probiert wurde:**\n{clean_tried}",
        f"**Deine 1-Klick-Entscheidung:**\n{clean_decision}",
    ]
    url = str(action_url or "").strip()
    if url.startswith(("https://", "http://")):
        lbl = sanitize_owner_text(action_label or url, max_len=100) or url
        parts.append(f"**Direktlink:** [{lbl}]({url})")
    return "\n\n".join(parts)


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


_DISMISS_ONLY_BUTTONS = frozenset({"quittieren", "verstanden", "ok", "gesehen"})


def is_dismiss_only_card(card: dict[str, Any]) -> bool:
    """Return True if a card has only acknowledge/dismiss buttons (never an actionable 1-click approval or STUCK card)."""
    karte = card.get("karte") if isinstance(card.get("karte"), dict) else {}
    if card.get("no_dismiss") or karte.get("no_dismiss") or card.get("stuck_goal"):
        return False
    if karte.get("button_actions") or card.get("button_actions") or karte.get("draft"):
        return False
    btns = karte.get("knoepfe")
    if not isinstance(btns, list) or not btns:
        return False
    norm = [str(b or "").strip().lower() for b in btns if str(b or "").strip()]
    return bool(norm) and all(b in _DISMISS_ONLY_BUTTONS for b in norm)


def _parse_iso_utc(raw: Any) -> datetime | None:
    s = str(raw or "").strip()
    if not s:
        return None
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def post_chat_escalation(
    store: Any,
    doc_id: str,
    *,
    thread_id: str,
    thema: str,
    arm: str,
    body: str,
    source: str,
    queue_job_id: str,
    now_s: str,
    started_at: str | None = None,
) -> bool:
    """Post an idempotent blocker escalation into Firestore `chat/` instead of a dismiss-only board card."""
    clean_doc_id = re.sub(r"[^A-Za-z0-9_.-]+", "-", doc_id).strip("-")[:100] or "esc"
    ex = store.get_doc(f"chat/{clean_doc_id}")
    if isinstance(ex, dict):
        if not ex.get("archived"):
            if started_at is not None:
                return store.update_doc(
                    f"chat/{clean_doc_id}",
                    {"antwort": body[:3500], "zeit": now_s, "antwort_zeit": now_s},
                )
            return True
        if started_at is not None:
            q_dt, ex_dt = _parse_iso_utc(started_at), _parse_iso_utc(ex.get("erstellt") or ex.get("zeit"))
            if q_dt is not None and ex_dt is not None and q_dt <= ex_dt:
                return True
        elif str(ex.get("erstellt") or ex.get("zeit") or "")[:10] == now_s[:10]:
            return True
    return store.set_doc(f"chat/{clean_doc_id}", {
        "thread_id": thread_id[:64],
        "frage": "",
        "antwort": body[:3500],
        "arm": arm or "Brain",
        "von": "Brain",
        "card_thema": thema[:110],
        "status": "erledigt",
        "zeit": now_s,
        "antwort_zeit": now_s,
        "erstellt": now_s,
        "archived": False,
        "quelle": source,
        "queue_job_id": queue_job_id,
    })


def escalate_needs_owner_to_chat(
    store: Any, job: dict[str, Any], card: dict[str, Any], default_text: str, now_s: str,
) -> bool:
    """Route a dismiss-only NEEDS_OWNER escalation into Firestore `chat/` instead of `meldungen/`."""
    jid = str(job.get("id") or job.get("idempotency_key") or "job")
    thema = str(card.get("thema") or f"Blocker ({jid})")[:110]
    text = str((card.get("karte") or {}).get("text") or default_text).strip()
    clean_key = re.sub(r"[^A-Za-z0-9_.-]+", "-", jid).strip("-")[:70] or "job"
    return post_chat_escalation(
        store,
        f"esc-{clean_key}",
        thread_id=f"esc_{clean_key[:40]}",
        thema=thema,
        arm=str(card.get("arm") or job.get("scope") or "Brain"),
        body=f"**{thema}**\n\n{text}",
        source=str(card.get("quelle") or "queue-worker"),
        queue_job_id=jid,
        now_s=now_s,
    )


def escalate_timeout_card(store: Any, job: dict[str, Any], reason: str, now_s: str) -> bool:
    """Post/refresh a universal-format legacy timeout card in `meldungen/` (when escalate_to_chat=False)."""
    jid = str(job.get("id") or job.get("idempotency_key") or "job")
    scope, jk = str(job.get("scope") or "Octo"), str(job.get("job_key") or "job")
    cid = f"qcard-timeout-{re.sub(r'[^A-Za-z0-9_.-]+', '-', jid).strip('-')[:90] or 'job'}"
    body = format_owner_escalation(
        scope=scope,
        impact=f"Der Ablauf `{jk}` hat nach dem Zeitlimit nicht abgeschlossen ({reason}).",
        tried=f"Automatische Ausführung ({int(job.get('attempt') or 0) + 1}×) ohne Abschluss.",
        decision="Kurz im Chat vorgeben, ob ich die Ursache prüfen & beheben oder den Ablauf pausieren soll.",
    )
    karte = {"typ": "text", "text": body[:1800], "knoepfe": ["quittieren"], "warum": sanitize_owner_text(reason, max_len=160), "haengt_daran": f"Bereich {scope}"[:140]}
    ex = store.get_doc(f"meldungen/{cid}")
    if isinstance(ex, dict):
        if ex.get("status") == "offen":
            return store.update_doc(f"meldungen/{cid}", {"erstellt": now_s, "karte": karte})
        q_dt, ex_dt = _parse_iso_utc(job.get("started_at")), _parse_iso_utc(ex.get("erstellt"))
        if q_dt is not None and ex_dt is not None and q_dt <= ex_dt:
            return True
    return store.post_card(cid, {
        "arm": scope, "thema": f"Timeout-Eskalation ({scope}): {jk}"[:110], "status": "offen", "braucht": "klick",
        "erstellt": now_s, "quelle": "queue-worker", "queue_job_id": "", "ack_queue_ids": [jid], "karte": karte,
    }, allow_alarm=True)


def escalate_timeout_to_chat(store: Any, job: dict[str, Any], reason: str, now_s: str) -> bool:
    """Route a terminal queue timeout directly into Firestore `chat/` using the universal owner format."""
    jid = str(job.get("id") or job.get("idempotency_key") or "job")
    clean_jid = re.sub(r"[^A-Za-z0-9_.-]+", "-", jid).strip("-")[:90] or "job"
    scope, jk = str(job.get("scope") or "Octo"), str(job.get("job_key") or jid)
    thema = f"Entscheidung nötig ({scope}): Ablauf hängt"[:110]
    attempts = int(job.get("attempt") or 0) + 1
    body = format_owner_escalation(
        scope=scope,
        impact=f"Der Ablauf `{jk}` hat nach dem Zeitlimit nicht abgeschlossen ({reason}).",
        tried=f"Automatische Ausführung ({attempts}×) ohne Abschluss.",
        decision="Kurz vorgeben: **1)** Ich prüfe & behebe die Ursache direkt für dich oder **2)** wir pausieren den Ablauf.",
    )
    return post_chat_escalation(
        store,
        f"esc-timeout-{clean_jid}",
        thread_id=f"esc_timeout_{clean_jid[:36]}",
        thema=thema,
        arm=scope,
        body=body,
        source="queue-worker",
        queue_job_id=jid,
        now_s=now_s,
        started_at=str(job.get("started_at") or ""),
    )
