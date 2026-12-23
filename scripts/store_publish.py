"""Solen 浏览器扩展官方商店自动化发布脚本（Microsoft Edge Add-ons Publish API v1.1 与 Chrome Web Store API v2）。

零第三方依赖，仅使用 Python 标准库，供 `.github/workflows/release.yml` 在发版时自动上传
`solen-extension-chromium-store-<version>.zip` 并提交审核；若目标商店已有版本正在审核中，
默认安全跳过且绝不撤销排队中的审核，仅在 Chrome 显式启用 `--replace-pending` 时调用
`:cancelSubmission` 取消待审修订后立即替换为新包。
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, cast

DEFAULT_EDGE_API_BASE = "https://api.addons.microsoftedge.microsoft.com/v1"
DEFAULT_EDGE_PRODUCT_ID = "09290f4f-1153-45ab-a9d6-82b9deb78a58"

DEFAULT_CHROME_API_BASE = "https://chromewebstore.googleapis.com"
DEFAULT_CHROME_TOKEN_URL = "https://oauth2.googleapis.com/token"
DEFAULT_CHROME_PUBLISHER_ID = "dd90bc0f-441b-4001-a55c-f88d03cf227e"
DEFAULT_CHROME_EXTENSION_ID = "coiiepkdgdmgpcjhcnlicfaankpkonli"

DEFAULT_POLL_INTERVAL_SEC = 5.0
DEFAULT_POLL_TIMEOUT_SEC = 300.0
HTTP_TIMEOUT_SEC = 60.0
HTTP_CONFLICT = 409
HTTP_BAD_REQUEST = 400
MAX_EDGE_NOTES_CHARS = 2000


class StorePublishError(RuntimeError):
    """官方商店 Publish API 调用或轮询失败。"""


def _validate_https_or_loopback(url: str) -> str:
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme == "https":
        return url
    if parsed.scheme == "http" and parsed.hostname in {"127.0.0.1", "localhost", "::1"}:
        return url
    msg = f"拒绝非 HTTPS 商店 API 地址：{url}"
    raise StorePublishError(msg)


def _http_request(
    method: str,
    url: str,
    *,
    headers: dict[str, str] | None = None,
    body: bytes | None = None,
    timeout_sec: float = HTTP_TIMEOUT_SEC,
) -> tuple[int, dict[str, str], bytes]:
    _validate_https_or_loopback(url)
    req = urllib.request.Request(url, data=body, headers=headers or {}, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
            status = int(resp.status)
            resp_headers = {k.lower(): v for k, v in resp.headers.items()}
            return status, resp_headers, resp.read()
    except urllib.error.HTTPError as exc:
        resp_headers = {k.lower(): v for k, v in exc.headers.items()} if exc.headers else {}
        return int(exc.code), resp_headers, exc.read()
    except urllib.error.URLError as exc:
        msg = f"{method} {url} 网络请求失败：{exc.reason}"
        raise StorePublishError(msg) from exc


def _decode_json_dict(raw: bytes, context: str) -> dict[str, Any]:
    if not raw.strip():
        return {}
    try:
        parsed: Any = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        msg = f"{context} 响应不是合法 JSON：{raw[:300]!r}"
        raise StorePublishError(msg) from exc
    if not isinstance(parsed, dict):
        msg = f"{context} 响应 JSON 顶层不是对象"
        raise StorePublishError(msg)
    return cast("dict[str, Any]", parsed)


def _extract_operation_id(location: str) -> str:
    cleaned = location.strip().rstrip("/")
    if not cleaned:
        return ""
    return cleaned.rsplit("/", 1)[-1]


def _read_notes(notes_path: Path | None, max_chars: int = MAX_EDGE_NOTES_CHARS) -> str:
    if notes_path is None or not notes_path.is_file():
        return "Automated release update via GitHub Actions."
    text = notes_path.read_text(encoding="utf-8").strip()
    if not text:
        return "Automated release update via GitHub Actions."
    if len(text) <= max_chars:
        return text
    return text[: max_chars - 3].rstrip() + "..."


def _looks_like_in_review_error(status: int, raw_body: bytes) -> bool:
    lower = raw_body.decode("utf-8", errors="replace").lower()
    if status == HTTP_CONFLICT:
        return True
    keywords = (
        "inreview",
        "in review",
        "pending_review",
        "pending review",
        "already in review",
        "submission in progress",
        "currently under review",
    )
    return status in {HTTP_BAD_REQUEST, HTTP_CONFLICT} and any(k in lower for k in keywords)


def _poll_edge_operation(
    *,
    poll_url: str,
    headers: dict[str, str],
    phase: str,
    poll_interval_sec: float,
    poll_timeout_sec: float,
) -> dict[str, Any]:
    deadline = time.monotonic() + poll_timeout_sec
    while True:
        status, _, raw = _http_request("GET", poll_url, headers=headers)
        if status < 200 or status >= 300:
            msg = f"Edge {phase} 状态查询失败（HTTP {status}）：{raw.decode('utf-8', errors='replace')[:400]}"
            raise StorePublishError(msg)
        data = _decode_json_dict(raw, f"Edge {phase}")
        op_status = str(data.get("status", "")).strip()
        if op_status == "Succeeded":
            return data
        if op_status == "Failed":
            detail = data.get("message") or data.get("errors") or data
            msg = f"Edge {phase} 失败：{detail}"
            raise StorePublishError(msg)
        if time.monotonic() >= deadline:
            msg = f"Edge {phase} 轮询超时（最后状态：{op_status or 'unknown'}）"
            raise StorePublishError(msg)
        time.sleep(poll_interval_sec)


def publish_edge(
    *,
    zip_path: Path,
    product_id: str,
    client_id: str,
    api_key: str,
    notes: str = "",
    api_base: str = DEFAULT_EDGE_API_BASE,
    poll_interval_sec: float = DEFAULT_POLL_INTERVAL_SEC,
    poll_timeout_sec: float = DEFAULT_POLL_TIMEOUT_SEC,
) -> dict[str, Any]:
    """使用 Microsoft Edge Add-ons Publish API v1.1 上传新包并提交审核。"""
    if not zip_path.is_file():
        msg = f"找不到待上传扩展包：{zip_path}"
        raise StorePublishError(msg)
    if not product_id or not client_id or not api_key:
        msg = "Edge Publish API 缺少 product_id / client_id / api_key"
        raise StorePublishError(msg)

    base = api_base.rstrip("/")
    auth_headers = {
        "Authorization": f"ApiKey {api_key}",
        "X-ClientID": client_id,
    }
    upload_url = f"{base}/products/{urllib.parse.quote(product_id, safe='')}/submissions/draft/package"
    upload_status, upload_headers, upload_body = _http_request(
        "POST",
        upload_url,
        headers={**auth_headers, "Content-Type": "application/zip"},
        body=zip_path.read_bytes(),
    )
    if _looks_like_in_review_error(upload_status, upload_body):
        return {
            "store": "edge",
            "status": "skipped_in_review",
            "product_id": product_id,
            "http_status": upload_status,
            "detail": upload_body.decode("utf-8", errors="replace")[:400],
        }
    if upload_status < 200 or upload_status >= 300:
        msg = f"Edge 上传扩展包失败（HTTP {upload_status}）：{upload_body.decode('utf-8', errors='replace')[:400]}"
        raise StorePublishError(msg)

    upload_op_id = _extract_operation_id(upload_headers.get("location", ""))
    if not upload_op_id:
        msg = "Edge 上传扩展包响应缺少 Location operationId"
        raise StorePublishError(msg)

    upload_poll_url = (
        f"{base}/products/{urllib.parse.quote(product_id, safe='')}/submissions/draft/package/operations/"
        f"{urllib.parse.quote(upload_op_id, safe='')}"
    )
    _poll_edge_operation(
        poll_url=upload_poll_url,
        headers=auth_headers,
        phase="upload",
        poll_interval_sec=poll_interval_sec,
        poll_timeout_sec=poll_timeout_sec,
    )

    submit_url = f"{base}/products/{urllib.parse.quote(product_id, safe='')}/submissions"
    submit_payload = json.dumps({"notes": notes or "Automated release update."}, ensure_ascii=False).encode("utf-8")
    submit_status, submit_headers, submit_body = _http_request(
        "POST",
        submit_url,
        headers={**auth_headers, "Content-Type": "application/json"},
        body=submit_payload,
    )
    if _looks_like_in_review_error(submit_status, submit_body):
        return {
            "store": "edge",
            "status": "skipped_in_review",
            "product_id": product_id,
            "upload_operation_id": upload_op_id,
            "http_status": submit_status,
            "detail": submit_body.decode("utf-8", errors="replace")[:400],
        }
    if submit_status < 200 or submit_status >= 300:
        msg = f"Edge 提交审核失败（HTTP {submit_status}）：{submit_body.decode('utf-8', errors='replace')[:400]}"
        raise StorePublishError(msg)

    publish_op_id = _extract_operation_id(submit_headers.get("location", ""))
    if publish_op_id:
        publish_poll_url = (
            f"{base}/products/{urllib.parse.quote(product_id, safe='')}/submissions/operations/"
            f"{urllib.parse.quote(publish_op_id, safe='')}"
        )
        _poll_edge_operation(
            poll_url=publish_poll_url,
            headers=auth_headers,
            phase="publish",
            poll_interval_sec=poll_interval_sec,
            poll_timeout_sec=poll_timeout_sec,
        )

    return {
        "store": "edge",
        "status": "submitted",
        "product_id": product_id,
        "upload_operation_id": upload_op_id,
        "publish_operation_id": publish_op_id,
    }


def _exchange_chrome_access_token(
    *,
    client_id: str,
    client_secret: str,
    refresh_token: str,
    token_url: str,
) -> str:
    form = urllib.parse.urlencode(
        {
            "client_id": client_id,
            "client_secret": client_secret,
            "refresh_token": refresh_token,
            "grant_type": "refresh_token",
        }
    ).encode("utf-8")
    status, _, raw = _http_request(
        "POST",
        token_url,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        body=form,
    )
    if status < 200 or status >= 300:
        msg = f"Chrome OAuth 刷新 access_token 失败（HTTP {status}）：{raw.decode('utf-8', errors='replace')[:400]}"
        raise StorePublishError(msg)
    data = _decode_json_dict(raw, "Chrome OAuth")
    token = data.get("access_token")
    if not isinstance(token, str) or not token.strip():
        msg = "Chrome OAuth 响应缺少 access_token"
        raise StorePublishError(msg)
    return token.strip()


def _extract_chrome_submitted_state(status_data: dict[str, Any]) -> str:
    submitted_rev = status_data.get("submittedItemRevisionStatus")
    if isinstance(submitted_rev, dict):
        return str(cast("dict[str, Any]", submitted_rev).get("state", "")).upper()
    return ""


def _cancel_chrome_submission(
    *,
    cancel_url: str,
    status_url: str,
    auth_headers: dict[str, str],
    poll_interval_sec: float,
    poll_timeout_sec: float,
) -> None:
    """调用 Chrome Web Store API v2 `:cancelSubmission` 并轮询确认不再处于 `PENDING_REVIEW`。"""
    cancel_code, _, cancel_raw = _http_request(
        "POST",
        cancel_url,
        headers={**auth_headers, "Content-Type": "application/json"},
        body=b"{}",
    )
    if cancel_code < 200 or cancel_code >= 300:
        msg = (
            f"Chrome cancelSubmission 失败（HTTP {cancel_code}）：{cancel_raw.decode('utf-8', errors='replace')[:400]}"
        )
        raise StorePublishError(msg)

    deadline = time.monotonic() + poll_timeout_sec
    while True:
        st_code, _, st_raw = _http_request("GET", status_url, headers=auth_headers)
        if st_code < 200 or st_code >= 300:
            msg = f"Chrome 取消待审后查询状态失败（HTTP {st_code}）：{st_raw.decode('utf-8', errors='replace')[:400]}"
            raise StorePublishError(msg)
        st_data = _decode_json_dict(st_raw, "Chrome fetchStatus")
        submitted_state = _extract_chrome_submitted_state(st_data)
        if submitted_state != "PENDING_REVIEW":
            return
        if time.monotonic() >= deadline:
            msg = "Chrome 取消待审提交后轮询超时（仍为 PENDING_REVIEW）"
            raise StorePublishError(msg)
        time.sleep(poll_interval_sec)


def publish_chrome(
    *,
    zip_path: Path,
    publisher_id: str,
    extension_id: str,
    client_id: str,
    client_secret: str,
    refresh_token: str,
    replace_pending: bool = False,
    api_base: str = DEFAULT_CHROME_API_BASE,
    token_url: str = DEFAULT_CHROME_TOKEN_URL,
    poll_interval_sec: float = DEFAULT_POLL_INTERVAL_SEC,
    poll_timeout_sec: float = DEFAULT_POLL_TIMEOUT_SEC,
) -> dict[str, Any]:
    """使用 Chrome Web Store API v2 检查审核态、上传新包并提交审核发布。"""
    if not zip_path.is_file():
        msg = f"找不到待上传扩展包：{zip_path}"
        raise StorePublishError(msg)
    if not publisher_id or not extension_id or not client_id or not client_secret or not refresh_token:
        msg = "Chrome Web Store API 缺少必要凭据参数"
        raise StorePublishError(msg)

    access_token = _exchange_chrome_access_token(
        client_id=client_id,
        client_secret=client_secret,
        refresh_token=refresh_token,
        token_url=token_url,
    )
    base = api_base.rstrip("/")
    pub_q = urllib.parse.quote(publisher_id, safe="")
    item_q = urllib.parse.quote(extension_id, safe="")
    auth_headers = {"Authorization": f"Bearer {access_token}"}

    # 1. 先查状态：默认若已有版本处于 PENDING_REVIEW 安全跳过；仅在 replace_pending=True 时取消待审修订
    status_url = f"{base}/v2/publishers/{pub_q}/items/{item_q}:fetchStatus"
    cancel_url = f"{base}/v2/publishers/{pub_q}/items/{item_q}:cancelSubmission"
    st_code, _, st_raw = _http_request("GET", status_url, headers=auth_headers)
    if st_code < 200 or st_code >= 300:
        msg = f"Chrome fetchStatus 失败（HTTP {st_code}）：{st_raw.decode('utf-8', errors='replace')[:400]}"
        raise StorePublishError(msg)
    st_data = _decode_json_dict(st_raw, "Chrome fetchStatus")
    submitted_state = _extract_chrome_submitted_state(st_data)
    cancelled_pending = False
    if submitted_state == "PENDING_REVIEW":
        if not replace_pending:
            return {
                "store": "chrome",
                "status": "skipped_in_review",
                "extension_id": extension_id,
                "submitted_state": submitted_state,
            }
        _cancel_chrome_submission(
            cancel_url=cancel_url,
            status_url=status_url,
            auth_headers=auth_headers,
            poll_interval_sec=poll_interval_sec,
            poll_timeout_sec=poll_timeout_sec,
        )
        cancelled_pending = True

    # 2. 上传新版本包（若存在并发进入 PENDING_REVIEW 的冲突，仅在 replace_pending=True 且未取消过时取消并重试一次）
    upload_url = f"{base}/upload/v2/publishers/{pub_q}/items/{item_q}:upload"
    zip_bytes = zip_path.read_bytes()
    up_code, _, up_raw = _http_request(
        "POST",
        upload_url,
        headers={**auth_headers, "Content-Type": "application/zip"},
        body=zip_bytes,
    )
    if _looks_like_in_review_error(up_code, up_raw):
        if not replace_pending or cancelled_pending:
            return {
                "store": "chrome",
                "status": "skipped_in_review",
                "extension_id": extension_id,
                "http_status": up_code,
                "detail": up_raw.decode("utf-8", errors="replace")[:400],
            }
        _cancel_chrome_submission(
            cancel_url=cancel_url,
            status_url=status_url,
            auth_headers=auth_headers,
            poll_interval_sec=poll_interval_sec,
            poll_timeout_sec=poll_timeout_sec,
        )
        cancelled_pending = True
        up_code, _, up_raw = _http_request(
            "POST",
            upload_url,
            headers={**auth_headers, "Content-Type": "application/zip"},
            body=zip_bytes,
        )
        if _looks_like_in_review_error(up_code, up_raw):
            msg = (
                f"Chrome 取消待审后重试上传仍遇审核冲突（HTTP {up_code}）："
                f"{up_raw.decode('utf-8', errors='replace')[:400]}"
            )
            raise StorePublishError(msg)
    if up_code < 200 or up_code >= 300:
        msg = f"Chrome 上传扩展包失败（HTTP {up_code}）：{up_raw.decode('utf-8', errors='replace')[:400]}"
        raise StorePublishError(msg)
    up_data = _decode_json_dict(up_raw, "Chrome upload")
    upload_state = str(up_data.get("uploadState", "")).upper()
    if upload_state == "FAILED":
        msg = f"Chrome 上传校验失败：{up_data}"
        raise StorePublishError(msg)

    if upload_state == "IN_PROGRESS":
        deadline = time.monotonic() + poll_timeout_sec
        while True:
            time.sleep(poll_interval_sec)
            p_code, _, p_raw = _http_request("GET", status_url, headers=auth_headers)
            if p_code < 200 or p_code >= 300:
                msg = f"Chrome 轮询上传状态失败（HTTP {p_code}）：{p_raw.decode('utf-8', errors='replace')[:400]}"
                raise StorePublishError(msg)
            p_data = _decode_json_dict(p_raw, "Chrome fetchStatus")
            async_state = str(p_data.get("lastAsyncUploadState", "")).upper()
            if async_state == "SUCCEEDED":
                break
            if async_state == "FAILED":
                msg = f"Chrome 异步上传校验失败：{p_data}"
                raise StorePublishError(msg)
            if time.monotonic() >= deadline:
                msg = f"Chrome 上传状态轮询超时（最后状态：{async_state or 'unknown'}）"
                raise StorePublishError(msg)

    # 3. 提交审核并默认自动发布
    publish_url = f"{base}/v2/publishers/{pub_q}/items/{item_q}:publish"
    pub_body = json.dumps({"publishType": "DEFAULT_PUBLISH"}).encode("utf-8")
    pub_code, _, pub_raw = _http_request(
        "POST",
        publish_url,
        headers={**auth_headers, "Content-Type": "application/json"},
        body=pub_body,
    )
    if _looks_like_in_review_error(pub_code, pub_raw):
        return {
            "store": "chrome",
            "status": "skipped_in_review",
            "extension_id": extension_id,
            "http_status": pub_code,
            "detail": pub_raw.decode("utf-8", errors="replace")[:400],
        }
    if pub_code < 200 or pub_code >= 300:
        msg = f"Chrome 提交发布失败（HTTP {pub_code}）：{pub_raw.decode('utf-8', errors='replace')[:400]}"
        raise StorePublishError(msg)
    pub_data = _decode_json_dict(pub_raw, "Chrome publish")

    result: dict[str, Any] = {
        "store": "chrome",
        "status": "submitted",
        "extension_id": extension_id,
        "crx_version": up_data.get("crxVersion", ""),
        "state": pub_data.get("state", ""),
    }
    if cancelled_pending:
        result["cancelled_pending"] = True
    return result


def main(argv: list[str] | None = None) -> int:
    """命令行入口：`edge` 与 `chrome`。"""
    parser = argparse.ArgumentParser(description="Solen 浏览器扩展官方商店自动发布工具")
    sub = parser.add_subparsers(dest="cmd", required=True)

    edge_p = sub.add_parser("edge", help="通过 Microsoft Edge Add-ons Publish API v1.1 上传并提审")
    edge_p.add_argument("--zip", type=Path, required=True, help="chromium-store ZIP 路径")
    edge_p.add_argument("--notes-file", type=Path, default=None, help="可选：本次版本变更说明文件")
    edge_p.add_argument(
        "--product-id",
        type=str,
        default=os.environ.get("EDGE_PRODUCT_ID") or DEFAULT_EDGE_PRODUCT_ID,
    )
    edge_p.add_argument("--api-base", type=str, default=DEFAULT_EDGE_API_BASE)
    edge_p.add_argument("--poll-interval", type=float, default=DEFAULT_POLL_INTERVAL_SEC)
    edge_p.add_argument("--poll-timeout", type=float, default=DEFAULT_POLL_TIMEOUT_SEC)

    chrome_p = sub.add_parser("chrome", help="通过 Chrome Web Store API v2 上传并提审")
    chrome_p.add_argument("--zip", type=Path, required=True, help="chromium-store ZIP 路径")
    chrome_p.add_argument(
        "--publisher-id",
        type=str,
        default=os.environ.get("CHROME_PUBLISHER_ID") or DEFAULT_CHROME_PUBLISHER_ID,
    )
    chrome_p.add_argument(
        "--extension-id",
        type=str,
        default=os.environ.get("CHROME_EXTENSION_ID") or DEFAULT_CHROME_EXTENSION_ID,
    )
    chrome_p.add_argument("--api-base", type=str, default=DEFAULT_CHROME_API_BASE)
    chrome_p.add_argument("--token-url", type=str, default=DEFAULT_CHROME_TOKEN_URL)
    chrome_p.add_argument("--poll-interval", type=float, default=DEFAULT_POLL_INTERVAL_SEC)
    chrome_p.add_argument("--poll-timeout", type=float, default=DEFAULT_POLL_TIMEOUT_SEC)
    chrome_p.add_argument(
        "--replace-pending",
        action="store_true",
        default=False,
        help="显式取消处于 PENDING_REVIEW 的待审提交并立即上传发布本次新包",
    )

    args = parser.parse_args(argv)
    if args.cmd == "edge":
        result = publish_edge(
            zip_path=args.zip,
            product_id=args.product_id,
            client_id=os.environ.get("EDGE_CLIENT_ID", "").strip(),
            api_key=os.environ.get("EDGE_API_KEY", "").strip(),
            notes=_read_notes(args.notes_file),
            api_base=args.api_base,
            poll_interval_sec=args.poll_interval,
            poll_timeout_sec=args.poll_timeout,
        )
        sys.stdout.write(json.dumps(result, ensure_ascii=False) + "\n")
        return 0

    if args.cmd == "chrome":
        result = publish_chrome(
            zip_path=args.zip,
            publisher_id=args.publisher_id,
            extension_id=args.extension_id,
            client_id=os.environ.get("CHROME_CLIENT_ID", "").strip(),
            client_secret=os.environ.get("CHROME_CLIENT_SECRET", "").strip(),
            refresh_token=os.environ.get("CHROME_REFRESH_TOKEN", "").strip(),
            replace_pending=bool(args.replace_pending),
            api_base=args.api_base,
            token_url=args.token_url,
            poll_interval_sec=args.poll_interval,
            poll_timeout_sec=args.poll_timeout,
        )
        sys.stdout.write(json.dumps(result, ensure_ascii=False) + "\n")
        return 0

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
