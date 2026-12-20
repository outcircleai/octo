#!/usr/bin/env python3
"""board/store.py: Local SQLite WAL backend + optional WebPush helper for Octo Slim Board."""
from __future__ import annotations

import hashlib
import json
import os
import re
import urllib.parse
from datetime import datetime, timedelta, timezone
import secrets
from typing import Any, Callable

from octo_goals import clear_goal_queue_state, sync_red_health
from octo_policy import action_version, is_stopped, required_scopes_for_action, validate_action, validate_action_patch
from octo_store import OctoStore, StoreError, is_safe_doc_id

BUILTIN_APPS: tuple[dict[str, Any], ...] = ()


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
    out, seen = [], set()
    for base in BUILTIN_APPS:
        aid = base["id"]
        seen.add(aid)
        ov = stored.get(aid) if isinstance(stored.get(aid), dict) else {}
        out.append({
            **base, "enabled": ov.get("enabled") if isinstance(ov.get("enabled"), bool) else base["enabled"],
            "url": _safe_https_url(str(ov.get("url") or base["url"])), "updated_at": str(ov.get("updated_at") or ""),
        })
    for aid, rec in sorted(stored.items()):
        if aid in seen or not isinstance(rec, dict) or not is_safe_doc_id(aid):
            continue
        out.append({
            "id": aid, "name": str(rec.get("name") or aid)[:80], "description": str(rec.get("description") or "")[:200],
            "url": _safe_https_url(str(rec.get("url") or "")), "builtin": False,
            "enabled": rec.get("enabled") is True, "updated_at": str(rec.get("updated_at") or ""),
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
    items = [dict(x) for x in raw_items[:80] if isinstance(x, dict) and str(x.get("name") or "").strip()]
    return {"updated_at": str(raw_doc.get("updated_at") or ""), "items": items}


def normalize_skills_doc(raw_doc: dict[str, Any] | None) -> dict[str, Any]:
    if not isinstance(raw_doc, dict):
        return {"updated_at": "", "items": []}
    raw_items = raw_doc.get("items") if isinstance(raw_doc.get("items"), list) else []
    items: list[dict[str, Any]] = []
    for x in raw_items[:120]:
        if not isinstance(x, dict) or not str(x.get("name") or "").strip():
            continue
        health = str(x.get("health") or "YELLOW").upper()
        items.append({
            "name": str(x.get("name") or "").strip()[:64],
            "health": health if health in ("GREEN", "YELLOW", "RED") else "YELLOW",
            "declared_status": str(x.get("declared_status") or "")[:24],
            "runtime": str(x.get("runtime") or "")[:24],
            "verifier_types": [str(v)[:32] for v in (x.get("verifier_types") if isinstance(x.get("verifier_types"), list) else [])[:6]],
            "verified_models": [str(v)[:48] for v in (x.get("verified_models") if isinstance(x.get("verified_models"), list) else [])[:8]],
            "used_by_goals": [str(v)[:64] for v in (x.get("used_by_goals") if isinstance(x.get("used_by_goals"), list) else [])[:12]],
            "issues": [str(v)[:140] for v in (x.get("issues") if isinstance(x.get("issues"), list) else [])[:6]],
            "warnings": [str(v)[:140] for v in (x.get("warnings") if isinstance(x.get("warnings"), list) else [])[:6]],
        })
    return {"updated_at": str(raw_doc.get("updated_at") or ""), "items": items}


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
    if not has_cmd:
        return 400, {"error": "goal_has_no_runnable_cmd"}
    ts_tag = re.sub(r"[^0-9]", "", now_s)[:14] or "now"
    qid = f"goalrun-{gid[:60]}-{ts_tag}"
    if not is_safe_doc_id(qid):
        qid = f"goalrun-{hashlib.sha256(f'{gid}:{now_s}'.encode('utf-8')).hexdigest()[:12]}"
    if store.get_doc("queue", qid) is not None:
        return 409, {"error": "goal_run_already_queued"}
    qdoc: dict[str, Any] = {
        "idempotency_key": qid, "type": "goal", "goal_id": gid, "status": "queued",
        "lane": "slow" if str(goal.get("lane") or "") == "slow" else "fast",
        "priority": 0, "run_at": now_s, "scope": scope, "cmd": [str(x) for x in cmd],
        "retry_mode": "safe_auto" if str(goal.get("retry_mode") or "") == "safe_auto" else "no_auto_retry",
        "attempt": 0, "in_flight": False, "owner_approved": True, "requested_by": user, "updated_at": now_s,
    }
    if goal.get("timeout_s"):
        try:
            qdoc["timeout_s"] = max(10, min(1800, int(goal["timeout_s"])))
        except (TypeError, ValueError):
            pass
    if str(goal.get("resource") or "").strip():
        qdoc["resource"] = str(goal["resource"]).strip().lower()
    store.set_doc("queue", qid, qdoc)
    return 200, {"ok": True, "goal_id": gid, "queue_id": qid}


def delete_goal_entry(store: Any, gid: str, *, now_s: str = "") -> tuple[int, dict[str, Any]]:
    if not is_safe_doc_id(gid):
        return 400, {"error": "invalid_goal_id"}
    existing = store.get_doc("goals", gid)
    if existing is None:
        return 404, {"error": "goal_not_found"}
    store.delete_doc("goals", gid)
    clear_goal_queue_state(store, gid, now_iso=now_s, reason="goal_deleted")
    return 200, {"ok": True, "deleted": gid}


def toggle_goal_paused(store: Any, gid: str, paused: Any, *, now_s: str) -> tuple[int, dict[str, Any]]:
    if not is_safe_doc_id(gid) or not isinstance(paused, bool):
        return 400, {"error": "invalid_goal_toggle"}
    if store.get_doc("goals", gid) is None:
        return 404, {"error": "goal_not_found"}
    store.update_doc("goals", gid, {"paused": paused, "updated_at": now_s})
    sync_red_health(store)
    return 200, {"ok": True, "goal_id": gid, "paused": paused}


def _normalize_run_after(raw: Any) -> tuple[str, str]:
    s = str(raw or "").strip()
    if not s:
        return "", ""
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return "", "invalid_run_after"
    return (dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), "") if dt.tzinfo is not None else ("", "invalid_run_after")


def _parse_iso_utc(raw: Any) -> datetime | None:
    s = str(raw or "").strip()
    if not s:
        return None
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        return dt.astimezone(timezone.utc) if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _safe_pace_int(raw: Any, default: int = 0) -> int:
    try:
        return int(raw) if raw is not None and raw != "" else default
    except (TypeError, ValueError):
        return default


def _compute_paced_run_at(conn: Any, card: dict[str, Any], now_s: str, base_run_at: str) -> tuple[str, str]:
    res = str(card.get("resource") or "").strip().lower()
    pmin = max(0, min(600, _safe_pace_int(card.get("pacing_min_s"), 0)))
    pmax = max(pmin, min(600, _safe_pace_int(card.get("pacing_max_s"), pmin)))
    if not res or pmin <= 0:
        return base_run_at, res
    now_dt = _parse_iso_utc(now_s) or datetime.now(timezone.utc)
    base_dt = _parse_iso_utc(base_run_at) or now_dt
    anchor: datetime | None = None
    rows = conn.execute(
        "SELECT data FROM docs WHERE col='queue' AND LOWER(COALESCE(json_extract(data, '$.resource'), '')) = ?",
        (res,),
    ).fetchall()
    for (raw,) in rows:
        try:
            q = json.loads(raw)
        except Exception:
            continue
        if not isinstance(q, dict):
            continue
        st = str(q.get("status") or "").lower()
        run_dt = _parse_iso_utc(q.get("run_at"))
        upd_dt = _parse_iso_utc(q.get("updated_at"))
        if st == "running":
            cand = max(d for d in (now_dt, run_dt, upd_dt) if d is not None)
        elif st == "queued":
            cand = max(d for d in (now_dt, run_dt) if d is not None)
        elif st == "green" and upd_dt is not None and (now_dt - upd_dt).total_seconds() <= pmax:
            cand = upd_dt
        else:
            cand = None
        if cand is not None and (anchor is None or cand > anchor):
            anchor = cand
    if anchor is None:
        return base_run_at, res
    jitter = pmin + (secrets.randbelow(pmax - pmin + 1) if pmax > pmin else 0)
    eff = max(base_dt, anchor + timedelta(seconds=jitter))
    return eff.strftime("%Y-%m-%dT%H:%M:%SZ"), res


def _approved_queue_doc(
    cid: str, canonical: dict[str, Any], scope: str, now_s: str, *, run_at: str = "", resource: str = "",
) -> dict[str, Any]:
    doc: dict[str, Any] = {
        "idempotency_key": f"card-{cid}", "type": "action", "status": "queued", "lane": "fast",
        "priority": 0, "run_at": run_at or now_s, "scope": scope, "card_id": cid, "action": canonical,
        "retry_mode": canonical["retry_mode"], "owner_approved": True, "in_flight": False, "attempt": 0, "updated_at": now_s,
    }
    if resource:
        doc["resource"] = resource
    return doc


class SQLiteBoardStore:
    """Local SQLite WAL backend for Octo Slim Board with atomic BEGIN IMMEDIATE transactions."""

    def __init__(self, core_store: OctoStore | None = None, *, config_path: str | None = None, db_path: str | None = None):
        self.core = core_store or OctoStore(config_path=config_path, db_path=db_path)

    def db_fingerprint(self) -> tuple[tuple[int, int], tuple[int, int]]:
        def _st(p: str) -> tuple[int, int]:
            try:
                st = os.stat(p)
                return (st.st_mtime_ns, st.st_size)
            except OSError:
                return (0, 0)
        return (_st(self.core.db_path), _st(self.core.db_path + "-wal"))

    def list_bootstrap(self) -> dict[str, Any]:
        open_c = self.core.list_col("cards", "status=open", limit=100)
        exec_c = self.core.list_col("cards", "status=executing", limit=100)
        recent = self.core.list_col("cards", order_by="updated_at", descending=True, limit=40)
        by_id = {c["id"]: c for c in recent}
        by_id.update({c["id"]: c for c in open_c + exec_c})
        cards = sorted(by_id.values(), key=lambda c: str(c.get("updated_at") or ""), reverse=True)[:100]
        with self.core._conn() as conn:
            rows = conn.execute(
                "SELECT doc_id, data FROM docs WHERE col='chat' AND COALESCE(json_extract(data, '$.archived'), 0) != 1 ORDER BY updated_at DESC LIMIT 160"
            ).fetchall()
        chat = sorted((self.core._decode(did, raw) for did, raw in rows), key=lambda m: str(m.get("created_at") or ""))
        rules = self.core.list_col("rules", limit=200)
        goals = self.core.list_col("goals", limit=50)
        activity = self.core.list_col("activity", order_by="ts", descending=True, limit=80)
        stopps = self.core.list_col("stopps", limit=20)
        return {
            "cards": cards, "goals": goals, "chat": chat, "rules": rules, "activity": activity, "stopps": stopps,
            "health": self.core.get_doc("system/health") or {},
            "chat_config": self.core.get_doc("system/chat_config") or {},
            "systems": list_systems_from_doc(self.core.get_doc("system/systems")),
            "apps": merge_apps_catalog(self.core.get_doc("system/apps")),
            "inventory": normalize_inventory_doc(self.core.get_doc("system/inventory")),
            "skills": normalize_skills_doc(self.core.get_doc("system/skills")),
        }

    def list_stopps(self) -> list[dict[str, Any]]:
        try:
            return self.core.list_col("stopps", limit=20)
        except Exception as exc:
            raise StoreError(f"stopps read failed: {exc}") from exc

    def get_doc(self, col: str, doc_id: str) -> dict[str, Any] | None:
        return self.core.get_doc(f"{col}/{doc_id}")

    def set_doc(self, col: str, doc_id: str, data: dict[str, Any]) -> None:
        self.core.set_doc(f"{col}/{doc_id}", data)

    def update_doc(self, col: str, doc_id: str, patch: dict[str, Any]) -> None:
        self.core.update_doc(f"{col}/{doc_id}", patch)

    def delete_doc(self, col: str, doc_id: str) -> None:
        self.core.delete_doc(f"{col}/{doc_id}")

    def archive_chat_thread(self, tid: str, *, now_s: str) -> int:
        count = 0
        with self.core.transaction() as conn:
            rows = conn.execute("SELECT doc_id, data FROM docs WHERE col='chat'").fetchall()
            for did, raw in rows:
                d = json.loads(raw)
                if d.get("archived") is True:
                    continue
                doc_tid = str(d.get("thread_id") or "default").strip() or "default"
                if doc_tid != tid or str(d.get("card_id") or "").strip():
                    continue
                d["archived"] = True
                d["updated_at"] = now_s
                if str(d.get("status") or "") in ("open", "streaming"):
                    d["cancel_requested"] = True
                conn.execute(
                    "UPDATE docs SET data=?, updated_at=? WHERE col='chat' AND doc_id=?",
                    (json.dumps(d, ensure_ascii=False, separators=(",", ":")), now_s, did),
                )
                count += 1
            srow = conn.execute("SELECT data FROM docs WHERE col='system' AND doc_id='chat_sessions'").fetchone()
            if srow:
                sdoc = json.loads(srow[0])
                sess = dict(sdoc.get("sessions") or {})
                if tid in sess:
                    sess.pop(tid, None)
                    sdoc["sessions"], sdoc["updated_at"] = sess, now_s
                    conn.execute("UPDATE docs SET data=?, updated_at=? WHERE col='system' AND doc_id='chat_sessions'", (json.dumps(sdoc, ensure_ascii=False, separators=(",", ":")), now_s))
        return count

    def approve_card_tx(
        self, cid: str, *, expected_version: str, user: str, now_s: str,
        stops: set[str], run_after: str = "", replace_failed: bool = False,
    ) -> tuple[int, dict[str, Any]]:
        qid = f"card-{cid}"
        with self.core.transaction() as conn:
            row = conn.execute("SELECT data FROM docs WHERE col='cards' AND doc_id=?", (cid,)).fetchone()
            if not row:
                return 404, {"error": "card_not_found"}
            card = json.loads(row[0])
            if str(card.get("status") or "") != "open":
                return 409, {"error": f"card_not_open:{card.get('status')}"}
            if not expected_version or str(card.get("action_version") or "") != expected_version:
                return 409, {"error": "action_version_mismatch"}
            canonical, err = validate_action(card.get("action") or {})
            if err or canonical is None:
                return 400, {"error": f"invalid_action:{err}"}
            if action_version(canonical) != expected_version:
                return 409, {"error": "action_version_mismatch"}
            sched_iso, sched_err = _normalize_run_after(run_after if run_after else card.get("run_after"))
            if sched_err:
                return 400, {"error": sched_err}
            scope = str(card.get("scope") or card.get("source") or "all").strip().lower() or "all"
            src_scope = str(card.get("source") or "").strip().lower()
            if is_stopped(stops, scope) or (src_scope and is_stopped(stops, src_scope)) or any(is_stopped(stops, sc) for sc in required_scopes_for_action(canonical)):
                return 423, {"error": "not_aus_active"}
            qrow = conn.execute("SELECT data FROM docs WHERE col='queue' AND doc_id=?", (qid,)).fetchone()
            if qrow:
                existing = json.loads(qrow[0])
                ex_status = str(existing.get("status") or "")
                can_replace = ex_status in ("NEEDS_OWNER", "dismissed", "RED")
                if not (replace_failed and can_replace):
                    return 409, {
                        "error": "queue_job_exists",
                        "existing_status": ex_status,
                        "existing_reason": str(existing.get("reason") or "")[:240],
                        "existing_run_at": str(existing.get("run_at") or ""),
                        "can_replace": can_replace,
                    }
            base_run_at = sched_iso if (sched_iso and sched_iso > now_s) else now_s
            effective_run_at, card_res = _compute_paced_run_at(conn, card, now_s, base_run_at)
            card.update({"status": "executing", "approved_by": user, "updated_at": now_s})
            if effective_run_at > now_s:
                card["run_after"] = effective_run_at
            else:
                card.pop("run_after", None)
            qdoc = _approved_queue_doc(cid, canonical, scope, now_s, run_at=effective_run_at, resource=card_res)
            conn.execute("UPDATE docs SET data=?, updated_at=? WHERE col='cards' AND doc_id=?", (json.dumps(card, ensure_ascii=False, separators=(",", ":")), now_s, cid))
            conn.execute("INSERT OR REPLACE INTO docs(col, doc_id, data, updated_at) VALUES ('queue', ?, ?, ?)", (qid, json.dumps(qdoc, ensure_ascii=False, separators=(",", ":")), now_s))
        return 200, {"ok": True, "card_id": cid, "queue_id": qid, "run_at": effective_run_at}

    def reschedule_card_tx(
        self, cid: str, *, run_after: str, now_s: str, stops: set[str],
    ) -> tuple[int, dict[str, Any]]:
        sched_iso, sched_err = _normalize_run_after(run_after)
        if sched_err or not sched_iso or sched_iso <= now_s:
            return 400, {"error": sched_err or "run_after_must_be_future"}
        qid = f"card-{cid}"
        with self.core.transaction() as conn:
            row = conn.execute("SELECT data FROM docs WHERE col='cards' AND doc_id=?", (cid,)).fetchone()
            if not row:
                return 404, {"error": "card_not_found"}
            card = json.loads(row[0])
            status = str(card.get("status") or "")
            if status not in ("open", "executing"):
                return 409, {"error": f"card_not_reschedulable:{status}"}
            scope = str(card.get("scope") or card.get("source") or "all").strip().lower() or "all"
            src_scope = str(card.get("source") or "").strip().lower()
            if is_stopped(stops, scope) or (src_scope and is_stopped(stops, src_scope)) or any(is_stopped(stops, sc) for sc in required_scopes_for_action(card.get("action") or {})):
                return 423, {"error": "not_aus_active"}
            if status == "executing":
                qrow = conn.execute("SELECT data FROM docs WHERE col='queue' AND doc_id=?", (qid,)).fetchone()
                if not qrow:
                    return 409, {"error": "queue_job_missing"}
                qdoc = json.loads(qrow[0])
                if str(qdoc.get("status") or "") not in ("pending", "queued") or bool(qdoc.get("in_flight")):
                    return 409, {"error": "card_already_running"}
                qdoc["run_at"], qdoc["updated_at"] = sched_iso, now_s
                conn.execute("UPDATE docs SET data=?, updated_at=? WHERE col='queue' AND doc_id=?", (json.dumps(qdoc, ensure_ascii=False, separators=(",", ":")), now_s, qid))
            card["run_after"], card["updated_at"] = sched_iso, now_s
            conn.execute("UPDATE docs SET data=?, updated_at=? WHERE col='cards' AND doc_id=?", (json.dumps(card, ensure_ascii=False, separators=(",", ":")), now_s, cid))
        return 200, {"ok": True, "card_id": cid, "run_after": sched_iso}

    def reject_card_tx(self, cid: str, *, user: str, note: str, now_s: str) -> tuple[int, dict[str, Any]]:
        with self.core.transaction() as conn:
            row = conn.execute("SELECT data FROM docs WHERE col='cards' AND doc_id=?", (cid,)).fetchone()
            if not row:
                return 404, {"error": "card_not_found"}
            card = json.loads(row[0])
            if str(card.get("status") or "") != "open":
                return 409, {"error": f"card_not_open:{card.get('status')}"}
            card.update({"status": "rejected", "rejected_by": user, "result_note": note[:240], "updated_at": now_s})
            conn.execute("UPDATE docs SET data=?, updated_at=? WHERE col='cards' AND doc_id=?", (json.dumps(card, ensure_ascii=False, separators=(",", ":")), now_s, cid))
        return 200, {"ok": True, "card_id": cid}

    def edit_card_tx(
        self, cid: str, *, expected_version: str, text: str, title: str | None = None, now_s: str,
    ) -> tuple[int, dict[str, Any]]:
        clean_text = text.strip()
        if not clean_text:
            return 400, {"error": "empty_text"}
        with self.core.transaction() as conn:
            row = conn.execute("SELECT data FROM docs WHERE col='cards' AND doc_id=?", (cid,)).fetchone()
            if not row:
                return 404, {"error": "card_not_found"}
            card = json.loads(row[0])
            if str(card.get("status") or "") != "open":
                return 409, {"error": f"card_not_open:{card.get('status')}"}
            if not expected_version or str(card.get("action_version") or "") != expected_version:
                return 409, {"error": "action_version_mismatch"}
            action = card.get("action") if isinstance(card.get("action"), dict) else {}
            params = action.get("params") if isinstance(action.get("params"), dict) else {}
            args = params.get("arguments") if isinstance(params.get("arguments"), dict) else {}
            field = "text" if isinstance(args.get("text"), str) else ("body" if isinstance(args.get("body"), str) else "")
            if action.get("op") != "mcp.call" or not field:
                return 400, {"error": "card_not_editable"}
            new_args = dict(args)
            new_args[field] = clean_text
            if title is not None and isinstance(args.get("title"), str):
                clean_title = title.strip()[:300]
                if clean_title:
                    new_args["title"] = clean_title
            patched, err = validate_action_patch(action, {"params": {"arguments": new_args}})
            if err or patched is None:
                return 400, {"error": f"invalid_patch:{err}"}
            new_ver = action_version(patched)
            summary = str(card.get("summary") or "")
            if "\n\n---\n" in summary:
                summary = summary.split("\n\n---\n", 1)[0] + "\n\n---\n" + clean_text
            card.update({"action": patched, "action_version": new_ver, "summary": summary, "updated_at": now_s})
            conn.execute("UPDATE docs SET data=?, updated_at=? WHERE col='cards' AND doc_id=?", (json.dumps(card, ensure_ascii=False, separators=(",", ":")), now_s, cid))
        return 200, {"ok": True, "card_id": cid, "action_version": new_ver, "action": patched}

    def apply_patch_tx(self, mid: str, *, now_s: str) -> tuple[int, dict[str, Any]]:
        with self.core.transaction() as conn:
            mrow = conn.execute("SELECT data FROM docs WHERE col='chat' AND doc_id=?", (mid,)).fetchone()
            if not mrow:
                return 404, {"error": "chat_not_found"}
            m = json.loads(mrow[0])
            cid = str(m.get("card_id") or "").strip()
            if not is_safe_doc_id(cid):
                return 400, {"error": "invalid_card_id"}
            if m.get("patch_applied") is True:
                return 409, {"error": "patch_already_applied"}
            patch, base_ver = m.get("proposed_patch"), str(m.get("base_action_version") or "").strip()
            if not isinstance(patch, dict) or not base_ver:
                return 400, {"error": "no_proposed_patch"}
            crow = conn.execute("SELECT data FROM docs WHERE col='cards' AND doc_id=?", (cid,)).fetchone()
            if not crow:
                return 404, {"error": "card_not_found"}
            card = json.loads(crow[0])
            if str(card.get("status") or "") != "open":
                return 409, {"error": f"card_not_open:{card.get('status')}"}
            if str(card.get("action_version") or "") != base_ver:
                return 409, {"error": "action_version_mismatch"}
            patched, err = validate_action_patch(card.get("action") or {}, patch)
            if err or patched is None:
                return 400, {"error": f"invalid_patch:{err}"}
            new_ver = action_version(patched)
            card.update({"action": patched, "action_version": new_ver, "updated_at": now_s})
            m.update({"patch_applied": True, "applied_action_version": new_ver, "updated_at": now_s})
            conn.execute("UPDATE docs SET data=?, updated_at=? WHERE col='cards' AND doc_id=?", (json.dumps(card, ensure_ascii=False, separators=(",", ":")), now_s, cid))
            conn.execute("UPDATE docs SET data=?, updated_at=? WHERE col='chat' AND doc_id=?", (json.dumps(m, ensure_ascii=False, separators=(",", ":")), now_s, mid))
        return 200, {"ok": True, "card_id": cid, "action_version": new_ver, "action": patched}


def make_webpush_sender(vapid_private_key: str, vapid_subject: str) -> Callable[[dict[str, Any], str, str], bool]:
    """Build optional pywebpush sender; returns False when a subscription is dead (404/410)."""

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
