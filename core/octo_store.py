#!/usr/bin/env python3
"""octo_store.py: Local SQLite WAL Single Source of Truth + atomic transactions + auth hash helpers."""
from __future__ import annotations

import base64, hashlib, hmac, json, os, pathlib, re, secrets, sqlite3, urllib.request
from contextlib import contextmanager
from typing import Any, Iterator

FILTER_RE = re.compile(r"([A-Za-z_][A-Za-z0-9_.]*)(>=|<=|=|>|<)(.*)", re.S)
SAFE_DOC_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
DEFAULT_CONFIG_PATH = "~/.config/octo/config.json"
DEFAULT_DB_PATH = "~/.local/share/octo/octo.db"
PBKDF2_ITERS = 200_000


class StoreError(RuntimeError):
    """Raised on SQLite/config I/O failure so callers fail closed."""


def is_safe_doc_id(doc_id: str) -> bool:
    return bool(doc_id and SAFE_DOC_ID_RE.fullmatch(doc_id))


def parse_filter(expr: str) -> tuple[str, str, Any]:
    m = FILTER_RE.fullmatch(expr)
    if not m:
        raise ValueError(f"invalid filter: {expr[:60]}")
    field, op, raw = m.group(1), m.group(2), m.group(3)
    return field, op, ({"true": True, "false": False}.get(raw, raw) if op == "=" else raw)


def hash_password(password: str, *, salt: bytes | None = None) -> str:
    pw = str(password or "")
    if not pw:
        raise ValueError("password must not be empty")
    s = salt if salt is not None else secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac("sha256", pw.encode("utf-8"), s, PBKDF2_ITERS)
    return f"pbkdf2_sha256${PBKDF2_ITERS}${base64.b64encode(s).decode()}${base64.b64encode(dk).decode()}"


def verify_password(password: str, stored_hash: str) -> bool:
    try:
        alg, iters_s, salt_b64, dk_b64 = str(stored_hash or "").split("$", 3)
        iters = int(iters_s)
        if alg != "pbkdf2_sha256" or not (10_000 <= iters <= 2_000_000):
            return False
        got = hashlib.pbkdf2_hmac("sha256", str(password or "").encode("utf-8"), base64.b64decode(salt_b64), iters)
        return hmac.compare_digest(got, base64.b64decode(dk_b64))
    except Exception:
        return False


def load_config(config_path: str | None = None) -> dict[str, Any]:
    cfg_file = os.path.expanduser(config_path or os.environ.get("OCTO_CONFIG", DEFAULT_CONFIG_PATH))
    if not os.path.isfile(cfg_file):
        return {}
    try:
        data = json.loads(pathlib.Path(cfg_file).read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception as exc:
        raise StoreError(f"config read failed: {exc}") from exc


def resolve_db_path(cfg: dict[str, Any] | None = None, db_path: str | None = None) -> str:
    return os.path.expanduser(str(db_path or os.environ.get("OCTO_DB") or (cfg or {}).get("db_path") or DEFAULT_DB_PATH))


def _get_field(doc: dict[str, Any], path: str) -> Any:
    cur: Any = doc
    for part in path.split("."):
        if isinstance(cur, dict) and part in cur:
            cur = cur[part]
        else:
            return None
    return cur


def _matches_filter(doc: dict[str, Any], field: str, op: str, val: Any) -> bool:
    got = _get_field(doc, field)
    if op == "=":
        if isinstance(val, bool):
            return got is val
        return False if isinstance(got, bool) or got is None else str(got) == str(val)
    if got is None or isinstance(got, (bool, dict, list)):
        return False
    a, b = (got, float(val)) if isinstance(got, (int, float)) and _is_num(val) else (str(got), str(val))
    return (a > b) if op == ">" else (a >= b) if op == ">=" else (a < b) if op == "<" else (a <= b)


def _is_num(v: Any) -> bool:
    try:
        float(v)
        return True
    except (TypeError, ValueError):
        return False


def _sort_key(doc: dict[str, Any], field: str) -> tuple[int, Any]:
    val = _get_field(doc, field)
    if val is None:
        return (0, "")
    if isinstance(val, bool):
        return (1, int(val))
    return (2, float(val)) if isinstance(val, (int, float)) else (3, str(val))


def _dumps(obj: dict[str, Any]) -> str:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))


class OctoStore:
    """Local SQLite WAL document store with fail-closed errors and atomic transactions."""

    def __init__(self, config_path: str | None = None, *, db_path: str | None = None):
        cfg_file = os.path.expanduser(config_path or os.environ.get("OCTO_CONFIG", DEFAULT_CONFIG_PATH))
        if config_path is not None and not os.path.isfile(cfg_file) and db_path is None:
            raise StoreError(f"config not found: {cfg_file}")
        self.cfg = load_config(cfg_file) if os.path.isfile(cfg_file) else {}
        self.db_path = resolve_db_path(self.cfg, db_path=db_path)
        self.url = str((self.cfg.get("board") or {}).get("url") or self.cfg.get("url") or "")
        self.secret_dir = os.path.expanduser(str(self.cfg.get("secret_dir") or ""))
        self._ensure_db()

    def _ensure_db(self) -> None:
        try:
            parent = pathlib.Path(self.db_path).parent
            parent.mkdir(parents=True, exist_ok=True)
            try:
                os.chmod(parent, 0o700)
            except OSError:
                pass
            created = not os.path.exists(self.db_path)
            with self._conn() as conn:
                conn.execute("PRAGMA journal_mode=WAL")
                conn.execute("PRAGMA synchronous=NORMAL")
                conn.execute("CREATE TABLE IF NOT EXISTS docs (col TEXT NOT NULL, doc_id TEXT NOT NULL, data TEXT NOT NULL, updated_at TEXT NOT NULL DEFAULT '', PRIMARY KEY (col, doc_id))")
                conn.execute("CREATE INDEX IF NOT EXISTS idx_docs_col_upd ON docs(col, updated_at)")
            if created and os.path.isfile(self.db_path):
                try:
                    os.chmod(self.db_path, 0o600)
                except OSError:
                    pass
        except sqlite3.Error as exc:
            raise StoreError(f"sqlite init failed: {exc}") from exc

    @contextmanager
    def _conn(self) -> Iterator[sqlite3.Connection]:
        conn: sqlite3.Connection | None = None
        try:
            conn = sqlite3.connect(self.db_path, timeout=15.0, isolation_level=None)
            conn.execute("PRAGMA busy_timeout=10000")
            yield conn
        except sqlite3.Error as exc:
            raise StoreError(f"sqlite error: {exc}") from exc
        finally:
            if conn is not None:
                try:
                    conn.close()
                except sqlite3.Error:
                    pass

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        with self._conn() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                yield conn
                conn.execute("COMMIT")
            except Exception:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise

    def _split_path(self, path: str) -> tuple[str, str]:
        parts = [p for p in str(path).split("/") if p]
        if len(parts) != 2 or not is_safe_doc_id(parts[0]) or not is_safe_doc_id(parts[1]):
            raise ValueError(f"invalid doc path: {path}")
        return parts[0], parts[1]

    def _decode(self, doc_id: str, raw_json: str) -> dict[str, Any]:
        try:
            obj = json.loads(raw_json)
            return {"id": doc_id, **(obj if isinstance(obj, dict) else {})}
        except Exception as exc:
            raise StoreError(f"corrupt json in doc {doc_id}: {exc}") from exc

    def get_doc(self, path: str) -> dict[str, Any] | None:
        col, did = self._split_path(path)
        with self._conn() as conn:
            row = conn.execute("SELECT data FROM docs WHERE col=? AND doc_id=?", (col, did)).fetchone()
        return self._decode(did, row[0]) if row else None

    def list_col(self, col: str, *filters: str, limit: int | None = None, order_by: str | None = None, descending: bool = False) -> list[dict[str, Any]]:
        if not is_safe_doc_id(col):
            raise ValueError(f"invalid collection: {col}")
        parsed = [parse_filter(f) for f in filters]
        if order_by and not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.]*", order_by):
            raise ValueError(f"invalid order_by: {order_by}")
        with self._conn() as conn:
            rows = conn.execute("SELECT doc_id, data FROM docs WHERE col=?", (col,)).fetchall()
        docs = [self._decode(did, raw) for did, raw in rows]
        if parsed:
            docs = [d for d in docs if all(_matches_filter(d, f, op, v) for f, op, v in parsed)]
        eff_order = order_by or next((f for f, op, _ in parsed if op != "="), None)
        if eff_order:
            docs.sort(key=lambda d: _sort_key(d, eff_order), reverse=descending)
        return docs[: max(0, int(limit))] if limit is not None else docs

    def set_doc(self, path: str, data: dict[str, Any]) -> None:
        col, did = self._split_path(path)
        payload = {k: v for k, v in data.items() if k != "id"}
        upd = str(payload.get("updated_at") or payload.get("created_at") or payload.get("ts") or "")
        should_push: tuple[str, str] | None = None
        with self.transaction() as conn:
            existed = conn.execute("SELECT 1 FROM docs WHERE col=? AND doc_id=?", (col, did)).fetchone() is not None
            conn.execute("INSERT OR REPLACE INTO docs(col, doc_id, data, updated_at) VALUES (?, ?, ?, ?)", (col, did, _dumps(payload), upd))
            if not existed and col == "cards" and payload.get("status") == "open":
                should_push = (f"{' '.join(str(payload.get('source') or 'Octo').split())[:40]}: Neue Karte", " ".join(str(payload.get("title") or did).split())[:100])
        if should_push:
            self.notify(*should_push)

    def update_doc(self, path: str, data: dict[str, Any]) -> None:
        col, did = self._split_path(path)
        patch = {k: v for k, v in data.items() if k != "id"}
        if not patch:
            return
        with self.transaction() as conn:
            row = conn.execute("SELECT data FROM docs WHERE col=? AND doc_id=?", (col, did)).fetchone()
            cur = json.loads(row[0]) if row else {}
            cur = cur if isinstance(cur, dict) else {}
            cur.update(patch)
            upd = str(cur.get("updated_at") or cur.get("created_at") or cur.get("ts") or "")
            conn.execute("INSERT OR REPLACE INTO docs(col, doc_id, data, updated_at) VALUES (?, ?, ?, ?)", (col, did, _dumps(cur), upd))

    def delete_doc(self, path: str) -> None:
        col, did = self._split_path(path)
        with self.transaction() as conn:
            conn.execute("DELETE FROM docs WHERE col=? AND doc_id=?", (col, did))

    def approve_card_transaction(
        self, card_id: str, *, expected_action_version: str, queue_doc: dict[str, Any],
        now_iso: str, extra_card_fields: dict[str, Any] | None = None,
    ) -> tuple[bool, str]:
        """Atomically transition cards/<card_id> open -> executing and enqueue queue/card-<card_id>."""
        if not is_safe_doc_id(card_id):
            return False, "invalid_card_id"
        qid = str(queue_doc.get("idempotency_key") or f"card-{card_id}")
        if not is_safe_doc_id(qid):
            return False, "invalid_queue_id"
        with self.transaction() as conn:
            row = conn.execute("SELECT data FROM docs WHERE col='cards' AND doc_id=?", (card_id,)).fetchone()
            if not row:
                return False, "card_not_found"
            card = json.loads(row[0])
            if str(card.get("status") or "") != "open":
                return False, f"card_not_open:{card.get('status')}"
            if not expected_action_version or str(card.get("action_version") or "") != str(expected_action_version):
                return False, "action_version_mismatch"
            if conn.execute("SELECT 1 FROM docs WHERE col='queue' AND doc_id=?", (qid,)).fetchone():
                return False, "commit_conflict:queue_job_exists"
            card.update({"status": "executing", "updated_at": now_iso, **(extra_card_fields or {})})
            full_qdoc = {
                "idempotency_key": qid, "type": "action", "status": "queued", "lane": "fast",
                "priority": 0, "run_at": now_iso, "attempt": 0, "in_flight": False, "updated_at": now_iso,
                **{k: v for k, v in queue_doc.items() if k != "id"},
            }
            conn.execute("INSERT OR REPLACE INTO docs(col, doc_id, data, updated_at) VALUES ('cards', ?, ?, ?)", (card_id, _dumps(card), now_iso))
            conn.execute("INSERT INTO docs(col, doc_id, data, updated_at) VALUES ('queue', ?, ?, ?)", (qid, _dumps(full_qdoc), now_iso))
        return True, qid

    def _notify_secret(self) -> bytes:
        s = str((self.cfg.get("auth") or {}).get("session_secret") or "").strip()
        if s:
            return s.encode("utf-8")
        if self.secret_dir and os.path.isfile(p := os.path.join(self.secret_dir, "session_secret")):
            return pathlib.Path(p).read_text(encoding="utf-8").strip().encode("utf-8")
        return b""

    def notify(self, title: str, body: str) -> None:
        secret = self._notify_secret()
        if not self.url or not secret:
            return
        try:
            key = hmac.new(secret, b"notify", hashlib.sha256).hexdigest()
            req = urllib.request.Request(
                f"{self.url.rstrip('/')}/api/push/notify", method="POST",
                data=_dumps({"title": title[:100], "body": body[:240]}).encode("utf-8"),
                headers={"Content-Type": "application/json", "X-Octo-Key": key},
            )
            urllib.request.urlopen(req, timeout=5).read()
        except Exception:
            pass


SQLiteStore = OctoStore
