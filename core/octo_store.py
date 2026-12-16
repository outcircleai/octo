#!/usr/bin/env python3
"""octo_store.py: Thin Firestore REST adapter + transactional card approval + push notify.

Zero local operational state files. Uses structured queries (server-side filters),
atomic token caching for gcloud, and raises StoreError on transport/auth errors so
callers fail closed (NOT-AUS, mail dedup).
"""
from __future__ import annotations

import hashlib
import hmac
import http.client
import json
import os
import re
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

SAFE_ENV = (
    "HOME", "USER", "LOGNAME", "LANG", "LC_ALL", "TERM", "TMPDIR",
    "XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME", "XDG_RUNTIME_DIR",
    "CLOUDSDK_CONFIG", "GOOGLE_APPLICATION_CREDENTIALS", "SNAP_REAL_HOME",
    "HTTPS_PROXY", "HTTP_PROXY", "NO_PROXY",
)
FILTER_RE = re.compile(r"([A-Za-z_][A-Za-z0-9_.]*)(>=|<=|=|>|<)(.*)", re.S)
FILTER_OPS = {
    "=": "EQUAL",
    ">": "GREATER_THAN",
    ">=": "GREATER_THAN_OR_EQUAL",
    "<": "LESS_THAN",
    "<=": "LESS_THAN_OR_EQUAL",
}
SAFE_DOC_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")


class StoreError(RuntimeError):
    """Raised on Firestore HTTP/network/auth failure so callers fail closed."""


def is_safe_doc_id(doc_id: str) -> bool:
    return bool(doc_id and SAFE_DOC_ID_RE.fullmatch(doc_id))


def to_fv(v: Any) -> dict[str, Any]:
    if v is None:
        return {"nullValue": None}
    if isinstance(v, bool):
        return {"booleanValue": v}
    if isinstance(v, int):
        return {"integerValue": str(v)}
    if isinstance(v, float):
        return {"doubleValue": v}
    if isinstance(v, str):
        return {"stringValue": v}
    if isinstance(v, list):
        return {"arrayValue": {"values": [to_fv(x) for x in v]}}
    if isinstance(v, dict):
        return {"mapValue": {"fields": {str(k): to_fv(x) for k, x in v.items()}}}
    raise TypeError(f"unsupported Firestore type: {type(v).__name__}")


def from_fv(v: dict[str, Any]) -> Any:
    k, x = next(iter(v.items()))
    if k == "nullValue":
        return None
    if k == "integerValue":
        return int(x)
    if k == "doubleValue":
        return float(x)
    if k == "arrayValue":
        return [from_fv(i) for i in x.get("values", [])]
    if k == "mapValue":
        return {a: from_fv(b) for a, b in x.get("fields", {}).items()}
    return x


def doc_from_rest(d: dict[str, Any]) -> dict[str, Any]:
    return {"id": d["name"].rsplit("/", 1)[1], **{a: from_fv(b) for a, b in d.get("fields", {}).items()}}


def parse_filter(expr: str) -> tuple[str, str, Any]:
    m = FILTER_RE.fullmatch(expr)
    if not m:
        raise ValueError(f"invalid filter: {expr[:60]}")
    field, op, raw = m.group(1), m.group(2), m.group(3)
    val: Any = {"true": True, "false": False}.get(raw, raw) if op == "=" else raw
    return field, op, val


def _clean_env() -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k in SAFE_ENV or k.startswith("LC_")}
    env["PATH"] = "/usr/local/bin:/usr/bin:/bin:/snap/bin"
    return env


class FirestoreStore:
    """Thin REST Firestore client with fail-closed errors and transactional card approval."""

    def __init__(self, config_path: str | None = None):
        cfg_file = os.path.expanduser(config_path or os.environ.get("OCTO_CONFIG", "~/.config/octo/config.json"))
        with open(cfg_file, encoding="utf-8") as fh:
            self.cfg = json.load(fh)
        self.project = str(self.cfg["project"])
        self.url = str(self.cfg.get("url") or "")
        self.secret_dir = os.path.expanduser(str(self.cfg.get("secret_dir") or ""))
        self.database = str(self.cfg.get("database") or os.environ.get("FIRESTORE_DATABASE") or "(default)")
        self.db_root = f"projects/{self.project}/databases/{self.database}/documents"
        self.base = f"https://firestore.googleapis.com/v1/{self.db_root}"
        self.token_cache = os.path.expanduser("~/.cache/octo/gcloud-token.json")

    def _token(self, force_refresh: bool = False) -> str:
        now = time.time()
        if not force_refresh and os.path.isfile(self.token_cache):
            try:
                with open(self.token_cache, encoding="utf-8") as fh:
                    c = json.load(fh)
                if c.get("token") and float(c.get("exp") or 0) > now + 60:
                    return str(c["token"])
            except Exception:
                pass
        try:
            tok = subprocess.check_output(
                ["gcloud", "auth", "print-access-token"], text=True, env=_clean_env(), timeout=20
            ).strip()
        except Exception as exc:
            raise StoreError(f"gcloud token failed: {exc}") from exc
        try:
            os.makedirs(os.path.dirname(self.token_cache), exist_ok=True)
            tmp = f"{self.token_cache}.{os.getpid()}.{threading.get_ident()}.tmp"
            fd = os.open(tmp, os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600)
            try:
                os.write(fd, json.dumps({"token": tok, "exp": now + 2700}).encode("utf-8"))
            finally:
                os.close(fd)
            os.replace(tmp, self.token_cache)
        except OSError:
            pass
        return tok

    def _call(self, method: str, url: str, body: dict[str, Any] | None = None, *, _retried: bool = False) -> Any:
        data = None if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            url,
            method=method,
            data=data,
            headers={
                "Authorization": "Bearer " + self._token(force_refresh=_retried),
                "Content-Type": "application/json",
                "x-goog-user-project": self.project,
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                raw = resp.read()
                return json.loads(raw.decode("utf-8")) if raw else None
        except urllib.error.HTTPError as exc:
            if exc.code == 401 and not _retried:
                return self._call(method, url, body=body, _retried=True)
            msg = exc.read().decode("utf-8", "replace")[:300]
            raise StoreError(f"HTTP {exc.code}: {msg}") from exc
        except (urllib.error.URLError, TimeoutError, OSError, http.client.HTTPException, json.JSONDecodeError) as exc:
            raise StoreError(f"transport/parse error: {exc}") from exc

    def _validate_path(self, path: str) -> str:
        parts = [p for p in str(path).split("/") if p]
        if len(parts) != 2 or not is_safe_doc_id(parts[0]) or not is_safe_doc_id(parts[1]):
            raise ValueError(f"invalid doc path: {path}")
        return f"{parts[0]}/{parts[1]}"

    def get_doc(self, path: str) -> dict[str, Any] | None:
        clean = self._validate_path(path)
        try:
            raw = self._call("GET", f"{self.base}/{clean}")
            return doc_from_rest(raw) if isinstance(raw, dict) else None
        except StoreError as exc:
            if "HTTP 404:" in str(exc):
                return None
            raise

    def list_col(
        self,
        col: str,
        *filters: str,
        limit: int | None = None,
        order_by: str | None = None,
        descending: bool = False,
    ) -> list[dict[str, Any]]:
        if not is_safe_doc_id(col):
            raise ValueError(f"invalid collection: {col}")
        sq: dict[str, Any] = {"from": [{"collectionId": col}]}
        parsed = [parse_filter(f) for f in filters]
        if parsed:
            clauses = [
                {"fieldFilter": {"field": {"fieldPath": k}, "op": FILTER_OPS[op], "value": to_fv(v)}}
                for k, op, v in parsed
            ]
            sq["where"] = {"compositeFilter": {"op": "AND", "filters": clauses}} if len(clauses) > 1 else clauses[0]
            ineq_fields = [k for k, op, _ in parsed if op != "="]
            if ineq_fields and not order_by:
                sq["orderBy"] = [{"field": {"fieldPath": ineq_fields[0]}, "direction": "ASCENDING"}]
        if order_by:
            if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.]*", order_by):
                raise ValueError(f"invalid order_by: {order_by}")
            sq["orderBy"] = [{"field": {"fieldPath": order_by}, "direction": "DESCENDING" if descending else "ASCENDING"}]
        if limit is not None:
            sq["limit"] = int(limit)
        rows = self._call("POST", f"{self.base}:runQuery", {"structuredQuery": sq}) or []
        return [doc_from_rest(r["document"]) for r in rows if isinstance(r, dict) and "document" in r]

    def set_doc(self, path: str, data: dict[str, Any]) -> None:
        clean = self._validate_path(path)
        should_push = self._card_push_payload(clean, data)
        fields = {k: to_fv(v) for k, v in data.items() if k != "id"}
        self._call("PATCH", f"{self.base}/{clean}", {"fields": fields})
        if should_push:
            self.notify(*should_push)

    def update_doc(self, path: str, data: dict[str, Any]) -> None:
        clean = self._validate_path(path)
        keys = [k for k in data if k != "id"]
        if not keys:
            return
        fields = {k: to_fv(data[k]) for k in keys}
        mask = "&".join(f"updateMask.fieldPaths={urllib.parse.quote(f'`{k}`', safe='')}" for k in keys)
        self._call("PATCH", f"{self.base}/{clean}?{mask}", {"fields": fields})

    def delete_doc(self, path: str) -> None:
        clean = self._validate_path(path)
        try:
            self._call("DELETE", f"{self.base}/{clean}")
        except StoreError as exc:
            if "HTTP 404:" not in str(exc):
                raise

    def approve_card_transaction(
        self,
        card_id: str,
        *,
        expected_action_version: str,
        queue_doc: dict[str, Any],
        now_iso: str,
        extra_card_fields: dict[str, Any] | None = None,
    ) -> tuple[bool, str]:
        """Atomically transition cards/<card_id> open -> executing and enqueue queue/card-<card_id>."""
        if not is_safe_doc_id(card_id):
            return False, "invalid_card_id"
        tx_resp = self._call("POST", f"{self.base}:beginTransaction", {"options": {"readWrite": {}}})
        tx = str((tx_resp or {}).get("transaction") or "")
        if not tx:
            raise StoreError("beginTransaction returned empty token")
        card_name = f"{self.db_root}/cards/{card_id}"
        try:
            raw = self._call("GET", f"{self.base}/cards/{card_id}?transaction={urllib.request.quote(tx, safe='')}")
        except StoreError as exc:
            self._rollback_quiet(tx)
            return (False, "card_not_found") if "HTTP 404:" in str(exc) else (False, str(exc))
        card = doc_from_rest(raw)
        if str(card.get("status") or "") != "open":
            self._rollback_quiet(tx)
            return False, f"card_not_open:{card.get('status')}"
        if not expected_action_version or str(card.get("action_version") or "") != str(expected_action_version):
            self._rollback_quiet(tx)
            return False, "action_version_mismatch"
        card_patch = {"status": "executing", "updated_at": now_iso, **(extra_card_fields or {})}
        qid = str(queue_doc.get("idempotency_key") or f"card-{card_id}")
        if not is_safe_doc_id(qid):
            self._rollback_quiet(tx)
            return False, "invalid_queue_id"
        full_qdoc = {
            "idempotency_key": qid,
            "type": "action",
            "status": "queued",
            "lane": "fast",
            "priority": 0,
            "run_at": now_iso,
            "attempt": 0,
            "in_flight": False,
            "updated_at": now_iso,
            **{k: v for k, v in queue_doc.items() if k != "id"},
        }
        q_name = f"{self.db_root}/queue/{qid}"
        writes = [
            {
                "update": {"name": card_name, "fields": {k: to_fv(v) for k, v in card_patch.items()}},
                "updateMask": {"fieldPaths": list(card_patch.keys())},
                "currentDocument": {"exists": True},
            },
            {
                "update": {"name": q_name, "fields": {k: to_fv(v) for k, v in full_qdoc.items()}},
                "currentDocument": {"exists": False},
            },
        ]
        try:
            self._call("POST", f"{self.base}:commit", {"transaction": tx, "writes": writes})
            return True, qid
        except StoreError as exc:
            return False, f"commit_conflict:{exc}"

    def _rollback_quiet(self, tx: str) -> None:
        try:
            self._call("POST", f"{self.base}:rollback", {"transaction": tx})
        except StoreError:
            pass

    def _card_push_payload(self, clean_path: str, data: dict[str, Any]) -> tuple[str, str] | None:
        if not clean_path.startswith("cards/") or data.get("status") != "open":
            return None
        try:
            if self.get_doc(clean_path) is not None:
                return None
        except StoreError:
            return None
        title = " ".join(str(data.get("title") or clean_path.split("/")[1]).split())[:100]
        src = " ".join(str(data.get("source") or "Octo").split())[:40]
        return f"{src}: Neue Karte", title

    def notify(self, title: str, body: str) -> None:
        if not self.url or not self.secret_dir:
            return
        try:
            with open(os.path.join(self.secret_dir, "session_secret"), encoding="utf-8") as fh:
                secret = fh.read().strip().encode()
            key = hmac.new(secret, b"notify", hashlib.sha256).hexdigest()
            req = urllib.request.Request(
                f"{self.url.rstrip('/')}/api/push/notify",
                method="POST",
                data=json.dumps({"title": title[:100], "body": body[:240]}).encode("utf-8"),
                headers={"Content-Type": "application/json", "X-Octo-Key": key},
            )
            urllib.request.urlopen(req, timeout=10).read()
        except Exception:
            pass
