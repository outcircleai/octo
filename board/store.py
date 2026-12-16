#!/usr/bin/env python3
"""board/store.py: Firestore backend + Google Auth/WebPush/Deepgram helpers for Octo Slim Board."""
from __future__ import annotations

import hashlib
import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable

from octo_goals import sanitize_goal_doc
from octo_policy import (
    action_version,
    is_stopped,
    required_scopes_for_action,
    validate_action,
    validate_action_patch,
)
from octo_store import StoreError, is_safe_doc_id

ALLOWED_DG_HOSTS = frozenset({"api.deepgram.com", "api.eu.deepgram.com"})
SYSTEM_KINDS = frozenset({"mcp", "api", "website", "oauth"})
SYSTEM_STATUSES = frozenset({"connected", "unchecked", "red"})
ENV_NAME_RE = re.compile(r"^[A-Z][A-Z0-9_]{1,63}$")
SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
SECRET_LEAK_RE = re.compile(
    r"(?i)(?:sk-(?:live_|test_)?[A-Za-z0-9_-]{16,}|AIza[0-9A-Za-z_-]{30,}|GOCSPX-[0-9A-Za-z_-]{16,}|"
    r"AKIA[0-9A-Z]{16}|gh[pousr]_[A-Za-z0-9]{24,}|github_pat_[A-Za-z0-9_]{20,}|xox[baprs]-[A-Za-z0-9-]{10,}|"
    r"ya29\.[0-9A-Za-z._-]{20,}|1//0[0-9A-Za-z_-]{20,}|bearer\s+[A-Za-z0-9._~+/-]{20,}|-----BEGIN)"
)
BUILTIN_APPS: tuple[dict[str, Any], ...] = (
    {"id": "meeting", "name": "Meeting-Assistent", "description": "Live-Briefing, Mitschrift & offene Fragen für Calls.", "url": "", "builtin": True, "enabled": False},
    {"id": "chrome-bridge", "name": "VM Chrome Bridge", "description": "24/7 authentifizierter Browser auf der VM (Allowlist-geschützt).", "url": "", "builtin": True, "enabled": False},
    {"id": "mail-triage", "name": "Mail-Triage", "description": "Gmail & Drive Beleg-Sortierung mit deterministischem Sicherheits-Airbag.", "url": "", "builtin": True, "enabled": True},
)


def _safe_https_url(val: str) -> str:
    s = str(val or "").strip()
    if not s or len(s) > 400 or any(c.isspace() for c in s):
        return ""
    p = urllib.parse.urlparse(s)
    if p.scheme.lower() != "https" or not p.netloc or p.username or p.password:
        return ""
    return s


def merge_apps_catalog(raw_doc: dict[str, Any] | None) -> list[dict[str, Any]]:
    stored = dict((raw_doc or {}).get("items") or {}) if isinstance(raw_doc, dict) else {}
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for base in BUILTIN_APPS:
        aid = base["id"]
        seen.add(aid)
        ov = stored.get(aid) if isinstance(stored.get(aid), dict) else {}
        out.append({
            **base,
            "enabled": ov.get("enabled") if isinstance(ov.get("enabled"), bool) else base["enabled"],
            "url": _safe_https_url(str(ov.get("url") or base["url"])),
            "updated_at": str(ov.get("updated_at") or ""),
        })
    for aid, rec in sorted(stored.items()):
        if aid in seen or not isinstance(rec, dict) or not is_safe_doc_id(aid):
            continue
        out.append({
            "id": aid,
            "name": str(rec.get("name") or aid)[:80],
            "description": str(rec.get("description") or "")[:200],
            "url": _safe_https_url(str(rec.get("url") or "")),
            "builtin": False,
            "enabled": rec.get("enabled") is True,
            "updated_at": str(rec.get("updated_at") or ""),
        })
    return out


def list_systems_from_doc(raw_doc: dict[str, Any] | None) -> list[dict[str, Any]]:
    items = dict((raw_doc or {}).get("items") or {}) if isinstance(raw_doc, dict) else {}
    out = [{"id": k, **v} for k, v in items.items() if isinstance(v, dict) and is_safe_doc_id(k)]
    return sorted(out, key=lambda x: (str(x.get("kind") or ""), str(x.get("name") or "").lower()))


def normalize_inventory_doc(raw_doc: dict[str, Any] | None) -> dict[str, Any]:
    if not isinstance(raw_doc, dict):
        return {"updated_at": "", "items": []}
    raw_items = raw_doc.get("items") if isinstance(raw_doc.get("items"), list) else []
    items = [dict(x) for x in raw_items[:40] if isinstance(x, dict) and str(x.get("name") or "").strip()]
    return {"updated_at": str(raw_doc.get("updated_at") or ""), "items": items}


def upsert_system_entry(store: Any, body: dict[str, Any], *, now_s: str) -> tuple[int, dict[str, Any]]:
    name = str(body.get("name") or "").strip()[:80]
    kind = str(body.get("kind") or "").strip().lower()
    target = str(body.get("target") or "").strip()[:400]
    note = str(body.get("note") or "").strip()[:200]
    secret_env = str(body.get("secret_env") or "").strip()
    status = str(body.get("status") or "unchecked").strip().lower()
    if not name or kind not in SYSTEM_KINDS or not target:
        return 400, {"error": "invalid_system_fields"}
    if status not in SYSTEM_STATUSES:
        return 400, {"error": "invalid_system_status"}
    if SECRET_LEAK_RE.search(f"{name}\n{target}\n{note}\n{secret_env}"):
        return 400, {"error": "secret_not_allowed_in_firestore"}
    if secret_env and not ENV_NAME_RE.fullmatch(secret_env):
        return 400, {"error": "invalid_secret_env_name"}
    if kind in ("website", "api"):
        if not _safe_https_url(target):
            return 400, {"error": "target_must_be_https_url"}
    elif kind == "mcp":
        if not (_safe_https_url(target) or SLUG_RE.fullmatch(target)):
            return 400, {"error": "invalid_mcp_target"}
    raw_sid = str(body.get("id") or re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-") or "sys")[:48]
    sid = raw_sid if is_safe_doc_id(raw_sid) else f"sys-{hashlib.sha256(name.encode('utf-8')).hexdigest()[:8]}"
    cur = dict((store.get_doc("system", "systems") or {}).get("items") or {})
    if sid not in cur and len(cur) >= 40:
        return 400, {"error": "systems_limit_reached"}
    rec = {"name": name, "kind": kind, "target": target, "note": note, "secret_env": secret_env, "status": status, "updated_at": now_s}
    cur[sid] = rec
    store.set_doc("system", "systems", {"items": cur, "updated_at": now_s})
    return 200, {"ok": True, "id": sid, **rec}


def delete_system_entry(store: Any, sid: str, *, now_s: str) -> tuple[int, dict[str, Any]]:
    if not is_safe_doc_id(sid):
        return 400, {"error": "invalid_system_id"}
    cur = dict((store.get_doc("system", "systems") or {}).get("items") or {})
    if sid not in cur:
        return 404, {"error": "system_not_found"}
    cur.pop(sid, None)
    store.set_doc("system", "systems", {"items": cur, "updated_at": now_s})
    return 200, {"ok": True, "deleted": sid}


def upsert_app_entry(store: Any, body: dict[str, Any], *, now_s: str) -> tuple[int, dict[str, Any]]:
    name = str(body.get("name") or "").strip()[:80]
    desc = str(body.get("description") or "").strip()[:200]
    url_raw = str(body.get("url") or "").strip()
    url = _safe_https_url(url_raw) if url_raw else ""
    if not name or (url_raw and not url):
        return 400, {"error": "invalid_app_fields"}
    if SECRET_LEAK_RE.search(f"{name}\n{desc}\n{url}"):
        return 400, {"error": "secret_not_allowed_in_firestore"}
    raw_aid = str(body.get("id") or re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-") or "app")[:48]
    if not is_safe_doc_id(raw_aid):
        return 400, {"error": "invalid_app_id"}
    cur = dict((store.get_doc("system", "apps") or {}).get("items") or {})
    if raw_aid not in cur and len(cur) >= 30:
        return 400, {"error": "apps_limit_reached"}
    rec = {"name": name, "description": desc, "url": url, "enabled": body.get("enabled") is not False, "updated_at": now_s}
    cur[raw_aid] = rec
    store.set_doc("system", "apps", {"items": cur, "updated_at": now_s})
    return 200, {"ok": True, "id": raw_aid, **rec}


def toggle_app_entry(store: Any, aid: str, enabled: Any, *, now_s: str) -> tuple[int, dict[str, Any]]:
    if not is_safe_doc_id(aid) or not isinstance(enabled, bool):
        return 400, {"error": "invalid_app_toggle"}
    builtin_ids = {b["id"] for b in BUILTIN_APPS}
    cur = dict((store.get_doc("system", "apps") or {}).get("items") or {})
    if aid not in builtin_ids and aid not in cur:
        return 404, {"error": "app_not_found"}
    rec = dict(cur.get(aid) or {})
    rec["enabled"] = enabled
    rec["updated_at"] = now_s
    cur[aid] = rec
    store.set_doc("system", "apps", {"items": cur, "updated_at": now_s})
    return 200, {"ok": True, "id": aid, "enabled": enabled}


def delete_app_entry(store: Any, aid: str, *, now_s: str) -> tuple[int, dict[str, Any]]:
    if not is_safe_doc_id(aid):
        return 400, {"error": "invalid_app_id"}
    if aid in {b["id"] for b in BUILTIN_APPS}:
        return 400, {"error": "builtin_app_cannot_be_deleted"}
    cur = dict((store.get_doc("system", "apps") or {}).get("items") or {})
    if aid not in cur:
        return 404, {"error": "app_not_found"}
    cur.pop(aid, None)
    store.set_doc("system", "apps", {"items": cur, "updated_at": now_s})
    return 200, {"ok": True, "deleted": aid}


def enqueue_goal_run(store: Any, gid: str, *, stops: set[str], now_s: str, user: str) -> tuple[int, dict[str, Any]]:
    if not is_safe_doc_id(gid):
        return 400, {"error": "invalid_goal_id"}
    goal = store.get_doc("goals", gid)
    if not isinstance(goal, dict):
        return 404, {"error": "goal_not_found"}
    if goal.get("paused") is True:
        return 409, {"error": "goal_paused"}
    scope = str(goal.get("scope") or "all").strip().lower() or "all"
    if is_stopped(stops, scope):
        return 423, {"error": "not_aus_active"}
    cmd = goal.get("cmd")
    has_cmd = isinstance(cmd, list) and bool(cmd) and all(isinstance(x, str) and x.strip() for x in cmd)
    prompt = str(goal.get("prompt") or "").strip()[:1200]
    if not has_cmd and not prompt:
        return 400, {"error": "goal_has_no_runnable_cmd"}
    ts_tag = re.sub(r"[^0-9]", "", now_s)[:14] or "now"
    qid = f"goalrun-{gid[:60]}-{ts_tag}"
    if not is_safe_doc_id(qid):
        qid = f"goalrun-{hashlib.sha256(f'{gid}:{now_s}'.encode('utf-8')).hexdigest()[:12]}"
    if store.get_doc("queue", qid) is not None:
        return 409, {"error": "goal_run_already_queued"}
    qdoc: dict[str, Any] = {
        "idempotency_key": qid, "type": "goal", "goal_id": gid, "status": "queued",
        "lane": "slow" if (not has_cmd or str(goal.get("lane") or "") == "slow") else "fast",
        "priority": 0, "run_at": now_s, "scope": scope,
        "retry_mode": "safe_auto" if (has_cmd and str(goal.get("retry_mode") or "") == "safe_auto") else "no_auto_retry",
        "attempt": 0, "in_flight": False, "owner_approved": True, "requested_by": user, "updated_at": now_s,
    }
    if has_cmd:
        qdoc["cmd"] = [str(x) for x in cmd]
    else:
        qdoc["prompt"] = prompt
        if isinstance(goal.get("mcps"), list) and goal["mcps"]:
            qdoc["mcps"] = [str(m) for m in goal["mcps"][:10]]
    if goal.get("timeout_s"):
        try:
            qdoc["timeout_s"] = max(10, min(1800, int(goal["timeout_s"])))
        except (TypeError, ValueError):
            pass
    store.set_doc("queue", qid, qdoc)
    return 200, {"ok": True, "goal_id": gid, "queue_id": qid}


def upsert_goal_entry(store: Any, body: dict[str, Any], *, now_s: str) -> tuple[int, dict[str, Any]]:
    if body.get("cmd") is not None:
        return 400, {"error": "cmd_not_allowed_from_web_ui"}
    prompt = str(body.get("prompt") or "").strip()[:1200]
    name = str(body.get("name") or "").strip()[:120]
    if not name or not prompt:
        return 400, {"error": "missing_goal_name_or_prompt"}
    if SECRET_LEAK_RE.search(f"{name}\n{prompt}\n{body.get('green_criterion') or ''}\n{body.get('proof') or ''}"):
        return 400, {"error": "secret_not_allowed_in_firestore"}
    raw_gid = str(body.get("id") or re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-") or "goal")[:48]
    gid = raw_gid if is_safe_doc_id(raw_gid) else f"goal-{hashlib.sha256(name.encode('utf-8')).hexdigest()[:8]}"
    existing = store.get_doc("goals", gid)
    if isinstance(existing, dict) and existing.get("cmd"):
        return 409, {"error": "cannot_overwrite_script_goal"}
    doc, err = sanitize_goal_doc(gid, {
        "name": name, "scope": body.get("scope") or "all", "prompt": prompt, "mcps": body.get("mcps"),
        "green_criterion": body.get("green_criterion") or "", "proof": body.get("proof") or "",
        "daily_at": body.get("daily_at") or "", "interval_s": body.get("interval_s"),
        "lane": "slow", "retry_mode": "no_auto_retry", "heal_enabled": False, "paused": body.get("paused") is True,
    }, now_iso=now_s)
    if err or doc is None:
        return 400, {"error": err or "invalid_goal"}
    store.set_doc("goals", gid, doc)
    return 200, {"ok": True, "id": gid, **doc}


def delete_goal_entry(store: Any, gid: str) -> tuple[int, dict[str, Any]]:
    if not is_safe_doc_id(gid):
        return 400, {"error": "invalid_goal_id"}
    existing = store.get_doc("goals", gid)
    if existing is None:
        return 404, {"error": "goal_not_found"}
    if isinstance(existing, dict) and existing.get("cmd"):
        return 409, {"error": "cannot_delete_script_goal"}
    store.delete_doc("goals", gid)
    return 200, {"ok": True, "deleted": gid}


def toggle_goal_paused(store: Any, gid: str, paused: Any, *, now_s: str) -> tuple[int, dict[str, Any]]:
    if not is_safe_doc_id(gid) or not isinstance(paused, bool):
        return 400, {"error": "invalid_goal_toggle"}
    if store.get_doc("goals", gid) is None:
        return 404, {"error": "goal_not_found"}
    store.update_doc("goals", gid, {"paused": paused, "updated_at": now_s})
    return 200, {"ok": True, "goal_id": gid, "paused": paused}


def _approved_queue_doc(cid: str, canonical: dict[str, Any], scope: str, now_s: str) -> dict[str, Any]:
    return {
        "idempotency_key": f"card-{cid}",
        "type": "action",
        "status": "queued",
        "lane": "fast",
        "priority": 0,
        "run_at": now_s,
        "scope": scope,
        "card_id": cid,
        "action": canonical,
        "retry_mode": canonical["retry_mode"],
        "owner_approved": True,
        "in_flight": False,
        "attempt": 0,
        "updated_at": now_s,
    }


class FirestoreBoardStore:
    """Cloud Run Firestore backend using server-side filters and native transactions."""

    def __init__(self, client: Any | None = None):
        from google.cloud import firestore  # type: ignore[import-untyped]

        self._fs = firestore
        self.db = client or firestore.Client(database=os.environ.get("FIRESTORE_DATABASE") or "(default)")

    def _rows(self, q: Any) -> list[dict[str, Any]]:
        return [{"id": d.id, **(d.to_dict() or {})} for d in q.stream()]

    def list_bootstrap(self) -> dict[str, Any]:
        desc = self._fs.Query.DESCENDING
        active = self._rows(self.db.collection("cards").where("status", "in", ["open", "executing"]).limit(100))
        recent = self._rows(self.db.collection("cards").order_by("updated_at", direction=desc).limit(40))
        by_id = {c["id"]: c for c in recent}
        by_id.update({c["id"]: c for c in active})
        cards = sorted(by_id.values(), key=lambda c: str(c.get("updated_at") or ""), reverse=True)[:100]
        raw_chat = list(reversed(self._rows(self.db.collection("chat").order_by("created_at", direction=desc).limit(160))))
        chat = [m for m in raw_chat if m.get("archived") is not True]
        rules = self._rows(self.db.collection("rules").limit(200))
        goals = self._rows(self.db.collection("goals").limit(50))
        activity = self._rows(self.db.collection("activity").order_by("ts", direction=desc).limit(80))
        stopps = self._rows(self.db.collection("stopps").limit(20))
        hdoc = self.db.collection("system").document("health").get()
        cdoc = self.db.collection("system").document("chat_config").get()
        sdoc = self.db.collection("system").document("systems").get()
        adoc = self.db.collection("system").document("apps").get()
        idoc = self.db.collection("system").document("inventory").get()
        return {
            "cards": cards, "goals": goals, "chat": chat, "rules": rules, "activity": activity, "stopps": stopps,
            "health": hdoc.to_dict() if hdoc.exists else {},
            "chat_config": cdoc.to_dict() if cdoc.exists else {},
            "systems": list_systems_from_doc(sdoc.to_dict() if sdoc.exists else None),
            "apps": merge_apps_catalog(adoc.to_dict() if adoc.exists else None),
            "inventory": normalize_inventory_doc(idoc.to_dict() if idoc.exists else None),
        }

    def list_stopps(self) -> list[dict[str, Any]]:
        try:
            return self._rows(self.db.collection("stopps").limit(20))
        except Exception as exc:
            raise StoreError(f"stopps read failed: {exc}") from exc

    def get_doc(self, col: str, doc_id: str) -> dict[str, Any] | None:
        snap = self.db.collection(col).document(doc_id).get()
        return {"id": snap.id, **(snap.to_dict() or {})} if snap.exists else None

    def set_doc(self, col: str, doc_id: str, data: dict[str, Any]) -> None:
        self.db.collection(col).document(doc_id).set({k: v for k, v in data.items() if k != "id"})

    def update_doc(self, col: str, doc_id: str, patch: dict[str, Any]) -> None:
        self.db.collection(col).document(doc_id).set({k: v for k, v in patch.items() if k != "id"}, merge=True)

    def delete_doc(self, col: str, doc_id: str) -> None:
        self.db.collection(col).document(doc_id).delete()

    def archive_chat_thread(self, tid: str, *, now_s: str) -> int:
        desc = self._fs.Query.DESCENDING
        snaps = list(self.db.collection("chat").order_by("created_at", direction=desc).limit(200).stream())
        count = 0
        for snap in snaps:
            d = snap.to_dict() or {}
            if d.get("archived") is True:
                continue
            doc_tid = str(d.get("thread_id") or "default").strip() or "default"
            if doc_tid != tid or str(d.get("card_id") or "").strip():
                continue
            patch: dict[str, Any] = {"archived": True, "updated_at": now_s}
            if str(d.get("status") or "") in ("open", "streaming"):
                patch["cancel_requested"] = True
            snap.reference.set(patch, merge=True)
            count += 1
        return count

    def approve_card_tx(
        self,
        cid: str,
        *,
        expected_version: str,
        user: str,
        now_s: str,
        allowed_drive_folders: set[str],
        stops: set[str],
    ) -> tuple[int, dict[str, Any]]:
        card_ref = self.db.collection("cards").document(cid)
        q_ref = self.db.collection("queue").document(f"card-{cid}")

        @self._fs.transactional
        def _tx(tx: Any) -> tuple[int, dict[str, Any]]:
            csnap = card_ref.get(transaction=tx)
            if not csnap.exists:
                return 404, {"error": "card_not_found"}
            card = csnap.to_dict() or {}
            if str(card.get("status") or "") != "open":
                return 409, {"error": f"card_not_open:{card.get('status')}"}
            if not expected_version or str(card.get("action_version") or "") != expected_version:
                return 409, {"error": "action_version_mismatch"}
            canonical, err = validate_action(card.get("action") or {}, allowed_drive_folders=allowed_drive_folders)
            if err or canonical is None:
                return 400, {"error": f"invalid_action:{err}"}
            if action_version(canonical) != expected_version:
                return 409, {"error": "action_version_mismatch"}
            scope = str(card.get("scope") or card.get("source") or "all").strip().lower() or "all"
            src_scope = str(card.get("source") or "").strip().lower()
            if (
                is_stopped(stops, scope)
                or (src_scope and is_stopped(stops, src_scope))
                or any(is_stopped(stops, sc) for sc in required_scopes_for_action(canonical))
            ):
                return 423, {"error": "not_aus_active"}
            if q_ref.get(transaction=tx).exists:
                return 409, {"error": "queue_job_exists"}
            tx.update(card_ref, {"status": "executing", "approved_by": user, "updated_at": now_s})
            tx.create(q_ref, _approved_queue_doc(cid, canonical, scope, now_s))
            return 200, {"ok": True, "card_id": cid, "queue_id": f"card-{cid}"}

        return _tx(self.db.transaction())

    def reject_card_tx(self, cid: str, *, user: str, note: str, now_s: str) -> tuple[int, dict[str, Any]]:
        card_ref = self.db.collection("cards").document(cid)

        @self._fs.transactional
        def _tx(tx: Any) -> tuple[int, dict[str, Any]]:
            csnap = card_ref.get(transaction=tx)
            if not csnap.exists:
                return 404, {"error": "card_not_found"}
            card = csnap.to_dict() or {}
            if str(card.get("status") or "") != "open":
                return 409, {"error": f"card_not_open:{card.get('status')}"}
            tx.update(card_ref, {"status": "rejected", "rejected_by": user, "result_note": note[:240], "updated_at": now_s})
            return 200, {"ok": True, "card_id": cid}

        return _tx(self.db.transaction())

    def apply_patch_tx(self, mid: str, *, now_s: str, allowed_drive_folders: set[str]) -> tuple[int, dict[str, Any]]:
        msg_ref = self.db.collection("chat").document(mid)
        msnap = msg_ref.get()
        if not msnap.exists:
            return 404, {"error": "chat_not_found"}
        cid = str((msnap.to_dict() or {}).get("card_id") or "").strip()
        if not is_safe_doc_id(cid):
            return 400, {"error": "invalid_card_id"}
        card_ref = self.db.collection("cards").document(cid)

        @self._fs.transactional
        def _tx(tx: Any) -> tuple[int, dict[str, Any]]:
            m = msg_ref.get(transaction=tx).to_dict() or {}
            if str(m.get("card_id") or "").strip() != cid:
                return 409, {"error": "card_id_mismatch"}
            if m.get("patch_applied") is True:
                return 409, {"error": "patch_already_applied"}
            patch, base_ver = m.get("proposed_patch"), str(m.get("base_action_version") or "").strip()
            if not isinstance(patch, dict) or not base_ver:
                return 400, {"error": "no_proposed_patch"}
            csnap = card_ref.get(transaction=tx)
            if not csnap.exists:
                return 404, {"error": "card_not_found"}
            card = csnap.to_dict() or {}
            if str(card.get("status") or "") != "open":
                return 409, {"error": f"card_not_open:{card.get('status')}"}
            if str(card.get("action_version") or "") != base_ver:
                return 409, {"error": "action_version_mismatch"}
            patched, err = validate_action_patch(card.get("action") or {}, patch, allowed_drive_folders=allowed_drive_folders)
            if err or patched is None:
                return 400, {"error": f"invalid_patch:{err}"}
            new_ver = action_version(patched)
            tx.update(card_ref, {"action": patched, "action_version": new_ver, "updated_at": now_s})
            tx.update(msg_ref, {"patch_applied": True, "applied_action_version": new_ver, "updated_at": now_s})
            return 200, {"ok": True, "card_id": cid, "action_version": new_ver, "action": patched}

        return _tx(self.db.transaction())


def _default_google_verifier(credential: str, client_id: str) -> dict[str, Any]:
    from google.auth.transport import requests as grequests  # type: ignore[import-untyped]
    from google.oauth2 import id_token  # type: ignore[import-untyped]

    return dict(id_token.verify_oauth2_token(credential, grequests.Request(), client_id))


def make_webpush_sender(vapid_private_key: str, vapid_subject: str) -> Callable[[dict[str, Any], str, str], bool]:
    """Build production pywebpush sender; returns False when a subscription is dead (404/410)."""

    def _send(sub: dict[str, Any], title: str, body: str) -> bool:
        from pywebpush import WebPushException, webpush  # type: ignore[import-untyped]

        payload = json.dumps({"title": title, "body": body}, ensure_ascii=False)
        try:
            webpush(
                subscription_info={"endpoint": sub["endpoint"], "keys": sub.get("keys") or {}},
                data=payload,
                vapid_private_key=vapid_private_key,
                vapid_claims={"sub": vapid_subject},
                ttl=3600,
            )
            return True
        except WebPushException as exc:
            status = getattr(getattr(exc, "response", None), "status_code", 0)
            if status in (404, 410):
                return False
            raise

    return _send


def default_deepgram_granter(api_key: str, host: str) -> dict[str, Any]:
    """Request a short-lived (30s) Deepgram WebSocket token without exposing the permanent key."""
    safe_host = host if host in ALLOWED_DG_HOSTS else "api.deepgram.com"
    req = urllib.request.Request(
        f"https://{safe_host}/v1/auth/grant",
        data=b'{"ttl_seconds":30}',
        headers={"Authorization": f"Token {api_key}", "Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=10) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    tok = str(data.get("access_token") or "").strip()
    if not tok:
        raise RuntimeError("deepgram_empty_token")
    return {"token": tok, "ws_url": f"wss://{safe_host}/v1/listen", "host": safe_host}
