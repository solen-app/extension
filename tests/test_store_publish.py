"""验证 Microsoft Edge Add-ons Publish API v1.1 与 Chrome Web Store API v2 自动发布逻辑（本地回环 Mock）。"""

from __future__ import annotations

import http.server
import json
import sys
import threading
from pathlib import Path
from typing import Any

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import store_publish


class _MockStoreState:
    def __init__(self) -> None:
        self.edge_mode: str = "ok"
        self.chrome_mode: str = "ok"
        self.edge_upload_polls: int = 0
        self.chrome_status_polls: int = 0
        self.chrome_cancel_calls: int = 0
        self.chrome_upload_calls: int = 0
        self.chrome_pending_polls_after_cancel: int = 0
        self.requests: list[tuple[str, str, dict[str, str]]] = []


def _start_mock_server(state: _MockStoreState) -> tuple[http.server.ThreadingHTTPServer, str]:
    class _Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:
            return

        def _send_json(
            self,
            code: int,
            payload: dict[str, Any],
            extra_headers: dict[str, str] | None = None,
        ) -> None:
            body = json.dumps(payload).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            for k, v in (extra_headers or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:
            hdrs = {k.lower(): v for k, v in self.headers.items()}
            state.requests.append(("GET", self.path, hdrs))

            if self.path.endswith("/draft/package/operations/op-up-1"):
                state.edge_upload_polls += 1
                if state.edge_mode == "upload_fail":
                    self._send_json(200, {"status": "Failed", "message": "Invalid manifest"})
                elif state.edge_upload_polls == 1:
                    self._send_json(200, {"status": "InProgress"})
                else:
                    self._send_json(200, {"status": "Succeeded"})
                return

            if self.path.endswith("/submissions/operations/op-pub-1"):
                self._send_json(200, {"status": "Succeeded"})
                return

            if self.path.endswith(":fetchStatus"):
                state.chrome_status_polls += 1
                if state.chrome_mode == "in_review":
                    self._send_json(200, {"submittedItemRevisionStatus": {"state": "PENDING_REVIEW"}})
                elif state.chrome_mode == "replace_pending":
                    if state.chrome_cancel_calls == 0:
                        self._send_json(200, {"submittedItemRevisionStatus": {"state": "PENDING_REVIEW"}})
                    elif state.chrome_pending_polls_after_cancel == 0:
                        state.chrome_pending_polls_after_cancel += 1
                        self._send_json(200, {"submittedItemRevisionStatus": {"state": "PENDING_REVIEW"}})
                    else:
                        self._send_json(200, {"submittedItemRevisionStatus": {"state": "CANCELLED"}})
                elif state.chrome_mode == "cancel_timeout":
                    self._send_json(200, {"submittedItemRevisionStatus": {"state": "PENDING_REVIEW"}})
                elif state.chrome_mode == "upload_race_replace":
                    if state.chrome_cancel_calls == 0:
                        self._send_json(200, {"publishedItemRevisionStatus": {"state": "PUBLISHED"}})
                    else:
                        self._send_json(200, {"submittedItemRevisionStatus": {"state": "CANCELLED"}})
                elif state.chrome_mode == "async_upload":
                    if state.chrome_status_polls == 1:
                        self._send_json(200, {"publishedItemRevisionStatus": {"state": "PUBLISHED"}})
                    elif state.chrome_status_polls == 2:
                        self._send_json(200, {"lastAsyncUploadState": "IN_PROGRESS"})
                    else:
                        self._send_json(200, {"lastAsyncUploadState": "SUCCEEDED"})
                else:
                    self._send_json(200, {"publishedItemRevisionStatus": {"state": "PUBLISHED"}})
                return

            self._send_json(404, {"error": "not found"})

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            _ = self.rfile.read(length) if length > 0 else b""
            hdrs = {k.lower(): v for k, v in self.headers.items()}
            state.requests.append(("POST", self.path, hdrs))

            if self.path == "/oauth/token":
                self._send_json(200, {"access_token": "mock-chrome-token"})
                return

            if self.path.endswith("/submissions/draft/package"):
                assert hdrs.get("authorization") == "ApiKey secret-key"
                assert hdrs.get("x-clientid") == "edge-client-1"
                if state.edge_mode == "in_review":
                    self._send_json(409, {"message": "Submission is currently InReview"})
                    return
                self._send_json(202, {}, {"Location": "op-up-1"})
                return

            if self.path.endswith("/submissions"):
                self._send_json(202, {}, {"Location": "https://api.example/operations/op-pub-1"})
                return

            if self.path.endswith(":cancelSubmission"):
                assert hdrs.get("authorization") == "Bearer mock-chrome-token"
                state.chrome_cancel_calls += 1
                if state.chrome_mode == "cancel_fail":
                    self._send_json(500, {"error": {"message": "Internal cancel error"}})
                    return
                self._send_json(200, {})
                return

            if self.path.endswith(":upload"):
                assert hdrs.get("authorization") == "Bearer mock-chrome-token"
                state.chrome_upload_calls += 1
                if state.chrome_mode == "upload_race_replace" and state.chrome_upload_calls == 1:
                    self._send_json(409, {"error": {"message": "Item is currently PENDING_REVIEW"}})
                    return
                if state.chrome_mode == "async_upload":
                    self._send_json(200, {"uploadState": "IN_PROGRESS", "crxVersion": "1.0.3"})
                else:
                    self._send_json(200, {"uploadState": "SUCCEEDED", "crxVersion": "1.0.3"})
                return

            if self.path.endswith(":publish"):
                assert hdrs.get("authorization") == "Bearer mock-chrome-token"
                self._send_json(200, {"state": "PENDING_REVIEW"})
                return

            self._send_json(404, {"error": "not found"})

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    port = int(srv.server_address[1])
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    return srv, f"http://127.0.0.1:{port}"


def test_edge_publish_happy_path_in_review_skip_and_failure(tmp_path: Path) -> None:
    zip_file = tmp_path / "ext.zip"
    zip_file.write_bytes(b"PK\x03\x04mockzip")

    state = _MockStoreState()
    srv, base = _start_mock_server(state)
    try:
        res = store_publish.publish_edge(
            zip_path=zip_file,
            product_id="09290f4f-1153-45ab-a9d6-82b9deb78a58",
            client_id="edge-client-1",
            api_key="secret-key",
            notes="Release 1.0.2",
            api_base=base,
            poll_interval_sec=0.01,
            poll_timeout_sec=5.0,
        )
        assert res["status"] == "submitted"
        assert res["upload_operation_id"] == "op-up-1"
        assert res["publish_operation_id"] == "op-pub-1"

        state.edge_mode = "in_review"
        skipped = store_publish.publish_edge(
            zip_path=zip_file,
            product_id="09290f4f-1153-45ab-a9d6-82b9deb78a58",
            client_id="edge-client-1",
            api_key="secret-key",
            api_base=base,
            poll_interval_sec=0.01,
        )
        assert skipped["status"] == "skipped_in_review"

        state.edge_mode = "upload_fail"
        with pytest.raises(store_publish.StorePublishError, match="Invalid manifest"):
            store_publish.publish_edge(
                zip_path=zip_file,
                product_id="09290f4f-1153-45ab-a9d6-82b9deb78a58",
                client_id="edge-client-1",
                api_key="secret-key",
                api_base=base,
                poll_interval_sec=0.01,
            )
    finally:
        srv.shutdown()
        srv.server_close()


def test_chrome_publish_async_upload_and_in_review_skip(tmp_path: Path) -> None:
    zip_file = tmp_path / "ext.zip"
    zip_file.write_bytes(b"PK\x03\x04mockzip")

    state = _MockStoreState()
    state.chrome_mode = "async_upload"
    srv, base = _start_mock_server(state)
    try:
        res = store_publish.publish_chrome(
            zip_path=zip_file,
            publisher_id="pub-123",
            extension_id="ext-abc",
            client_id="cid",
            client_secret="csec",
            refresh_token="rtok",
            api_base=base,
            token_url=f"{base}/oauth/token",
            poll_interval_sec=0.01,
            poll_timeout_sec=5.0,
        )
        assert res["status"] == "submitted"
        assert res["crx_version"] == "1.0.3"
        assert res["state"] == "PENDING_REVIEW"

        state.chrome_mode = "in_review"
        skipped = store_publish.publish_chrome(
            zip_path=zip_file,
            publisher_id="pub-123",
            extension_id="ext-abc",
            client_id="cid",
            client_secret="csec",
            refresh_token="rtok",
            api_base=base,
            token_url=f"{base}/oauth/token",
            poll_interval_sec=0.01,
        )
        assert skipped["status"] == "skipped_in_review"
        assert state.chrome_cancel_calls == 0
    finally:
        srv.shutdown()
        srv.server_close()


def test_chrome_publish_replace_pending_cancels_and_resubmits(tmp_path: Path) -> None:
    zip_file = tmp_path / "ext.zip"
    zip_file.write_bytes(b"PK\x03\x04mockzip")

    state = _MockStoreState()
    state.chrome_mode = "replace_pending"
    srv, base = _start_mock_server(state)
    try:
        res = store_publish.publish_chrome(
            zip_path=zip_file,
            publisher_id="pub-123",
            extension_id="ext-abc",
            client_id="cid",
            client_secret="csec",
            refresh_token="rtok",
            replace_pending=True,
            api_base=base,
            token_url=f"{base}/oauth/token",
            poll_interval_sec=0.01,
            poll_timeout_sec=5.0,
        )
        assert res["status"] == "submitted"
        assert res["cancelled_pending"] is True
        assert res["crx_version"] == "1.0.3"
        assert state.chrome_cancel_calls == 1
        assert state.chrome_pending_polls_after_cancel == 1

        # 上传阶段竞态遇到 409 PENDING_REVIEW 冲突时也能自动取消并重试上传
        state.chrome_mode = "upload_race_replace"
        state.chrome_cancel_calls = 0
        state.chrome_upload_calls = 0
        race_res = store_publish.publish_chrome(
            zip_path=zip_file,
            publisher_id="pub-123",
            extension_id="ext-abc",
            client_id="cid",
            client_secret="csec",
            refresh_token="rtok",
            replace_pending=True,
            api_base=base,
            token_url=f"{base}/oauth/token",
            poll_interval_sec=0.01,
            poll_timeout_sec=5.0,
        )
        assert race_res["status"] == "submitted"
        assert race_res["cancelled_pending"] is True
        assert state.chrome_cancel_calls == 1
        assert state.chrome_upload_calls == 2

        # 取消后持续停留在 PENDING_REVIEW 时应超时报错
        state.chrome_mode = "cancel_timeout"
        state.chrome_cancel_calls = 0
        with pytest.raises(store_publish.StorePublishError, match="轮询超时"):
            store_publish.publish_chrome(
                zip_path=zip_file,
                publisher_id="pub-123",
                extension_id="ext-abc",
                client_id="cid",
                client_secret="csec",
                refresh_token="rtok",
                replace_pending=True,
                api_base=base,
                token_url=f"{base}/oauth/token",
                poll_interval_sec=0.01,
                poll_timeout_sec=0.03,
            )
    finally:
        srv.shutdown()
        srv.server_close()
