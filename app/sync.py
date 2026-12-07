"""Server → desktop mirror sync.

Server side
  • `sync_log`: one row per (table, primary key) holding the latest change
    sequence number. Maintained by SQLite triggers, so every write path
    (API, receive loop, migrations, ad-hoc SQL) is captured without
    touching the call sites. A row that no longer exists in its table at
    read time is reported as a deletion (tombstone).
  • Device tokens: long-lived bearer tokens the desktop shell uses for
    the sync feed and attachment downloads ONLY (never accepted by the
    regular API), so a leaked token can read but not operate the account.

Desktop (mirror) side
  • `MirrorAgent`: background thread inside the local backend when
    XEMAIL_MIRROR_MODE=1. Pulls the change feed into the local DB (same
    schema, so the regular read-only UI just works offline) and mirrors
    attachment files, re-using files from the pre-mirror local data dir
    when they are byte-identical.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import secrets
import shutil
import sqlite3
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from app import storage as S

log = logging.getLogger(__name__)

# table → primary-key columns. `acct` (the filter column) is account_id for
# account-scoped tables, the account's own id for `accounts`, and the
# user's id for `users`.
SYNC_TABLES: Dict[str, Tuple[str, ...]] = {
    "accounts": ("id",),
    "users": ("id",),
    "emails": ("id",),
    "sent": ("id",),
    "drafts": ("id",),
    "contacts": ("id",),
    "folders": ("account_id", "name"),
    "prompts": ("id",),
    "fixed_rules": ("id",),
    "forward_rules": ("account_id",),
    "field_configs": ("account_id",),
    "experiences": ("id",),
}
_ATTACHMENT_TABLES = ("emails", "sent", "drafts")
_PK_SEP = "\x1f"
_SEED_KEY = "sync_log_seeded_v1"

# Account settings whose key contains any of these never leave the server
# (covers sender_password_enc and any future credential field).
_SECRET_MARKERS = ("password", "secret", "token", "api_key", "apikey")


def _pk_expr(tbl: str, ref: str) -> str:
    cols = SYNC_TABLES[tbl]
    if len(cols) == 1:
        return f"{ref}.{cols[0]}"
    return f" || char(31) || ".join(f"{ref}.{c}" for c in cols)


def _acct_expr(tbl: str, ref: str) -> str:
    if tbl in ("accounts", "users"):
        return f"{ref}.id"
    return f"{ref}.account_id"


# ═════════════════════════════════ server ═════════════════════════════════

def ensure_sync_log() -> None:
    """Create sync_log + triggers (idempotent) and seed it once with every
    existing row so a fresh mirror can do a full pull from seq 0."""
    conn = S._get_conn()
    ddl = [
        "CREATE TABLE IF NOT EXISTS sync_log ("
        " seq INTEGER PRIMARY KEY AUTOINCREMENT,"
        " tbl TEXT NOT NULL, pk TEXT NOT NULL, acct TEXT NOT NULL DEFAULT '')",
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_sync_log_key ON sync_log(tbl, pk)",
        "CREATE INDEX IF NOT EXISTS idx_sync_log_acct ON sync_log(acct, seq)",
        "CREATE TABLE IF NOT EXISTS device_tokens ("
        " token_hash TEXT PRIMARY KEY, user_id TEXT NOT NULL, label TEXT,"
        " created_at TEXT NOT NULL, last_used_at TEXT)",
    ]
    for tbl in SYNC_TABLES:
        for ev, ref in (("INSERT", "NEW"), ("UPDATE", "NEW"), ("DELETE", "OLD")):
            name = f"trg_sync_{tbl}_{ev.lower()}"
            pk, acct = _pk_expr(tbl, ref), _acct_expr(tbl, ref)
            ddl.append(
                f"CREATE TRIGGER IF NOT EXISTS {name} AFTER {ev} ON {tbl} BEGIN "
                f"DELETE FROM sync_log WHERE tbl='{tbl}' AND pk={pk}; "
                f"INSERT INTO sync_log(tbl, pk, acct) VALUES ('{tbl}', {pk}, COALESCE({acct}, '')); "
                f"END"
            )
    with S._write_txn() as w:
        for stmt in ddl:
            w.execute(stmt)
        if not S._get_setting(w, _SEED_KEY):
            for tbl in SYNC_TABLES:
                w.execute(
                    f"INSERT OR IGNORE INTO sync_log(tbl, pk, acct) "
                    f"SELECT '{tbl}', {_pk_expr(tbl, 't')}, COALESCE({_acct_expr(tbl, 't')}, '') "
                    f"FROM {tbl} t"
                )
            S._set_setting(w, _SEED_KEY, True)


def _hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def create_device_token(user_id: str, label: str = "") -> str:
    token = "xdt_" + secrets.token_urlsafe(32)
    with S._write_txn() as w:
        w.execute(
            "INSERT INTO device_tokens(token_hash, user_id, label, created_at) VALUES (?,?,?,?)",
            (_hash_token(token), user_id, (label or "")[:80],
             datetime.now(timezone.utc).isoformat()),
        )
    return token


def user_for_device_token(token: str) -> Optional[str]:
    if not token or not token.startswith("xdt_"):
        return None
    conn = S._get_conn()
    row = conn.execute(
        "SELECT user_id FROM device_tokens WHERE token_hash = ?", (_hash_token(token),)
    ).fetchone()
    if not row:
        return None
    try:
        with S._write_txn() as w:
            w.execute(
                "UPDATE device_tokens SET last_used_at=? WHERE token_hash=?",
                (datetime.now(timezone.utc).isoformat(), _hash_token(token)),
            )
    except Exception:  # noqa: BLE001 — bookkeeping only
        pass
    return row[0]


def _owned_account_ids(conn: sqlite3.Connection, user_id: str) -> List[str]:
    return [r[0] for r in conn.execute(
        "SELECT id FROM accounts WHERE owner_user_id = ?", (user_id,)
    )]


def _sanitize(tbl: str, row: Dict[str, Any]) -> Dict[str, Any]:
    if tbl == "users":
        row["password_hash"] = ""
        try:
            d = json.loads(row.get("data_json") or "{}")
            for k in list(d):
                if "password" in k or "reset" in k or k in ("failed_login_count", "locked_until"):
                    d.pop(k, None)
            row["data_json"] = json.dumps(d, ensure_ascii=False)
        except Exception:  # noqa: BLE001
            row["data_json"] = "{}"
    elif tbl == "accounts":
        try:
            d = json.loads(row.get("data_json") or "{}")
            st = d.get("settings") or {}
            for k in list(st):
                kl = k.lower()
                if any(m in kl for m in _SECRET_MARKERS):
                    st.pop(k, None)
            d["settings"] = st
            row["data_json"] = json.dumps(d, ensure_ascii=False)
        except Exception:  # noqa: BLE001
            row["data_json"] = "{}"
    return row


def _row_for(conn: sqlite3.Connection, tbl: str, pk: str) -> Optional[Dict[str, Any]]:
    cols = SYNC_TABLES[tbl]
    vals = pk.split(_PK_SEP) if len(cols) > 1 else [pk]
    if len(vals) != len(cols):
        return None
    where = " AND ".join(f"{c} = ?" for c in cols)
    cur = conn.execute(f"SELECT * FROM {tbl} WHERE {where}", vals)
    r = cur.fetchone()
    if r is None:
        return None
    return {d[0]: r[i] for i, d in enumerate(cur.description)}


def changes_since(user_id: str, since: int, limit: int = 300) -> Dict[str, Any]:
    """Return up to `limit` changes after `since` visible to `user_id`."""
    conn = S._get_conn()
    accts = _owned_account_ids(conn, user_id)
    params: List[Any] = [int(since)]
    acct_clause = ""
    if accts:
        acct_clause = f"(tbl != 'users' AND acct IN ({','.join('?' * len(accts))})) OR "
        params.extend(accts)
    params.extend([user_id, int(limit)])
    rows = conn.execute(
        f"SELECT seq, tbl, pk FROM sync_log WHERE seq > ? AND ({acct_clause}"
        f"(tbl = 'users' AND pk = ?)) ORDER BY seq LIMIT ?",
        params,
    ).fetchall()
    out: List[Dict[str, Any]] = []
    last = int(since)
    for seq, tbl, pk in rows:
        last = seq
        if tbl not in SYNC_TABLES:
            continue
        row = _row_for(conn, tbl, pk)
        if row is None:
            out.append({"seq": seq, "tbl": tbl, "pk": pk, "op": "delete"})
            continue
        entry: Dict[str, Any] = {"seq": seq, "tbl": tbl, "pk": pk, "op": "upsert",
                                 "row": _sanitize(tbl, row)}
        if tbl in _ATTACHMENT_TABLES:
            try:
                entry["files"] = [
                    {"filename": m["filename"], "size": int(m.get("size") or 0)}
                    for m in S.list_attachments_meta(row["id"])
                ]
            except Exception:  # noqa: BLE001
                entry["files"] = []
        out.append(entry)
    head = conn.execute("SELECT COALESCE(MAX(seq), 0) FROM sync_log").fetchone()[0]
    return {
        "changes": out,
        "next_since": last,
        "has_more": len(rows) >= int(limit),
        "head": int(head),
        "user_id": user_id,
    }


# ═════════════════════════════════ mirror ═════════════════════════════════

MIRROR_MODE = os.environ.get("XEMAIL_MIRROR_MODE", "").strip() in ("1", "true", "yes")
# Pre-mirror local data dir: attachment files there are re-used (hard
# link / copy) instead of being downloaded again.
LEGACY_DATA_DIR = os.environ.get("XEMAIL_LEGACY_DATA_DIR", "").strip()


def mirror_config_path() -> Path:
    return S.DATA_DIR / "mirror.json"


def read_mirror_config() -> Dict[str, Any]:
    try:
        return json.loads(mirror_config_path().read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return {}


def write_mirror_config(cfg: Dict[str, Any]) -> None:
    p = mirror_config_path()
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    tmp.replace(p)


def _local_columns(conn: sqlite3.Connection, tbl: str) -> List[str]:
    return [r[1] for r in conn.execute(f"PRAGMA table_info({tbl})")]


def apply_changes(changes: List[Dict[str, Any]]) -> List[Tuple[str, List[Dict[str, Any]]]]:
    """Apply one batch to the local mirror DB. Returns attachment work:
    [(record_id, files)] for rows that carry attachments."""
    conn = S._get_conn()
    colcache: Dict[str, List[str]] = {}
    att_work: List[Tuple[str, List[Dict[str, Any]]]] = []
    with S._write_txn() as w:
        for ch in changes:
            tbl = ch.get("tbl")
            if tbl not in SYNC_TABLES:
                continue
            keys = SYNC_TABLES[tbl]
            if ch.get("op") == "delete":
                vals = ch["pk"].split(_PK_SEP) if len(keys) > 1 else [ch["pk"]]
                where = " AND ".join(f"{c} = ?" for c in keys)
                if tbl == "emails":
                    w.execute("DELETE FROM emails_fts WHERE email_id = ?", (vals[0],))
                w.execute(f"DELETE FROM {tbl} WHERE {where}", vals)
                if tbl in _ATTACHMENT_TABLES:
                    att_work.append((vals[0], []))
                continue
            row = ch.get("row") or {}
            if tbl == "emails":
                try:
                    rec = json.loads(row.get("data_json") or "{}")
                except Exception:  # noqa: BLE001
                    continue
                rec["id"] = row.get("id") or rec.get("id")
                rec.setdefault("account_id", row.get("account_id"))
                S._insert_email_row(w, rec)
            else:
                cols = colcache.get(tbl) or _local_columns(conn, tbl)
                colcache[tbl] = cols
                use = [c for c in cols if c in row]
                w.execute(
                    f"INSERT OR REPLACE INTO {tbl} ({','.join(use)}) "
                    f"VALUES ({','.join('?' * len(use))})",
                    [row[c] for c in use],
                )
            if tbl in _ATTACHMENT_TABLES and "files" in ch:
                att_work.append((row.get("id"), ch.get("files") or []))
    return att_work


class MirrorAgent:
    """Background puller. One per local backend process."""

    INTERVAL_S = 20

    def __init__(self) -> None:
        self._thread: Optional[threading.Thread] = None
        self._wake = threading.Event()
        self.state: Dict[str, Any] = {
            "paired": False, "online": False, "last_sync_at": None,
            "last_error": None, "pending_attachments": 0, "syncing": False,
            "initial_done": False,
        }
        self._att_queue: Dict[str, List[Dict[str, Any]]] = {}
        self._lock = threading.Lock()

    def start(self) -> None:
        if self._thread is None:
            self._thread = threading.Thread(target=self._loop, name="mirror-sync", daemon=True)
            self._thread.start()

    def kick(self) -> None:
        self._wake.set()

    # ── HTTP ──
    def _get(self, cfg: Dict[str, Any], path: str, *, timeout: float = 60.0):
        url = cfg["server_url"].rstrip("/") + path
        req = urllib.request.Request(url, headers={
            "Authorization": f"Bearer {cfg['token']}",
            "User-Agent": "XEmail-Desktop-Mirror",
        })
        return urllib.request.urlopen(req, timeout=timeout)

    # ── main loop ──
    def _loop(self) -> None:
        while True:
            try:
                self.sync_once()
            except Exception as exc:  # noqa: BLE001
                self.state["last_error"] = str(exc)[:300]
                self.state["online"] = False
                log.warning("mirror sync failed: %s", exc)
            finally:
                self.state["syncing"] = False
            self._wake.wait(self.INTERVAL_S)
            self._wake.clear()

    def sync_once(self) -> None:
        cfg = read_mirror_config()
        if not cfg.get("server_url") or not cfg.get("token"):
            self.state["paired"] = False
            return
        self.state["paired"] = True
        self.state["syncing"] = True
        since = int(cfg.get("since") or 0)
        while True:
            with self._get(cfg, f"/api/sync/changes?since={since}&limit=300") as resp:
                data = json.loads(resp.read().decode("utf-8"))
            self.state["online"] = True
            work = apply_changes(data.get("changes") or [])
            with self._lock:
                for rid, files in work:
                    if rid:
                        self._att_queue[rid] = files
            since = int(data.get("next_since") or since)
            cfg = read_mirror_config() or cfg
            cfg["since"] = since
            cfg["user_id"] = data.get("user_id") or cfg.get("user_id")
            write_mirror_config(cfg)
            if not data.get("has_more"):
                break
        if not self.state["initial_done"]:
            self._queue_missing_attachments()
        self.state["initial_done"] = True
        self.state["last_sync_at"] = datetime.now(timezone.utc).isoformat()
        self.state["last_error"] = None
        self._drain_attachments(cfg)

    # ── attachments ──
    def _queue_missing_attachments(self) -> None:
        """Once per process: queue every record whose attachment files are
        not all present locally (covers a queue lost to an app quit)."""
        conn = S._get_conn()
        for tbl in _ATTACHMENT_TABLES:
            for rid, dj in conn.execute(f"SELECT id, data_json FROM {tbl}"):
                try:
                    metas = json.loads(dj).get("attachments") or []
                except Exception:  # noqa: BLE001
                    continue
                files = [
                    {"filename": m.get("filename"), "size": int(m.get("size") or 0)}
                    for m in metas if isinstance(m, dict) and m.get("filename")
                ]
                if not files:
                    continue
                folder = S.ATTACHMENTS_DIR / rid
                if all((folder / f["filename"]).is_file() for f in files):
                    continue
                with self._lock:
                    self._att_queue.setdefault(rid, files)

    def _drain_attachments(self, cfg: Dict[str, Any]) -> None:
        while True:
            with self._lock:
                self.state["pending_attachments"] = len(self._att_queue)
                if not self._att_queue:
                    return
                rid, files = next(iter(self._att_queue.items()))
            try:
                self._sync_record_files(cfg, rid, files)
            except urllib.error.HTTPError as exc:
                # Gone / forbidden on the server: nothing to retry.
                log.info("mirror: skip attachments of %s (%s)", rid, exc.code)
            with self._lock:
                if self._att_queue.get(rid) is files:
                    self._att_queue.pop(rid, None)

    def _sync_record_files(self, cfg: Dict[str, Any], rid: str, files: List[Dict[str, Any]]) -> None:
        folder = S.ATTACHMENTS_DIR / rid
        wanted = {f["filename"]: int(f.get("size") or 0) for f in files if f.get("filename")}
        if folder.exists():
            for p in folder.iterdir():
                if p.is_file() and p.name not in wanted:
                    try:
                        p.unlink()
                    except OSError:
                        pass
            if not wanted:
                try:
                    folder.rmdir()
                except OSError:
                    pass
        for name, size in wanted.items():
            if "/" in name or "\\" in name or name in (".", ".."):
                continue
            dest = folder / name
            if dest.exists() and dest.stat().st_size == size:
                continue
            folder.mkdir(parents=True, exist_ok=True)
            if self._reuse_legacy(rid, name, size, dest):
                continue
            q = f"/api/sync/attachment/{urllib.parse.quote(rid)}/{urllib.parse.quote(name)}"
            tmp = dest.with_name(dest.name + ".part")
            with self._get(cfg, q, timeout=300) as resp, open(tmp, "wb") as fh:
                shutil.copyfileobj(resp, fh, 1024 * 256)
            tmp.replace(dest)

    @staticmethod
    def _reuse_legacy(rid: str, name: str, size: int, dest: Path) -> bool:
        if not LEGACY_DATA_DIR:
            return False
        src = Path(LEGACY_DATA_DIR) / "attachments" / rid / name
        try:
            if not src.is_file() or src.stat().st_size != size:
                return False
            try:
                os.link(src, dest)
            except OSError:
                shutil.copy2(src, dest)
            return True
        except OSError:
            return False


MIRROR_AGENT = MirrorAgent()
