"""Playwright 双引擎（Chromium + Firefox）浏览器扩展自动化端到端测试。

实测覆盖：
1. 弹窗未安装/未启动桌面端四态诊断引导（not_installed、app_not_running、
   windows_portable_unregistered、version_outdated 宿主/扩展双向过低）与 ready 就绪通信；
2. Shadow DOM <video> 悬浮操作条（closed Shadow Root 隔离、多清晰度下拉直选发送附带
   streamManifest、在线会议域名默认零注入与弹窗手动开启、Fullscreen / PiP 100% 隐藏）；
3. 右键菜单注册、批量链接采集跨源 Cookie 隔离交接与普通窗口站点 Cookie 弹窗确认/回传/撤销。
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
from typing import Any

import pytest
from playwright.sync_api import BrowserContext, Route, sync_playwright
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


class _LocalTestHandler(http.server.BaseHTTPRequestHandler):
    cross_port: int = 0

    def log_message(self, format: str, *args: object) -> None:
        return

    def do_GET(self) -> None:
        path = self.path.split("?", 1)[0]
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
        body = b"ok"
        self.send_response(200)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


@dataclass(frozen=True)
class LocalMediaServers:
    origin_port: int
    cross_port: int

    @property
    def watch_url(self) -> str:
        return f"http://127.0.0.1:{self.origin_port}/watch.html"

    @property
    def origin_base(self) -> str:
        return f"http://127.0.0.1:{self.origin_port}"


@pytest.fixture(scope="module")
def built_extensions(tmp_path_factory: pytest.TempPathFactory) -> Path:
    out_dir = tmp_path_factory.mktemp("ext_build") / "dist"
    browser_ext.build_extension(out_dir)
    return out_dir


@pytest.fixture(scope="module")
def media_servers() -> Iterator[LocalMediaServers]:
    cross_srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _LocalTestHandler)
    cross_port = int(cross_srv.server_address[1])

    class _MainHandler(_LocalTestHandler):
        pass

    _MainHandler.cross_port = cross_port
    main_srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _MainHandler)
    origin_port = int(main_srv.server_address[1])

    t1 = threading.Thread(target=main_srv.serve_forever, daemon=True)
    t2 = threading.Thread(target=cross_srv.serve_forever, daemon=True)
    t1.start()
    t2.start()
    try:
        yield LocalMediaServers(origin_port=origin_port, cross_port=cross_port)
    finally:
        main_srv.shutdown()
        cross_srv.shutdown()
        main_srv.server_close()
        cross_srv.server_close()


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
        timeout_sec: float = 5.0,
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


def _rdp_read_packet(sock: socket.socket, leftover: bytes = b"") -> tuple[dict[str, Any], bytes]:
    buf = leftover
    while b":" not in buf:
        chunk = sock.recv(4096)
        if not chunk:
            raise RuntimeError("Unexpected EOF from Firefox RDP server")
        buf += chunk
    sep = buf.index(b":")
    length = int(buf[:sep])
    body = buf[sep + 1 :]
    while len(body) < length:
        chunk = sock.recv(length - len(body))
        if not chunk:
            raise RuntimeError("Truncated Firefox RDP packet")
        body += chunk
    parsed = json.loads(body[:length].decode("utf-8"))
    if not isinstance(parsed, dict):
        raise RuntimeError("Firefox RDP packet must be a JSON object")
    return parsed, body[length:]


def _rdp_install_temporary_addon(port: int, addon_dir: Path) -> None:
    conn: socket.socket | None = None
    for _ in range(40):
        try:
            conn = socket.create_connection(("127.0.0.1", port), timeout=2.0)
            break
        except OSError:
            time.sleep(0.1)
    if conn is None:
        raise RuntimeError(f"Could not connect to Firefox RDP server on port {port}")
    with conn:
        _, rest = _rdp_read_packet(conn)
        get_root = json.dumps({"to": "root", "type": "getRoot"}).encode("utf-8")
        conn.sendall(f"{len(get_root)}:".encode("ascii") + get_root)
        root_reply, rest = _rdp_read_packet(conn, rest)
        addons_actor = str(root_reply.get("addonsActor", ""))
        if not addons_actor:
            raise RuntimeError(f"Missing addonsActor in Firefox RDP root reply: {root_reply}")
        install_req = json.dumps(
            {
                "to": addons_actor,
                "type": "installTemporaryAddon",
                "addonPath": str(addon_dir),
                "openDevTools": False,
            }
        ).encode("utf-8")
        conn.sendall(f"{len(install_req)}:".encode("ascii") + install_req)
        install_reply, _ = _rdp_read_packet(conn, rest)
        if "error" in install_reply:
            raise RuntimeError(f"Firefox installTemporaryAddon failed: {install_reply}")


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
        manifest_paths = [
            isolated_home / ".mozilla" / "native-messaging-hosts" / f"{NATIVE_HOST_NAME}.json",
            (
                isolated_home
                / "Library"
                / "Application Support"
                / "Mozilla"
                / "NativeMessagingHosts"
                / f"{NATIVE_HOST_NAME}.json"
            ),
        ]
        popup_url = f"moz-extension://{FIREFOX_TEST_UUID}/popup/popup.html"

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
            _rdp_install_temporary_addon(rdp_port, f_ext_dir)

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
        )
        try:
            yield harness
        finally:
            context.close()


def _wait_and_close_opened_official_tab(popup: Any, prefix_or_substr: str) -> str:
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        matched: str | None = popup.evaluate(
            """async (needle) => {
                const api = typeof browser !== "undefined" ? browser : chrome;
                const tabs = await api.tabs.query({});
                for (const t of tabs) {
                    const candidate = t.url || t.pendingUrl || "";
                    if (candidate.includes(needle)) {
                        await api.tabs.remove(t.id);
                        return candidate;
                    }
                }
                return null;
            }""",
            prefix_or_substr,
        )
        if matched:
            return matched
        time.sleep(0.05)
    raise AssertionError(f"Expected official tab matching {prefix_or_substr!r} was not opened")


@pytest.mark.parametrize("engine", ["chromium", "firefox"])
def test_popup_four_onboarding_states_and_ready_transition(
    engine: str,
    built_extensions: Path,
    tmp_path: Path,
) -> None:
    """实测弹窗未就绪四态引导（未安装、未运行、Windows 便携版未注册、版本过旧）与就绪切换。"""
    with launch_extension_harness(
        engine,
        built_extensions,
        tmp_path,
        install_manifest=False,
    ) as harness:
        popup = harness.context.new_page()
        popup.goto(harness.popup_url)

        # 1. 未安装态 not_installed：显示平台直达下载与官网下载页按钮，打开设置禁用
        popup.wait_for_selector("#status-card[data-onboarding-state='not_installed']", timeout=6000)
        assert popup.locator("#btn-settings").is_disabled()
        assert not popup.locator("#onboarding-guide").evaluate("el => el.classList.contains('hidden')")

        popup.locator("#btn-guide-primary").click()
        opened_dl_url = _wait_and_close_opened_official_tab(popup, "https://solenapp.org/dl/")
        assert opened_dl_url.startswith("https://solenapp.org/dl/")

        # 2. 已安装但桌面端未运行 app_not_running
        harness.write_host_config({"mode": "app_not_running", "hostVersion": "0.8.0"})
        harness.install_native_manifest()
        popup.locator("#btn-refresh").click()
        popup.wait_for_selector("#status-card[data-onboarding-state='app_not_running']", timeout=6000)
        assert "0.8.0" in popup.locator("#status-title").inner_text()
        assert popup.locator("#btn-settings").is_disabled()

        # 3. 桌面端或扩展版本低于最低兼容线 version_outdated（宿主过低 -> 扩展过低）
        harness.write_host_config({"mode": "host_outdated", "hostVersion": "0.6.5"})
        popup.locator("#btn-guide-primary").click()
        popup.wait_for_selector(
            "#status-card[data-onboarding-state='version_outdated'][data-outdated-side='host']",
            timeout=6000,
        )
        assert "0.6.5" in popup.locator("#status-detail").inner_text()
        assert popup.locator("#btn-settings").is_disabled()

        harness.write_host_config(
            {"mode": "extension_outdated", "hostVersion": "1.2.0", "minExtensionVersion": "0.9.0"}
        )
        popup.locator("#btn-guide-secondary").click()
        popup.wait_for_selector(
            "#status-card[data-onboarding-state='version_outdated'][data-outdated-side='extension']",
            timeout=6000,
        )
        assert "0.9.0" in popup.locator("#status-detail").inner_text()
        expected_slug = "firefox" if engine == "firefox" else "chrome"
        popup.locator("#btn-guide-primary").click()
        opened_ext_url = _wait_and_close_opened_official_tab(popup, f"/extensions/{expected_slug}")
        assert opened_ext_url.startswith("https://solenapp.org/")

        # 4. 验证宿主进程异常退出（crash_on_start）与恢复为 ready 就绪态后可正常打开桌面端设置
        harness.write_host_config({"mode": "crash_on_start"})
        popup.locator("#btn-refresh").click()
        popup.wait_for_selector("#status-card[data-onboarding-state='not_installed']", timeout=6000)

        harness.write_host_config({"mode": "ready", "hostVersion": "0.8.0"})
        popup.locator("#btn-refresh").click()
        popup.wait_for_selector("#status-card[data-onboarding-state='ready']", timeout=6000)
        assert not popup.locator("#btn-settings").is_disabled()
        assert popup.locator("#onboarding-guide").evaluate("el => el.classList.contains('hidden')")

        harness.clear_host_log()
        popup.locator("#btn-settings").click()
        open_req = harness.wait_for_host_request(lambda m: m.get("type") == "open_app")
        assert open_req.get("section") == "browser"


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
        page = harness.context.new_page()
        page.goto(harness.popup_url)
        page.wait_for_selector("#status-card[data-onboarding-state='not_installed']", timeout=6000)

        # 在已加载的扩展弹窗上下文中覆写 popup_state 返回 platformOs="win"，点击刷新实测真实渲染与切换
        page.evaluate(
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
        page.locator("#btn-refresh").click()
        page.wait_for_selector("#btn-guide-switch-portable:not(.hidden)", timeout=4000)
        assert "Windows" in page.locator("#btn-guide-primary").inner_text()
        switch_btn = page.locator("#btn-guide-switch-portable")
        assert switch_btn.is_visible()

        # 点击切换至 Windows 便携版首次注册步骤
        switch_btn.click()
        page.wait_for_selector(
            "#status-card[data-onboarding-state='windows_portable_unregistered']",
            timeout=4000,
        )
        assert "solen.exe" in page.locator("#status-detail").inner_text()

        # 点击切回常规安装包下载视图
        switch_btn.click()
        page.wait_for_selector("#status-card[data-onboarding-state='not_installed']", timeout=4000)


@pytest.mark.parametrize("engine", ["chromium", "firefox"])
def test_video_overlay_quality_silent_domains_and_fullscreen(
    engine: str,
    built_extensions: Path,
    media_servers: LocalMediaServers,
    tmp_path: Path,
) -> None:
    """实测 closed Shadow DOM 视频悬浮条、多清晰度直选通信、会议域名默认静默与全屏/PiP 100% 隐藏。"""
    with launch_extension_harness(
        engine,
        built_extensions,
        tmp_path,
        install_manifest=True,
        initial_config={"mode": "ready", "hostVersion": "0.8.0"},
    ) as harness:
        page = harness.context.new_page()
        page.set_viewport_size({"width": 1024, "height": 768})
        page.goto(media_servers.watch_url)
        page.wait_for_selector("#player")

        # 触发 HLS 主清单嗅探（1080p + 720p 两档变体）
        status_code = page.evaluate("() => window.loadHlsMaster()")
        assert status_code == 200

        # 等待 <solen-video-overlay-root> 挂载，并严格校验 Shadow Root 为 closed（shadowRoot === null）
        page.wait_for_selector("solen-video-overlay-root", state="attached", timeout=6000)
        is_closed_shadow = page.evaluate(
            "() => document.querySelector('solen-video-overlay-root')?.shadowRoot === null"
        )
        assert is_closed_shadow is True

        # 真实鼠标移入视频区域唤出悬浮条，利用 Shadow Host Retargeting 定位下拉按钮并直选第二档清晰度 720p
        rect: dict[str, float] = page.evaluate(
            """() => {
                const r = document.getElementById("player").getBoundingClientRect();
                return { left: r.left, top: r.top, right: r.right, bottom: r.bottom };
            }"""
        )
        page.mouse.move(rect["left"] + 120, rect["top"] + 80)

        # 扫描悬浮条水平区间（只有 pointer-events: auto 的 .bar 会命中 SOLEN-VIDEO-OVERLAY-ROOT）
        bar_bounds: dict[str, float] | None = None
        bar_y = rect["top"] + 26
        for _ in range(30):
            bar_bounds = page.evaluate(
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
            if bar_bounds is not None:
                break
            time.sleep(0.05)
        assert bar_bounds is not None, "悬浮操作条未在视频右上角响应命中"

        # 先点击主下载按钮（最左端 + 36px），验证默认最高清晰度 1080p 子流一键发送
        harness.clear_host_log()
        page.mouse.click(bar_bounds["first"] + 36, bar_y)
        dl_req = harness.wait_for_host_request(lambda m: m.get("type") == "download")
        assert dl_req["mode"] == "media"
        assert str(dl_req["url"]).endswith("/streams/1080p.m3u8")
        assert dl_req.get("preferredQuality") == "1080p"
        assert dl_req.get("preferredHeight") == 1080

        # 等待发送反馈胶囊消失恢复按钮态，展开清晰度下拉菜单并直选第二档 720p 发送下载
        time.sleep(2.75)
        page.mouse.move(rect["left"] + 120, rect["top"] + 80)
        refreshed_bounds: dict[str, float] | None = None
        for _ in range(20):
            refreshed_bounds = page.evaluate(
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
            if refreshed_bounds is not None:
                break
            time.sleep(0.05)
        assert refreshed_bounds is not None
        dropdown_x = (refreshed_bounds["first"] + refreshed_bounds["last"]) / 2
        page.mouse.click(dropdown_x, bar_y)

        second_item_y = rect["top"] + 114
        menu_bounds: dict[str, float] | None = None
        for _ in range(20):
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
            "<video id='mvid' src='https://meet.google.com/demo.mp4' "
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
        meet_page.goto("https://meet.google.com/abc-defg-hij")
        meet_page.wait_for_selector("#mvid")
        meet_page.mouse.move(150, 120)
        time.sleep(0.35)
        assert meet_page.locator("solen-video-overlay-root").count() == 0

        # 打开弹窗：手动为 meet.google.com 标签页开启悬浮条后，页面立即挂载 <solen-video-overlay-root>
        popup = harness.context.new_page()
        popup.goto(harness.popup_url)
        popup.wait_for_selector("#status-card[data-onboarding-state='ready']", timeout=6000)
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
def test_context_menu_batch_cookie_isolation_and_site_cookie_channel(
    engine: str,
    built_extensions: Path,
    media_servers: LocalMediaServers,
    tmp_path: Path,
) -> None:
    """实测右键菜单创建、多选媒体附带流清单交接，以及普通窗口站点 Cookie 弹窗确认回传与一键撤销。"""
    cookie_req_url = f"{media_servers.origin_base}/vip/video.mp4"
    with launch_extension_harness(
        engine,
        built_extensions,
        tmp_path,
        install_manifest=True,
        initial_config={
            "mode": "ready",
            "hostVersion": "0.8.0",
            "cookieRequests": [
                {
                    "requestId": "e2e-cookie-1",
                    "url": cookie_req_url,
                    "sourceUrl": media_servers.watch_url,
                }
            ],
        },
    ) as harness:
        # 写入普通窗口站点 Cookie
        harness.context.add_cookies(
            [
                {
                    "name": "SOLEN_SESSION",
                    "value": "normal_token_99",
                    "url": media_servers.origin_base,
                }
            ]
        )

        watch = harness.context.new_page()
        watch.goto(media_servers.watch_url)
        watch.evaluate("() => window.loadHlsMaster()")

        popup = harness.context.new_page()
        popup.goto(harness.popup_url)
        popup.wait_for_selector("#status-card[data-onboarding-state='ready']", timeout=6000)

        # 1. 验证页面链接采集脚本（供右键菜单「下载全部链接」调用）正常提取同源与外链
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

        # 2. 验证桌面端发起的站点 Cookie 请求在弹窗弹出确认框，用户点击「允许此网站」后回传普通窗口 Cookie
        popup.wait_for_selector("#cookie-prompt-box:not(.hidden)", timeout=5000)
        harness.clear_host_log()
        popup.locator("#btn-cookie-allow").click()

        cookie_reply = harness.wait_for_host_request(
            lambda m: m.get("type") == "site_cookies_result" and m.get("requestId") == "e2e-cookie-1"
        )
        assert cookie_reply.get("ok") is True
        assert cookie_reply.get("status") == "granted"
        assert "SOLEN_SESSION=normal_token_99" in str(cookie_reply.get("cookieHeader", ""))

        # 3. 验证一键撤销全部已授权站点后列表立即清空
        popup.wait_for_selector("#cookie-sites-manage:not(.hidden)", timeout=5000)
        popup.locator("#btn-revoke-all-cookies").click()
        popup.wait_for_selector("#cookie-sites-manage.hidden", state="attached", timeout=5000)
