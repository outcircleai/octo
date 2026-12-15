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
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable

VALID_SLUG_RE = re.compile(r"^[a-zA-Z0-9._-]{1,64}$")
SAFE_DOC_ID_RE = re.compile(r"^[a-zA-Z0-9._-]{1,128}$")
GLOBAL_STOP_TOKENS = frozenset({"all", "alle", "global", "octo"})
FLAP_WINDOW_RUNS = 5
FLAP_MIN_REDS = 3
VALID_ACTION_CLASSES = ("self_heal", "reversible", "external", "destructive")
VALID_AUTONOMY_MODES = ("one_click", "autonomous_reversible")
GOAL_STATES = ("DONE", "RUNNING", "STUCK", "NEEDS_OWNER")


def is_safe_doc_id(raw: Any) -> bool:
    """Validate a single Firestore document ID segment (rejects ., .., /, whitespace, traversal)."""
    if not isinstance(raw, str):
        return False
    return bool(raw and raw not in (".", "..") and ".." not in raw and "/" not in raw and SAFE_DOC_ID_RE.fullmatch(raw))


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
    if GLOBAL_STOP_TOKENS & stops:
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
       (invariant even for Stage-3 `autonomous_reversible` goals or explicit rules)
    3. `safe_auto` AND (`self_heal` OR `reversible` with explicit owner-confirmed rule in Firestore `rules/*`) -> AUTO
       (Stage-3 goals opt into autonomous reversible execution via owner-confirmed rules in `rules/*`)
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
        jk = str(r.get("job") or r.get("job_key") or "general").strip() or "general"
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
                "sources": ["firestore:rules/*"],
                "learned_rules": jrules,
            }
    return {"updated_at": now_iso(), "jobs": jobs_map}


def learned_rule_doc_id(job_key: str, when_txt: str) -> str:
    """Deterministic per-rule Firestore document ID (`rules/<job_slug>-<hash10>`).

    Keyed by `(job_key, when)` so multiple rules for the same `job_key` never overwrite each other.
    """
    jk = (job_key or "general").strip() or "general"
    w = str(when_txt or "").strip()
    slug = re.sub(r"[^a-z0-9_-]+", "-", jk.lower()).strip("-")[:32] or "general"
    sig = hashlib.sha256(f"{jk.lower()}|{w.lower()}".encode("utf-8")).hexdigest()[:10]
    return f"{slug}-{sig}"


def merge_learned_rules(
    rule_docs: Iterable[dict[str, Any]] | None,
    legacy_rules: Iterable[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Normalize and deduplicate active learned rules with Firestore `rules/*` taking precedence.

    Deactivated docs (`active: False`) in canonical `rules/*` tombstoned over legacy `system/learned_rules`
    so a deactivated rule is never resurrected.
    """
    merged: dict[tuple[str, str], dict[str, Any]] = {}
    for r in (legacy_rules or ()):
        if not isinstance(r, dict) or r.get("active", True) is False:
            continue
        jk = str(r.get("job") or r.get("job_key") or "general").strip() or "general"
        w = str(r.get("when") or "").strip()
        t = str(r.get("then") or "").strip()
        if not w or not t:
            continue
        rec: dict[str, Any] = {
            "id": str(r.get("id") or learned_rule_doc_id(jk, w)),
            "job": jk,
            "job_key": jk,
            "when": w,
            "then": t,
            "owner_confirmed": bool(r.get("owner_confirmed", True)),
            "active": True,
            "updated_at": str(r.get("updated_at") or ""),
        }
        if r.get("source"):
            rec["source"] = str(r["source"])
        merged[(jk.lower(), w.lower())] = rec

    for r in (rule_docs or ()):
        if not isinstance(r, dict):
            continue
        jk = str(r.get("job") or r.get("job_key") or "general").strip() or "general"
        w = str(r.get("when") or "").strip()
        if r.get("active", True) is False:
            if w:
                merged.pop((jk.lower(), w.lower()), None)
            continue
        t = str(r.get("then") or "").strip()
        if not w or not t:
            continue
        rec = {
            "id": str(r.get("id") or learned_rule_doc_id(jk, w)),
            "job": jk,
            "job_key": jk,
            "when": w,
            "then": t,
            "owner_confirmed": bool(r.get("owner_confirmed", True)),
            "active": True,
            "updated_at": str(r.get("updated_at") or ""),
        }
        if r.get("source"):
            rec["source"] = str(r["source"])
        merged[(jk.lower(), w.lower())] = rec
    out = list(merged.values())
    out.sort(key=lambda r: (r["updated_at"], r["job"].lower(), r["when"].lower()))
    return out


def render_learned_rules_md(rules: list[dict[str, Any]], *, org_name: str = "Octo") -> str:
    """Render an optional read-only Markdown view of Firestore `rules/*`."""
    header = (
        f"# Gelernte Regeln — {org_name} ({len(rules)} aktive Regeln)\n\n"
        "Single Source of Truth: Firestore `rules/*` (kein stilles Abschneiden, Wortgrenze 600 Zeichen).\n\n"
    )
    body = "\n".join(
        f"- **[{r.get('job') or r.get('job_key') or 'general'}] WENN:** {r['when']} → **DANN:** {r['then']}"
        for r in rules
        if isinstance(r, dict) and r.get("when") and r.get("then")
    )
    return header + (body + "\n" if body else "")


_EMAIL_OR_DOMAIN_RE = re.compile(r"(?:[A-Za-z0-9._%+-]*@[A-Za-z0-9.-]+\.[A-Za-z]{2,})")
_SENDER_PREFIX_RE = re.compile(
    r"^\s*(?:absender|sender|from|von|e-?mails?\s+(?:von|from)|mails?\s+(?:von|from)|nachrichten?\s+von|messages?\s+from)\s*:?\s*",
    re.I,
)
_SENDER_FILLER_WORDS = frozenset({
    "absender", "sender", "from", "von", "mail", "mails", "email", "emails", "e-mail", "e-mails",
    "nachricht", "nachrichten", "message", "messages", "alle", "alles", "all", "immer", "always",
    "jede", "jeder", "jedes", "every", "any", "nur", "only", "auto", "automatisch", "automatic",
    "noreply", "no-reply", "donotreply", "do-not-reply", "kundenservice", "support", "info",
    "adresse", "address", "domain", "kontakt", "contact", "anbieter", "provider",
})


def is_blind_sender_rule(when_txt: str, then_txt: str = "") -> bool:
    """Return True if `when_txt` is a narrow sender-only trigger lacking substantive content criteria.

    Protects against blind per-sender auto-archive rules (e.g. `Absender: noreply@example.com`
    or `From: support@example.org`) that silently swallow critical emails (cancellations, contracts,
    invoices, security notices) sent from shared provider addresses.
    Contextual rules combining sender + content type (e.g. "Monthly tax invoice notification
    from billing@example.com") return False.
    """
    raw = str(when_txt or "").strip()
    if not raw:
        return False
    has_prefix = bool(_SENDER_PREFIX_RE.match(raw))
    has_addr = bool(_EMAIL_OR_DOMAIN_RE.search(raw))
    if not has_prefix and not has_addr:
        return False
    stripped = _SENDER_PREFIX_RE.sub(" ", raw)
    stripped = _EMAIL_OR_DOMAIN_RE.sub(" ", stripped)
    tokens = [
        tok.lower()
        for tok in re.findall(r"[A-Za-zÀ-ÖØ-öø-ÿ0-9]{3,}", stripped)
        if tok.lower() not in _SENDER_FILLER_WORDS
    ]
    return len(tokens) == 0


def find_blind_sender_rules(rules: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """Return all rule dicts whose `when` trigger is a blind sender-only rule."""
    hits: list[dict[str, Any]] = []
    for r in rules:
        if not isinstance(r, dict):
            continue
        w = str(r.get("when") or "").strip()
        t = str(r.get("then") or "").strip()
        if w and is_blind_sender_rule(w, t):
            hits.append(r)
    return hits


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
    """Pure audit-counter update for unified Stage-3 autonomy (`one_click` vs `autonomous_reversible`).

    Separates `verifier_green` (automated health checks), `neutral` (inspection/deferral clicks such
    as `check`, `run_check`, `snooze`), `human_approved`, `new_situation` (explicit rule saved),
    `human_corrected` (real correction/rejection), and `enable_autonomous_reversible` (owner-confirmed
    Stage-3 opt-in when `max_stage >= 3`).

    Saving individual learned rules (`learned_rules > 0`) NEVER breaks `eligible_for_autopilot`.
    Hard boundaries (`external`, `destructive`, `no_auto_retry`) remain invariant in `decide()`.
    Always returns `(updated_entry, False, False)`.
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
    # Normalize legacy `rule_autopilot` label into unified `one_click` vs `autonomous_reversible`
    if entry.get("mode") != "autonomous_reversible":
        entry["mode"] = "one_click"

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
    elif event_type == "neutral":
        pass  # inspection / deferral clicks never penalize clean_streak or increment human_corrected
    elif event_type == "enable_autonomous_reversible":
        if int(max_stage) >= 3:
            entry["mode"] = "autonomous_reversible"
            entry["learned_rules"] = max(1, int(entry.get("learned_rules") or 0))
            entry["autonomous_reversible_at"] = now_iso()

    if int(max_stage) < 3 and entry.get("mode") == "autonomous_reversible":
        entry["mode"] = "one_click"

    entry.setdefault("human_corrected", 0)
    entry.setdefault("clean_streak", 0)
    entry["eligible_for_autopilot"] = (
        entry["mode"] != "autonomous_reversible"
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


META_JOB_PREFIXES = ("q-note-", "brain-", "deadline-", "snooze-", "autofix-", "rec-")
META_JOB_TYPES = frozenset({
    "board_note_task",
    "brain_oversight",
    "goal_autofix",
    "deadline_alert",
    "snooze_reminder",
})
_UNRESOLVED_HARD_STATES = frozenset({"RED", "STUCK", "FAILED", "ERROR", "DENIED"})
_NON_PERIODIC_OUTCOME_STATES = frozenset({
    "GREEN",
    "NEEDS_OWNER",
    "ACKNOWLEDGED",
    "RED",
    "STUCK",
    "FAILED",
    "ERROR",
    "DENIED",
})


def _is_in_flight_failure(doc: dict[str, Any]) -> bool:
    if bool(doc.get("in_flight")):
        return True
    for field in ("reason", "summary"):
        val = str(doc.get(field) or "").strip().lower()
        if val.startswith(("lease_expired_in_flight", "failed_in_flight")):
            return True
    return False


def _is_deadline_red(doc: dict[str, Any]) -> bool:
    ctx = doc.get("ctx") if isinstance(doc.get("ctx"), dict) else {}
    if doc.get("deadline_at") or ctx.get("deadline_at"):
        return True
    return str(doc.get("reason") or "").strip().lower() == "deadline_imminent"


def _is_overdue_deadline(doc: dict[str, Any], ref_now: datetime) -> bool:
    ctx = doc.get("ctx") if isinstance(doc.get("ctx"), dict) else {}
    dl = _parse_iso_utc(doc.get("deadline_at") or ctx.get("deadline_at"))
    return dl is not None and dl <= ref_now


_PERIODIC_TERMINAL_OUTCOMES = frozenset({"GREEN", "NEEDS_OWNER", "RED", "ACKNOWLEDGED"})


def periodic_outcome_fields(jid: str, outcome: str, summary: str, now_s: str) -> dict[str, Any]:
    """Return `last_outcome` metadata fields for canonical `per-*` queue docs."""
    if not str(jid or "").startswith("per-"):
        return {}
    return {"last_outcome": outcome, "last_summary": summary, "last_outcome_at": now_s}


def merge_periodic_last_outcome(key: str, doc: dict[str, Any], existing: dict[str, Any] | None) -> dict[str, Any]:
    """Preserve `last_outcome` fields on canonical `per-*` docs across re-queues (no mid-tick amnesia)."""
    if not str(key or "").startswith("per-") or not isinstance(existing, dict):
        return doc
    prev_st = str(existing.get("status") or "").strip().upper()
    prev_last = str(existing.get("last_outcome") or "").strip().upper()
    if prev_st in _PERIODIC_TERMINAL_OUTCOMES:
        doc["last_outcome"] = prev_st
        doc["last_summary"] = str(existing.get("summary") or existing.get("reason") or existing.get("last_summary") or "")
        doc["last_outcome_at"] = str(existing.get("updated_at") or existing.get("started_at") or existing.get("run_at") or existing.get("last_outcome_at") or "")
    elif prev_last in _PERIODIC_TERMINAL_OUTCOMES:
        doc["last_outcome"] = prev_last
        doc["last_summary"] = str(existing.get("last_summary") or "")
        doc["last_outcome_at"] = str(existing.get("last_outcome_at") or "")
    return doc


def should_nudge_periodic_doc(
    doc_id: str,
    prev: dict[str, Any] | None,
    *,
    source_job: dict[str, Any] | None = None,
    explicit_nudge: bool = False,
) -> bool:
    """Return True iff canonical `per-*` doc `prev` may safely be nudged now."""
    if not isinstance(prev, dict):
        return False
    raw_st = str(prev.get("status") or "").strip().upper()
    if raw_st in ("QUEUED", "RUNNING"):
        return False
    eff_st = effective_periodic_status(prev)
    if eff_st not in ("RED", "NEEDS_OWNER"):
        return False
    if eff_st == "NEEDS_OWNER" and not explicit_nudge and isinstance(source_job, dict):
        src_ctx = source_job.get("ctx") if isinstance(source_job.get("ctx"), dict) else {}
        if str(src_ctx.get("created_by_periodic") or "").strip() == doc_id and not bool(source_job.get("owner_approved")):
            return False
    return True


def _is_non_supersedable_external_red(doc: dict[str, Any]) -> bool:
    """Return True iff a RED doc is an explicit external/destructive/no_auto_retry or unconditional blocker."""
    if not isinstance(doc, dict):
        return False
    if _is_deadline_red(doc) or _is_in_flight_failure(doc):
        return True
    raw_prio = doc.get("priority")
    if raw_prio is not None:
        try:
            if int(raw_prio) == 0:
                return True
        except (TypeError, ValueError):
            pass
    if str(doc.get("action_class") or "").strip().lower() in ("external", "destructive"):
        return True
    if str(doc.get("retry_mode") or "").strip().lower() == "no_auto_retry":
        return True
    return False


def collect_red_candidates(
    red: Iterable[dict[str, Any]],
    running: Iterable[dict[str, Any]],
    queued: Iterable[dict[str, Any]],
    *,
    now_dt: datetime | None = None,
) -> list[dict[str, Any]]:
    """Combine `status=RED` docs with running/queued canonical `per-*` docs whose `last_outcome` is RED."""
    candidates = [d for d in red if isinstance(d, dict)]
    seen = {str(d.get("id") or d.get("idempotency_key") or "") for d in candidates}
    for d in (*running, *queued):
        if not isinstance(d, dict):
            continue
        did = str(d.get("id") or d.get("idempotency_key") or "")
        if did.startswith("per-") and did not in seen and effective_periodic_status(d) == "RED":
            candidates.append(d)
            seen.add(did)
    return [d for d in candidates if is_active_queue_red(d, now_dt=now_dt)]


def effective_periodic_status(doc: dict[str, Any]) -> str:
    """Return effective status for a canonical `per-*` doc, preserving `last_outcome` while QUEUED/RUNNING."""
    if not isinstance(doc, dict):
        return ""
    st = str(doc.get("status") or "").strip().upper()
    did = str(doc.get("id") or doc.get("idempotency_key") or "").strip()
    if did.startswith("per-") and st in ("QUEUED", "RUNNING"):
        last_oc = str(doc.get("last_outcome") or "").strip().upper()
        if last_oc in _PERIODIC_TERMINAL_OUTCOMES:
            return last_oc
    return st


def effective_periodic_ts(doc: dict[str, Any], *, prefer_updated: bool = False) -> datetime | None:
    """Return timestamp of the effective outcome for a doc (`last_outcome_at` while `per-*` is QUEUED/RUNNING)."""
    if not isinstance(doc, dict):
        return None
    st = str(doc.get("status") or "").strip().upper()
    did = str(doc.get("id") or doc.get("idempotency_key") or "").strip()
    if did.startswith("per-") and st in ("QUEUED", "RUNNING"):
        last_oc = str(doc.get("last_outcome") or "").strip().upper()
        if last_oc in _PERIODIC_TERMINAL_OUTCOMES:
            return _parse_iso_utc(doc.get("last_outcome_at"))
    if prefer_updated:
        return _parse_iso_utc(doc.get("updated_at") or doc.get("started_at") or doc.get("run_at") or doc.get("created_at"))
    return _parse_iso_utc(doc.get("started_at") or doc.get("run_at") or doc.get("updated_at") or doc.get("created_at"))


def effective_periodic_summary(doc: dict[str, Any]) -> str:
    """Return effective outcome summary/reason (falling back to `last_summary` on re-queued `per-*`)."""
    if not isinstance(doc, dict):
        return ""
    s = str(doc.get("summary") or doc.get("reason") or "").strip()
    if s:
        return s
    did = str(doc.get("id") or doc.get("idempotency_key") or "").strip()
    if did.startswith("per-"):
        return str(doc.get("last_summary") or "").strip()
    return ""


def is_active_queue_red(doc: dict[str, Any], *, now_dt: datetime | None = None, window_h: int = 24) -> bool:
    """Return True if a RED queue doc (or a re-queued `per-*` with `last_outcome=RED`) is active (Principles 3 & 7).

    Always keeps (never aged out):
    - deadline RED docs (`deadline_at` / `deadline_imminent`) and event-SLA docs (`max_age_min`);
    - `in_flight` failures;
    - periodic SLO monitors (`per-*`, `recheck-*`, `*-slo`);
    - `priority == 0` incidents;
    - undated / unparseable-timestamp RED docs (fail-closed);
    - any RED doc within `window_h` (default 24h).
    Excludes aged-out (>window_h) non-SLO/non-deadline historical RED docs from live error counts.
    """
    if not isinstance(doc, dict) or effective_periodic_status(doc) != "RED":
        return False
    ctx = doc.get("ctx") if isinstance(doc.get("ctx"), dict) else {}
    if _is_deadline_red(doc) or _is_in_flight_failure(doc):
        return True
    if doc.get("max_age_min") is not None or ctx.get("max_age_min") is not None:
        return True
    did = str(doc.get("id") or doc.get("idempotency_key") or "").strip()
    jk = str(doc.get("job_key") or did).strip()
    if did.startswith(("per-", "recheck-")) or jk.endswith("-slo"):
        return True
    raw_prio = doc.get("priority")
    if raw_prio is not None:
        try:
            if int(raw_prio) == 0:
                return True
        except (TypeError, ValueError):
            pass
    ts = _parse_iso_utc(doc.get("updated_at") or doc.get("started_at") or doc.get("run_at") or doc.get("created_at"))
    if ts is None:
        return True
    ref_now = now_dt if now_dt is not None else datetime.now(timezone.utc)
    if ref_now.tzinfo is None:
        ref_now = ref_now.replace(tzinfo=timezone.utc)
    else:
        ref_now = ref_now.astimezone(timezone.utc)
    return ts >= (ref_now - timedelta(hours=window_h))


def _is_superseded_slo_recheck(
    doc: dict[str, Any],
    periodic_by_jk: dict[str, dict[str, Any]],
) -> bool:
    """Return True iff a non-canonical SLO/recheck RED snapshot is superseded by a newer GREEN canonical per-<job_key>."""
    if not periodic_by_jk:
        return False
    did = str(doc.get("id") or doc.get("idempotency_key") or "").strip()
    jk = str(doc.get("job_key") or "").strip()
    if not did or not jk or did.startswith("per-"):
        return False
    if not (did.startswith("recheck-") or jk.endswith("-slo")):
        return False
    # Never hide unconditional blockers (Principles 3 & 7).
    if _is_deadline_red(doc) or _is_in_flight_failure(doc):
        return False
    raw_prio = doc.get("priority")
    if raw_prio is not None:
        try:
            if int(raw_prio) == 0:
                return False
        except (TypeError, ValueError):
            pass
    per = periodic_by_jk.get(jk)
    if not isinstance(per, dict):
        return False
    if str(per.get("status") or "").strip().upper() not in ("GREEN", "ACKNOWLEDGED") and effective_periodic_status(per) not in ("GREEN", "ACKNOWLEDGED"):
        return False
    doc_scope = str(doc.get("scope") or "").strip().lower()
    per_scope = str(per.get("scope") or "").strip().lower()
    if doc_scope and per_scope and doc_scope != per_scope:
        return False
    red_ts = _doc_latest_ts(doc)
    per_ts = effective_periodic_ts(per, prefer_updated=True)
    if red_ts is None or per_ts is None:
        return False
    return per_ts >= red_ts


def is_supersedable_safe_auto_slot(doc: dict[str, Any]) -> bool:
    """Return True iff `doc` is an eligible non-blocker safe_auto slot doc that a strictly newer GREEN sibling may supersede."""
    if not isinstance(doc, dict):
        return False
    did = str(doc.get("id") or doc.get("idempotency_key") or "").strip()
    jk = str(doc.get("job_key") or "").strip()
    doc_scope = str(doc.get("scope") or "").strip().lower()
    if not did or not jk or not doc_scope:
        return False
    if did.startswith(("per-", "recheck-")) or jk.endswith("-slo"):
        return False
    if did.startswith(META_JOB_PREFIXES) or str(doc.get("type") or "").strip() in META_JOB_TYPES:
        return False
    if str(doc.get("retry_mode") or "").strip().lower() != "safe_auto":
        return False
    if str(doc.get("action_class") or "").strip().lower() in ("external", "destructive"):
        return False
    # Never hide unconditional blockers (Principles 3 & 7).
    if _is_deadline_red(doc) or _is_in_flight_failure(doc):
        return False
    ctx = doc.get("ctx") if isinstance(doc.get("ctx"), dict) else {}
    if doc.get("max_age_min") is not None or ctx.get("max_age_min") is not None:
        return False
    raw_prio = doc.get("priority")
    if raw_prio is not None:
        try:
            if int(raw_prio) == 0:
                return False
        except (TypeError, ValueError):
            pass
    return True


def _is_superseded_safe_auto_slot(
    doc: dict[str, Any],
    latest_green_by_scope_jk: dict[tuple[str, str], tuple[datetime, str]],
) -> bool:
    """Return True iff a non-blocker safe_auto slot RED is superseded by a strictly newer GREEN run of the same (scope, job_key)."""
    if not latest_green_by_scope_jk or not is_supersedable_safe_auto_slot(doc):
        return False
    did = str(doc.get("id") or doc.get("idempotency_key") or "").strip()
    jk = str(doc.get("job_key") or "").strip()
    doc_scope = str(doc.get("scope") or "").strip().lower()
    red_ts = _doc_latest_ts(doc)
    if red_ts is None:
        return False
    best = latest_green_by_scope_jk.get((doc_scope, jk))
    if best is None:
        return False
    best_ts, best_id = best
    return best_id != did and best_ts > red_ts


def active_red_jobs(
    red_docs: Iterable[dict[str, Any]],
    *,
    now_dt: datetime | None = None,
    window_h: int = 24,
    resolved_periodics: Iterable[dict[str, Any]] | None = None,
    resolved_docs: Iterable[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Filter RED docs via `is_active_queue_red` (excluding superseded SLO rechecks & safe_auto slot runs) and sort newest-first."""
    epoch0 = datetime(1970, 1, 1, tzinfo=timezone.utc)
    periodic_by_jk: dict[str, dict[str, Any]] = {}
    for pdoc in (resolved_periodics or ()):
        if not isinstance(pdoc, dict):
            continue
        pid = str(pdoc.get("id") or pdoc.get("idempotency_key") or "").strip()
        pjk = str(pdoc.get("job_key") or (pid[4:] if pid.startswith("per-") else "")).strip()
        if pid.startswith("per-") and pjk and pid == f"per-{pjk}":
            periodic_by_jk[pjk] = pdoc
    # Strictly GREEN only (never ACKNOWLEDGED — acking one historical RED must never mask a newer RED).
    latest_green_by_scope_jk: dict[tuple[str, str], tuple[datetime, str]] = {}
    for rdoc in (resolved_docs or ()):
        if not isinstance(rdoc, dict):
            continue
        if str(rdoc.get("status") or "").strip().upper() != "GREEN":
            continue
        rid = str(rdoc.get("id") or rdoc.get("idempotency_key") or "").strip()
        rjk = str(rdoc.get("job_key") or "").strip()
        rscope = str(rdoc.get("scope") or "").strip().lower()
        if not rid or not rjk or not rscope or rid.startswith(META_JOB_PREFIXES) or str(rdoc.get("type") or "").strip() in META_JOB_TYPES:
            continue
        rts = _doc_latest_ts(rdoc)
        if rts is None:
            continue
        key = (rscope, rjk)
        prev = latest_green_by_scope_jk.get(key)
        if prev is None or (rts, rid) > prev:
            latest_green_by_scope_jk[key] = (rts, rid)
    active = [
        d for d in red_docs
        if is_active_queue_red(d, now_dt=now_dt, window_h=window_h)
        and not _is_superseded_slo_recheck(d, periodic_by_jk)
        and not _is_superseded_safe_auto_slot(d, latest_green_by_scope_jk)
    ]
    active.sort(
        key=lambda d: (
            _parse_iso_utc(d.get("updated_at") or d.get("started_at") or d.get("run_at") or d.get("created_at")) or epoch0,
            str(d.get("id") or d.get("idempotency_key") or ""),
        ),
        reverse=True,
    )
    return active


def _is_recovered_by_green_rec(
    doc_id: str,
    run_ts_raw: datetime | None,
    green_rec_parents: dict[str, datetime | None],
) -> bool:
    if doc_id not in green_rec_parents:
        return False
    rec_ts = green_rec_parents[doc_id]
    return rec_ts is None or run_ts_raw is None or rec_ts >= run_ts_raw


def detect_chronic_flapping(
    runs: list[tuple[datetime, datetime | None, str, dict[str, Any], datetime | None]],
    *,
    cutoff: datetime,
    latest_applied_ts: datetime | None = None,
    green_rec_parents: dict[str, datetime | None] | None = None,
    require_post_fix_green: bool = True,
) -> list[dict[str, Any]]:
    """Return actionable RED docs in the trailing flap window if chronic flapping (>=3/5) is active."""
    if not runs:
        return []
    green_recs = green_rec_parents or {}
    _, latest_ts_raw, _, latest_doc, _ = runs[-1]
    if str(latest_doc.get("status") or "").strip().upper() != "GREEN":
        return []
    apply_fix_cutoff = latest_applied_ts is not None and (
        not require_post_fix_green
        or (latest_ts_raw is not None and latest_ts_raw > latest_applied_ts)
    )
    post_fix = [
        item for item in runs
        if str(item[3].get("status") or "").strip().upper() in _NON_PERIODIC_OUTCOME_STATES
        and (item[4] is None or item[4] >= cutoff)
        and (not apply_fix_cutoff or item[1] is None or item[1] > latest_applied_ts)
    ]
    last_ack_idx = -1
    for idx, (_, _, _, d, _) in enumerate(post_fix):
        if str(d.get("status") or "").strip().upper() in ("ACKNOWLEDGED", "NEEDS_OWNER"):
            last_ack_idx = idx
    if last_ack_idx >= 0:
        post_fix = post_fix[last_ack_idx + 1:]
    recent = post_fix[-FLAP_WINDOW_RUNS:]
    flap_reds = [
        d for _, rts, did, d, _ in recent
        if str(d.get("status") or "").strip().upper() in _UNRESOLVED_HARD_STATES
        and not _is_recovered_by_green_rec(did, rts, green_recs)
    ]
    return flap_reds if len(flap_reds) >= FLAP_MIN_REDS else []


def unresolved_group_reds(
    queue_docs: Iterable[dict[str, Any]],
    *,
    now_dt: datetime | None = None,
    window_h: int = 24,
    exclude_prefixes: tuple[str, ...] = (),
    exclude_types: frozenset[str] | set[str] = frozenset(),
) -> list[dict[str, Any]]:
    """Canonical grouped RED resolver shared by Brain oversight and queue diagnostics.

    Groups eligible docs by `(scope, job_key)`:
    - Canonical `per-*` uses `effective_periodic_status` (never drops RED mid-requeue).
    - Non-supersedable REDs (`external`, `no_auto_retry`, `deadline_at`, `in_flight`, `prio=0`)
      are never masked by a newer sibling GREEN.
    - A newer `NEEDS_OWNER` never hides an earlier unrecovered RED on the same `(scope, job_key)`.
    - REDs recovered by a newer GREEN `rec-<id>-*` are excluded.
    """
    ref_now = now_dt if now_dt is not None else datetime.now(timezone.utc)
    ref_now = ref_now.replace(tzinfo=timezone.utc) if ref_now.tzinfo is None else ref_now.astimezone(timezone.utc)
    cutoff = ref_now - timedelta(hours=window_h)
    epoch0 = datetime(1970, 1, 1, tzinfo=timezone.utc)

    docs = [d for d in queue_docs if isinstance(d, dict)]
    green_rec_parents: dict[str, datetime | None] = {}
    for raw in docs:
        did = str(raw.get("id") or raw.get("idempotency_key") or "").strip()
        if not did.startswith("rec-"):
            continue
        if str(raw.get("status") or "").strip().upper() != "GREEN":
            continue
        parts = did.rsplit("-", 1)
        if len(parts) == 2 and parts[0].startswith("rec-"):
            pid = parts[0][4:]
            rts = _parse_iso_utc(raw.get("updated_at") or raw.get("started_at") or raw.get("run_at"))
            prev_g = green_rec_parents.get(pid)
            if pid not in green_rec_parents or (rts is not None and (prev_g is None or rts > prev_g)):
                green_rec_parents[pid] = rts

    groups: dict[tuple[str, str], list[tuple[datetime, datetime | None, str, dict[str, Any], str]]] = {}
    for raw in docs:
        did = str(raw.get("id") or raw.get("idempotency_key") or "").strip()
        jk = str(raw.get("job_key") or did).strip() or did
        dtype = str(raw.get("type") or "").strip()
        if not did:
            continue
        if exclude_prefixes and (did.startswith(exclude_prefixes) or jk.startswith(exclude_prefixes)):
            continue
        if exclude_types and dtype in exclude_types:
            continue
        eff_st = effective_periodic_status(raw)
        if eff_st not in ("GREEN", "NEEDS_OWNER", "RED", "ACKNOWLEDGED"):
            continue
        ts = effective_periodic_ts(raw)
        upd_ts = _parse_iso_utc(raw.get("updated_at"))
        recency = max(t for t in (ts, upd_ts) if t is not None) if (ts or upd_ts) else None
        is_per = did.startswith("per-")
        if not is_per and not _is_deadline_red(raw) and not _is_in_flight_failure(raw):
            raw_prio = raw.get("priority")
            is_p0 = False
            try:
                is_p0 = raw_prio is not None and int(raw_prio) == 0
            except (TypeError, ValueError):
                pass
            if not is_p0 and (recency is None or recency < cutoff):
                continue
        scope = str(raw.get("scope") or "").strip().lower()
        groups.setdefault((scope, jk), []).append((ts if ts is not None else epoch0, ts, did, raw, eff_st))

    out: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for runs in groups.values():
        runs.sort(key=lambda item: (item[0], item[2]))
        _, latest_ts, latest_id, latest_doc, latest_st = runs[-1]
        if latest_st == "RED":
            if not _is_recovered_by_green_rec(latest_id, latest_ts, green_rec_parents):
                out.append(latest_doc)
                seen_ids.add(latest_id)
        elif latest_st == "NEEDS_OWNER":
            for _, prev_ts, prev_id, prev_doc, prev_st in reversed(runs[:-1]):
                if prev_st == "NEEDS_OWNER":
                    continue
                if prev_st == "RED" and not _is_recovered_by_green_rec(prev_id, prev_ts, green_rec_parents):
                    out.append(prev_doc)
                    seen_ids.add(prev_id)
                break
        # Non-supersedable REDs (external, no_auto_retry, deadline, in_flight, prio=0) are never masked by newer GREEN or sibling ACKNOWLEDGED.
        for _, rts, did, doc, st in runs[:-1]:
            if st != "RED" or did in seen_ids or did.startswith("per-"):
                continue
            if not _is_non_supersedable_external_red(doc):
                continue
            if _is_recovered_by_green_rec(did, rts, green_rec_parents):
                continue
            out.append(doc)
            seen_ids.add(did)
    return out


def goal_docs_paused(goal_docs: dict[str, Any] | list[dict[str, Any]] | None, scope: str) -> bool:
    """Return True iff matching `goals/*` docs exist for `scope` and ALL of them are disabled/paused."""
    norm_low = str(scope or "").strip().lower()
    if not norm_low or goal_docs is None:
        return False
    if isinstance(goal_docs, dict):
        tag_scope = str(goal_docs.get("scope") or "").strip().lower()
        tag_id = str(goal_docs.get("id") or "").strip().lower()
        if (tag_scope or tag_id) and norm_low not in (tag_scope, tag_id):
            return False
        return goal_docs.get("enabled") is False or goal_docs.get("paused") is True
    matched = [
        d for d in goal_docs
        if isinstance(d, dict)
        and (
            str(d.get("scope") or "").strip().lower() == norm_low
            or str(d.get("id") or "").strip().lower() == norm_low
        )
    ]
    return bool(matched) and all(d.get("enabled") is False or d.get("paused") is True for d in matched)


def is_scope_unresolved(
    queue_docs: list[dict[str, Any]],
    scope: str,
    *,
    goal_doc: dict[str, Any] | list[dict[str, Any]] | None = None,
    stopps: set[str] | list[dict[str, Any]] | None = None,
    now_dt: datetime | None = None,
    window_h: int = 24,
) -> bool:
    """Single shared truth for whether a stuck_goal scope is still unresolved.

    Derived purely from Firestore `queue/*`, `goals/*`, and `stopps/*` (ARCHITECTURE.md Principles 1, 3, 4, 6, 7):
    - Explicitly paused via `goals/*` (all matching goal docs disabled/paused) or scope-specific `stopps/<scope>`
      (NEVER global `all` NOT-AUS or read-error fail-closed `{"all"}`) -> False.
    - Unconditional blockers anywhere in scope (never shadowed by sibling runs or aged out by `window_h`):
      * Any `in_flight` crash (`NEEDS_OWNER` + `in_flight` / `lease_expired_in_flight` / `failed_in_flight`, on real jobs or `rec-*`).
      * Any overdue `deadline_at` (`NEEDS_OWNER` past `deadline_at`, or unrecovered hard-failure `RED` with `deadline_at` / `deadline_imminent`).
    - Evaluates real goal jobs (shared `META_JOB_PREFIXES` / `META_JOB_TYPES`); never masks an unverified `RED`
      or chronic flapping behind `autofix_applied:` (Principle 4) — only an actual post-fix `GREEN`, `ACKNOWLEDGED`,
      or timestamp-valid `GREEN` `rec-<id>-*` clears a failure.
    - Periodic SLO monitors (`per-*`, `recheck-*`, `*-slo` — propagated across the whole `job_key` group)
      require `GREEN` or `ACKNOWLEDGED` (mid-tick `QUEUED`/`RUNNING` or `NEEDS_OWNER` stays unresolved).
    - Routine 1-click `NEEDS_OWNER` cards are steady-state, NOT STUCK — unless they shadow a preceding recent
      unrecovered `RED` on the same `job_key` (Principle 3) or the scope has zero `GREEN`/`ACKNOWLEDGED` evidence.
    """
    norm_scope = str(scope or "").strip()
    if not norm_scope:
        return True
    norm_low = norm_scope.lower()
    if goal_docs_paused(goal_doc, norm_low):
        return False
    if stopps is not None:
        active = active_stopps_from_docs(stopps) if isinstance(stopps, list) else stopps
        # Only an explicit scope-specific pause resolves a STUCK goal — NEVER global NOT-AUS / read-error {"all"}.
        if norm_low not in GLOBAL_STOP_TOKENS and norm_low in active:
            return False

    ref_now = now_dt if now_dt is not None else datetime.now(timezone.utc)
    cutoff = ref_now - timedelta(hours=window_h)
    epoch0 = datetime(1970, 1, 1, tzinfo=timezone.utc)

    green_rec_parents: dict[str, datetime | None] = {}
    red_rec_parents: dict[str, datetime] = {}
    latest_applied_ts: datetime | None = None

    for raw in queue_docs:
        if not isinstance(raw, dict):
            continue
        did = str(raw.get("id") or raw.get("idempotency_key") or "").strip()
        if not did:
            continue
        raw_ctx = raw.get("ctx") if isinstance(raw.get("ctx"), dict) else {}
        doc_scope = str(raw.get("scope") or raw_ctx.get("target_scope") or "").strip().lower()
        if doc_scope != norm_low:
            continue
        st = str(raw.get("status") or "").strip().upper()
        if did.startswith("autofix-"):
            if st == "GREEN" and str(raw.get("summary") or "").startswith("autofix_applied:"):
                ats = _parse_iso_utc(raw.get("updated_at") or raw.get("started_at") or raw.get("run_at"))
                if ats is not None and (latest_applied_ts is None or ats > latest_applied_ts):
                    latest_applied_ts = ats
            continue
        if did.startswith("rec-"):
            if st == "NEEDS_OWNER" and _is_in_flight_failure(raw):
                return True
            if st in ("NEEDS_OWNER", "QUEUED", "RUNNING") and _is_overdue_deadline(raw, ref_now):
                return True
            if st in _UNRESOLVED_HARD_STATES and _is_deadline_red(raw):
                return True
            parts = did.rsplit("-", 1)
            if len(parts) == 2 and parts[0].startswith("rec-"):
                parent_id = parts[0][4:]
                rts = _parse_iso_utc(raw.get("updated_at") or raw.get("started_at") or raw.get("run_at"))
                if st == "GREEN":
                    prev_g = green_rec_parents.get(parent_id)
                    if parent_id not in green_rec_parents or (rts is not None and (prev_g is None or rts > prev_g)):
                        green_rec_parents[parent_id] = rts
                elif st in _UNRESOLVED_HARD_STATES:
                    if rts is None or rts >= cutoff:
                        prev_r = red_rec_parents.get(parent_id)
                        if prev_r is None or (rts is not None and rts > prev_r):
                            red_rec_parents[parent_id] = rts if rts is not None else ref_now

    runs_by_key: dict[str, list[tuple[datetime, datetime | None, str, dict[str, Any], datetime | None]]] = {}
    periodic_keys: set[str] = set()

    for raw in queue_docs:
        if not isinstance(raw, dict):
            continue
        did = str(raw.get("id") or raw.get("idempotency_key") or "").strip()
        if not did:
            continue
        doc_scope = str(raw.get("scope") or "").strip().lower()
        if doc_scope != norm_low:
            continue
        if did.startswith(META_JOB_PREFIXES) or str(raw.get("type") or "").strip() in META_JOB_TYPES:
            continue
        st = str(raw.get("status") or "").strip().upper()
        if not st or st in ("ARCHIVED", "DONE"):
            continue
        run_ts = effective_periodic_ts(raw)
        # Unconditional blockers (Principle 3 & 7): never shadowed by newer sibling runs or aged out by window_h.
        if st == "NEEDS_OWNER" and _is_in_flight_failure(raw):
            return True
        if st in ("NEEDS_OWNER", "QUEUED", "RUNNING") and _is_overdue_deadline(raw, ref_now):
            return True
        if st in _UNRESOLVED_HARD_STATES and _is_deadline_red(raw) and not _is_recovered_by_green_rec(did, run_ts, green_rec_parents):
            return True
        jk = str(raw.get("job_key") or did).strip() or did
        if did.startswith(("per-", "recheck-")) or jk.endswith("-slo"):
            periodic_keys.add(jk)
        upd_ts = _parse_iso_utc(raw.get("updated_at"))
        recency_ts = max(t for t in (run_ts, upd_ts) if t is not None) if (run_ts or upd_ts) else None
        runs_by_key.setdefault(jk, []).append((run_ts if run_ts is not None else epoch0, run_ts, did, raw, recency_ts))

    if not runs_by_key:
        return True

    saw_any_active_group = False
    saw_resolved_evidence = False

    for jk, raw_runs in runs_by_key.items():
        group_is_periodic = jk in periodic_keys
        filtered_runs = []
        for sort_ts, run_ts_raw, did, doc, recency_ts in raw_runs:
            st = str(doc.get("status") or "").strip().upper()
            if not group_is_periodic and st not in _NON_PERIODIC_OUTCOME_STATES:
                continue
            keep_for_red_rec = did in red_rec_parents and not _is_recovered_by_green_rec(did, run_ts_raw, green_rec_parents)
            keep_for_p0 = False
            if st in _UNRESOLVED_HARD_STATES:
                raw_prio = doc.get("priority")
                try:
                    keep_for_p0 = raw_prio is not None and int(raw_prio) == 0 and not _is_recovered_by_green_rec(did, run_ts_raw, green_rec_parents)
                except (TypeError, ValueError):
                    pass
            if (
                not group_is_periodic
                and not keep_for_red_rec
                and not keep_for_p0
                and recency_ts is not None
                and recency_ts < cutoff
            ):
                continue
            filtered_runs.append((sort_ts, run_ts_raw, did, doc, recency_ts))
        if not filtered_runs:
            continue
        saw_any_active_group = True
        filtered_runs.sort(key=lambda item: (item[0], item[2]))
        _, latest_ts_raw, latest_id, latest_doc, _ = filtered_runs[-1]
        latest_st = effective_periodic_status(latest_doc) if group_is_periodic else str(latest_doc.get("status") or "").strip().upper()

        if group_is_periodic:
            if latest_st not in ("GREEN", "ACKNOWLEDGED"):
                return True
            saw_resolved_evidence = True
        else:
            # Principle 3 & 7: an earlier unrecovered external/no_auto_retry/deadline/in_flight/prio=0 RED
            # must NEVER be masked by a newer GREEN, ACKNOWLEDGED, NEEDS_OWNER, or recovered sibling RED.
            for _, prev_ts_raw, prev_id, prev_doc, _ in filtered_runs[:-1]:
                prev_st = str(prev_doc.get("status") or "").strip().upper()
                if prev_st not in _UNRESOLVED_HARD_STATES:
                    continue
                if not _is_non_supersedable_external_red(prev_doc):
                    continue
                if _is_recovered_by_green_rec(prev_id, prev_ts_raw, green_rec_parents):
                    continue
                return True
            if latest_st in _UNRESOLVED_HARD_STATES:
                if _is_recovered_by_green_rec(latest_id, latest_ts_raw, green_rec_parents):
                    saw_resolved_evidence = True
                    continue
                return True
            elif latest_st == "NEEDS_OWNER":
                # Routine 1-click card must never hide a preceding recent unrecovered RED on the same job_key (Principle 3).
                for _, prev_ts_raw, prev_id, prev_doc, _ in reversed(filtered_runs[:-1]):
                    prev_st = str(prev_doc.get("status") or "").strip().upper()
                    if prev_st == "NEEDS_OWNER":
                        continue
                    if prev_st in _UNRESOLVED_HARD_STATES and not _is_recovered_by_green_rec(prev_id, prev_ts_raw, green_rec_parents):
                        return True
                    break
                continue
            elif latest_st in ("GREEN", "ACKNOWLEDGED"):
                saw_resolved_evidence = True

        # Align with octo-goal-autofix chronic_flapping (>=3/5 post-fix/post-ack hard failures within window_h):
        # only reset pre-fix flapping once a real post-fix GREEN run has actually executed (Principle 4).
        if latest_st == "GREEN" and detect_chronic_flapping(
            filtered_runs,
            cutoff=cutoff,
            latest_applied_ts=latest_applied_ts,
            green_rec_parents=green_rec_parents,
            require_post_fix_green=True,
        ):
            return True

    if not saw_any_active_group:
        return True
    return not saw_resolved_evidence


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


def slo_periodics_for_scopes(
    scopes: Iterable[str],
    periodic_jobs: Iterable[dict[str, Any]] | None,
) -> list[dict[str, Any]]:
    """Return safe_auto/self_heal periodic `-slo` specs matching any of `scopes`."""
    if not periodic_jobs:
        return []
    want = {str(s or "").strip().lower() for s in scopes if str(s or "").strip() and str(s or "").strip().lower() != "all"}
    if not want:
        return []
    matched: list[dict[str, Any]] = []
    seen_jks: set[str] = set()
    for sp in periodic_jobs:
        if not isinstance(sp, dict):
            continue
        if str(sp.get("scope") or "").strip().lower() not in want:
            continue
        jk = str(sp.get("job_key") or "").strip()
        if not jk or (not jk.endswith("-slo") and not sp.get("from_goal_doc")) or jk in seen_jks:
            continue
        if str(sp.get("retry_mode") or "").strip().lower() != "safe_auto":
            continue
        if str(sp.get("action_class") or "").strip().lower() != "self_heal":
            continue
        seen_jks.add(jk)
        matched.append(sp)
    return matched


def matching_slo_periodics(
    job: dict[str, Any],
    periodic_jobs: Iterable[dict[str, Any]] | None,
    summary: str = "",
) -> list[dict[str, Any]]:
    """Return safe_auto/self_heal periodic SLO specs to nudge after a non-periodic GREEN completion."""
    if not isinstance(job, dict) or not periodic_jobs:
        return []
    jid = str(job.get("id") or job.get("idempotency_key") or "").strip()
    scope = str(job.get("scope") or "").strip()
    jtype = str(job.get("type") or "cmd").strip()
    if not scope or scope.lower() == "all" or jid.startswith("per-"):
        return []
    is_applied_autofix = jid.startswith("autofix-") and str(summary or "").startswith("autofix_applied:")
    if not is_applied_autofix and (jid.startswith(META_JOB_PREFIXES) or jtype in META_JOB_TYPES):
        return []
    return slo_periodics_for_scopes([scope], periodic_jobs)


PRUNABLE_QUEUE_STATES = frozenset({"GREEN", "acknowledged", "done"})
_SHORT_SLOT_ID_RE = re.compile(
    r"(?:-\d{4}-\d{2}-\d{2}-(?:\d{2}|\d{4}|am|pm|s\d{2})|-\d{10,14}|-\d{8})$",
    re.IGNORECASE,
)
_ISO_WEEK_TOKEN_RE = re.compile(r"(?:^|[-_])w\d{1,2}(?:$|[-_])", re.IGNORECASE)


def _doc_latest_ts(doc: dict[str, Any]) -> datetime | None:
    stamps = [
        ts for field in ("updated_at", "started_at", "run_at", "created_at")
        if (ts := _parse_iso_utc(doc.get(field))) is not None
    ]
    return max(stamps) if stamps else None


def _is_short_slot_doc_id(did: str) -> bool:
    if did.startswith(("autofix-", "rec-")) or _ISO_WEEK_TOKEN_RE.search(did):
        return False
    return bool(_SHORT_SLOT_ID_RE.search(did))


def is_prunable_queue_doc(
    doc: dict[str, Any] | None,
    *,
    now_dt: datetime | None = None,
    retention_h: int = 336,
    short_slot_retention_h: int = 48,
    protected_ids: set[str] | frozenset[str] = frozenset(),
    active_ids: set[str] | frozenset[str] = frozenset(),
    unresolved_parent_ids: set[str] | frozenset[str] = frozenset(),
    latest_applied_autofix_by_scope: dict[str, datetime] | None = None,
) -> tuple[bool, datetime | None]:
    """Return `(prunable, latest_ts)` for a single queue doc under fail-closed retention rules.

    Protects:
    - non-terminal states, `in_flight`, future `run_at`, missing timestamps, unsafe IDs;
    - canonical periodic monitors (`id == f"per-{job_key}"` or `protected_ids`) and active jobs;
    - `rec-<parent>-*` recovery proofs while `<parent>` remains non-prunable;
    - `autofix-*` SHA-convergence/owner-reject guards unless superseded by a newer `GREEN` `autofix_applied:` in scope;
    - multi-day/ISO-week/event-ID docs (`>= 168h`, default `336h`), limiting short `48h` (min `24h`) retention
      strictly to high-frequency hourly/sub-daily/epoch-slotted IDs.
    """
    if not isinstance(doc, dict):
        return False, None
    did = str(doc.get("id") or doc.get("idempotency_key") or "").strip()
    if not did or not is_safe_doc_id(did) or did in protected_ids or did in active_ids:
        return False, None
    if str(doc.get("status") or "").strip() not in PRUNABLE_QUEUE_STATES:
        return False, None
    if bool(doc.get("in_flight")):
        return False, None
    jk = str(doc.get("job_key") or "").strip()
    if did.startswith("per-") and (not jk or did == f"per-{jk}"):
        return False, None
    ref_now = now_dt if now_dt is not None else datetime.now(timezone.utc)
    ref_now = ref_now.replace(tzinfo=timezone.utc) if ref_now.tzinfo is None else ref_now.astimezone(timezone.utc)
    run_dt = _parse_iso_utc(doc.get("run_at"))
    if run_dt is not None and run_dt > ref_now:
        return False, None
    ts = _doc_latest_ts(doc)
    if ts is None:
        return False, None
    if did.startswith("rec-"):
        parts = did.rsplit("-", 1)
        parent_id = parts[0][4:] if (len(parts) == 2 and parts[0].startswith("rec-")) else ""
        if not parent_id or parent_id in unresolved_parent_ids:
            return False, ts
    if did.startswith("autofix-"):
        ctx = doc.get("ctx") if isinstance(doc.get("ctx"), dict) else {}
        scope = str(doc.get("scope") or ctx.get("target_scope") or "").strip().lower()
        applied_ts = (latest_applied_autofix_by_scope or {}).get(scope)
        if applied_ts is None or ts >= applied_ts:
            return False, ts
    eff_h = max(24, int(short_slot_retention_h)) if _is_short_slot_doc_id(did) else max(168, int(retention_h))
    if ts >= ref_now - timedelta(hours=eff_h):
        return False, ts
    return True, ts


def prunable_queue_doc_ids(
    queue_docs: Iterable[dict[str, Any]],
    *,
    now_dt: datetime | None = None,
    retention_h: int = 336,
    short_slot_retention_h: int = 48,
    protected_ids: Iterable[str] = (),
    active_ids: Iterable[str] = (),
    limit: int = 25,
) -> tuple[list[str], dict[str, Any]]:
    """Return `(doc_ids, ctx)` of oldest safe-to-delete terminal queue docs up to `limit`."""
    cap = max(0, int(limit))
    docs = [d for d in queue_docs if isinstance(d, dict)]
    protected = {str(x).strip() for x in protected_ids if str(x).strip()}
    active = {str(x).strip() for x in active_ids if str(x).strip()}

    unresolved_parents: set[str] = set()
    latest_applied_autofix: dict[str, datetime] = {}
    latest_terminal_by_scope: dict[str, tuple[datetime, str]] = {}
    latest_green_by_scope_jk: dict[tuple[str, str], tuple[datetime, str]] = {}
    for doc in docs:
        did = str(doc.get("id") or doc.get("idempotency_key") or "").strip()
        if not did:
            continue
        st = str(doc.get("status") or "").strip()
        if st not in PRUNABLE_QUEUE_STATES:
            unresolved_parents.add(did)
            continue
        ts = _doc_latest_ts(doc)
        ctx = doc.get("ctx") if isinstance(doc.get("ctx"), dict) else {}
        scope = str(doc.get("scope") or ctx.get("target_scope") or "").strip().lower()
        jk = str(doc.get("job_key") or "").strip()
        if scope and ts is not None:
            prev_t = latest_terminal_by_scope.get(scope)
            if prev_t is None or (ts, did) > prev_t:
                latest_terminal_by_scope[scope] = (ts, did)
            # Protect the newest non-meta GREEN per (scope, job_key) so pruning never resurrects an older unpruned RED.
            if st == "GREEN" and jk and not did.startswith(META_JOB_PREFIXES) and str(doc.get("type") or "").strip() not in META_JOB_TYPES:
                prev_g = latest_green_by_scope_jk.get((scope, jk))
                if prev_g is None or (ts, did) > prev_g:
                    latest_green_by_scope_jk[(scope, jk)] = (ts, did)
        if did.startswith("autofix-") and st == "GREEN" and str(doc.get("summary") or "").startswith("autofix_applied:"):
            if scope and ts is not None:
                prev_a = latest_applied_autofix.get(scope)
                if prev_a is None or ts > prev_a:
                    latest_applied_autofix[scope] = ts

    # Keep at least the single newest terminal doc per scope and newest GREEN per (scope, job_key).
    protected |= {did for _, did in latest_terminal_by_scope.values()}
    protected |= {did for _, did in latest_green_by_scope_jk.values()}
    prune_ctx = {
        "protected_ids": frozenset(protected),
        "unresolved_parent_ids": frozenset(unresolved_parents),
        "latest_applied_autofix_by_scope": latest_applied_autofix,
    }
    if cap == 0:
        return [], prune_ctx
    candidates: list[tuple[datetime, str]] = []
    for doc in docs:
        ok, ts = is_prunable_queue_doc(
            doc,
            now_dt=now_dt,
            retention_h=retention_h,
            short_slot_retention_h=short_slot_retention_h,
            protected_ids=prune_ctx["protected_ids"],
            active_ids=active,
            unresolved_parent_ids=prune_ctx["unresolved_parent_ids"],
            latest_applied_autofix_by_scope=latest_applied_autofix,
        )
        if ok and ts is not None:
            did = str(doc.get("id") or doc.get("idempotency_key") or "").strip()
            candidates.append((ts, did))
    candidates.sort(key=lambda item: (item[0], item[1]))
    return [did for _, did in candidates[:cap]], prune_ctx


PRUNABLE_CARD_STATES = frozenset(
    {"erledigt", "zurueckgezogen", "verworfen", "abgelehnt", "geschlossen", "archiviert", "ok", "ja", "nein"}
)
_CARD_TS_FIELDS = ("applied_at", "entschieden", "aktualisiert", "updated_at", "erstellt", "created_at")
_CHAT_TS_FIELDS = ("archived_at", "antwort_zeit", "updated_at", "erstellt", "created_at")


def _latest_ts_from_fields(doc: dict[str, Any], fields: tuple[str, ...]) -> datetime | None:
    best: datetime | None = None
    for key in fields:
        dt = _parse_iso_utc(doc.get(key))
        if dt is not None and (best is None or dt > best):
            best = dt
    return best


def is_prunable_card_doc(
    doc: dict[str, Any] | None,
    *,
    now_dt: datetime | None = None,
    retention_h: int = 336,
) -> tuple[bool, datetime | None]:
    """Return `(prunable, latest_ts)` for a closed board card (`meldungen/*`) under fail-closed rules."""
    if not isinstance(doc, dict):
        return False, None
    did = str(doc.get("id") or doc.get("_id") or "").strip()
    if not did or not is_safe_doc_id(did):
        return False, None
    st = str(doc.get("status") or "").strip().lower()
    if st not in PRUNABLE_CARD_STATES:
        return False, None
    if doc.get("applied") is False:
        return False, None
    ts = _latest_ts_from_fields(doc, _CARD_TS_FIELDS)
    if ts is None:
        return False, None
    ref_now = now_dt if now_dt is not None else datetime.now(timezone.utc)
    ref_now = ref_now.replace(tzinfo=timezone.utc) if ref_now.tzinfo is None else ref_now.astimezone(timezone.utc)
    eff_h = max(168, int(retention_h))
    if ts >= ref_now - timedelta(hours=eff_h):
        return False, ts
    return True, ts


def prunable_card_doc_ids(
    card_docs: Iterable[dict[str, Any]],
    *,
    now_dt: datetime | None = None,
    retention_h: int = 336,
    limit: int = 100,
) -> list[str]:
    """Return oldest safe-to-archive/delete closed card doc IDs up to `limit`."""
    cap = max(0, int(limit))
    if cap == 0:
        return []
    candidates: list[tuple[datetime, str]] = []
    for doc in card_docs:
        ok, ts = is_prunable_card_doc(doc, now_dt=now_dt, retention_h=retention_h)
        if ok and ts is not None:
            did = str(doc.get("id") or doc.get("_id") or "").strip()
            candidates.append((ts, did))
    candidates.sort(key=lambda item: (item[0], item[1]))
    return [did for _, did in candidates[:cap]]


def is_prunable_chat_doc(
    doc: dict[str, Any] | None,
    *,
    now_dt: datetime | None = None,
    retention_h: int = 336,
) -> tuple[bool, datetime | None]:
    """Return `(prunable, latest_ts)` for an archived board chat message (`chat/*`) under fail-closed rules."""
    if not isinstance(doc, dict):
        return False, None
    did = str(doc.get("id") or doc.get("_id") or "").strip()
    if not did or not is_safe_doc_id(did):
        return False, None
    if doc.get("archived") is not True:
        return False, None
    st = str(doc.get("status") or "").strip().lower()
    if st in ("offen", "streaming"):
        return False, None
    ts = _latest_ts_from_fields(doc, _CHAT_TS_FIELDS)
    if ts is None:
        return False, None
    ref_now = now_dt if now_dt is not None else datetime.now(timezone.utc)
    ref_now = ref_now.replace(tzinfo=timezone.utc) if ref_now.tzinfo is None else ref_now.astimezone(timezone.utc)
    eff_h = max(168, int(retention_h))
    if ts >= ref_now - timedelta(hours=eff_h):
        return False, ts
    return True, ts


def prunable_chat_doc_ids(
    chat_docs: Iterable[dict[str, Any]],
    *,
    now_dt: datetime | None = None,
    retention_h: int = 336,
    limit: int = 100,
) -> list[str]:
    """Return oldest safe-to-archive/delete archived chat doc IDs up to `limit`."""
    cap = max(0, int(limit))
    if cap == 0:
        return []
    candidates: list[tuple[datetime, str]] = []
    for doc in chat_docs:
        ok, ts = is_prunable_chat_doc(doc, now_dt=now_dt, retention_h=retention_h)
        if ok and ts is not None:
            did = str(doc.get("id") or doc.get("_id") or "").strip()
            candidates.append((ts, did))
    candidates.sort(key=lambda item: (item[0], item[1]))
    return [did for _, did in candidates[:cap]]


def archive_doc_jsonl(archive_dir: str | pathlib.Path, col: str, doc: dict[str, Any], *, now_dt: datetime | None = None) -> bool:
    """Append a Firestore document to `<archive_dir>/<col>-YYYY-MM.jsonl` before deletion (fail-closed)."""
    try:
        root = pathlib.Path(archive_dir).expanduser()
        root.mkdir(parents=True, exist_ok=True)
        ref_now = now_dt if now_dt is not None else datetime.now(timezone.utc)
        path = root / f"{col}-{ref_now.strftime('%Y-%m')}.jsonl"
        line = json.dumps(doc, ensure_ascii=False, sort_keys=True) + "\n"
        with path.open("a", encoding="utf-8") as fh:
            fh.write(line)
            fh.flush()
        return True
    except Exception:
        return False


def prune_board_artifacts(
    store: Any,
    *,
    now_dt: datetime,
    archive_dir: str | pathlib.Path,
    card_retention_h: int = 336,
    chat_retention_h: int = 336,
    batch_cap: int = 100,
    should_stop: Any = None,
) -> tuple[dict[str, int], bool]:
    """Archive to local JSONL and delete aged-out closed cards (`meldungen`) and archived chats (`chat`)."""
    out = {"meldungen": 0, "chat": 0}
    cap = max(1, int(batch_cap))
    completed = True
    specs = (
        ("meldungen", (), prunable_card_doc_ids, is_prunable_card_doc, card_retention_h),
        ("chat", ("archived=true",), prunable_chat_doc_ids, is_prunable_chat_doc, chat_retention_h),
    )
    for col, filters, list_fn, check_fn, ret_h in specs:
        docs = store.list_col(col, *filters)
        if docs is None:
            completed = False
            continue
        ids = list_fn(docs, now_dt=now_dt, retention_h=ret_h, limit=cap)
        deleted = 0
        for did in ids:
            if callable(should_stop) and should_stop():
                out[col] = deleted
                return out, False
            live = store.get_doc(f"{col}/{did}")
            ok, _ = check_fn(live, now_dt=now_dt, retention_h=ret_h)
            if not ok or not isinstance(live, dict):
                continue
            if not archive_doc_jsonl(archive_dir, col, live, now_dt=now_dt):
                completed = False
                continue
            if store.delete_doc(f"{col}/{did}"):
                deleted += 1
        out[col] = deleted
        if len(ids) >= cap and deleted > 0:
            completed = False
    return out, completed


def build_needs_owner_card(
    job: dict[str, Any],
    reason: str,
    now_s: str,
    card_override: dict[str, Any] | None = None,
    *,
    is_in_flight_stop: bool = False,
) -> tuple[str, dict[str, Any], str]:
    """Build a plain-German 1-click owner card for queue-worker NEEDS_OWNER states."""
    jid = str(job.get("id") or job.get("idempotency_key") or "job")
    job_label = str(job.get("job_key") or jid)
    card = dict(card_override or {})
    ctx = job.get("ctx") if isinstance(job.get("ctx"), dict) else {}
    custom_cid = str(card.pop("card_id", "") or "").strip()
    cid = custom_cid if (custom_cid and VALID_SLUG_RE.match(custom_cid)) else f"qcard-{jid}"
    ctx_thema, ctx_summary = str(ctx.get("thema") or "").strip(), str(ctx.get("summary") or "").strip()
    raw_flat = " ".join(str(reason or "").replace("\\n", " ").split()).strip()
    clean_reason = sanitize_owner_text(raw_flat, max_len=200) or "Details siehe Protokoll."
    if is_in_flight_stop:
        default_thema = ctx_thema or f"Ausführung gestoppt: {job_label}"
        default_text = (
            f"Der Auftrag `{job_label}` wurde beim Ausführen gestoppt und aus Sicherheitsgründen "
            f"nicht automatisch wiederholt (verhindert Doppel-Aktionen).\n\n"
            f"Ursache: {clean_reason}\n\n"
            f"• Erneut ausführen: startet den Auftrag noch einmal neu\n"
            f"• Abbrechen: schließt den Auftrag endgültig ohne Neustart"
        )
        default_karte: dict[str, Any] = {
            "typ": "text", "text": default_text, "knoepfe": ["ja", "nein"],
            "button_labels": {"ja": "↻ Erneut ausführen", "nein": "✗ Abbrechen"},
            "click_effect": "↻ Erneut ausführen startet den Auftrag noch einmal · ✗ Abbrechen beendet ihn endgültig",
            "warum": clean_reason[:160], "haengt_daran": f"Queue-Job {jid}",
        }
    else:
        default_thema = ctx_thema or f"Freigabe nötig: {job_label}"
        default_text = (
            f"{ctx_summary}\n\nGrund: {clean_reason}"
            if ctx_summary
            else f"Auftrag `{job_label}` wartet auf deine 1-Klick-Freigabe.\nGrund: {clean_reason}"
        )
        default_karte = {
            "typ": "text", "text": default_text, "knoepfe": ["ja", "nein"],
            "click_effect": "⚙️ Freigeben startet den Auftrag · Ablehnen bricht ihn ab",
            "warum": clean_reason[:160], "haengt_daran": f"Queue-Job {jid}",
        }
    for k, v in {
        "arm": str(job.get("scope") or "Octo"), "scope": str(job.get("scope") or ""), "thema": default_thema[:110],
        "status": "offen", "braucht": "klick", "erstellt": now_s, "quelle": "queue-worker", "queue_job_id": jid,
        "karte": default_karte,
    }.items():
        card.setdefault(k, v)
    return cid, card, default_text


# ---------------------------------------------------------------------------
# Runner-Agnostic Long-Term Semantic Memory Primitives (Firestore memory/*)
# ---------------------------------------------------------------------------

MEMORY_TOPIC_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,47}$")
MEMORY_KEY_RE = re.compile(r"^[a-z0-9][a-z0-9_]{0,63}$")
MEMORY_RESERVED_TOPICS = frozenset({"index", "readme"})
MEMORY_ENTRY_PREFIX = "e_"
MAX_MEMORY_TOPICS = 40
MAX_MEMORY_ENTRIES_PER_TOPIC = 50
MAX_MEMORY_VALUE_LEN = 500
MAX_MEMORY_SUMMARY_LEN = 120
MAX_MEMORY_OPS_PER_TURN = 5
MAX_MEMORY_INDEX_LINES = 80
MAX_MEMORY_INDEX_BYTES = 2048


def _xml_tag_outside_code_re(tag: str) -> re.Pattern[str]:
    """Single-pass left-to-right tokenizer: code spans win when starting first; otherwise <TAG>...</TAG> matches atomically (preserving inner backticks)."""
    return re.compile(rf"```.*?```|`[^`\n]+`|(<{re.escape(tag)}>(.*?)</{re.escape(tag)}>)", re.S)


def is_valid_memory_topic(raw: Any) -> bool:
    if not isinstance(raw, str):
        return False
    t = raw.strip()
    return bool(t and t not in MEMORY_RESERVED_TOPICS and MEMORY_TOPIC_RE.fullmatch(t))


def is_valid_memory_key(raw: Any) -> bool:
    if not isinstance(raw, str):
        return False
    k = raw.strip()
    return bool(k and MEMORY_KEY_RE.fullmatch(k))


def memory_field_name(key: str) -> str:
    if not is_valid_memory_key(key):
        raise ValueError(f"invalid memory key: {key!r}")
    return f"{MEMORY_ENTRY_PREFIX}{key.strip()}"


def sanitize_memory_text(raw: Any, *, max_len: int = MAX_MEMORY_VALUE_LEN) -> str:
    """Normalize memory text to a bounded single-line string free of control chars."""
    s = str(raw or "").replace("\r", " ").replace("\n", " ").replace("\t", " ")
    s = re.sub(r"[\x00-\x1f\x7f]+", " ", s)
    s = " ".join(s.split()).strip()
    return truncate_at_word(s, max_len=max_len) if s else ""


def memory_active_entries(doc: dict[str, Any] | None) -> dict[str, dict[str, Any]]:
    """Return active (non-tombstoned) {key: entry_dict} from a Firestore memory/<topic> doc."""
    if not isinstance(doc, dict):
        return {}
    out: dict[str, dict[str, Any]] = {}
    for field, val in doc.items():
        if not isinstance(field, str) or not field.startswith(MEMORY_ENTRY_PREFIX):
            continue
        key = field[len(MEMORY_ENTRY_PREFIX):]
        if not is_valid_memory_key(key) or not isinstance(val, dict):
            continue
        if val.get("deleted"):
            continue
        txt = sanitize_memory_text(val.get("value"), max_len=MAX_MEMORY_VALUE_LEN)
        if not txt:
            continue
        out[key] = {
            "value": txt,
            "updated": str(val.get("updated") or "")[:32],
            "chat_id": str(val.get("chat_id") or "")[:64],
            "card_id": str(val.get("card_id") or "")[:80],
        }
    return dict(sorted(out.items()))


def memory_entry_hash(entry: dict[str, Any] | None) -> str:
    """Deterministic content hash for stale-base protection (absent/deleted vs active value)."""
    if not isinstance(entry, dict) or entry.get("deleted"):
        payload = "absent"
    else:
        val = sanitize_memory_text(entry.get("value"), max_len=MAX_MEMORY_VALUE_LEN)
        payload = f"active|{val}" if val else "absent"
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def strip_xml_tag(text: str, tag: str) -> str:
    """Remove all <TAG>...</TAG> blocks outside Markdown fenced/inline code spans (preserving inner backticks inside removed tags and code examples)."""
    if not text:
        return ""
    pat = _xml_tag_outside_code_re(tag)
    return pat.sub(lambda m: "" if m.group(1) is not None else m.group(0), text).strip()


def extract_memory_ops(
    raw_text: str,
    *,
    max_ops: int = MAX_MEMORY_OPS_PER_TURN,
) -> list[dict[str, str]]:
    """Parse validated <MEMORY>{...}</MEMORY> tags outside Markdown code blocks.

    Supports only `op` in ("set", "delete"). Deduplicates by (topic, key) (last wins)
    and enforces a hard cap per turn.
    """
    if not raw_text:
        return []
    pat = _xml_tag_outside_code_re("MEMORY")
    dedup: dict[tuple[str, str], dict[str, str]] = {}
    order: list[tuple[str, str]] = []
    for m in pat.finditer(raw_text):
        inner = m.group(2)
        if inner is None:
            continue
        try:
            obj = json.loads(inner.strip())
        except Exception:
            continue
        if not isinstance(obj, dict):
            continue
        op = str(obj.get("op") or "").strip().lower()
        topic = str(obj.get("topic") or "").strip().lower()
        key = str(obj.get("key") or "").strip().lower()
        if op not in ("set", "delete"):
            continue
        if not is_valid_memory_topic(topic) or not is_valid_memory_key(key):
            continue
        summary = sanitize_memory_text(obj.get("summary"), max_len=MAX_MEMORY_SUMMARY_LEN)
        if op == "set":
            val = sanitize_memory_text(obj.get("value"), max_len=MAX_MEMORY_VALUE_LEN)
            if not val:
                continue
        else:
            val = ""
        pair = (topic, key)
        if pair not in dedup:
            if len(order) >= max(1, int(max_ops)):
                continue
            order.append(pair)
        dedup[pair] = {
            "op": op,
            "topic": topic,
            "key": key,
            "value": val,
            "summary": summary,
        }
    return [dedup[pair] for pair in order]


def build_memory_index(
    topic_docs: Iterable[dict[str, Any]],
    *,
    max_lines: int = MAX_MEMORY_INDEX_LINES,
    max_bytes: int = MAX_MEMORY_INDEX_BYTES,
) -> tuple[str, str]:
    """Deterministically render a bounded Tier-0 index + hash from Firestore memory/* docs."""
    rows: list[tuple[str, str]] = []
    for doc in topic_docs:
        if not isinstance(doc, dict):
            continue
        topic = str(doc.get("id") or doc.get("topic") or "").strip().lower()
        if not is_valid_memory_topic(topic):
            continue
        active = memory_active_entries(doc)
        if not active:
            continue
        summary = sanitize_memory_text(doc.get("summary"), max_len=MAX_MEMORY_SUMMARY_LEN)
        keys = list(active.keys())
        key_preview = ", ".join(keys[:6]) + (f", +{len(keys) - 6}" if len(keys) > 6 else "")
        if summary:
            line = f"- {topic} ({len(active)}): {summary} [{key_preview}]"
        else:
            line = f"- {topic} ({len(active)}): {key_preview}"
        rows.append((topic, truncate_at_word(line, max_len=160)))
    if not rows:
        return "", ""
    rows.sort(key=lambda r: r[0])

    line_cap = max(2, int(max_lines))
    byte_cap = max(128, int(max_bytes))
    lines: list[str] = []
    used_bytes = 0
    for idx, (_, line) in enumerate(rows):
        remaining = len(rows) - idx
        overflow_note = f"... (+{remaining} weitere Topics; `octo-store list memory`)"
        overflow_bytes = len(overflow_note.encode("utf-8")) + 1
        line_bytes = len(line.encode("utf-8")) + (1 if lines else 0)
        needs_reserve = remaining > 1
        reserve_lines = 1 if needs_reserve else 0
        reserve_bytes = overflow_bytes if needs_reserve else 0
        if len(lines) + 1 + reserve_lines > line_cap or used_bytes + line_bytes + reserve_bytes > byte_cap:
            lines.append(overflow_note)
            break
        lines.append(line)
        used_bytes += line_bytes

    text = "\n".join(lines).strip()
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()[:16] if text else ""
    return text, digest


def format_memory_diff(ops: Iterable[dict[str, Any]]) -> tuple[str, str]:
    """Render before/after diff strings for Board UI `karte.proof = {type:'diff', before, after}`."""
    before_lines: list[str] = []
    after_lines: list[str] = []
    for item in ops:
        topic = str(item.get("topic") or "")
        key = str(item.get("key") or "")
        op = str(item.get("op") or "set")
        old_val = str(item.get("old_value") or "").strip()
        new_val = str(item.get("value") or "").strip()
        before_lines.append(f"{topic}.{key} = {old_val if old_val else '(nicht vorhanden)'}")
        if op == "delete":
            after_lines.append(f"{topic}.{key} = (gelöscht)")
        else:
            after_lines.append(f"{topic}.{key} = {new_val}")
    return "\n".join(before_lines), "\n".join(after_lines)


def goal_doc_to_periodic_spec(
    goal_doc: dict[str, Any],
    *,
    core_dir: pathlib.Path,
    workspace_dir: pathlib.Path | None = None,
) -> dict[str, Any] | None:
    """Convert an enabled Firestore `goals/*` document into a v3 periodic job spec.

    Returns None for disabled or `setup_pending` goals, or goals without a runnable entrypoint/verifier.
    Caller must still validate `spec["cmd"]` against `allowed_cmd_prefixes`.
    """
    if (
        not isinstance(goal_doc, dict)
        or goal_doc.get("enabled", True) is False
        or goal_doc.get("active", True) is False
        or goal_doc.get("paused") is True
    ):
        return None
    status = str(goal_doc.get("status") or "").strip().lower()
    if status in ("setup_pending", "paused", "disabled", "archived"):
        return None
    gid = str(goal_doc.get("id") or "").strip()
    scope = str(goal_doc.get("scope") or gid).strip()
    job_key = str(goal_doc.get("job_key") or scope).strip()
    if not scope or not job_key or not is_safe_doc_id(scope) or not is_safe_doc_id(job_key):
        return None

    cmd: list[str] = []
    raw_cmd = goal_doc.get("cmd")
    if isinstance(raw_cmd, list) and raw_cmd and all(isinstance(x, str) and x.strip() for x in raw_cmd):
        cmd = [os.path.expanduser(x.strip()) if i == 0 else x.strip() for i, x in enumerate(raw_cmd)]
    else:
        ep = str(goal_doc.get("entrypoint") or "").strip()
        if ep:
            ep_path = os.path.expanduser(ep)
            ep_args = goal_doc.get("entrypoint_args")
            extra = [str(a) for a in ep_args if isinstance(a, str) and a] if isinstance(ep_args, list) else []
            cmd = [ep_path, *extra]
        else:
            check_cmd = str(goal_doc.get("check_cmd") or "").strip()
            has_legacy_check = bool(
                workspace_dir
                and (
                    (workspace_dir / "goals" / scope / "check.py").is_file()
                    or (workspace_dir / "goals" / scope / "check.sh").is_file()
                )
            )
            if check_cmd.startswith("octo-goal-check") or has_legacy_check:
                cmd = [str(core_dir / "octo-goal-check"), "--v3", scope]
    if not cmd:
        return None

    try:
        if goal_doc.get("interval_s") is not None:
            interval_s = max(60, int(goal_doc["interval_s"]))
        else:
            interval_s = max(60, int(goal_doc.get("check_every_min") or 60) * 60)
    except (TypeError, ValueError):
        interval_s = 3600

    lane = str(goal_doc.get("lane") or "fast").strip().lower()
    if lane not in ("fast", "slow"):
        lane = "fast"
    try:
        priority = int(goal_doc["priority"]) if goal_doc.get("priority") is not None else 2
    except (TypeError, ValueError):
        priority = 2
    priority = max(0, min(2, priority))
    try:
        timeout_s = max(15, int(goal_doc.get("timeout_s") or (85 if lane == "fast" else 600)))
    except (TypeError, ValueError):
        timeout_s = 85 if lane == "fast" else 600

    raw_retry_mode = str(goal_doc.get("retry_mode") or "").strip().lower()
    if not raw_retry_mode:
        retry_mode = "safe_auto"
    elif raw_retry_mode in ("safe_auto", "no_auto_retry"):
        retry_mode = raw_retry_mode
    else:
        retry_mode = "no_auto_retry"
    action_class = str(goal_doc.get("action_class") or "self_heal").strip().lower() or "self_heal"

    spec: dict[str, Any] = {
        "job_key": job_key,
        "scope": scope,
        "lane": lane,
        "priority": priority,
        "interval_s": interval_s,
        "timeout_s": timeout_s,
        "retry_mode": retry_mode,
        "action_class": action_class,
        "cmd": cmd,
        "from_goal_doc": True,
    }
    resource = str(goal_doc.get("resource") or "").strip()
    if resource:
        spec["resource"] = resource
    return spec


def merge_periodic_goal_specs(
    configured_specs: Iterable[dict[str, Any]] | None,
    goal_docs: Iterable[dict[str, Any]] | None,
    *,
    core_dir: pathlib.Path,
    workspace_dir: pathlib.Path | None = None,
    is_allowed_fn=None,
) -> list[dict[str, Any]]:
    """Merge explicit `core.periodic_jobs` with enabled v3 `goals/*` specs (allowed_prefixes-gated)."""
    specs = [dict(s) for s in (configured_specs or ()) if isinstance(s, dict)]
    covered_scopes = {str(s.get("scope") or "").strip().lower() for s in specs if str(s.get("scope") or "").strip()}
    covered_jks = {str(s.get("job_key") or "").strip().lower() for s in specs if str(s.get("job_key") or "").strip()}
    for g in (goal_docs or ()):
        sp = goal_doc_to_periodic_spec(g, core_dir=core_dir, workspace_dir=workspace_dir)
        if not sp:
            continue
        sc_l = str(sp.get("scope") or "").strip().lower()
        jk_l = str(sp.get("job_key") or "").strip().lower()
        if sc_l in covered_scopes or jk_l in covered_jks:
            continue
        if is_allowed_fn is not None and not is_allowed_fn(sp["cmd"]):
            continue
        covered_scopes.add(sc_l)
        covered_jks.add(jk_l)
        specs.append(sp)
    return specs


def is_cmd_allowed(argv: list[str], allowed_prefixes: list[str]) -> bool:
    """Strict path-boundary allowlist: prevents sibling-dir bypasses & `..` traversal."""
    if not isinstance(argv, list) or not argv or not all(isinstance(x, str) and x for x in argv):
        return False
    exe_res = pathlib.Path(argv[0]).expanduser().resolve(strict=False)
    for raw_pref in allowed_prefixes:
        if not raw_pref:
            continue
        expanded = pathlib.Path(raw_pref).expanduser()
        if str(raw_pref).endswith(os.sep) or expanded.is_dir():
            if exe_res.is_relative_to(expanded.resolve(strict=False)):
                return True
        elif exe_res.parent == expanded.parent.resolve(strict=False) and exe_res.name.startswith(expanded.name):
            return True
    return False


def apply_card_outcome(store: Any, job: dict[str, Any], outcome: str, feedback: str = "") -> str:
    """Explicit 3-way card outcome handler (approve / reject / revise) preserving scope & job_key."""
    oc = (outcome or "").strip().lower()
    jid, ctx, now_s = str(job.get("id") or job.get("idempotency_key") or "job"), dict(job.get("ctx") or {}), now_iso()
    base = {
        "lane": job.get("lane") or "fast", "priority": int(job.get("priority", 1)),
        "resource": job.get("resource") or "", "scope": str(job.get("scope") or "all"),
        "job_key": str(job.get("job_key") or jid), "type": str(job.get("type") or "cmd"),
        "attempt": 0, "in_flight": False, "updated_at": now_s,
    }
    def _must(ok: bool, msg: str) -> None:
        if not ok:
            raise RuntimeError(msg)
    is_per = jid.startswith("per-")
    if oc == "reject":
        if is_per:
            return "PER_PROTECTED"
        _must(store.update_doc(f"queue/{jid}", {"status": "GREEN", "in_flight": False, "summary": "closed_by_owner_reject", "updated_at": now_s}), f"update queue/{jid} failed")
        return "GREEN"
    if oc == "approve":
        fid = str(ctx.get("approve_job_id") or f"{jid}-approved")
        _must(store.set_doc(f"queue/{fid}", {
            **base, "idempotency_key": fid, "status": "queued", "run_at": str(ctx.get("approve_run_at") or now_s),
            "retry_mode": job.get("retry_mode") or "no_auto_retry", "action_class": job.get("action_class") or "external",
            "owner_approved": True, "cmd": ctx.get("approve_cmd") or job.get("cmd") or [], "ctx": ctx,
        }), f"set queue/{fid} failed")
        if not is_per:
            _must(store.update_doc(f"queue/{jid}", {"status": "GREEN", "in_flight": False, "summary": f"approved->{fid}", "updated_at": now_s}), f"update queue/{jid} failed")
        return fid
    if oc == "revise":
        rid = str(ctx.get("revise_job_id") or f"{jid}-rev-{int(time.time())}")
        ctx["owner_feedback"], has_rev_cmd = feedback, bool(ctx.get("revise_cmd"))
        _must(store.set_doc(f"queue/{rid}", {
            **base, "idempotency_key": rid, "status": "queued", "run_at": now_s,
            "retry_mode": "safe_auto" if has_rev_cmd else str(job.get("retry_mode") or "no_auto_retry"),
            "action_class": "self_heal" if has_rev_cmd else str(job.get("action_class") or "external"),
            "owner_approved": False, "cmd": ctx.get("revise_cmd") or job.get("cmd") or [], "ctx": ctx,
        }), f"set queue/{rid} failed")
        if not is_per:
            _must(store.update_doc(f"queue/{jid}", {"status": "GREEN", "in_flight": False, "summary": f"revise->{rid}", "updated_at": now_s}), f"update queue/{jid} failed")
        return rid
    raise ValueError(f"unsupported card outcome: {outcome}")







