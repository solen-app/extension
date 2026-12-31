"""Playwright 双引擎（Chromium + Firefox）浏览器扩展自动化端到端测试。

实测覆盖：
1. 弹窗未安装/未启动桌面端四态诊断引导（not_installed、app_not_running、
   windows_portable_unregistered、version_outdated 宿主/扩展双向过低）与 ready 就绪通信；
2. Shadow DOM <video> 悬浮操作条（closed Shadow Root 隔离、多清晰度下拉直选发送、
   在线会议域名默认零注入与弹窗手动开启、原生 Fullscreen 100% 隐藏）；
3. 页面链接跨源采集中继、嗅探流清单 streamManifest 内联透传，以及普通窗口站点 Cookie 弹窗确认/回传/撤销。
"""

from __future__ import annotations

import contextlib
import http.server
import json
import os
import socket
import sys
import threading
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

import pytest
from playwright.sync_api import BrowserContext, Page, Route, sync_playwright
from playwright.sync_api import Error as PlaywrightError

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import browser_ext

CHROMIUM_EXT_ID = "pmollacndcnpihhfnhlmakahlehhinhg"
FIREFOX_EXT_ID = "browser-extension@solenapp.org"
FIREFOX_TEST_UUID = "11111111-2222-4333-8444-555555555555"
NATIVE_HOST_NAME = "org.solenapp.solen"
MOCK_HOST_SOURCE = Path(__file__).resolve().parent / "fixtures" / "mock_native_host.py"

HLS_MASTER_PLAYLIST = """#EXTM3U
#EXT-X-VERSION:3
#EXT-X-STREAM-INF:BANDWIDTH=4500000,RESOLUTION=1920x1080
/streams/1080p.m3u8
#EXT-X-STREAM-INF:BANDWIDTH=2200000,RESOLUTION=1280x720
/streams/720p.m3u8
"""

HLS_CHILD_PLAYLIST = """#EXTM3U
#EXT-X-VERSION:3
#EXT-X-TARGETDURATION:4
#EXTINF:4.0,
/streams/seg0.ts
#EXT-X-ENDLIST
"""

WATCH_PAGE_HTML = """<!doctype html>
<html>
  <head>
    <meta charset="utf-8" />
    <title>Solen E2E Video Page</title>
    <style>
      body { margin: 20px; background: #111; color: #eee; height: 1600px; }
      video { width: 640px; height: 360px; display: block; background: #222; }
    </style>
  </head>
  <body>
    <h1 id="video-heading">Demo Lecture</h1>
    <div id="fs-controls">
      <button id="btn-enter-fs" type="button"
        onclick="document.getElementById('player').requestFullscreen()">FS</button>
    </div>
    <video id="player" controls preload="none"></video>
    <div id="links-box">
      <a href="/files/lecture-notes.pdf">Lecture Notes PDF</a>
      <a href="http://127.0.0.1:{cross_port}/files/external-pack.zip">External Archive</a>
    </div>
    <script>
      window.loadHlsMaster = async () => {
        const res = await fetch("/streams/master.m3u8");
        return res.status;
      };
    </script>
  </body>
</html>
"""

FEED_PAGE_HTML = """<!doctype html>
<html>
  <head>
    <meta charset="utf-8" />
    <title>Solen E2E Multi-Video Feed</title>
    <style>
      body { margin: 16px; background: #111; color: #eee; font-family: sans-serif; }
      .card { position: relative; width: 420px; height: 240px; margin-bottom: 18px; }
      .card video { width: 420px; height: 240px; display: block; background: #222; }
      .mask { position: absolute; inset: 0; z-index: 9999; background: rgba(0,0,0,0.01); cursor: pointer; }
    </style>
  </head>
  <body>
    <article class="card" id="card-1">
      <video id="vid-1" preload="none" poster="/thumb/111111111111/poster.jpg"></video>
      <div class="mask" id="mask-1"></div>
    </article>
    <article class="card" id="card-2">
      <video id="vid-2" preload="none" poster="/thumb/222222222222/poster.jpg"></video>
      <div class="mask" id="mask-2"></div>
    </article>
    <article class="card" id="card-link-only">
      <a href="/user/status/9009"><time>5m</time></a>
      <video id="vid-link-only" preload="none"></video>
    </article>
    <div id="spa-slot"></div>
    <script>
      window.loadFeedMedia = async () => {
        await Promise.all([
          fetch("/media/111111111111/master.m3u8"),
          fetch("/media/222222222222/master.m3u8"),
          fetch("/media/tiny-init.mp4"),
          fetch("/media/tiny-range.mp4"),
        ]);
        return true;
      };
      window.appendSpaVideo = async () => {
        const wrap = document.createElement("article");
        wrap.className = "card";
        wrap.id = "card-3";
        const v = document.createElement("video");
        v.id = "vid-3";
        v.preload = "none";
        v.poster = "/thumb/333333333333/poster.jpg";
        wrap.appendChild(v);
        document.getElementById("spa-slot").appendChild(wrap);
        await fetch("/media/333333333333/master.m3u8");
        return true;
      };
    </script>
  </body>
</html>
"""


REDIRECT_DOWNLOAD_HTML = """<!doctype html>
<html>
  <head>
    <meta charset="utf-8" />
    <title>Cross-Origin Anchor Download</title>
  </head>
  <body>
    <button id="btn-js-anchor-download" type="button">Download DMG</button>
    <a id="link-direct-download" href="http://127.0.0.1:{cross_port}/final/Zed-aarch64.dmg">Direct DMG</a>
    <a id="link-cached-301" href="/api/cached-301/Zed-aarch64.dmg">Cached 301 DMG</a>
    <a
      id="link-obs-welcome"
      href="http://127.0.0.1:{cross_port}/final/OBS-Studio.dmg"
      target="_blank"
      rel="noopener"
    >OBS Welcome Download</a>
    <a id="link-meta-refresh" href="/meta-refresh-download" target="_blank">Meta Refresh Download</a>
    <button id="btn-meta-refresh" type="button" onclick="window.open('/meta-refresh-download', '_blank')">
      Button Meta Refresh
    </button>
    <div id="forwardForm"></div>
    <form id="form-post-export" method="POST" action="/api/post-export">
      <button id="btn-post-export" type="submit">POST Export</button>
    </form>
    <script>
      document.getElementById("btn-js-anchor-download").addEventListener("click", () => {
        const a = document.createElement("a");
        a.href = "/api/releases/stable/1.33.0/Zed-aarch64.dmg?";
        a.download = "Zed-aarch64.dmg";
        document.body.appendChild(a);
        a.click();
        document.body.removeChild(a);
      });
      document.getElementById("link-obs-welcome").addEventListener("click", (event) => {
        event.preventDefault();
        const form = document.createElement("form");
        form.action = "/welcome-redirect";
        form.method = "POST";
        form.target = "_blank";
        const input = document.createElement("input");
        input.type = "hidden";
        input.name = "forwardLink";
        input.value = event.currentTarget.getAttribute("href");
        form.appendChild(input);
        const box = document.getElementById("forwardForm");
        box.innerHTML = "";
        box.appendChild(form);
        form.submit();
      });
    </script>
  </body>
</html>
"""


class _RequestCounter:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._counts: dict[str, int] = {}

    def record(self, path: str) -> None:
        with self._lock:
            self._counts[path] = self._counts.get(path, 0) + 1

    def get(self, path: str) -> int:
        with self._lock:
            return self._counts.get(path, 0)


class _LocalTestHandler(http.server.BaseHTTPRequestHandler):
    cross_port: int = 0
    counter: _RequestCounter | None = None

    def log_message(self, format: str, *args: object) -> None:
        return

    def do_GET(self) -> None:
        path = self.path.split("?", 1)[0]
        if self.counter is not None:
            self.counter.record(path)
        if path == "/watch.html":
            body = WATCH_PAGE_HTML.replace("{cross_port}", str(self.cross_port)).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if path == "/streams/master.m3u8":
            body = HLS_MASTER_PLAYLIST.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/vnd.apple.mpegurl")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if path in {"/streams/1080p.m3u8", "/streams/720p.m3u8"}:
            body = HLS_CHILD_PLAYLIST.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/vnd.apple.mpegurl")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if path == "/feed.html":
            body = FEED_PAGE_HTML.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if path in {
            "/media/111111111111/master.m3u8",
            "/media/222222222222/master.m3u8",
            "/media/333333333333/master.m3u8",
        }:
            body = HLS_CHILD_PLAYLIST.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/vnd.apple.mpegurl")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if path == "/media/tiny-init.mp4":
            body = b"\x00" * 749
            self.send_response(200)
            self.send_header("Content-Type", "video/mp4")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if path == "/redirect-download.html":
            body = REDIRECT_DOWNLOAD_HTML.replace("{cross_port}", str(self.cross_port)).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if path == "/welcome":
            cdn = f"http://127.0.0.1:{self.cross_port}/final/OBS-Studio.dmg"
            body = (
                "<!doctype html><html><head><meta charset='utf-8'><title>Welcome</title></head>"
                f"<body><p>Downloading...</p><script>window.location.href = {json.dumps(cdn)};</script></body></html>"
            ).encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if path == "/meta-refresh-download":
            cdn = f"http://127.0.0.1:{self.cross_port}/final/OBS-Studio.dmg"
            body = (
                "<!doctype html><html><head>"
                f"<meta http-equiv='refresh' content='0;url={cdn}'>"
                "</head><body>Redirecting...</body></html>"
            ).encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if path == "/api/cached-301/Zed-aarch64.dmg":
            self.send_response(301)
            self.send_header("Location", f"http://127.0.0.1:{self.cross_port}/final/Zed-aarch64.dmg")
            self.send_header("Cache-Control", "public, max-age=3600")
            self.end_headers()
            return
        if path == "/api/releases/stable/1.33.0/Zed-aarch64.dmg":
            self.send_response(307)
            self.send_header("Location", f"http://127.0.0.1:{self.cross_port}/step2/Zed-aarch64.dmg")
            self.end_headers()
            return
        if path == "/step2/Zed-aarch64.dmg":
            self.send_response(302)
            self.send_header("Location", "/final/Zed-aarch64.dmg")
            self.end_headers()
            return
        if path in {"/final/Zed-aarch64.dmg", "/final/OBS-Studio.dmg"}:
            filename = path.rsplit("/", 1)[-1]
            body = b"\x00" * 2_500_000
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Disposition", f"attachment; filename={filename}")
            cache_ctrl = "no-store" if filename == "OBS-Studio.dmg" else "public, max-age=3600"
            self.send_header("Cache-Control", cache_ctrl)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if path == "/auth-download.html":
            iframe_url = f"http://127.0.0.1:{self.cross_port}/auth/iframe-secret.zip"
            cross_site_url = f"http://localhost:{self.cross_port}/auth/iframe-secret.zip"
            body = (
                "<!doctype html><html><head><meta charset='utf-8'><title>Auth Downloads</title></head><body>"
                "<a id='link-noreferrer-auth' href='/auth/strict-secret.zip'"
                " target='_blank' rel='noopener noreferrer'>NoReferrer Strict Auth</a>"
                f"<a id='link-cross-site-auth' href='{cross_site_url}' target='_blank'>Cross-Site Auth</a>"
                "<button id='btn-iframe-auth' type='button'>Iframe Auth</button>"
                "<script>"
                "document.getElementById('btn-iframe-auth').addEventListener('click', () => {"
                "  const f = document.createElement('iframe');"
                "  f.style.display = 'none';"
                f"  f.src = {json.dumps(iframe_url)};"
                "  document.body.appendChild(f);"
                "});"
                "</script></body></html>"
            ).encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if path == "/auth/strict-secret.zip":
            cookie_hdr = self.headers.get("Cookie", "")
            if "AUTH_STRICT=strict_ok_99" not in cookie_hdr:
                self.send_response(401)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            body = b"SOLEN-AUTH-STRICT-" + (b"X" * 2_500_000)
            self.send_response(200)
            self.send_header("Content-Type", "application/zip")
            self.send_header("Content-Disposition", "attachment; filename=strict-secret.zip")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if path == "/auth/iframe-secret.zip":
            cookie_hdr = self.headers.get("Cookie", "")
            if "IFRAME_SID=frame_ok_77" not in cookie_hdr:
                self.send_response(401)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            body = b"SOLEN-AUTH-IFRAME-" + (b"Y" * 2_500_000)
            self.send_response(200)
            self.send_header("Content-Type", "application/zip")
            self.send_header("Content-Disposition", "attachment; filename=iframe-secret.zip")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if path == "/auth/basic-secret.zip":
            auth_hdr = self.headers.get("Authorization", "")
            if auth_hdr != "Basic c29sZW46c2VjcmV0":
                self.send_response(401)
                self.send_header("WWW-Authenticate", 'Basic realm="SolenTest"')
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            body = b"SOLEN-AUTH-BASIC-" + (b"Z" * 2_500_000)
            self.send_response(200)
            self.send_header("Content-Type", "application/zip")
            self.send_header("Content-Disposition", "attachment; filename=basic-secret.zip")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if path == "/media/tiny-range.mp4":
            body = b"\x00" * 825
            self.send_response(206)
            self.send_header("Content-Type", "video/mp4")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Content-Range", "bytes 0-824/825")
            self.end_headers()
            self.wfile.write(body)
            return
        body = b"ok"
        self.send_response(200)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self) -> None:
        path = self.path.split("?", 1)[0]
        if self.counter is not None:
            self.counter.record(f"POST:{path}")
        content_len = int(self.headers.get("Content-Length", "0") or "0")
        if content_len > 0:
            _ = self.rfile.read(content_len)
        if path == "/api/post-export":
            self.send_response(303)
            self.send_header("Location", f"http://127.0.0.1:{self.cross_port}/step2/Zed-aarch64.dmg")
            self.end_headers()
            return
        if path == "/welcome-redirect":
            self.send_response(302)
            self.send_header("Location", "/welcome")
            self.end_headers()
            return
        self.send_response(404)
        self.end_headers()


@dataclass(frozen=True)
class LocalMediaServers:
    origin_port: int
    cross_port: int
    counter: _RequestCounter

    @property
    def watch_url(self) -> str:
        return f"http://127.0.0.1:{self.origin_port}/watch.html"

    @property
    def origin_base(self) -> str:
        return f"http://127.0.0.1:{self.origin_port}"

    def wait_path_hits(self, path: str, minimum: int, timeout_sec: float = 5.0) -> None:
        deadline = time.monotonic() + timeout_sec
        while time.monotonic() < deadline:
            if self.counter.get(path) >= minimum:
                return
            time.sleep(0.05)
        raise AssertionError(f"Expected >= {minimum} requests to {path}, got {self.counter.get(path)}")


@pytest.fixture(scope="module")
def built_extensions(tmp_path_factory: pytest.TempPathFactory) -> Path:
    out_dir = tmp_path_factory.mktemp("ext_build") / "dist"
    browser_ext.build_extension(out_dir)
    return out_dir


@pytest.fixture(scope="module")
def media_servers() -> Iterator[LocalMediaServers]:
    counter = _RequestCounter()

    class _CrossHandler(_LocalTestHandler):
        pass

    _CrossHandler.counter = counter
    cross_srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _CrossHandler)
    cross_port = int(cross_srv.server_address[1])

    class _MainHandler(_LocalTestHandler):
        pass

    _MainHandler.cross_port = cross_port
    _MainHandler.counter = counter
    main_srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _MainHandler)
    origin_port = int(main_srv.server_address[1])

    t1 = threading.Thread(target=main_srv.serve_forever, daemon=True)
    t2 = threading.Thread(target=cross_srv.serve_forever, daemon=True)
    t1.start()
    t2.start()
    try:
        yield LocalMediaServers(origin_port=origin_port, cross_port=cross_port, counter=counter)
    finally:
        main_srv.shutdown()
        cross_srv.shutdown()
        main_srv.server_close()
        cross_srv.server_close()


class PopupDriver(Protocol):
    """跨引擎扩展弹窗操作接口（Chromium 走 Playwright Page，Firefox 走 DevTools RDP 隐藏扩展视图）。"""

    def wait_for_selector(
        self,
        selector: str,
        *,
        state: str = "attached",
        timeout_ms: int = 6000,
    ) -> None: ...

    def click(self, selector: str) -> None: ...

    def inner_text(self, selector: str) -> str: ...

    def is_disabled(self, selector: str) -> bool: ...

    def is_visible(self, selector: str) -> bool: ...

    def has_class(self, selector: str, class_name: str) -> bool: ...

    def evaluate(self, fn_source: str, arg: Any = None) -> Any: ...

    def close(self) -> None: ...


class _ChromiumPopupDriver:
    def __init__(self, page: Page) -> None:
        self._page = page

    def wait_for_selector(
        self,
        selector: str,
        *,
        state: str = "attached",
        timeout_ms: int = 6000,
    ) -> None:
        if state == "attached":
            self._page.wait_for_selector(selector, state="attached", timeout=timeout_ms)
        elif state == "detached":
            self._page.wait_for_selector(selector, state="detached", timeout=timeout_ms)
        else:
            self._page.wait_for_selector(selector, state="visible", timeout=timeout_ms)

    def click(self, selector: str) -> None:
        self._page.locator(selector).first.click()

    def inner_text(self, selector: str) -> str:
        return self._page.locator(selector).first.inner_text()

    def is_disabled(self, selector: str) -> bool:
        return self._page.locator(selector).first.is_disabled()

    def is_visible(self, selector: str) -> bool:
        return self._page.locator(selector).first.is_visible()

    def has_class(self, selector: str, class_name: str) -> bool:
        return bool(
            self._page.locator(selector).first.evaluate(
                "(el, cls) => el.classList.contains(cls)",
                class_name,
            )
        )

    def evaluate(self, fn_source: str, arg: Any = None) -> Any:
        if arg is None:
            return self._page.evaluate(fn_source)
        return self._page.evaluate(fn_source, arg)

    def close(self) -> None:
        self._page.close()


class _FirefoxRdpClient:
    """Firefox Remote Debugging Protocol 客户端，用于进程内隔离 NativeManifests 与驱动 moz-extension 弹窗。"""

    def __init__(self, port: int) -> None:
        conn: socket.socket | None = None
        for _ in range(50):
            try:
                conn = socket.create_connection(("127.0.0.1", port), timeout=2.0)
                break
            except OSError:
                time.sleep(0.1)
        if conn is None:
            raise RuntimeError(f"Could not connect to Firefox RDP server on port {port}")
        self._sock = conn
        self._buf = b""
        self.events: list[dict[str, Any]] = []
        self._counter = 0
        # 读取初始 root 问候包
        _ = self._recv_one(timeout_sec=5.0)

    def close(self) -> None:
        with contextlib.suppress(OSError):
            self._sock.close()

    def _send_raw(self, payload: dict[str, Any]) -> None:
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self._sock.sendall(f"{len(raw)}:".encode("ascii") + raw)

    def _recv_one(self, timeout_sec: float = 10.0) -> dict[str, Any]:
        self._sock.settimeout(timeout_sec)
        while b":" not in self._buf:
            chunk = self._sock.recv(4096)
            if not chunk:
                raise RuntimeError("Unexpected EOF from Firefox RDP server")
            self._buf += chunk
        sep = self._buf.index(b":")
        length = int(self._buf[:sep])
        body = self._buf[sep + 1 :]
        while len(body) < length:
            chunk = self._sock.recv(length - len(body))
            if not chunk:
                raise RuntimeError("Truncated Firefox RDP packet")
            body += chunk
        self._buf = body[length:]
        parsed = json.loads(body[:length].decode("utf-8"))
        if not isinstance(parsed, dict):
            raise RuntimeError("Firefox RDP packet must be a JSON object")
        return parsed

    def request(self, payload: dict[str, Any], timeout_sec: float = 10.0) -> dict[str, Any]:
        target = str(payload["to"])
        self._send_raw(payload)
        deadline = time.monotonic() + timeout_sec
        while time.monotonic() < deadline:
            remaining = max(0.1, deadline - time.monotonic())
            pkt = self._recv_one(timeout_sec=remaining)
            if pkt.get("from") == target and "type" not in pkt:
                if "error" in pkt:
                    raise RuntimeError(f"Firefox RDP error for {payload}: {pkt}")
                return pkt
            self.events.append(pkt)
        raise TimeoutError(f"Timed out waiting for Firefox RDP reply to {payload}")

    def wait_event(
        self,
        predicate: Callable[[dict[str, Any]], bool],
        timeout_sec: float = 10.0,
    ) -> dict[str, Any]:
        for idx, queued in enumerate(self.events):
            if predicate(queued):
                return self.events.pop(idx)
        deadline = time.monotonic() + timeout_sec
        while time.monotonic() < deadline:
            remaining = max(0.1, deadline - time.monotonic())
            pkt = self._recv_one(timeout_sec=remaining)
            if predicate(pkt):
                return pkt
            self.events.append(pkt)
        raise TimeoutError("Timed out waiting for Firefox RDP event")

    def _unwrap_grip(self, val: Any) -> Any:
        if isinstance(val, dict):
            gtype = val.get("type")
            if gtype in {"undefined", "null"}:
                return None
            if gtype == "longString":
                actor = str(val["actor"])
                length = int(val["length"])
                sub = self.request({"to": actor, "type": "substring", "start": 0, "end": length})
                return str(sub.get("substring", ""))
        return val

    def _eval_raw(self, console_actor: str, code: str, timeout_sec: float = 10.0) -> Any:
        req_reply = self.request(
            {"to": console_actor, "type": "evaluateJSAsync", "text": code},
            timeout_sec=timeout_sec,
        )
        result_id = str(req_reply["resultID"])
        evt = self.wait_event(
            lambda e: (
                e.get("from") == console_actor
                and e.get("type") == "evaluationResult"
                and e.get("resultID") == result_id
            ),
            timeout_sec=timeout_sec,
        )
        if evt.get("hasException") or evt.get("topLevelAwaitRejected"):
            raise RuntimeError(f"Firefox JS evaluation failed: {evt.get('exceptionMessage') or evt}")
        return self._unwrap_grip(evt.get("result"))

    def eval_fn(
        self,
        console_actor: str,
        fn_source: str,
        arg: Any = None,
        timeout_sec: float = 10.0,
    ) -> Any:
        self._counter += 1
        task_id = f"solen_rdp_{self._counter}"
        arg_json = json.dumps(arg, ensure_ascii=False)
        start_script = (
            "(() => {\n"
            "  const store = globalThis.__solenRdpStore || (globalThis.__solenRdpStore = new Map());\n"
            f"  const id = {json.dumps(task_id)};\n"
            "  store.set(id, { done: false, ok: false, json: 'null', err: '' });\n"
            f"  const fn = ({fn_source});\n"
            f"  const input = {arg_json};\n"
            "  Promise.resolve()\n"
            "    .then(() => fn(input))\n"
            "    .then(\n"
            "      (val) => {\n"
            "        store.set(id, {\n"
            "          done: true,\n"
            "          ok: true,\n"
            "          json: JSON.stringify(val === undefined ? null : val),\n"
            "          err: '',\n"
            "        });\n"
            "      },\n"
            "      (err) => {\n"
            "        store.set(id, {\n"
            "          done: true,\n"
            "          ok: false,\n"
            "          json: 'null',\n"
            "          err: err && err.stack ? String(err.stack) : String(err),\n"
            "        });\n"
            "      },\n"
            "    );\n"
            "  return id;\n"
            "})()"
        )
        _ = self._eval_raw(console_actor, start_script, timeout_sec=timeout_sec)

        poll_script = (
            "(() => {\n"
            "  const store = globalThis.__solenRdpStore;\n"
            f"  const rec = store ? store.get({json.dumps(task_id)}) : null;\n"
            "  if (!rec || !rec.done) return null;\n"
            f"  store.delete({json.dumps(task_id)});\n"
            "  return JSON.stringify(rec);\n"
            "})()"
        )
        deadline = time.monotonic() + timeout_sec
        while time.monotonic() < deadline:
            raw_res = self._eval_raw(console_actor, poll_script, timeout_sec=timeout_sec)
            if isinstance(raw_res, str):
                outcome = json.loads(raw_res)
                if not outcome.get("ok"):
                    raise RuntimeError(f"Firefox async evaluation error: {outcome.get('err')}")
                return json.loads(str(outcome.get("json", "null")))
            time.sleep(0.04)
        raise TimeoutError(f"Timed out awaiting Firefox async JS result for {fn_source[:80]}")


class _FirefoxPopupDriver:
    def __init__(
        self,
        rdp: _FirefoxRdpClient,
        parent_console: str,
        popup_console: str,
        holder_id: str,
    ) -> None:
        self._rdp = rdp
        self._parent_console = parent_console
        self._console = popup_console
        self._holder_id = holder_id

    def wait_for_selector(
        self,
        selector: str,
        *,
        state: str = "attached",
        timeout_ms: int = 6000,
    ) -> None:
        deadline = time.monotonic() + (timeout_ms / 1000.0)
        while time.monotonic() < deadline:
            matched = bool(
                self._rdp.eval_fn(
                    self._console,
                    """({ sel, st }) => {
                        const el = document.querySelector(sel);
                        if (st === "detached") return !el;
                        if (!el) return false;
                        if (st === "attached") return true;
                        const style = window.getComputedStyle(el);
                        return (
                            style.display !== "none" &&
                            style.visibility !== "hidden" &&
                            !el.closest(".hidden")
                        );
                    }""",
                    {"sel": selector, "st": state},
                )
            )
            if matched:
                return
            time.sleep(0.05)
        raise AssertionError(f"Firefox popup timed out waiting for selector {selector!r} ({state})")

    def click(self, selector: str) -> None:
        self.wait_for_selector(selector, state="attached", timeout_ms=5000)
        self._rdp.eval_fn(
            self._console,
            """(sel) => {
                const el = document.querySelector(sel);
                if (!el) throw new Error("Missing element: " + sel);
                el.click();
                return true;
            }""",
            selector,
        )

    def inner_text(self, selector: str) -> str:
        val = self._rdp.eval_fn(
            self._console,
            """(sel) => {
                const el = document.querySelector(sel);
                return el ? String(el.innerText || el.textContent || "") : "";
            }""",
            selector,
        )
        return str(val or "")

    def is_disabled(self, selector: str) -> bool:
        return bool(
            self._rdp.eval_fn(
                self._console,
                """(sel) => {
                    const el = document.querySelector(sel);
                    return Boolean(el && el.disabled);
                }""",
                selector,
            )
        )

    def is_visible(self, selector: str) -> bool:
        return bool(
            self._rdp.eval_fn(
                self._console,
                """(sel) => {
                    const el = document.querySelector(sel);
                    if (!el) return false;
                    const style = window.getComputedStyle(el);
                    return (
                        style.display !== "none" &&
                        style.visibility !== "hidden" &&
                        !el.closest(".hidden")
                    );
                }""",
                selector,
            )
        )

    def has_class(self, selector: str, class_name: str) -> bool:
        return bool(
            self._rdp.eval_fn(
                self._console,
                "({ sel, cls }) => Boolean(document.querySelector(sel)?.classList.contains(cls))",
                {"sel": selector, "cls": class_name},
            )
        )

    def evaluate(self, fn_source: str, arg: Any = None) -> Any:
        return self._rdp.eval_fn(self._console, fn_source, arg)

    def close(self) -> None:
        with contextlib.suppress(Exception):
            self._rdp.eval_fn(
                self._parent_console,
                """(id) => {
                    const map = globalThis.__solenPopupBrowsers;
                    const node = map ? map.get(id) : null;
                    if (node) {
                        node.remove();
                        map.delete(id);
                    }
                    return true;
                }""",
                self._holder_id,
            )


def _write_native_manifests(
    engine: str,
    manifest_paths: list[Path],
    launcher_script: Path,
) -> None:
    for mpath in manifest_paths:
        mpath.parent.mkdir(parents=True, exist_ok=True)
        if engine == "chromium":
            body: dict[str, Any] = {
                "name": NATIVE_HOST_NAME,
                "description": "Solen E2E Mock Host",
                "path": str(launcher_script),
                "type": "stdio",
                "allowed_origins": [f"chrome-extension://{CHROMIUM_EXT_ID}/"],
            }
        else:
            body = {
                "name": NATIVE_HOST_NAME,
                "description": "Solen E2E Mock Host",
                "path": str(launcher_script),
                "type": "stdio",
                "allowed_extensions": [FIREFOX_EXT_ID],
            }
        mpath.write_text(json.dumps(body), encoding="utf-8")


@dataclass
class ExtensionHarness:
    engine: str
    context: BrowserContext
    popup_url: str
    config_file: Path
    log_file: Path
    manifest_paths: list[Path]
    launcher_script: Path
    ff_rdp: _FirefoxRdpClient | None = None
    ff_parent_console: str = ""
    _popup_seq: int = 0

    def open_popup(self) -> PopupDriver:
        self._popup_seq += 1
        target_url = f"{self.popup_url}?e2e={self._popup_seq}"
        if self.engine == "chromium":
            page = self.context.new_page()
            page.goto(target_url)
            return _ChromiumPopupDriver(page)

        assert self.ff_rdp is not None
        holder_id = f"popup_holder_{self._popup_seq}"
        self.ff_rdp.eval_fn(
            self.ff_parent_console,
            """async ({ addonId, url, holderId }) => {
                const { ExtensionParent } = ChromeUtils.importESModule(
                    "resource://gre/modules/ExtensionParent.sys.mjs"
                );
                const ext = ExtensionParent.GlobalManager.getExtension(addonId);
                if (!ext) throw new Error("Extension not active: " + addonId);
                const browser = await ExtensionParent.DebugUtils.hiddenXULWindow.createBrowserElement({
                    "webextension-addon-debug-target": addonId,
                    remote: ext.remote ? "true" : null,
                    remoteType: ext.remoteType,
                    initialBrowsingContextGroupId: ext.browsingContextGroupId,
                });
                browser.style.width = "400px";
                browser.style.height = "580px";
                const map = globalThis.__solenPopupBrowsers || (globalThis.__solenPopupBrowsers = new Map());
                map.set(holderId, browser);
                browser.setAttribute("src", url);
                return true;
            }""",
            {"addonId": FIREFOX_EXT_ID, "url": target_url, "holderId": holder_id},
        )
        target_evt = self.ff_rdp.wait_event(
            lambda e: (
                e.get("type") == "target-available-form" and str(e.get("target", {}).get("url", "")) == target_url
            ),
            timeout_sec=10.0,
        )
        popup_console = str(target_evt["target"]["consoleActor"])
        # 等待弹窗 DOM 与模块脚本初始化完毕
        deadline = time.monotonic() + 6.0
        while time.monotonic() < deadline:
            ready = bool(
                self.ff_rdp.eval_fn(
                    popup_console,
                    "() => document.readyState === 'complete' && Boolean(document.getElementById('status-card'))",
                )
            )
            if ready:
                break
            time.sleep(0.05)
        return _FirefoxPopupDriver(self.ff_rdp, self.ff_parent_console, popup_console, holder_id)

    def write_host_config(self, config: dict[str, Any]) -> None:
        self.config_file.write_text(json.dumps(config, ensure_ascii=False), encoding="utf-8")

    def install_native_manifest(self) -> None:
        _write_native_manifests(self.engine, self.manifest_paths, self.launcher_script)

    def remove_native_manifest(self) -> None:
        for mpath in self.manifest_paths:
            if mpath.exists():
                mpath.unlink()

    def clear_host_log(self) -> None:
        if self.log_file.exists():
            self.log_file.unlink()

    def read_host_requests(self) -> list[dict[str, Any]]:
        if not self.log_file.is_file():
            return []
        entries: list[dict[str, Any]] = []
        for line in self.log_file.read_text(encoding="utf-8").splitlines():
            stripped = line.strip()
            if not stripped:
                continue
            parsed = json.loads(stripped)
            if isinstance(parsed, dict):
                entries.append(parsed)
        return entries

    def wait_for_host_request(
        self,
        predicate: Callable[[dict[str, Any]], bool],
        timeout_sec: float = 6.0,
    ) -> dict[str, Any]:
        deadline = time.monotonic() + timeout_sec
        while time.monotonic() < deadline:
            for item in self.read_host_requests():
                if predicate(item):
                    return item
            time.sleep(0.05)
        raise AssertionError(f"Timed out waiting for host request; got: {self.read_host_requests()}")


def _pick_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@contextlib.contextmanager
def launch_extension_harness(
    engine: str,
    built_dir: Path,
    work_dir: Path,
    *,
    install_manifest: bool = True,
    initial_config: dict[str, Any] | None = None,
) -> Iterator[ExtensionHarness]:
    isolated_home = (work_dir / "home").resolve()
    isolated_home.mkdir(parents=True, exist_ok=True)
    profile_dir = (work_dir / f"{engine}_profile").resolve()
    profile_dir.mkdir(parents=True, exist_ok=True)
    ff_nm_root = (work_dir / "ff_nm_root").resolve()
    ff_nm_root.mkdir(parents=True, exist_ok=True)

    config_file = (work_dir / "host_config.json").resolve()
    log_file = (work_dir / "host_requests.jsonl").resolve()
    config_file.write_text(
        json.dumps(initial_config or {"mode": "ready"}, ensure_ascii=False),
        encoding="utf-8",
    )

    launcher_script = (work_dir / "run_mock_host.py").resolve()
    launcher_script.write_text(
        f"#!{sys.executable}\n"
        "import os, runpy\n"
        f"os.environ['SOLEN_MOCK_HOST_CONFIG'] = {json.dumps(str(config_file))}\n"
        f"os.environ['SOLEN_MOCK_HOST_LOG'] = {json.dumps(str(log_file))}\n"
        f"runpy.run_path({json.dumps(str(MOCK_HOST_SOURCE))}, run_name='__main__')\n",
        encoding="utf-8",
    )
    launcher_script.chmod(0o755)

    if engine == "chromium":
        manifest_paths = [
            profile_dir / "NativeMessagingHosts" / f"{NATIVE_HOST_NAME}.json",
            isolated_home / ".config" / "chromium" / "NativeMessagingHosts" / f"{NATIVE_HOST_NAME}.json",
            isolated_home / ".config" / "google-chrome" / "NativeMessagingHosts" / f"{NATIVE_HOST_NAME}.json",
        ]
        popup_url = f"chrome-extension://{CHROMIUM_EXT_ID}/popup/popup.html"
    else:
        # 同时写入 Linux (native-messaging-hosts) 与 macOS (NativeMessagingHosts) 子目录，
        # 配合父进程 NativeManifests._lookup 覆写实现双端 100% 进程内隔离，绝不触碰本机真实目录。
        manifest_paths = [
            ff_nm_root / "native-messaging-hosts" / f"{NATIVE_HOST_NAME}.json",
            ff_nm_root / "NativeMessagingHosts" / f"{NATIVE_HOST_NAME}.json",
        ]
        popup_url = f"moz-extension://{FIREFOX_TEST_UUID}/popup/popup.html"

    ff_rdp: _FirefoxRdpClient | None = None
    ff_parent_console = ""

    with sync_playwright() as p:
        env: dict[str, str | float | bool] = {
            **os.environ,
            "HOME": str(isolated_home),
            "XDG_CONFIG_HOME": str(isolated_home / ".config"),
        }
        if engine == "chromium":
            c_ext_dir = (built_dir / "chromium").resolve()
            if install_manifest:
                _write_native_manifests(engine, manifest_paths, launcher_script)
            context = p.chromium.launch_persistent_context(
                str(profile_dir),
                channel="chromium",
                headless=True,
                env=env,
                args=[
                    f"--disable-extensions-except={c_ext_dir}",
                    f"--load-extension={c_ext_dir}",
                ],
            )
            if not context.service_workers:
                context.wait_for_event("serviceworker", timeout=8000)
        else:
            f_ext_dir = (built_dir / "firefox").resolve()
            rdp_port = _pick_free_port()
            if install_manifest:
                _write_native_manifests(engine, manifest_paths, launcher_script)
            try:
                context = p.firefox.launch_persistent_context(
                    str(profile_dir),
                    headless=True,
                    env=env,
                    args=["--start-debugger-server", str(rdp_port)],
                    firefox_user_prefs={
                        "devtools.chrome.enabled": True,
                        "devtools.debugger.remote-enabled": True,
                        "devtools.debugger.prompt-connection": False,
                        "extensions.webextensions.uuids": json.dumps({FIREFOX_EXT_ID: FIREFOX_TEST_UUID}),
                    },
                )
            except PlaywrightError as exc:
                if (
                    sys.platform == "darwin"
                    and not os.environ.get("CI")
                    and "Could not find profile folder" in str(exc)
                ):
                    pytest.skip("macOS sandbox restricts Firefox Cocoa NSApplicationSupportDirectory")
                raise

            ff_rdp = _FirefoxRdpClient(rdp_port)
            root_reply = ff_rdp.request({"to": "root", "type": "getRoot"})
            addons_actor = str(root_reply["addonsActor"])

            proc_desc = str(ff_rdp.request({"to": "root", "type": "getProcess", "id": 0})["processDescriptor"]["actor"])
            proc_target = ff_rdp.request({"to": proc_desc, "type": "getTarget"})
            proc_form = proc_target.get("process") or proc_target
            ff_parent_console = str(proc_form["consoleActor"])

            # 在安装扩展前先将 NativeManifests 查找目录严格锁定至隔离临时目录 ff_nm_root
            ff_rdp.eval_fn(
                ff_parent_console,
                """async (nmRoot) => {
                    const { NativeManifests } = ChromeUtils.importESModule(
                        "resource://gre/modules/NativeManifests.sys.mjs"
                    );
                    await NativeManifests.init();
                    NativeManifests._lookup = (type, name, ctx) =>
                        NativeManifests._tryPaths(type, name, [nmRoot], ctx);
                    return true;
                }""",
                str(ff_nm_root),
            )

            ff_rdp.request(
                {
                    "to": addons_actor,
                    "type": "installTemporaryAddon",
                    "addonPath": str(f_ext_dir),
                    "openDevTools": False,
                }
            )
            addons_list = ff_rdp.request({"to": "root", "type": "listAddons"}).get("addons", [])
            addon_desc = next(
                (str(a["actor"]) for a in addons_list if a.get("id") == FIREFOX_EXT_ID),
                "",
            )
            if not addon_desc:
                raise RuntimeError(f"Installed addon {FIREFOX_EXT_ID} not found in listAddons")
            watcher_reply = ff_rdp.request(
                {
                    "to": addon_desc,
                    "type": "getWatcher",
                    "isServerTargetSwitchingEnabled": True,
                }
            )
            watcher_actor = str(watcher_reply["actor"])
            ff_rdp.request({"to": watcher_actor, "type": "watchTargets", "targetType": "frame"})

        def _intercept_official_site(route: Route) -> None:
            route.fulfill(
                status=200,
                content_type="text/html; charset=utf-8",
                body="<!doctype html><title>Solen Official Mock</title><h1>Solen Download</h1>",
            )

        context.route("https://solenapp.org/**", _intercept_official_site)

        harness = ExtensionHarness(
            engine=engine,
            context=context,
            popup_url=popup_url,
            config_file=config_file,
            log_file=log_file,
            manifest_paths=manifest_paths,
            launcher_script=launcher_script,
            ff_rdp=ff_rdp,
            ff_parent_console=ff_parent_console,
        )
        try:
            yield harness
        finally:
            if ff_rdp is not None:
                ff_rdp.close()
            context.close()


def _pump_playwright_loop(context: BrowserContext, delay_ms: float = 50.0) -> None:
    if context.pages:
        context.pages[0].wait_for_timeout(delay_ms)
    else:
        page = context.new_page()
        page.wait_for_timeout(delay_ms)


def _wait_and_close_opened_official_tab(
    harness: ExtensionHarness,
    popup: PopupDriver,
    needle: str,
) -> str:
    deadline = time.monotonic() + 8.0
    while time.monotonic() < deadline:
        # 转动 Playwright 事件循环以派发 context.route("https://solenapp.org/**") 的 fulfill 响应
        _pump_playwright_loop(harness.context, 50.0)
        matched: str | None = popup.evaluate(
            """async (sub) => {
                const api = typeof browser !== "undefined" ? browser : chrome;
                const tabs = await api.tabs.query({});
                for (const t of tabs) {
                    const candidate = t.url || t.pendingUrl || "";
                    if (candidate.includes(sub)) {
                        await api.tabs.remove(t.id);
                        return candidate;
                    }
                }
                return null;
            }""",
            needle,
        )
        if matched:
            _pump_playwright_loop(harness.context, 20.0)
            return matched
    raise AssertionError(f"Expected official tab matching {needle!r} was not opened")


@pytest.mark.parametrize("engine", ["chromium", "firefox"])
def test_popup_four_onboarding_states_and_ready_transition(
    engine: str,
    built_extensions: Path,
    tmp_path: Path,
) -> None:
    """实测弹窗未就绪四态引导（未安装、未运行、版本双向过旧、启动异常）与就绪切换。"""
    with launch_extension_harness(
        engine,
        built_extensions,
        tmp_path,
        install_manifest=False,
    ) as harness:
        popup = harness.open_popup()

        # 1. 未安装态 not_installed：显示平台直达下载与官网下载页按钮，打开设置禁用
        popup.wait_for_selector("#status-card[data-onboarding-state='not_installed']", timeout_ms=6000)
        assert popup.is_disabled("#btn-settings")
        assert not popup.has_class("#onboarding-guide", "hidden")

        popup.click("#btn-guide-primary")
        opened_dl_url = _wait_and_close_opened_official_tab(
            harness,
            popup,
            "https://solenapp.org/dl/",
        )
        assert opened_dl_url.startswith("https://solenapp.org/dl/")

        # 2. 已安装但桌面端未运行 app_not_running
        harness.write_host_config({"mode": "app_not_running", "hostVersion": "0.8.0"})
        harness.install_native_manifest()
        popup.click("#btn-refresh")
        popup.wait_for_selector("#status-card[data-onboarding-state='app_not_running']", timeout_ms=6000)
        assert "0.8.0" in popup.inner_text("#status-title")
        assert popup.is_disabled("#btn-settings")

        # 3. 桌面端或扩展版本低于最低兼容线 version_outdated（宿主过低 -> 扩展过低）
        harness.write_host_config({"mode": "host_outdated", "hostVersion": "0.6.5"})
        popup.click("#btn-guide-primary")
        popup.wait_for_selector(
            "#status-card[data-onboarding-state='version_outdated'][data-outdated-side='host']",
            timeout_ms=6000,
        )
        assert "v0.6.5" in popup.inner_text("#status-detail")
        assert popup.is_disabled("#btn-settings")

        harness.write_host_config(
            {"mode": "extension_outdated", "hostVersion": "9.2.0", "minExtensionVersion": "9.0.0"}
        )
        popup.click("#btn-guide-secondary")
        popup.wait_for_selector(
            "#status-card[data-onboarding-state='version_outdated'][data-outdated-side='extension']",
            timeout_ms=6000,
        )
        assert "v9.0.0" in popup.inner_text("#status-detail")
        expected_slug = "firefox" if engine == "firefox" else "chrome"
        popup.click("#btn-guide-primary")
        opened_ext_url = _wait_and_close_opened_official_tab(
            harness,
            popup,
            f"/extensions/{expected_slug}",
        )
        assert opened_ext_url.startswith("https://solenapp.org/")

        # 4. 宿主进程异常退出（crash_on_start）恢复为 ready 就绪态后可正常打开桌面端设置
        harness.write_host_config({"mode": "crash_on_start"})
        popup.click("#btn-refresh")
        popup.wait_for_selector("#status-card[data-onboarding-state='not_installed']", timeout_ms=6000)

        harness.write_host_config({"mode": "ready", "hostVersion": "0.8.0"})
        popup.click("#btn-refresh")
        popup.wait_for_selector("#status-card[data-onboarding-state='ready']", timeout_ms=6000)
        assert not popup.is_disabled("#btn-settings")
        assert popup.has_class("#onboarding-guide", "hidden")

        harness.clear_host_log()
        popup.click("#btn-settings")
        open_req = harness.wait_for_host_request(lambda m: m.get("type") == "open_app")
        assert open_req.get("section") == "browser"
        popup.close()


@pytest.mark.parametrize("engine", ["chromium", "firefox"])
def test_popup_windows_portable_guide_toggle(
    engine: str,
    built_extensions: Path,
    tmp_path: Path,
) -> None:
    """实测 Windows 平台下未安装视图与便携版首次注册指引（windows_portable_unregistered）的完整交互切换。"""
    with launch_extension_harness(
        engine,
        built_extensions,
        tmp_path,
        install_manifest=False,
    ) as harness:
        popup = harness.open_popup()
        popup.wait_for_selector("#status-card[data-onboarding-state='not_installed']", timeout_ms=6000)

        popup.evaluate(
            """() => {
                const rt = (typeof browser !== "undefined" ? browser : chrome).runtime;
                const orig = rt.sendMessage.bind(rt);
                if (typeof browser !== "undefined") {
                    rt.sendMessage = async (payload) => {
                        const res = await orig(payload);
                        if (payload && payload.type === "popup_state" && res) {
                            return { ...res, platformOs: "win" };
                        }
                        return res;
                    };
                } else {
                    rt.sendMessage = (payload, cb) => {
                        orig(payload, (res) => {
                            if (payload && payload.type === "popup_state" && res) {
                                cb({ ...res, platformOs: "win" });
                            } else {
                                cb(res);
                            }
                        });
                    };
                }
            }"""
        )
        popup.click("#btn-refresh")
        popup.wait_for_selector("#btn-guide-switch-portable:not(.hidden)", timeout_ms=4000)
        assert "Windows" in popup.inner_text("#btn-guide-primary")
        assert popup.is_visible("#btn-guide-switch-portable")

        # 点击切换至 Windows 便携版首次注册步骤
        popup.click("#btn-guide-switch-portable")
        popup.wait_for_selector(
            "#status-card[data-onboarding-state='windows_portable_unregistered']",
            timeout_ms=4000,
        )
        assert "solen.exe" in popup.inner_text("#status-detail")

        # 点击切回常规安装包下载视图
        popup.click("#btn-guide-switch-portable")
        popup.wait_for_selector("#status-card[data-onboarding-state='not_installed']", timeout_ms=4000)
        popup.close()


@pytest.mark.parametrize("engine", ["chromium", "firefox"])
def test_video_overlay_quality_silent_domains_and_fullscreen(
    engine: str,
    built_extensions: Path,
    media_servers: LocalMediaServers,
    tmp_path: Path,
) -> None:
    """实测 closed Shadow DOM 视频悬浮条、多清晰度直选通信、会议域名默认静默与原生全屏 100% 隐藏。"""
    with launch_extension_harness(
        engine,
        built_extensions,
        tmp_path,
        install_manifest=True,
        initial_config={"mode": "ready", "hostVersion": "0.8.0"},
    ) as harness:
        # 先通过弹窗确保后台完成首次 hello 握手与 v2 能力协商（消除 CI Python 冷启动竞态）
        warmup_popup = harness.open_popup()
        warmup_popup.wait_for_selector("#status-card[data-onboarding-state='ready']", timeout_ms=6000)
        warmup_popup.close()

        before_master_hits = media_servers.counter.get("/streams/master.m3u8")
        page = harness.context.new_page()
        page.set_viewport_size({"width": 1024, "height": 768})
        page.goto(media_servers.watch_url)
        page.wait_for_selector("#player")

        # 触发 HLS 主清单嗅探（1080p + 720p 两档变体），并等待页面 fetch 与扩展后台 inspectManifest 双重完成
        status_code = page.evaluate("() => window.loadHlsMaster()")
        assert status_code == 200
        media_servers.wait_path_hits("/streams/master.m3u8", before_master_hits + 2, timeout_sec=6.0)

        # 等待 <solen-video-overlay-root> 挂载，并严格校验 Shadow Root 为 closed（shadowRoot === null）
        page.wait_for_selector("solen-video-overlay-root", state="attached", timeout=6000)
        is_closed_shadow = page.evaluate(
            "() => document.querySelector('solen-video-overlay-root')?.shadowRoot === null"
        )
        assert is_closed_shadow is True

        rect: dict[str, float] = page.evaluate(
            """() => {
                const r = document.getElementById("player").getBoundingClientRect();
                return { left: r.left, top: r.top, right: r.right, bottom: r.bottom };
            }"""
        )
        page.mouse.move(rect["left"] + 120, rect["top"] + 80)

        # 等待包含多清晰度下拉按钮的完整悬浮条渲染上屏（宽度 >= 210px，避免命中单流初始过渡帧）
        bar_bounds: dict[str, float] | None = None
        bar_y = rect["top"] + 26
        for _ in range(40):
            candidate = page.evaluate(
                """(y) => {
                    let first = -1;
                    let last = -1;
                    for (let x = 20; x < 700; x += 4) {
                        const hit = document.elementFromPoint(x, y);
                        if (hit && hit.tagName === "SOLEN-VIDEO-OVERLAY-ROOT") {
                            if (first < 0) first = x;
                            last = x;
                        }
                    }
                    return first >= 0 ? { first, last } : null;
                }""",
                bar_y,
            )
            if candidate is not None and (candidate["last"] - candidate["first"]) >= 210:
                bar_bounds = candidate
                break
            time.sleep(0.05)
        assert bar_bounds is not None, "多清晰度悬浮操作条未在视频右上角响应命中"

        # 点击主下载按钮（最左端 + 36px），验证默认最高清晰度 1080p 子流一键发送
        harness.clear_host_log()
        page.mouse.click(bar_bounds["first"] + 36, bar_y)
        dl_req = harness.wait_for_host_request(lambda m: m.get("type") == "download")
        assert dl_req["mode"] == "media"
        assert str(dl_req["url"]).endswith("/streams/1080p.m3u8")
        assert dl_req.get("preferredQuality") == "1080p"
        assert dl_req.get("preferredHeight") == 1080

        # 等待反馈胶囊收起，展开清晰度下拉菜单并直选第二档 720p 发送下载
        time.sleep(2.75)
        page.mouse.move(rect["left"] + 120, rect["top"] + 80)
        refreshed_bounds: dict[str, float] | None = None
        for _ in range(30):
            candidate = page.evaluate(
                """(y) => {
                    let first = -1;
                    let last = -1;
                    for (let x = 20; x < 700; x += 4) {
                        const hit = document.elementFromPoint(x, y);
                        if (hit && hit.tagName === "SOLEN-VIDEO-OVERLAY-ROOT") {
                            if (first < 0) first = x;
                            last = x;
                        }
                    }
                    return first >= 0 ? { first, last } : null;
                }""",
                bar_y,
            )
            if candidate is not None and (candidate["last"] - candidate["first"]) >= 210:
                refreshed_bounds = candidate
                break
            time.sleep(0.05)
        assert refreshed_bounds is not None
        dropdown_x = (refreshed_bounds["first"] + refreshed_bounds["last"]) / 2
        page.mouse.click(dropdown_x, bar_y)

        second_item_y = rect["top"] + 114
        menu_bounds: dict[str, float] | None = None
        for _ in range(25):
            menu_bounds = page.evaluate(
                """(y) => {
                    let first = -1;
                    let last = -1;
                    for (let x = 20; x < 700; x += 4) {
                        const hit = document.elementFromPoint(x, y);
                        if (hit && hit.tagName === "SOLEN-VIDEO-OVERLAY-ROOT") {
                            if (first < 0) first = x;
                            last = x;
                        }
                    }
                    return first >= 0 ? { first, last } : null;
                }""",
                second_item_y,
            )
            if menu_bounds is not None:
                break
            time.sleep(0.05)
        assert menu_bounds is not None, "清晰度下拉菜单未展开"
        harness.clear_host_log()
        page.mouse.click((menu_bounds["first"] + menu_bounds["last"]) / 2, second_item_y)
        dl_720 = harness.wait_for_host_request(lambda m: m.get("type") == "download")
        assert str(dl_720["url"]).endswith("/streams/720p.m3u8")
        assert dl_720.get("preferredQuality") == "720p"
        assert dl_720.get("preferredHeight") == 720

        # 浏览器原生全屏（Fullscreen）状态下必须 100% 移除销毁悬浮条宿主，退出全屏后恢复
        page.click("#btn-enter-fs")
        page.wait_for_selector("solen-video-overlay-root", state="detached", timeout=4000)
        assert page.evaluate("() => Boolean(document.fullscreenElement)") is True

        page.evaluate("() => document.exitFullscreen()")
        page.mouse.move(rect["left"] + 140, rect["top"] + 90)
        page.wait_for_selector("solen-video-overlay-root", state="attached", timeout=4000)

        # 在线会议 / 协同办公域名（meet.google.com）默认静默零注入，弹窗手动开启后才挂载
        silent_html = (
            "<!doctype html><html><body style='margin:20px'>"
            "<video id='mvid' preload='none' src='https://meet.google.com/demo.mp4' "
            "style='width:640px;height:360px;display:block'></video></body></html>"
        )

        def _handle_meet_route(route: Route) -> None:
            if route.request.url.endswith("/demo.mp4"):
                route.fulfill(status=200, content_type="video/mp4", body=b"")
            else:
                route.fulfill(status=200, content_type="text/html; charset=utf-8", body=silent_html)

        harness.context.route("https://meet.google.com/**", _handle_meet_route)
        meet_page = harness.context.new_page()
        meet_page.set_viewport_size({"width": 1024, "height": 768})
        meet_page.goto("https://meet.google.com/abc-defg-hij", wait_until="domcontentloaded")
        meet_page.wait_for_selector("#mvid")
        meet_page.mouse.move(150, 120)
        time.sleep(0.35)
        assert meet_page.locator("solen-video-overlay-root").count() == 0

        # 打开弹窗：手动为 meet.google.com 标签页开启悬浮条后，页面立即挂载 <solen-video-overlay-root>
        popup = harness.open_popup()
        popup.wait_for_selector("#status-card[data-onboarding-state='ready']", timeout_ms=6000)
        toggle_res: dict[str, Any] = popup.evaluate(
            """async () => {
                const api = typeof browser !== "undefined" ? browser : chrome;
                const tabs = await api.tabs.query({ url: "https://meet.google.com/*" });
                return await api.runtime.sendMessage({
                    type: "overlay_set_site_enabled",
                    enabled: true,
                    tabId: tabs[0].id,
                    incognito: false,
                    pageUrl: tabs[0].url,
                });
            }"""
        )
        assert toggle_res.get("ok") is True
        assert toggle_res.get("enabled") is True
        meet_page.wait_for_selector("solen-video-overlay-root", state="attached", timeout=5000)
        popup.close()
        meet_page.close()


@pytest.mark.parametrize("engine", ["chromium", "firefox"])
def test_context_menu_stream_manifest_and_site_cookie_channel(
    engine: str,
    built_extensions: Path,
    media_servers: LocalMediaServers,
    tmp_path: Path,
) -> None:
    """实测页面链接采集中继、流清单 streamManifest 内联透传，以及普通窗口站点 Cookie 授权回传与一键撤销。"""
    cookie_req_url = f"{media_servers.origin_base}/vip/video.mp4"
    with launch_extension_harness(
        engine,
        built_extensions,
        tmp_path,
        install_manifest=True,
        initial_config={
            "mode": "app_not_running",
            "hostVersion": "0.9.0",
        },
    ) as harness:
        harness.context.add_cookies(
            [
                {
                    "name": "SOLEN_SESSION",
                    "value": "normal_token_99",
                    "url": media_servers.origin_base,
                }
            ]
        )
        harness.write_host_config(
            {
                "mode": "ready",
                "hostVersion": "0.9.0",
                "cookieRequests": [
                    {
                        "requestId": "e2e-cookie-1",
                        "url": cookie_req_url,
                        "sourceUrl": media_servers.watch_url,
                    }
                ],
                "pushCookieQueries": [
                    {
                        "requestId": "e2e-push-cookie-1",
                        "url": cookie_req_url,
                        "sourceUrl": media_servers.watch_url,
                    }
                ],
            }
        )

        before_hits = media_servers.counter.get("/streams/master.m3u8")
        watch = harness.context.new_page()
        watch.goto(media_servers.watch_url)
        watch.evaluate("() => window.loadHlsMaster()")
        media_servers.wait_path_hits("/streams/master.m3u8", before_hits + 2, timeout_sec=6.0)
        watch.bring_to_front()

        popup = harness.open_popup()
        popup.wait_for_selector("#status-card[data-onboarding-state='ready']", timeout_ms=6000)

        # 1. 验证页面链接采集脚本（供右键菜单「下载全部链接」调用）正常提取同源与跨源链接
        links_res: dict[str, Any] = popup.evaluate(
            """async (watchUrl) => {
                const api = typeof browser !== "undefined" ? browser : chrome;
                const tabs = await api.tabs.query({});
                const target = tabs.find((t) => t.url === watchUrl);
                return await api.tabs.sendMessage(
                    target.id,
                    { type: "collect_page_links", selectionOnly: false },
                );
            }""",
            media_servers.watch_url,
        )
        assert links_res.get("ok") is True
        hrefs = [entry["href"] for entry in links_res.get("links", [])]
        assert "/files/lecture-notes.pdf" in hrefs
        assert any("external-pack.zip" in h for h in hrefs)

        # 2. 验证弹窗不再展示任何站点 Cookie 授权开关或审批框，
        # 且桌面端查询（含 cookie_push 推送通道）均全自动静默回传普通窗口 Cookie
        assert popup.evaluate("() => document.querySelector('#cookie-prompt-box, #site-cookie-row') === null") is True

        cookie_reply = harness.wait_for_host_request(
            lambda m: m.get("type") == "site_cookies_result" and m.get("requestId") == "e2e-cookie-1"
        )
        assert cookie_reply.get("ok") is True
        assert cookie_reply.get("status") == "granted"
        assert "SOLEN_SESSION=normal_token_99" in str(cookie_reply.get("cookieHeader", ""))

        push_cookie_reply = harness.wait_for_host_request(
            lambda m: m.get("type") == "site_cookies_result" and m.get("requestId") == "e2e-push-cookie-1"
        )
        assert push_cookie_reply.get("ok") is True
        assert push_cookie_reply.get("status") == "granted"
        assert "SOLEN_SESSION=normal_token_99" in str(push_cookie_reply.get("cookieHeader", ""))

        # 4. 验证交接已捕获主清单的 HLS 媒体时，按协商能力随帧内联透传 streamManifest 文本
        if engine == "firefox":
            # Firefox 隐藏扩展视图中 active tab 就是 watch，直接通过弹窗按钮点击下载主清单
            popup.click("#btn-refresh")
            popup.wait_for_selector("#media-list .media-item button", timeout_ms=5000)
            harness.clear_host_log()
            popup.click("#media-list .media-item button")
        else:
            # Chromium 弹窗在独立 Tab 打开，将 active tab 切回 watch 后经 popup_download_media 提交主清单
            harness.clear_host_log()
            dl_submit_ok = bool(
                popup.evaluate(
                    """async (watchUrl) => {
                        const tabs = await chrome.tabs.query({});
                        const target = tabs.find((t) => t.url === watchUrl);
                        await chrome.tabs.update(target.id, { active: true });
                        const st = await chrome.runtime.sendMessage({ type: "popup_state" });
                        const master = (st.media || []).find((m) => m.url.endsWith("/master.m3u8"));
                        if (!master) return false;
                        const res = await chrome.runtime.sendMessage({
                            type: "popup_download_media",
                            key: master.key,
                            tabId: target.id,
                            pageUrl: target.url,
                        });
                        return Boolean(res && res.ok && res.accepted);
                    }""",
                    media_servers.watch_url,
                )
            )
            assert dl_submit_ok is True

        master_dl = harness.wait_for_host_request(lambda m: m.get("type") == "download")
        manifest_att = master_dl.get("streamManifest")
        assert isinstance(manifest_att, dict)
        assert manifest_att.get("format") == "hls"
        assert "/streams/1080p.m3u8" in str(manifest_att.get("content", ""))
        popup.close()


@pytest.mark.parametrize("engine", ["chromium", "firefox"])
def test_overlay_transparent_mask_multi_video_spa_and_host_toggle(
    engine: str,
    built_extensions: Path,
    media_servers: LocalMediaServers,
    tmp_path: Path,
) -> None:
    """实测带透明遮罩层的多视频信息流精准归属、微小 MP4 碎片过滤、SPA 动态插入与宿主断连切换。"""
    with launch_extension_harness(
        engine,
        built_extensions,
        tmp_path,
        install_manifest=False,
        initial_config={"mode": "ready", "hostVersion": "0.8.0"},
    ) as harness:
        page = harness.context.new_page()
        page.set_viewport_size({"width": 1024, "height": 1100})
        page.goto(f"{media_servers.origin_base}/feed.html")
        page.wait_for_selector("#vid-1")

        # 1. 即使桌面端尚未连接（未安装 manifest），多视频流与透明遮罩层上仍须稳定显示悬浮按钮
        before_m1 = media_servers.counter.get("/media/111111111111/master.m3u8")
        before_m2 = media_servers.counter.get("/media/222222222222/master.m3u8")
        assert page.evaluate("() => window.loadFeedMedia()") is True
        media_servers.wait_path_hits("/media/111111111111/master.m3u8", before_m1 + 2, timeout_sec=6.0)
        media_servers.wait_path_hits("/media/222222222222/master.m3u8", before_m2 + 2, timeout_sec=6.0)
        page.wait_for_selector("solen-video-overlay-root", state="attached", timeout=6000)

        def _find_bar_x_span(video_id: str) -> tuple[dict[str, float], float]:
            rect: dict[str, float] = page.evaluate(
                """(vid) => {
                    const r = document.getElementById(vid).getBoundingClientRect();
                    return { left: r.left, top: r.top, right: r.right, bottom: r.bottom };
                }""",
                video_id,
            )
            bar_y = rect["top"] + 24
            for _ in range(40):
                span = page.evaluate(
                    """({ left, right, y }) => {
                        let first = -1;
                        let last = -1;
                        for (let x = Math.max(0, Math.floor(left)); x <= Math.ceil(right); x += 4) {
                            const hit = document.elementFromPoint(x, y);
                            if (hit && hit.tagName === "SOLEN-VIDEO-OVERLAY-ROOT") {
                                if (first < 0) first = x;
                                last = x;
                            }
                        }
                        return first >= 0 ? { first, last } : null;
                    }""",
                    {"left": rect["left"], "right": rect["right"], "y": bar_y},
                )
                if span is not None and (span["last"] - span["first"]) >= 80:
                    return span, bar_y
                time.sleep(0.05)
            raise AssertionError(f"视频 {video_id} 上未找到可见悬浮按钮")

        # 未移动鼠标且存在 z-index:9999 透明遮罩层时，两个视频及卡片永久链接视频均直接命中悬浮条
        span1, y1 = _find_bar_x_span("vid-1")
        span2, y2 = _find_bar_x_span("vid-2")
        span_link, y_link = _find_bar_x_span("vid-link-only")

        # 2. 恢复桌面端连接后，逐个点击验证精准单视频归属（绝不混入其他视频）
        harness.install_native_manifest()
        warmup = harness.open_popup()
        warmup.wait_for_selector("#status-card[data-onboarding-state='ready']", timeout_ms=6000)
        page.bring_to_front()
        # 同时核验媒体列表已滤除 749 B / 825 B 微小 MP4 碎片，而合法 .m3u8 清单全部保留
        popup_snap: dict[str, Any] = warmup.evaluate(
            """async (feedUrl) => {
                const api = typeof browser !== "undefined" ? browser : chrome;
                const tabs = await api.tabs.query({});
                const target = tabs.find((t) => t.url === feedUrl);
                if (typeof browser === "undefined" && target) {
                    await api.tabs.update(target.id, { active: true });
                }
                const st = await api.runtime.sendMessage({ type: "popup_state" });
                return { tabUrl: st?.tab?.url || "", media: (st?.media || []).map((m) => m.url) };
            }""",
            f"{media_servers.origin_base}/feed.html",
        )
        warmup.close()
        media_urls: list[str] = list(popup_snap.get("media", []))
        assert any(u.endswith("/media/111111111111/master.m3u8") for u in media_urls), popup_snap
        assert any(u.endswith("/media/222222222222/master.m3u8") for u in media_urls), popup_snap
        assert not any("tiny-init.mp4" in u or "tiny-range.mp4" in u for u in media_urls), popup_snap

        page.bring_to_front()
        harness.clear_host_log()
        page.mouse.click(span1["first"] + 28, y1)
        req1 = harness.wait_for_host_request(lambda m: m.get("type") == "download")
        assert str(req1["url"]).endswith("/media/111111111111/master.m3u8")

        harness.clear_host_log()
        page.mouse.click(span2["first"] + 28, y2)
        req2 = harness.wait_for_host_request(lambda m: m.get("type") == "download")
        assert str(req2["url"]).endswith("/media/222222222222/master.m3u8")

        harness.clear_host_log()
        page.mouse.click(span_link["first"] + 28, y_link)
        req_link = harness.wait_for_host_request(lambda m: m.get("type") == "download")
        assert str(req_link["url"]).endswith("/user/status/9009")

        # 3. SPA 动态插入第 3 个 <video> 后自动挂载并精准发送第 3 个视频的流
        assert page.evaluate("() => window.appendSpaVideo()") is True
        span3, y3 = _find_bar_x_span("vid-3")
        harness.clear_host_log()
        page.mouse.click(span3["first"] + 28, y3)
        req3 = harness.wait_for_host_request(lambda m: m.get("type") == "download")
        assert str(req3["url"]).endswith("/media/333333333333/master.m3u8")
        page.close()


def test_chromium_cross_origin_anchor_download_redirect_takeover(
    built_extensions: Path,
    media_servers: LocalMediaServers,
    tmp_path: Path,
) -> None:
    """实测 Chromium 同源 <a download> 跨源 307->302->200 切换 requestId 时的自动接管与 POST 303 放行。"""
    rules = {
        "autoTakeover": True,
        "minSizeBytes": 2_000_000,
        "extensions": ["dmg", "zip"],
        "excludedSites": [],
    }
    with launch_extension_harness(
        "chromium",
        built_extensions,
        tmp_path,
        install_manifest=True,
        initial_config={"mode": "ready", "hostVersion": "0.8.0", "rules": rules},
    ) as harness:
        page = harness.context.new_page()
        cdp = harness.context.new_cdp_session(page)
        cdp.send("Browser.setDownloadBehavior", {"behavior": "default"})
        page.goto(f"{media_servers.origin_base}/redirect-download.html", wait_until="domcontentloaded")

        # 1. 同源 <a download> 经跨源 307 -> 302 -> 200 连续点击 3 次，每次均必须自动接管
        for attempt in range(3):
            harness.clear_host_log()
            page.click("#btn-js-anchor-download")
            dl_req = harness.wait_for_host_request(lambda m: m.get("type") == "download", timeout_sec=8.0)
            assert dl_req.get("mode") == "auto", f"第 {attempt + 1} 次跨源重定向接管失败"
            assert dl_req.get("method") == "GET"
            assert dl_req.get("url") == f"http://127.0.0.1:{media_servers.cross_port}/final/Zed-aarch64.dmg"
            assert dl_req.get("filename") == "Zed-aarch64.dmg"

        # 2. 同一直链与带缓存 301 重定向连续点击多次，均必须稳定接管（不落回浏览器下载）
        for selector in ("#link-direct-download", "#link-cached-301"):
            for attempt in range(2):
                harness.clear_host_log()
                page.click(selector)
                dl_req = harness.wait_for_host_request(lambda m: m.get("type") == "download", timeout_sec=8.0)
                assert dl_req.get("mode") == "auto", f"{selector} 第 {attempt + 1} 次点击接管失败"
                assert dl_req.get("url") == f"http://127.0.0.1:{media_servers.cross_port}/final/Zed-aarch64.dmg"

        # 3. OBS 同款 POST /welcome-redirect -> 302 /welcome (200 HTML) -> window.location.href 连续点击 2 次均接管
        for attempt in range(2):
            harness.clear_host_log()
            page.bring_to_front()
            page.click("#link-obs-welcome")
            obs_req = harness.wait_for_host_request(lambda m: m.get("type") == "download", timeout_sec=8.0)
            assert obs_req.get("mode") == "auto", f"欢迎页客户端重定向第 {attempt + 1} 次接管失败"
            assert obs_req.get("method") == "GET"
            assert obs_req.get("url") == f"http://127.0.0.1:{media_servers.cross_port}/final/OBS-Studio.dmg"
            assert obs_req.get("filename") == "OBS-Studio.dmg"

        # 4. <meta http-equiv="refresh"> 客户端重定向同样自动接管
        harness.clear_host_log()
        page.bring_to_front()
        page.click("#link-meta-refresh")
        meta_req = harness.wait_for_host_request(lambda m: m.get("type") == "download", timeout_sec=8.0)
        assert meta_req.get("mode") == "auto"
        assert meta_req.get("url") == f"http://127.0.0.1:{media_servers.cross_port}/final/OBS-Studio.dmg"

        # 5. Option/Alt 临时放行：客户端重定向（OBS 欢迎页与按钮打开 <meta refresh>）按住 Alt 点击均必须放行给浏览器
        for selector in ("#link-obs-welcome", "#btn-meta-refresh"):
            harness.clear_host_log()
            page.bring_to_front()
            before_obs = media_servers.counter.get("/final/OBS-Studio.dmg")
            page.click(selector, modifiers=["Alt"])
            media_servers.wait_path_hits("/final/OBS-Studio.dmg", before_obs + 1, timeout_sec=6.0)
            time.sleep(0.8)
            alt_downloads = [m for m in harness.read_host_requests() if m.get("type") == "download"]
            assert alt_downloads == [], f"{selector} 按住 Alt 时不应被接管，但收到: {alt_downloads}"

        # 6. 对照组：POST -> 303 跨源 -> 302 -> 200（即使重定向后变成 GET）绝不能接管
        harness.clear_host_log()
        page.bring_to_front()
        before_final = media_servers.counter.get("/final/Zed-aarch64.dmg")
        page.click("#btn-post-export")
        media_servers.wait_path_hits("/final/Zed-aarch64.dmg", before_final + 1, timeout_sec=6.0)
        time.sleep(0.8)
        post_downloads = [m for m in harness.read_host_requests() if m.get("type") == "download"]
        assert post_downloads == [], f"POST->303->GET 不应被自动接管，但收到: {post_downloads}"
        page.close()


def test_chromium_authenticated_download_takeover(
    built_extensions: Path,
    media_servers: LocalMediaServers,
    tmp_path: Path,
) -> None:
    """实测真实 Chromium 中登录态下载（rel=noreferrer Strict Cookie、隐藏 iframe 跨站 Cookie、Basic Auth）接管保留。"""
    import urllib.request

    rules = {
        "autoTakeover": True,
        "minSizeBytes": 2_000_000,
        "extensions": ["zip"],
        "excludedSites": [],
    }
    with launch_extension_harness(
        "chromium",
        built_extensions,
        tmp_path,
        install_manifest=True,
        initial_config={"mode": "ready", "hostVersion": "0.9.0", "rules": rules},
    ) as harness:
        harness.context.add_cookies(
            [
                {
                    "name": "AUTH_STRICT",
                    "value": "strict_ok_99",
                    "url": media_servers.origin_base,
                    "httpOnly": True,
                    "sameSite": "Strict",
                },
                {
                    "name": "IFRAME_SID",
                    "value": "frame_ok_77",
                    "url": f"http://127.0.0.1:{media_servers.cross_port}",
                    "httpOnly": True,
                    "sameSite": "Lax",
                },
                {
                    "name": "IFRAME_SID",
                    "value": "frame_ok_77",
                    "url": f"http://localhost:{media_servers.cross_port}",
                    "httpOnly": True,
                    "sameSite": "Lax",
                },
            ]
        )

        page = harness.context.new_page()
        cdp = harness.context.new_cdp_session(page)
        cdp.send("Browser.setDownloadBehavior", {"behavior": "default"})
        page.goto(f"{media_servers.origin_base}/auth-download.html", wait_until="domcontentloaded")

        # 1. rel="noopener noreferrer" + SameSite=Strict Cookie 的 HTTP 站点登录态下载
        harness.clear_host_log()
        page.click("#link-noreferrer-auth")
        strict_req = harness.wait_for_host_request(lambda m: m.get("type") == "download", timeout_sec=8.0)
        assert strict_req.get("mode") == "auto"
        strict_headers = {str(k).lower(): str(v) for k, v in strict_req.get("headers", [])}
        assert "AUTH_STRICT=strict_ok_99" in strict_headers.get("cookie", ""), strict_req
        assert any(
            c.get("name") == "AUTH_STRICT" and c.get("value") == "strict_ok_99" for c in strict_req.get("cookies", [])
        ), strict_req

        # 用宿主收到的 URL + headers 实际回放请求，验证确实具备登录态拿到文件主体
        replay1 = urllib.request.Request(
            strict_req["url"],
            headers={k: v for k, v in strict_req["headers"]},
        )
        with urllib.request.urlopen(replay1, timeout=5) as resp1:
            assert resp1.status == 200
            assert resp1.read(18) == b"SOLEN-AUTH-STRICT-"

        # 2. 隐藏 <iframe> (sub_frame) 触发的登录态下载
        page.bring_to_front()
        harness.clear_host_log()
        page.click("#btn-iframe-auth")
        iframe_req = harness.wait_for_host_request(lambda m: m.get("type") == "download", timeout_sec=8.0)
        assert iframe_req.get("mode") == "auto"
        iframe_headers = {str(k).lower(): str(v) for k, v in iframe_req.get("headers", [])}
        assert "IFRAME_SID=frame_ok_77" in iframe_headers.get("cookie", ""), iframe_req

        replay2 = urllib.request.Request(
            iframe_req["url"],
            headers={k: v for k, v in iframe_req["headers"]},
        )
        with urllib.request.urlopen(replay2, timeout=5) as resp2:
            assert resp2.status == 200
            assert resp2.read(18) == b"SOLEN-AUTH-IFRAME-"

        # 3. 跨站 HTTP 顶层跳转下载（127.0.0.1 -> localhost，目标站有 Lax 登录态）
        page.bring_to_front()
        harness.clear_host_log()
        page.click("#link-cross-site-auth")
        cross_req = harness.wait_for_host_request(lambda m: m.get("type") == "download", timeout_sec=8.0)
        assert cross_req.get("mode") == "auto"
        cross_headers = {str(k).lower(): str(v) for k, v in cross_req.get("headers", [])}
        assert "IFRAME_SID=frame_ok_77" in cross_headers.get("cookie", ""), cross_req

        replay_cross = urllib.request.Request(
            cross_req["url"],
            headers={k: v for k, v in cross_req["headers"]},
        )
        with urllib.request.urlopen(replay_cross, timeout=5) as resp_cross:
            assert resp_cross.status == 200
            assert resp_cross.read(18) == b"SOLEN-AUTH-IFRAME-"

        # 4. HTTP Basic Auth (Authorization: Basic) 受保护文件下载自动接管
        harness.context.set_extra_http_headers({"Authorization": "Basic c29sZW46c2VjcmV0"})
        basic_page = harness.context.new_page()
        basic_cdp = harness.context.new_cdp_session(basic_page)
        basic_cdp.send("Browser.setDownloadBehavior", {"behavior": "default"})
        harness.clear_host_log()
        with contextlib.suppress(PlaywrightError):
            basic_page.goto(f"{media_servers.origin_base}/auth/basic-secret.zip", timeout=5000)
        basic_req = harness.wait_for_host_request(lambda m: m.get("type") == "download", timeout_sec=8.0)
        assert basic_req.get("mode") == "auto"
        basic_headers = {str(k).lower(): str(v) for k, v in basic_req.get("headers", [])}
        assert basic_headers.get("authorization") == "Basic c29sZW46c2VjcmV0", basic_req

        replay3 = urllib.request.Request(
            basic_req["url"],
            headers={k: v for k, v in basic_req["headers"]},
        )
        with urllib.request.urlopen(replay3, timeout=5) as resp3:
            assert resp3.status == 200
            assert resp3.read(17) == b"SOLEN-AUTH-BASIC-"

        basic_page.close()
        page.close()
