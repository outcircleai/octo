#!/usr/bin/env python3
"""octo_actions.py: Single deterministic executor for the closed 8-action schema.

Never bypassed by goals; invoked only by octo_worker.py after Policy Gate approval.
Writes an audit receipt to `activity/*` for every executed action.
"""
from __future__ import annotations

import hashlib
import mimetypes
import re
import sys
from dataclasses import dataclass
from typing import Any

from octo_mcp import extract_mcp_text
from octo_policy import validate_action
from octo_store import is_safe_doc_id

SAFE_ID_RE = re.compile(r"[^a-zA-Z0-9._-]+")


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
    allowed_drive_folders: set[str] | None = None,
    mcp_safe_auto_tools: set[str] | None = None,
) -> ActionResult:
    """Validate and execute exactly one of the 8 closed actions, then log to `activity/*`."""
    canonical, err = validate_action(
        action,
        allowed_drive_folders=allowed_drive_folders,
        mcp_safe_auto_tools=mcp_safe_auto_tools,
    )
    if err or canonical is None:
        return ActionResult(ok=False, summary=f"invalid_action:{err}")

    op = canonical["op"]
    params = canonical["params"]
    idem = canonical["idempotency_key"]

    if op == "mail.archive":
        res = _exec_mail_archive(params, connectors)
    elif op == "mail.draft":
        res = _exec_mail_draft(params, connectors)
    elif op == "drive.file_attachment":
        res = _exec_drive_file_attachment(params, idem, connectors)
    elif op == "calendar.create_internal":
        res = _exec_calendar_internal(params, connectors)
    elif op == "rule.upsert":
        res = _exec_rule_upsert(params, store, now_iso)
    elif op == "mail.send":
        res = _exec_mail_send(params, connectors)
    elif op == "calendar.invite":
        res = _exec_calendar_invite(params, connectors)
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


def _exec_mail_archive(params: dict[str, Any], connectors: Any) -> ActionResult:
    msg_ids = [str(params["message_id"])] + [str(x) for x in (params.get("duplicate_copy_ids") or []) if str(x)]
    labels = [str(x) for x in (params.get("labels") or ["Agent/Seen"])]
    if "Agent/Seen" not in labels:
        labels.append("Agent/Seen")
    out = connectors.mail.archive(msg_ids, labels=labels)
    url = str((out or {}).get("url") or "")
    return ActionResult(
        ok=True,
        summary=f"Mail archiviert ({len(msg_ids)} Nachricht(en), Labels: {', '.join(labels)})",
        receipt_url=url,
        undo_hint="In Gmail aus 'Alle Nachrichten' wieder in den Posteingang verschieben.",
        details={"message_ids": msg_ids, "labels": labels},
    )


def _exec_mail_draft(params: dict[str, Any], connectors: Any) -> ActionResult:
    out = connectors.mail.create_draft(
        to=str(params["to"]).strip(),
        subject=str(params["subject"]).strip(),
        body=str(params["body"]),
        thread_id=params.get("thread_id"),
        in_reply_to=params.get("in_reply_to"),
        references=params.get("references"),
    )
    return ActionResult(
        ok=True,
        summary=f"Gmail-Entwurf an {params['to']} erstellt",
        receipt_url=str((out or {}).get("url") or ""),
        undo_hint="Entwurf in Gmail unter 'Entwürfe' löschen.",
        details=dict(out or {}),
    )


def _exec_drive_file_attachment(params: dict[str, Any], idem_key: str, connectors: Any) -> ActionResult:
    folder_id = str(params["folder_id"]).strip()
    filename = str(params["filename"]).strip()
    existing = connectors.drive.find_by_octo_key(folder_id=folder_id, octo_key=idem_key)
    if existing:
        url = str(existing.get("url") or "")
        file_id = str(existing.get("file_id") or "")
        summary = f"PDF bereits vorhanden (idempotent): {filename}"
    else:
        payload = connectors.mail.download_attachment(
            message_id=str(params["message_id"]),
            attachment_id=str(params["attachment_id"]),
        )
        inferred = mimetypes.guess_type(filename)[0] or str(payload.get("mime_type") or "application/pdf")
        uploaded = connectors.drive.upload_file(
            folder_id=folder_id,
            filename=filename,
            content=payload["content"],
            mime_type=inferred,
            octo_key=idem_key,
        )
        url = str((uploaded or {}).get("url") or "")
        file_id = str((uploaded or {}).get("file_id") or "")
        summary = f"PDF in Drive abgelegt: {filename}"

    if bool(params.get("archive_after")):
        _exec_mail_archive(params, connectors)
        summary += " + Mail archiviert"

    return ActionResult(
        ok=True,
        summary=summary,
        receipt_url=url,
        undo_hint="Datei im Drive-Ordner entfernen oder verschieben.",
        details={"file_id": file_id, "folder_id": folder_id, "filename": filename},
    )


def _exec_calendar_internal(params: dict[str, Any], connectors: Any) -> ActionResult:
    out = connectors.calendar.create_event(
        title=str(params["title"]).strip(),
        start_iso=str(params["start_iso"]).strip(),
        end_iso=str(params["end_iso"]).strip(),
        description=str(params.get("description") or ""),
        calendar_id=str(params.get("calendar_id") or "primary"),
        attendees=[],
    )
    return ActionResult(
        ok=True,
        summary=f"Privater Termin erstellt: {params['title']}",
        receipt_url=str((out or {}).get("url") or ""),
        undo_hint="Termin im Kalender löschen.",
        details=dict(out or {}),
    )


def _exec_rule_upsert(params: dict[str, Any], store: Any, now_iso: str) -> ActionResult:
    rid = _rule_id_from_params(params)
    existing = store.get_doc(f"rules/{rid}")
    if bool(params.get("delete")):
        if existing is None:
            return ActionResult(ok=False, summary=f"rule_not_found:{rid}")
        store.delete_doc(f"rules/{rid}")
        return ActionResult(ok=True, summary=f"Regel gelöscht: {rid}", undo_hint="Regel neu anlegen.")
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
    verb = "aktualisiert" if existing else "angelegt"
    return ActionResult(
        ok=True,
        summary=f"Regel {verb} ({doc['action_type']}, Auto={'AN' if doc['auto'] else 'AUS'}): {doc['text'][:80]}",
        undo_hint="Schalter im Tab 'SYSTEM' unter 'Auto-Regeln' umstellen oder Regel löschen.",
        details={"rule_id": rid, "auto": doc["auto"]},
    )


def _exec_mail_send(params: dict[str, Any], connectors: Any) -> ActionResult:
    out = connectors.mail.send_message(
        to=str(params["to"]).strip(),
        subject=str(params["subject"]).strip(),
        body=str(params["body"]),
        thread_id=params.get("thread_id"),
        in_reply_to=params.get("in_reply_to"),
        references=params.get("references"),
    )
    return ActionResult(
        ok=True,
        summary=f"E-Mail gesendet an {params['to']}",
        receipt_url=str((out or {}).get("url") or ""),
        undo_hint="Extern gesendet (nicht rückgängig machbar).",
        details=dict(out or {}),
    )


def _exec_calendar_invite(params: dict[str, Any], connectors: Any) -> ActionResult:
    attendees = [str(a).strip() for a in params["attendees"]]
    out = connectors.calendar.create_event(
        title=str(params["title"]).strip(),
        start_iso=str(params["start_iso"]).strip(),
        end_iso=str(params["end_iso"]).strip(),
        description=str(params.get("description") or ""),
        calendar_id=str(params.get("calendar_id") or "primary"),
        attendees=attendees,
    )
    return ActionResult(
        ok=True,
        summary=f"Termineinladung gesendet: {params['title']} ({len(attendees)} Teilnehmer)",
        receipt_url=str((out or {}).get("url") or ""),
        undo_hint="Termin im Kalender absagen.",
        details=dict(out or {}),
    )


def _exec_mcp_call(params: dict[str, Any], connectors: Any) -> ActionResult:
    mcp = getattr(connectors, "mcp", None)
    if mcp is None:
        return ActionResult(ok=False, summary="mcp_connector_unconfigured")
    server = str(params["server"]).strip().lower()
    tool = str(params["tool"]).strip()
    arguments = dict(params.get("arguments") or {})
    out = mcp.call_tool(server, tool, arguments)
    snippet = extract_mcp_text(out if isinstance(out, dict) else {"value": out}).strip()
    summary = f"MCP {server}:{tool} OK" + (f" — {snippet[:160]}" if snippet else "")
    return ActionResult(
        ok=True,
        summary=summary[:240],
        receipt_url=str((out or {}).get("url") or "") if isinstance(out, dict) else "",
        undo_hint=f"MCP-Aktion auf '{server}' ({tool}) prüfen.",
        details={"server": server, "tool": tool},
    )
