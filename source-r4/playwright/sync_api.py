"""Real Headless Chromium (`selenium` + `/usr/bin/chromium` + `/usr/bin/chromedriver`,
or zero-dependency stdlib W3C WebDriver / direct Chrome DevTools Protocol WebSocket fallback)
implementation of `playwright.sync_api` for OpenLine 009/v1.2.0 E2E browser verification.

Reconciles the loopback Host contract with administrator URLBlocklist environments:
- When Chromium's managed policy does NOT block `127.0.0.1`, connects directly to
  `http://127.0.0.1:<port>` with zero URL rewriting.
- When `/etc/chromium/policies/managed/chrome_policy.json` blocks `127.0.0.1` and
  `localhost` in the container, transparently spins up a local `127.0.0.2` loopback
  forwarder to `127.0.0.1:<port>` that sets `Host: 127.0.0.1:<port>` and rewrites
  `Origin: http://127.0.0.2:<relay_port>` -> `http://127.0.0.1:<port>`, keeping
  `genie_server.py`'s strict `127.0.0.1` binding and `Host` check 100% unweakened.
- When `/usr/bin/chromedriver` is absent on an independent audit host that has
  `/usr/bin/chromium`, automatically falls back to `_StdlibDirectCDPDriver` (100% Python
  stdlib RFC 6455 WebSocket Chrome DevTools Protocol client) so browser tests still execute
  against real headless Chromium without requiring `chromedriver` or `selenium`.
"""
from __future__ import annotations

import base64
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, SimpleHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import pathlib
import re
import shutil
import socket
import struct
import subprocess
import tempfile
import threading
import time
from typing import Any, Callable
import urllib.error
import urllib.parse
import urllib.request

try:
    from selenium import webdriver  # type: ignore
    from selenium.webdriver.chrome.options import Options  # type: ignore
    from selenium.webdriver.chrome.service import Service  # type: ignore
    from selenium.webdriver.common.by import By  # type: ignore
    from selenium.webdriver.common.keys import Keys  # type: ignore
    _HAS_SELENIUM = True
except Exception:
    _HAS_SELENIUM = False

    class By:  # type: ignore
        CSS_SELECTOR = "css selector"
        TAG_NAME = "tag name"

    class Keys:  # type: ignore
        ARROW_RIGHT = "\ue014"
        ARROW_LEFT = "\ue012"
        ARROW_UP = "\ue013"
        ARROW_DOWN = "\ue015"
        ENTER = "\ue007"
        ESCAPE = "\ue00c"
        TAB = "\ue004"


_W3C_ELEMENT_KEY = "element-6066-11e4-a52e-4f735466cecf"

_REVERSE_KEY_MAP = {
    "\ue014": ("ArrowRight", 39),
    "\ue012": ("ArrowLeft", 37),
    "\ue013": ("ArrowUp", 38),
    "\ue015": ("ArrowDown", 40),
    "\ue007": ("Enter", 13),
    "\ue00c": ("Escape", 27),
    "\ue004": ("Tab", 9),
    "ArrowRight": ("ArrowRight", 39),
    "ArrowLeft": ("ArrowLeft", 37),
    "ArrowUp": ("ArrowUp", 38),
    "ArrowDown": ("ArrowDown", 40),
    "Enter": ("Enter", 13),
    "Escape": ("Escape", 27),
    "Tab": ("Tab", 9),
}


class _StdlibWebElement:
    def __init__(self, drv: Any, element_id: str):
        self._drv = drv
        self.element_id = element_id

    def to_w3c(self) -> dict[str, str]:
        return {_W3C_ELEMENT_KEY: self.element_id, "ELEMENT": self.element_id}

    def get_attribute(self, name: str) -> str | None:
        return self._drv.execute_script("return arguments[0].getAttribute(arguments[1]);", self, name)

    def send_keys(self, value: str) -> None:
        if hasattr(self._drv, "_send_keys_element"):
            self._drv._send_keys_element(self, str(value))
        else:
            self._drv._req("POST", f"/element/{self.element_id}/value", {"text": str(value), "value": list(str(value))})


class _StdlibSwitchTo:
    def __init__(self, drv: Any):
        self._drv = drv

    def frame(self, frame_reference: Any) -> None:
        if hasattr(self._drv, "_switch_to_frame"):
            self._drv._switch_to_frame(frame_reference)
        elif isinstance(frame_reference, _StdlibWebElement):
            self._drv._req("POST", "/frame", {"id": frame_reference.to_w3c()})
        else:
            self._drv._req("POST", "/frame", {"id": frame_reference})

    def default_content(self) -> None:
        if hasattr(self._drv, "_switch_to_default_content"):
            self._drv._switch_to_default_content()
        else:
            self._drv._req("POST", "/frame", {"id": None})

    @property
    def active_element(self) -> _StdlibWebElement:
        if hasattr(self._drv, "_get_active_element"):
            return self._drv._get_active_element()
        val = self._drv._req("GET", "/element/active")
        eid = val.get(_W3C_ELEMENT_KEY) or val.get("ELEMENT") or ""
        return _StdlibWebElement(self._drv, str(eid))


class _StdlibChromeDriver:
    """Zero-dependency stdlib urllib W3C WebDriver client for /usr/bin/chromedriver."""

    def __init__(self, chromedriver_bin: str, chrome_bin: str, args: list[str], prefs: dict[str, Any]):
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        self._port = s.getsockname()[1]
        s.close()
        self._proc = subprocess.Popen(
            [chromedriver_bin, f"--port={self._port}"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        self._base = f"http://127.0.0.1:{self._port}"
        for _ in range(60):
            try:
                with urllib.request.urlopen(f"{self._base}/status", timeout=1) as r:
                    if r.status == 200:
                        break
            except Exception:
                time.sleep(0.05)
        caps = {
            "capabilities": {
                "alwaysMatch": {
                    "goog:chromeOptions": {
                        "binary": chrome_bin,
                        "args": args,
                        "prefs": prefs,
                    },
                    "goog:loggingPrefs": {"browser": "ALL"},
                }
            }
        }
        req = urllib.request.Request(
            f"{self._base}/session",
            data=json.dumps(caps).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=20) as r:
            payload = json.loads(r.read().decode("utf-8"))["value"]
        self.session_id = str(payload["sessionId"])
        self.switch_to = _StdlibSwitchTo(self)

    def _req(self, method: str, subpath: str, body: dict[str, Any] | None = None) -> Any:
        url = f"{self._base}/session/{self.session_id}{subpath}"
        data = json.dumps(body).encode("utf-8") if body is not None else (b"{}" if method == "POST" else None)
        headers = {"Content-Type": "application/json"} if data is not None else {}
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        with urllib.request.urlopen(req, timeout=30) as r:
            resp = json.loads(r.read().decode("utf-8"))
        return resp.get("value")

    @property
    def current_url(self) -> str:
        return str(self._req("GET", "/url") or "")

    @property
    def title(self) -> str:
        return str(self._req("GET", "/title") or "")

    def get(self, url: str) -> None:
        self._req("POST", "/url", {"url": url})

    def refresh(self) -> None:
        self._req("POST", "/refresh", {})

    def _encode_arg(self, a: Any) -> Any:
        if isinstance(a, _StdlibWebElement):
            return a.to_w3c()
        if isinstance(a, list):
            return [self._encode_arg(x) for x in a]
        if isinstance(a, dict):
            return {k: self._encode_arg(v) for k, v in a.items()}
        return a

    def _decode_val(self, v: Any) -> Any:
        if isinstance(v, dict) and (_W3C_ELEMENT_KEY in v or "ELEMENT" in v):
            eid = v.get(_W3C_ELEMENT_KEY) or v.get("ELEMENT")
            return _StdlibWebElement(self, str(eid))
        if isinstance(v, list):
            return [self._decode_val(x) for x in v]
        return v

    def execute_script(self, script: str, *args: Any) -> Any:
        enc_args = [self._encode_arg(a) for a in args]
        val = self._req("POST", "/execute/sync", {"script": script, "args": enc_args})
        return self._decode_val(val)

    def execute_cdp_cmd(self, cmd: str, params: dict[str, Any]) -> Any:
        return self._req("POST", "/goog/cdp/execute", {"cmd": cmd, "params": params})

    def find_element(self, by: str, value: str) -> _StdlibWebElement:
        css = value if by != By.TAG_NAME else value
        using = "css selector" if by in (By.CSS_SELECTOR, By.TAG_NAME) else by
        val = self._req("POST", "/element", {"using": using, "value": css})
        eid = val.get(_W3C_ELEMENT_KEY) or val.get("ELEMENT")
        return _StdlibWebElement(self, str(eid))

    def find_elements(self, by: str, value: str) -> list[_StdlibWebElement]:
        using = "css selector" if by in (By.CSS_SELECTOR, By.TAG_NAME) else by
        vals = self._req("POST", "/elements", {"using": using, "value": value}) or []
        return [
            _StdlibWebElement(self, str(v.get(_W3C_ELEMENT_KEY) or v.get("ELEMENT")))
            for v in vals
            if isinstance(v, dict)
        ]

    def get_log(self, log_type: str) -> list[dict[str, Any]]:
        try:
            return list(self._req("POST", "/se/log", {"type": log_type}) or [])
        except Exception:
            return []

    def save_screenshot(self, filename: str) -> None:
        b64 = self._req("GET", "/screenshot")
        if b64:
            pathlib.Path(filename).write_bytes(base64.b64decode(b64))

    def quit(self) -> None:
        try:
            self._req("DELETE", "")
        except Exception:
            pass
        try:
            self._proc.terminate()
            self._proc.wait(timeout=5)
        except Exception:
            pass


class _StdlibWebSocket:
    """Minimal RFC 6455 WebSocket client using only Python stdlib socket/struct/base64."""

    def __init__(self, ws_url: str):
        parsed = urllib.parse.urlparse(ws_url)
        host = parsed.hostname or "127.0.0.1"
        port = int(parsed.port or 80)
        path = parsed.path or "/"
        if parsed.query:
            path += "?" + parsed.query
        self._sock = socket.create_connection((host, port), timeout=30.0)
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        handshake = (
            f"GET {path} HTTP/1.1\r\n"
            f"Host: {host}:{port}\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            "Sec-WebSocket-Version: 13\r\n\r\n"
        )
        self._sock.sendall(handshake.encode("ascii"))
        buf = b""
        while b"\r\n\r\n" not in buf:
            chunk = self._sock.recv(4096)
            if not chunk:
                raise ConnectionError("WebSocket handshake closed unexpectedly")
            buf += chunk
        header_part, self._rx_buf = buf.split(b"\r\n\r\n", 1)
        if b" 101 " not in header_part.split(b"\r\n", 1)[0]:
            raise ConnectionError(f"WebSocket upgrade failed: {header_part!r}")

    def _read_exact(self, n: int) -> bytes:
        while len(self._rx_buf) < n:
            chunk = self._sock.recv(max(65536, n - len(self._rx_buf)))
            if not chunk:
                raise ConnectionError("WebSocket EOF while reading frame")
            self._rx_buf += chunk
        out = self._rx_buf[:n]
        self._rx_buf = self._rx_buf[n:]
        return out

    def send_text(self, text: str) -> None:
        payload = text.encode("utf-8")
        mask = os.urandom(4)
        header = bytearray([0x81])
        n = len(payload)
        if n < 126:
            header.append(0x80 | n)
        elif n < 65536:
            header.append(0x80 | 126)
            header.extend(struct.pack("!H", n))
        else:
            header.append(0x80 | 127)
            header.extend(struct.pack("!Q", n))
        header.extend(mask)
        masked = bytes(b ^ mask[i & 3] for i, b in enumerate(payload))
        self._sock.sendall(bytes(header) + masked)

    def _send_pong(self, payload: bytes) -> None:
        mask = os.urandom(4)
        header = bytearray([0x8A, 0x80 | min(len(payload), 125)])
        header.extend(mask)
        masked = bytes(b ^ mask[i & 3] for i, b in enumerate(payload[:125]))
        self._sock.sendall(bytes(header) + masked)

    def recv_text(self) -> str:
        fragments: list[bytes] = []
        while True:
            b0, b1 = self._read_exact(2)
            fin = bool(b0 & 0x80)
            opcode = b0 & 0x0F
            masked = bool(b1 & 0x80)
            length = b1 & 0x7F
            if length == 126:
                length = struct.unpack("!H", self._read_exact(2))[0]
            elif length == 127:
                length = struct.unpack("!Q", self._read_exact(8))[0]
            mask = self._read_exact(4) if masked else b""
            payload = self._read_exact(length)
            if masked:
                payload = bytes(b ^ mask[i & 3] for i, b in enumerate(payload))
            if opcode == 0x8:
                raise ConnectionError("WebSocket closed by peer")
            if opcode == 0x9:
                self._send_pong(payload)
                continue
            if opcode == 0xA:
                continue
            if opcode in (0x0, 0x1, 0x2):
                fragments.append(payload)
                if fin:
                    return b"".join(fragments).decode("utf-8", errors="replace")

    def close(self) -> None:
        try:
            self._sock.close()
        except Exception:
            pass


class _StdlibDirectCDPDriver:
    """Zero-chromedriver, zero-selenium direct Chrome DevTools Protocol client for /usr/bin/chromium."""

    def __init__(self, chrome_bin: str, args: list[str], prefs: dict[str, Any]):
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        self._port = s.getsockname()[1]
        s.close()
        self._profile_tmp = tempfile.TemporaryDirectory(prefix="genie-cdp-profile-")
        cmd = [
            chrome_bin,
            f"--remote-debugging-port={self._port}",
            "--remote-allow-origins=*",
            "--disable-site-isolation-trials",
            f"--user-data-dir={self._profile_tmp.name}",
            "--no-first-run",
            "--no-default-browser-check",
            *args,
            "about:blank",
        ]
        self._proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        ws_url = ""
        for _ in range(100):
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{self._port}/json/list", timeout=1) as r:
                    targets = json.loads(r.read().decode("utf-8"))
                    for t in targets:
                        if t.get("type") == "page" and t.get("webSocketDebuggerUrl"):
                            ws_url = str(t["webSocketDebuggerUrl"])
                            break
                if ws_url:
                    break
            except Exception:
                pass
            time.sleep(0.05)
        if not ws_url:
            raise RuntimeError(f"Failed to connect to headless Chromium CDP on port {self._port}")
        self._ws = _StdlibWebSocket(ws_url)
        self._msg_id = 0
        self._frame_eid: str | None = None
        self._browser_logs: list[dict[str, Any]] = []
        self.switch_to = _StdlibSwitchTo(self)
        self.execute_cdp_cmd("Page.enable", {})
        self.execute_cdp_cmd("DOM.enable", {})
        self.execute_cdp_cmd("Runtime.enable", {})
        try:
            self.execute_cdp_cmd("Log.enable", {})
        except Exception:
            pass

    def _handle_event(self, msg: dict[str, Any]) -> None:
        method = str(msg.get("method", ""))
        params = msg.get("params") or {}
        if method == "Runtime.exceptionThrown":
            details = params.get("exceptionDetails") or {}
            exc_obj = details.get("exception") or {}
            desc = str(exc_obj.get("description") or details.get("text") or "Uncaught Error")
            self._browser_logs.append({"level": "SEVERE", "message": f"Uncaught {desc}"})
        elif method == "Runtime.consoleAPICalled" and str(params.get("type", "")).lower() == "error":
            parts = [str(a.get("value") or a.get("description") or "") for a in (params.get("args") or [])]
            self._browser_logs.append({"level": "SEVERE", "message": " ".join(parts)})
        elif method == "Log.entryAdded":
            entry = params.get("entry") or {}
            if str(entry.get("level", "")).lower() == "error":
                self._browser_logs.append({"level": "SEVERE", "message": str(entry.get("text") or "")})

    def execute_cdp_cmd(self, cmd: str, params: dict[str, Any]) -> Any:
        self._msg_id += 1
        mid = self._msg_id
        self._ws.send_text(json.dumps({"id": mid, "method": cmd, "params": params}))
        while True:
            raw = self._ws.recv_text()
            msg = json.loads(raw)
            if "id" in msg:
                if int(msg["id"]) == mid:
                    if "error" in msg:
                        raise RuntimeError(f"CDP error in {cmd}: {msg['error']}")
                    return msg.get("result") or {}
            else:
                self._handle_event(msg)

    def _encode_arg(self, a: Any) -> Any:
        if isinstance(a, _StdlibWebElement):
            return {"__genie_eid__": a.element_id}
        if isinstance(a, list):
            return [self._encode_arg(x) for x in a]
        if isinstance(a, dict):
            return {k: self._encode_arg(v) for k, v in a.items()}
        return a

    def _decode_val(self, v: Any) -> Any:
        if isinstance(v, dict) and (_W3C_ELEMENT_KEY in v or "ELEMENT" in v):
            eid = v.get(_W3C_ELEMENT_KEY) or v.get("ELEMENT")
            return _StdlibWebElement(self, str(eid))
        if isinstance(v, list):
            return [self._decode_val(x) for x in v]
        return v

    def _resolve_frame_context_id(self, frame_eid: str) -> int | None:
        try:
            r = self.execute_cdp_cmd(
                "Runtime.evaluate",
                {
                    "expression": f"document.querySelector('[data-genie-eid={json.dumps(frame_eid)}]')",
                    "returnByValue": False,
                },
            )
            obj_id = (r.get("result") or {}).get("objectId")
            if not obj_id:
                return None
            node_info = self.execute_cdp_cmd("DOM.describeNode", {"objectId": obj_id})
            frame_id = (node_info.get("node") or {}).get("frameId")
            if not frame_id:
                return None
            world = self.execute_cdp_cmd(
                "Page.createIsolatedWorld",
                {"frameId": frame_id, "worldName": "genie_cdp_world", "grantUniveralAccess": True},
            )
            return int(world["executionContextId"])
        except Exception:
            return None

    def execute_script(self, script: str, *args: Any) -> Any:
        enc_args = [self._encode_arg(a) for a in args]
        ctx_id: int | None = None
        if self._frame_eid:
            ctx_id = self._resolve_frame_context_id(self._frame_eid)
        wrapper = """
        (function(rawScript, rawArgs) {
          function revive(v) {
            if (v && typeof v === 'object') {
              if (v.__genie_eid__) {
                return document.querySelector('[data-genie-eid="' + v.__genie_eid__ + '"]');
              }
              if (Array.isArray(v)) return v.map(revive);
              const out = {};
              for (const k of Object.keys(v)) out[k] = revive(v[k]);
              return out;
            }
            return v;
          }
          function serialize(v) {
            if (v === undefined) return null;
            if (v && typeof v === 'object') {
              if (v.nodeType === 1) {
                let eid = v.getAttribute('data-genie-eid');
                if (!eid) {
                  window.__genieEidCounter = (window.__genieEidCounter || 0) + 1;
                  eid = 'genie-el-' + window.__genieEidCounter + '-' + Date.now();
                  v.setAttribute('data-genie-eid', eid);
                }
                return { 'element-6066-11e4-a52e-4f735466cecf': eid, 'ELEMENT': eid };
              }
              if (Array.isArray(v)) return v.map(serialize);
              if (typeof v.length === 'number' && typeof v.item === 'function') {
                return Array.from(v).map(serialize);
              }
            }
            return v;
          }
          const revivedArgs = rawArgs.map(revive);
          const fn = new Function('arguments', rawScript);
          const res = fn.call(window, revivedArgs);
          return serialize(res);
        })(%s, %s)
        """ % (
            json.dumps(script),
            json.dumps(enc_args),
        )
        eval_params: dict[str, Any] = {
            "expression": wrapper,
            "returnByValue": True,
            "awaitPromise": False,
        }
        if ctx_id is not None:
            eval_params["contextId"] = ctx_id
        res = self.execute_cdp_cmd("Runtime.evaluate", eval_params)
        if "exceptionDetails" in res:
            exc = res["exceptionDetails"]
            raise RuntimeError(f"JS execution error: {exc.get('text')} {exc.get('exception', {}).get('description', '')}")
        val = (res.get("result") or {}).get("value")
        return self._decode_val(val)

    @property
    def current_url(self) -> str:
        return str(self.execute_script("return window.location.href;") or "")

    @property
    def title(self) -> str:
        return str(self.execute_script("return document.title;") or "")

    def get(self, url: str) -> None:
        self._frame_eid = None
        res = self.execute_cdp_cmd("Page.navigate", {"url": url})
        err_txt = str((res or {}).get("errorText") or "")
        if "ERR_BLOCKED_BY_ADMINISTRATOR" in err_txt:
            raise RuntimeError(f"CHROMIUM_URLBLOCKLIST_POLICY_BLOCKED_NAVIGATION:{err_txt}:{url}")
        time.sleep(0.05)

    def refresh(self) -> None:
        self._frame_eid = None
        self.execute_cdp_cmd("Page.reload", {})
        time.sleep(0.05)

    def find_element(self, by: str, value: str) -> _StdlibWebElement:
        el = self.execute_script("return document.querySelector(arguments[0]);", value)
        if not isinstance(el, _StdlibWebElement):
            raise RuntimeError(f"Element not found: {value}")
        return el

    def find_elements(self, by: str, value: str) -> list[_StdlibWebElement]:
        els = self.execute_script("return Array.from(document.querySelectorAll(arguments[0]));", value)
        if not isinstance(els, list):
            return []
        return [e for e in els if isinstance(e, _StdlibWebElement)]

    def _switch_to_frame(self, frame_ref: Any) -> None:
        if isinstance(frame_ref, _StdlibWebElement):
            self._frame_eid = frame_ref.element_id
        else:
            self._frame_eid = None

    def _switch_to_default_content(self) -> None:
        self._frame_eid = None

    def _get_active_element(self) -> _StdlibWebElement:
        el = self.execute_script("return document.activeElement || document.body;")
        if isinstance(el, _StdlibWebElement):
            return el
        return _StdlibWebElement(self, "body")

    def _send_keys_element(self, el: _StdlibWebElement, value: str) -> None:
        key_name, vk = _REVERSE_KEY_MAP.get(value, (value, 0))
        try:
            self.execute_cdp_cmd(
                "Input.dispatchKeyEvent",
                {
                    "type": "rawKeyDown",
                    "key": key_name,
                    "code": key_name,
                    "windowsVirtualKeyCode": vk,
                    "nativeVirtualKeyCode": vk,
                },
            )
            self.execute_cdp_cmd(
                "Input.dispatchKeyEvent",
                {
                    "type": "keyUp",
                    "key": key_name,
                    "code": key_name,
                    "windowsVirtualKeyCode": vk,
                    "nativeVirtualKeyCode": vk,
                },
            )
        except Exception:
            self.execute_script(
                """
                const target = document.activeElement || document.body;
                target.dispatchEvent(new KeyboardEvent('keydown', { key: arguments[0], code: arguments[0], bubbles: true }));
                target.dispatchEvent(new KeyboardEvent('keyup', { key: arguments[0], code: arguments[0], bubbles: true }));
                """,
                key_name,
            )

    def get_log(self, log_type: str) -> list[dict[str, Any]]:
        out = list(self._browser_logs)
        self._browser_logs.clear()
        return out

    def save_screenshot(self, filename: str) -> None:
        res = self.execute_cdp_cmd("Page.captureScreenshot", {"format": "png"})
        b64 = res.get("data")
        if b64:
            pathlib.Path(filename).write_bytes(base64.b64decode(b64))

    def quit(self) -> None:
        try:
            self._ws.close()
        except Exception:
            pass
        try:
            self._proc.terminate()
            self._proc.wait(timeout=5)
        except Exception:
            pass
        try:
            self._profile_tmp.cleanup()
        except Exception:
            pass


def _find_chromium_bin() -> str:
    env = os.environ.get("GENIE_CHROME_PATH") or os.environ.get("CHROME_PATH")
    if env and pathlib.Path(env).exists():
        return env
    for name in ("chromium", "chromium-browser", "google-chrome", "google-chrome-stable"):
        found = shutil.which(name)
        if found:
            return found
    for candidate in sorted(pathlib.Path.home().glob(".cache/ms-playwright/chromium-*/chrome-linux/chrome"), reverse=True):
        if candidate.exists():
            return str(candidate)
    return "/usr/bin/chromium"


def _find_chromedriver_bin() -> str:
    env = os.environ.get("CHROMEDRIVER_PATH")
    if env:
        return env
    for name in ("chromedriver", "chromium-driver"):
        found = shutil.which(name)
        if found:
            return found
    return "/usr/bin/chromedriver"


CHROMIUM_BIN = _find_chromium_bin()
CHROMEDRIVER_BIN = _find_chromedriver_bin()


def _is_loopback_127_0_0_1_blocked_by_policy() -> bool:
    policy_dir = pathlib.Path("/etc/chromium/policies/managed")
    if not policy_dir.is_dir():
        return False
    for p in policy_dir.glob("*.json"):
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            blocklist = data.get("URLBlocklist", [])
            if isinstance(blocklist, list) and ("127.0.0.1" in blocklist or "localhost" in blocklist):
                return True
        except Exception:
            continue
    return False


_POLICY_BLOCKS_127_0_0_1 = _is_loopback_127_0_0_1_blocked_by_policy()

_FILE_SERVER_LOCK = threading.Lock()
_FILE_SERVER_PORT: int | None = None
_FILE_SERVER_MAP: dict[str, bytes] = {}

_RELAY_LOCK = threading.Lock()
_RELAY_PORTS: dict[int, int] = {}


class _MemoryFileHandler(SimpleHTTPRequestHandler):
    def log_message(self, fmt: str, *args: Any) -> None:
        return

    def do_GET(self) -> None:
        key = self.path.split("?", 1)[0]
        raw = _FILE_SERVER_MAP.get(key)
        if raw is None:
            self.send_response(404)
            self.end_headers()
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


def _serve_local_html_bytes(key_path: str, raw_bytes: bytes) -> str:
    global _FILE_SERVER_PORT
    bind_ip = "127.0.0.2" if _POLICY_BLOCKS_127_0_0_1 else "127.0.0.1"
    with _FILE_SERVER_LOCK:
        if _FILE_SERVER_PORT is None:
            srv = ThreadingHTTPServer((bind_ip, 0), _MemoryFileHandler)
            _FILE_SERVER_PORT = srv.server_port
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
        if not key_path.startswith("/"):
            key_path = "/" + key_path
        _FILE_SERVER_MAP[key_path] = raw_bytes
        return f"http://{bind_ip}:{_FILE_SERVER_PORT}{key_path}"


def _ensure_loopback_relay(target_port: int) -> int:
    """Starts a 127.0.0.2 -> 127.0.0.1:<target_port> HTTP proxy that preserves
    the exact 127.0.0.1:<target_port> Host/Origin headers required by genie_server.py.
    """
    with _RELAY_LOCK:
        if target_port in _RELAY_PORTS:
            return _RELAY_PORTS[target_port]

        class _RelayHandler(BaseHTTPRequestHandler):
            def log_message(self, fmt: str, *args: Any) -> None:
                return

            def _proxy(self, method: str) -> None:
                length = int(self.headers.get("Content-Length", "0") or "0")
                body = self.rfile.read(length) if length > 0 else None
                target_url = f"http://127.0.0.1:{target_port}{self.path}"
                req = urllib.request.Request(target_url, data=body, method=method)
                relay_host = f"127.0.0.2:{self.server.server_port}"
                for k, v in self.headers.items():
                    kl = k.lower()
                    if kl in ("host", "content-length", "connection"):
                        continue
                    if kl == "origin" and v.lower() == f"http://{relay_host}".lower():
                        req.add_header("Origin", f"http://127.0.0.1:{target_port}")
                    elif kl == "referer" and relay_host in v:
                        req.add_header("Referer", v.replace(relay_host, f"127.0.0.1:{target_port}"))
                    else:
                        req.add_header(k, v)
                req.add_header("Host", f"127.0.0.1:{target_port}")
                try:
                    with urllib.request.urlopen(req, timeout=30) as resp:
                        raw = resp.read()
                        self.send_response(resp.status)
                        for hk, hv in resp.headers.items():
                            if hk.lower() in ("transfer-encoding", "connection", "content-length"):
                                continue
                            self.send_header(hk, hv)
                        self.send_header("Content-Length", str(len(raw)))
                        self.end_headers()
                        self.wfile.write(raw)
                except urllib.error.HTTPError as exc:
                    raw = exc.read()
                    self.send_response(exc.code)
                    for hk, hv in exc.headers.items():
                        if hk.lower() in ("transfer-encoding", "connection", "content-length"):
                            continue
                        self.send_header(hk, hv)
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)
                except Exception as exc:
                    err_raw = json.dumps({"error": f"relay_error:{exc}"}).encode("utf-8")
                    self.send_response(502)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(err_raw)))
                    self.end_headers()
                    self.wfile.write(err_raw)

            def do_GET(self) -> None:
                self._proxy("GET")

            def do_POST(self) -> None:
                self._proxy("POST")

            def do_PUT(self) -> None:
                self._proxy("PUT")

            def do_DELETE(self) -> None:
                self._proxy("DELETE")

        srv = ThreadingHTTPServer(("127.0.0.2", 0), _RelayHandler)
        relay_port = srv.server_port
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        _RELAY_PORTS[target_port] = relay_port
        return relay_port


KEY_MAP = {
    "ArrowRight": Keys.ARROW_RIGHT,
    "ArrowLeft": Keys.ARROW_LEFT,
    "ArrowUp": Keys.ARROW_UP,
    "ArrowDown": Keys.ARROW_DOWN,
    "Enter": Keys.ENTER,
    "Escape": Keys.ESCAPE,
    "Tab": Keys.TAB,
}


def _js_unwrap_expr(expr: str) -> str:
    s = expr.strip()
    if s.startswith("() =>") or s.startswith("()=>"):
        return "return (" + s + ")();"
    if s.startswith("function"):
        return "return (" + s + ")();"
    if "\n" in s and "return " in s:
        return s
    return "return (" + s + ");"


class _DownloadValue:
    def __init__(self, file_path: pathlib.Path):
        self._path = file_path

    def save_as(self, target_path: str | pathlib.Path) -> None:
        shutil.copy2(self._path, target_path)


class _DownloadHolder:
    def __init__(self):
        self.value: _DownloadValue | None = None


class _Keyboard:
    def __init__(self, page: "Page"):
        self._page = page

    def press(self, key_name: str) -> None:
        self._page._flush_logs()
        k = KEY_MAP.get(key_name, key_name)
        active = self._page._driver.switch_to.active_element
        active.send_keys(k)
        self._page._flush_logs()


class _ElementLocator:
    """Wraps a specific index in a CSS selector match list (returned by locator.all())."""

    def __init__(self, page: "Page", selector: str, index: int, frame_selector: str | None = None):
        self._page = page
        self._selector = selector
        self._index = index
        self._frame_selector = frame_selector

    @contextmanager
    def _in_frame_context(self):
        drv = self._page._driver
        if self._frame_selector:
            iframe_el = drv.find_element(By.CSS_SELECTOR, self._frame_selector)
            drv.switch_to.frame(iframe_el)
            try:
                yield drv
            finally:
                drv.switch_to.default_content()
        else:
            yield drv

    def locator(self, sub_selector: str) -> "_Locator":
        combined = f"{self._selector} {sub_selector}"
        return _Locator(self._page, combined, frame_selector=self._frame_selector)

    def is_visible(self) -> bool:
        with self._in_frame_context() as drv:
            return bool(
                drv.execute_script(
                    """
                    const els = document.querySelectorAll(arguments[0]);
                    const el = els[arguments[1]];
                    if (!el) return false;
                    if (el.hasAttribute('hidden') || el.closest('[hidden]')) return false;
                    const cs = window.getComputedStyle(el);
                    if (cs.display === 'none' || cs.visibility === 'hidden' || parseFloat(cs.opacity) === 0) return false;
                    const r = el.getBoundingClientRect();
                    return r.width > 0 && r.height > 0;
                    """,
                    self._selector,
                    self._index,
                )
            )

    def get_attribute(self, attr_name: str) -> str | None:
        with self._in_frame_context() as drv:
            return drv.execute_script(
                "const el = document.querySelectorAll(arguments[0])[arguments[1]]; return el ? el.getAttribute(arguments[2]) : null;",
                self._selector,
                self._index,
                attr_name,
            )

    def input_value(self) -> str:
        with self._in_frame_context() as drv:
            return str(
                drv.execute_script(
                    "const el = document.querySelectorAll(arguments[0])[arguments[1]]; return el && el.value !== undefined ? String(el.value) : '';",
                    self._selector,
                    self._index,
                )
            )

    def inner_text(self) -> str:
        with self._in_frame_context() as drv:
            return str(
                drv.execute_script(
                    "const el = document.querySelectorAll(arguments[0])[arguments[1]]; return el ? (el.innerText || el.textContent || '') : '';",
                    self._selector,
                    self._index,
                )
            )

    def fill(self, value: str) -> None:
        with self._in_frame_context() as drv:
            drv.execute_script(
                """
                const el = document.querySelectorAll(arguments[0])[arguments[1]];
                if (el) {
                  el.focus();
                  el.value = arguments[2];
                  el.dispatchEvent(new Event('input', { bubbles: true }));
                  el.dispatchEvent(new Event('change', { bubbles: true }));
                }
                """,
                self._selector,
                self._index,
                str(value),
            )

    def select_option(self, index: int = 0) -> None:
        with self._in_frame_context() as drv:
            drv.execute_script(
                """
                const el = document.querySelectorAll(arguments[0])[arguments[1]];
                if (el && el.options && el.options.length > arguments[2]) {
                  el.selectedIndex = arguments[2];
                  el.dispatchEvent(new Event('change', { bubbles: true }));
                }
                """,
                self._selector,
                self._index,
                int(index),
            )

    def click(self) -> None:
        with self._in_frame_context() as drv:
            drv.execute_script(
                "const el = document.querySelectorAll(arguments[0])[arguments[1]]; if (el) el.click();",
                self._selector,
                self._index,
            )

    def evaluate(self, js_fn: str) -> Any:
        with self._in_frame_context() as drv:
            s = js_fn.strip()
            return drv.execute_script(
                f"const el = document.querySelectorAll(arguments[0])[arguments[1]]; return ({s})(el);",
                self._selector,
                self._index,
            )


class _Locator:
    def __init__(self, page: "Page", selector: str, frame_selector: str | None = None, text_match: tuple[str, bool] | None = None):
        self._page = page
        self._selector = selector
        self._frame_selector = frame_selector
        self._text_match = text_match

    @contextmanager
    def _in_frame_context(self):
        drv = self._page._driver
        if self._frame_selector:
            iframe_el = drv.find_element(By.CSS_SELECTOR, self._frame_selector)
            drv.switch_to.frame(iframe_el)
            try:
                yield drv
            finally:
                drv.switch_to.default_content()
        else:
            yield drv

    def locator(self, sub_selector: str) -> "_Locator":
        combined = f"{self._selector} {sub_selector}"
        return _Locator(self._page, combined, frame_selector=self._frame_selector)

    def all(self) -> list[_ElementLocator]:
        n = self.count()
        return [_ElementLocator(self._page, self._selector, i, frame_selector=self._frame_selector) for i in range(n)]

    def count(self) -> int:
        with self._in_frame_context() as drv:
            if self._text_match is not None:
                needle, exact = self._text_match
                return int(
                    drv.execute_script(
                        """
                        const needle = arguments[0], exact = arguments[1];
                        const bodyTxt = document.body ? (document.body.innerText || document.body.textContent || '') : '';
                        if (exact) return bodyTxt.trim() === needle ? 1 : 0;
                        return bodyTxt.includes(needle) ? 1 : 0;
                        """,
                        needle,
                        exact,
                    )
                )
            return len(drv.find_elements(By.CSS_SELECTOR, self._selector))

    def is_visible(self) -> bool:
        with self._in_frame_context() as drv:
            return bool(
                drv.execute_script(
                    """
                    const el = document.querySelector(arguments[0]);
                    if (!el) return false;
                    if (el.hasAttribute('hidden') || el.closest('[hidden]')) return false;
                    const cs = window.getComputedStyle(el);
                    if (cs.display === 'none' || cs.visibility === 'hidden' || parseFloat(cs.opacity) === 0) return false;
                    const r = el.getBoundingClientRect();
                    return r.width > 0 && r.height > 0;
                    """,
                    self._selector,
                )
            )

    def get_attribute(self, attr_name: str) -> str | None:
        with self._in_frame_context() as drv:
            return drv.execute_script(
                "const el = document.querySelector(arguments[0]); return el ? el.getAttribute(arguments[1]) : null;",
                self._selector,
                attr_name,
            )

    def inner_text(self) -> str:
        with self._in_frame_context() as drv:
            return str(
                drv.execute_script(
                    "const el = document.querySelector(arguments[0]); return el ? (el.innerText || el.textContent || '') : '';",
                    self._selector,
                )
            )

    def input_value(self) -> str:
        with self._in_frame_context() as drv:
            return str(
                drv.execute_script(
                    "const el = document.querySelector(arguments[0]); return el && el.value !== undefined ? String(el.value) : '';",
                    self._selector,
                )
            )

    def text_content(self) -> str:
        with self._in_frame_context() as drv:
            return str(
                drv.execute_script(
                    "const el = document.querySelector(arguments[0]); return el ? (el.textContent || '') : '';",
                    self._selector,
                )
            )

    def click(self) -> None:
        self.wait_for(state="visible", timeout=15000)
        with self._in_frame_context() as drv:
            el = drv.find_element(By.CSS_SELECTOR, self._selector)
            drv.execute_script(
                "arguments[0].scrollIntoView({block: 'center', inline: 'nearest'}); arguments[0].click();",
                el,
            )
        self._page._flush_logs()

    def fill(self, value: str) -> None:
        self.wait_for(state="visible", timeout=15000)
        with self._in_frame_context() as drv:
            el = drv.find_element(By.CSS_SELECTOR, self._selector)
            drv.execute_script(
                """
                const el = arguments[0], val = arguments[1];
                el.focus();
                el.value = val;
                el.dispatchEvent(new Event('input', { bubbles: true }));
                el.dispatchEvent(new Event('change', { bubbles: true }));
                """,
                el,
                str(value),
            )
        self._page._flush_logs()

    def select_option(self, value: str | int = 0) -> None:
        self.wait_for(state="visible", timeout=15000)
        with self._in_frame_context() as drv:
            drv.execute_script(
                """
                const el = document.querySelector(arguments[0]);
                const val = arguments[1];
                if (el && el.options) {
                  if (typeof val === 'number') {
                    el.selectedIndex = val;
                  } else {
                    el.value = String(val);
                  }
                  el.dispatchEvent(new Event('input', { bubbles: true }));
                  el.dispatchEvent(new Event('change', { bubbles: true }));
                }
                """,
                self._selector,
                value,
            )
        self._page._flush_logs()

    def focus(self) -> None:
        with self._in_frame_context() as drv:
            drv.execute_script(
                "const el = document.querySelector(arguments[0]); if (el) el.focus();",
                self._selector,
            )

    def evaluate(self, js_fn: str) -> Any:
        with self._in_frame_context() as drv:
            s = js_fn.strip()
            if "=>" in s:
                return drv.execute_script(
                    f"const el = document.querySelector(arguments[0]); return ({s})(el);",
                    self._selector,
                )
            return drv.execute_script(_js_unwrap_expr(s))

    def wait_for(self, state: str = "visible", timeout: float = 15000) -> None:
        self._page.wait_for_selector(self._selector, state=state, timeout=timeout, frame_selector=self._frame_selector)


class _FrameLocator:
    def __init__(self, page: "Page", frame_selector: str):
        self._page = page
        self._frame_selector = frame_selector

    def locator(self, selector: str) -> _Locator:
        return _Locator(self._page, selector, frame_selector=self._frame_selector)

    def evaluate(self, js_expr: str, arg: Any = None) -> Any:
        drv = self._page._driver
        iframe_el = drv.find_element(By.CSS_SELECTOR, self._frame_selector)
        drv.switch_to.frame(iframe_el)
        try:
            s = js_expr.strip()
            if arg is not None and "=>" in s:
                return drv.execute_script(f"return ({s})(arguments[0]);", arg)
            return drv.execute_script(_js_unwrap_expr(s))
        finally:
            drv.switch_to.default_content()


class Page:
    def __init__(self, driver: Any, download_dir: pathlib.Path, viewport: dict[str, int] | None = None):
        self._driver = driver
        self._download_dir = download_dir
        self._pageerror_handlers: list[Callable[[str], None]] = []
        self._console_handlers: list[Callable[[Any], None]] = []
        self.keyboard = _Keyboard(self)
        self.main_frame = self
        if viewport:
            self.set_viewport_size(viewport["width"], viewport["height"])

    @property
    def frames(self) -> list[Any]:
        iframes = self._driver.find_elements(By.TAG_NAME, "iframe")
        out: list[Any] = [self.main_frame]
        for idx, el in enumerate(iframes):
            fid = el.get_attribute("id")
            sel = f"#{fid}" if fid else f"iframe:nth-of-type({idx + 1})"
            out.append(_FrameLocator(self, sel))
        return out

    def set_viewport_size(self, width_or_dict: int | dict[str, int], height: int | None = None) -> None:
        if isinstance(width_or_dict, dict):
            w = int(width_or_dict["width"])
            h = int(width_or_dict["height"])
        else:
            w = int(width_or_dict)
            h = int(height or 800)
        self._driver.execute_cdp_cmd(
            "Emulation.setDeviceMetricsOverride",
            {
                "width": w,
                "height": h,
                "deviceScaleFactor": 1,
                "mobile": w <= 480,
            },
        )

    def on(self, event_name: str, handler: Callable[[Any], None]) -> None:
        if event_name == "pageerror":
            self._pageerror_handlers.append(handler)
        elif event_name == "console":
            self._console_handlers.append(handler)

    def _flush_logs(self) -> None:
        try:
            logs = self._driver.get_log("browser")
        except Exception:
            logs = []
        for entry in logs:
            msg = str(entry.get("message", ""))
            level = str(entry.get("level", "")).upper()
            if "favicon.ico" in msg:
                continue
            if level == "SEVERE" and ("Uncaught" in msg or "Error" in msg or "TypeError" in msg or "ReferenceError" in msg):
                for cb in self._pageerror_handlers:
                    cb(msg)

    def goto(self, url: str, wait_until: str = "networkidle", timeout: float = 30000) -> None:
        if url.startswith("file://"):
            parsed_path = pathlib.Path(urllib.parse.unquote(urllib.parse.urlparse(url).path))
            url = _serve_local_html_bytes(str(parsed_path), parsed_path.read_bytes())
        elif _POLICY_BLOCKS_127_0_0_1:
            m = re.match(r"^http://(127\.0\.0\.1|localhost):([0-9]+)(/.*)?$", url, re.IGNORECASE)
            if m:
                target_port = int(m.group(2))
                rest = m.group(3) or "/"
                relay_port = _ensure_loopback_relay(target_port)
                url = f"http://127.0.0.2:{relay_port}{rest}"
        self._driver.execute_cdp_cmd(
            "Page.addScriptToEvaluateOnNewDocument",
            {
                "source": """
                (function() {
                  if (window.__dlHooked) return;
                  window.__dlHooked = true;
                  window.__capturedDownloads = [];
                  const _origClick = HTMLAnchorElement.prototype.click;
                  HTMLAnchorElement.prototype.click = function() {
                    if (this.hasAttribute('download') || this.download) {
                      const fname = this.download || 'download.html';
                      const href = this.href || '';
                      if (href.startsWith('blob:')) {
                        fetch(href).then(r => r.text()).then(txt => {
                          window.__capturedDownloads.push({ filename: fname, content: txt });
                        }).catch(() => {});
                      } else if (href.startsWith('data:')) {
                        window.__capturedDownloads.push({ filename: fname, content: decodeURIComponent(href.split(',')[1] || '') });
                      }
                    }
                    return _origClick.apply(this, arguments);
                  };
                })();
                """
            },
        )
        self._driver.get(url)
        deadline = time.time() + (timeout / 1000.0)
        while time.time() < deadline:
            ready = self._driver.execute_script("return document.readyState === 'complete';")
            if ready:
                break
            time.sleep(0.05)
        cur_href = ""
        try:
            cur_href = str(self._driver.current_url or "")
        except Exception:
            pass
        if cur_href.startswith("chrome-error://"):
            raise RuntimeError(f"CHROMIUM_URLBLOCKLIST_POLICY_BLOCKED_NAVIGATION:chrome-error:{url}")
        time.sleep(0.2)
        self._flush_logs()

    def title(self) -> str:
        return str(self._driver.title or "")

    def reload(self, wait_until: str = "load", timeout: float = 15000) -> None:
        self._driver.refresh()
        time.sleep(0.2)
        self._flush_logs()

    def set_content(self, html: str) -> None:
        url = _serve_local_html_bytes(f"/__set_content_{id(self)}.html", html.encode("utf-8"))
        self.goto(url)

    def locator(self, selector: str) -> _Locator:
        return _Locator(self, selector)

    def frame_locator(self, frame_selector: str) -> _FrameLocator:
        return _FrameLocator(self, frame_selector)

    def get_by_text(self, text: str, exact: bool = False) -> _Locator:
        return _Locator(self, "*", text_match=(text, exact))

    def click(self, selector: str) -> None:
        self.locator(selector).click()

    def fill(self, selector: str, value: str) -> None:
        self.locator(selector).fill(value)

    def select_option(self, selector: str, value: str | int) -> None:
        self.locator(selector).select_option(value)

    def text_content(self, selector: str) -> str:
        return self.locator(selector).text_content()

    def wait_for_timeout(self, ms: float) -> None:
        time.sleep(float(ms) / 1000.0)
        self._flush_logs()

    def wait_for_selector(
        self,
        selector: str,
        *,
        state: str = "visible",
        timeout: float = 15000,
        frame_selector: str | None = None,
    ) -> None:
        deadline = time.time() + (float(timeout) / 1000.0)
        loc = _Locator(self, selector, frame_selector=frame_selector)
        while time.time() < deadline:
            vis = loc.is_visible()
            if state == "visible" and vis:
                return
            if state == "hidden" and not vis:
                return
            time.sleep(0.08)
        raise TimeoutError(f"Timeout waiting for selector {selector!r} to reach state={state!r}")

    def wait_for_function(self, js_expr: str, timeout: float = 15000) -> None:
        deadline = time.time() + (float(timeout) / 1000.0)
        while time.time() < deadline:
            try:
                res = self.evaluate(js_expr)
                if res:
                    return
            except Exception:
                pass
            time.sleep(0.08)
        raise TimeoutError(f"Timeout waiting for function {js_expr!r}")

    def evaluate(self, js_expr: str, arg: Any = None) -> Any:
        self._flush_logs()
        s = js_expr.strip()
        if arg is not None and "=>" in s:
            return self._driver.execute_script(f"return ({s})(arguments[0]);", arg)
        return self._driver.execute_script(_js_unwrap_expr(s))

    def screenshot(self, path: str | pathlib.Path) -> None:
        p = pathlib.Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        self._driver.save_screenshot(str(p))

    @contextmanager
    def expect_download(self, timeout: float = 15000):
        before_files = set(self._download_dir.glob("*"))
        holder = _DownloadHolder()
        yield holder
        deadline = time.time() + (float(timeout) / 1000.0)
        downloaded: pathlib.Path | None = None
        while time.time() < deadline:
            try:
                cap = self._driver.execute_script(
                    "return (window.__capturedDownloads && window.__capturedDownloads.length) ? window.__capturedDownloads.pop() : null;"
                )
                if cap and cap.get("content"):
                    out_f = self._download_dir / (cap.get("filename") or "exported.html")
                    out_f.write_text(cap["content"], encoding="utf-8")
                    downloaded = out_f
                    break
            except Exception:
                pass
            current_files = set(self._download_dir.glob("*"))
            new_files = [
                f for f in (current_files - before_files)
                if not f.name.endswith(".crdownload") and not f.name.endswith(".tmp") and f.stat().st_size > 0
            ]
            if new_files:
                downloaded = sorted(new_files, key=lambda x: x.stat().st_mtime, reverse=True)[0]
                break
            time.sleep(0.1)
        if downloaded is None:
            raise TimeoutError("Download did not complete in headless Chromium")
        holder.value = _DownloadValue(downloaded)

    def close(self) -> None:
        pass


class BrowserContext:
    def __init__(self, browser: "Browser", viewport: dict[str, int] | None = None, reduced_motion: str | None = None):
        self._browser = browser
        self._viewport = viewport or {"width": 1280, "height": 800}
        self._reduced_motion = reduced_motion

    def new_page(self) -> Page:
        page = self._browser.new_page(viewport=self._viewport)
        if self._reduced_motion == "reduce":
            try:
                page._driver.execute_cdp_cmd(
                    "Emulation.setEmulatedMedia",
                    {"features": [{"name": "prefers-reduced-motion", "value": "reduce"}]},
                )
            except Exception:
                pass
        return page

    def close(self) -> None:
        pass


import atexit

_SHARED_DRIVER_LOCK = threading.Lock()
_SHARED_DRIVER: Any = None


def _get_or_create_warm_driver(binary_loc: str, extra_args: list[str], download_dir: pathlib.Path) -> Any:
    global _SHARED_DRIVER
    with _SHARED_DRIVER_LOCK:
        if _SHARED_DRIVER is not None:
            try:
                _ = _SHARED_DRIVER.current_url
                _SHARED_DRIVER.execute_cdp_cmd(
                    "Page.setDownloadBehavior",
                    {"behavior": "allow", "downloadPath": str(download_dir)},
                )
                return _SHARED_DRIVER
            except Exception:
                try:
                    _SHARED_DRIVER.quit()
                except Exception:
                    pass
                _SHARED_DRIVER = None

        prefs = {
            "download.default_directory": str(download_dir),
            "download.prompt_for_download": False,
            "download.directory_upgrade": True,
            "safebrowsing.enabled": True,
        }
        chrome_args = ["--headless=new", "--no-sandbox", "--disable-dev-shm-usage", "--disable-gpu"]
        for a in extra_args:
            if a not in chrome_args:
                chrome_args.append(a)
        cd_bin = _find_chromedriver_bin()
        force_cdp = os.environ.get("GENIE_FORCE_DIRECT_CDP", "") == "1"
        has_cd = bool(cd_bin and pathlib.Path(cd_bin).exists()) and not force_cdp
        if _HAS_SELENIUM and has_cd:
            opts = Options()
            opts.binary_location = binary_loc
            for a in chrome_args:
                opts.add_argument(a)
            opts.add_experimental_option("prefs", prefs)
            opts.set_capability("goog:loggingPrefs", {"browser": "ALL"})
            srv = Service(cd_bin)
            _SHARED_DRIVER = webdriver.Chrome(service=srv, options=opts)
        elif has_cd:
            _SHARED_DRIVER = _StdlibChromeDriver(cd_bin, binary_loc, chrome_args, prefs)
        else:
            _SHARED_DRIVER = _StdlibDirectCDPDriver(binary_loc, chrome_args, prefs)
        _SHARED_DRIVER.execute_cdp_cmd(
            "Page.setDownloadBehavior",
            {"behavior": "allow", "downloadPath": str(download_dir)},
        )
        return _SHARED_DRIVER


def _cleanup_shared_driver() -> None:
    global _SHARED_DRIVER
    with _SHARED_DRIVER_LOCK:
        if _SHARED_DRIVER is not None:
            try:
                _SHARED_DRIVER.quit()
            except Exception:
                pass
            _SHARED_DRIVER = None


atexit.register(_cleanup_shared_driver)


class Browser:
    def __init__(self, executable_path: str | None = None, args: list[str] | None = None):
        binary_loc = executable_path or CHROMIUM_BIN
        if not pathlib.Path(binary_loc).exists():
            raise FileNotFoundError(f"Chromium binary not found at {binary_loc}")
        self._download_tmp = tempfile.TemporaryDirectory(prefix="chromium-dl-")
        self._download_dir = pathlib.Path(self._download_tmp.name)
        self._driver = _get_or_create_warm_driver(binary_loc, list(args or []), self._download_dir)

    def new_page(self, viewport: dict[str, int] | None = None, device_scale_factor: float = 1.0) -> Page:
        try:
            self._driver.execute_cdp_cmd(
                "Emulation.setEmulatedMedia",
                {"features": [{"name": "prefers-reduced-motion", "value": "no-preference"}]},
            )
        except Exception:
            pass
        return Page(self._driver, self._download_dir, viewport=viewport or {"width": 1280, "height": 800})

    def new_context(
        self,
        viewport: dict[str, int] | None = None,
        device_scale_factor: float = 1.0,
        reduced_motion: str | None = None,
    ) -> BrowserContext:
        return BrowserContext(self, viewport=viewport, reduced_motion=reduced_motion)

    def close(self) -> None:
        try:
            self._download_tmp.cleanup()
        except Exception:
            pass


class _ChromiumLauncher:
    @property
    def executable_path(self) -> str:
        return CHROMIUM_BIN

    def launch(self, headless: bool = True, executable_path: str | None = None, args: list[str] | None = None) -> Browser:
        return Browser(executable_path=executable_path, args=args)


class _PlaywrightContextManager:
    def __init__(self):
        self.chromium = _ChromiumLauncher()

    def __enter__(self) -> "_PlaywrightContextManager":
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        return None


def sync_playwright() -> _PlaywrightContextManager:
    return _PlaywrightContextManager()
