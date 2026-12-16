#!/usr/bin/env python3
"""octo_mail_triage.py: Stateless Mail-Triage periodic Goal for Octo Slim.

Architecture guarantees (ARCHITECTURE.md Principles 1, 2, 3, 5):
- Zero direct external side-effects (never archives, drafts, sends, or uploads directly)
- Fail-closed NOT-AUS check before touching Gmail or calling the LLM
- Honest PDF extraction via `pdftotext` (marks `pdf_read_ok=False` / `pdf_text_truncated=True`
  so `octo_policy` Post-LLM Airbag never blindly approves unread/truncated PDFs)
- Every proposed action passes `octo_policy.evaluate_policy`:
  * `AUTO` -> enqueued in `queue/tri-<id>` for `octo_worker` + `octo_actions`
  * `CARD` -> written as single-format `cards/tri-<id>` (`status=open`) + push notify
- Outputs strict 3-state JSON (`GREEN | NEEDS_OWNER | RED`) on stdout.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import pathlib
import re
import subprocess
import sys
import time
from datetime import datetime, timezone
from typing import Any, Callable

CORE_DIR = pathlib.Path(__file__).resolve().parent
if str(CORE_DIR) not in sys.path:
    sys.path.insert(0, str(CORE_DIR))

from octo_chat import build_agy_runner, default_cli_runner
from octo_google import build_google_connectors
from octo_policy import action_version, active_stopps, evaluate_policy, is_stopped, validate_action
from octo_store import OctoStore, StoreError, is_safe_doc_id

MAX_PDF_CHARS = 8000
MAX_PDF_BYTES = 10 * 1024 * 1024
PDF_TIMEOUT_S = 15
SAFE_ID_RE = re.compile(r"[^a-zA-Z0-9._-]+")

TRIAGE_SYSTEM_PROMPT = (
    "Du bist der Octo Slim Mail-Triage-Klassifikator.\n"
    "Analysiere genau EINE eingehende E-Mail (inkl. PDF-Textauszug falls vorhanden) und die aktiven Nutzer-Regeln.\n"
    "Antworte AUSSCHLIESSLICH mit einem JSON-Objekt (kein Markdown, kein Fließtext):\n"
    "{\n"
    '  "skip": false,\n'
    '  "title": "Kurzer deutscher Kartentitel (max 80 Zeichen)",\n'
    '  "summary": "1-2 Sätze Zusammenfassung auf Deutsch",\n'
    '  "reason": "Warum diese Aktion vorgeschlagen wird",\n'
    '  "rule_id": "",\n'
    '  "action": {\n'
    '    "op": "mail.archive | mail.draft | drive.file_attachment | calendar.create_internal | rule.upsert | mail.send | calendar.invite",\n'
    '    "params": {...},\n'
    '    "idempotency_key": "tri-<eindeutiger-key>"\n'
    "  }\n"
    "}\n"
    "Regeln:\n"
    "- Wenn keine Aktion nötig ist (z.B. bereits erledigt/irrelevant), setze skip=true.\n"
    "- Wenn eine aktive Regel aus RULES exakt passt, gib deren id in rule_id an.\n"
    "- Verwende für drive.file_attachment ausschließlich folder_id aus ALLOWED_DRIVE_FOLDERS.\n"
)


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _safe_tri_id(message_id: str) -> str:
    cleaned = SAFE_ID_RE.sub("-", str(message_id or "")).strip("-")[:72]
    cand = f"tri-{cleaned}" if cleaned else ""
    if cand and is_safe_doc_id(cand):
        return cand
    return "tri-" + hashlib.sha256(str(message_id).encode("utf-8")).hexdigest()[:16]


def extract_pdf_text(pdf_bytes: bytes, *, max_chars: int = MAX_PDF_CHARS) -> tuple[str, bool, bool]:
    """Extract text from PDF bytes via `pdftotext` without temp files.

    Returns `(text, pdf_read_ok, pdf_text_truncated)` — fails closed (`read_ok=False`) on any error.
    """
    if not pdf_bytes or len(pdf_bytes) > MAX_PDF_BYTES:
        return "", False, False
    try:
        proc = subprocess.run(
            ["pdftotext", "-layout", "-", "-"],
            input=pdf_bytes,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=PDF_TIMEOUT_S,
        )
    except Exception:
        return "", False, False
    if proc.returncode != 0:
        return "", False, False
    text = proc.stdout.decode("utf-8", "replace").strip()
    if not text:
        return "", False, False
    truncated = len(text) > max_chars
    return text[:max_chars], True, truncated


def _parse_llm_json(raw: str) -> dict[str, Any] | None:
    s = str(raw or "").strip()
    if s.startswith("```"):
        s = re.sub(r"^```(?:json)?\s*|\s*```$", "", s, flags=re.S).strip()
    dec, last_obj, pos = json.JSONDecoder(), None, 0
    while (idx := s.find("{", pos)) >= 0:
        try:
            obj, end = dec.raw_decode(s, idx)
            if isinstance(obj, dict):
                last_obj = obj
            pos = max(idx + 1, end)
        except json.JSONDecodeError:
            pos = idx + 1
    return last_obj


def _build_triage_prompt(
    mail_ctx: dict[str, Any],
    rules: list[dict[str, Any]],
    allowed_drive_folders: set[str],
) -> str:
    compact_rules = [
        {
            "id": r.get("id"),
            "scope": r.get("scope"),
            "action_type": r.get("action_type"),
            "allowed_target": r.get("allowed_target", ""),
            "auto": bool(r.get("auto")),
            "text": str(r.get("text") or "")[:300],
        }
        for r in rules
        if r.get("active") is not False and str(r.get("scope") or "").lower() in ("mail", "all")
    ]
    return (
        TRIAGE_SYSTEM_PROMPT
        + "\nALLOWED_DRIVE_FOLDERS: "
        + json.dumps(sorted(allowed_drive_folders), ensure_ascii=False)
        + "\nRULES:\n"
        + json.dumps(compact_rules, ensure_ascii=False, indent=2)
        + "\nEMAIL:\n"
        + json.dumps(mail_ctx, ensure_ascii=False, indent=2)
    )


def _load_mail_context(
    msg: dict[str, Any],
    mail_conn: Any,
    *,
    pdf_extractor: Callable[[bytes], tuple[str, bool, bool]] = extract_pdf_text,
) -> dict[str, Any]:
    raw_atts = [a for a in (msg.get("attachments") or []) if isinstance(a, dict)]
    atts_out: list[dict[str, Any]] = []
    att_texts: list[dict[str, Any]] = []
    pdf_idx = 0
    for att in raw_atts:
        fname = str(att.get("filename") or "").strip()
        mime = str(att.get("mimeType") or att.get("mime_type") or "application/octet-stream").strip()
        is_pdf = fname.lower().endswith(".pdf") or "pdf" in mime.lower()
        entry: dict[str, Any] = {
            "attachment_id": att.get("attachment_id"),
            "filename": fname or ("attachment.pdf" if is_pdf else "attachment"),
            "mimeType": mime,
        }
        if is_pdf:
            if pdf_idx >= 3:
                entry.update({"text_extracted": False, "truncated": True, "pdf_status": "overflow"})
            else:
                try:
                    dl = mail_conn.download_attachment(message_id=msg["id"], attachment_id=att["attachment_id"])
                    txt, ok, trunc = pdf_extractor(dl["content"])
                except Exception:
                    txt, ok, trunc = "", False, False
                entry.update({
                    "text_extracted": bool(ok),
                    "truncated": bool(trunc),
                    "pdf_status": "read" if (ok and not trunc) else "failed",
                })
                att_texts.append({
                    "filename": entry["filename"],
                    "text": txt,
                    "truncated": bool(trunc),
                    "text_extracted": bool(ok),
                })
            pdf_idx += 1
        atts_out.append(entry)
    return {
        "message_id": str(msg.get("id") or ""),
        "thread_id": str(msg.get("thread_id") or ""),
        "from": str(msg.get("from") or ""),
        "to": str(msg.get("to") or ""),
        "subject": str(msg.get("subject") or ""),
        "date": str(msg.get("date") or ""),
        "snippet": str(msg.get("snippet") or "")[:500],
        "body": str(msg.get("body_text") or "")[:4000],
        "attachments": atts_out,
        "attachment_texts": att_texts,
    }


def run_mail_triage(
    *,
    store: Any,
    mail_conn: Any,
    runner: Callable[[str], str],
    allowed_drive_folders: set[str] | None = None,
    max_messages: int = 10,
    query: str = "in:inbox -label:Agent/Seen",
    pdf_extractor: Callable[[bytes], tuple[str, bool, bool]] = extract_pdf_text,
    clock: Callable[[], str] = now_iso,
    now_ts_fn: Callable[[], float] = time.time,
) -> dict[str, Any]:
    """Run one stateless Mail-Triage pass and return `{outcome, summary, auto_enqueued, cards_created}`."""
    try:
        stops = active_stopps(store.list_col("stopps"))
    except StoreError as exc:
        return {"outcome": "RED", "summary": f"stopps_unreadable_fail_closed:{exc}", "auto_enqueued": 0, "cards_created": 0}

    if is_stopped(stops, "all") or is_stopped(stops, "mail"):
        return {"outcome": "GREEN", "summary": "NOT-AUS aktiv — Mail-Triage pausiert.", "auto_enqueued": 0, "cards_created": 0}

    try:
        rules = store.list_col("rules", limit=200)
        unseen: list[dict[str, Any]] = []
        page_token, pages = "", 0
        while len(unseen) < max_messages and pages < 5:
            pages += 1
            try:
                batch = mail_conn.list_unseen(query=query, max_results=max_messages, page_token=page_token, include_next_token=True)
            except TypeError:
                batch = mail_conn.list_unseen(query=query, max_results=max_messages)
                page_token = ""
            if isinstance(batch, tuple):
                items, page_token = list(batch[0] or []), str(batch[1] or "")
            else:
                items, page_token = list(batch or []), ""
            for stub in items:
                mid = str(stub.get("id") or "").strip()
                if not mid:
                    continue
                tid = _safe_tri_id(mid)
                if store.get_doc(f"cards/{tid}") is not None or store.get_doc(f"queue/{tid}") is not None or store.get_doc(f"activity/skip-{tid}") is not None:
                    continue
                unseen.append(stub)
                if len(unseen) >= max_messages:
                    break
            if not page_token or not items:
                break
    except Exception as exc:
        return {"outcome": "RED", "summary": f"mail_triage_fetch_failed:{str(exc)[:180]}", "auto_enqueued": 0, "cards_created": 0}

    allowed_folders = set(allowed_drive_folders or set())
    auto_count, card_count, skipped, errors = 0, 0, 0, 0
    err_notes: list[str] = []
    now_s = clock()
    now_ts = now_ts_fn()

    for stub in unseen[:max_messages]:
        mid = str(stub.get("id") or "").strip()
        if not mid:
            continue
        tri_id = _safe_tri_id(mid)
        try:
            cur_stops = active_stopps(store.list_col("stopps"))
            if is_stopped(cur_stops, "all") or is_stopped(cur_stops, "mail"):
                break
            if store.get_doc(f"cards/{tri_id}") is not None or store.get_doc(f"queue/{tri_id}") is not None or store.get_doc(f"activity/skip-{tri_id}") is not None:
                skipped += 1
                continue

            msg = mail_conn.get_message(mid)
            mail_ctx = _load_mail_context(msg, mail_conn, pdf_extractor=pdf_extractor)
            prompt = _build_triage_prompt(mail_ctx, rules, allowed_folders)
            proposal = _parse_llm_json(runner(prompt))
            if not proposal:
                errors += 1
                err_notes.append(f"{mid}:invalid_llm_json")
                continue
            if proposal.get("skip") is True:
                store.set_doc(f"activity/skip-{tri_id}", {"ts": now_s, "mode": "SKIP", "op": "mail.triage", "summary": f"Übersprungen: {str(msg.get('subject') or mid)[:160]}"})
                skipped += 1
                continue
            if not isinstance(proposal.get("action"), dict):
                errors += 1
                err_notes.append(f"{mid}:missing_action")
                continue

            raw_act = dict(proposal["action"])
            if not raw_act.get("idempotency_key"):
                raw_act["idempotency_key"] = tri_id
            rule_id = str(proposal.get("rule_id") or "").strip()
            reason = str(proposal.get("reason") or "")

            canonical, v_err = validate_action(raw_act, allowed_drive_folders=allowed_folders)
            if v_err or canonical is None:
                errors += 1
                err_notes.append(f"{mid}:{v_err or 'invalid_action'}")
                continue

            dec = evaluate_policy(
                canonical,
                scope="mail",
                owner_approved=False,
                stops=cur_stops,
                rules=rules,
                matched_rule_id=rule_id,
                mail_context=mail_ctx,
                reason=reason,
                allowed_drive_folders=allowed_folders,
                now_ts=now_ts,
            )
            if dec.mode == "DENY":
                skipped += 1
                continue

            if dec.mode == "AUTO":
                store.set_doc(
                    f"queue/{tri_id}",
                    {
                        "idempotency_key": tri_id,
                        "type": "action",
                        "status": "queued",
                        "lane": "fast",
                        "priority": 1,
                        "run_at": now_s,
                        "scope": "mail",
                        "action": canonical,
                        "retry_mode": canonical["retry_mode"],
                        "owner_approved": False,
                        "matched_rule_id": dec.rule_id,
                        "mail_context": mail_ctx,
                        "reason": reason[:240],
                        "in_flight": False,
                        "attempt": 0,
                        "updated_at": now_s,
                    },
                )
                auto_count += 1
            elif dec.mode == "CARD":
                title = str(proposal.get("title") or msg.get("subject") or "Neue Mail-Aktion").strip()[:120]
                summary = str(proposal.get("summary") or msg.get("snippet") or "").strip()[:400]
                store.set_doc(
                    f"cards/{tri_id}",
                    {
                        "title": title,
                        "summary": summary,
                        "scope": "mail",
                        "source": "Gmail",
                        "status": "open",
                        "action": canonical,
                        "action_class": canonical["action_class"],
                        "action_version": action_version(canonical),
                        "card_reason": dec.reason[:200],
                        "message_id": mid,
                        "source_context": mail_ctx,
                        "created_at": now_s,
                        "updated_at": now_s,
                    },
                )
                card_count += 1
        except Exception as exc:
            errors += 1
            err_notes.append(f"{mid}:{str(exc)[:80]}")

    outcome = "RED" if errors > 0 else ("NEEDS_OWNER" if card_count > 0 else "GREEN")
    summary = f"Mail-Triage: {len(unseen)} geprüft, {auto_count} Auto-Queue, {card_count} Karten, {skipped} übersprungen"
    if errors > 0:
        summary += f", {errors} Fehler ({'; '.join(err_notes[:2])})"
    return {"outcome": outcome, "summary": summary[:240], "auto_enqueued": auto_count, "cards_created": card_count, "errors": errors}


def _build_triage_runner(triage_cfg: dict[str, Any], chat_cfg: dict[str, Any]) -> Callable[[str], str]:
    raw_cmd = os.environ.get("OCTO_TRIAGE_CMD", "").strip()
    cmd = json.loads(raw_cmd) if raw_cmd.startswith("[") else (raw_cmd.split() if raw_cmd else list(triage_cfg.get("cmd") or []))
    timeout_s = int(triage_cfg.get("timeout_s") or 60)
    if cmd and pathlib.Path(str(cmd[0])).name != "agy":
        return default_cli_runner(cmd, timeout_s=timeout_s)
    agy_bin = str((cmd[0] if cmd else "") or triage_cfg.get("agy_bin") or chat_cfg.get("agy_bin") or ((chat_cfg.get("cmd") or [""])[0] if isinstance(chat_cfg.get("cmd"), list) else "") or "agy").strip()
    model = str(triage_cfg.get("model") or "gemini-4-carbon").strip()
    effort = str(triage_cfg.get("effort") or "low").strip()
    agy_run = build_agy_runner({"agy_bin": agy_bin, "readonly": True, "timeout_s": timeout_s, **({"settings_path": triage_cfg["settings_path"]} if "settings_path" in triage_cfg else {})})
    return lambda prompt: str(agy_run(prompt, model=model, effort=effort).get("text") or "")


def main() -> int:
    ap = argparse.ArgumentParser(description="Octo Slim stateless Mail-Triage Goal")
    ap.add_argument("--max-messages", type=int, default=None)
    args = ap.parse_args()
    try:
        store = OctoStore()
        worker_cfg = dict(store.cfg.get("worker") or {})
        triage_cfg = dict(store.cfg.get("mail_triage") or {})
        runner = _build_triage_runner(triage_cfg, dict(store.cfg.get("chat") or {}))
        connectors = build_google_connectors(store.cfg)
        folders = {str(f).strip() for f in (worker_cfg.get("allowed_drive_folders") or []) if str(f).strip()}
        max_msgs = int(args.max_messages if args.max_messages is not None else (triage_cfg.get("max_messages") or 10))
        query = str(triage_cfg.get("query") or "in:inbox -label:Agent/Seen")
        res = run_mail_triage(
            store=store, mail_conn=connectors.mail, runner=runner,
            allowed_drive_folders=folders, max_messages=max_msgs, query=query,
        )
    except Exception as exc:
        res = {"outcome": "RED", "summary": f"mail_triage_setup_failed:{str(exc)[:180]}", "auto_enqueued": 0, "cards_created": 0, "errors": 1}
    print(json.dumps(res, ensure_ascii=False))
    return 0 if res["outcome"] != "RED" else 1


if __name__ == "__main__":
    raise SystemExit(main())
