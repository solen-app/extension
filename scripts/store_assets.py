"""三家扩展商店（Chrome / Edge / Firefox AMO）合规物料校验与 Playwright 高清截图生成工具。

用法：
- `python scripts/store_assets.py render [--out store/screenshots]`：
  使用 Playwright 无头 Chromium 复用真实扩展 `popup.css` 与图标离线渲染标准尺寸（`1280x800` 与 `640x400`）PNG 展示图；
- `python scripts/store_assets.py verify [--store-dir store]`：
  校验 `store/listings.json` 三语字段与 `<= 132` 字符简短描述上限、8 项权限与 manifest 精确对齐、
  `store/PRIVACY.md` 与 `store/PERMISSIONS_REVIEW.md` 关键承诺，以及全部展示图 PNG 的 `IHDR` 像素尺寸。
"""

from __future__ import annotations

import argparse
import base64
import html
import json
import struct
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

import browser_ext

STORE_DIR = browser_ext.REPO_ROOT / "store"
SCREENSHOTS_DIR = STORE_DIR / "screenshots"

REQUIRED_STORE_LOCALES = ("zh-CN", "zh-TW", "en")
MAX_TITLE_CHARS = 45
MAX_SHORT_DESCRIPTION_CHARS = 132
MAX_DESCRIPTION_CHARS = 16000
MIN_SCREENSHOT_BYTES = 5 * 1024


@dataclass(frozen=True)
class ScreenshotSpec:
    """单张商店展示图规格定义。"""

    filename: str
    width: int
    height: int
    scene: str


EXPECTED_SCREENSHOTS: tuple[ScreenshotSpec, ...] = (
    ScreenshotSpec("01-media-and-takeover-1280x800.png", 1280, 800, "media"),
    ScreenshotSpec("02-batch-links-1280x800.png", 1280, 800, "batch"),
    ScreenshotSpec("03-privacy-cookie-auth-1280x800.png", 1280, 800, "privacy"),
    ScreenshotSpec("04-onboarding-cross-platform-1280x800.png", 1280, 800, "onboarding"),
    ScreenshotSpec("promo-tile-640x400.png", 640, 400, "promo"),
)


def read_png_dimensions(path: Path) -> tuple[int, int]:
    """解析 PNG `IHDR` 块返回 `(width, height)` 并校验文件头合法性。"""
    if not path.is_file():
        msg = f"缺少商店展示图：{path}"
        raise ValueError(msg)
    data = path.read_bytes()
    if len(data) < 24 or not data.startswith(browser_ext.PNG_SIGNATURE):
        msg = f"文件不是合法 PNG：{path}"
        raise ValueError(msg)
    chunk_type = data[12:16]
    if chunk_type != b"IHDR":
        msg = f"PNG 缺少 IHDR 头块：{path}"
        raise ValueError(msg)
    width, height = struct.unpack(">II", data[16:24])
    if len(data) < MIN_SCREENSHOT_BYTES:
        msg = f"PNG 体积过小（{len(data)} < {MIN_SCREENSHOT_BYTES} 字节），疑似空白截图：{path}"
        raise ValueError(msg)
    return int(width), int(height)


def _load_json_object(path: Path) -> dict[str, Any]:
    if not path.is_file():
        msg = f"缺少商店清单文件：{path}"
        raise ValueError(msg)
    raw: Any = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        msg = f"{path} 顶层必须是 JSON 对象"
        raise TypeError(msg)
    return cast("dict[str, Any]", raw)


def _verify_manifest_permissions_match(src: Path) -> set[str]:
    chromium = _load_json_object(src / "manifest.chromium.json")
    firefox = _load_json_object(src / "manifest.firefox.json")
    c_perms = set(cast("list[str]", chromium.get("permissions") or []))
    f_perms = set(cast("list[str]", firefox.get("permissions") or []))
    if c_perms != f_perms:
        msg = f"Chromium 与 Firefox 清单权限不一致：{sorted(c_perms)} vs {sorted(f_perms)}"
        raise ValueError(msg)
    return c_perms | {"host_permissions"}


def verify_store_assets(
    store_dir: Path = STORE_DIR,
    *,
    src: Path = browser_ext.EXT_SRC,
    contract_path: Path = browser_ext.CONTRACT_PATH,
    require_screenshots: bool = True,
) -> dict[str, Any]:
    """全量校验 `store/` 下的三语商店物料、权限说明、隐私政策与展示图尺寸。"""
    contract = browser_ext.read_contract(contract_path)
    expected_perm_keys = _verify_manifest_permissions_match(src)

    listings = _load_json_object(store_dir / "listings.json")
    ext_ids = listings.get("extension_ids")
    if not isinstance(ext_ids, dict):
        msg = "store/listings.json 缺少 extension_ids 对象"
        raise ValueError(msg)
    ext_ids_map = cast("dict[str, Any]", ext_ids)
    if ext_ids_map.get("chromium") != contract["CHROMIUM_EXTENSION_ID"]:
        msg = f"listings.json chromium ID 与 contract.json 不一致：{ext_ids_map.get('chromium')!r}"
        raise ValueError(msg)
    if ext_ids_map.get("firefox") != contract["FIREFOX_EXTENSION_ID"]:
        msg = f"listings.json firefox ID 与 contract.json 不一致：{ext_ids_map.get('firefox')!r}"
        raise ValueError(msg)
    if ext_ids_map.get("native_host") != contract["NATIVE_HOST_NAME"]:
        msg = f"listings.json native_host 与 contract.json 不一致：{ext_ids_map.get('native_host')!r}"
        raise ValueError(msg)

    stores_raw = listings.get("stores")
    if not isinstance(stores_raw, dict):
        msg = "store/listings.json 缺少 stores 对象"
        raise ValueError(msg)
    stores_map = cast("dict[str, Any]", stores_raw)
    for store_key in ("chrome_web_store", "microsoft_edge_addons", "firefox_amo"):
        cfg = stores_map.get(store_key)
        if not isinstance(cfg, dict):
            msg = f"store/listings.json 缺少商店配置：{store_key}"
            raise ValueError(msg)
        cfg_map = cast("dict[str, Any]", cfg)
        if cfg_map.get("remote_code_used") is not False:
            msg = f"{store_key} 必须声明 remote_code_used=false"
            raise ValueError(msg)
        if cfg_map.get("data_sold_or_transferred") is not False:
            msg = f"{store_key} 必须声明 data_sold_or_transferred=false"
            raise ValueError(msg)

    locales_raw = listings.get("locales")
    if not isinstance(locales_raw, dict):
        msg = "store/listings.json 缺少 locales 对象"
        raise ValueError(msg)
    locales_map = cast("dict[str, Any]", locales_raw)

    locale_summary: dict[str, dict[str, int]] = {}
    for loc in REQUIRED_STORE_LOCALES:
        entry_raw = locales_map.get(loc)
        if not isinstance(entry_raw, dict):
            msg = f"store/listings.json 缺少语言条目：{loc}"
            raise ValueError(msg)
        entry = cast("dict[str, Any]", entry_raw)

        title = entry.get("title")
        if not isinstance(title, str) or not title.strip():
            msg = f"{loc} 缺少 title"
            raise ValueError(msg)
        if len(title) > MAX_TITLE_CHARS:
            msg = f"{loc} title 超过 {MAX_TITLE_CHARS} 字符上限（当前 {len(title)}）：{title!r}"
            raise ValueError(msg)

        short_desc = entry.get("short_description")
        if not isinstance(short_desc, str) or not short_desc.strip():
            msg = f"{loc} 缺少 short_description"
            raise ValueError(msg)
        if len(short_desc) > MAX_SHORT_DESCRIPTION_CHARS:
            msg = (
                f"{loc} short_description 超过 Chrome Web Store {MAX_SHORT_DESCRIPTION_CHARS} 字符上限"
                f"（当前 {len(short_desc)}）：{short_desc!r}"
            )
            raise ValueError(msg)

        desc = entry.get("description")
        if not isinstance(desc, str) or len(desc.strip()) < 100 or len(desc) > MAX_DESCRIPTION_CHARS:
            msg = f"{loc} description 长度不合规（需 100..={MAX_DESCRIPTION_CHARS} 字符）"
            raise ValueError(msg)

        single_purpose = entry.get("single_purpose")
        if not isinstance(single_purpose, str) or not single_purpose.strip():
            msg = f"{loc} 缺少 single_purpose 声明"
            raise ValueError(msg)

        perms_raw = entry.get("permissions")
        if not isinstance(perms_raw, dict):
            msg = f"{loc} 缺少 permissions 映射"
            raise ValueError(msg)
        perms_map = cast("dict[str, Any]", perms_raw)
        actual_keys = set(perms_map.keys())
        if actual_keys != expected_perm_keys:
            missing = sorted(expected_perm_keys - actual_keys)
            extra = sorted(actual_keys - expected_perm_keys)
            msg = f"{loc} permissions 键集与 manifest 不一致：缺 {missing}，多 {extra}"
            raise ValueError(msg)
        for p_key, p_val in perms_map.items():
            if not isinstance(p_val, str) or len(p_val.strip()) < 12:
                msg = f"{loc} 权限 {p_key} 的理由说明过短或为空"
                raise ValueError(msg)

        locale_summary[loc] = {
            "title_len": len(title),
            "short_description_len": len(short_desc),
            "description_len": len(desc),
        }

    privacy_path = store_dir / "PRIVACY.md"
    if not privacy_path.is_file():
        msg = f"缺少独立隐私政策文档：{privacy_path}"
        raise ValueError(msg)
    privacy_text = privacy_path.read_text(encoding="utf-8")
    for required_token in (
        "https://solenapp.org/privacy#extension",
        contract["NATIVE_HOST_NAME"],
        "No Remotely Hosted Code",
        "incognito: false",
    ):
        if required_token not in privacy_text:
            msg = f"store/PRIVACY.md 缺少关键声明：{required_token}"
            raise ValueError(msg)

    review_path = store_dir / "PERMISSIONS_REVIEW.md"
    if not review_path.is_file():
        msg = f"缺少权限审查说明文档：{review_path}"
        raise ValueError(msg)
    review_text = review_path.read_text(encoding="utf-8")
    for required_token in (
        contract["CHROMIUM_EXTENSION_ID"],
        contract["FIREFOX_EXTENSION_ID"],
        contract["NATIVE_HOST_NAME"],
        *sorted(expected_perm_keys),
    ):
        if required_token not in review_text:
            msg = f"store/PERMISSIONS_REVIEW.md 缺少必要审查项：{required_token}"
            raise ValueError(msg)

    verified_images: dict[str, str] = {}
    if require_screenshots:
        shots_dir = store_dir / "screenshots"
        for spec in EXPECTED_SCREENSHOTS:
            img_path = shots_dir / spec.filename
            w, h = read_png_dimensions(img_path)
            if (w, h) != (spec.width, spec.height):
                msg = f"展示图 {spec.filename} 尺寸不匹配：期望 {spec.width}x{spec.height}，实际 {w}x{h}"
                raise ValueError(msg)
            verified_images[spec.filename] = f"{w}x{h}"

    return {
        "locales": locale_summary,
        "permissions_count": len(expected_perm_keys),
        "screenshots": verified_images,
    }


def _icon_data_uri(src: Path, name: str = "128.png") -> str:
    raw = (src / "icons" / name).read_bytes()
    b64 = base64.b64encode(raw).decode("ascii")
    return f"data:image/png;base64,{b64}"


def _popup_css_text(src: Path) -> str:
    return (src / "popup" / "popup.css").read_text(encoding="utf-8")


def _wrap_showcase_html(
    *,
    width: int,
    height: int,
    popup_css: str,
    body_markup: str,
    extra_css: str = "",
) -> str:
    return f"""<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8" />
  <style>
    {popup_css}
    html, body {{
      width: {width}px;
      height: {height}px;
      max-height: none;
      min-height: 0;
      margin: 0;
      padding: 0;
      overflow: hidden;
      background: radial-gradient(1100px 680px at 14% 10%, rgba(56, 189, 248, 0.11), transparent 62%),
                  radial-gradient(820px 540px at 88% 92%, rgba(56, 189, 248, 0.06), transparent 60%),
                  #07090e;
      color: var(--ink);
      display: block;
    }}
    .stage {{
      width: 100%;
      height: 100%;
      padding: 46px 56px;
      display: grid;
      grid-template-columns: 1fr 412px;
      gap: 44px;
      align-items: center;
    }}
    .left-col {{
      display: flex;
      flex-direction: column;
      gap: 22px;
      min-width: 0;
    }}
    .eyebrow {{
      display: inline-flex;
      align-items: center;
      gap: 8px;
      align-self: flex-start;
      padding: 5px 12px;
      border-radius: 999px;
      border: 1px solid rgba(56, 189, 248, 0.32);
      background: rgba(56, 189, 248, 0.1);
      color: #7dd3fc;
      font-size: 12.5px;
      font-weight: 600;
      letter-spacing: 0.02em;
    }}
    .hero-title {{
      margin: 0;
      font-size: 38px;
      line-height: 1.2;
      font-weight: 700;
      letter-spacing: -0.02em;
      color: rgba(248, 250, 252, 0.98);
    }}
    .hero-sub {{
      margin: 0;
      font-size: 16px;
      line-height: 1.6;
      color: var(--ink2);
      max-width: 610px;
    }}
    .mock-browser {{
      border: 1px solid rgba(255, 255, 255, 0.11);
      border-radius: 16px;
      background: rgba(15, 19, 28, 0.9);
      overflow: hidden;
      box-shadow: 0 24px 60px rgba(0, 0, 0, 0.48);
    }}
    .browser-bar {{
      display: flex;
      align-items: center;
      gap: 10px;
      padding: 10px 14px;
      background: rgba(255, 255, 255, 0.03);
      border-bottom: 1px solid rgba(255, 255, 255, 0.08);
      font-size: 12px;
      color: var(--ink3);
    }}
    .dots {{
      display: flex;
      gap: 6px;
    }}
    .dots span {{
      width: 10px;
      height: 10px;
      border-radius: 50%;
      background: rgba(255, 255, 255, 0.16);
    }}
    .url-pill {{
      flex: 1;
      background: rgba(0, 0, 0, 0.34);
      border: 1px solid rgba(255, 255, 255, 0.07);
      border-radius: 8px;
      padding: 4px 10px;
      color: var(--ink2);
      font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
      font-size: 11.5px;
    }}
    .popup-shell {{
      width: 412px;
      border-radius: 18px;
      border: 1px solid rgba(255, 255, 255, 0.14);
      background: var(--bg);
      padding: 16px;
      display: flex;
      flex-direction: column;
      gap: 12px;
      box-shadow: 0 28px 70px rgba(0, 0, 0, 0.62);
    }}
    .feature-grid {{
      display: grid;
      grid-template-columns: 1fr 1fr;
      gap: 12px;
    }}
    .feature-card {{
      border: 1px solid rgba(255, 255, 255, 0.09);
      border-radius: 12px;
      background: rgba(255, 255, 255, 0.03);
      padding: 14px 16px;
      display: flex;
      flex-direction: column;
      gap: 6px;
    }}
    .feature-card strong {{
      font-size: 14px;
      color: var(--ink);
    }}
    .feature-card span {{
      font-size: 12.5px;
      line-height: 1.5;
      color: var(--ink2);
    }}
    .video-canvas {{
      position: relative;
      height: 290px;
      background: linear-gradient(145deg, #10192b, #0b0f18);
      padding: 22px;
      display: flex;
      flex-direction: column;
      justify-content: space-between;
    }}
    .overlay-bar {{
      display: inline-flex;
      align-items: center;
      gap: 8px;
      padding: 7px 11px;
      border-radius: 11px;
      background: rgba(11, 14, 20, 0.94);
      border: 1px solid rgba(56, 189, 248, 0.45);
      box-shadow: 0 12px 30px rgba(0, 0, 0, 0.45);
    }}
    .overlay-pill-accent {{
      padding: 2px 8px;
      border-radius: 6px;
      background: rgba(56, 189, 248, 0.18);
      color: #38bdf8;
      font-size: 11.5px;
      font-weight: 600;
    }}
    .overlay-pill-muted {{
      padding: 2px 8px;
      border-radius: 6px;
      border: 1px solid rgba(255, 255, 255, 0.14);
      color: rgba(242, 245, 250, 0.75);
      font-size: 11px;
    }}
    .progress-track {{
      height: 5px;
      border-radius: 99px;
      background: rgba(255, 255, 255, 0.12);
      overflow: hidden;
    }}
    .progress-meta {{
      display: flex;
      justify-content: space-between;
      margin-top: 8px;
      font-size: 11.5px;
      color: rgba(242, 245, 250, 0.58);
    }}
    .batch-preview-grid {{
      padding: 22px;
      display: grid;
      grid-template-columns: 1fr 220px;
      gap: 18px;
      align-items: start;
    }}
    .link-chip-sel {{
      padding: 9px 12px;
      border-radius: 8px;
      background: rgba(56, 189, 248, 0.12);
      border: 1px solid rgba(56, 189, 248, 0.38);
      color: #e0f2fe;
    }}
    .link-chip-dim {{
      padding: 9px 12px;
      border-radius: 8px;
      background: rgba(255, 255, 255, 0.03);
      border: 1px solid rgba(255, 255, 255, 0.08);
      color: var(--ink3);
    }}
    .ctx-menu {{
      border-radius: 12px;
      border: 1px solid rgba(255, 255, 255, 0.14);
      background: #0d111a;
      padding: 8px;
      box-shadow: 0 18px 40px rgba(0, 0, 0, 0.55);
      font-size: 12.5px;
    }}
    .ctx-item-active {{
      padding: 7px 10px;
      border-radius: 7px;
      background: rgba(56, 189, 248, 0.16);
      color: #38bdf8;
      font-weight: 600;
    }}
    {extra_css}
  </style>
</head>
<body>
  {body_markup}
</body>
</html>
"""


def _build_scene_html(scene: str, *, width: int, height: int, src: Path) -> str:
    popup_css = _popup_css_text(src)
    logo_uri = _icon_data_uri(src, "128.png")
    logo_img = f'<img src="{logo_uri}" alt="Solen" class="logo" width="20" height="20" />'

    if scene == "media":
        body = f"""
        <div class="stage">
          <div class="left-col">
            <div class="eyebrow">Chrome · Edge · Firefox MV3</div>
            <h1 class="hero-title">网页非 DRM 音视频流识别<br/>多清晰度一键直达 Solen</h1>
            <p class="hero-sub">
              实时识别 HLS / DASH 与直链音视频，清晰标示可下载与 DRM 保护状态；
              普通窗口按需悬停显示 Shadow DOM 操作条，全屏与办公站点自动静默。
            </p>
            <div class="mock-browser">
              <div class="browser-bar">
                <div class="dots"><span></span><span></span><span></span></div>
                <div class="url-pill">https://media.example.org/watch/solen-4k-demo</div>
              </div>
              <div class="video-canvas">
                <div style="display:flex; justify-content:flex-end;">
                  <div class="overlay-bar">
                    <img src="{logo_uri}" width="16" height="16" alt="" />
                    <span style="font-size:12px; font-weight:600; color:#f8fafc;">Solen 下载</span>
                    <span class="overlay-pill-accent">1080p ▾</span>
                    <span class="overlay-pill-muted">选择流 (3)</span>
                  </div>
                </div>
                <div>
                  <div style="font-size:13px; color:#7dd3fc; margin-bottom:6px;">
                    Shadow DOM 隔离悬浮条 · 全屏与画中画自动隐藏
                  </div>
                  <div class="progress-track">
                    <div style="width:62%; height:100%; background:#38bdf8;"></div>
                  </div>
                  <div class="progress-meta">
                    <span>08:42 / 14:05 · HLS 1080p60</span>
                    <span>按住 Option / Alt 可临时交回浏览器</span>
                  </div>
                </div>
              </div>
            </div>
          </div>
          <div class="popup-shell">
            <header class="topbar">
              <div class="brand">{logo_img}<span class="brand-name">Solen</span></div>
              <div class="top-actions">
                <button class="btn btn-text" type="button">刷新</button>
                <button class="btn btn-secondary" type="button">打开设置</button>
              </div>
            </header>
            <section class="panel status-card">
              <div class="status-row">
                <span class="dot ok"></span>
                <div class="status-text">
                  <div class="status-title">已连接到 Solen</div>
                  <div class="status-detail">自动接管：已开启</div>
                </div>
              </div>
              <div class="site-toggle-row">
                <label class="site-toggle-label">
                  <span class="site-toggle-text">
                    <span class="site-toggle-title">在此网站显示视频悬浮按钮</span>
                    <span class="site-toggle-host">media.example.org</span>
                  </span>
                  <input type="checkbox" class="switch-input" checked />
                  <span class="switch-track"></span>
                </label>
              </div>
            </section>
            <section class="media-section">
              <div class="section-head">
                <h2>本页识别到的媒体</h2>
                <span class="media-summary">识别到 3 项 · 可下载 2 项</span>
              </div>
              <div class="media-list" style="max-height:none;">
                <div class="media-item selected">
                  <input type="checkbox" class="media-checkbox" checked />
                  <div class="media-info">
                    <div class="media-name">solen-4k-demo-1080p.m3u8</div>
                    <div class="media-meta">
                      <span class="badge format">HLS · 1080p</span>
                      <span class="badge supported">可下载</span>
                    </div>
                  </div>
                  <button class="btn btn-primary btn-compact" type="button">下载</button>
                </div>
                <div class="media-item">
                  <input type="checkbox" class="media-checkbox" />
                  <div class="media-info">
                    <div class="media-name">solen-4k-demo-720p.m3u8</div>
                    <div class="media-meta">
                      <span class="badge format">HLS · 720p</span>
                      <span class="badge supported">可下载</span>
                    </div>
                  </div>
                  <button class="btn btn-secondary btn-compact" type="button">下载</button>
                </div>
                <div class="media-item unselectable">
                  <input type="checkbox" class="media-checkbox" disabled />
                  <div class="media-info">
                    <div class="media-name">protected-preview.mpd</div>
                    <div class="media-meta">
                      <span class="badge format">DASH</span>
                      <span class="badge drm">DRM · 禁止下载</span>
                    </div>
                  </div>
                  <button class="btn btn-secondary btn-compact" type="button" disabled>下载</button>
                </div>
              </div>
            </section>
            <footer class="footer-hint">按住 Option 点击下载可临时交给浏览器</footer>
          </div>
        </div>
        """
        return _wrap_showcase_html(width=width, height=height, popup_css=popup_css, body_markup=body)

    if scene == "batch":
        body = f"""
        <div class="stage">
          <div class="left-col">
            <div class="eyebrow">Batch Handoff · Per-Origin Cookie Isolation</div>
            <h1 class="hero-title">右键一键批量下载全部链接<br/>严格跨站凭据隔离</h1>
            <p class="hero-sub">
              支持网页选区或整页链接一次送入 Solen 批量预览（上限 2000 条），
              按目标源严格隔离跨站 Cookie，拦截 HTTPS 到 HTTP 的降级凭据泄露。
            </p>
            <div class="mock-browser">
              <div class="browser-bar">
                <div class="dots"><span></span><span></span><span></span></div>
                <div class="url-pill">https://releases.example.org/datasets/2026-q4/</div>
              </div>
              <div class="batch-preview-grid">
                <div style="display:flex; flex-direction:column; gap:10px; font-size:13px;">
                  <div class="link-chip-sel">✓ dataset-part-01.tar.zst · 1.8 GB</div>
                  <div class="link-chip-sel">✓ dataset-part-02.tar.zst · 1.8 GB</div>
                  <div class="link-chip-sel">✓ checksums.sha256 · 4.2 KB</div>
                  <div class="link-chip-dim">mirror.other-host.org/readme.pdf（独立源隔离）</div>
                </div>
                <div class="ctx-menu">
                  <div style="padding:7px 10px; color:var(--ink3);">另存为…</div>
                  <div style="height:1px; background:rgba(255,255,255,0.08); margin:4px 0;"></div>
                  <div style="padding:7px 10px; border-radius:7px; color:var(--ink);">用 Solen 下载</div>
                  <div class="ctx-item-active">用 Solen 下载全部链接</div>
                </div>
              </div>
            </div>
          </div>
          <div class="popup-shell">
            <header class="topbar">
              <div class="brand">{logo_img}<span class="brand-name">Solen</span></div>
              <div class="top-actions">
                <button class="btn btn-text" type="button">刷新</button>
                <button class="btn btn-secondary" type="button">打开设置</button>
              </div>
            </header>
            <section class="media-section">
              <div class="section-head">
                <h2>本页识别到的媒体</h2>
                <span class="media-summary">识别到 4 项 · 可下载 4 项</span>
              </div>
              <div class="media-batch-bar">
                <label class="select-all-label">
                  <input type="checkbox" class="media-checkbox" checked />
                  <span>全选可下载</span>
                </label>
                <span class="selected-count">已选 3 项</span>
                <button class="btn btn-primary btn-compact" type="button">下载已选（3）</button>
              </div>
              <div class="media-list" style="max-height:none;">
                <div class="media-item selected">
                  <input type="checkbox" class="media-checkbox" checked />
                  <div class="media-info">
                    <div class="media-name">lecture-01-intro.mp4</div>
                    <div class="media-meta">
                      <span class="badge format">MP4 · 1080p</span>
                      <span class="badge supported">可下载</span>
                    </div>
                  </div>
                  <button class="btn btn-secondary btn-compact" type="button">已发送</button>
                </div>
                <div class="media-item selected">
                  <input type="checkbox" class="media-checkbox" checked />
                  <div class="media-info">
                    <div class="media-name">lecture-02-architecture.mp4</div>
                    <div class="media-meta">
                      <span class="badge format">MP4 · 1080p</span>
                      <span class="badge supported">可下载</span>
                    </div>
                  </div>
                  <button class="btn btn-secondary btn-compact" type="button">已发送</button>
                </div>
                <div class="media-item selected">
                  <input type="checkbox" class="media-checkbox" checked />
                  <div class="media-info">
                    <div class="media-name">lecture-03-benchmarks.mp4</div>
                    <div class="media-meta">
                      <span class="badge format">MP4 · 1080p</span>
                      <span class="badge supported">可下载</span>
                    </div>
                  </div>
                  <button class="btn btn-secondary btn-compact" type="button">已发送</button>
                </div>
              </div>
              <div class="feedback ok">已交批量预览 · 跨站凭据已按目标源隔离</div>
            </section>
          </div>
        </div>
        """
        return _wrap_showcase_html(width=width, height=height, popup_css=popup_css, body_markup=body)

    if scene == "privacy":
        body = f"""
        <div class="stage">
          <div class="left-col">
            <div class="eyebrow">Privacy First · Zero Telemetry</div>
            <h1 class="hero-title">按站点授权普通窗口 Cookie<br/>无痕模式零触碰、零落盘</h1>
            <p class="hero-sub">
              数据严格留在本机 Native Messaging 通道，不经任何第三方服务器。
              普通窗口登录态按域名显式确认、随时一键撤销，免去高危全盘访问权限。
            </p>
            <div class="feature-grid">
              <div class="feature-card">
                <strong>仅限普通窗口（incognito: false）</strong>
                <span>站点 Cookie 授权严格跳过无痕与私密窗口，私密会话开关绝不写入 storage.local。</span>
              </div>
              <div class="feature-card">
                <strong>本机 Native Messaging 直连</strong>
                <span>仅与本机 org.solenapp.solen 通信，零统计 SDK、零广告、零远程代码加载。</span>
              </div>
              <div class="feature-card">
                <strong>跨站与容器严格隔离</strong>
                <span>按目标源匹配 Cookie，拦截 HTTPS→HTTP 降级凭据，兼容 Firefox Containers。</span>
              </div>
              <div class="feature-card">
                <strong>开源透明可复现构建</strong>
                <span>全部源码公开于 GitHub，确定性 ZIP 构建与自动化校验全流程可审计。</span>
              </div>
            </div>
          </div>
          <div class="popup-shell">
            <header class="topbar">
              <div class="brand">{logo_img}<span class="brand-name">Solen</span></div>
              <div class="top-actions">
                <button class="btn btn-text" type="button">刷新</button>
                <button class="btn btn-secondary" type="button">打开设置</button>
              </div>
            </header>
            <section class="panel status-card">
              <div class="status-row">
                <span class="dot ok"></span>
                <div class="status-text">
                  <div class="status-title">已连接到 Solen</div>
                  <div class="status-detail">自动接管：已开启</div>
                </div>
              </div>
              <div class="cookie-prompt-box">
                <div class="cookie-prompt-title">Solen 请求读取 video.example.org 的登录状态</div>
                <div class="cookie-prompt-detail">
                  仅传输普通浏览窗口中匹配目标地址的必要 Cookie，绝不读取私密窗口，可随时撤销。
                </div>
                <div class="cookie-prompt-actions">
                  <button class="btn btn-secondary btn-compact" type="button">拒绝</button>
                  <button class="btn btn-secondary btn-compact" type="button">仅本次</button>
                  <button class="btn btn-primary btn-compact" type="button">允许此网站</button>
                </div>
              </div>
              <div class="site-toggle-row">
                <label class="site-toggle-label">
                  <span class="site-toggle-text">
                    <span class="site-toggle-title">允许向 Solen 提供此网站的登录状态</span>
                    <span class="site-toggle-host">仅限普通窗口，不含私密浏览</span>
                  </span>
                  <input type="checkbox" class="switch-input" checked />
                  <span class="switch-track"></span>
                </label>
                <div class="cookie-sites-manage">
                  <div class="cookie-sites-header">
                    <button class="btn-link" type="button">已授权网站（2）</button>
                    <button class="btn-link danger" type="button">全部撤销</button>
                  </div>
                  <div class="cookie-sites-list">
                    <div class="cookie-site-item">
                      <span class="cookie-site-name">video.example.org</span>
                      <button class="btn-link danger" type="button">撤销</button>
                    </div>
                    <div class="cookie-site-item">
                      <span class="cookie-site-name">course.example.edu</span>
                      <button class="btn-link danger" type="button">撤销</button>
                    </div>
                  </div>
                </div>
              </div>
            </section>
          </div>
        </div>
        """
        return _wrap_showcase_html(width=width, height=height, popup_css=popup_css, body_markup=body)

    if scene == "onboarding":
        body = f"""
        <div class="stage">
          <div class="left-col">
            <div class="eyebrow">macOS · Windows · Linux</div>
            <h1 class="hero-title">四态连接诊断闭环引导<br/>桌面端未就绪时零打扰</h1>
            <p class="hero-sub">
              清晰区分未安装桌面端、桌面端未运行、Windows 便携版首次注册与版本过低四类状态。
              未连接期间浏览器原生下载不受任何影响。
            </p>
            <div class="feature-grid">
              <div class="feature-card">
                <strong>确认建单前不取消原生下载</strong>
                <span>仅在 Solen 桌面端明确确认接收任务后才接管，避免丢单或重复留档。</span>
              </div>
              <div class="feature-card">
                <strong>三端桌面 + 三大浏览器</strong>
                <span>支持 macOS、Windows（安装版与便携版）与 Linux，共用 Chrome / Edge / Firefox 扩展源码。</span>
              </div>
              <div class="feature-card">
                <strong>双向协议能力协商</strong>
                <span>兼容 Solen 0.7.1 及以上桌面端，新版扩展连接旧版宿主时自动优雅降级。</span>
              </div>
              <div class="feature-card">
                <strong>简繁英三语完整本地化</strong>
                <span>界面与权限说明完整支持简体中文、繁體中文与 English。</span>
              </div>
            </div>
          </div>
          <div class="popup-shell">
            <header class="topbar">
              <div class="brand">{logo_img}<span class="brand-name">Solen</span></div>
              <div class="top-actions">
                <button class="btn btn-text" type="button">刷新</button>
                <button class="btn btn-secondary" type="button">打开设置</button>
              </div>
            </header>
            <section class="panel status-card">
              <div class="status-row">
                <span class="dot warn"></span>
                <div class="status-text">
                  <div class="status-title">未安装 Solen 桌面端</div>
                  <div class="status-detail">
                    安装并打开 Solen 桌面端后将自动完成浏览器连接，未安装期间下载由浏览器处理。
                  </div>
                </div>
              </div>
              <div class="onboarding-guide">
                <div class="onboarding-actions">
                  <button class="btn btn-primary btn-compact" type="button">下载 Solen（macOS）</button>
                  <button class="btn btn-secondary btn-compact" type="button">前往官网下载页</button>
                  <button class="btn btn-secondary btn-compact" type="button">重新检测</button>
                </div>
                <button class="btn-link onboarding-switch" type="button">使用 Windows 便携版？查看首次注册步骤</button>
              </div>
            </section>
            <section class="panel status-card">
              <div class="status-row">
                <span class="dot warn"></span>
                <div class="status-text">
                  <div class="status-title">Solen 未运行（v0.7.6）</div>
                  <div class="status-detail">下载将由浏览器自行处理，打开 Solen 后自动恢复接管。</div>
                </div>
              </div>
              <div class="onboarding-guide">
                <div class="onboarding-actions">
                  <button class="btn btn-primary btn-compact" type="button">已启动，重新检测</button>
                </div>
              </div>
            </section>
            <footer class="footer-hint">按住 Alt / Option 点击下载可临时交给浏览器</footer>
          </div>
        </div>
        """
        return _wrap_showcase_html(width=width, height=height, popup_css=popup_css, body_markup=body)

    if scene == "promo":
        extra_css = """
        .promo-stage {
          width: 100%;
          height: 100%;
          padding: 36px 40px;
          display: flex;
          flex-direction: column;
          justify-content: space-between;
        }
        .promo-head {
          display: flex;
          align-items: center;
          gap: 14px;
        }
        .promo-head img {
          width: 48px;
          height: 48px;
          border-radius: 12px;
        }
        .promo-title {
          margin: 0;
          font-size: 28px;
          line-height: 1.2;
          font-weight: 700;
          color: #f8fafc;
        }
        .promo-sub {
          margin: 6px 0 0;
          font-size: 14.5px;
          color: var(--ink2);
          line-height: 1.5;
        }
        .promo-tags {
          display: flex;
          flex-wrap: wrap;
          gap: 8px;
        }
        .promo-tag {
          padding: 5px 11px;
          border-radius: 999px;
          border: 1px solid rgba(56, 189, 248, 0.32);
          background: rgba(56, 189, 248, 0.1);
          color: #7dd3fc;
          font-size: 12px;
          font-weight: 600;
        }
        .promo-footer {
          display: flex;
          align-items: center;
          justify-content: space-between;
          padding-top: 14px;
          border-top: 1px solid rgba(255, 255, 255, 0.09);
          font-size: 12.5px;
          color: var(--ink3);
        }
        """
        body = f"""
        <div class="promo-stage">
          <div>
            <div class="promo-head">
              <img src="{logo_uri}" alt="Solen" />
              <div>
                <h1 class="promo-title">Solen Browser Extension</h1>
                <p class="promo-sub">自动接管下载 · 非 DRM 网页音视频选片 · 本机直连零遥测</p>
              </div>
            </div>
          </div>
          <div class="promo-tags">
            <span class="promo-tag">HLS / DASH 清晰度直选</span>
            <span class="promo-tag">右键批量下载全部链接</span>
            <span class="promo-tag">无痕窗口零触碰</span>
            <span class="promo-tag">Native Messaging 本机通信</span>
          </div>
          <div class="promo-footer">
            <span>Chrome · Edge · Firefox · macOS / Windows / Linux</span>
            <span style="color:#38bdf8; font-weight:600;">solenapp.org</span>
          </div>
        </div>
        """
        return _wrap_showcase_html(
            width=width,
            height=height,
            popup_css=popup_css,
            body_markup=body,
            extra_css=extra_css,
        )

    msg = f"未知截图场景：{html.escape(scene)}"
    raise ValueError(msg)


def render_store_screenshots(
    out_dir: Path = SCREENSHOTS_DIR,
    *,
    src: Path = browser_ext.EXT_SRC,
    specs: tuple[ScreenshotSpec, ...] = EXPECTED_SCREENSHOTS,
) -> dict[str, str]:
    """使用 Playwright 无头 Chromium 离线渲染并校验全部商店标准尺寸 PNG 展示图。"""
    from playwright.sync_api import sync_playwright

    out_dir.mkdir(parents=True, exist_ok=True)
    rendered: dict[str, str] = {}

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            for spec in specs:
                context = browser.new_context(
                    viewport={"width": spec.width, "height": spec.height},
                    device_scale_factor=1,
                )
                try:
                    page = context.new_page()
                    markup = _build_scene_html(spec.scene, width=spec.width, height=spec.height, src=src)
                    page.set_content(markup, wait_until="load")
                    dest = out_dir / spec.filename
                    page.screenshot(path=str(dest), type="png", full_page=False)
                    w, h = read_png_dimensions(dest)
                    if (w, h) != (spec.width, spec.height):
                        msg = f"渲染输出尺寸异常（{spec.filename}）：期望 {spec.width}x{spec.height}，实际 {w}x{h}"
                        raise RuntimeError(msg)
                    rendered[spec.filename] = f"{w}x{h}"
                finally:
                    context.close()
        finally:
            browser.close()

    return rendered


def main(argv: list[str] | None = None) -> int:
    """命令行入口：`verify` 与 `render`。"""
    parser = argparse.ArgumentParser(description="三家扩展商店物料校验与 Playwright 截图生成工具")
    sub = parser.add_subparsers(dest="cmd", required=True)

    verify_p = sub.add_parser("verify", help="校验 store/ 三语物料、权限对齐、隐私政策与截图尺寸")
    verify_p.add_argument("--store-dir", type=Path, default=STORE_DIR, help="store/ 目录路径")

    render_p = sub.add_parser("render", help="使用 Playwright 重新渲染全部标准尺寸商店展示图")
    render_p.add_argument("--out", type=Path, default=SCREENSHOTS_DIR, help="PNG 输出目录")

    args = parser.parse_args(argv)
    if args.cmd == "verify":
        res = verify_store_assets(args.store_dir)
        sys.stdout.write(json.dumps(res, ensure_ascii=False) + "\n")
        return 0
    if args.cmd == "render":
        res = render_store_screenshots(args.out)
        sys.stdout.write(json.dumps(res, ensure_ascii=False) + "\n")
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
