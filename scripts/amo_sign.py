"""Mozilla Add-ons (AMO) API v5 自托管（unlisted）官方签名、校验、`updates.json` 生成与官网仓库同步工具。

采用纯 Python 标准库实现：
1. `HS256` JWT 动态签发（`iss`、`jti`、`iat`、`exp`，单次有效期不超过 300 秒）；
2. 构建注入 `browser_specific_settings.gecko.update_url` 的确定性 Firefox 自托管提交包（不修改公开商店 `listed` 清单）；
3. 对接 AMO API v5：上传 `channel=unlisted` 扩展包 -> 退避轮询校验结果 -> `PUT` 关联固定扩展 GUID 版本 ->
   退避轮询审核与签名状态 -> 跨源剥离鉴权头安全下载 `.xpi` -> 校验归档签名、清单一致性与 SHA-256；
4. 生成并按 SemVer 升序增量合并符合 Mozilla Update Manifest 规范的 `updates.json`，更新 `SHA256SUMS`，
   并可选同步提交至 `solen-app/site` 的 `public/extensions/` 目录。
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from collections.abc import Callable
from dataclasses import dataclass
from http.client import HTTPMessage, HTTPResponse
from pathlib import Path
from typing import Any, cast

import browser_ext

DEFAULT_AMO_BASE_URL = "https://addons.mozilla.org/api/v5/"
DEFAULT_SITE_EXTENSIONS_BASE_URL = "https://solenapp.org/extensions"
DEFAULT_JWT_TTL_SEC = 180
MAX_JWT_TTL_SEC = 300
MAX_XPI_BYTES = 64 * 1024 * 1024
MAX_RETRY_AFTER_SEC = 30.0
SAFE_UUID_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")
SEMVER_TRIPLE_RE = re.compile(r"^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)$")
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
SIGNATURE_ENTRIES = frozenset({"META-INF/mozilla.rsa", "META-INF/cose.sig"})


class AmoError(RuntimeError):
    """AMO 签名流程基础异常。"""


class AmoApiError(AmoError):
    """AMO HTTP 接口返回非预期状态码或响应格式异常。"""

    def __init__(self, status: int, detail: str) -> None:
        super().__init__(f"AMO API 请求失败（HTTP {status}）：{detail}")
        self.status = status
        self.detail = detail


class AmoValidationError(AmoError):
    """AMO 扩展包静态校验未通过。"""


class AmoApprovalRejectedError(AmoError):
    """AMO 签名或审核状态变为 disabled。"""


class AmoTimeoutError(AmoError):
    """AMO 校验或签名轮询超时。"""


def _b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def parse_strict_semver(version: str) -> tuple[int, int, int]:
    """解析严格三段非负整数语义化版本号，用于 `updates.json` 版本排序与校验。"""
    if version != version.strip():
        msg = f"版本号不能包含首尾空白：{version!r}"
        raise ValueError(msg)
    match = SEMVER_TRIPLE_RE.match(version)
    if not match:
        msg = f"非法语义化版本号：{version!r}"
        raise ValueError(msg)
    return (int(match.group(1)), int(match.group(2)), int(match.group(3)))


def _normalized_origin(parsed: urllib.parse.SplitResult) -> tuple[str, str, int]:
    scheme = parsed.scheme.lower()
    host = (parsed.hostname or "").lower()
    default_port = 443 if scheme == "https" else 80
    port = parsed.port if parsed.port is not None else default_port
    return (scheme, host, port)


def validate_endpoint_url(url: str, *, label: str = "URL") -> urllib.parse.SplitResult:
    """校验请求地址：外部主机强制要求 `https://`，仅本机回环地址允许 `http://`。"""
    parsed = urllib.parse.urlsplit(url)
    host = (parsed.hostname or "").lower()
    if not host:
        msg = f"{label} 缺少主机名：{url!r}"
        raise ValueError(msg)
    if parsed.username or parsed.password:
        msg = f"{label} 不允许包含凭据信息：{url!r}"
        raise ValueError(msg)
    if parsed.scheme == "https":
        return parsed
    if parsed.scheme == "http" and host in LOOPBACK_HOSTS:
        return parsed
    msg = f"{label} 必须使用 HTTPS（仅本机回环测试允许 HTTP）：{url!r}"
    raise ValueError(msg)


def build_amo_jwt(
    issuer: str,
    secret: str,
    *,
    now: int | None = None,
    ttl_sec: int = DEFAULT_JWT_TTL_SEC,
    nonce: str | None = None,
) -> str:
    """按 Mozilla AMO API v5 规范生成 `HS256` JWT（含 `iss`、`jti`、`iat`、`exp`）。"""
    clean_issuer = issuer.strip()
    clean_secret = secret.strip()
    if not clean_issuer:
        msg = "AMO JWT issuer 不能为空"
        raise ValueError(msg)
    if not clean_secret:
        msg = "AMO JWT secret 不能为空"
        raise ValueError(msg)
    if ttl_sec <= 0 or ttl_sec > MAX_JWT_TTL_SEC:
        msg = f"AMO JWT 有效期必须在 1..={MAX_JWT_TTL_SEC} 秒之间，当前为 {ttl_sec}"
        raise ValueError(msg)

    issued_at = int(time.time()) if now is None else int(now)
    jti = nonce if nonce is not None else secrets.token_hex(16)
    if not jti.strip():
        msg = "AMO JWT jti 不能为空"
        raise ValueError(msg)

    header_bytes = json.dumps({"alg": "HS256", "typ": "JWT"}, separators=(",", ":"), sort_keys=True).encode("utf-8")
    payload_bytes = json.dumps(
        {
            "iss": clean_issuer,
            "jti": jti,
            "iat": issued_at,
            "exp": issued_at + ttl_sec,
        },
        separators=(",", ":"),
    ).encode("utf-8")

    signing_input = f"{_b64url_encode(header_bytes)}.{_b64url_encode(payload_bytes)}"
    signature = hmac.new(clean_secret.encode("utf-8"), signing_input.encode("ascii"), hashlib.sha256).digest()
    return f"{signing_input}.{_b64url_encode(signature)}"


def _encode_multipart_upload(channel: str, file_name: str, file_bytes: bytes) -> tuple[str, bytes]:
    """构造标准 `multipart/form-data` 请求体（无第三方依赖）。"""
    if channel not in {"unlisted", "listed"}:
        msg = f"不支持的 AMO 发布通道：{channel!r}"
        raise ValueError(msg)
    safe_name = Path(file_name).name
    if not safe_name or any(ch in safe_name for ch in ('"', "\r", "\n", "\\")):
        msg = f"非法的上传文件名：{file_name!r}"
        raise ValueError(msg)

    boundary = f"----SolenAmoBoundary{secrets.token_hex(16)}"
    boundary_bytes = boundary.encode("ascii")
    chunks: list[bytes] = [
        b"--" + boundary_bytes + b"\r\n",
        b'Content-Disposition: form-data; name="channel"\r\n\r\n',
        channel.encode("utf-8") + b"\r\n",
        b"--" + boundary_bytes + b"\r\n",
        f'Content-Disposition: form-data; name="upload"; filename="{safe_name}"\r\n'.encode(),
        b"Content-Type: application/zip\r\n\r\n",
        file_bytes + b"\r\n",
        b"--" + boundary_bytes + b"--\r\n",
    ]
    return f"multipart/form-data; boundary={boundary}", b"".join(chunks)


class _CrossOriginAuthStripRedirectHandler(urllib.request.HTTPRedirectHandler):
    """在跟随 HTTP 重定向时强制校验 HTTPS，并在跳离 AMO 源时剥离 `Authorization` 头。"""

    def __init__(self, allowed_auth_origin: tuple[str, str, int]) -> None:
        super().__init__()
        self._allowed_auth_origin = allowed_auth_origin

    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: Any,
        code: int,
        msg: str,
        headers: HTTPMessage,
        newurl: str,
    ) -> urllib.request.Request | None:
        validate_endpoint_url(req.full_url, label="重定向源 URL")
        target_parsed = validate_endpoint_url(newurl, label="重定向目标 URL")
        redirected = super().redirect_request(req, fp, code, msg, headers, newurl)
        if redirected is None:
            return None
        if _normalized_origin(target_parsed) != self._allowed_auth_origin:
            for header_map in (redirected.headers, redirected.unredirected_hdrs):
                for key in list(header_map.keys()):
                    if key.lower() == "authorization":
                        del header_map[key]
        return redirected


def build_unlisted_firefox_zip(
    out_zip: Path,
    *,
    update_url: str = f"{DEFAULT_SITE_EXTENSIONS_BASE_URL}/updates.json",
    src: Path = browser_ext.EXT_SRC,
    contract_path: Path = browser_ext.CONTRACT_PATH,
) -> dict[str, str]:
    """构建专用于自托管 `unlisted` 签名的确定性 Firefox 扩展包（注入 `gecko.update_url`）。"""
    parsed_update = validate_endpoint_url(update_url, label="Firefox update_url")
    if parsed_update.scheme != "https":
        msg = f"Mozilla 规范要求 browser_specific_settings.gecko.update_url 必须为 HTTPS：{update_url!r}"
        raise ValueError(msg)

    info = browser_ext.verify_extension(src=src, contract_path=contract_path)
    raw_manifest = json.loads((src / "manifest.firefox.json").read_text(encoding="utf-8"))
    if not isinstance(raw_manifest, dict):
        msg = "manifest.firefox.json 顶层必须是对象"
        raise TypeError(msg)

    manifest = cast("dict[str, Any]", raw_manifest)
    bss = cast("dict[str, Any]", dict(manifest.get("browser_specific_settings") or {}))
    gecko = cast("dict[str, Any]", dict(bss.get("gecko") or {}))
    strict_min_version = str(gecko.get("strict_min_version") or "115.0")
    gecko["update_url"] = update_url
    bss["gecko"] = gecko
    manifest["browser_specific_settings"] = bss
    manifest_bytes = (json.dumps(manifest, ensure_ascii=False, indent=2) + "\n").encode("utf-8")

    out_zip.parent.mkdir(parents=True, exist_ok=True)
    tmp_fd, tmp_name = tempfile.mkstemp(prefix=".solen-unlisted-", suffix=".zip", dir=str(out_zip.parent))
    os.close(tmp_fd)
    tmp_zip = Path(tmp_name)
    try:
        entries: dict[str, bytes] = {"manifest.json": manifest_bytes}
        for item in sorted(src.rglob("*")):
            if item.is_dir():
                continue
            rel = item.relative_to(src)
            if rel.name in ("manifest.chromium.json", "manifest.firefox.json"):
                continue
            entries[rel.as_posix()] = item.read_bytes()

        with zipfile.ZipFile(tmp_zip, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
            for rel_posix in sorted(entries):
                zinfo = zipfile.ZipInfo(rel_posix, date_time=browser_ext.ZIP_FIXED_TIME)
                zinfo.compress_type = zipfile.ZIP_DEFLATED
                zinfo.external_attr = 0o644 << 16
                zf.writestr(zinfo, entries[rel_posix])
        os.replace(tmp_zip, out_zip)
    except BaseException:
        tmp_zip.unlink(missing_ok=True)
        raise

    return {
        "version": info["version"],
        "firefox_id": info["firefox_id"],
        "strict_min_version": strict_min_version,
        "update_url": update_url,
        "zip_path": str(out_zip),
    }


def verify_signed_xpi_bytes(
    xpi_bytes: bytes,
    *,
    expected_addon_id: str,
    expected_version: str,
    expected_update_url: str,
    expected_hash: str | None = None,
    require_hash: bool = False,
) -> str:
    """校验下载的已签名 `.xpi` 字节流：非空、哈希一致、包含 Mozilla 签名文件且清单元数据精确匹配。"""
    if not xpi_bytes:
        msg = "下载的已签名 .xpi 为空文件"
        raise AmoError(msg)
    if len(xpi_bytes) > MAX_XPI_BYTES:
        msg = f"下载的 .xpi 超过体积上限（{len(xpi_bytes)} > {MAX_XPI_BYTES}）"
        raise AmoError(msg)

    actual_sha256 = hashlib.sha256(xpi_bytes).hexdigest()
    if expected_hash is None:
        if require_hash:
            msg = "AMO 未返回已签名 .xpi 的 file.hash，拒绝跳过 SHA-256 校验"
            raise AmoError(msg)
    else:
        clean_expected = expected_hash.strip().lower()
        if not clean_expected.startswith("sha256:"):
            msg = f"不支持的 AMO 文件哈希算法（期望 sha256:<hex>）：{expected_hash!r}"
            raise AmoError(msg)
        expected_hex = clean_expected.removeprefix("sha256:")
        if not SHA256_HEX_RE.match(expected_hex):
            msg = f"AMO 返回的 SHA-256 摘要格式非法：{expected_hash!r}"
            raise AmoError(msg)
        if actual_sha256 != expected_hex:
            msg = f"已签名 .xpi SHA-256 校验失败：期望 {expected_hex}，实际 {actual_sha256}"
            raise AmoError(msg)

    with tempfile.NamedTemporaryFile(suffix=".xpi") as tmp:
        tmp.write(xpi_bytes)
        tmp.flush()
        try:
            with zipfile.ZipFile(tmp.name, "r") as zf:
                corrupt_member = zf.testzip()
                if corrupt_member is not None:
                    msg = f"已签名 .xpi 压缩条目损坏：{corrupt_member}"
                    raise AmoError(msg)
                namelist = zf.namelist()
                names = set(namelist)
                if len(namelist) != len(names):
                    msg = "已签名 .xpi 包含重复 ZIP 条目"
                    raise AmoError(msg)
                if "manifest.json" not in names:
                    msg = "已签名 .xpi 缺少 manifest.json"
                    raise AmoError(msg)
                matched_sigs = sorted(names & SIGNATURE_ENTRIES)
                if not matched_sigs:
                    msg = f"已签名 .xpi 缺少 Mozilla 官方签名文件（期望包含 {sorted(SIGNATURE_ENTRIES)} 之一）"
                    raise AmoError(msg)
                if not any(zf.getinfo(sig).file_size > 0 for sig in matched_sigs):
                    msg = f"已签名 .xpi 中的 Mozilla 签名文件为空：{matched_sigs}"
                    raise AmoError(msg)
                try:
                    manifest_raw = json.loads(zf.read("manifest.json").decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                    msg = f"已签名 .xpi 内的 manifest.json 无法解析：{exc}"
                    raise AmoError(msg) from exc
        except zipfile.BadZipFile as exc:
            msg = f"下载的 .xpi 不是合法的 ZIP/XPI 归档：{exc}"
            raise AmoError(msg) from exc

    if not isinstance(manifest_raw, dict):
        msg = "已签名 .xpi 内的 manifest.json 顶层不是对象"
        raise AmoError(msg)
    manifest = cast("dict[str, Any]", manifest_raw)
    actual_ver = manifest.get("version")
    if actual_ver != expected_version:
        msg = f"已签名 .xpi 版本号不匹配：期望 {expected_version!r}，实际 {actual_ver!r}"
        raise AmoError(msg)
    gecko = (
        cast("dict[str, Any]", manifest.get("browser_specific_settings") or {}).get("gecko")
        if isinstance(manifest.get("browser_specific_settings"), dict)
        else None
    )
    gecko_map = cast("dict[str, Any]", gecko) if isinstance(gecko, dict) else {}
    if gecko_map.get("id") != expected_addon_id:
        msg = f"已签名 .xpi 扩展 ID 不匹配：期望 {expected_addon_id!r}，实际 {gecko_map.get('id')!r}"
        raise AmoError(msg)
    if gecko_map.get("update_url") != expected_update_url:
        msg = f"已签名 .xpi update_url 不匹配：期望 {expected_update_url!r}，实际 {gecko_map.get('update_url')!r}"
        raise AmoError(msg)

    return actual_sha256


@dataclass(frozen=True)
class SignedXpiResult:
    """单次 AMO 签名与 `updates.json` 生成结果。"""

    addon_id: str
    version: str
    xpi_path: Path
    xpi_sha256: str
    update_link: str
    updates_json_path: Path
    upload_uuid: str
    version_id: str


@dataclass(frozen=True)
class ListedSubmissionResult:
    """单次 AMO 公开商店（`listed`）版本提审结果。"""

    addon_id: str
    version: str
    upload_uuid: str
    version_id: str
    edit_url: str
    status: str


class AmoV5Client:
    """Mozilla Add-ons Server API v5 客户端。"""

    def __init__(
        self,
        *,
        issuer: str,
        secret: str,
        base_url: str = DEFAULT_AMO_BASE_URL,
        jwt_ttl_sec: int = DEFAULT_JWT_TTL_SEC,
        request_timeout_sec: float = 30.0,
        poll_initial_sec: float = 2.0,
        poll_max_interval_sec: float = 15.0,
        validation_timeout_sec: float = 300.0,
        approval_timeout_sec: float = 900.0,
        max_transient_retries: int = 3,
        sleep_fn: Callable[[float], None] = time.sleep,
        clock_fn: Callable[[], float] = time.monotonic,
    ) -> None:
        normalized_base = base_url if base_url.endswith("/") else f"{base_url}/"
        parsed_base = validate_endpoint_url(normalized_base, label="AMO Base URL")
        self._amo_origin = _normalized_origin(parsed_base)
        self._issuer = issuer
        self._secret = secret
        self._addons_base = urllib.parse.urljoin(normalized_base, "addons/")
        self._jwt_ttl_sec = jwt_ttl_sec
        self._request_timeout_sec = request_timeout_sec
        self._poll_initial_sec = poll_initial_sec
        self._poll_max_interval_sec = poll_max_interval_sec
        self._validation_timeout_sec = validation_timeout_sec
        self._approval_timeout_sec = approval_timeout_sec
        self._max_transient_retries = max_transient_retries
        self._sleep = sleep_fn
        self._clock = clock_fn
        self._opener = urllib.request.build_opener(_CrossOriginAuthStripRedirectHandler(self._amo_origin))

    def _auth_header(self) -> str:
        token = build_amo_jwt(self._issuer, self._secret, ttl_sec=self._jwt_ttl_sec)
        return f"JWT {token}"

    def _request_bytes(
        self,
        url: str,
        *,
        method: str = "GET",
        body: bytes | None = None,
        content_type: str | None = None,
        accept: str = "application/json",
        max_bytes: int = MAX_XPI_BYTES,
        retry_transient: bool = False,
    ) -> bytes:
        target_parsed = validate_endpoint_url(url, label="AMO 请求 URL")
        send_auth = _normalized_origin(target_parsed) == self._amo_origin
        attempt = 0
        backoff = max(0.05, self._poll_initial_sec)

        while True:
            headers = {
                "Accept": accept,
                "User-Agent": "solen-extension-amo-signer/1.0",
            }
            if send_auth:
                headers["Authorization"] = self._auth_header()
            if content_type is not None:
                headers["Content-Type"] = content_type

            req = urllib.request.Request(url, data=body, headers=headers, method=method)
            try:
                with self._opener.open(req, timeout=self._request_timeout_sec) as resp:
                    http_resp = cast("HTTPResponse", resp)
                    data = http_resp.read(max_bytes + 1)
                    if len(data) > max_bytes:
                        msg = f"响应体积超过安全上限 {max_bytes} 字节"
                        raise AmoError(msg)
                    return data
            except urllib.error.HTTPError as exc:
                err_body = ""
                try:
                    err_body = exc.read(16_384).decode("utf-8", errors="replace").strip()
                finally:
                    exc.close()
                if retry_transient and exc.code in {429, 502, 503, 504} and attempt < self._max_transient_retries:
                    retry_after_raw = exc.headers.get("Retry-After") if exc.headers else None
                    wait_sec = backoff
                    if retry_after_raw and retry_after_raw.isdigit():
                        wait_sec = min(float(retry_after_raw), MAX_RETRY_AFTER_SEC)
                    self._sleep(wait_sec)
                    attempt += 1
                    backoff = min(backoff * 2.0, self._poll_max_interval_sec)
                    continue
                detail = err_body or str(exc.reason or exc.code)
                raise AmoApiError(exc.code, detail) from exc
            except (TimeoutError, urllib.error.URLError) as exc:
                if retry_transient and attempt < self._max_transient_retries:
                    self._sleep(backoff)
                    attempt += 1
                    backoff = min(backoff * 2.0, self._poll_max_interval_sec)
                    continue
                msg = f"连接 AMO 服务失败：{exc}"
                raise AmoError(msg) from exc

    def _request_json(
        self,
        url: str,
        *,
        method: str = "GET",
        body: bytes | None = None,
        content_type: str | None = None,
        retry_transient: bool = False,
    ) -> dict[str, Any]:
        raw = self._request_bytes(
            url,
            method=method,
            body=body,
            content_type=content_type,
            accept="application/json",
            max_bytes=4 * 1024 * 1024,
            retry_transient=retry_transient,
        )
        try:
            parsed = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            msg = f"AMO API 返回了非 JSON 响应：{exc}"
            raise AmoApiError(200, msg) from exc
        if not isinstance(parsed, dict):
            msg = "AMO API 响应顶层必须是 JSON 对象"
            raise AmoApiError(200, msg)
        return cast("dict[str, Any]", parsed)

    def upload_package(self, package_path: Path, *, channel: str = "unlisted") -> dict[str, Any]:
        """上传扩展包到 `POST /api/v5/addons/upload/`。"""
        content_type, body = _encode_multipart_upload(channel, package_path.name, package_path.read_bytes())
        upload_url = urllib.parse.urljoin(self._addons_base, "upload/")
        data = self._request_json(upload_url, method="POST", body=body, content_type=content_type)
        uuid = data.get("uuid")
        if not isinstance(uuid, str) or not SAFE_UUID_RE.match(uuid):
            msg = f"AMO upload 接口返回了非法的 uuid：{uuid!r}"
            raise AmoApiError(200, msg)
        return data

    def wait_for_validation(self, initial_upload: dict[str, Any]) -> str:
        """带指数退避轮询 `GET /api/v5/addons/upload/<uuid>/`，直至校验完成。"""
        uuid = str(initial_upload["uuid"])
        if not SAFE_UUID_RE.match(uuid):
            msg = f"非法的 upload uuid：{uuid!r}"
            raise ValueError(msg)

        detail = initial_upload
        detail_url = urllib.parse.urljoin(self._addons_base, f"upload/{uuid}/")
        deadline = self._clock() + self._validation_timeout_sec
        interval = max(0.01, self._poll_initial_sec)

        while True:
            if bool(detail.get("processed")):
                if bool(detail.get("valid")):
                    return uuid
                validation_summary = json.dumps(detail.get("validation"), ensure_ascii=False)
                msg = f"AMO 静态校验未通过（uuid={uuid}）：{validation_summary}"
                raise AmoValidationError(msg)

            remaining = deadline - self._clock()
            if remaining <= 0:
                msg = f"等待 AMO 校验结果超时（uuid={uuid}，上限 {self._validation_timeout_sec}s）"
                raise AmoTimeoutError(msg)

            self._sleep(min(interval, remaining))
            interval = min(interval * 1.5, self._poll_max_interval_sec)
            detail = self._request_json(detail_url, method="GET", retry_transient=True)

    def submit_version(self, addon_id: str, upload_uuid: str) -> dict[str, Any]:
        """调用 `PUT /api/v5/addons/addon/<addon_id>/` 创建或追加该扩展的新版本。"""
        encoded_id = urllib.parse.quote(addon_id, safe="")
        addon_url = urllib.parse.urljoin(self._addons_base, f"addon/{encoded_id}/")
        payload = json.dumps({"version": {"upload": upload_uuid}}, separators=(",", ":")).encode("utf-8")
        data = self._request_json(
            addon_url,
            method="PUT",
            body=payload,
            content_type="application/json",
        )
        version_obj = data.get("latest_unlisted_version") or data.get("version") or data.get("current_version")
        if not isinstance(version_obj, dict) or version_obj.get("id") is None:
            msg = f"AMO 版本提交响应缺少 version.id：{data!r}"
            raise AmoApiError(200, msg)
        return cast("dict[str, Any]", version_obj)

    def submit_listed_version(
        self,
        addon_id: str,
        upload_uuid: str,
        *,
        listing_metadata: dict[str, Any],
    ) -> dict[str, Any]:
        """调用 `PUT /api/v5/addons/addon/<addon_id>/` 提交公开商店（`listed`）版本与多语言元数据。"""
        encoded_id = urllib.parse.quote(addon_id, safe="")
        addon_url = urllib.parse.urljoin(self._addons_base, f"addon/{encoded_id}/")
        body_obj = dict(listing_metadata)
        version_meta = dict(cast("dict[str, Any]", body_obj.get("version") or {}))
        version_meta["upload"] = upload_uuid
        body_obj["version"] = version_meta
        payload = json.dumps(body_obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        data = self._request_json(
            addon_url,
            method="PUT",
            body=payload,
            content_type="application/json",
        )
        version_obj = data.get("version") or data.get("current_version") or data.get("latest_unlisted_version")
        if not isinstance(version_obj, dict) or version_obj.get("id") is None:
            msg = f"AMO listed 版本提交响应缺少 version.id：{data!r}"
            raise AmoApiError(200, msg)
        return cast("dict[str, Any]", version_obj)

    def wait_for_signed_file(
        self,
        addon_id: str,
        initial_version: dict[str, Any],
    ) -> tuple[str, str, str | None]:
        """轮询 `GET /api/v5/addons/addon/<addon_id>/versions/<version_id>/` 直至签名产物就绪。"""
        version_id = str(initial_version["id"])
        if not SAFE_UUID_RE.match(version_id):
            msg = f"AMO 返回了非法的 version.id：{version_id!r}"
            raise AmoApiError(200, msg)
        edit_url = str(initial_version.get("edit_url") or "")
        encoded_id = urllib.parse.quote(addon_id, safe="")
        version_url = urllib.parse.urljoin(self._addons_base, f"addon/{encoded_id}/versions/{version_id}/")

        current = initial_version
        deadline = self._clock() + self._approval_timeout_sec
        interval = max(0.01, self._poll_initial_sec)

        while True:
            file_obj = current.get("file")
            if isinstance(file_obj, dict):
                file_map = cast("dict[str, Any]", file_obj)
                status = str(file_map.get("status") or "")
                file_url = file_map.get("url")
                if status == "disabled":
                    msg = f"AMO 拒绝或禁用了版本签名（version_id={version_id}，详情页：{edit_url or version_url}）"
                    raise AmoApprovalRejectedError(msg)
                if status == "public" and isinstance(file_url, str) and file_url.strip():
                    file_hash_raw = file_map.get("hash")
                    file_hash = str(file_hash_raw) if isinstance(file_hash_raw, str) and file_hash_raw else None
                    return version_id, file_url.strip(), file_hash

            remaining = deadline - self._clock()
            if remaining <= 0:
                hint = f"（AMO 管理页：{edit_url}）" if edit_url else ""
                msg = f"等待 AMO 审核签名超时（version_id={version_id}，上限 {self._approval_timeout_sec}s）{hint}"
                raise AmoTimeoutError(msg)

            self._sleep(min(interval, remaining))
            interval = min(interval * 1.5, self._poll_max_interval_sec)
            current = self._request_json(version_url, method="GET", retry_transient=True)

    def download_file(self, file_url: str) -> bytes:
        """下载已签名 `.xpi` 二进制内容（跨源重定向自动剥离 JWT 头）。"""
        return self._request_bytes(
            file_url,
            method="GET",
            accept="application/x-xpinstall, application/octet-stream, */*",
            max_bytes=MAX_XPI_BYTES,
            retry_transient=True,
        )


def _validate_existing_update_entry(entry: object) -> dict[str, Any]:
    if not isinstance(entry, dict):
        msg = "updates.json 中的版本条目必须是对象"
        raise TypeError(msg)
    entry_map = cast("dict[str, Any]", entry)
    ver = entry_map.get("version")
    link = entry_map.get("update_link")
    uhash = entry_map.get("update_hash")
    if not isinstance(ver, str):
        msg = "updates.json 版本条目缺少字符串 version"
        raise ValueError(msg)
    parse_strict_semver(ver)
    if not isinstance(link, str):
        msg = f"updates.json 版本 {ver} 的 update_link 必须为字符串：{link!r}"
        raise ValueError(msg)
    parsed_link = validate_endpoint_url(link, label=f"updates.json 版本 {ver} update_link")
    if parsed_link.scheme != "https":
        msg = f"updates.json 版本 {ver} 的 update_link 必须为 HTTPS URL：{link!r}"
        raise ValueError(msg)
    if not isinstance(uhash, str) or not uhash.startswith("sha256:"):
        msg = f"updates.json 版本 {ver} 的 update_hash 必须以 sha256: 开头：{uhash!r}"
        raise ValueError(msg)
    hex_part = uhash.removeprefix("sha256:")
    if not SHA256_HEX_RE.match(hex_part):
        msg = f"updates.json 版本 {ver} 的 update_hash 摘要格式非法：{uhash!r}"
        raise ValueError(msg)
    return entry_map


def build_updates_manifest(
    *,
    addon_id: str,
    version: str,
    xpi_sha256: str,
    strict_min_version: str = "115.0",
    extensions_base_url: str = DEFAULT_SITE_EXTENSIONS_BASE_URL,
    existing_updates: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """构造或增量合并符合 Mozilla 规范的 `updates.json` 数据结构。"""
    parse_strict_semver(version)
    clean_sha = xpi_sha256.strip().lower()
    if not SHA256_HEX_RE.match(clean_sha):
        msg = f"非法的 SHA-256 十六进制字符串：{xpi_sha256!r}"
        raise ValueError(msg)

    base = extensions_base_url.rstrip("/")
    parsed_base = validate_endpoint_url(base, label="扩展托管根地址")
    if parsed_base.scheme != "https":
        msg = f"Mozilla update_link 必须为 HTTPS：{base!r}"
        raise ValueError(msg)

    by_version: dict[str, dict[str, Any]] = {}
    other_addons: dict[str, Any] = {}

    if existing_updates is not None:
        addons_obj = existing_updates.get("addons")
        if not isinstance(addons_obj, dict):
            msg = "已有 updates.json 缺少顶层 addons 对象"
            raise ValueError(msg)
        addons_map = cast("dict[str, Any]", addons_obj)
        for key, val in addons_map.items():
            if key != addon_id:
                other_addons[key] = val
                continue
            if not isinstance(val, dict):
                msg = f"已有 updates.json 中 {addon_id} 必须是对象"
                raise ValueError(msg)
            raw_list = cast("dict[str, Any]", val).get("updates")
            if not isinstance(raw_list, list):
                msg = f"已有 updates.json 中 {addon_id}.updates 必须是数组"
                raise ValueError(msg)
            for item in cast("list[object]", raw_list):
                validated = _validate_existing_update_entry(item)
                by_version[str(validated["version"])] = validated

    update_link = f"{base}/solen-extension-firefox-{version}.xpi"
    by_version[version] = {
        "version": version,
        "update_link": update_link,
        "update_hash": f"sha256:{clean_sha}",
        "applications": {
            "gecko": {
                "strict_min_version": strict_min_version,
            }
        },
    }

    sorted_updates = [by_version[ver] for ver in sorted(by_version, key=parse_strict_semver)]
    return {
        "addons": {
            **other_addons,
            addon_id: {
                "updates": sorted_updates,
            },
        }
    }


def _atomic_write_bytes(dest: Path, content: bytes) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{dest.name}.", suffix=".tmp", dir=str(dest.parent))
    os.close(fd)
    tmp_path = Path(tmp_name)
    try:
        tmp_path.write_bytes(content)
        os.chmod(tmp_path, 0o644)
        os.replace(tmp_path, dest)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise


def write_updates_manifest(dest: Path, manifest_data: dict[str, Any]) -> None:
    """原子写出格式化后的 `updates.json`。"""
    text = json.dumps(manifest_data, ensure_ascii=False, indent=2) + "\n"
    _atomic_write_bytes(dest, text.encode("utf-8"))


def update_sha256sums(sums_path: Path, assets: list[Path]) -> None:
    """将新增或更新的发行产物（如 `.xpi`、`updates.json`）幂等合并入 `SHA256SUMS` 并按文件名排序。"""
    entries: dict[str, str] = {}
    if sums_path.is_file():
        for raw_line in sums_path.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line:
                continue
            parts = line.split("  ", 1)
            if len(parts) != 2 or not SHA256_HEX_RE.match(parts[0]) or "/" in parts[1]:
                msg = f"{sums_path} 中存在非法校验行：{raw_line!r}"
                raise ValueError(msg)
            entries[parts[1]] = parts[0]

    for asset in assets:
        if not asset.is_file():
            msg = f"待写入 SHA256SUMS 的产物不存在：{asset}"
            raise ValueError(msg)
        entries[asset.name] = browser_ext.sha256_hex(asset)

    rendered = "\n".join(f"{entries[name]}  {name}" for name in sorted(entries)) + "\n"
    _atomic_write_bytes(sums_path, rendered.encode("utf-8"))


def sign_unlisted_firefox_release(
    out_dir: Path,
    *,
    client: AmoV5Client,
    extensions_base_url: str = DEFAULT_SITE_EXTENSIONS_BASE_URL,
    existing_updates_path: Path | None = None,
    sha256sums_path: Path | None = None,
    src: Path = browser_ext.EXT_SRC,
    contract_path: Path = browser_ext.CONTRACT_PATH,
) -> SignedXpiResult:
    """执行完整的自托管 Firefox 打包、AMO 签名、下载校验、`updates.json` 与 `SHA256SUMS` 更新。"""
    base = extensions_base_url.rstrip("/")
    update_url = f"{base}/updates.json"
    out_dir.mkdir(parents=True, exist_ok=True)

    existing_updates: dict[str, Any] | None = None
    if existing_updates_path is not None and existing_updates_path.is_file():
        raw_existing = json.loads(existing_updates_path.read_text(encoding="utf-8"))
        if not isinstance(raw_existing, dict):
            msg = f"{existing_updates_path} 顶层必须是 JSON 对象"
            raise ValueError(msg)
        existing_updates = cast("dict[str, Any]", raw_existing)

    with tempfile.TemporaryDirectory(prefix="solen-amo-submit-") as tmp_dir_str:
        tmp_dir = Path(tmp_dir_str)
        info = browser_ext.verify_extension(src=src, contract_path=contract_path)
        version = info["version"]
        addon_id = info["firefox_id"]
        unlisted_zip = tmp_dir / f"solen-extension-firefox-unlisted-{version}.zip"
        pkg_meta = build_unlisted_firefox_zip(
            unlisted_zip,
            update_url=update_url,
            src=src,
            contract_path=contract_path,
        )

        initial_upload = client.upload_package(unlisted_zip, channel="unlisted")
        upload_uuid = client.wait_for_validation(initial_upload)
        initial_version = client.submit_version(addon_id, upload_uuid)
        version_id, file_url, expected_hash = client.wait_for_signed_file(addon_id, initial_version)
        xpi_bytes = client.download_file(file_url)
        xpi_sha256 = verify_signed_xpi_bytes(
            xpi_bytes,
            expected_addon_id=addon_id,
            expected_version=version,
            expected_update_url=update_url,
            expected_hash=expected_hash,
            require_hash=True,
        )

    xpi_dest = out_dir / f"solen-extension-firefox-{version}.xpi"
    _atomic_write_bytes(xpi_dest, xpi_bytes)

    updates_data = build_updates_manifest(
        addon_id=addon_id,
        version=version,
        xpi_sha256=xpi_sha256,
        strict_min_version=pkg_meta["strict_min_version"],
        extensions_base_url=base,
        existing_updates=existing_updates,
    )
    updates_dest = out_dir / "updates.json"
    write_updates_manifest(updates_dest, updates_data)

    if sha256sums_path is not None:
        update_sha256sums(sha256sums_path, [xpi_dest, updates_dest])

    return SignedXpiResult(
        addon_id=addon_id,
        version=version,
        xpi_path=xpi_dest,
        xpi_sha256=xpi_sha256,
        update_link=f"{base}/solen-extension-firefox-{version}.xpi",
        updates_json_path=updates_dest,
        upload_uuid=upload_uuid,
        version_id=version_id,
    )


def build_amo_listed_metadata(store_dir: Path | None = None) -> dict[str, Any]:
    """从 `store/listings.json`、`store/PRIVACY.md` 与 `store/PERMISSIONS_REVIEW.md` 组装 AMO `listed` 元数据。"""
    resolved_store = store_dir if store_dir is not None else browser_ext.REPO_ROOT / "store"
    listings_path = resolved_store / "listings.json"
    listings = json.loads(listings_path.read_text(encoding="utf-8"))
    if not isinstance(listings, dict):
        msg = f"{listings_path} 顶层必须是 JSON 对象"
        raise TypeError(msg)
    listings_map = cast("dict[str, Any]", listings)
    locales_map = cast("dict[str, Any]", listings_map["locales"])
    urls_map = cast("dict[str, Any]", listings_map["urls"])
    amo_cfg = cast("dict[str, Any]", cast("dict[str, Any]", listings_map["stores"])["firefox_amo"])
    categories = [str(c) for c in cast("list[object]", amo_cfg["categories"])]

    en_loc = cast("dict[str, Any]", locales_map["en"])
    zh_cn_loc = cast("dict[str, Any]", locales_map["zh-CN"])
    zh_tw_loc = cast("dict[str, Any]", locales_map["zh-TW"])

    privacy_text = (resolved_store / "PRIVACY.md").read_text(encoding="utf-8").strip()
    approval_notes = (
        "Solen Browser Extension (open source, MIT): https://github.com/solen-app/extension\n"
        "Full permission audit: https://github.com/solen-app/extension/blob/main/store/PERMISSIONS_REVIEW.md\n\n"
        "No remotely hosted code, no minification/obfuscation, and zero telemetry.\n"
        "All source files are directly readable in the submitted package.\n\n"
        "Quick Verification (without desktop app):\n"
        "1. Click the toolbar icon -> popup detects missing Native Messaging host (org.solenapp.solen) "
        "and displays the not-installed guidance card.\n"
        "2. Regular browser downloads remain completely unaffected when Solen is not installed/running.\n"
        "3. Open any non-DRM HTML5 <video> page to inspect the Shadow DOM floating bar and popup media list.\n\n"
        "Full Verification (with Solen desktop app):\n"
        "1. Install Solen from https://solenapp.org/download (or https://github.com/solen-app/solen/releases).\n"
        "2. Launch Solen -> automatically registers Native Messaging host org.solenapp.solen.\n"
        "3. Refresh popup -> status becomes Connected; test GET download takeover, right-click batch links, "
        "and normal-window-only per-site cookie authorization (private/incognito windows are never accessed)."
    )

    return {
        "categories": {"firefox": categories},
        "default_locale": "en-US",
        "name": {
            "en-US": str(en_loc["title"]),
            "zh-CN": str(zh_cn_loc["title"]),
            "zh-TW": str(zh_tw_loc["title"]),
        },
        "summary": {
            "en-US": str(en_loc["short_description"]),
            "zh-CN": str(zh_cn_loc["short_description"]),
            "zh-TW": str(zh_tw_loc["short_description"]),
        },
        "description": {
            "en-US": str(en_loc["description"]),
            "zh-CN": str(zh_cn_loc["description"]),
            "zh-TW": str(zh_tw_loc["description"]),
        },
        "homepage": {"en-US": str(urls_map["homepage"])},
        "support_url": {"en-US": str(urls_map["support"])},
        "privacy_policy": {
            "en-US": privacy_text,
            "zh-CN": privacy_text,
            "zh-TW": privacy_text,
        },
        "version": {
            "license": "MIT",
            "approval_notes": approval_notes,
        },
    }


def publish_listed_firefox_release(
    *,
    client: AmoV5Client,
    store_dir: Path | None = None,
    src: Path = browser_ext.EXT_SRC,
    contract_path: Path = browser_ext.CONTRACT_PATH,
) -> ListedSubmissionResult:
    """构建不含 `update_url` 的确定性 Firefox 公开商店包并提交至 Mozilla AMO `listed` 审核队列。"""
    info = browser_ext.verify_extension(src=src, contract_path=contract_path)
    version = info["version"]
    addon_id = info["firefox_id"]
    listing_metadata = build_amo_listed_metadata(store_dir)

    with tempfile.TemporaryDirectory(prefix="solen-amo-listed-") as tmp_dir_str:
        tmp_dir = Path(tmp_dir_str)
        artifacts = browser_ext.build_extension(tmp_dir, src=src)
        listed_zip = artifacts["firefox"]
        with zipfile.ZipFile(listed_zip, "r") as zf:
            manifest_obj = json.loads(zf.read("manifest.json").decode("utf-8"))
        gecko = (manifest_obj.get("browser_specific_settings") or {}).get("gecko") or {}
        if "update_url" in gecko:
            msg = "公开商店（listed）Firefox 包不允许包含 browser_specific_settings.gecko.update_url"
            raise AmoError(msg)

        initial_upload = client.upload_package(listed_zip, channel="listed")
        upload_uuid = client.wait_for_validation(initial_upload)
        version_obj = client.submit_listed_version(
            addon_id,
            upload_uuid,
            listing_metadata=listing_metadata,
        )

    file_obj = version_obj.get("file")
    status = str(cast("dict[str, Any]", file_obj).get("status") or "unreviewed") if isinstance(file_obj, dict) else ""
    return ListedSubmissionResult(
        addon_id=addon_id,
        version=version,
        upload_uuid=upload_uuid,
        version_id=str(version_obj["id"]),
        edit_url=str(version_obj.get("edit_url") or ""),
        status=status or "unreviewed",
    )


def _run_git(cwd: Path, args: list[str], *, env: dict[str, str] | None = None) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        msg = f"git {' '.join(args)} 执行失败（退出码 {proc.returncode}）：{proc.stderr.strip()}"
        raise RuntimeError(msg)
    return proc.stdout.strip()


def sync_site_checkout(
    *,
    site_dir: Path,
    xpi_path: Path,
    version: str,
    extensions_base_url: str = DEFAULT_SITE_EXTENSIONS_BASE_URL,
    contract_path: Path = browser_ext.CONTRACT_PATH,
    manifest_firefox_path: Path = browser_ext.EXT_SRC / "manifest.firefox.json",
    branch: str | None = None,
    commit: bool = False,
    push: bool = False,
    remote: str = "origin",
    git_env: dict[str, str] | None = None,
) -> dict[str, Any]:
    """将已校验的官方签名 `.xpi` 与增量合并后的 `updates.json` 写入官网工作区并可选提交推送。"""
    parse_strict_semver(version)
    expected_name = f"solen-extension-firefox-{version}.xpi"
    if xpi_path.name != expected_name:
        msg = f"签名包文件名必须为 {expected_name!r}，实际为 {xpi_path.name!r}"
        raise ValueError(msg)

    ext_dir = site_dir / "public" / "extensions"
    if not ext_dir.is_dir():
        msg = f"官网目录缺少 public/extensions：{ext_dir}"
        raise ValueError(msg)

    contract = browser_ext.read_contract(contract_path)
    addon_id = contract["FIREFOX_EXTENSION_ID"]
    ff_manifest = json.loads(manifest_firefox_path.read_text(encoding="utf-8"))
    gecko = ff_manifest.get("browser_specific_settings", {}).get("gecko", {})
    strict_min_version = str(gecko.get("strict_min_version") or "115.0")

    base = extensions_base_url.rstrip("/")
    update_url = f"{base}/updates.json"
    xpi_bytes = xpi_path.read_bytes()
    xpi_sha256 = verify_signed_xpi_bytes(
        xpi_bytes,
        expected_addon_id=addon_id,
        expected_version=version,
        expected_update_url=update_url,
    )

    site_updates_path = ext_dir / "updates.json"
    existing_updates: dict[str, Any] | None = None
    if site_updates_path.is_file():
        loaded = json.loads(site_updates_path.read_text(encoding="utf-8"))
        if not isinstance(loaded, dict):
            msg = f"{site_updates_path} 顶层必须是 JSON 对象"
            raise ValueError(msg)
        existing_updates = cast("dict[str, Any]", loaded)

    target_branch = branch or f"chore/firefox-xpi-v{version}"
    if (
        not target_branch
        or target_branch.startswith("-")
        or target_branch in {"main", "master"}
        or any(ch.isspace() for ch in target_branch)
    ):
        msg = f"非法的官网同步分支名（禁止覆盖主干或以 - 开头）：{target_branch!r}"
        raise ValueError(msg)
    if not remote or remote.startswith("-") or any(ch.isspace() for ch in remote):
        msg = f"非法的 Git 远端名称：{remote!r}"
        raise ValueError(msg)
    if commit or push:
        _run_git(site_dir, ["checkout", "-B", target_branch], env=git_env)

    dest_xpi = ext_dir / expected_name
    _atomic_write_bytes(dest_xpi, xpi_bytes)
    merged_updates = build_updates_manifest(
        addon_id=addon_id,
        version=version,
        xpi_sha256=xpi_sha256,
        strict_min_version=strict_min_version,
        extensions_base_url=base,
        existing_updates=existing_updates,
    )
    write_updates_manifest(site_updates_path, merged_updates)

    rel_xpi = f"public/extensions/{expected_name}"
    rel_updates = "public/extensions/updates.json"
    changed = True
    commit_sha = ""

    if commit or push:
        status_out = _run_git(site_dir, ["status", "--porcelain", "--", rel_xpi, rel_updates], env=git_env)
        changed = bool(status_out.strip())
        if changed:
            _run_git(site_dir, ["add", "--", rel_xpi, rel_updates], env=git_env)
            _run_git(
                site_dir,
                [
                    "commit",
                    "-m",
                    f"chore: 同步 Firefox 官方签名扩展 v{version} 与 updates.json",
                    "--",
                    rel_xpi,
                    rel_updates,
                ],
                env=git_env,
            )
            commit_sha = _run_git(site_dir, ["rev-parse", "HEAD"], env=git_env)
            if push:
                # 使用 ls-remote 精确获取远端分支当前提交作为 --force-with-lease 租约值，
                # 兼容 --depth=1 / --single-branch 浅克隆且保持严格的 CAS 防覆盖保护。
                ls_out = _run_git(
                    site_dir,
                    ["ls-remote", "--heads", remote, f"refs/heads/{target_branch}"],
                    env=git_env,
                )
                expected_remote_sha = ls_out.splitlines()[0].split()[0] if ls_out.strip() else ""
                _run_git(
                    site_dir,
                    [
                        "push",
                        f"--force-with-lease=refs/heads/{target_branch}:{expected_remote_sha}",
                        remote,
                        f"HEAD:refs/heads/{target_branch}",
                    ],
                    env=git_env,
                )

    return {
        "version": version,
        "xpi_sha256": xpi_sha256,
        "branch": target_branch,
        "changed": changed,
        "commit": commit_sha,
        "dest_xpi": str(dest_xpi),
        "updates_json": str(site_updates_path),
    }


def main(argv: list[str] | None = None) -> int:
    """命令行入口：`sign` 与 `sync-site`。"""
    parser = argparse.ArgumentParser(description="Mozilla AMO v5 官方签名与 updates.json 工具")
    sub = parser.add_subparsers(dest="cmd", required=True)

    sign_p = sub.add_parser("sign", help="向 Mozilla AMO 提交 unlisted 签名并生成 .xpi 与 updates.json")
    sign_p.add_argument("--out", type=Path, default=browser_ext.REPO_ROOT / "dist" / "release", help="输出目录")
    sign_p.add_argument(
        "--amo-base-url",
        type=str,
        default=os.environ.get("AMO_BASE_URL", DEFAULT_AMO_BASE_URL),
        help="AMO API v5 根地址",
    )
    sign_p.add_argument(
        "--extensions-base-url",
        type=str,
        default=DEFAULT_SITE_EXTENSIONS_BASE_URL,
        help="自托管 .xpi 与 updates.json 的 HTTPS 根地址",
    )
    sign_p.add_argument(
        "--existing-updates",
        type=Path,
        default=None,
        help="可选：已有 updates.json 路径，用于保留历史版本升级条目",
    )
    sign_p.add_argument(
        "--sha256sums",
        type=Path,
        default=None,
        help="可选：将签出的 .xpi 与 updates.json 合并写入指定 SHA256SUMS",
    )
    sign_p.add_argument("--validation-timeout", type=float, default=300.0, help="静态校验轮询超时秒数")
    sign_p.add_argument("--approval-timeout", type=float, default=900.0, help="签名审核轮询超时秒数")

    sync_p = sub.add_parser("sync-site", help="将已签名 .xpi 与 updates.json 同步至 solen-app/site 工作区")
    sync_p.add_argument("--site-dir", type=Path, required=True, help="solen-app/site 检出目录")
    sync_p.add_argument("--xpi", type=Path, required=True, help="已签名的 solen-extension-firefox-<version>.xpi 路径")
    sync_p.add_argument("--version", type=str, required=True, help="扩展版本号（如 0.8.0）")
    sync_p.add_argument("--branch", type=str, default=None, help="目标 Git 分支名")
    sync_p.add_argument("--commit", action="store_true", help="在官网工作区创建 Git 提交")
    sync_p.add_argument("--push", action="store_true", help="提交并推送至指定远端")
    sync_p.add_argument("--remote", type=str, default="origin", help="Git 远端名称（默认 origin）")

    listed_p = sub.add_parser("publish-listed", help="将公开商店 Firefox 包与 store/ 三语元数据提交至 AMO listed 审核")
    listed_p.add_argument(
        "--amo-base-url",
        type=str,
        default=os.environ.get("AMO_BASE_URL", DEFAULT_AMO_BASE_URL),
        help="AMO API v5 根地址",
    )
    listed_p.add_argument(
        "--store-dir",
        type=Path,
        default=browser_ext.REPO_ROOT / "store",
        help="商店元数据目录（默认 store/）",
    )
    listed_p.add_argument("--validation-timeout", type=float, default=300.0, help="静态校验轮询超时秒数")

    args = parser.parse_args(argv)

    if args.cmd == "sign":
        issuer = os.environ.get("AMO_JWT_ISSUER", "").strip()
        secret = os.environ.get("AMO_JWT_SECRET", "").strip()
        if not issuer or not secret:
            sys.stderr.write("缺少环境变量 AMO_JWT_ISSUER 或 AMO_JWT_SECRET\n")
            return 2
        client = AmoV5Client(
            issuer=issuer,
            secret=secret,
            base_url=args.amo_base_url,
            validation_timeout_sec=args.validation_timeout,
            approval_timeout_sec=args.approval_timeout,
        )
        res = sign_unlisted_firefox_release(
            args.out,
            client=client,
            extensions_base_url=args.extensions_base_url,
            existing_updates_path=args.existing_updates,
            sha256sums_path=args.sha256sums,
        )
        sys.stdout.write(
            json.dumps(
                {
                    "addon_id": res.addon_id,
                    "version": res.version,
                    "xpi_path": str(res.xpi_path),
                    "xpi_sha256": res.xpi_sha256,
                    "update_link": res.update_link,
                    "updates_json_path": str(res.updates_json_path),
                    "upload_uuid": res.upload_uuid,
                    "version_id": res.version_id,
                },
                ensure_ascii=False,
            )
            + "\n"
        )
        return 0

    if args.cmd == "sync-site":
        sync_res = sync_site_checkout(
            site_dir=args.site_dir,
            xpi_path=args.xpi,
            version=args.version,
            branch=args.branch,
            commit=args.commit,
            push=args.push,
            remote=args.remote,
        )
        sys.stdout.write(json.dumps(sync_res, ensure_ascii=False) + "\n")
        return 0

    if args.cmd == "publish-listed":
        issuer = os.environ.get("AMO_JWT_ISSUER", "").strip()
        secret = os.environ.get("AMO_JWT_SECRET", "").strip()
        if not issuer or not secret:
            sys.stderr.write("缺少环境变量 AMO_JWT_ISSUER 或 AMO_JWT_SECRET\n")
            return 2
        client = AmoV5Client(
            issuer=issuer,
            secret=secret,
            base_url=args.amo_base_url,
            validation_timeout_sec=args.validation_timeout,
        )
        listed_res = publish_listed_firefox_release(client=client, store_dir=args.store_dir)
        sys.stdout.write(
            json.dumps(
                {
                    "addon_id": listed_res.addon_id,
                    "version": listed_res.version,
                    "upload_uuid": listed_res.upload_uuid,
                    "version_id": listed_res.version_id,
                    "edit_url": listed_res.edit_url,
                    "status": listed_res.status,
                },
                ensure_ascii=False,
            )
            + "\n"
        )
        return 0

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
