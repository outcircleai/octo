#!/usr/bin/env python3
"""octo_policy.py: Closed 2-action MCP-first schema, fail-closed E-STOP, 4-step Policy Gate & post-LLM airbag.

Single source of truth for action validation (`mcp.call` & `rule.upsert`), action_version hashing,
rule binding (action_type + allowed_target), and deterministic mail safety airbags (ARCHITECTURE.md P3 & P5).
"""
from __future__ import annotations

import copy
import email.utils
import hashlib
import json
import os
import pathlib
import re
import time
from dataclasses import dataclass
from typing import Any

# Closed 2-Action MCP-First Schema (ARCHITECTURE.md Section 2)
ACTION_SPECS: dict[str, dict[str, Any]] = {
    "rule.upsert": {
        "action_class": 2,
        "retry_mode": "safe_auto",
        "always_card": True,  # NEVER auto-executed without owner click
        "required": ("scope", "text", "action_type"),
        "optional": ("rule_id", "auto", "allowed_target", "delete"),
    },
    "mcp.call": {
        "action_class": 3,
        "retry_mode": "no_auto_retry",
        "always_card": True,  # Class 2 safe_auto ONLY via explicit safe_auto_tools + exact <server>:<tool> rule
        "required": ("server", "tool"),
        "optional": ("arguments",),
    },
}

VALID_RULE_SCOPES = frozenset({"mail", "calendar", "drive", "mcp", "all"})
MCP_SERVER_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,39}$")
MCP_TOOL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,119}$")
MCP_TARGET_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,39}:[A-Za-z0-9][A-Za-z0-9._:/-]{0,119}$")
BLIND_SENDER_RULE_RE = re.compile(r"^\s*(?:absender|sender|from)\s*[:=]\s*\S+\s*$", re.I)
FORBIDDEN_MAIL_LABELS = frozenset({"TRASH", "SPAM"})
MAIL_LABEL_ARG_KEYS = ("addLabelIds", "labelIds", "labelId", "add_label_ids", "label_ids", "label_id")

# Deterministic Post-LLM Safety Airbag (asymmetric: can ONLY downgrade AUTO -> CARD)
CRITICAL_AIRBAG_RE = re.compile(
    r"(?:"
    r"kündigungsbestätigung|vertragsende|"
    r"(?<!an)kündigung\s+(?:bestätigt|eingegangen|erhalten|(?:zum|vom)\s+\d|ihre[rs]|deine[rs]|des\s+vertrags)|"
    r"(?:ihre[rn]?|deine[rn]?|ordentliche[rn]?|fristlose[rn]?)\s+kündigung|hiermit\s+kündigen\s+wir|\bwir\s+kündigen\b|"
    r"widerrufsbestätigung|(?:ihr(?:en|es)?|dein(?:en|es)?)\s+widerruf(?:s)?\b|"
    r"widerruf\s+(?:bestätigt|eingegangen|erhalten|ihre[rs]|deine[rs])|hiermit\s+widerruf(?:e\s+ich|en\s+wir)\b|"
    r"mahnung\b|inkasso|vollstreckung|steuerbescheid|abmahnung|"
    r"cancellation\s+confirmation|notice\s+of\s+cancellation|contract\s+termination|"
    r"final\s+notice|overdue\s+invoice|debt\s+collection|tax\s+assessment|"
    r"chargeback|account\s+suspended|unauthorized\s+sign-?in"
    r")",
    re.I,
)
MANUAL_PAYMENT_REQUIRED_RE = re.compile(
    r"(?:"
    r"bitte\s+(?:ü|ue)berweisen\s+sie|(?:ü|ue)berweisen\s+sie\s+(?:den\s+)?(?:offenen\s+)?betrag|"
    r"bitte\s+begleichen\s+sie|zahlung\s+per\s+(?:ü|ue)berweisung\s+erbeten|"
    r"please\s+transfer\s+the\s+amount|please\s+remit\s+payment|manual\s+bank\s+transfer\s+required"
    r")",
    re.I,
)
FRESH_VERIFICATION_MAX_AGE_S = 24 * 3600
FRESH_VERIFICATION_SUBJECT_RE = re.compile(
    r"(?:"
    r"confirm\s+your\s+e-?mail|verify\s+your\s+e-?mail|e-?mail\s+verification|"
    r"confirm\s+your\s+account|verify\s+your\s+account|activate\s+your\s+account|"
    r"magic\s+link|sign-?in\s+link|login\s+link|"
    r"verification\s+code|sign-?in\s+code|login\s+code|one-?time\s+(?:code|passcode|password)|"
    r"bestätigungslink|e-?mail(?:-adresse)?\s+bestätigen|konto\s+bestätigen|"
    r"verifizierungscode|anmeldecode|einmalcode"
    r")",
    re.I,
)
DOC_ATTACHMENT_EXT_RE = re.compile(r"\.(?:pdf|docx?|odt|rtf)$", re.I)
PDF_EXTRACT_MIN_CHARS = 30


@dataclass(frozen=True)
class PolicyDecision:
    mode: str  # "DENY" | "CARD" | "AUTO" | "ALLOW"
    reason: str
    rule_id: str = ""


def validate_action(
    action: dict[str, Any],
    *,
    mcp_safe_auto_tools: set[str] | None = None,
) -> tuple[dict[str, Any] | None, str | None]:
    """Validate & canonicalize a typed action envelope against the closed 2-action schema."""
    if not isinstance(action, dict):
        return None, "action_not_dict"
    op = str(action.get("op") or "").strip()
    spec = ACTION_SPECS.get(op)
    if not spec:
        return None, f"unknown_action_op:{op}"
    params = action.get("params")
    if not isinstance(params, dict):
        return None, "params_not_dict"
    allowed_keys = set(spec["required"]) | set(spec["optional"])
    extra = sorted(set(params.keys()) - allowed_keys)
    if extra:
        return None, f"unexpected_params:{','.join(extra)}"
    for req in spec["required"]:
        val = params.get(req)
        if val is None or (isinstance(val, str) and not val.strip()) or (isinstance(val, list) and not val):
            return None, f"missing_param:{req}"

    err = _validate_rule_upsert_params(params) if op == "rule.upsert" else _validate_mcp_call_params(params)
    if err:
        return None, err

    idem = str(action.get("idempotency_key") or "").strip()
    if not idem or len(idem) > 128 or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}", idem):
        return None, "invalid_idempotency_key"

    action_class = int(spec["action_class"])
    retry_mode = str(spec["retry_mode"])
    if op == "mcp.call" and mcp_safe_auto_tools:
        target = f"{str(params['server']).strip().lower()}:{str(params['tool']).strip()}"
        if target in mcp_safe_auto_tools:
            action_class = 2  # AUTO-eligible via rule, while keeping no_auto_retry + in_flight protection
    canonical = {
        "op": op,
        "params": copy.deepcopy(params),
        "action_class": action_class,
        "retry_mode": retry_mode,
        "idempotency_key": idem,
    }
    return canonical, None


def _validate_rule_upsert_params(params: dict[str, Any]) -> str | None:
    if "auto" in params and not isinstance(params["auto"], bool):
        return "invalid_auto_bool"
    if "delete" in params and not isinstance(params["delete"], bool):
        return "invalid_delete_bool"
    if str(params.get("scope") or "") not in VALID_RULE_SCOPES:
        return "invalid_rule_scope"
    at = str(params.get("action_type") or "")
    if at != "mcp.call":
        return f"rule_action_type_not_auto_eligible:{at}"
    tgt = str(params.get("allowed_target") or "").strip()
    if not MCP_TARGET_RE.fullmatch(tgt):
        return "mcp_rule_requires_server_tool_target"
    if is_blind_sender_rule(str(params.get("text") or "")):
        return "blind_sender_rule_forbidden"
    return None


def _has_forbidden_mail_label(server: str, arguments: dict[str, Any]) -> bool:
    if server.strip().lower() not in ("gmail", "mail"):
        return False
    for key in MAIL_LABEL_ARG_KEYS:
        val = arguments.get(key)
        items = [val] if isinstance(val, str) else (val if isinstance(val, list) else [])
        if any(str(v).strip().upper() in FORBIDDEN_MAIL_LABELS for v in items):
            return True
    return False


def _validate_mcp_call_params(params: dict[str, Any]) -> str | None:
    srv = params.get("server")
    tool = params.get("tool")
    if not isinstance(srv, str) or not MCP_SERVER_RE.fullmatch(srv.strip()):
        return "invalid_mcp_server"
    if not isinstance(tool, str) or not MCP_TOOL_RE.fullmatch(tool.strip()):
        return "invalid_mcp_tool"
    if "arguments" in params and params["arguments"] is not None:
        if not isinstance(params["arguments"], dict):
            return "invalid_mcp_arguments"
        try:
            json.dumps(params["arguments"], ensure_ascii=False, allow_nan=False)
        except (TypeError, ValueError):
            return "invalid_mcp_arguments_json"
        if _has_forbidden_mail_label(srv, params["arguments"]):
            return "forbidden_mail_label_trash_or_spam"
    return None


def action_version(action: dict[str, Any]) -> str:
    """Deterministic content hash of an action so stale approvals / late patches fail closed."""
    payload = {
        "op": action.get("op"),
        "params": action.get("params"),
        "idempotency_key": action.get("idempotency_key"),
    }
    blob = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(blob).hexdigest()[:16]


def validate_action_patch(
    current_action: dict[str, Any],
    patch: dict[str, Any],
    *,
    mcp_safe_auto_tools: set[str] | None = None,
) -> tuple[dict[str, Any] | None, str | None]:
    """Validate a Chat <ACTION_PATCH> against the existing card action (never switches op or MCP target)."""
    if not isinstance(patch, dict):
        return None, "patch_not_dict"
    if not isinstance(current_action, dict):
        return None, "action_not_dict"
    if str(current_action.get("op") or "") == "rule.upsert":
        return None, "patch_forbidden_for_rule_upsert"
    if "op" in patch and str(patch["op"]) != str(current_action.get("op")):
        return None, "patch_cannot_change_op"
    param_updates = patch.get("params")
    if not isinstance(param_updates, dict) or not param_updates:
        return None, "patch_params_empty"
    if str(current_action.get("op") or "") == "mcp.call":
        cur_p = current_action.get("params") or {}
        if ("server" in param_updates and str(param_updates["server"]) != str(cur_p.get("server"))) or (
            "tool" in param_updates and str(param_updates["tool"]) != str(cur_p.get("tool"))
        ):
            return None, "patch_cannot_change_mcp_target"
    merged = copy.deepcopy(current_action)
    merged["params"] = {**(merged.get("params") or {}), **param_updates}
    return validate_action(merged, mcp_safe_auto_tools=mcp_safe_auto_tools)


def is_blind_sender_rule(text: str) -> bool:
    return bool(BLIND_SENDER_RULE_RE.fullmatch(str(text or "").strip()))


def active_stopps(docs: list[dict[str, Any]] | None) -> set[str] | None:
    """Return active stop scopes, or None (fail-closed!) when stopps cannot be read."""
    if docs is None:
        return None
    out: set[str] = set()
    for d in docs:
        if not isinstance(d, dict) or d.get("active", True) is False:
            continue
        scope = str(d.get("scope") or d.get("id") or "all").strip().lower()
        if scope:
            out.add(scope)
    return out


def is_valid_stop_scope(scope: str) -> bool:
    sc = str(scope or "").strip().lower()
    return sc in VALID_RULE_SCOPES or (sc.startswith("mcp:") and MCP_SERVER_RE.fullmatch(sc[4:]) is not None)


def is_stopped(stops: set[str] | None, scope: str = "all") -> bool:
    if stops is None:
        return True  # fail-closed
    sc = (scope or "all").strip().lower()
    return ("all" in stops) or (sc in stops)


def required_scopes_for_action(canonical: dict[str, Any]) -> tuple[str, ...]:
    """Derive all E-STOP scopes implicated by a canonical action op."""
    op = str(canonical.get("op") or "")
    if op == "rule.upsert":
        sc = str((canonical.get("params") or {}).get("scope") or "all").strip().lower()
        return (sc,) if sc else ("all",)
    if op == "mcp.call":
        srv = str((canonical.get("params") or {}).get("server") or "").strip().lower()
        scopes = ["mcp"] + ([f"mcp:{srv}"] if srv else [])
        if srv in ("gmail", "mail"):
            scopes.append("mail")
        elif srv in ("drive", "calendar"):
            scopes.append(srv)
        return tuple(scopes)
    return ("all",)


def rule_matches_action(
    rule: dict[str, Any],
    action: dict[str, Any],
    scope: str,
    *,
    mcp_safe_auto_tools: set[str] | None = None,
) -> bool:
    """Strictly bind an Auto rule to `mcp.call`, scope, allowlisted tool, and exact `<server>:<tool>` target."""
    if not isinstance(rule, dict) or rule.get("auto") is not True or rule.get("active", True) is False:
        return False
    r_scope = str(rule.get("scope") or "").strip().lower()
    if r_scope not in VALID_RULE_SCOPES or r_scope not in ("all", scope.strip().lower()):
        return False
    op = str(action.get("op") or "")
    if op != "mcp.call" or str(rule.get("action_type") or "") != "mcp.call":
        return False
    if is_blind_sender_rule(str(rule.get("text") or "")):
        return False
    params = action.get("params") or {}
    srv_tool = f"{str(params.get('server') or '').strip().lower()}:{str(params.get('tool') or '').strip()}"
    if not mcp_safe_auto_tools or srv_tool not in mcp_safe_auto_tools:
        return False
    target = str(rule.get("allowed_target") or "").strip()
    return bool(target) and MCP_TARGET_RE.fullmatch(target) is not None and srv_tool == target


def is_cmd_allowed(argv: list[str], allowed_prefixes: list[str]) -> bool:
    """Return True iff argv[0] resolves to or inside an allowlisted executable prefix."""
    if not argv or not isinstance(argv[0], str):
        return False
    try:
        exe = str(pathlib.Path(argv[0]).expanduser().resolve())
    except OSError:
        return False
    for pref in allowed_prefixes:
        try:
            rp = str(pathlib.Path(pref).expanduser().resolve())
        except OSError:
            continue
        if exe == rp or exe.startswith(rp + os.sep):
            return True
    return False


def _parse_mail_ts(date_header: str) -> float | None:
    if not date_header:
        return None
    try:
        dt = email.utils.parsedate_to_datetime(date_header)
        return dt.timestamp() if dt else None
    except Exception:
        return None


def _collect_read_and_truncated(
    atts: list[dict[str, Any]],
    att_texts: list[dict[str, Any]],
) -> tuple[dict[str, int], list[str]]:
    read_counts: dict[str, int] = {}
    truncated: list[str] = []
    for t in att_texts:
        fn = str(t.get("filename") or "").strip()
        if bool(t.get("truncated")) or bool(t.get("pages_truncated")):
            truncated.append(fn or "PDF")
            continue
        if t.get("text_extracted") is not False and len(str(t.get("text") or "").strip()) >= PDF_EXTRACT_MIN_CHARS and fn:
            read_counts[fn] = read_counts.get(fn, 0) + 1
    for a in atts:
        fn = str(a.get("filename") or "").strip()
        if bool(a.get("truncated")) or bool(a.get("pages_truncated")):
            truncated.append(fn or "Attachment")
    return read_counts, truncated


def _check_airbag_attachments(
    atts: list[dict[str, Any]],
    att_texts: list[dict[str, Any]],
    *,
    allow_unread: bool = False,
) -> str | None:
    read_counts, truncated = _collect_read_and_truncated(atts, att_texts)
    if truncated:
        return f"Document attachment truncated/incompletely read ({', '.join(truncated[:3])})"
    if allow_unread:
        return None
    unread: list[str] = []
    for a in atts:
        fn = str(a.get("filename") or "").strip()
        if not (DOC_ATTACHMENT_EXT_RE.search(fn) or "pdf" in str(a.get("mimeType") or "").lower()):
            continue
        pst = str(a.get("pdf_status") or "").strip()
        if a.get("text_extracted") is False or (pst and pst != "read") or not fn or read_counts.get(fn, 0) <= 0:
            unread.append(fn or "PDF")
            continue
        read_counts[fn] -= 1
    if unread:
        return f"Document attachment not fully read ({', '.join(unread[:3])})"
    return None


def check_mail_airbag(
    mail: dict[str, Any],
    reason: str,
    *,
    now_ts: float | None = None,
    allow_unread_attachments: bool = False,
) -> str | None:
    """Deterministic post-LLM safety airbag for ALL mail-triggered Auto Class 2 MCP actions."""
    if not str(reason or "").strip():
        return "Missing reason for auto action"
    subj = str(mail.get("subject") or "").strip()
    body = str(mail.get("body") or mail.get("snippet") or "").strip()
    if not subj and not body:
        return "Incomplete email context (subject and body missing)"
    raw_atts, raw_texts = mail.get("attachments"), mail.get("attachment_texts")
    if (raw_atts is not None and not isinstance(raw_atts, list)) or (raw_texts is not None and not isinstance(raw_texts, list)):
        return "Invalid attachment metadata"
    atts, att_texts = raw_atts or [], raw_texts or []
    if any(not isinstance(a, dict) for a in atts) or any(not isinstance(t, dict) for t in att_texts):
        return "Invalid attachment entries"
    att_names = " ".join(str(a.get("filename") or "") for a in atts)
    pdf_joined = "\n".join(str(t.get("text") or "") for t in att_texts if str(t.get("text") or "").strip())
    haystack = f"{subj}\n{att_names}\n{body}\n{pdf_joined}"
    if m := CRITICAL_AIRBAG_RE.search(haystack):
        return f"Critical content detected ({m.group(0)})"
    if pm := MANUAL_PAYMENT_REQUIRED_RE.search(haystack):
        return f"Manual payment required ({pm.group(0)})"
    if vm := FRESH_VERIFICATION_SUBJECT_RE.search(subj):
        cur = time.time() if now_ts is None else float(now_ts)
        mts = _parse_mail_ts(str(mail.get("date") or ""))
        if mts is None or (cur - mts) < FRESH_VERIFICATION_MAX_AGE_S:
            return f"Fresh verification email <24h ({vm.group(0)})"
    return _check_airbag_attachments(atts, att_texts, allow_unread=allow_unread_attachments)


def _needs_mail_airbag(canonical: dict[str, Any], scope: str, mail_context: dict[str, Any] | None) -> bool:
    op = str(canonical.get("op") or "")
    mcp_srv = str((canonical.get("params") or {}).get("server") or "").strip().lower() if op == "mcp.call" else ""
    return scope.strip().lower() == "mail" or mcp_srv in ("gmail", "mail") or mail_context is not None


def _is_additive_mail_label_action(canonical: dict[str, Any]) -> bool:
    """Return True only for strictly additive Gmail label tools that can never remove INBOX."""
    if str(canonical.get("op") or "") != "mcp.call":
        return False
    params = canonical.get("params") or {}
    srv = str(params.get("server") or "").strip().lower()
    tool = str(params.get("tool") or "").strip()
    args = params.get("arguments") if isinstance(params.get("arguments"), dict) else {}
    if any(k in args for k in ("removeLabelIds", "remove_label_ids")):
        return False
    return srv in ("gmail", "mail") and tool in ("label_thread", "label_message")


def evaluate_policy(
    action: dict[str, Any],
    *,
    stops: set[str] | None,
    scope: str = "all",
    owner_approved: bool = False,
    rules: list[dict[str, Any]] | None = None,
    matched_rule_id: str = "",
    mail_context: dict[str, Any] | None = None,
    reason: str = "",
    mcp_safe_auto_tools: set[str] | None = None,
    now_ts: float | None = None,
) -> PolicyDecision:
    """4-step Policy Gate (ARCHITECTURE.md Principle 5)."""
    if is_stopped(stops, scope):
        return PolicyDecision("DENY", "not_aus_active" if stops is not None else "stopps_unreadable_fail_closed")
    canonical, err = validate_action(action, mcp_safe_auto_tools=mcp_safe_auto_tools)
    if err or canonical is None:
        return PolicyDecision("DENY", f"invalid_action:{err}")
    for req_sc in required_scopes_for_action(canonical):
        if is_stopped(stops, req_sc):
            return PolicyDecision("DENY", f"not_aus_active:{req_sc}" if stops is not None else "stopps_unreadable_fail_closed")
    if owner_approved is True:
        return PolicyDecision("ALLOW", "owner_approved")
    spec = ACTION_SPECS[canonical["op"]]
    mcp_auto_ok = canonical["op"] == "mcp.call" and canonical["action_class"] == 2
    always_card = bool(spec["always_card"]) and not mcp_auto_ok
    if canonical["action_class"] == 3 or (canonical["retry_mode"] == "no_auto_retry" and not mcp_auto_ok) or always_card:
        return PolicyDecision("CARD", f"requires_1click:{canonical['op']}")
    candidates = [
        r for r in (rules or [])
        if isinstance(r, dict) and (not matched_rule_id or str(r.get("id") or "") == matched_rule_id)
        and rule_matches_action(r, canonical, scope, mcp_safe_auto_tools=mcp_safe_auto_tools)
    ]
    if not candidates:
        return PolicyDecision("CARD", "no_matching_auto_rule")
    if _needs_mail_airbag(canonical, scope, mail_context):
        if not isinstance(mail_context, dict) or not mail_context:
            return PolicyDecision("CARD", "airbag:missing_mail_context")
        allow_unread = _is_additive_mail_label_action(canonical)
        if block := check_mail_airbag(mail_context, reason, now_ts=now_ts, allow_unread_attachments=allow_unread):
            return PolicyDecision("CARD", f"airbag:{block}")
    return PolicyDecision("AUTO", "matched_auto_rule", rule_id=str(candidates[0].get("id") or ""))
