"""基于本机回环 Mock AMO HTTP 服务器与离线本地 bare Git 仓库的 `amo_sign.py` 端到端单元测试。"""

from __future__ import annotations

import base64
import hashlib
import hmac
import http.server
import io
import json
import os
import subprocess
import threading
import zipfile
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

import amo_sign
import browser_ext


def _b64url_decode(segment: str) -> bytes:
    padding = "=" * ((4 - len(segment) % 4) % 4)
    return base64.urlsafe_b64decode(segment + padding)


def _verify_hs256_jwt(auth_header: str, expected_issuer: str, secret: str) -> dict[str, Any]:
    assert auth_header.startswith("JWT "), f"缺少 JWT 前缀：{auth_header!r}"
    token = auth_header.removeprefix("JWT ").strip()
    parts = token.split(".")
    assert len(parts) == 3
    header_b64, payload_b64, sig_b64 = parts

    expected_sig = hmac.new(
        secret.encode("utf-8"),
        f"{header_b64}.{payload_b64}".encode("ascii"),
        hashlib.sha256,
    ).digest()
    assert hmac.compare_digest(_b64url_decode(sig_b64), expected_sig), "JWT HMAC-SHA256 签名不匹配"

    header = json.loads(_b64url_decode(header_b64).decode("utf-8"))
    assert header == {"alg": "HS256", "typ": "JWT"}

    payload = json.loads(_b64url_decode(payload_b64).decode("utf-8"))
    assert isinstance(payload, dict)
    assert payload["iss"] == expected_issuer
    assert isinstance(payload["jti"], str) and len(payload["jti"]) >= 16
    assert isinstance(payload["iat"], int)
    assert isinstance(payload["exp"], int)
    assert 0 < payload["exp"] - payload["iat"] <= amo_sign.MAX_JWT_TTL_SEC
    return payload


def _make_signed_xpi_from_uploaded_zip(uploaded_zip_bytes: bytes, *, corrupt_hash: bool = False) -> tuple[bytes, str]:
    """模拟 Mozilla AMO 签名服务：在上传的扩展包内注入 `META-INF/mozilla.rsa` 与 `META-INF/cose.sig`。"""
    out_buf = io.BytesIO()
    with (
        zipfile.ZipFile(io.BytesIO(uploaded_zip_bytes), "r") as src_zf,
        zipfile.ZipFile(out_buf, "w", compression=zipfile.ZIP_DEFLATED) as dst_zf,
    ):
        for name in src_zf.namelist():
            dst_zf.writestr(name, src_zf.read(name))
        dst_zf.writestr("META-INF/manifest.mf", b"Manifest-Version: 1.0\n")
        dst_zf.writestr("META-INF/mozilla.rsa", b"MOCK-MOZILLA-PKCS7-SIGNATURE")
        dst_zf.writestr("META-INF/cose.sig", b"MOCK-MOZILLA-COSE-SIGNATURE")
    signed_bytes = out_buf.getvalue()
    digest = "0" * 64 if corrupt_hash else hashlib.sha256(signed_bytes).hexdigest()
    return signed_bytes, f"sha256:{digest}"


@dataclass
class MockAmoState:
    issuer: str = "user:98765:42"
    secret: str = "mock-amo-jwt-secret-key-for-local-loopback-only"
    validation_polls_before_ready: int = 2
    approval_polls_before_ready: int = 2
    validation_valid: bool = True
    approval_status: str = "public"
    corrupt_download_hash: bool = False
    omit_download_hash: bool = False
    transient_503_once: bool = False
    redirect_download_to_cdn: bool = True
    direct_cdn_download_url: bool = False
    use_latest_unlisted_version_key: bool = True

    seen_jtis: list[str] = field(default_factory=list)
    uploaded_channel: str = ""
    uploaded_filename: str = ""
    uploaded_zip_bytes: bytes = b""
    signed_xpi_bytes: bytes = b""
    signed_xpi_hash: str = ""
    validation_polls: int = 0
    approval_polls: int = 0
    cdn_saw_authorization_header: bool = False
    put_addon_id: str = ""
    put_payload: dict[str, Any] = field(default_factory=dict)
    _sent_transient_503: bool = False


def _extract_multipart_fields(content_type: str, body: bytes) -> tuple[str, str, bytes]:
    marker = "boundary="
    assert marker in content_type
    boundary = content_type.split(marker, 1)[1].strip().strip('"').encode("ascii")
    raw_parts = body.split(b"--" + boundary)
    channel = ""
    filename = ""
    file_data = b""
    for part in raw_parts:
        stripped = part.strip(b"\r\n")
        if not stripped or stripped == b"--":
            continue
        header_blob, content = stripped.split(b"\r\n\r\n", 1)
        header_text = header_blob.decode("utf-8")
        if 'name="channel"' in header_text:
            channel = content.decode("utf-8")
        elif 'name="upload"' in header_text:
            for seg in header_text.split(";"):
                seg = seg.strip()
                if seg.startswith('filename="'):
                    filename = seg.removeprefix('filename="').split('"', 1)[0]
            file_data = content
    return channel, filename, file_data


@contextmanager
def run_mock_amo_servers(state: MockAmoState) -> Iterator[str]:
    """启动本机回环 Mock AMO API 服务器与跨源模拟 CDN 服务器（测试重定向鉴权头剥离）。"""
    lock = threading.Lock()

    class _CdnHandler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:
            return

        def do_GET(self) -> None:
            with lock:
                if self.headers.get("Authorization"):
                    state.cdn_saw_authorization_header = True
                payload = state.signed_xpi_bytes
            self.send_response(200)
            self.send_header("Content-Type", "application/x-xpinstall")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

    cdn_srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _CdnHandler)
    cdn_port = int(cdn_srv.server_address[1])

    class _AmoHandler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:
            return

        def _send_json(self, code: int, obj: dict[str, Any]) -> None:
            raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _authenticate(self) -> bool:
            auth = self.headers.get("Authorization", "")
            try:
                payload = _verify_hs256_jwt(auth, state.issuer, state.secret)
            except AssertionError as exc:
                self._send_json(401, {"detail": str(exc)})
                return False
            with lock:
                jti = str(payload["jti"])
                if jti in state.seen_jtis:
                    self._send_json(401, {"detail": "Replayed JWT jti"})
                    return False
                state.seen_jtis.append(jti)
            return True

        def do_POST(self) -> None:
            if not self._authenticate():
                return
            if self.path != "/api/v5/addons/upload/":
                self._send_json(404, {"detail": f"Unknown POST {self.path}"})
                return
            length = int(self.headers.get("Content-Length", "0"))
            body = self.rfile.read(length)
            channel, filename, file_bytes = _extract_multipart_fields(self.headers.get("Content-Type", ""), body)
            signed_bytes, signed_hash = _make_signed_xpi_from_uploaded_zip(
                file_bytes,
                corrupt_hash=state.corrupt_download_hash,
            )
            with lock:
                state.uploaded_channel = channel
                state.uploaded_filename = filename
                state.uploaded_zip_bytes = file_bytes
                state.signed_xpi_bytes = signed_bytes
                state.signed_xpi_hash = signed_hash
            self._send_json(
                201,
                {
                    "uuid": "upload-uuid-080",
                    "channel": channel,
                    "processed": False,
                    "valid": False,
                    "validation": {},
                },
            )

        def do_PUT(self) -> None:
            if not self._authenticate():
                return
            prefix = "/api/v5/addons/addon/"
            if not (self.path.startswith(prefix) and self.path.endswith("/")):
                self._send_json(404, {"detail": f"Unknown PUT {self.path}"})
                return
            addon_seg = self.path[len(prefix) : -1]
            length = int(self.headers.get("Content-Length", "0"))
            payload = json.loads(self.rfile.read(length).decode("utf-8"))
            with lock:
                state.put_addon_id = addon_seg
                state.put_payload = payload
            version_payload = {
                "id": "ver-8001",
                "edit_url": "https://addons.mozilla.org/en-US/developers/addon/solen/versions/8001",
                "file": {"status": "unreviewed", "url": ""},
            }
            resp_key = "latest_unlisted_version" if state.use_latest_unlisted_version_key else "version"
            self._send_json(
                202,
                {
                    "guid": "browser-extension@solenapp.org",
                    resp_key: version_payload,
                },
            )

        def do_GET(self) -> None:
            if not self._authenticate():
                return
            amo_port = int(amo_srv.server_address[1])
            with lock:
                if state.transient_503_once and not state._sent_transient_503:
                    state._sent_transient_503 = True
                    self._send_json(503, {"detail": "Temporary maintenance"})
                    return

            if self.path == "/api/v5/addons/upload/upload-uuid-080/":
                with lock:
                    state.validation_polls += 1
                    done = state.validation_polls >= state.validation_polls_before_ready
                    valid = state.validation_valid
                self._send_json(
                    200,
                    {
                        "uuid": "upload-uuid-080",
                        "channel": "unlisted",
                        "processed": done,
                        "valid": done and valid,
                        "validation": {} if valid else {"errors": 1, "messages": [{"id": ["MANIFEST_INVALID"]}]},
                    },
                )
                return

            if self.path == "/api/v5/addons/addon/browser-extension%40solenapp.org/versions/ver-8001/":
                with lock:
                    state.approval_polls += 1
                    ready = state.approval_polls >= state.approval_polls_before_ready
                    target_status = state.approval_status if ready else "unreviewed"
                    signed_hash = state.signed_xpi_hash
                dl_url = (
                    f"http://127.0.0.1:{cdn_port}/files/8001/solen.xpi"
                    if state.direct_cdn_download_url
                    else f"http://127.0.0.1:{amo_port}/api/v5/downloads/file/8001/solen.xpi"
                )
                file_hash = "" if state.omit_download_hash else signed_hash
                self._send_json(
                    200,
                    {
                        "id": "ver-8001",
                        "file": {
                            "status": target_status,
                            "url": dl_url if target_status == "public" else "",
                            "hash": file_hash if target_status == "public" else "",
                        },
                    },
                )
                return

            if self.path == "/api/v5/downloads/file/8001/solen.xpi":
                if state.redirect_download_to_cdn:
                    self.send_response(302)
                    self.send_header("Location", f"http://127.0.0.1:{cdn_port}/files/8001/solen.xpi")
                    self.end_headers()
                    return
                with lock:
                    payload = state.signed_xpi_bytes
                self.send_response(200)
                self.send_header("Content-Type", "application/x-xpinstall")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
                return

            self._send_json(404, {"detail": f"Unknown GET {self.path}"})

    amo_srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _AmoHandler)
    amo_port = int(amo_srv.server_address[1])
    t_amo = threading.Thread(target=amo_srv.serve_forever, daemon=True)
    t_cdn = threading.Thread(target=cdn_srv.serve_forever, daemon=True)
    t_amo.start()
    t_cdn.start()
    try:
        yield f"http://127.0.0.1:{amo_port}/api/v5/"
    finally:
        amo_srv.shutdown()
        cdn_srv.shutdown()
        amo_srv.server_close()
        cdn_srv.server_close()


def test_build_amo_jwt_structure_signature_and_ttl_bounds() -> None:
    token = amo_sign.build_amo_jwt(
        "user:12345:67",
        "top-secret-hmac",
        now=1_766_000_000,
        ttl_sec=240,
        nonce="fixed-nonce-0123456789abcdef",
    )
    payload = _verify_hs256_jwt(f"JWT {token}", "user:12345:67", "top-secret-hmac")
    assert payload == {
        "iss": "user:12345:67",
        "jti": "fixed-nonce-0123456789abcdef",
        "iat": 1_766_000_000,
        "exp": 1_766_000_240,
    }

    with pytest.raises(ValueError, match="有效期"):
        amo_sign.build_amo_jwt("user:1", "sec", ttl_sec=301)
    with pytest.raises(ValueError, match="issuer"):
        amo_sign.build_amo_jwt("  ", "sec")
    with pytest.raises(ValueError, match="secret"):
        amo_sign.build_amo_jwt("user:1", " ")
    with pytest.raises(ValueError, match="HTTPS"):
        amo_sign.validate_endpoint_url("http://addons.mozilla.org/api/v5/")


def test_unlisted_zip_injects_update_url_without_polluting_listed_manifest(tmp_path: Path) -> None:
    unlisted_a = tmp_path / "a.zip"
    unlisted_b = tmp_path / "b.zip"
    meta = amo_sign.build_unlisted_firefox_zip(unlisted_a)
    amo_sign.build_unlisted_firefox_zip(unlisted_b)
    assert unlisted_a.read_bytes() == unlisted_b.read_bytes()
    assert meta["firefox_id"] == "browser-extension@solenapp.org"

    with zipfile.ZipFile(unlisted_a) as zf:
        names = set(zf.namelist())
        assert "manifest.chromium.json" not in names
        assert "manifest.firefox.json" not in names
        assert "manifest.safari.json" not in names
        unlisted_manifest = json.loads(zf.read("manifest.json").decode("utf-8"))
    assert (
        unlisted_manifest["browser_specific_settings"]["gecko"]["update_url"]
        == "https://solenapp.org/extensions/updates.json"
    )

    # 原始公开商店清单必须不含 update_url，避免 AMO listed 审核失败
    listed_manifest = json.loads((browser_ext.EXT_SRC / "manifest.firefox.json").read_text(encoding="utf-8"))
    assert "update_url" not in listed_manifest["browser_specific_settings"]["gecko"]


def test_end_to_end_amo_sign_polling_download_updates_json_and_isolated_site_sync(tmp_path: Path) -> None:
    state = MockAmoState(
        validation_polls_before_ready=2,
        approval_polls_before_ready=2,
        transient_503_once=True,
        redirect_download_to_cdn=True,
    )
    rel_dir = tmp_path / "release"
    ver = browser_ext.verify_extension()["version"]
    browser_ext.package_release(rel_dir, tag=f"v{ver}")
    sums_path = rel_dir / "SHA256SUMS"

    prev_updates = tmp_path / "prev_updates.json"
    prev_updates.write_text(
        json.dumps(
            {
                "addons": {
                    "browser-extension@solenapp.org": {
                        "updates": [
                            {
                                "version": "0.7.5",
                                "update_link": "https://solenapp.org/extensions/solen-extension-firefox-0.7.5.xpi",
                                "update_hash": "sha256:" + ("a" * 64),
                                "applications": {"gecko": {"strict_min_version": "115.0"}},
                            }
                        ]
                    }
                }
            }
        ),
        encoding="utf-8",
    )

    with run_mock_amo_servers(state) as mock_base_url:
        client = amo_sign.AmoV5Client(
            issuer=state.issuer,
            secret=state.secret,
            base_url=mock_base_url,
            poll_initial_sec=0.01,
            poll_max_interval_sec=0.05,
        )
        res = amo_sign.sign_unlisted_firefox_release(
            rel_dir,
            client=client,
            existing_updates_path=prev_updates,
            sha256sums_path=sums_path,
        )

    assert state.uploaded_channel == "unlisted"
    assert state.uploaded_filename == f"solen-extension-firefox-unlisted-{ver}.zip"
    assert state.put_addon_id == "browser-extension%40solenapp.org"
    assert state.put_payload == {"version": {"upload": "upload-uuid-080"}}
    assert state.validation_polls == 2
    assert state.approval_polls == 2
    assert len(state.seen_jtis) >= 6
    # 跨源重定向至模拟 CDN 时严禁携带 AMO JWT Authorization 头
    assert state.cdn_saw_authorization_header is False

    assert res.xpi_path == rel_dir / f"solen-extension-firefox-{ver}.xpi"
    assert res.xpi_path.is_file()
    assert res.xpi_sha256 == browser_ext.sha256_hex(res.xpi_path)
    assert res.update_link == f"https://solenapp.org/extensions/solen-extension-firefox-{ver}.xpi"

    updates_doc = json.loads(res.updates_json_path.read_text(encoding="utf-8"))
    updates_list = updates_doc["addons"]["browser-extension@solenapp.org"]["updates"]
    assert [u["version"] for u in updates_list] == ["0.7.5", ver]
    assert updates_list[1] == {
        "version": ver,
        "update_link": f"https://solenapp.org/extensions/solen-extension-firefox-{ver}.xpi",
        "update_hash": f"sha256:{res.xpi_sha256}",
        "applications": {"gecko": {"strict_min_version": "115.0"}},
    }

    sums_entries = dict(
        line.split("  ", 1)[::-1] for line in sums_path.read_text(encoding="utf-8").splitlines() if line.strip()
    )
    assert sorted(sums_entries) == [
        f"solen-extension-chromium-{ver}.zip",
        f"solen-extension-chromium-store-{ver}.zip",
        f"solen-extension-firefox-{ver}.xpi",
        f"solen-extension-firefox-{ver}.zip",
        f"solen-extension-safari-{ver}.zip",
        "updates.json",
    ]
    assert sums_entries[f"solen-extension-firefox-{ver}.xpi"] == res.xpi_sha256

    # 离线物理隔离 Git bare 远端测试 sync_site_checkout（严格禁用系统/全局凭据助手，仅触碰 tmp_path）
    isolated_gitconfig = tmp_path / "isolated.gitconfig"
    isolated_gitconfig.write_text(
        "[user]\n\tname = Solen Test Bot\n\temail = bot@solen.local\n[credential]\n\thelper =\n",
        encoding="utf-8",
    )
    git_env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(tmp_path),
        "GIT_CONFIG_GLOBAL": str(isolated_gitconfig),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_TERMINAL_PROMPT": "0",
    }

    bare_remote = tmp_path / "site-remote.git"
    site_seed = tmp_path / "site-seed"
    site_work = tmp_path / "site-work"
    subprocess.run(["git", "init", "--bare", "-b", "main", str(bare_remote)], env=git_env, check=True)
    subprocess.run(["git", "clone", str(bare_remote), str(site_seed)], env=git_env, check=True)
    (site_seed / "public" / "extensions").mkdir(parents=True)
    (site_seed / "public" / "extensions" / "updates.json").write_text(
        json.dumps({"addons": {"browser-extension@solenapp.org": {"updates": []}}}, indent=2) + "\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "-C", str(site_seed), "add", "."], env=git_env, check=True)
    subprocess.run(["git", "-C", str(site_seed), "commit", "-m", "chore: init site"], env=git_env, check=True)
    subprocess.run(["git", "-C", str(site_seed), "push", "-u", "origin", "main"], env=git_env, check=True)
    subprocess.run(["git", "clone", str(bare_remote), str(site_work)], env=git_env, check=True)

    sync_first = amo_sign.sync_site_checkout(
        site_dir=site_work,
        xpi_path=res.xpi_path,
        version=ver,
        commit=True,
        push=True,
        git_env=git_env,
    )
    assert sync_first["changed"] is True
    assert sync_first["branch"] == f"chore/firefox-xpi-v{ver}"
    assert len(sync_first["commit"]) == 40

    # 验证本地 bare 远端已收到新分支，且再次同步同一签名包为幂等无空提交
    remote_ref = subprocess.run(
        ["git", "--git-dir", str(bare_remote), "rev-parse", f"refs/heads/chore/firefox-xpi-v{ver}"],
        env=git_env,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    assert remote_ref == sync_first["commit"]

    sync_second = amo_sign.sync_site_checkout(
        site_dir=site_work,
        xpi_path=res.xpi_path,
        version=ver,
        commit=True,
        push=True,
        git_env=git_env,
    )
    assert sync_second["changed"] is False

    # 验证在 shallow clone 场景下远端同名分支已存在时再次补签推送（--force-with-lease 需先 fetch 建立 lease）
    shallow_work = tmp_path / "site-shallow"
    subprocess.run(
        ["git", "clone", "--depth=1", f"file://{bare_remote}", str(shallow_work)],
        env=git_env,
        check=True,
    )
    sync_shallow = amo_sign.sync_site_checkout(
        site_dir=shallow_work,
        xpi_path=res.xpi_path,
        version=ver,
        commit=True,
        push=True,
        git_env=git_env,
    )
    assert sync_shallow["changed"] is True
    assert len(sync_shallow["commit"]) == 40
    assert (res.xpi_path.stat().st_mode & 0o777) == 0o644


def test_amo_sign_error_propagation_on_validation_rejection_and_hash_mismatch(tmp_path: Path) -> None:
    # 1. 静态校验失败 -> AmoValidationError 且不残留任何伪产物
    bad_val_state = MockAmoState(validation_polls_before_ready=1, validation_valid=False)
    out_val = tmp_path / "out_val"
    with run_mock_amo_servers(bad_val_state) as base_url:
        client = amo_sign.AmoV5Client(
            issuer=bad_val_state.issuer,
            secret=bad_val_state.secret,
            base_url=base_url,
            poll_initial_sec=0.01,
        )
        with pytest.raises(amo_sign.AmoValidationError, match="MANIFEST_INVALID"):
            amo_sign.sign_unlisted_firefox_release(out_val, client=client)
    assert list(out_val.iterdir()) == []

    # 2. 审核状态变为 disabled -> AmoApprovalRejectedError
    disabled_state = MockAmoState(
        validation_polls_before_ready=1,
        approval_polls_before_ready=1,
        approval_status="disabled",
    )
    out_dis = tmp_path / "out_dis"
    with run_mock_amo_servers(disabled_state) as base_url:
        client = amo_sign.AmoV5Client(
            issuer=disabled_state.issuer,
            secret=disabled_state.secret,
            base_url=base_url,
            poll_initial_sec=0.01,
        )
        with pytest.raises(amo_sign.AmoApprovalRejectedError, match="拒绝或禁用"):
            amo_sign.sign_unlisted_firefox_release(out_dis, client=client)
    assert list(out_dis.iterdir()) == []

    # 3. 下载文件 SHA-256 与 AMO 声明不符 -> AmoError 且不落盘损坏 .xpi
    corrupt_state = MockAmoState(
        validation_polls_before_ready=1,
        approval_polls_before_ready=1,
        corrupt_download_hash=True,
    )
    out_hash = tmp_path / "out_hash"
    with run_mock_amo_servers(corrupt_state) as base_url:
        client = amo_sign.AmoV5Client(
            issuer=corrupt_state.issuer,
            secret=corrupt_state.secret,
            base_url=base_url,
            poll_initial_sec=0.01,
        )
        with pytest.raises(amo_sign.AmoError, match="SHA-256 校验失败"):
            amo_sign.sign_unlisted_firefox_release(out_hash, client=client)
    assert list(out_hash.iterdir()) == []

    # 4. 首次下载 URL 即跨源指向 CDN 时严禁发送 Authorization 头
    direct_cdn_state = MockAmoState(
        validation_polls_before_ready=1,
        approval_polls_before_ready=1,
        direct_cdn_download_url=True,
        use_latest_unlisted_version_key=False,
    )
    out_direct_cdn = tmp_path / "out_direct_cdn"
    with run_mock_amo_servers(direct_cdn_state) as base_url:
        client = amo_sign.AmoV5Client(
            issuer=direct_cdn_state.issuer,
            secret=direct_cdn_state.secret,
            base_url=base_url,
            poll_initial_sec=0.01,
        )
        amo_sign.sign_unlisted_firefox_release(out_direct_cdn, client=client)
    assert direct_cdn_state.cdn_saw_authorization_header is False

    # 5. AMO 未返回 file.hash 时拒绝静默跳过哈希核验
    no_hash_state = MockAmoState(
        validation_polls_before_ready=1,
        approval_polls_before_ready=1,
        omit_download_hash=True,
    )
    out_no_hash = tmp_path / "out_no_hash"
    with run_mock_amo_servers(no_hash_state) as base_url:
        client = amo_sign.AmoV5Client(
            issuer=no_hash_state.issuer,
            secret=no_hash_state.secret,
            base_url=base_url,
            poll_initial_sec=0.01,
        )
        with pytest.raises(amo_sign.AmoError, match="SHA-256"):
            amo_sign.sign_unlisted_firefox_release(out_no_hash, client=client)
    assert list(out_no_hash.iterdir()) == []

    # 6. 鉴权失败（错误 secret）-> AmoApiError(401)
    auth_state = MockAmoState()
    with run_mock_amo_servers(auth_state) as base_url:
        bad_client = amo_sign.AmoV5Client(
            issuer=auth_state.issuer,
            secret="wrong-secret",
            base_url=base_url,
            poll_initial_sec=0.01,
        )
        with pytest.raises(amo_sign.AmoApiError) as exc_info:
            amo_sign.sign_unlisted_firefox_release(tmp_path / "out_auth", client=bad_client)
        assert exc_info.value.status == 401


def test_publish_listed_firefox_release_uploads_without_update_url_and_sends_metadata() -> None:
    state = MockAmoState(
        validation_polls_before_ready=1,
        use_latest_unlisted_version_key=False,
    )
    with run_mock_amo_servers(state) as base_url:
        client = amo_sign.AmoV5Client(
            issuer=state.issuer,
            secret=state.secret,
            base_url=base_url,
            poll_initial_sec=0.01,
        )
        res = amo_sign.publish_listed_firefox_release(client=client)

    assert state.uploaded_channel == "listed"
    with zipfile.ZipFile(io.BytesIO(state.uploaded_zip_bytes), "r") as zf:
        uploaded_manifest = json.loads(zf.read("manifest.json").decode("utf-8"))
    assert "update_url" not in uploaded_manifest["browser_specific_settings"]["gecko"]

    assert state.put_addon_id == "browser-extension%40solenapp.org"
    assert state.put_payload["categories"] == {"firefox": ["download-management", "photos-music-videos"]}
    assert set(state.put_payload["name"].keys()) == {"en-US", "zh-CN", "zh-TW"}
    assert set(state.put_payload["summary"].keys()) == {"en-US", "zh-CN", "zh-TW"}
    assert state.put_payload["version"]["upload"] == "upload-uuid-080"
    assert state.put_payload["version"]["license"] == "MIT"
    assert "org.solenapp.solen" in state.put_payload["version"]["approval_notes"]
    assert len(state.put_payload["version"]["approval_notes"]) <= 3000
    assert res.addon_id == "browser-extension@solenapp.org"
    assert res.version_id == "ver-8001"
    assert res.status == "unreviewed"
