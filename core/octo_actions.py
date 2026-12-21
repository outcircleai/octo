#!/usr/bin/env python3
"""octo_actions.py: Single deterministic executor for the closed 2-action MCP-first schema.

Never bypassed by goals; invoked only by octo_worker.py after Policy Gate approval.
Writes an audit receipt to `activity/*` for every executed action.
"""
from __future__ import annotations

import hashlib
import json
import re
import sys
import urllib.parse
from dataclasses import dataclass
from typing import Any

from octo_mcp import extract_mcp_text
from octo_policy import validate_action
from octo_store import is_safe_doc_id

SAFE_ID_RE = re.compile(r"[^a-zA-Z0-9._-]+")

@dataclass
class ActionConnectors:
    mcp: Any = None

@dataclass(frozen=True)
class ActionResult:
    ok: bool
    summary: str
    receipt_url: str = ""
    undo_hint: str = ""
    details: dict[str, Any] | None = None

def _safe_activity_id(idem_key: str) -> str:
    cleaned = SAFE_ID_RE.sub("-", str(idem_key or "")).strip("-")[:96]
    candidate = f"act-{cleaned}" if cleaned else ""
    if candidate and is_safe_doc_id(candidate):
        return candidate
    digest = hashlib.sha256(str(idem_key).encode("utf-8")).hexdigest()[:16]
    return f"act-{digest}"

def _rule_id_from_params(params: dict[str, Any]) -> str:
    explicit = str(params.get("rule_id") or "").strip()
    if explicit:
        cleaned = SAFE_ID_RE.sub("-", explicit).strip("-")[:80]
        if cleaned and is_safe_doc_id(cleaned):
            return cleaned
    seed = f"{params.get('scope')}|{params.get('action_type')}|{params.get('text')}".encode("utf-8")
    return "rule-" + hashlib.sha256(seed).hexdigest()[:12]

def execute_action(
    action: dict[str, Any],
    *,
    store: Any,
    connectors: Any,
    mode: str,
    now_iso: str,
    mcp_safe_auto_tools: set[str] | None = None,
) -> ActionResult:
    """Validate and execute one of the 2 closed actions (`mcp.call` / `rule.upsert`), then log to `activity/*`."""
    canonical, err = validate_action(action, mcp_safe_auto_tools=mcp_safe_auto_tools)
    if err or canonical is None:
        return ActionResult(ok=False, summary=f"invalid_action:{err}")

    op = canonical["op"]
    params = canonical["params"]
    idem = canonical["idempotency_key"]

    if op == "rule.upsert":
        res = _exec_rule_upsert(params, store, now_iso)
    elif op == "mcp.call":
        res = _exec_mcp_call(params, connectors)
    else:
        return ActionResult(ok=False, summary=f"unsupported_op:{op}")

    if res.ok and store is not None:
        act_id = _safe_activity_id(idem)
        try:
            store.set_doc(
                f"activity/{act_id}",
                {
                    "ts": now_iso,
                    "mode": "AUTO" if mode == "AUTO" else "1-CLICK",
                    "op": op,
                    "idempotency_key": idem,
                    "summary": res.summary[:240],
                    "receipt_url": res.receipt_url,
                    "undo_hint": res.undo_hint,
                },
            )
        except Exception as exc:
            print(f"[octo_actions] audit write failed for {act_id}: {exc}", file=sys.stderr)
    return res

def _exec_rule_upsert(params: dict[str, Any], store: Any, now_iso: str) -> ActionResult:
    rid = _rule_id_from_params(params)
    existing = store.get_doc(f"rules/{rid}")
    if bool(params.get("delete")):
        if existing is None:
            return ActionResult(ok=False, summary=f"rule_not_found:{rid}")
        store.delete_doc(f"rules/{rid}")
        return ActionResult(ok=True, summary=f"Rule deleted: {rid}", undo_hint="Recreate the rule if needed.")
    doc = {
        "scope": str(params["scope"]),
        "text": str(params["text"]).strip(),
        "action_type": str(params["action_type"]),
        "allowed_target": str(params.get("allowed_target") or "").strip(),
        "auto": bool(params.get("auto", False)),
        "active": True,
        "hits": int((existing or {}).get("hits") or 0),
        "last_used": str((existing or {}).get("last_used") or ""),
        "updated_at": now_iso,
    }
    store.set_doc(f"rules/{rid}", doc)
    verb = "updated" if existing else "created"
    return ActionResult(
        ok=True,
        summary=f"Rule {verb} ({doc['action_type']}, Auto={'ON' if doc['auto'] else 'OFF'}): {doc['text'][:80]}",
        undo_hint="Toggle under 'SYSTEM' -> 'Auto Rules' or delete the rule.",
        details={"rule_id": rid, "auto": doc["auto"]},
    )

def _result_contradiction(arguments: dict[str, Any], obj: Any, out: Any, rurl: str) -> str:
    """Generic independent outcome check against exit-zero lies in MCP tool responses."""
    if isinstance(out, dict) and out.get("isError") is True:
        return "mcp_is_error"
    if isinstance(obj, dict):
        if obj.get("ok") is False:
            return "result_ok_false"
        err_val = obj.get("error")
        if err_val not in (None, "", False):
            return f"result_error:{str(err_val)[:60]}"
        st = str(obj.get("status") or "").strip().lower()
        if st in ("error", "failed", "denied", "blocked"):
            return f"result_status_{st}"
    if str(arguments.get("mode") or "").strip().lower() == "publish":
        if not isinstance(obj, dict):
            return "publish_unverified:non_json_response"
        if obj.get("published") is False:
            return "publish_unverified:published_false"
        if "mode" in obj and str(obj.get("mode") or "").strip().lower() != "publish":
            got_m = str(obj.get("mode") or "").strip().lower() or "empty"
            return f"publish_unverified:mode_{got_m}"
        parts = urllib.parse.urlsplit(rurl)
        if parts.scheme not in ("http", "https") or not parts.netloc or not parts.path.strip("/"):
            return "publish_unverified:missing_permalink"
    return ""


def _exec_mcp_call(params: dict[str, Any], connectors: Any) -> ActionResult:
    mcp = getattr(connectors, "mcp", None)
    if mcp is None:
        return ActionResult(ok=False, summary="mcp_connector_unconfigured")
    server = str(params["server"]).strip().lower()
    tool = str(params["tool"]).strip()
    arguments = dict(params.get("arguments") or {})
    if getattr(mcp, "supports_elicitation", False):
        out = mcp.call_tool(server, tool, arguments, confirm_elicitation=True)
    else:
        out = mcp.call_tool(server, tool, arguments)
    snippet = extract_mcp_text(out if isinstance(out, dict) else {"value": out}).strip()
    obj: Any = None
    try:
        obj = json.loads(snippet) if snippet.startswith("{") else None
        if isinstance(obj, dict):
            pri = ("batch_id", "external_id", "file_id", "status", "receipt_url", "url")
            snippet = json.dumps({k: obj[k] for k in pri if k in obj} | {k: v for k, v in obj.items() if k not in pri}, ensure_ascii=False, separators=(",", ":"))
    except ValueError:
        pass
    rurl = str((obj.get("receipt_url") or obj.get("studio_url") or obj.get("url") if isinstance(obj, dict) else "") or ((out or {}).get("url") if isinstance(out, dict) else "") or "")
    contradiction = _result_contradiction(arguments, obj, out, rurl)
    if contradiction:
        r_bit = f" receipt={rurl}" if rurl else ""
        s_bit = f" — {snippet[:120]}" if snippet else ""
        return ActionResult(
            ok=False,
            summary=f"MCP {server}:{tool} FAILED ({contradiction}){r_bit}{s_bit}"[:240],
            receipt_url=rurl,
            details={"server": server, "tool": tool, "reason": contradiction},
        )
    summary = f"MCP {server}:{tool} OK" + (f" — {snippet[:180]}" if snippet else "")
    return ActionResult(ok=True, summary=summary[:240], receipt_url=rurl, undo_hint=f"Inspect MCP action on '{server}' ({tool}).", details={"server": server, "tool": tool})
