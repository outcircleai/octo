#!/usr/bin/env python3
"""octo_google.py: Minimal, stdlib-only Google API connectors for Octo Slim.

Provides the exact connector contract consumed by `octo_actions.py` and `octo_mail_triage.py`:
- `GmailConnector`: list_unseen, get_message, download_attachment, archive, create_draft, send_message
- `DriveConnector`: find_by_octo_key, upload_file (never deletes/moves files)
- `CalendarConnector`: list_events, create_event (sendUpdates='none' for internal, 'all' for invites)
"""
from __future__ import annotations

import base64
import email.message
import email.utils
import json
import os
import pathlib
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from dataclasses import dataclass
from typing import Any, Callable

GMAIL_BASE = "https://gmail.googleapis.com/gmail/v1/users/me"
DRIVE_BASE = "https://www.googleapis.com/drive/v3"
DRIVE_UPLOAD_BASE = "https://www.googleapis.com/upload/drive/v3"
CAL_BASE = "https://www.googleapis.com/calendar/v3"
TOKEN_URI_DEFAULT = "https://oauth2.googleapis.com/token"
HTTP_TIMEOUT_S = 30


class GoogleAPIError(RuntimeError):
    """Raised on Google OAuth2 or REST API errors."""


HttpFn = Callable[[str, str, dict[str, str], bytes | None], tuple[int, bytes]]


def default_http(method: str, url: str, headers: dict[str, str], body: bytes | None = None) -> tuple[int, bytes]:
    req = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT_S) as resp:
            return int(resp.status), resp.read()
    except urllib.error.HTTPError as exc:
        return int(exc.code), exc.read()
    except Exception as exc:
        raise GoogleAPIError(f"http_{method}_failed:{exc}") from exc


def _check_header_safe(val: str, name: str) -> str:
    s = str(val or "").strip()
    if "\r" in s or "\n" in s:
        raise GoogleAPIError(f"crlf_forbidden_in_{name}")
    return s


def _b64url_decode(data: str) -> bytes:
    s = str(data or "")
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def _b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode("ascii")


def _escape_drive_q(val: str) -> str:
    return str(val or "").replace("\\", "\\\\").replace("'", "\\'")


def _save_json_atomic(path: pathlib.Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.parent / f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp"
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=2)
    except Exception:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    os.replace(tmp, path)


class OAuthTokenSource:
    """Loads and auto-refreshes a Google OAuth2 token JSON file (stdlib-only)."""

    def __init__(
        self,
        token_path: str | pathlib.Path,
        *,
        client_secret_path: str | pathlib.Path | None = None,
        http_fn: HttpFn = default_http,
        time_fn: Callable[[], float] = time.time,
    ):
        self.token_path = pathlib.Path(token_path).expanduser()
        self.client_secret_path = pathlib.Path(client_secret_path).expanduser() if client_secret_path else None
        self.http_fn = http_fn
        self.time_fn = time_fn

    def _load_client_creds(self, tok: dict[str, Any]) -> tuple[str, str, str]:
        cid = str(tok.get("client_id") or "").strip()
        csec = str(tok.get("client_secret") or "").strip()
        turi = str(tok.get("token_uri") or TOKEN_URI_DEFAULT).strip()
        if cid and csec:
            return cid, csec, turi
        if self.client_secret_path and self.client_secret_path.is_file():
            raw = json.loads(self.client_secret_path.read_text(encoding="utf-8"))
            sec = raw.get("installed") or raw.get("web") or raw
            if sec.get("client_id") and sec.get("client_secret"):
                return str(sec["client_id"]), str(sec["client_secret"]), str(sec.get("token_uri") or turi)
        raise GoogleAPIError("oauth_client_credentials_missing")

    def get_access_token(self) -> str:
        if not self.token_path.is_file():
            raise GoogleAPIError(f"oauth_token_missing:{self.token_path}")
        try:
            tok = json.loads(self.token_path.read_text(encoding="utf-8"))
        except Exception as exc:
            raise GoogleAPIError(f"oauth_token_unreadable:{exc}") from exc
        if not isinstance(tok, dict):
            raise GoogleAPIError("oauth_token_invalid")

        access = str(tok.get("access_token") or tok.get("token") or "").strip()
        exp = float(tok.get("expires_at") or 0)
        if access and exp > self.time_fn() + 60:
            return access

        refresh = str(tok.get("refresh_token") or "").strip()
        if not refresh:
            if access:
                return access
            raise GoogleAPIError("oauth_refresh_token_missing")

        cid, csec, turi = self._load_client_creds(tok)
        form = urllib.parse.urlencode({
            "client_id": cid,
            "client_secret": csec,
            "refresh_token": refresh,
            "grant_type": "refresh_token",
        }).encode("utf-8")
        code, raw = self.http_fn("POST", turi, {"Content-Type": "application/x-www-form-urlencoded"}, form)
        if code != 200:
            raise GoogleAPIError(f"oauth_refresh_failed_http_{code}:{raw.decode('utf-8', 'replace')[:160]}")
        res = json.loads(raw.decode("utf-8"))
        new_tok = str(res.get("access_token") or "").strip()
        if not new_tok:
            raise GoogleAPIError("oauth_refresh_empty_access_token")
        tok["access_token"] = new_tok
        tok["token"] = new_tok
        tok["expires_at"] = int(self.time_fn()) + int(res.get("expires_in") or 3600)
        _save_json_atomic(self.token_path, tok)
        return new_tok


class _GoogleClientBase:
    def __init__(self, token_source: OAuthTokenSource, http_fn: HttpFn = default_http):
        self.token_source = token_source
        self.http_fn = http_fn

    def _req_json(self, method: str, url: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
        hdrs = {"Authorization": f"Bearer {self.token_source.get_access_token()}"}
        raw_body: bytes | None = None
        if body is not None:
            hdrs["Content-Type"] = "application/json; charset=utf-8"
            raw_body = json.dumps(body, ensure_ascii=False).encode("utf-8")
        code, resp = self.http_fn(method, url, hdrs, raw_body)
        if code >= 400:
            raise GoogleAPIError(f"google_api_http_{code}:{resp.decode('utf-8', 'replace')[:200]}")
        return json.loads(resp.decode("utf-8")) if resp else {}


class GmailConnector(_GoogleClientBase):
    """Capability-safe Gmail REST connector (never deletes or trashes)."""

    def __init__(self, token_source: OAuthTokenSource, http_fn: HttpFn = default_http):
        super().__init__(token_source, http_fn)
        self._label_cache: dict[str, str] = {}

    def _ensure_label_id(self, name: str) -> str:
        clean = _check_header_safe(name, "label")
        if clean in self._label_cache:
            return self._label_cache[clean]
        data = self._req_json("GET", f"{GMAIL_BASE}/labels")
        for lbl in data.get("labels") or []:
            if isinstance(lbl, dict) and lbl.get("name") and lbl.get("id"):
                self._label_cache[str(lbl["name"])] = str(lbl["id"])
        if clean in self._label_cache:
            return self._label_cache[clean]
        created = self._req_json(
            "POST",
            f"{GMAIL_BASE}/labels",
            {"name": clean, "labelListVisibility": "labelShow", "messageListVisibility": "show"},
        )
        lid = str(created.get("id") or "")
        if not lid:
            raise GoogleAPIError(f"gmail_label_create_failed:{clean}")
        self._label_cache[clean] = lid
        return lid

    def list_unseen(self, *, query: str = "in:inbox -label:Agent/Seen", max_results: int = 20) -> list[dict[str, str]]:
        qs = urllib.parse.urlencode({"q": query, "maxResults": max(1, min(int(max_results), 50))})
        data = self._req_json("GET", f"{GMAIL_BASE}/messages?{qs}")
        return [
            {"id": str(m["id"]), "thread_id": str(m.get("threadId") or "")}
            for m in (data.get("messages") or [])
            if isinstance(m, dict) and m.get("id")
        ]

    def get_message(self, message_id: str) -> dict[str, Any]:
        mid = urllib.parse.quote(str(message_id), safe="")
        data = self._req_json("GET", f"{GMAIL_BASE}/messages/{mid}?format=full")
        payload = data.get("payload") or {}
        hdrs = {
            str(h.get("name") or "").lower(): str(h.get("value") or "")
            for h in (payload.get("headers") or [])
            if isinstance(h, dict)
        }
        texts: list[str] = []
        attachments: list[dict[str, Any]] = []

        def _walk(part: dict[str, Any]) -> None:
            mime = str(part.get("mimeType") or "").lower()
            fname = str(part.get("filename") or "").strip()
            body = part.get("body") or {}
            if fname and body.get("attachmentId"):
                attachments.append({
                    "attachment_id": str(body["attachmentId"]),
                    "filename": fname,
                    "mime_type": mime or "application/octet-stream",
                    "size": int(body.get("size") or 0),
                })
            elif mime == "text/plain" and body.get("data"):
                texts.append(_b64url_decode(str(body["data"])).decode("utf-8", "replace"))
            for sub in part.get("parts") or []:
                if isinstance(sub, dict):
                    _walk(sub)

        _walk(payload)
        return {
            "id": str(data.get("id") or message_id),
            "thread_id": str(data.get("threadId") or ""),
            "from": hdrs.get("from", ""),
            "to": hdrs.get("to", ""),
            "subject": hdrs.get("subject", ""),
            "date": hdrs.get("date", ""),
            "message_id_hdr": hdrs.get("message-id", ""),
            "references": hdrs.get("references", ""),
            "snippet": str(data.get("snippet") or ""),
            "body_text": "\n".join(texts).strip(),
            "attachments": attachments,
            "url": f"https://mail.google.com/mail/u/0/#all/{data.get('id') or message_id}",
        }

    def download_attachment(self, *, message_id: str, attachment_id: str) -> dict[str, Any]:
        mid = urllib.parse.quote(str(message_id), safe="")
        aid = urllib.parse.quote(str(attachment_id), safe="")
        data = self._req_json("GET", f"{GMAIL_BASE}/messages/{mid}/attachments/{aid}")
        raw_b64 = str(data.get("data") or "")
        if not raw_b64:
            raise GoogleAPIError("gmail_attachment_empty")
        return {"content": _b64url_decode(raw_b64), "mime_type": "application/pdf"}

    def archive(self, message_ids: list[str], *, labels: list[str] | None = None) -> dict[str, Any]:
        lbl_ids = [self._ensure_label_id(lbl) for lbl in (labels or ["Agent/Seen"])]
        for raw_mid in message_ids:
            mid = urllib.parse.quote(str(raw_mid), safe="")
            self._req_json(
                "POST",
                f"{GMAIL_BASE}/messages/{mid}/modify",
                {"addLabelIds": lbl_ids, "removeLabelIds": ["INBOX"]},
            )
        first = str(message_ids[0]) if message_ids else ""
        return {"url": f"https://mail.google.com/mail/u/0/#all/{first}" if first else "", "labels": list(labels or [])}

    def _build_mime(
        self,
        *,
        to: str,
        subject: str,
        body: str,
        in_reply_to: str | None = None,
        references: str | None = None,
    ) -> str:
        msg = email.message.EmailMessage()
        msg["To"] = _check_header_safe(to, "to")
        msg["Subject"] = _check_header_safe(subject, "subject")
        if in_reply_to:
            msg["In-Reply-To"] = _check_header_safe(in_reply_to, "in_reply_to")
        if references:
            msg["References"] = _check_header_safe(references, "references")
        msg.set_content(str(body or ""))
        return _b64url_encode(msg.as_bytes())

    def create_draft(
        self,
        *,
        to: str,
        subject: str,
        body: str,
        thread_id: str | None = None,
        in_reply_to: str | None = None,
        references: str | None = None,
    ) -> dict[str, Any]:
        raw = self._build_mime(to=to, subject=subject, body=body, in_reply_to=in_reply_to, references=references)
        message_obj: dict[str, Any] = {"raw": raw}
        if thread_id:
            message_obj["threadId"] = str(thread_id)
        out = self._req_json("POST", f"{GMAIL_BASE}/drafts", {"message": message_obj})
        did = str(out.get("id") or "")
        return {"draft_id": did, "url": f"https://mail.google.com/mail/u/0/#drafts/{did}" if did else ""}

    def send_message(
        self,
        *,
        to: str,
        subject: str,
        body: str,
        thread_id: str | None = None,
        in_reply_to: str | None = None,
        references: str | None = None,
    ) -> dict[str, Any]:
        raw = self._build_mime(to=to, subject=subject, body=body, in_reply_to=in_reply_to, references=references)
        payload: dict[str, Any] = {"raw": raw}
        if thread_id:
            payload["threadId"] = str(thread_id)
        out = self._req_json("POST", f"{GMAIL_BASE}/messages/send", payload)
        mid = str(out.get("id") or "")
        return {"message_id": mid, "url": f"https://mail.google.com/mail/u/0/#sent/{mid}" if mid else ""}


class DriveConnector(_GoogleClientBase):
    """Idempotent Drive upload connector (never deletes or moves files)."""

    def find_by_octo_key(self, *, folder_id: str, octo_key: str) -> dict[str, Any] | None:
        key_val = _escape_drive_q(str(octo_key)[:120])
        q = (
            f"'{_escape_drive_q(folder_id)}' in parents and trashed = false "
            f"and appProperties has {{ key='octo_key' and value='{key_val}' }}"
        )
        qs = urllib.parse.urlencode({"q": q, "fields": "files(id,name,webViewLink)", "pageSize": 1})
        data = self._req_json("GET", f"{DRIVE_BASE}/files?{qs}")
        files = data.get("files") or []
        if not files:
            return None
        f0 = files[0]
        fid = str(f0.get("id") or "")
        return {"file_id": fid, "url": str(f0.get("webViewLink") or f"https://drive.google.com/file/d/{fid}/view")}

    def upload_file(
        self,
        *,
        folder_id: str,
        filename: str,
        content: bytes,
        mime_type: str = "application/pdf",
        octo_key: str = "",
    ) -> dict[str, Any]:
        meta: dict[str, Any] = {"name": str(filename), "parents": [str(folder_id)]}
        if octo_key:
            meta["appProperties"] = {"octo_key": str(octo_key)[:120]}
        safe_mime = _check_header_safe(mime_type or "application/pdf", "mime_type")
        boundary = f"octo_{uuid.uuid4().hex}"
        body = (
            f"--{boundary}\r\nContent-Type: application/json; charset=UTF-8\r\n\r\n"
            f"{json.dumps(meta, ensure_ascii=False)}\r\n"
            f"--{boundary}\r\nContent-Type: {safe_mime}\r\n\r\n"
        ).encode("utf-8") + bytes(content) + f"\r\n--{boundary}--\r\n".encode("utf-8")
        hdrs = {
            "Authorization": f"Bearer {self.token_source.get_access_token()}",
            "Content-Type": f"multipart/related; boundary={boundary}",
        }
        url = f"{DRIVE_UPLOAD_BASE}/files?uploadType=multipart&fields=id,webViewLink"
        code, resp = self.http_fn("POST", url, hdrs, body)
        if code >= 400:
            raise GoogleAPIError(f"drive_upload_http_{code}:{resp.decode('utf-8', 'replace')[:200]}")
        out = json.loads(resp.decode("utf-8"))
        fid = str(out.get("id") or "")
        return {"file_id": fid, "url": str(out.get("webViewLink") or f"https://drive.google.com/file/d/{fid}/view")}


class CalendarConnector(_GoogleClientBase):
    """Minimal Google Calendar connector."""

    def list_events(
        self,
        *,
        calendar_id: str = "primary",
        time_min: str = "",
        time_max: str = "",
        max_results: int = 20,
    ) -> list[dict[str, Any]]:
        cid = urllib.parse.quote(str(calendar_id or "primary"), safe="")
        params: dict[str, Any] = {"singleEvents": "true", "orderBy": "startTime", "maxResults": max(1, min(int(max_results), 50))}
        if time_min:
            params["timeMin"] = time_min
        if time_max:
            params["timeMax"] = time_max
        data = self._req_json("GET", f"{CAL_BASE}/calendars/{cid}/events?{urllib.parse.urlencode(params)}")
        return list(data.get("items") or [])

    def create_event(
        self,
        *,
        title: str,
        start_iso: str,
        end_iso: str,
        description: str = "",
        calendar_id: str = "primary",
        attendees: list[str] | None = None,
    ) -> dict[str, Any]:
        cid = urllib.parse.quote(str(calendar_id or "primary"), safe="")
        atts = [str(a).strip() for a in (attendees or []) if str(a).strip()]
        payload: dict[str, Any] = {
            "summary": str(title).strip(),
            "description": str(description or ""),
            "start": {"dateTime": str(start_iso).strip()},
            "end": {"dateTime": str(end_iso).strip()},
        }
        send_updates = "none"
        if atts:
            payload["attendees"] = [{"email": a} for a in atts]
            send_updates = "all"
        out = self._req_json("POST", f"{CAL_BASE}/calendars/{cid}/events?sendUpdates={send_updates}", payload)
        return {"event_id": str(out.get("id") or ""), "url": str(out.get("htmlLink") or "")}


@dataclass
class GoogleConnectors:
    mail: GmailConnector
    drive: DriveConnector
    calendar: CalendarConnector


def build_google_connectors(cfg: dict[str, Any], *, http_fn: HttpFn = default_http) -> GoogleConnectors:
    gcfg = dict(cfg.get("google") or {})
    cfg_dir = pathlib.Path(os.environ.get("OCTO_CONFIG_DIR", "~/.config/octo")).expanduser()
    secrets_dir = cfg_dir / "secrets"
    client_sec = gcfg.get("client_secret_path") or (cfg_dir / "google-oauth-desktop.json")
    default_tok = gcfg.get("token_path") or (secrets_dir / "google_token.json")

    def _tok(key: str, fallback_name: str) -> OAuthTokenSource:
        explicit = gcfg.get(key)
        if explicit:
            path = pathlib.Path(str(explicit)).expanduser()
        else:
            cand = secrets_dir / fallback_name
            path = cand if cand.is_file() else pathlib.Path(str(default_tok)).expanduser()
        return OAuthTokenSource(path, client_secret_path=client_sec, http_fn=http_fn)

    return GoogleConnectors(
        mail=GmailConnector(_tok("gmail_token_path", "gmail_token.json"), http_fn=http_fn),
        drive=DriveConnector(_tok("drive_token_path", "drive_token.json"), http_fn=http_fn),
        calendar=CalendarConnector(_tok("calendar_token_path", "calendar_token.json"), http_fn=http_fn),
    )
