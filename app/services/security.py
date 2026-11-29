# Copyright (c) 2026 Peking University & Beijing Siliconheart Technology Co., Ltd.
# XEmail is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#          http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

"""Security-hardening primitives for public-mode deployment.

Everything here no-ops or stays permissive when XEMAIL_PUBLIC_MODE is off,
so the local desktop experience is unchanged. Flip the env var on a
publicly reachable server (as the systemd unit does on pkuseke.com) to
engage cookie-Secure, same-origin CORS, rate limiting, login lockout,
and the password-reset gating.

One flag, one module, so the review surface stays small.
"""

import hashlib
import json
import os
import threading
import time
from collections import deque
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Deque, Dict, Optional

from fastapi import HTTPException, Request, Response


# -------- public-mode flag --------

def _env_bool(key: str, default: bool = False) -> bool:
    raw = os.environ.get(key)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


PUBLIC_MODE: bool = _env_bool("XEMAIL_PUBLIC_MODE", False)


# -------- client-IP helper --------

def client_ip(request: Request) -> str:
    """Resolve the real client address. Uvicorn is started with
    `--proxy-headers --forwarded-allow-ips=172.19.0.0/16` on the public
    server, so `request.client.host` is already rewritten from the
    X-Forwarded-For header for traffic coming through the nginx container.
    For the desktop/local path there is no proxy, same field works."""
    try:
        return request.client.host if request.client else "unknown"
    except Exception:
        return "unknown"


def hashed_ip(request: Request) -> str:
    """Short, non-reversible IP tag for the audit log — enough to tell
    one attacker apart from another without storing raw addresses."""
    try:
        raw = client_ip(request).encode("utf-8")
    except Exception:
        raw = b"unknown"
    return hashlib.sha256(raw).hexdigest()[:12]


# -------- rate limiter (per IP, in-memory) --------

class RateLimiter:
    """Sliding-window rate limiter. Buckets are per key (IP by default)
    and expire lazily — a background sweep every ~60 s drops empty ones
    so memory stays bounded even under a scan storm.

    Single-process only. If we ever move to multiple uvicorn workers,
    swap this for Redis. Today the public server runs one worker and
    local desktop runs one worker, so an in-process dict is fine.
    """

    def __init__(self, max_hits: int, window_seconds: int, name: str):
        self.max_hits = int(max_hits)
        self.window = int(window_seconds)
        self.name = name
        self._buckets: Dict[str, Deque[float]] = {}
        self._lock = threading.Lock()
        self._last_sweep = time.time()

    def _sweep_locked(self) -> None:
        now = time.time()
        if now - self._last_sweep < 60:
            return
        self._last_sweep = now
        cutoff = now - self.window
        for key in list(self._buckets.keys()):
            dq = self._buckets[key]
            while dq and dq[0] < cutoff:
                dq.popleft()
            if not dq:
                del self._buckets[key]

    def check(self, key: str) -> None:
        """Record a hit for `key`. Raises HTTP 429 if the window is full;
        the Retry-After header tells the client when the oldest hit ages
        out of the window."""
        now = time.time()
        with self._lock:
            self._sweep_locked()
            dq = self._buckets.setdefault(key, deque())
            cutoff = now - self.window
            while dq and dq[0] < cutoff:
                dq.popleft()
            if len(dq) >= self.max_hits:
                retry_after = int(dq[0] + self.window - now) + 1
                raise HTTPException(
                    status_code=429,
                    detail=f"请求过于频繁，请 {max(1, retry_after)} 秒后再试。",
                    headers={"Retry-After": str(max(1, retry_after))},
                )
            dq.append(now)


# Pre-built limiters. Thresholds picked for a humane-but-strict public
# deployment: login 10/min (the odd fat-finger flurry is fine), register
# 3/hour (actual signup is rare; anything above that smells like scripted
# account creation), reset 5/hour (same reasoning).
LOGIN_LIMITER = RateLimiter(max_hits=10, window_seconds=60, name="login")
REGISTER_LIMITER = RateLimiter(max_hits=3, window_seconds=3600, name="register")
PASSWORD_RESET_LIMITER = RateLimiter(max_hits=5, window_seconds=3600, name="pwreset")


def rate_limit(request: Request, limiter: RateLimiter) -> None:
    """Enforce `limiter` against this request's client IP. No-op outside
    public mode so the desktop app isn't rate-limited against itself."""
    if not PUBLIC_MODE:
        return
    limiter.check(client_ip(request))


# -------- login failure lockout --------

LOCKOUT_MAX_FAILURES = 5
LOCKOUT_DURATION_SECONDS = 15 * 60  # 15 minutes


def seconds_locked_out(user_record: Optional[Dict[str, Any]]) -> Optional[int]:
    """Return the seconds remaining on this user's lockout, or None if
    the account isn't currently locked. Safe to call on any record shape;
    missing fields just mean 'no prior lockout'."""
    if not user_record:
        return None
    exp_raw = (user_record.get("locked_until") or "").strip()
    if not exp_raw:
        return None
    try:
        exp = datetime.fromisoformat(exp_raw)
    except ValueError:
        return None
    if exp.tzinfo is None:
        exp = exp.replace(tzinfo=timezone.utc)
    now = datetime.now(timezone.utc)
    if exp <= now:
        return None
    return int((exp - now).total_seconds())


def failure_fields_after_bad_login(user_record: Dict[str, Any]) -> Dict[str, Any]:
    """Compute the user-dict fields to persist after a bad password.
    Caller feeds them into update_user(). Returns the lockout timestamp
    too so the route can tell the user when to come back."""
    count = int(user_record.get("failed_login_count") or 0) + 1
    fields: Dict[str, Any] = {
        "failed_login_count": count,
        "last_failed_login_at": datetime.now(timezone.utc).isoformat(),
    }
    if count >= LOCKOUT_MAX_FAILURES:
        fields["locked_until"] = (
            datetime.now(timezone.utc)
            + timedelta(seconds=LOCKOUT_DURATION_SECONDS)
        ).isoformat()
    return fields


def clear_failures_fields() -> Dict[str, Any]:
    """Fields to apply after a successful login."""
    return {
        "failed_login_count": 0,
        "last_failed_login_at": None,
        "locked_until": None,
    }


# -------- audit log (append-only JSONL) --------
#
# One line per security-relevant event. Format intentionally boring so
# `jq`, `grep`, or a human eye all work. On by default even in local
# mode — the file itself doubles as a tamper-evidence trail should
# anyone grab the desktop machine.

_audit_lock = threading.Lock()
_audit_path_cache: Optional[Path] = None


def _audit_log_path() -> Path:
    global _audit_path_cache
    if _audit_path_cache is None:
        from app.storage import DATA_DIR  # local import avoids cycle at import time
        _audit_path_cache = Path(DATA_DIR) / "audit.log"
    return _audit_path_cache


def audit(
    event: str,
    *,
    request: Optional[Request] = None,
    username: Optional[str] = None,
    user_id: Optional[str] = None,
    ok: bool = True,
    **extra: Any,
) -> None:
    """Append one JSON line to data/audit.log. Best-effort: a full disk
    or permission error must never break the auth request itself."""
    entry: Dict[str, Any] = {
        "ts": datetime.now(timezone.utc).isoformat(),
        "event": event,
        "ok": bool(ok),
    }
    if request is not None:
        try:
            entry["ip"] = client_ip(request)
            entry["path"] = str(request.url.path)
            ua = request.headers.get("user-agent")
            if ua:
                entry["ua"] = ua[:200]
        except Exception:
            pass
    if username:
        entry["username"] = username
    if user_id:
        entry["user_id"] = user_id
    if extra:
        entry["extra"] = extra
    try:
        path = _audit_log_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        line = json.dumps(entry, ensure_ascii=False) + "\n"
        with _audit_lock:
            with open(path, "a", encoding="utf-8") as fp:
                fp.write(line)
            try:
                os.chmod(path, 0o600)
            except OSError:
                pass
    except Exception:
        # Auditing failures must never block the user — if the disk is
        # broken, the app continuing to serve is strictly more useful
        # than a hard refusal.
        pass


# -------- session cookie attribute helper --------

def session_cookie_kwargs() -> Dict[str, Any]:
    """Shared kwargs so both the auth routes and the sliding-TTL
    middleware set the cookie the same way. In public mode we add
    Secure + tighter SameSite so the browser never ships the cookie
    over plaintext or across a cross-site navigation."""
    kwargs: Dict[str, Any] = {
        "httponly": True,
        "samesite": "lax",
        "path": "/",
    }
    if PUBLIC_MODE:
        kwargs["secure"] = True
        kwargs["samesite"] = "strict"
    return kwargs


# -------- security response headers --------

_BASE_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "strict-origin-when-cross-origin",
    # Loose CSP: the web UI relies on thousands of lines of inline
    # <script>/onclick= / inline <style>, so 'unsafe-inline' is kept.
    # Tightening (nonces per response, moving inline handlers to delegated
    # listeners) is a dedicated follow-up pass. Everything else is
    # restrictive: no cross-origin scripts, no plugins, no being framed.
    "Content-Security-Policy": (
        "default-src 'self'; "
        "script-src 'self' 'unsafe-inline' 'unsafe-eval'; "
        "style-src 'self' 'unsafe-inline'; "
        "img-src 'self' data: blob: https:; "
        "font-src 'self' data:; "
        "connect-src 'self'; "
        "frame-src 'self' data: blob:; "
        "frame-ancestors 'none'; "
        "object-src 'none'; "
        "base-uri 'self'; "
        "form-action 'self'"
    ),
}

_HSTS_VALUE = "max-age=31536000; includeSubDomains"


def apply_security_headers(response: Response, request: Request) -> None:
    """Attach standard security headers. HSTS only goes out on HTTPS or
    in public mode — sending it over plain `http://127.0.0.1:...` would
    poison the desktop's localhost sessions after the first visit."""
    for k, v in _BASE_HEADERS.items():
        response.headers.setdefault(k, v)
    scheme = ""
    try:
        scheme = (request.url.scheme or "").lower()
    except Exception:
        pass
    if PUBLIC_MODE or scheme == "https":
        response.headers.setdefault("Strict-Transport-Security", _HSTS_VALUE)
