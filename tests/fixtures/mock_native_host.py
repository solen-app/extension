#!/usr/bin/env python3
"""供 Playwright E2E 使用的 Native Messaging 模拟宿主进程（4 字节本机字节序长度前缀 JSON 帧）。"""

from __future__ import annotations

import json
import os
import struct
import sys
from pathlib import Path
from typing import Any

DEFAULT_RULES: dict[str, Any] = {
    "autoTakeover": True,
    "minSizeBytes": 2_000_000,
    "extensions": ["zip", "mp4", "mkv"],
    "excludedSites": ["internal.corp.example"],
}

DEFAULT_CAPABILITIES: list[str] = [
    "choose_video",
    "site_cookies",
    "stream_manifest",
    "preferred_quality",
    "scoped_cookies",
    "cookie_push",
]


def load_config() -> dict[str, Any]:
    cfg_path = os.environ.get("SOLEN_MOCK_HOST_CONFIG", "").strip()
    if not cfg_path:
        return {}
    path = Path(cfg_path)
    if not path.is_file():
        return {}
    try:
        parsed = json.loads(path.read_text(encoding="utf-8"))
        return parsed if isinstance(parsed, dict) else {}
    except (OSError, ValueError):
        return {}


def append_request_log(frame: dict[str, Any]) -> None:
    log_path = os.environ.get("SOLEN_MOCK_HOST_LOG", "").strip()
    if not log_path:
        return
    path = Path(log_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(frame, ensure_ascii=False) + "\n"
    with path.open("a", encoding="utf-8") as fh:
        fh.write(line)


def read_frame() -> dict[str, Any] | None:
    header = sys.stdin.buffer.read(4)
    if len(header) == 0:
        return None
    if len(header) != 4:
        raise RuntimeError("Incomplete Native Messaging frame header")
    (length,) = struct.unpack("=I", header)
    if length == 0 or length > 1024 * 1024:
        raise RuntimeError(f"Invalid Native Messaging frame size: {length}")
    payload = sys.stdin.buffer.read(length)
    if len(payload) != length:
        raise RuntimeError("Incomplete Native Messaging frame body")
    decoded = json.loads(payload.decode("utf-8"))
    if not isinstance(decoded, dict):
        raise RuntimeError("Native Messaging frame must be a JSON object")
    return decoded


def write_frame(message: dict[str, Any]) -> None:
    encoded = json.dumps(message, ensure_ascii=False).encode("utf-8")
    sys.stdout.buffer.write(struct.pack("=I", len(encoded)))
    sys.stdout.buffer.write(encoded)
    sys.stdout.buffer.flush()


def build_response(req: dict[str, Any], cfg: dict[str, Any]) -> dict[str, Any]:
    req_id = req.get("id")
    req_type = str(req.get("type", ""))
    mode = str(cfg.get("mode", "ready"))
    host_ver = str(cfg.get("hostVersion", "0.8.0"))
    min_ext_ver = str(cfg.get("minExtensionVersion", "0.7.1"))
    rules = cfg.get("rules", DEFAULT_RULES)
    caps = cfg.get("capabilities", DEFAULT_CAPABILITIES)

    if mode == "app_not_running":
        if req_type in {"hello", "ping"}:
            return {
                "id": req_id,
                "ok": True,
                "connected": False,
                "appRunning": False,
                "hostVersion": host_ver,
                "minExtensionVersion": min_ext_ver,
            }
        return {
            "id": req_id,
            "ok": False,
            "accepted": False,
            "appRunning": False,
            "code": "app-not-running",
            "message": "Solen is not running",
        }

    if mode == "host_outdated":
        host_ver = str(cfg.get("hostVersion", "0.6.5"))
    elif mode == "extension_outdated":
        host_ver = str(cfg.get("hostVersion", "1.2.0"))
        min_ext_ver = str(cfg.get("minExtensionVersion", "0.9.0"))
    elif mode == "explicit_extension_outdated" and req_type in {"hello", "ping"}:
        return {
            "id": req_id,
            "ok": False,
            "appRunning": True,
            "code": "extension-outdated",
            "hostVersion": "1.2.0",
            "minExtensionVersion": "0.9.0",
            "message": "Extension update required",
        }

    if req_type in {"hello", "ping"}:
        cookie_reqs = cfg.get("cookieRequests", [])
        if cfg.get("consumeCookieRequests", True) and cookie_reqs:
            cfg_path = os.environ.get("SOLEN_MOCK_HOST_CONFIG", "").strip()
            if cfg_path:
                next_cfg = dict(cfg)
                next_cfg["cookieRequests"] = []
                Path(cfg_path).write_text(json.dumps(next_cfg), encoding="utf-8")
        return {
            "id": req_id,
            "ok": True,
            "connected": True,
            "appRunning": True,
            "hostVersion": host_ver,
            "minExtensionVersion": min_ext_ver,
            "protocolVersion": int(cfg.get("protocolVersion", 2)),
            "capabilities": caps,
            "chooseVideo": "choose_video" in caps,
            "cookieRequests": cookie_reqs if isinstance(cookie_reqs, list) else [],
            "rules": rules,
        }

    if req_type == "download_batch":
        return {
            "id": req_id,
            "ok": True,
            "accepted": True,
            "appRunning": True,
            "kind": "batch",
        }

    if req_type in {"download", "choose_video", "open_app", "site_cookies_result"}:
        return {
            "id": req_id,
            "ok": True,
            "accepted": True,
            "appRunning": True,
        }

    return {
        "id": req_id,
        "ok": False,
        "accepted": False,
        "appRunning": True,
        "code": "unsupported-type",
    }


def handle_push_listener(cfg: dict[str, Any]) -> int:
    push_queries = cfg.get("pushCookieQueries", [])
    if cfg.get("consumePushCookieQueries", True) and push_queries:
        cfg_path = os.environ.get("SOLEN_MOCK_HOST_CONFIG", "").strip()
        if cfg_path:
            next_cfg = dict(cfg)
            next_cfg["pushCookieQueries"] = []
            Path(cfg_path).write_text(json.dumps(next_cfg), encoding="utf-8")
    if isinstance(push_queries, list):
        for idx, query in enumerate(push_queries):
            if not isinstance(query, dict):
                continue
            write_frame(
                {
                    "id": f"host-push-{idx}",
                    "type": "query_site_cookies",
                    "requestId": str(query.get("requestId", f"push-{idx}")),
                    "url": str(query.get("url", "")),
                    "sourceUrl": str(query.get("sourceUrl", "")),
                    "incognito": bool(query.get("incognito", False)),
                }
            )
            reply = read_frame()
            if reply is None:
                return 0
            append_request_log(reply)
    # 等待扩展侧断开或结束
    while True:
        frame = read_frame()
        if frame is None:
            return 0
        append_request_log(frame)


def main() -> int:
    initial_cfg = load_config()
    if initial_cfg.get("mode") == "crash_on_start":
        return 1
    while True:
        frame = read_frame()
        if frame is None:
            return 0
        append_request_log(frame)
        cfg = load_config()
        if cfg.get("mode") == "crash_on_start":
            return 1
        if str(frame.get("type", "")) == "listen_host_queries":
            if str(cfg.get("mode", "ready")) == "app_not_running":
                write_frame({"type": "host_closing", "appRunning": False})
                return 0
            return handle_push_listener(cfg)
        reply = build_response(frame, cfg)
        write_frame(reply)


if __name__ == "__main__":
    raise SystemExit(main())
