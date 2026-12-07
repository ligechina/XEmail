"""Desktop shell side of "remote-first + local mirror" mode.

When a server URL is configured the desktop app:
  • shows the SERVER's web UI while the server is reachable, so every
    action is a server action (no local divergence, no conflicts);
  • runs the local backend as a read-only mirror (XEMAIL_MIRROR_MODE=1)
    that keeps a full copy of the account (mail, states, rules, contacts,
    attachments) for offline reading and searching;
  • switches to the local mirror UI when the server is unreachable and
    back to the server automatically once it is reachable again.

Server URL resolution (first non-empty wins):
  env XEMAIL_SERVER_URL → launcher_config.json "server_url" →
  desktop/default_server_url.txt (written by the packaging script).
An explicit empty "server_url" in launcher_config.json forces the old
standalone local mode.
"""
from __future__ import annotations

import json
import os
import secrets
import shutil
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional
from urllib.request import ProxyHandler, build_opener

_DIRECT_HTTP = build_opener(ProxyHandler({}))  # loopback: never via proxy
_DEFAULT_URL_FILE = Path(__file__).resolve().with_name("default_server_url.txt")

PROBE_INTERVAL_S = 15
PROBE_TIMEOUT_S = 5


def resolve_server_url(launcher_cfg: Dict[str, Any]) -> str:
    env = os.environ.get("XEMAIL_SERVER_URL")
    if env is not None and env.strip():
        return env.strip().rstrip("/")
    if "server_url" in launcher_cfg:
        return str(launcher_cfg.get("server_url") or "").strip().rstrip("/")
    try:
        return _DEFAULT_URL_FILE.read_text(encoding="utf-8").strip().rstrip("/")
    except OSError:
        return ""


def probe_server(server_url: str, timeout: float = PROBE_TIMEOUT_S) -> bool:
    try:
        req = urllib.request.Request(
            server_url + "/health", headers={"User-Agent": "XEmail-Desktop"}
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status == 200
    except Exception:  # noqa: BLE001
        return False


def _open_with_system(path: Path) -> None:
    if sys.platform == "darwin":
        subprocess.Popen(["open", str(path)])
    elif sys.platform.startswith("win"):
        os.startfile(str(path))  # type: ignore[attr-defined]
    else:
        subprocess.Popen(["xdg-open", str(path)])


def _reveal(path: Path) -> None:
    if sys.platform == "darwin":
        subprocess.Popen(["open", "-R", str(path)] if path.is_file() else ["open", str(path)])
    elif sys.platform.startswith("win"):
        subprocess.Popen(["explorer", "/select,", str(path)] if path.is_file() else ["explorer", str(path)])
    else:
        subprocess.Popen(["xdg-open", str(path if path.is_dir() else path.parent)])


def _safe_name(name: str) -> str:
    return "".join(c for c in (name or "attachment") if c not in '\\/:*?"<>|') or "attachment"


class MirrorShell:
    def __init__(self, *, server_url: str, legacy_data_dir: Path, local_base_url: str) -> None:
        self.server_url = server_url
        self.legacy_data_dir = legacy_data_dir
        self.mirror_dir = legacy_data_dir / "mirror"
        self.local_base_url = local_base_url
        self.secret = secrets.token_urlsafe(24)
        self.window = None
        self.online = False
        self._stop = threading.Event()

    # ── backend env / urls ──
    def backend_env(self, base_env: Dict[str, str]) -> Dict[str, str]:
        self.mirror_dir.mkdir(parents=True, exist_ok=True)
        env = dict(base_env)
        env["XEMAIL_DATA_DIR"] = str(self.mirror_dir)
        env["XEMAIL_MIRROR_MODE"] = "1"
        env["XEMAIL_LEGACY_DATA_DIR"] = str(self.legacy_data_dir)
        env["XEMAIL_SHELL_SECRET"] = self.secret
        return env

    def remote_url(self) -> str:
        return self.server_url + "/"

    def local_url(self) -> str:
        return f"{self.local_base_url}/mirror/enter?k={urllib.parse.quote(self.secret)}"

    def initial_url(self) -> str:
        self.online = probe_server(self.server_url)
        return self.remote_url() if self.online else self.local_url()

    def current_mode(self) -> str:
        try:
            url = self.window.get_current_url() or ""
        except Exception:  # noqa: BLE001
            url = ""
        return "remote" if url.startswith(self.server_url) else "local"

    # ── mirror config ──
    def _cfg_path(self) -> Path:
        return self.mirror_dir / "mirror.json"

    def read_cfg(self) -> Dict[str, Any]:
        try:
            return json.loads(self._cfg_path().read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            return {}

    def _write_cfg(self, cfg: Dict[str, Any]) -> None:
        p = self._cfg_path()
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        tmp.replace(p)

    def pair(self, token: str, user_id: str, username: str) -> bool:
        if not token or not user_id:
            return False
        cfg = self.read_cfg()
        same = cfg.get("user_id") == user_id and cfg.get("server_url") == self.server_url
        cfg.update({
            "server_url": self.server_url, "token": token,
            "user_id": user_id, "username": username,
            "since": cfg.get("since", 0) if same else 0,
        })
        self._write_cfg(cfg)
        self.kick_sync()
        return True

    def kick_sync(self) -> None:
        try:
            req = urllib.request.Request(
                f"{self.local_base_url}/api/mirror/sync-now", data=b"", method="POST"
            )
            _DIRECT_HTTP.open(req, timeout=2).close()
        except Exception:  # noqa: BLE001
            pass

    def local_status(self) -> Dict[str, Any]:
        try:
            with _DIRECT_HTTP.open(f"{self.local_base_url}/api/mirror/status", timeout=2) as r:
                return json.loads(r.read().decode("utf-8"))
        except Exception:  # noqa: BLE001
            return {}

    # ── attachments (local files; fetched from the server on demand) ──
    def attachment_path(self, record_id: str, filename: str) -> Optional[Path]:
        if not record_id or not filename or "/" in record_id or "\\" in record_id \
                or "/" in filename or "\\" in filename or filename in (".", ".."):
            return None
        p = self.mirror_dir / "attachments" / record_id / filename
        if p.is_file():
            return p
        cfg = self.read_cfg()
        if not cfg.get("token"):
            return None
        q = f"/api/sync/attachment/{urllib.parse.quote(record_id)}/{urllib.parse.quote(filename)}"
        req = urllib.request.Request(self.server_url + q, headers={
            "Authorization": f"Bearer {cfg['token']}", "User-Agent": "XEmail-Desktop",
        })
        try:
            p.parent.mkdir(parents=True, exist_ok=True)
            tmp = p.with_name(p.name + ".part")
            with urllib.request.urlopen(req, timeout=120) as resp, open(tmp, "wb") as fh:
                shutil.copyfileobj(resp, fh, 1024 * 256)
            tmp.replace(p)
            return p
        except Exception:  # noqa: BLE001
            return None

    def open_attachment(self, record_id: str, filename: str) -> Dict[str, Any]:
        p = self.attachment_path(record_id, filename)
        if p is None:
            return {"ok": False, "error": "附件尚未同步到本机，且当前无法从服务器获取。"}
        _open_with_system(p)
        return {"ok": True}

    def save_attachment_as(self, record_id: str, filename: str, dest: str) -> Dict[str, Any]:
        p = self.attachment_path(record_id, filename)
        if p is None:
            return {"ok": False, "error": "附件尚未同步到本机，且当前无法从服务器获取。"}
        try:
            shutil.copyfile(p, dest)
        except OSError as exc:
            return {"ok": False, "error": str(exc)}
        return {"ok": True, "saved": dest}

    def save_attachments_batch(self, items: List[Dict[str, str]], folder: str) -> Dict[str, Any]:
        saved: List[str] = []
        errors: List[Dict[str, str]] = []
        out_dir = Path(folder).expanduser()
        for it in items or []:
            name = it.get("filename") or ""
            p = self.attachment_path(it.get("record_id") or "", name)
            if p is None:
                errors.append({"filename": name, "error": "无法获取附件"})
                continue
            target = out_dir / _safe_name(name)
            stem, suf, n = target.stem, target.suffix, 1
            while target.exists():
                target = out_dir / f"{stem} ({n}){suf}"
                n += 1
            try:
                shutil.copyfile(p, target)
                saved.append(str(target))
            except OSError as exc:
                errors.append({"filename": name, "error": str(exc)})
        return {"folder": str(out_dir), "saved": saved, "count": len(saved), "errors": errors}

    # ── online/offline switching ──
    def switch_to(self, target: str) -> bool:
        if self.window is None:
            return False
        url = self.remote_url() if target == "remote" else self.local_url()
        try:
            self.window.load_url(url)
            return True
        except Exception:  # noqa: BLE001
            return False

    def _banner_js(self, kind: str) -> str:
        if kind == "offline-local":
            st = self.local_status()
            ts = (st.get("last_sync_at") or "")[:16].replace("T", " ")
            text = f"离线只读模式 · 本地数据同步于 {ts or '未知'}（UTC）· 可阅读和搜索，其他操作需联网"
            btn = ("尝试连接服务器", "remote")
            color = "#92400e", "#fef3c7"
        else:  # remote page but server unreachable
            text = "无法连接服务器"
            btn = ("切换到离线只读模式", "local")
            color = "#991b1b", "#fee2e2"
        payload = json.dumps({"text": text, "label": btn[0], "target": btn[1],
                              "fg": color[0], "bg": color[1]}, ensure_ascii=False)
        return f"""(function(c){{
  var b=document.getElementById('xemail-shell-banner');
  if(!b){{b=document.createElement('div');b.id='xemail-shell-banner';document.body.appendChild(b);}}
  b.style.cssText='position:fixed;left:50%;transform:translateX(-50%);bottom:12px;z-index:2147483647;'+
    'padding:8px 14px;border-radius:8px;font:13px -apple-system,BlinkMacSystemFont,sans-serif;'+
    'box-shadow:0 4px 16px rgba(0,0,0,.18);display:flex;gap:12px;align-items:center;color:'+c.fg+';background:'+c.bg;
  b.textContent='';var s=document.createElement('span');s.textContent=c.text;b.appendChild(s);
  var a=document.createElement('button');a.textContent=c.label;
  a.style.cssText='border:1px solid currentColor;background:transparent;color:inherit;border-radius:6px;padding:3px 10px;cursor:pointer;font:inherit';
  a.onclick=function(){{if(window.pywebview&&window.pywebview.api)window.pywebview.api.shell_switch(c.target);}};
  b.appendChild(a);
}})({payload});"""

    def _clear_banner_js(self) -> str:
        return "(function(){var b=document.getElementById('xemail-shell-banner');if(b)b.remove();})();"

    def _eval(self, js: str) -> None:
        try:
            self.window.evaluate_js(js)
        except Exception:  # noqa: BLE001
            pass

    def on_loaded(self) -> None:
        if self.current_mode() == "local":
            self._eval(self._banner_js("offline-local"))

    def start_monitor(self) -> None:
        threading.Thread(target=self._monitor, name="shell-monitor", daemon=True).start()

    def _monitor(self) -> None:
        while not self._stop.wait(PROBE_INTERVAL_S):
            online = probe_server(self.server_url)
            changed = online != self.online
            self.online = online
            mode = self.current_mode()
            if mode == "local" and online:
                # Read-only page: nothing to lose, go back online.
                self.switch_to("remote")
            elif mode == "remote" and not online:
                self._eval(self._banner_js("remote-offline"))
            elif mode == "remote" and online and changed:
                self._eval(self._clear_banner_js())
            elif mode == "local":
                self._eval(self._banner_js("offline-local"))

    def stop(self) -> None:
        self._stop.set()


def install_js_api_methods(js_api_cls: type, get_shell: Callable[[], Optional[MirrorShell]]) -> None:
    """Attach mirror-mode methods to the launcher's JsApi class."""

    def get_shell_info(self) -> Dict[str, Any]:
        sh = get_shell()
        if sh is None:
            return {"mode": "standalone"}
        cfg = sh.read_cfg()
        return {
            "mode": "mirror",
            "server_url": sh.server_url,
            "paired_user_id": cfg.get("user_id") if cfg.get("token") else None,
            "page": sh.current_mode(),
            "online": sh.online,
        }

    def mirror_pair(self, token: str, user_id: str, username: str = "") -> bool:
        sh = get_shell()
        return bool(sh and sh.pair(token, user_id, username))

    def mirror_status(self) -> Dict[str, Any]:
        sh = get_shell()
        return sh.local_status() if sh else {}

    def shell_switch(self, target: str) -> bool:
        sh = get_shell()
        if sh is None:
            return False
        if target == "remote" and not probe_server(sh.server_url):
            sh._eval(sh._banner_js("offline-local"))
            return False
        return sh.switch_to(target)

    def shell_open_attachment(self, record_id: str, filename: str) -> Dict[str, Any]:
        sh = get_shell()
        return sh.open_attachment(record_id, filename) if sh else {"ok": False, "error": "unsupported"}

    def shell_save_attachment_as(self, record_id: str, filename: str) -> Dict[str, Any]:
        sh = get_shell()
        if sh is None:
            return {"ok": False, "error": "unsupported"}
        dest = self.choose_save_path(filename)
        if not dest:
            return {"ok": False, "cancelled": True}
        return sh.save_attachment_as(record_id, filename, dest)

    def shell_save_attachments_batch(self, items: List[Dict[str, str]]) -> Dict[str, Any]:
        sh = get_shell()
        if sh is None:
            return {"ok": False, "error": "unsupported"}
        folder = self.choose_save_folder()
        if not folder:
            return {"ok": False, "cancelled": True}
        res = sh.save_attachments_batch(items, folder)
        res["ok"] = True
        return res

    def shell_reveal_path(self, path: str) -> bool:
        try:
            _reveal(Path(path).expanduser())
            return True
        except Exception:  # noqa: BLE001
            return False

    for fn in (get_shell_info, mirror_pair, mirror_status, shell_switch,
               shell_open_attachment, shell_save_attachment_as,
               shell_save_attachments_batch, shell_reveal_path):
        setattr(js_api_cls, fn.__name__, fn)
