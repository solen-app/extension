"""验证 Solen 浏览器扩展的清单一致性、三语对齐、双端确定性打包与 JS 接管/媒体/DRM 纯函数逻辑。"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import zipfile
from pathlib import Path

import pytest

import browser_ext


def test_verify_extension_matches_contract_and_locales() -> None:
    core_env = os.environ.get("SOLEN_CORE_DIR")
    core_dir = Path(core_env) if core_env else None
    info = browser_ext.verify_extension(solen_core=core_dir)
    assert info["version"] == "1.1.0"
    assert info["min_host_version"] == "0.7.1"
    assert info["chromium_id"] == "pmollacndcnpihhfnhlmakahlehhinhg"
    assert info["firefox_id"] == "browser-extension@solenapp.org"
    assert info["native_host"] == "org.solenapp.solen"


def test_package_release_outputs_versioned_zips_sha256sums_and_changelog(tmp_path: Path) -> None:
    rel_dir = tmp_path / "release"
    notes_file = tmp_path / "notes.md"
    ver = browser_ext.verify_extension()["version"]
    result = browser_ext.package_release(rel_dir, tag=f"v{ver}", notes_out=notes_file)

    assert result["version"] == ver
    assert result["tag"] == f"v{ver}"
    produced_files = sorted(p.name for p in rel_dir.iterdir())
    assert produced_files == [
        "SHA256SUMS",
        f"solen-extension-chromium-{ver}.zip",
        f"solen-extension-chromium-store-{ver}.zip",
        f"solen-extension-firefox-{ver}.zip",
        f"solen-extension-safari-{ver}.zip",
    ]

    sums_lines = (rel_dir / "SHA256SUMS").read_text(encoding="utf-8").splitlines()
    assert len(sums_lines) == 4
    for line in sums_lines:
        digest, filename = line.split("  ", 1)
        assert len(digest) == 64
        assert digest == browser_ext.sha256_hex(rel_dir / filename)

    with zipfile.ZipFile(rel_dir / f"solen-extension-chromium-store-{ver}.zip") as store_zf:
        store_manifest = json.loads(store_zf.read("manifest.json").decode("utf-8"))
    assert "key" not in store_manifest

    notes_text = notes_file.read_text(encoding="utf-8")
    assert "solenapp.org" in notes_text

    with pytest.raises(ValueError, match="不一致"):
        browser_ext.package_release(tmp_path / "bad_tag", tag="v0.7.5")

    bad_changelog = tmp_path / "empty_changelog.md"
    bad_changelog.write_text("# 更新日志\n\n## [0.7.5] - 2026-12-19\n\n- 旧记录\n", encoding="utf-8")
    with pytest.raises(ValueError, match="未找到版本章节"):
        browser_ext.package_release(tmp_path / "missing_notes", changelog_path=bad_changelog)


def test_build_extension_produces_deterministic_chromium_and_firefox_zips(tmp_path: Path) -> None:
    first = browser_ext.build_extension(tmp_path / "first")
    second = browser_ext.build_extension(tmp_path / "second")
    assert set(first.keys()) == {"chromium", "chromium-store", "firefox", "safari"}

    safari_only = browser_ext.build_extension(tmp_path / "safari_only", targets=("safari",))
    assert set(safari_only.keys()) == {"safari"}
    assert safari_only["safari"].read_bytes() == first["safari"].read_bytes()

    for target, zip_path in first.items():
        assert zip_path.is_file()
        assert zip_path.read_bytes() == second[target].read_bytes()
        with zipfile.ZipFile(zip_path) as zf:
            names = set(zf.namelist())
            assert "manifest.json" in names
            assert "manifest.chromium.json" not in names
            assert "manifest.firefox.json" not in names
            assert "manifest.safari.json" not in names
            assert "background.js" in names
            assert "content.js" in names
            assert "shared/batch.js" in names
            assert "shared/cookies.js" in names
            assert "shared/onboarding.js" in names
            assert "shared/overlay.js" in names
            assert "shared/i18n.js" in names
            assert "popup/popup.html" in names
            assert "_locales/zh_CN/messages.json" in names
            assert "_locales/zh_TW/messages.json" in names
            assert "_locales/en/messages.json" in names
            manifest = json.loads(zf.read("manifest.json").decode("utf-8"))
            assert manifest["manifest_version"] == browser_ext.MANIFEST_V3
            assert manifest["short_name"] == "Solen"
            assert manifest["homepage_url"] == "https://solenapp.org/"
            if target == "chromium":
                assert "key" in manifest
                assert manifest["background"]["service_worker"] == "background.js"
            elif target == "chromium-store":
                assert "key" not in manifest
                assert manifest["background"]["service_worker"] == "background.js"
            elif target == "firefox":
                assert manifest["browser_specific_settings"]["gecko"]["id"] == "browser-extension@solenapp.org"
                assert manifest["background"]["scripts"] == ["background.js"]
            else:
                assert manifest["background"]["scripts"] == ["background.js"]
                assert manifest["background"]["type"] == "module"
                assert manifest["background"]["persistent"] is False
                assert "nativeMessaging" in manifest["permissions"]
                assert "downloads" not in manifest["permissions"]
                assert "webRequest" not in manifest["permissions"]


def test_js_rules_and_media_drm_logic() -> None:
    node = shutil.which("node")
    if not node:
        return
    ext_src = browser_ext.EXT_SRC
    rules_url = (ext_src / "shared" / "rules.js").as_uri()
    media_url = (ext_src / "shared" / "media.js").as_uri()
    batch_url = (ext_src / "shared" / "batch.js").as_uri()
    cookies_url = (ext_src / "shared" / "cookies.js").as_uri()
    overlay_url = (ext_src / "shared" / "overlay.js").as_uri()
    script = f"""
import assert from "node:assert/strict";
import {{
  shouldAutoTakeover,
  isSiteExcluded,
  extractExtension,
  isPrivateCookieStore,
  resolveRedirectUrl,
  DownloadRequests,
}} from "{rules_url}";
import {{
  classifyMediaResource,
  collapseSubordinateMediaItems,
  inspectHlsManifest,
  inspectDashManifest,
  resolveSupportStatus,
  formatBytes,
  formatDuration,
}} from "{media_url}";
import {{
  MAX_BATCH_FRAME_BYTES,
  extractRegistrableSite,
  isHttpsDowngrade,
  isSameSiteForCookies,
  shouldAttachReferer,
  normalizeLinkUrl,
  collectDownloadableLinks,
  buildTargetHeaders,
  packBatchItemsWithHeaderTable,
  utf8JsonByteLength,
  filterSelectableMediaItems,
}} from "{batch_url}";
import {{
  shouldAttachVideoOverlay,
  computeVideoOverlayPosition,
  isDefaultSilentOverlayHost,
  resolveOverlaySitePolicy,
  isOverlayDisabledForHost,
  applyOverlaySiteToggle,
  buildOverlayQualityOptions,
  selectOverlayMediaForVideo,
}} from "{overlay_url}";
import {{
  negotiateHostCapabilities,
  parseCookieAuthTarget,
  isNormalDefaultCookieStore,
  selectNormalCookieStoreIds,
  cookiePathMatches,
  filterMinimalCookiesForUrl,
  buildStreamManifestAttachment,
  attachManifestWithinBudget,
}} from "{cookies_url}";

// 1. 自动接管规则：幂等 GET 接管、POST 放行、Option/Alt 放行、最小大小、扩展名、排除站点、未运行不接管
const baseRules = {{
  autoTakeover: true,
  minSizeBytes: 2_000_000,
  extensions: ["zip", "mp4", "iso"],
  excludedSites: ["docs.google.com"],
}};

assert.equal(
  shouldAutoTakeover({{
    url: "https://cdn.example.test/files/release.zip",
    referrer: "https://example.test/download",
    filename: "release.zip",
    fileSize: 5_000_000,
    method: "GET",
    appRunning: true,
    rules: baseRules,
  }}).takeover,
  true,
);

const download = {{
  url: "https://cdn.example.test/files/release.zip",
  fileSize: 5_000_000,
  method: "GET",
  appRunning: true,
}};
for (const rules of [null, {{ ...baseRules, minSizeBytes: -1 }}, {{ ...baseRules, extensions: null }}]) {{
  assert.equal(shouldAutoTakeover({{ ...download, rules }}).reason, "invalid-rules");
}}

// POST 下载必须放行给浏览器
assert.equal(
  shouldAutoTakeover({{
    url: "https://cdn.example.test/export/report.zip",
    fileSize: 5_000_000,
    method: "POST",
    appRunning: true,
    rules: baseRules,
  }}).reason,
  "non-get",
);

// 方法未知时（例如 SW 冷启动丢失记录）绝不静默默认 GET，必须放行给浏览器
assert.equal(
  shouldAutoTakeover({{
    url: "https://cdn.example.test/export/report.zip",
    fileSize: 5_000_000,
    method: "",
    appRunning: true,
    rules: baseRules,
  }}).reason,
  "unknown-method",
);
assert.equal(
  shouldAutoTakeover({{
    url: "https://cdn.example.test/export/report.zip",
    fileSize: 5_000_000,
    appRunning: true,
    rules: baseRules,
  }}).reason,
  "unknown-method",
);

// 两个标签请求同一地址，POST 的响应比 GET 晚到。DownloadItem 未携带请求方法。
const reqs = new DownloadRequests();
const report = "https://example.test/report.zip";
const post = {{ requestId: "1", method: "POST", url: report, tabId: 4, type: "main_frame" }};
const get = {{ requestId: "2", method: "GET", url: report, tabId: 5, type: "main_frame" }};
const item = {{ id: 11, url: report, finalUrl: report }};
reqs.observe(post);
reqs.observe(get);
reqs.observe({{ ...get, statusCode: 200 }});
assert.equal(reqs.match(item), null);
reqs.observe({{ ...post, statusCode: 200 }});
assert.equal(reqs.match(item), null);

// 另一标签页的 fetch 不能成为浏览器下载的 GET 凭据。
const fetched = new DownloadRequests();
const xhr = {{ ...get, type: "xmlhttprequest" }};
fetched.observe(xhr);
fetched.observe({{ ...xhr, statusCode: 200 }});
assert.equal(fetched.match(item), null);

// 同一请求 ID 的 POST → 303 → GET 不允许重放。只有 GET 的链路保留原始标签。
for (const first of [post, get]) {{
  const redirects = new DownloadRequests();
  const next = {{ ...first, method: "GET", url: "https://cdn.example.test/result.zip" }};
  redirects.observe(first);
  redirects.observe({{ ...first, statusCode: 303 }});
  redirects.observe(next);
  redirects.observe({{ ...next, statusCode: 200 }});
  const matched = redirects.match({{ ...item, finalUrl: next.url }});
  assert.equal(redirects.match({{ ...item, id: 12, finalUrl: next.url }}), null);
  if (first === post) assert.equal(matched, null);
  else assert.equal(matched.tabId, get.tabId);
}}

// 响应和跳转晚于放行窗口。反过来，跳转时才按下 Option 也不应影响已发起的下载。
for (const bypass of [true, false]) {{
  const slow = new DownloadRequests();
  const next = {{ ...get, url: "https://cdn.example.test/slow.zip" }};
  slow.observe({{ ...get, cookieStoreId: "firefox-container-1" }}, 0, () => ({{ altBypass: bypass }}));
  slow.observe({{ ...get, statusCode: 302 }}, 3000);
  const via = {{ ...get, url: "https://docs.google.com/redirect" }};
  slow.observe(via, 3001);
  slow.observe({{ ...via, statusCode: 302 }}, 3002);
  slow.observe(next, 3003, () => ({{ altBypass: !bypass }}));
  slow.observe({{ ...next, statusCode: 200 }}, 6000);
  const matched = slow.match({{ ...item, finalUrl: next.url }}, 6001);
  assert.equal(matched.origin.altBypass, bypass);
  assert.equal(matched.cookieStoreId, "firefox-container-1");
  assert.equal(matched.sawHttps, true);
  assert.equal(shouldAutoTakeover({{ ...download, rules: baseRules, hosts: matched.hosts }}).reason, "site-excluded");
}}

// 沙盒不透明源（"null" / "moz-nullprincipal:..."）在 DownloadRequests 中必须保留为 "null" 而非回退空串
const opaqueReqs = new DownloadRequests();
opaqueReqs.observe({{
  requestId: "op1",
  method: "GET",
  url: "http://victim.example.com/a.zip",
  tabId: 8,
  type: "main_frame",
  initiator: "null",
}});
opaqueReqs.observe({{
  requestId: "op1",
  method: "GET",
  url: "http://victim.example.com/a.zip",
  tabId: 8,
  type: "main_frame",
  statusCode: 200,
}});
const opaqueMatched = opaqueReqs.match({{
  id: 88,
  url: "http://victim.example.com/a.zip",
  finalUrl: "http://victim.example.com/a.zip",
}});
assert.equal(opaqueMatched.initiator, "null");

// 跨 requestId 重定向接力（Chromium 同源 <a download> 遇到跨源 3xx 切换为新 main_frame 请求）
assert.equal(
  resolveRedirectUrl("https://zed.dev/api/releases/Zed.dmg?", "/step2/Zed.dmg#frag"),
  "https://zed.dev/step2/Zed.dmg",
);
assert.equal(resolveRedirectUrl("https://zed.dev/api/a", "javascript:alert(1)"), "");

// 1) 同标签 GET other -> 307 跨源 -> 新 requestId main_frame 302 -> 200：完整继承首跳与全链路状态
{{
  const cross = new DownloadRequests();
  let identifyCount = 0;
  const u0 = "https://zed.dev/api/releases/stable/1.33.0/Zed-aarch64.dmg?";
  const u1 = "https://github.com/zed-industries/zed/releases/download/v1.33.0/Zed-aarch64.dmg";
  const u2 = "https://release-assets.githubusercontent.com/asset/Zed-aarch64.dmg";
  cross.observe(
    {{
      requestId: "55",
      method: "GET",
      url: u0,
      tabId: 9,
      type: "other",
      timeStamp: 1000,
      initiator: "https://zed.dev",
    }},
    1000,
    () => ({{ altBypass: false, id: ++identifyCount }}),
  );
  cross.observe(
    {{
      requestId: "55",
      method: "GET",
      url: u0,
      tabId: 9,
      type: "other",
      statusCode: 307,
      redirectUrl: u1 + "#ignored",
    }},
    1010,
  );
  cross.observe(
    {{
      requestId: "70",
      method: "GET",
      url: u1,
      tabId: 9,
      type: "main_frame",
      timeStamp: 1020,
    }},
    1020,
    () => ({{ altBypass: true, id: ++identifyCount }}),
  );
  cross.observe(
    {{
      requestId: "70",
      method: "GET",
      url: u1,
      tabId: 9,
      type: "main_frame",
      statusCode: 302,
      redirectUrl: u2,
    }},
    1030,
  );
  cross.observe(
    {{ requestId: "70", method: "GET", url: u2, tabId: 9, type: "main_frame", timeStamp: 1040 }},
    1040,
  );
  cross.observe(
    {{
      requestId: "70",
      method: "GET",
      url: u2,
      tabId: 9,
      type: "main_frame",
      statusCode: 200,
      sizeBytes: 96_082_832,
    }},
    1050,
  );
  const matched = cross.match(
    {{ id: 101, url: u0, finalUrl: u2, startTime: new Date(1060).toISOString() }},
    1060,
  );
  assert.ok(matched);
  assert.equal(matched.initial, u0);
  assert.equal(matched.url, u2);
  assert.equal(matched.started, 1000);
  assert.equal(matched.initiator, "https://zed.dev");
  assert.equal(matched.sawHttps, true);
  assert.equal(matched.origin.altBypass, false);
  assert.equal(identifyCount, 1);
  assert.deepEqual([...matched.hosts].sort(), [
    "github.com",
    "release-assets.githubusercontent.com",
    "zed.dev",
  ]);
  // 首跳域名命中 excludedSites 时绝不绕过
  assert.equal(
    shouldAutoTakeover({{
      url: u2,
      filename: "Zed-aarch64.dmg",
      fileSize: 96_082_832,
      method: "GET",
      hosts: matched.hosts,
      appRunning: true,
      rules: {{ ...baseRules, extensions: ["dmg"], excludedSites: ["zed.dev"] }},
    }}).reason,
    "site-excluded",
  );
}}

// 2) 跨 requestId 的 POST -> 303 -> GET 必须拒绝，绝不误接管非幂等导出
{{
  const crossPost = new DownloadRequests();
  const u0 = "https://app.example.test/export";
  const u1 = "https://cdn.example.test/export.zip";
  crossPost.observe({{ requestId: "p1", method: "POST", url: u0, tabId: 9, type: "other", timeStamp: 1000 }}, 1000);
  crossPost.observe(
    {{ requestId: "p1", method: "POST", url: u0, tabId: 9, type: "other", statusCode: 303, redirectUrl: u1 }},
    1010,
  );
  crossPost.observe({{ requestId: "p2", method: "GET", url: u1, tabId: 9, type: "main_frame", timeStamp: 1020 }}, 1020);
  crossPost.observe(
    {{ requestId: "p2", method: "GET", url: u1, tabId: 9, type: "main_frame", statusCode: 200 }},
    1030,
  );
  assert.equal(crossPost.match({{ id: 102, url: u0, finalUrl: u1 }}, 1040), null);
}}

// 3) 跨 requestId 沿用首跳 Option/Alt 放行与 HTTPS 降级标记
{{
  const crossSec = new DownloadRequests();
  const u0 = "https://secure.example.test/dl";
  const u1 = "http://plain.example.test/file.zip";
  crossSec.observe(
    {{ requestId: "s1", method: "GET", url: u0, tabId: 12, type: "other", timeStamp: 1000 }},
    1000,
    () => ({{ altBypass: true }}),
  );
  crossSec.observe(
    {{ requestId: "s1", method: "GET", url: u0, tabId: 12, type: "other", statusCode: 307, redirectUrl: u1 }},
    1010,
  );
  crossSec.observe({{ requestId: "s2", method: "GET", url: u1, tabId: 12, type: "main_frame", timeStamp: 1020 }}, 1020);
  crossSec.observe(
    {{ requestId: "s2", method: "GET", url: u1, tabId: 12, type: "main_frame", statusCode: 200 }},
    1030,
  );
  const matched = crossSec.match({{ id: 103, url: u0, finalUrl: u1 }}, 1040);
  assert.ok(matched);
  assert.equal(matched.origin.altBypass, true);
  assert.equal(matched.sawHttps, true);
}}

// 4) 跨标签页 / 跨 Cookie Store / 歧义多前驱绝不串接
{{
  const isolated = new DownloadRequests();
  const u0 = "https://a.example.test/dl";
  const u1 = "https://b.example.test/file.zip";
  isolated.observe(
    {{ requestId: "t1", method: "GET", url: u0, tabId: 1, type: "other", cookieStoreId: "firefox-container-1" }},
    1000,
  );
  isolated.observe(
    {{
      requestId: "t1",
      method: "GET",
      url: u0,
      tabId: 1,
      type: "other",
      cookieStoreId: "firefox-container-1",
      statusCode: 307,
      redirectUrl: u1,
    }},
    1010,
  );
  // 不同 tabId
  isolated.observe(
    {{
      requestId: "t2",
      method: "GET",
      url: u1,
      tabId: 2,
      type: "main_frame",
      cookieStoreId: "firefox-container-1",
    }},
    1020,
  );
  isolated.observe(
    {{
      requestId: "t2",
      method: "GET",
      url: u1,
      tabId: 2,
      type: "main_frame",
      cookieStoreId: "firefox-container-1",
      statusCode: 200,
    }},
    1030,
  );
  assert.equal(isolated.match({{ id: 104, url: u0, finalUrl: u1 }}, 1040), null);
  // 不同 cookieStoreId
  isolated.observe(
    {{
      requestId: "t3",
      method: "GET",
      url: u1,
      tabId: 1,
      type: "main_frame",
      cookieStoreId: "firefox-private",
    }},
    1050,
  );
  isolated.observe(
    {{
      requestId: "t3",
      method: "GET",
      url: u1,
      tabId: 1,
      type: "main_frame",
      cookieStoreId: "firefox-private",
      statusCode: 200,
    }},
    1060,
  );
  assert.equal(isolated.match({{ id: 105, url: u0, finalUrl: u1 }}, 1070), null);

  // 同标签两条未决 3xx 指向同一 Location 时存在歧义，新请求必须强制 fail-closed（含无 finalUrl 场景）且不消费 Alt
  const ambiguous = new DownloadRequests();
  let ambIdentify = 0;
  ambiguous.observe({{ requestId: "a1", method: "POST", url: u0, tabId: 3, type: "other" }}, 1000);
  ambiguous.observe(
    {{ requestId: "a1", method: "POST", url: u0, tabId: 3, type: "other", statusCode: 303, redirectUrl: u1 }},
    1010,
  );
  ambiguous.observe({{ requestId: "a2", method: "GET", url: u0, tabId: 3, type: "other" }}, 1015);
  ambiguous.observe(
    {{ requestId: "a2", method: "GET", url: u0, tabId: 3, type: "other", statusCode: 307, redirectUrl: u1 }},
    1020,
  );
  const ambHandoff = ambiguous.observe(
    {{ requestId: "a3", method: "GET", url: u1, tabId: 3, type: "main_frame" }},
    1030,
    () => ({{ altBypass: true, id: ++ambIdentify }}),
  );
  assert.equal(ambHandoff, null);
  assert.equal(ambIdentify, 0);
  ambiguous.observe({{ requestId: "a3", method: "GET", url: u1, tabId: 3, type: "main_frame", statusCode: 200 }}, 1040);
  assert.equal(ambiguous.match({{ id: 106, url: u0, finalUrl: u1 }}, 1050), null);
  assert.equal(ambiguous.match({{ id: 107, url: u1 }}, 1050), null);
  // 同批第二个 main_frame 随后到达（哪怕再 302 到独立签名地址）也必须同样命中歧义并 fail-closed
  const u2b = "https://cdn.example.test/signed-b.zip";
  const ambHandoff2 = ambiguous.observe(
    {{ requestId: "a4", method: "GET", url: u1, tabId: 3, type: "main_frame" }},
    1055,
    () => ({{ altBypass: true, id: ++ambIdentify }}),
  );
  assert.equal(ambHandoff2, null);
  assert.equal(ambIdentify, 0);
  ambiguous.observe(
    {{ requestId: "a4", method: "GET", url: u1, tabId: 3, type: "main_frame", statusCode: 302, redirectUrl: u2b }},
    1060,
  );
  ambiguous.observe({{ requestId: "a4", method: "GET", url: u2b, tabId: 3, type: "main_frame" }}, 1065);
  ambiguous.observe(
    {{ requestId: "a4", method: "GET", url: u2b, tabId: 3, type: "main_frame", statusCode: 200 }},
    1070,
  );
  assert.equal(ambiguous.match({{ id: 112, url: u2b }}, 1080), null);
  assert.equal(ambiguous.match({{ id: 113, url: u0, finalUrl: u2b }}, 1080), null);
}}

// 5) 原 requestId 被并发抢占后继续收到下一跳时，双向 fail-closed 绝不洗白 POST/排除站点/HTTPS 降级
{{
  const race = new DownloadRequests();
  const u0 = "https://excluded.example.test/export";
  const u1 = "http://mid.example.test/step2";
  const u2 = "http://cdn.example.test/file.zip";
  race.observe({{ requestId: "r1", method: "POST", url: u0, tabId: 7, type: "other", timeStamp: 1000 }}, 1000);
  race.observe(
    {{ requestId: "r1", method: "POST", url: u0, tabId: 7, type: "other", statusCode: 303, redirectUrl: u1 }},
    1010,
  );
  // 另一请求 r2 抢先衔接了 r1，随后 r1 自己仍继续发出下一跳
  const handoff = race.observe(
    {{ requestId: "r2", method: "GET", url: u1, tabId: 7, type: "main_frame", timeStamp: 1020 }},
    1020,
  );
  assert.equal(handoff, "r1");
  race.observe({{ requestId: "r1", method: "GET", url: u1, tabId: 7, type: "other", timeStamp: 1025 }}, 1025);
  race.observe(
    {{ requestId: "r1", method: "GET", url: u1, tabId: 7, type: "other", statusCode: 302, redirectUrl: u2 }},
    1030,
  );
  race.observe({{ requestId: "r1", method: "GET", url: u2, tabId: 7, type: "other", timeStamp: 1035 }}, 1035);
  race.observe({{ requestId: "r1", method: "GET", url: u2, tabId: 7, type: "other", statusCode: 200 }}, 1040);
  race.observe({{ requestId: "r2", method: "GET", url: u1, tabId: 7, type: "main_frame", statusCode: 200 }}, 1045);
  assert.equal(race.match({{ id: 108, url: u2 }}, 1050), null);
  assert.equal(race.match({{ id: 109, url: u0, finalUrl: u2 }}, 1050), null);
  assert.equal(race.match({{ id: 110, url: u1 }}, 1050), null);
}}

// 6) 收窄边界：sub_frame / 同源 / 超 3s TTL / 错误中止 / 切页失效 均绝不发生跨 requestId 劫持
{{
  const u0 = "https://trusted.example.test/r";
  const uSame = "https://trusted.example.test/file.zip";
  const uCross = "https://cdn.example.test/file.zip";

  // sub_frame 302 不得劫持后续 main_frame
  const sub = new DownloadRequests();
  let subId = 0;
  sub.observe(
    {{ requestId: "f1", method: "GET", url: u0, tabId: 5, type: "sub_frame" }},
    1000,
    () => ({{ altBypass: false }}),
  );
  sub.observe(
    {{ requestId: "f1", method: "GET", url: u0, tabId: 5, type: "sub_frame", statusCode: 302, redirectUrl: uCross }},
    1010,
  );
  assert.equal(
    sub.observe(
      {{ requestId: "f2", method: "GET", url: uCross, tabId: 5, type: "main_frame" }},
      1020,
      () => ({{ altBypass: true, id: ++subId }}),
    ),
    null,
  );
  assert.equal(subId, 1);
  sub.observe({{ requestId: "f2", method: "GET", url: uCross, tabId: 5, type: "main_frame", statusCode: 200 }}, 1030);
  assert.equal(sub.match({{ id: 111, url: uCross }}, 1040).origin.altBypass, true);

  // 同源 other 307 不得跨 requestId 劫持
  const sameOrigin = new DownloadRequests();
  sameOrigin.observe({{ requestId: "so1", method: "GET", url: u0, tabId: 5, type: "other" }}, 1000);
  sameOrigin.observe(
    {{ requestId: "so1", method: "GET", url: u0, tabId: 5, type: "other", statusCode: 307, redirectUrl: uSame }},
    1010,
  );
  assert.equal(
    sameOrigin.observe({{ requestId: "so2", method: "GET", url: uSame, tabId: 5, type: "main_frame" }}, 1020),
    null,
  );

  // 超过 3s TTL / clearRedirectTarget / invalidateTabRedirects 后不再接力
  for (const mode of ["ttl", "error", "navigate"]) {{
    const stale = new DownloadRequests();
    stale.observe({{ requestId: "st1", method: "GET", url: u0, tabId: 6, type: "other" }}, 1000);
    stale.observe(
      {{ requestId: "st1", method: "GET", url: u0, tabId: 6, type: "other", statusCode: 307, redirectUrl: uCross }},
      1010,
    );
    if (mode === "error") stale.clearRedirectTarget("st1");
    if (mode === "navigate") stale.invalidateTabRedirects(6);
    const tNext = mode === "ttl" ? 4500 : 1200;
    assert.equal(
      stale.observe({{ requestId: "st2", method: "GET", url: uCross, tabId: 6, type: "main_frame" }}, tNext),
      null,
    );
  }}
}}

// 7) 同一 URL 30 秒内连续多次点击稳定匹配，且单次请求不重复消费、并发 GET 不误杀在途交接、晚到 POST fail-closed
{{
  const repeat = new DownloadRequests();
  const dlUrl = "https://cdn.example.test/releases/App-1.0.dmg";

  // 第 1 次点击（Alt 放行）
  repeat.observe(
    {{ requestId: "rep1", method: "GET", url: dlUrl, tabId: 4, type: "main_frame", timeStamp: 1000 }},
    1000,
    () => ({{ altBypass: true }}),
  );
  repeat.observe(
    {{ requestId: "rep1", method: "GET", url: dlUrl, tabId: 4, type: "main_frame", statusCode: 200 }},
    1020,
  );
  const m1 = repeat.match({{ id: 201, url: dlUrl, finalUrl: dlUrl, startTime: new Date(1030).toISOString() }}, 1030);
  assert.ok(m1);
  assert.equal(m1.requestId, "rep1");
  assert.equal(m1.origin.altBypass, true);
  // 无新请求时绝不被第二个 DownloadItem 重复消费
  assert.equal(
    repeat.match({{ id: 202, url: dlUrl, finalUrl: dlUrl, startTime: new Date(1040).toISOString() }}, 1040),
    null,
  );

  // 2 秒后第 2 次正常点击同一链接：必须跳过已归属 id=201 的 rep1，命中崭新 rep2
  repeat.observe(
    {{ requestId: "rep2", method: "GET", url: dlUrl, tabId: 4, type: "main_frame", timeStamp: 3000 }},
    3000,
    () => ({{ altBypass: false }}),
  );
  repeat.observe(
    {{ requestId: "rep2", method: "GET", url: dlUrl, tabId: 4, type: "main_frame", statusCode: 200 }},
    3020,
  );
  // 快速连点：rep3（GET，较晚发起）在 item 203 异步核验期间进入缓存，不得杀死已匹配的 rep2
  const m2 = repeat.match({{ id: 203, url: dlUrl, finalUrl: dlUrl, startTime: new Date(3030).toISOString() }}, 3030);
  assert.ok(m2);
  assert.equal(m2.requestId, "rep2");
  assert.equal(m2.origin.altBypass, false);

  repeat.observe(
    {{ requestId: "rep3", method: "GET", url: dlUrl, tabId: 4, type: "main_frame", timeStamp: 3080 }},
    3080,
    () => ({{ altBypass: false }}),
  );
  repeat.observe(
    {{ requestId: "rep3", method: "GET", url: dlUrl, tabId: 4, type: "main_frame", statusCode: 200 }},
    3100,
  );
  assert.equal(
    repeat.candidate({{ id: 203, url: dlUrl, finalUrl: dlUrl, startTime: new Date(3030).toISOString() }}, 3110),
    m2,
  );
  const m3 = repeat.match({{ id: 204, url: dlUrl, finalUrl: dlUrl, startTime: new Date(3110).toISOString() }}, 3110);
  assert.ok(m3);
  assert.equal(m3.requestId, "rep3");

  // 晚到的同址 POST 依然触发 fail-closed
  repeat.observe(
    {{ requestId: "rep-post", method: "POST", url: dlUrl, tabId: 4, type: "main_frame", timeStamp: 3200 }},
    3200,
  );
  assert.equal(
    repeat.candidate({{ id: 204, url: dlUrl, finalUrl: dlUrl, startTime: new Date(3110).toISOString() }}, 3210),
    null,
  );
}}

// 8) 客户端重定向下载（OBS 欢迎页 POST->302->200 HTML + window.location.href / <meta refresh> / 隐藏 iframe）
{{
  const clientRedir = new DownloadRequests();
  const redirectEndpoint = "https://obsproject.com/zh-cn/welcome-redirect";
  const welcomeUrl = "https://obsproject.com/zh-cn/welcome";
  const cdnUrl = "https://cdn-fastly.obsproject.com/downloads/OBS-Studio-33.0.3-macos-apple.dmg";

  // 第 1 次点击 OBS：新标签页 tab 20 经 POST /welcome-redirect -> 302 -> GET /welcome (200 HTML)
  clientRedir.observe(
    {{ requestId: "obs-p1", method: "POST", url: redirectEndpoint, tabId: 20, type: "main_frame", timeStamp: 1000 }},
    1000,
  );
  clientRedir.observe(
    {{
      requestId: "obs-p1",
      method: "POST",
      url: redirectEndpoint,
      tabId: 20,
      type: "main_frame",
      statusCode: 302,
      redirectUrl: welcomeUrl,
    }},
    1050,
  );
  clientRedir.observe(
    {{ requestId: "obs-p1", method: "GET", url: welcomeUrl, tabId: 20, type: "main_frame", timeStamp: 1060 }},
    1060,
  );
  clientRedir.observe(
    {{ requestId: "obs-p1", method: "GET", url: welcomeUrl, tabId: 20, type: "main_frame", statusCode: 200 }},
    1100,
  );
  // 欢迎页内联脚本 window.location.href 发起独立 GET 下载
  clientRedir.observe(
    {{
      requestId: "obs-d1",
      method: "GET",
      url: cdnUrl,
      tabId: 20,
      type: "main_frame",
      timeStamp: 1200,
      initiator: "https://obsproject.com",
    }},
    1200,
    () => ({{ altBypass: false }}),
  );
  clientRedir.observe(
    {{
      requestId: "obs-d1",
      method: "GET",
      url: cdnUrl,
      tabId: 20,
      type: "main_frame",
      statusCode: 200,
      sizeBytes: 209_590_030,
    }},
    1300,
  );
  const obsM1 = clientRedir.match(
    {{ id: 301, url: welcomeUrl, finalUrl: cdnUrl, startTime: new Date(1310).toISOString() }},
    1310,
  );
  assert.ok(obsM1);
  assert.equal(obsM1.requestId, "obs-d1");
  assert.equal(obsM1.tabId, 20);

  // 第 2 次点击 OBS：新标签页 tab 21 再次完成完整欢迎页 + CDN 下载，必须跳过已归属 301 的 obs-d1
  clientRedir.observe(
    {{ requestId: "obs-p2", method: "GET", url: welcomeUrl, tabId: 21, type: "main_frame", timeStamp: 2000 }},
    2000,
  );
  clientRedir.observe(
    {{ requestId: "obs-p2", method: "GET", url: welcomeUrl, tabId: 21, type: "main_frame", statusCode: 200 }},
    2050,
  );
  clientRedir.observe(
    {{
      requestId: "obs-d2",
      method: "GET",
      url: cdnUrl,
      tabId: 21,
      type: "main_frame",
      timeStamp: 2100,
      initiator: "https://obsproject.com",
    }},
    2100,
  );
  clientRedir.observe(
    {{ requestId: "obs-d2", method: "GET", url: cdnUrl, tabId: 21, type: "main_frame", statusCode: 200 }},
    2200,
  );
  const obsM2 = clientRedir.match(
    {{ id: 302, url: welcomeUrl, finalUrl: cdnUrl, startTime: new Date(2210).toISOString() }},
    2210,
  );
  assert.ok(obsM2);
  assert.equal(obsM2.requestId, "obs-d2");
  assert.equal(obsM2.tabId, 21);

  // 隐藏 sub_frame <meta refresh> 且目标经过服务端 302 重定向到镜像站同样支持
  const framePage = "https://mirror.example.test/start-download";
  const hopUrl = "https://dl.example.test/go";
  const mirrorUrl = "https://cdn2.example.test/archive.zip";
  clientRedir.observe(
    {{ requestId: "sf-p", method: "GET", url: framePage, tabId: 25, type: "sub_frame", timeStamp: 3000 }},
    3000,
  );
  clientRedir.observe(
    {{ requestId: "sf-p", method: "GET", url: framePage, tabId: 25, type: "sub_frame", statusCode: 200 }},
    3020,
  );
  clientRedir.observe(
    {{ requestId: "sf-d", method: "GET", url: hopUrl, tabId: 25, type: "sub_frame", timeStamp: 3050 }},
    3050,
  );
  clientRedir.observe(
    {{
      requestId: "sf-d",
      method: "GET",
      url: hopUrl,
      tabId: 25,
      type: "sub_frame",
      statusCode: 302,
      redirectUrl: mirrorUrl,
    }},
    3060,
  );
  clientRedir.observe(
    {{ requestId: "sf-d", method: "GET", url: mirrorUrl, tabId: 25, type: "sub_frame", timeStamp: 3070 }},
    3070,
  );
  clientRedir.observe(
    {{ requestId: "sf-d", method: "GET", url: mirrorUrl, tabId: 25, type: "sub_frame", statusCode: 200 }},
    3090,
  );
  const sfMatched = clientRedir.match(
    {{ id: 303, url: framePage, finalUrl: mirrorUrl, startTime: new Date(3100).toISOString() }},
    3100,
  );
  assert.ok(sfMatched);
  assert.equal(sfMatched.requestId, "sf-d");

  // 页面加载超过 30 秒 TTL 后触发客户端跳转：借助 resolveTabPageUrl + 同源 initiator 衔接；跨源或不同页拒绝
  const aged = new DownloadRequests();
  aged.observe(
    {{
      requestId: "aged-dl",
      method: "GET",
      url: cdnUrl,
      tabId: 30,
      type: "main_frame",
      timeStamp: 50_000,
      initiator: "https://obsproject.com",
    }},
    50_000,
  );
  aged.observe(
    {{ requestId: "aged-dl", method: "GET", url: cdnUrl, tabId: 30, type: "main_frame", statusCode: 200 }},
    50_100,
  );
  assert.equal(
    aged.match(
      {{ id: 304, url: welcomeUrl, finalUrl: cdnUrl, startTime: new Date(50_110).toISOString() }},
      50_110,
      () => "https://other.example.test/page",
    ),
    null,
  );
  const agedMatched = aged.match(
    {{ id: 305, url: welcomeUrl, finalUrl: cdnUrl, startTime: new Date(50_110).toISOString() }},
    50_110,
    (tid) => (tid === 30 ? welcomeUrl + "#thanks" : ""),
  );
  assert.ok(agedMatched);
  assert.equal(agedMatched.requestId, "aged-dl");

  // 跨 Cookie Store 的欢迎页与下载请求绝不衔接
  const crossStore = new DownloadRequests();
  crossStore.observe(
    {{
      requestId: "cs-p",
      method: "GET",
      url: welcomeUrl,
      tabId: 31,
      type: "main_frame",
      cookieStoreId: "firefox-default",
      timeStamp: 1000,
    }},
    1000,
  );
  crossStore.observe(
    {{
      requestId: "cs-p",
      method: "GET",
      url: welcomeUrl,
      tabId: 31,
      type: "main_frame",
      cookieStoreId: "firefox-default",
      statusCode: 200,
    }},
    1020,
  );
  crossStore.observe(
    {{
      requestId: "cs-d",
      method: "GET",
      url: cdnUrl,
      tabId: 31,
      type: "main_frame",
      cookieStoreId: "firefox-private",
      timeStamp: 1050,
    }},
    1050,
  );
  crossStore.observe(
    {{
      requestId: "cs-d",
      method: "GET",
      url: cdnUrl,
      tabId: 31,
      type: "main_frame",
      cookieStoreId: "firefox-private",
      statusCode: 200,
    }},
    1080,
  );
  assert.equal(
    crossStore.match({{ id: 306, url: welcomeUrl, finalUrl: cdnUrl, startTime: new Date(1090).toISOString() }}, 1090),
    null,
  );

  // 带 #fragment 的同址服务端 3xx 绝不能绕过服务端重定向守卫落入客户端重定向
  const hashGuard = new DownloadRequests();
  const basePage = "https://site.example.test/page";
  const cdnHash = "https://cdn.example.test/file.dmg";
  hashGuard.observe(
    {{ requestId: "hg-p", method: "GET", url: basePage, tabId: 40, type: "main_frame", timeStamp: 100 }},
    100,
  );
  hashGuard.observe(
    {{ requestId: "hg-p", method: "GET", url: basePage, tabId: 40, type: "main_frame", statusCode: 200 }},
    110,
  );
  hashGuard.observe(
    {{ requestId: "hg-r1", method: "POST", url: basePage, tabId: 40, type: "other", timeStamp: 200 }},
    200,
  );
  hashGuard.observe(
    {{
      requestId: "hg-r1",
      method: "POST",
      url: basePage,
      tabId: 40,
      type: "other",
      statusCode: 303,
      redirectUrl: cdnHash,
    }},
    210,
  );
  hashGuard.observe(
    {{ requestId: "hg-r2", method: "GET", url: cdnHash, tabId: 40, type: "main_frame", timeStamp: 220 }},
    220,
  );
  hashGuard.observe(
    {{ requestId: "hg-r2", method: "GET", url: cdnHash, tabId: 40, type: "main_frame", statusCode: 200 }},
    240,
  );
  assert.equal(
    hashGuard.match(
      {{ id: 307, url: basePage + "#dl", finalUrl: cdnHash, startTime: new Date(250).toISOString() }},
      250,
    ),
    null,
  );

  // 同路径 PRG 自重定向欢迎页（POST /welcome -> 302 /welcome -> 200 HTML）不被误杀，
  // 且保留前驱 origin 与 hosts，快速连点的新在途 GET 不误杀首单二次复核
  const selfPrg = new DownloadRequests();
  const prgUrl = "https://excluded.example.test/welcome";
  const partnerCdn = "https://cdn.partner.test/app.dmg";
  selfPrg.observe(
    {{ requestId: "prg-p1", method: "POST", url: prgUrl, tabId: 41, type: "main_frame", timeStamp: 1000 }},
    1000,
    () => ({{ altBypass: true }}),
  );
  selfPrg.observe(
    {{
      requestId: "prg-p1",
      method: "POST",
      url: prgUrl,
      tabId: 41,
      type: "main_frame",
      statusCode: 302,
      redirectUrl: prgUrl,
    }},
    1020,
  );
  selfPrg.observe(
    {{ requestId: "prg-p1", method: "GET", url: prgUrl, tabId: 41, type: "main_frame", timeStamp: 1030 }},
    1030,
  );
  selfPrg.observe(
    {{ requestId: "prg-p1", method: "GET", url: prgUrl, tabId: 41, type: "main_frame", statusCode: 200 }},
    1050,
  );
  selfPrg.observe(
    {{ requestId: "prg-d1", method: "GET", url: partnerCdn, tabId: 41, type: "main_frame", timeStamp: 1100 }},
    1100,
    () => ({{ altBypass: false }}),
  );
  selfPrg.observe(
    {{ requestId: "prg-d1", method: "GET", url: partnerCdn, tabId: 41, type: "main_frame", statusCode: 200 }},
    1120,
  );
  const prgMatch = selfPrg.match(
    {{ id: 308, url: prgUrl, finalUrl: partnerCdn, startTime: new Date(1130).toISOString() }},
    1130,
  );
  assert.ok(prgMatch);
  assert.equal(prgMatch.requestId, "prg-d1");
  assert.equal(prgMatch.clientRedirectFrom.origin.altBypass, true);
  assert.equal(prgMatch.clientRedirectFrom.hosts.has("excluded.example.test"), true);
  // 快速第 2 次点击打开的新在途 GET 页面请求不得破坏首单重验
  selfPrg.observe(
    {{ requestId: "prg-p2", method: "GET", url: prgUrl, tabId: 42, type: "main_frame", timeStamp: 1200 }},
    1200,
  );
  assert.equal(
    selfPrg.candidate(
      {{ id: 308, url: prgUrl, finalUrl: partnerCdn, startTime: new Date(1130).toISOString() }},
      1210,
    ),
    prgMatch,
  );
}}

// 私密 Cookie Store 判定：严禁把普通 Store 或 Firefox Multi-Account Containers 当作私密 Store
assert.equal(isPrivateCookieStore("firefox-private"), true);
assert.equal(isPrivateCookieStore("1"), true);
assert.equal(isPrivateCookieStore("0"), false);
assert.equal(isPrivateCookieStore("firefox-default"), false);
assert.equal(isPrivateCookieStore("firefox-container-1"), false);
assert.equal(isPrivateCookieStore(""), false);

// 主程序未运行时严禁接管
assert.equal(
  shouldAutoTakeover({{
    url: "https://cdn.example.test/files/release.zip",
    fileSize: 5_000_000,
    method: "GET",
    appRunning: false,
    rules: baseRules,
  }}).reason,
  "app-not-running",
);

// 按住 Option/Alt 临时放行
assert.equal(
  shouldAutoTakeover({{
    url: "https://cdn.example.test/files/release.zip",
    fileSize: 5_000_000,
    method: "GET",
    altBypass: true,
    appRunning: true,
    rules: baseRules,
  }}).reason,
  "modifier-bypass",
);

// 低于最小大小放行
assert.equal(
  shouldAutoTakeover({{
    url: "https://cdn.example.test/files/small.zip",
    fileSize: 500_000,
    method: "GET",
    appRunning: true,
    rules: baseRules,
  }}).reason,
  "below-min-size",
);

// 排除站点（含子域名）放行
assert.equal(isSiteExcluded("sub.docs.google.com", ["docs.google.com"]), true);
assert.equal(
  shouldAutoTakeover({{
    url: "https://cdn.example.test/files/doc.zip",
    referrer: "https://docs.google.com/document/1",
    fileSize: 5_000_000,
    method: "GET",
    appRunning: true,
    rules: baseRules,
  }}).reason,
  "site-excluded",
);

// 扩展名过滤
assert.equal(extractExtension("", "https://cdn.example.test/a/b.ISO?token=1"), "iso");
assert.equal(
  shouldAutoTakeover({{
    url: "https://cdn.example.test/files/readme.txt",
    fileSize: 5_000_000,
    method: "GET",
    appRunning: true,
    rules: baseRules,
  }}).reason,
  "extension-filtered",
);

// 2. 媒体识别：区分「识别到媒体」与「能够下载」，以及 DRM 禁止下载
const hls = classifyMediaResource("https://cdn.example.test/video/master.m3u8");
assert.deepEqual(hls, {{ format: "HLS", downloadable: true }});
assert.equal(resolveSupportStatus(hls), "supported");

const dash = classifyMediaResource("https://cdn.example.test/video/stream.mpd");
assert.deepEqual(dash, {{ format: "DASH", downloadable: true }});
assert.equal(resolveSupportStatus(dash), "supported");

const flv = classifyMediaResource("https://live.example.test/room/stream.flv", "video/x-flv");
assert.deepEqual(flv, {{ format: "FLV", downloadable: false }});
assert.equal(resolveSupportStatus(flv), "detected-only");

// 忽略零散分片
assert.equal(classifyMediaResource("https://cdn.example.test/seg001.m4s"), null);
assert.equal(classifyMediaResource("https://cdn.example.test/seg001.ts"), null);

// HLS DRM 检测（SAMPLE-AES）与画质/时长解析
const hlsDrm = inspectHlsManifest(`
#EXTM3U
#EXT-X-KEY:METHOD=SAMPLE-AES,URI="skd://fairplay"
#EXT-X-STREAM-INF:BANDWIDTH=4000000,RESOLUTION=1920x1080
v1080.m3u8
`);
assert.equal(hlsDrm.drm, true);
assert.equal(hlsDrm.quality, "1080p");
assert.equal(resolveSupportStatus({{ downloadable: true, drm: hlsDrm.drm }}), "drm");

// DASH MPD ContentProtection DRM 检测与时长解析
const mpdDrm = inspectDashManifest(`
<MPD mediaPresentationDuration="PT1H2M3S">
  <Period>
    <AdaptationSet>
      <ContentProtection schemeIdUri="urn:uuid:edef8ba9-79d6-4ace-a3c8-27dcd51d21ed"/>
      <Representation width="1280" height="720"/>
    </AdaptationSet>
  </Period>
</MPD>
`);
assert.equal(mpdDrm.drm, true);
assert.equal(mpdDrm.drmSystem, "Widevine");
assert.equal(mpdDrm.quality, "720p");
assert.equal(mpdDrm.durationSec, 3723);

assert.equal(formatBytes(2_500_000), "2.5 MB");
assert.equal(formatDuration(3723), "1:02:03");
assert.equal(hlsDrm.width, 1920);
assert.equal(hlsDrm.height, 1080);
assert.equal(mpdDrm.width, 1280);
assert.equal(mpdDrm.height, 720);

// 3. 批量采链过滤、去重与跨站外链 Cookie 严格隔离
assert.equal(extractRegistrableSite("dl.sub.example.co.uk"), "example.co.uk");
assert.equal(extractRegistrableSite("127.0.0.1"), "127.0.0.1");

// 同站点允许 Cookie，跨站第三方域名与 HTTPS->HTTP 降级一律严禁携带 Cookie
assert.equal(isSameSiteForCookies("https://app.example.com/list", "https://cdn.example.com/file.zip"), true);
assert.equal(isSameSiteForCookies("https://app.example.com/list", "https://files.thirdparty.org/file.zip"), false);
assert.equal(isSameSiteForCookies("https://a.co.uk/list", "https://b.co.uk/file.zip"), false);
assert.equal(isSameSiteForCookies("https://alice.github.io/list", "https://bob.github.io/file.zip"), false);
assert.equal(isSameSiteForCookies("https://app.pages.dev/list", "https://other.pages.dev/file.zip"), false);
assert.equal(isSameSiteForCookies("https://app.example.com/list", "http://cdn.example.com/file.zip"), false);
assert.equal(isHttpsDowngrade("https://app.example.com/watch", "http://app.example.com/v.mp4"), true);
assert.equal(shouldAttachReferer("https://app.example.com/list", "http://other.example.net/file.zip"), false);
assert.equal(shouldAttachReferer("https://app.example.com/list", "https://other.example.net/file.zip"), true);

// 即使 strictSameSiteCookies 为 false，HTTPS -> HTTP 降级也严禁发送 Cookie
const downgradeMediaHeaders = buildTargetHeaders({{
  targetUrl: "http://media.example.com/v.mp4",
  pageUrl: "https://media.example.com/watch",
  userAgent: "TestUA/1.0",
  cookieHeader: "sid=secret",
  strictSameSiteCookies: false,
}});
assert.equal(downgradeMediaHeaders.some(([k]) => k.toLowerCase() === "cookie"), false);

// headerTable 压缩：2000 条共享 2KB Cookie 的同站链接帧体积必须远小于 960 KiB 上限
const bigCookie = "sid=" + "x".repeat(2048);
const bigBatch = Array.from({{ length: 2000 }}, (_, i) => ({{
  url: `https://cdn.example.com/files/part-${{i}}.zip`,
  filename: `part-${{i}}.zip`,
  headers: [["Referer", "https://www.example.com/list"], ["Cookie", bigCookie]],
}}));
const packed = packBatchItemsWithHeaderTable(bigBatch);
assert.equal(packed.headerTable.length, 1);
assert.equal(packed.items[0].headerGroup, 0);
assert.equal(packed.items[0].headers, undefined);
assert.ok(utf8JsonByteLength(packed) < MAX_BATCH_FRAME_BYTES);

const sameSiteHeaders = buildTargetHeaders({{
  targetUrl: "https://cdn.example.com/a.zip",
  pageUrl: "https://www.example.com/downloads",
  userAgent: "TestUA/1.0",
  cookieHeader: "sid=main-site-secret",
  strictSameSiteCookies: true,
}});
assert.equal(sameSiteHeaders.some(([k, v]) => k === "Cookie" && v === "sid=main-site-secret"), true);

const crossSiteHeaders = buildTargetHeaders({{
  targetUrl: "https://cdn.thirdparty.org/a.zip",
  pageUrl: "https://www.example.com/downloads",
  userAgent: "TestUA/1.0",
  cookieHeader: "sid=main-site-secret",
  strictSameSiteCookies: true,
}});
assert.equal(crossSiteHeaders.some(([k]) => k.toLowerCase() === "cookie"), false);
assert.equal(crossSiteHeaders.some(([k]) => k === "Referer"), true);

// magnet: 链接剥离全部 HTTP 头
const magnetHeaders = buildTargetHeaders({{
  targetUrl: "magnet:?xt=urn:btih:0123456789abcdef0123456789abcdef01234567",
  pageUrl: "https://www.example.com/downloads",
  userAgent: "TestUA/1.0",
  cookieHeader: "sid=main-site-secret",
  strictSameSiteCookies: true,
}});
assert.deepEqual(magnetHeaders, []);

// 链接提取：过滤 javascript:/mailto:/tel:/blob:/data:/页内 # 锚点，保序去重并补全文件名提示
assert.equal(normalizeLinkUrl("javascript:void(0)", "https://example.com/page"), null);
assert.equal(normalizeLinkUrl("mailto:test@example.com", "https://example.com/page"), null);
assert.equal(normalizeLinkUrl("tel:+123456", "https://example.com/page"), null);
assert.equal(normalizeLinkUrl("blob:https://example.com/abc", "https://example.com/page"), null);
assert.equal(normalizeLinkUrl("data:text/plain;base64,QQ==", "https://example.com/page"), null);
assert.equal(normalizeLinkUrl("#section-1", "https://example.com/page"), null);
assert.equal(normalizeLinkUrl("/page#section-2", "https://example.com/page"), null);

const validMagnet = "magnet:?xt=urn:btih:0123456789abcdef0123456789abcdef01234567&dn=Sample";
const collectedLinks = collectDownloadableLinks(
  [
    {{ href: "javascript:alert(1)", text: "bad" }},
    {{ href: "/files/part1.zip#top", text: "Part One" }},
    {{ href: "https://example.com/files/part1.zip#bottom", text: "dup", download: "part1-custom.zip" }},
    {{ href: "mailto:a@b.c", text: "mail" }},
    {{ href: "https://mirror.other.org/files/part2.tar.gz", text: "Part Two" }},
    {{ href: validMagnet, text: "Magnet Link" }},
    {{ href: "/downloads#anchor", text: "same page" }},
  ],
  "https://example.com/downloads",
);
assert.equal(collectedLinks.length, 3);
assert.equal(collectedLinks[0].url, "https://example.com/files/part1.zip");
assert.equal(collectedLinks[0].filename, "Part One");
assert.equal(collectedLinks[1].url, "https://mirror.other.org/files/part2.tar.gz");
assert.equal(collectedLinks[2].url, validMagnet);

// 4. 弹窗媒体多选过滤：DRM 与仅识别条目严禁选中与提交
const mixedMedia = [
  {{ url: "https://cdn.example.test/v1.m3u8", status: "supported", downloadable: true, drm: false }},
  {{ url: "https://cdn.example.test/drm.mpd", status: "drm", downloadable: true, drm: true }},
  {{ url: "https://cdn.example.test/live.flv", status: "detected-only", downloadable: false, drm: false }},
  {{ url: "https://cdn.example.test/v2.mp4", status: "supported", downloadable: true, drm: false }},
];
const filtered = filterSelectableMediaItems(mixedMedia, mixedMedia.map((m) => m.url));
assert.deepEqual(filtered.map((m) => m.url), [
  "https://cdn.example.test/v1.m3u8",
  "https://cdn.example.test/v2.mp4",
]);

// 5. Shadow DOM 视频悬浮条过滤与无痕站点开关零持久化
assert.equal(
  shouldAttachVideoOverlay({{ width: 640, height: 360, visible: true, opacity: 1, inFullscreen: false }}),
  true,
);
assert.equal(
  shouldAttachVideoOverlay({{ width: 64, height: 64, visible: true, opacity: 1, inFullscreen: false }}),
  false,
);
assert.equal(
  shouldAttachVideoOverlay({{ width: 640, height: 360, visible: false, opacity: 1, inFullscreen: false }}),
  false,
);
assert.equal(
  shouldAttachVideoOverlay({{ width: 640, height: 360, visible: true, opacity: 0, inFullscreen: false }}),
  false,
);
assert.equal(
  shouldAttachVideoOverlay({{ width: 640, height: 360, visible: true, opacity: 1, inFullscreen: true }}),
  false,
);
assert.equal(
  shouldAttachVideoOverlay({{
    width: 640,
    height: 360,
    visible: true,
    opacity: 1,
    inFullscreen: false,
    inPictureInPicture: true,
  }}),
  false,
);

// 在线会议、协同文档、云桌面、网页邮箱与在线剪辑域名默认静默，且支持弹窗手动开启
for (const silentHost of [
  "meet.google.com",
  "us06web.zoom.us",
  "teams.microsoft.com",
  "docs.google.com",
  "app.notion.so",
  "www.figma.com",
  "github.dev",
  "mail.google.com",
  "app.clipchamp.com",
  "www.capcut.com",
]) {{
  assert.equal(isDefaultSilentOverlayHost(silentHost), true);
  assert.equal(isOverlayDisabledForHost(silentHost, [], {{}}, []), true);
}}
assert.equal(isDefaultSilentOverlayHost("www.youtube.com"), false);
assert.equal(isOverlayDisabledForHost("www.youtube.com", [], {{}}, []), false);

// 普通窗口在默认静默站点手动开启 -> 写入 persistedEnabledHosts，再次关闭 -> 恢复默认静默空集
const enableSilent = applyOverlaySiteToggle({{
  host: "meet.google.com",
  enabled: true,
  incognito: false,
  persistedDisabledHosts: [],
  persistedEnabledHosts: [],
  sessionOverrides: {{}},
}});
assert.equal(enableSilent.shouldPersist, true);
assert.deepEqual(enableSilent.persistedEnabledHosts, ["meet.google.com"]);
assert.deepEqual(enableSilent.persistedDisabledHosts, []);
assert.equal(
  resolveOverlaySitePolicy("meet.google.com", enableSilent).enabled,
  true,
);

const reDisableSilent = applyOverlaySiteToggle({{
  host: "meet.google.com",
  enabled: false,
  incognito: false,
  persistedDisabledHosts: enableSilent.persistedDisabledHosts,
  persistedEnabledHosts: enableSilent.persistedEnabledHosts,
  sessionOverrides: {{}},
}});
assert.deepEqual(reDisableSilent.persistedEnabledHosts, []);
assert.equal(resolveOverlaySitePolicy("meet.google.com", reDisableSilent).enabled, false);

// 无痕窗口在默认静默站点手动开启：绝不写入任何持久化列表
const incogEnableSilent = applyOverlaySiteToggle({{
  host: "docs.google.com",
  enabled: true,
  incognito: true,
  persistedDisabledHosts: [],
  persistedEnabledHosts: [],
  sessionOverrides: {{}},
}});
assert.equal(incogEnableSilent.shouldPersist, false);
assert.deepEqual(incogEnableSilent.persistedEnabledHosts, []);
assert.equal(resolveOverlaySitePolicy("docs.google.com", incogEnableSilent).enabled, true);

// HLS / DASH 多档清晰度变体解析与直选选项生成（区分合流直下子流 vs 分离音轨保留主清单）
const muxedHls = inspectHlsManifest(
  `#EXTM3U
#EXT-X-STREAM-INF:BANDWIDTH=1500000,RESOLUTION=1280x720
720p/prog.m3u8
#EXT-X-STREAM-INF:BANDWIDTH=4200000,RESOLUTION=1920x1080
1080p/prog.m3u8`,
  "https://vod.example.com/course/master.m3u8",
);
assert.equal(muxedHls.hasDetachedAudio, false);
assert.deepEqual(
  muxedHls.variants.map((v) => [v.quality, v.url]),
  [
    ["1080p", "https://vod.example.com/course/1080p/prog.m3u8"],
    ["720p", "https://vod.example.com/course/720p/prog.m3u8"],
  ],
);

const detachedAudioHls = inspectHlsManifest(
  `#EXTM3U
#EXT-X-MEDIA:GROUP-ID="aud",NAME="English",URI="audio/en.m3u8",TYPE=AUDIO
#EXT-X-STREAM-INF:BANDWIDTH=4200000,RESOLUTION=1920x1080,AUDIO="aud"
1080p/video.m3u8
#EXT-X-STREAM-INF:BANDWIDTH=1500000,RESOLUTION=1280x720,AUDIO="aud"
720p/video.m3u8`,
  "https://vod.example.com/movie/master.m3u8",
);
assert.equal(detachedAudioHls.hasDetachedAudio, true);
assert.equal(detachedAudioHls.variants[0].url, null);
// 播放器随后拉取的无声纯视频子流与纯音频子流均被主清单 childUrls 折叠去重
const collapsedItems = collapseSubordinateMediaItems([
  {{
    url: "https://vod.example.com/movie/master.m3u8",
    frameId: 0,
    format: "HLS",
    filename: "master.m3u8",
    status: "supported",
    downloadable: true,
    drm: false,
    variants: detachedAudioHls.variants,
    childUrls: detachedAudioHls.childUrls,
  }},
  {{
    url: "https://vod.example.com/movie/1080p/video.m3u8",
    frameId: 0,
    format: "HLS",
    filename: "video.m3u8",
    status: "supported",
    downloadable: true,
    drm: false,
  }},
  {{
    url: "https://vod.example.com/movie/audio/en.m3u8",
    frameId: 0,
    format: "HLS",
    filename: "en.m3u8",
    status: "supported",
    downloadable: true,
    drm: false,
  }},
]);
assert.equal(collapsedItems.length, 1);
assert.equal(collapsedItems[0].url, "https://vod.example.com/movie/master.m3u8");

// 旧宿主不支持 preferred_quality 时，分离音轨 HLS 不展开虚假直选，折叠为单条主清单
const legacyDetachedOpts = buildOverlayQualityOptions(collapsedItems, {{
  allowMasterQualityHint: false,
}});
assert.equal(legacyDetachedOpts.length, 1);
assert.equal(legacyDetachedOpts[0].url, "https://vod.example.com/movie/master.m3u8");

// 新宿主支持 preferred_quality 时，正常展开多档画质选项并提交主清单 + preferredQuality
const detachedOpts = buildOverlayQualityOptions(collapsedItems, {{
  allowMasterQualityHint: true,
}});
assert.equal(detachedOpts.length, 2);
assert.equal(detachedOpts[0].url, "https://vod.example.com/movie/master.m3u8");
assert.equal(detachedOpts[0].preferredQuality, "1080p");
assert.equal(detachedOpts[1].preferredQuality, "720p");
// 视频滚出顶部只剩底部控制栏露出或刚进入底部时，严禁遮挡原生控制栏或漂移出视频外
assert.equal(
  computeVideoOverlayPosition(
    {{ top: -345, bottom: 55, left: 100, right: 740, width: 640, height: 400 }},
    {{ width: 1280, height: 800 }},
  ),
  null,
);
assert.equal(
  computeVideoOverlayPosition(
    {{ top: 780, bottom: 1180, left: 100, right: 740, width: 640, height: 400 }},
    {{ width: 1280, height: 800 }},
  ),
  null,
);
const validPos = computeVideoOverlayPosition(
  {{ top: 80, bottom: 480, left: 100, right: 740, width: 640, height: 400 }},
  {{ width: 1280, height: 800 }},
);
assert.deepEqual(validPos, {{ top: 90, right: 550 }});

// 无痕窗口关闭站点：绝不修改 persistedDisabledHosts 且 shouldPersist 必须为 false
const incognitoOff = applyOverlaySiteToggle({{
  host: "Secret.Private.Test",
  enabled: false,
  incognito: true,
  persistedDisabledHosts: ["normal.example.com"],
  sessionOverrides: {{}},
}});
assert.equal(incognitoOff.shouldPersist, false);
assert.deepEqual(incognitoOff.persistedDisabledHosts, ["normal.example.com"]);
assert.equal(
  isOverlayDisabledForHost(
    "secret.private.test",
    incognitoOff.persistedDisabledHosts,
    incognitoOff.sessionOverrides,
  ),
  true,
);
// 普通窗口下不应受无痕 sessionOverrides 影响
assert.equal(
  isOverlayDisabledForHost("secret.private.test", incognitoOff.persistedDisabledHosts, {{}}),
  false,
);

// 普通窗口切换同一域名绝不清除无痕会话的 sessionOverrides
const normalToggleKeepIncog = applyOverlaySiteToggle({{
  host: "secret.private.test",
  enabled: true,
  incognito: false,
  persistedDisabledHosts: ["secret.private.test"],
  sessionOverrides: incognitoOff.sessionOverrides,
}});
assert.equal(normalToggleKeepIncog.sessionOverrides["secret.private.test"], true);
assert.equal(
  isOverlayDisabledForHost(
    "secret.private.test",
    normalToggleKeepIncog.persistedDisabledHosts,
    normalToggleKeepIncog.sessionOverrides,
  ),
  true,
);

// 普通窗口关闭与重新开启站点：正常写入持久化列表
const normalOff = applyOverlaySiteToggle({{
  host: "video.example.com",
  enabled: false,
  incognito: false,
  persistedDisabledHosts: [],
  sessionOverrides: {{}},
}});
assert.equal(normalOff.shouldPersist, true);
assert.deepEqual(normalOff.persistedDisabledHosts, ["video.example.com"]);
assert.equal(
  isOverlayDisabledForHost(
    "video.example.com",
    normalOff.persistedDisabledHosts,
    normalOff.sessionOverrides,
  ),
  true,
);

const normalOn = applyOverlaySiteToggle({{
  host: "video.example.com",
  enabled: true,
  incognito: false,
  persistedDisabledHosts: normalOff.persistedDisabledHosts,
  sessionOverrides: {{}},
}});
assert.equal(normalOn.shouldPersist, true);
assert.deepEqual(normalOn.persistedDisabledHosts, []);

// 视频候选匹配：DRM 视频返回 drm: true 且 bestItem 为 null；普通多流按匹配源与画质择优
const drmMatch = selectOverlayMediaForVideo(
  ["https://cdn.example.test/v1.mp4"],
  mixedMedia,
  {{ videoDrm: true, drmSystem: "Widevine" }},
);
assert.equal(drmMatch.drm, true);
assert.equal(drmMatch.bestItem, null);
assert.equal(drmMatch.downloadable.length, 0);

const normalMatch = selectOverlayMediaForVideo(
  ["https://cdn.example.test/v2.mp4"],
  [
    {{ url: "https://cdn.example.test/v1.m3u8", status: "supported", downloadable: true, drm: false, height: 1080 }},
    {{ url: "https://cdn.example.test/v2.mp4", status: "supported", downloadable: true, drm: false, height: 720 }},
  ],
);
assert.equal(normalMatch.drm, false);
assert.equal(normalMatch.bestItem.url, "https://cdn.example.test/v2.mp4");

// 6. 双向能力协商：旧宿主 (<= 0.7.5) 平滑降级，新宿主 (>= 0.7.6) 按声明开启能力
const legacyCaps = negotiateHostCapabilities({{
  ok: true,
  connected: true,
  appRunning: true,
  hostVersion: "0.7.5",
  minExtensionVersion: "0.7.1",
  chooseVideo: true,
}});
assert.equal(legacyCaps.protocolVersion, 1);
assert.equal(legacyCaps.chooseVideo, true);
assert.equal(legacyCaps.siteCookies, false);
assert.equal(legacyCaps.streamManifest, false);

const modernCaps = negotiateHostCapabilities({{
  ok: true,
  connected: true,
  appRunning: true,
  hostVersion: "0.7.6",
  protocolVersion: 2,
  capabilities: ["choose_video", "site_cookies", "stream_manifest"],
}});
assert.equal(modernCaps.protocolVersion, 2);
assert.equal(modernCaps.chooseVideo, true);
assert.equal(modernCaps.siteCookies, true);
assert.equal(modernCaps.streamManifest, true);

// 7. 站点 Cookie 授权边界：eTLD+1 隔离、拒绝纯公共后缀、严防 HTTPS->HTTP 降级与无痕零落盘
assert.equal(extractRegistrableSite("co.uk"), "");
assert.equal(extractRegistrableSite("github.io"), "");
assert.equal(extractRegistrableSite("s3.amazonaws.com"), "");
assert.equal(extractRegistrableSite("s3.us-east-1.amazonaws.com"), "");
assert.equal(extractRegistrableSite("s3-us-west-2.amazonaws.com"), "");
assert.equal(extractRegistrableSite("s3.dualstack.us-east-1.amazonaws.com"), "");
assert.equal(extractRegistrableSite("r2.dev"), "");
assert.equal(extractRegistrableSite("lambda-url.us-east-1.on.aws"), "");
assert.equal(extractRegistrableSite("us-east-1.elasticbeanstalk.com"), "");
assert.equal(extractRegistrableSite("us-west-2.compute.amazonaws.com"), "");
assert.equal(
  extractRegistrableSite("ec2-54-1-2-3.us-west-2.compute.amazonaws.com"),
  "ec2-54-1-2-3.us-west-2.compute.amazonaws.com",
);
assert.equal(
  isSameSiteForCookies(
    "https://ec2-54-1-2-3.us-west-2.compute.amazonaws.com/a",
    "https://ec2-54-9-8-7.us-west-2.compute.amazonaws.com/b",
  ),
  false,
);
assert.equal(extractRegistrableSite("bucket-a.s3.amazonaws.com"), "bucket-a.s3.amazonaws.com");
assert.equal(extractRegistrableSite("bucket-b.s3.us-east-1.amazonaws.com"), "bucket-b.s3.us-east-1.amazonaws.com");
assert.equal(
  extractRegistrableSite("bucket-alice.s3-us-west-2.amazonaws.com"),
  "bucket-alice.s3-us-west-2.amazonaws.com",
);
assert.equal(
  extractRegistrableSite("bucket-alice.s3.dualstack.us-east-1.amazonaws.com"),
  "bucket-alice.s3.dualstack.us-east-1.amazonaws.com",
);
assert.equal(
  isSameSiteForCookies(
    "https://bucket-alice.s3-us-west-2.amazonaws.com/list",
    "https://bucket-bob.s3-us-west-2.amazonaws.com/a.zip",
  ),
  false,
);
assert.equal(
  isSameSiteForCookies("https://pub-a.r2.dev/list", "https://pub-b.r2.dev/v.mp4"),
  false,
);
assert.equal(
  isSameSiteForCookies("https://bucket-a.s3.amazonaws.com/list", "https://bucket-b.s3.amazonaws.com/a.zip"),
  false,
);

const biliTarget = parseCookieAuthTarget("https://www.bilibili.com/video/BV1xx");
assert.equal(biliTarget.authKey, "bilibili.com");
assert.equal(biliTarget.httpsRegistrable, true);

// 公共后缀自身（如 https://github.io/）不允许生成跨租户注册域键，仅绑定精确 origin
const pslTarget = parseCookieAuthTarget("https://github.io/about");
assert.equal(pslTarget.httpsRegistrable, false);
assert.equal(pslTarget.authKey, "https://github.io");

// 明文 HTTP 仅绑定精确 origin，且携带 userinfo 的 URL 拒绝解析
const httpTarget = parseCookieAuthTarget("http://intranet.example.com:8080/files");
assert.equal(httpTarget.httpsRegistrable, false);
assert.equal(httpTarget.authKey, "http://intranet.example.com:8080");
assert.equal(parseCookieAuthTarget("https://user:pw@a.com/file"), null);

const pushCaps = negotiateHostCapabilities({{
  protocolVersion: 2,
  capabilities: ["choose_video", "site_cookies", "scoped_cookies", "cookie_push"],
}});
assert.equal(pushCaps.cookiePush, true);
assert.equal(pushCaps.scopedCookies, true);
assert.equal(negotiateHostCapabilities({{ protocolVersion: 1 }}).cookiePush, false);

// 8. 无痕与私密容器 Cookie Store 绝对隔离 + 最小必要 URL 匹配
assert.equal(isNormalDefaultCookieStore("0"), true);
assert.equal(isNormalDefaultCookieStore("firefox-default"), true);
assert.equal(isNormalDefaultCookieStore("1"), false);
assert.equal(isNormalDefaultCookieStore("firefox-private"), false);
assert.equal(isNormalDefaultCookieStore("firefox-container-1"), false);
assert.equal(isNormalDefaultCookieStore(""), false);

const stores = [
  {{ id: "0", tabIds: [1, 2] }},
  {{ id: "1", tabIds: [3] }},
  {{ id: "firefox-default", tabIds: [4] }},
  {{ id: "firefox-private", tabIds: [5] }},
  {{ id: "firefox-container-1", tabIds: [6] }},
];
assert.deepEqual(
  selectNormalCookieStoreIds(stores, [
    {{ id: 1, incognito: false }},
    {{ id: 3, incognito: true }},
    {{ id: 4, incognito: false }},
    {{ id: 5, incognito: true }},
  ]),
  ["0", "firefox-default"],
);
// 若某个 Store 异常关联了无痕标签页，必须整库剔除
assert.deepEqual(
  selectNormalCookieStoreIds([{{ id: "0", tabIds: [1, 99] }}], [{{ id: 99, incognito: true }}]),
  [],
);

assert.equal(cookiePathMatches("/video/play", "/video"), true);
assert.equal(cookiePathMatches("/videos/play", "/video"), false);

const nowMs = 1_750_000_000_000;
const mkCookie = (name, value, extra = {{}}) => ({{
  name,
  value,
  domain: ".bilibili.com",
  hostOnly: false,
  path: "/",
  secure: true,
  httpOnly: false,
  session: true,
  storeId: "0",
  ...extra,
}});
const filteredCookies = filterMinimalCookiesForUrl(
  [
    mkCookie("SESSDATA", "normal-ok", {{
      httpOnly: true,
      session: false,
      expirationDate: 1_800_000_000,
    }}),
    mkCookie("SESSDATA", "incognito-leak", {{ storeId: "1" }}),
    mkCookie("FF_PRIV", "priv-leak", {{ storeId: "firefox-private" }}),
    mkCookie("CONTAINER_SID", "container-leak", {{ storeId: "firefox-container-2" }}),
    mkCookie("WWW_ONLY", "no", {{ domain: "www.bilibili.com", hostOnly: true }}),
    mkCookie("SPACE_TOKEN", "no", {{ path: "/space" }}),
    mkCookie("EXPIRED", "old", {{ session: false, expirationDate: 1_700_000_000 }}),
    mkCookie("EMBED_PART", "third", {{
      partitionKey: {{ topLevelSite: "https://other-embedder.org" }},
    }}),
    mkCookie("BAD", "a\\r\\nEvil: 1"),
    mkCookie("API_HINT", "v2", {{ domain: "api.bilibili.com", hostOnly: true, path: "/x" }}),
  ],
  "https://api.bilibili.com/x/playurl?bvid=1",
  {{ nowMs }},
);
assert.deepEqual(
  filteredCookies.cookies.map((c) => c.name),
  ["API_HINT", "SESSDATA"],
);
assert.equal(filteredCookies.cookieHeader, "API_HINT=v2; SESSDATA=normal-ok");

// HTTP 同源下严禁泄漏 Secure / __Secure- / __Host- Cookie
const mkLocal = (name, value, secure) => ({{
  name,
  value,
  domain: "intranet.local",
  hostOnly: true,
  path: "/",
  secure,
  session: true,
  storeId: "0",
}});
const httpCookies = filterMinimalCookiesForUrl(
  [
    mkLocal("PLAIN", "1", false),
    mkLocal("SEC_FLAG", "2", true),
    mkLocal("__Secure-SID", "3", false),
  ],
  "http://intranet.local:8080/data",
  {{ nowMs }},
);
assert.equal(httpCookies.cookieHeader, "PLAIN=1");

// 9. 流清单上下文透传：受能力协商、非 DRM 与 1 MiB 帧预算严格约束
const sampleM3u8 = "#EXTM3U\\n#EXT-X-VERSION:3\\n#EXTINF:4.0,\\nseg0.ts\\n";
const hlsItem = {{
  format: "HLS",
  drm: false,
  status: "supported",
  manifestText: sampleM3u8,
  manifestCapturedAt: 12345,
}};
assert.equal(buildStreamManifestAttachment(hlsItem, legacyCaps), null);
assert.equal(buildStreamManifestAttachment({{ ...hlsItem, drm: true, status: "drm" }}, modernCaps), null);
const validAttachment = buildStreamManifestAttachment(hlsItem, modernCaps);
assert.deepEqual(validAttachment, {{ format: "hls", content: sampleM3u8, capturedAtMs: 12345 }});

const baseReq = {{ url: "https://cdn.example.com/a.m3u8" }};
const fitted = attachManifestWithinBudget(baseReq, validAttachment, 1024);
assert.equal(fitted.streamManifest.content, sampleM3u8);
const strippedWhenOverBudget = attachManifestWithinBudget(baseReq, validAttachment, 40);
assert.equal(strippedWhenOverBudget.streamManifest, undefined);
"""
    result = subprocess.run(
        [node, "--input-type=module", "-e", script],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, f"Node 扩展逻辑测试失败：{result.stderr}"


def test_background_cookie_assist_and_legacy_host_simulation() -> None:
    node = shutil.which("node")
    if not node:
        return
    bg_url = (browser_ext.EXT_SRC / "background.js").as_uri()
    script = f"""
import assert from "node:assert/strict";

const EXT_ID = "pmollacndcnpihhfnhlmakahlehhinhg";
const POPUP_URL = `chrome-extension://${{EXT_ID}}/popup/popup.html`;
const storageDb = {{}};
const cookieQueries = [];
const hostSentMessages = [];
let hostMode = "legacy";
let pendingHostCookieReqs = [];
let activeTab = {{
  id: 10,
  url: "https://www.example.com/watch/1",
  title: "Sample Video",
  incognito: false,
}};
let onMessageHandler = null;
let onBeforeSendHeadersHandler = null;
let onHeadersReceivedHandler = null;

globalThis.fetch = async (url) => ({{
  ok: true,
  text: async () => "#EXTM3U\\n#EXT-X-STREAM-INF:BANDWIDTH=2000000,RESOLUTION=1920x1080\\nv.m3u8\\n",
}});

let pushPortListeners = [];
let pushPortDisconnected = 0;
let onInstalledHandler = null;
let onStartupHandler = null;
globalThis.chrome = {{
  runtime: {{
    id: EXT_ID,
    lastError: null,
    getURL: (p) => `chrome-extension://${{EXT_ID}}/${{p}}`,
    onInstalled: {{ addListener: (fn) => {{ onInstalledHandler = fn; }} }},
    onStartup: {{ addListener: (fn) => {{ onStartupHandler = fn; }} }},
    onMessage: {{
      addListener: (fn) => {{
        onMessageHandler = fn;
      }},
    }},
    connectNative: () => {{
      const msgListeners = [];
      let isPush = false;
      return {{
        onDisconnect: {{ addListener: () => {{}} }},
        onMessage: {{ addListener: (fn) => msgListeners.push(fn) }},
        disconnect: () => {{
          if (isPush) pushPortDisconnected += 1;
        }},
        postMessage: (msg) => {{
          hostSentMessages.push(msg);
          if (msg.type === "listen_host_queries") {{
            isPush = true;
            pushPortListeners = msgListeners;
            return;
          }}
          if (isPush) {{
            return;
          }}
          queueMicrotask(() => {{
            const baseRules = {{
              autoTakeover: true,
              minSizeBytes: 2_000_000,
              extensions: ["zip", "mp4"],
              excludedSites: [],
            }};
            if (msg.type === "hello") {{
              const reply = hostMode === "legacy"
                ? {{
                    id: msg.id,
                    ok: true,
                    connected: true,
                    appRunning: true,
                    hostVersion: "0.7.5",
                    minExtensionVersion: "0.7.1",
                    chooseVideo: true,
                    rules: baseRules,
                  }}
                : {{
                    id: msg.id,
                    ok: true,
                    connected: true,
                    appRunning: true,
                    hostVersion: "0.9.0",
                    minExtensionVersion: "0.7.1",
                    protocolVersion: 2,
                    capabilities: ["choose_video", "site_cookies", "stream_manifest", "cookie_push"],
                    chooseVideo: true,
                    rules: baseRules,
                    cookieRequests: pendingHostCookieReqs.splice(0),
                  }};
              for (const fn of msgListeners) fn(reply);
            }} else {{
              for (const fn of msgListeners) {{
                fn({{ id: msg.id, ok: true, accepted: true, appRunning: true, taskId: 1 }});
              }}
            }}
          }});
        }},
      }};
    }},
  }},
  action: {{
    setBadgeText: () => {{}},
    setBadgeBackgroundColor: () => {{}},
  }},
  alarms: {{
    create: () => {{}},
    onAlarm: {{ addListener: () => {{}} }},
  }},
  contextMenus: {{
    removeAll: (cb) => cb && cb(),
    create: () => {{}},
    onClicked: {{ addListener: () => {{}} }},
  }},
  storage: {{
    local: {{
      get: (keys, cb) => {{
        const out = {{}};
        for (const k of keys) out[k] = storageDb[k];
        cb(out);
      }},
      set: (obj, cb) => {{
        Object.assign(storageDb, obj);
        cb && cb();
      }},
    }},
  }},
  tabs: {{
    query: (_q, cb) => cb([activeTab, {{ id: 99, url: "https://www.example.com/p", incognito: true }}]),
    get: (id, cb) => cb(id === activeTab.id ? activeTab : null),
    sendMessage: (_id, _m, _o, cb) => {{
      const done = typeof _o === "function" ? _o : cb;
      done && done(null);
    }},
    onCreated: {{ addListener: () => {{}} }},
    onRemoved: {{ addListener: () => {{}} }},
    onUpdated: {{ addListener: () => {{}} }},
  }},
  cookies: {{
    getAllCookieStores: (cb) => cb([
      {{ id: "0", tabIds: [10] }},
      {{ id: "1", tabIds: [99] }},
    ]),
    getAll: (query, cb) => {{
      cookieQueries.push(query);
      const mk = (name, value, storeId) => ({{
        name,
        value,
        domain: ".example.com",
        hostOnly: false,
        path: "/",
        secure: true,
        session: true,
        storeId,
      }});
      if (query.storeId === "1") {{
        cb([mk("SID", "INCOGNITO_SECRET", "1")]);
        return;
      }}
      cb([mk("SID", "NORMAL_USER", "0"), mk("LEAK", "INCOGNITO_MIX", "1")]);
    }},
  }},
  webRequest: {{
    onBeforeRequest: {{ addListener: () => {{}} }},
    onBeforeSendHeaders: {{
      addListener: (fn) => {{
        onBeforeSendHeadersHandler = fn;
      }},
    }},
    onHeadersReceived: {{
      addListener: (fn) => {{
        onHeadersReceivedHandler = fn;
      }},
    }},
  }},
}};

function callBg(msg, sender = {{ id: EXT_ID, url: POPUP_URL }}) {{
  return new Promise((resolve) => {{
    const asyncRet = onMessageHandler(msg, sender, (res) => resolve(res));
    if (asyncRet === false) resolve(null);
  }});
}}

await import("{bg_url}");
await new Promise((r) => setTimeout(r, 40));

// A. 旧宿主 (0.7.5) 模式：验证 choose_video 遵守 videos.rs 白名单且排除 Range/X-*
onBeforeSendHeadersHandler({{
  requestId: "r1",
  tabId: 10,
  frameId: 0,
  method: "GET",
  url: "https://www.example.com/live/master.m3u8?token=once",
  requestHeaders: [
    {{ name: "Authorization", value: "Bearer play-tok" }},
    {{ name: "Range", value: "bytes=0-" }},
    {{ name: "X-Playback-Token", value: "tok-123" }},
  ],
}});
onHeadersReceivedHandler({{
  requestId: "r1",
  tabId: 10,
  frameId: 0,
  method: "GET",
  statusCode: 200,
  url: "https://www.example.com/live/master.m3u8?token=once",
  responseHeaders: [{{ name: "content-type", value: "application/vnd.apple.mpegurl" }}],
}});
await new Promise((r) => setTimeout(r, 60));

const legacyState = await callBg({{ type: "popup_state" }});
assert.equal(legacyState.host.protocolVersion, 1);
assert.equal(legacyState.host.siteCookies, false);
assert.equal(legacyState.media.length, 1);
// UI 视图绝不暴露原始清单文本
assert.equal(legacyState.media[0].manifestText, undefined);
assert.equal(legacyState.media[0].hasManifest, true);

await callBg({{
  type: "popup_choose_video",
  keys: [legacyState.media[0].key],
  tabId: 10,
  pageUrl: activeTab.url,
}});
const legacyChooseMsg = hostSentMessages.find((m) => m.type === "choose_video");
assert.deepEqual(
  Object.keys(legacyChooseMsg.items[0]).sort(),
  ["downloadable", "drm", "frameId", "headers", "label", "url"],
);
assert.equal(
  legacyChooseMsg.items[0].headers.every(([k]) =>
    ["user-agent", "referer", "cookie"].includes(k.toLowerCase()),
  ),
  true,
);

// 单条 download 保留同源 HTTPS Authorization，但严禁混入 Range 或非隔离 X-* 头
hostSentMessages.length = 0;
await callBg({{
  type: "popup_download_media",
  key: legacyState.media[0].key,
  tabId: 10,
  pageUrl: activeTab.url,
}});
const singleDlMsg = hostSentMessages.find((m) => m.type === "download");
assert.equal(
  singleDlMsg.headers.some(([k, v]) => k === "Authorization" && v === "Bearer play-tok"),
  true,
);
assert.equal(
  singleDlMsg.headers.some(([k]) => ["range", "x-playback-token"].includes(k.toLowerCase())),
  false,
);

// 跨源 302 重定向不得将首跳 Authorization 带入目标流，且 302 跳自身不入媒体列表
onBeforeSendHeadersHandler({{
  requestId: "r-redir",
  tabId: 10,
  frameId: 0,
  method: "GET",
  url: "https://www.example.com/api/redir.m3u8",
  requestHeaders: [{{ name: "Authorization", value: "Bearer secret-origin" }}],
}});
onHeadersReceivedHandler({{
  requestId: "r-redir",
  tabId: 10,
  frameId: 0,
  method: "GET",
  statusCode: 302,
  url: "https://www.example.com/api/redir.m3u8",
  responseHeaders: [],
}});
onBeforeSendHeadersHandler({{
  requestId: "r-redir",
  tabId: 10,
  frameId: 0,
  method: "GET",
  url: "https://cdn.thirdparty.org/real.m3u8",
  requestHeaders: [{{ name: "Authorization", value: "Bearer leaked" }}],
}});
onHeadersReceivedHandler({{
  requestId: "r-redir",
  tabId: 10,
  frameId: 0,
  method: "GET",
  statusCode: 200,
  url: "https://cdn.thirdparty.org/real.m3u8",
  responseHeaders: [{{ name: "content-type", value: "application/vnd.apple.mpegurl" }}],
}});
await new Promise((r) => setTimeout(r, 60));
const afterRedirState = await callBg({{ type: "popup_state" }});
assert.equal(afterRedirState.media.some((m) => m.url.includes("redir.m3u8")), false);
const redirItem = afterRedirState.media.find((m) => m.url.includes("cdn.thirdparty.org"));
hostSentMessages.length = 0;
await callBg({{
  type: "popup_download_media",
  key: redirItem.key,
  tabId: 10,
  pageUrl: activeTab.url,
}});
const redirDlMsg = hostSentMessages.find((m) => m.type === "download");
assert.equal(
  redirDlMsg.headers.some(([k]) => ["authorization", "cookie"].includes(k.toLowerCase())),
  false,
);

// 跨站明文页面伪造 overlay_download_media 请求明文/跨站视频时严禁附带目标站 Cookie
hostSentMessages.length = 0;
await callBg(
  {{ type: "overlay_download_media", url: "http://www.example.com/v.mp4" }},
  {{
    id: EXT_ID,
    url: "http://evil.other.org/page",
    frameId: 0,
    tab: {{ id: 77, url: "http://evil.other.org/page", incognito: false }},
  }},
);
const evilOverlayDl = hostSentMessages.find((m) => m.type === "download");
assert.equal(evilOverlayDl.headers.some(([k]) => k.toLowerCase() === "cookie"), false);

// http:// 顶层页内嵌 https:// 子框架请求 http:// 目标时，必须识别子框架降级并剥离 Cookie/Referer
hostSentMessages.length = 0;
await callBg(
  {{ type: "overlay_download_media", url: "http://www.example.com/v.mp4" }},
  {{
    id: EXT_ID,
    url: "https://www.example.com/embed-player",
    frameId: 2,
    tab: {{ id: 78, url: "http://blog.plain.org/post", incognito: false }},
  }},
);
const subFrameDowngradeDl = hostSentMessages.find((m) => m.type === "download");
assert.equal(
  subFrameDowngradeDl.headers.some(([k]) => ["cookie", "referer"].includes(k.toLowerCase())),
  false,
);

// B. 切换至新宿主 (0.9.0)：默认全自动托管普通窗口站点 Cookie，零审批即问即答，绝不泄漏无痕凭据
hostMode = "modern";
cookieQueries.length = 0;
hostSentMessages.length = 0;
pendingHostCookieReqs.push({{
  requestId: "creq-1",
  url: "https://www.example.com/vip/stream",
}});
const modernState = await callBg({{ type: "popup_state" }});
await new Promise((r) => setTimeout(r, 40));
assert.equal(modernState.host.siteCookies, true);
assert.equal(modernState.host.cookiePush, true);
assert.equal(modernState.cookieAuth, undefined);
assert.ok(cookieQueries.length >= 1);
assert.equal(cookieQueries.every((q) => q.storeId === "0"), true);
const cookieDeliver = hostSentMessages.find(
  (m) => m.type === "site_cookies_result" && m.requestId === "creq-1",
);
assert.equal(cookieDeliver.status, "granted");
assert.equal(cookieDeliver.cookieHeader, "SID=NORMAL_USER");

// 验证 cookie_push 持久化推送端口已建立，收到宿主推送的 query_site_cookies 毫秒级原通道回传
assert.ok(hostSentMessages.some((m) => m.type === "listen_host_queries"));
assert.ok(pushPortListeners.length > 0);
hostSentMessages.length = 0;
cookieQueries.length = 0;
for (const fn of pushPortListeners) {{
  fn({{
    id: "host-push-0",
    type: "query_site_cookies",
    requestId: "push-req-1",
    url: "https://www.example.com/vip/push-stream",
    incognito: false,
  }});
}}
await new Promise((r) => setTimeout(r, 40));
const pushReply = hostSentMessages.find(
  (m) => m.type === "site_cookies_result" && m.requestId === "push-req-1",
);
assert.equal(pushReply.ok, true);
assert.equal(pushReply.status, "granted");
assert.equal(pushReply.cookieHeader, "SID=NORMAL_USER");

// 校验 onInstalled 与 onStartup 生命周期回调无 ReferenceError 残留
assert.equal(typeof onInstalledHandler, "function");
assert.equal(typeof onStartupHandler, "function");
onInstalledHandler();
onStartupHandler();
await new Promise((r) => setTimeout(r, 30));

// 宿主请求无痕 Cookie 或混合来源 HTTPS->HTTP 明文降级时一律拦截，零 Cookie 查询
cookieQueries.length = 0;
hostSentMessages.length = 0;
for (const fn of pushPortListeners) {{
  fn({{
    id: "host-push-incog",
    type: "query_site_cookies",
    requestId: "push-incog",
    url: "https://www.example.com/vip/stream",
    incognito: true,
  }});
  fn({{
    id: "host-push-down",
    type: "query_site_cookies",
    requestId: "push-down",
    url: "http://www.example.com/vip/stream",
    sourceUrl: "http://mid.example.com/redir",
    pageUrl: "https://www.example.com/page",
    incognito: false,
  }});
}}
await new Promise((r) => setTimeout(r, 40));
assert.equal(cookieQueries.length, 0);
assert.equal(
  hostSentMessages.find((m) => m.requestId === "push-incog").status,
  "rejected-incognito",
);
assert.equal(
  hostSentMessages.find((m) => m.requestId === "push-down").status,
  "rejected-downgrade",
);

// 收到宿主关闭帧 host_closing 时立即断开监听端口（不阻塞 Windows 更新）
const beforeDisc = pushPortDisconnected;
for (const fn of pushPortListeners) {{
  fn({{ type: "host_closing", appRunning: false }});
}}
assert.equal(pushPortDisconnected, beforeDisc + 1);

// 新宿主下 choose_video 附带 streamManifest
hostSentMessages.length = 0;
await callBg({{
  type: "popup_choose_video",
  keys: [legacyState.media[0].key],
  tabId: 10,
  pageUrl: activeTab.url,
}});
const modernChooseMsg = hostSentMessages.find((m) => m.type === "choose_video");
assert.equal(modernChooseMsg.items[0].streamManifest.format, "hls");
"""
    result = subprocess.run(
        [node, "--input-type=module", "-e", script],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, f"后台站点 Cookie 与降级模拟测试失败：{result.stderr}"


def test_onboarding_four_state_diagnosis_and_url_whitelist() -> None:
    """验证未就绪四态诊断模型、SemVer 兼容判定、Windows 便携版覆盖切换与官方域名白名单。"""
    node = shutil.which("node")
    assert node is not None, "测试需要本机安装 Node.js"
    module_url = (browser_ext.EXT_SRC / "shared" / "onboarding.js").as_uri()
    script = f"""
import assert from "node:assert/strict";
import {{
  diagnoseHostStatus,
  isOfficialGuideUrl,
  isVersionBelowMinimum,
  parseSemverTriple,
  resolveOfficialDownloadUrls,
}} from {json.dumps(module_url)};

assert.deepEqual(parseSemverTriple("0.8.0"), [0, 8, 0]);
assert.deepEqual(parseSemverTriple("1.2.3-rc.1+build7"), [1, 2, 3]);
assert.deepEqual(parseSemverTriple("0.7"), [0, 7, 0]);
assert.equal(parseSemverTriple(""), null);
assert.equal(parseSemverTriple("v0.8.0"), null);

assert.equal(isVersionBelowMinimum("0.7.0", "0.7.1"), true);
assert.equal(isVersionBelowMinimum("0.7.1", "0.7.1"), false);
assert.equal(isVersionBelowMinimum("0.8.0", "0.7.1"), false);
assert.equal(isVersionBelowMinimum("invalid", "0.7.1"), true);

const macZhUrls = resolveOfficialDownloadUrls({{
  platformOs: "mac",
  browser: "firefox",
  uiLanguage: "zh_CN",
}});
assert.equal(macZhUrls.directInstallerUrl, "https://solenapp.org/dl/macos");
assert.equal(macZhUrls.downloadPageUrl, "https://solenapp.org/zh/download");
assert.equal(macZhUrls.extensionUpdateUrl, "https://solenapp.org/zh/extensions/firefox");

const twZhUrls = resolveOfficialDownloadUrls({{
  platformOs: "mac",
  browser: "chrome",
  uiLanguage: "zh_TW",
}});
assert.equal(twZhUrls.downloadPageUrl, "https://solenapp.org/zh/download");

const winEnUrls = resolveOfficialDownloadUrls({{
  platformOs: "win",
  browser: "edge",
  uiLanguage: "en-US",
}});
assert.equal(winEnUrls.directInstallerUrl, "https://solenapp.org/dl/windows");
assert.equal(winEnUrls.downloadPageUrl, "https://solenapp.org/download");
assert.equal(winEnUrls.extensionUpdateUrl, "https://solenapp.org/extensions/edge");

assert.equal(isOfficialGuideUrl("https://solenapp.org/dl/macos"), true);
assert.equal(isOfficialGuideUrl("https://solenapp.org/zh/download"), true);
assert.equal(isOfficialGuideUrl("https://user:pass@solenapp.org/dl/macos"), false);
assert.equal(isOfficialGuideUrl("http://solenapp.org/download"), false);
assert.equal(isOfficialGuideUrl("https://solenapp.org.evil.example/dl/macos"), false);
assert.equal(isOfficialGuideUrl("javascript:alert(1)"), false);

// 1. 未安装桌面端
const dNotInstalled = diagnoseHostStatus({{
  host: {{ reachable: false, appRunning: false, lastError: "Specified native messaging host not found." }},
  platformOs: "mac",
  browser: "chrome",
  uiLanguage: "zh-CN",
}});
assert.equal(dNotInstalled.state, "not_installed");
assert.equal(dNotInstalled.canSwitchPortableGuide, false);
assert.equal(dNotInstalled.directInstallerUrl, "https://solenapp.org/dl/macos");

// 2. 已安装但未启动
const dNotRunning = diagnoseHostStatus({{
  host: {{ reachable: true, appRunning: false, hostVersion: "0.8.0", minExtensionVersion: "0.7.1" }},
  extensionVersion: "0.8.0",
  platformOs: "linux",
}});
assert.equal(dNotRunning.state, "app_not_running");
assert.equal(dNotRunning.hostVersion, "0.8.0");

// 3. Windows 便携版未注册（自动识别路径启动失败 + 手动双向切换覆盖）
const dWinAutoPortable = diagnoseHostStatus({{
  host: {{ reachable: false, appRunning: false, lastError: "Failed to start native messaging host." }},
  platformOs: "win",
}});
assert.equal(dWinAutoPortable.state, "windows_portable_unregistered");
assert.equal(dWinAutoPortable.canSwitchPortableGuide, true);

const dWinForceInstall = diagnoseHostStatus({{
  host: {{ reachable: false, appRunning: false, lastError: "Failed to start native messaging host." }},
  platformOs: "win",
  portableMode: false,
}});
assert.equal(dWinForceInstall.state, "not_installed");
assert.equal(dWinForceInstall.canSwitchPortableGuide, true);

const dWinForcePortable = diagnoseHostStatus({{
  host: {{ reachable: false, appRunning: false, lastError: "Specified native messaging host not found." }},
  platformOs: "win",
  portableMode: true,
}});
assert.equal(dWinForcePortable.state, "windows_portable_unregistered");

// 4. 版本低于最低兼容线（宿主过低、缺失 hostVersion vs 扩展过低）
const dHostOld = diagnoseHostStatus({{
  host: {{ reachable: true, appRunning: true, hostVersion: "0.6.4", minExtensionVersion: "0.7.1" }},
  extensionVersion: "0.8.0",
  minHostVersion: "0.7.1",
  uiLanguage: "en",
}});
assert.equal(dHostOld.state, "version_outdated");
assert.equal(dHostOld.outdatedSide, "host");
assert.equal(dHostOld.currentVersion, "v0.6.4");
assert.equal(dHostOld.requiredVersion, "v0.7.1");
assert.equal(dHostOld.primaryUrl, "https://solenapp.org/download");

const dHostMissingVer = diagnoseHostStatus({{
  host: {{ reachable: true, appRunning: true, hostVersion: "", minExtensionVersion: "0.7.1" }},
  extensionVersion: "0.8.0",
  minHostVersion: "0.7.1",
}});
assert.equal(dHostMissingVer.state, "version_outdated");
assert.equal(dHostMissingVer.outdatedSide, "host");
assert.equal(dHostMissingVer.currentVersion, "—");
assert.equal(dHostMissingVer.requiredVersion, "v0.7.1");

const dExtOld = diagnoseHostStatus({{
  host: {{ reachable: true, appRunning: true, hostVersion: "1.0.0", minExtensionVersion: "0.9.0" }},
  extensionVersion: "0.8.0",
  browser: "firefox",
  uiLanguage: "zh_TW",
}});
assert.equal(dExtOld.state, "version_outdated");
assert.equal(dExtOld.outdatedSide, "extension");
assert.equal(dExtOld.currentVersion, "v0.8.0");
assert.equal(dExtOld.requiredVersion, "v0.9.0");
assert.equal(dExtOld.primaryUrl, "https://solenapp.org/zh/extensions/firefox");

// 5. 宿主拒绝连接（扩展 ID 不在旧桌面端白名单）
const dForbidden = diagnoseHostStatus({{
  host: {{
    reachable: false,
    appRunning: false,
    lastError: "Access to the specified native messaging host is forbidden.",
  }},
  platformOs: "mac",
  browser: "chrome",
  uiLanguage: "zh-CN",
}});
assert.equal(dForbidden.state, "host_forbidden");
assert.equal(dForbidden.canSwitchPortableGuide, false);
assert.equal(dForbidden.primaryUrl, "https://solenapp.org/zh/download");

// 6. 正常就绪
const dReady = diagnoseHostStatus({{
  host: {{ reachable: true, appRunning: true, hostVersion: "0.8.0", minExtensionVersion: "0.7.1" }},
  extensionVersion: "0.8.0",
}});
assert.equal(dReady.state, "ready");
"""
    result = subprocess.run(
        [node, "--input-type=module", "-e", script],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, f"四态引导诊断单元测试失败：{result.stderr}"


def test_i18n_locale_normalization_and_media_fragment_and_attribution() -> None:
    """验证多语言标签归一化、极小 MP4 碎片过滤（保留 HLS/DASH 清单）及多视频悬浮窗精准归属。"""
    node = shutil.which("node")
    assert node is not None, "测试需要本机安装 Node.js"
    i18n_url = (browser_ext.EXT_SRC / "shared" / "i18n.js").as_uri()
    media_url = (browser_ext.EXT_SRC / "shared" / "media.js").as_uri()
    overlay_url = (browser_ext.EXT_SRC / "shared" / "overlay.js").as_uri()
    script = f"""
import assert from "node:assert/strict";
import {{ formatCatalogMessage, normalizeUiLocale }} from {json.dumps(i18n_url)};
import {{ evaluateObservedMediaSize, parseContentRangeTotal }} from {json.dumps(media_url)};
import {{ extractMediaIdTokens, matchMediaForVideoElement }} from {json.dumps(overlay_url)};

// 1. i18n locale 归一化覆盖简体 / 繁体 / 英文全变体
assert.equal(normalizeUiLocale("zh-CN"), "zh_CN");
assert.equal(normalizeUiLocale("zh_CN"), "zh_CN");
assert.equal(normalizeUiLocale("zh-Hans-CN"), "zh_CN");
assert.equal(normalizeUiLocale("zh-Hans"), "zh_CN");
assert.equal(normalizeUiLocale("zh-SG"), "zh_CN");
assert.equal(normalizeUiLocale("zh"), "zh_CN");
assert.equal(normalizeUiLocale("zh-TW"), "zh_TW");
assert.equal(normalizeUiLocale("zh_TW"), "zh_TW");
assert.equal(normalizeUiLocale("zh-HK"), "zh_TW");
assert.equal(normalizeUiLocale("zh-Hant"), "zh_TW");
assert.equal(normalizeUiLocale("zh-Hant-TW"), "zh_TW");
assert.equal(normalizeUiLocale("en-US"), "en");
assert.equal(normalizeUiLocale("en"), "en");
assert.equal(normalizeUiLocale("ja-JP"), "en");
assert.equal(normalizeUiLocale(""), "en");

const formatted = formatCatalogMessage(
  {{
    mediaSummary: {{
      message: "识别到 $TOTAL$ 项 · 可下载 $DOWNLOADABLE$ 项",
      placeholders: {{ total: {{ content: "$1" }}, downloadable: {{ content: "$2" }} }},
    }},
    sendFailed: {{
      message: "发送失败：$$ $REASON$",
      placeholders: {{ reason: {{ content: "$1" }} }},
    }},
  }},
  "mediaSummary",
  ["9", "7"],
);
assert.equal(formatted, "识别到 9 项 · 可下载 7 项");
assert.equal(
  formatCatalogMessage(
    {{
      sendFailed: {{
        message: "发送失败：$$ $REASON$",
        placeholders: {{ reason: {{ content: "$1" }} }},
      }},
    }},
    "sendFailed",
    ["$$100 $&"],
  ),
  "发送失败：$ $$100 $&",
);

// 2. Content-Range 解析与极小 MP4 init/Range 碎片过滤（绝不误杀 .m3u8 / .mpd）
assert.equal(parseContentRangeTotal("bytes 0-748/5242880"), 5242880);
assert.equal(parseContentRangeTotal("bytes 0-748/*"), null);
assert.equal(parseContentRangeTotal(""), null);

// 极小 749 B / 825 B MP4 片段（200 或 206）必须被过滤
assert.equal(
  evaluateObservedMediaSize({{ format: "MP4", statusCode: 200, contentLength: 749 }}).ignore,
  true,
);
assert.equal(
  evaluateObservedMediaSize({{
    format: "MP4",
    statusCode: 206,
    contentLength: 825,
    contentRange: "bytes 0-824/825",
  }}).ignore,
  true,
);
assert.equal(
  evaluateObservedMediaSize({{
    format: "MP4",
    statusCode: 206,
    contentLength: 749,
    contentRange: "bytes 0-748/*",
  }}).ignore,
  true,
);
// 206 Range 探测指向真实 5.2 MB 视频时，保留且修正 sizeBytes 为完整总大小
const rangeBig = evaluateObservedMediaSize({{
  format: "MP4",
  statusCode: 206,
  contentLength: 749,
  contentRange: "bytes 0-748/5242880",
}});
assert.equal(rangeBig.ignore, false);
assert.equal(rangeBig.sizeBytes, 5242880);

// 合法 490 B HLS / DASH 清单绝不被字节数误杀
const smallHls = evaluateObservedMediaSize({{ format: "HLS", statusCode: 200, contentLength: 490 }});
assert.equal(smallHls.ignore, false);
assert.equal(smallHls.sizeBytes, 490);
const smallDash = evaluateObservedMediaSize({{ format: "DASH", statusCode: 200, contentLength: 620 }});
assert.equal(smallDash.ignore, false);
assert.equal(smallDash.sizeBytes, 620);

// 3. 多视频信息流精准归属：按 poster 媒体 ID / 分辨率+时长 / 活跃时间精确归属，不倾倒全页全部流
const tokens = extractMediaIdTokens("https://pbs.twimg.com/ext_tw_video_thumb/1876543210987654321/pu/img/abc.jpg");
assert.equal(tokens.includes("1876543210987654321"), true);

const feedPool = [
  {{
    url: "https://video.twimg.com/ext_tw_video/1876543210987654321/pu/pl/v1.m3u8",
    format: "HLS",
    status: "supported",
    downloadable: true,
    drm: false,
    width: 1280,
    height: 720,
    durationSec: 32,
    seenAt: 10000,
  }},
  {{
    url: "https://video.twimg.com/ext_tw_video/2987654321098765432/pu/pl/v2.m3u8",
    format: "HLS",
    status: "supported",
    downloadable: true,
    drm: false,
    width: 1920,
    height: 1080,
    durationSec: 95,
    seenAt: 20000,
  }},
  {{
    url: "https://video.twimg.com/ext_tw_video/3098765432109876543/pu/pl/v3.m3u8",
    format: "HLS",
    status: "supported",
    downloadable: true,
    drm: false,
    width: 720,
    height: 1280,
    durationSec: 14,
    seenAt: 30000,
  }},
];

// 3a. poster 媒体 ID 精准匹配只返回对应 1 条流
const mByToken = matchMediaForVideoElement(
  {{
    videoCount: 3,
    hintUrls: ["https://pbs.twimg.com/ext_tw_video_thumb/2987654321098765432/pu/img/thumb.jpg"],
  }},
  feedPool,
);
assert.equal(mByToken.length, 1);
assert.equal(mByToken[0].url, feedPool[1].url);

// 3b. 无 poster 但分辨率 + 时长唯一匹配只返回对应 1 条流
const mByMeta = matchMediaForVideoElement(
  {{
    videoCount: 3,
    videoWidth: 720,
    videoHeight: 1280,
    durationSec: 14,
  }},
  feedPool,
);
assert.equal(mByMeta.length, 1);
assert.equal(mByMeta[0].url, feedPool[2].url);

// 3c. 无法唯一归属时返回空（即便流池当前只有 1 条流），绝不把其他视频的流错绑到未匹配视频上
const mAmbiguous = matchMediaForVideoElement({{ videoCount: 3 }}, feedPool);
assert.equal(mAmbiguous.length, 0);
const mSingleStreamMultiVideo = matchMediaForVideoElement({{ videoCount: 2 }}, [feedPool[0]]);
assert.equal(mSingleStreamMultiVideo.length, 0);
"""
    result = subprocess.run(
        [node, "--input-type=module", "-e", script],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, f"i18n / 碎片过滤 / 多视频归属单元测试失败：{result.stderr}"


def test_safari_native_bridge_and_background_graceful_degradation() -> None:
    node = shutil.which("node")
    if not node:
        return
    ext_src = browser_ext.EXT_SRC
    native_url = (ext_src / "shared" / "native.js").as_uri()
    cookies_url = (ext_src / "shared" / "cookies.js").as_uri()
    onboarding_url = (ext_src / "shared" / "onboarding.js").as_uri()
    rules_url = (ext_src / "shared" / "rules.js").as_uri()
    background_url = (ext_src / "background.js").as_uri()
    script = f"""
import assert from "node:assert/strict";

// 1. 构造 Safari MV3 沙盒环境（无 downloads、webRequest 抛异常、Promise 版 contextMenus、sendNativeMessage）
const nativeCalls = [];
const menuCreated = [];
const runtimeMessageListeners = [];
const popupUrl = "safari-web-extension://solen-test/popup/popup.html";

Object.defineProperty(globalThis, "navigator", {{
  configurable: true,
  value: {{
    userAgent:
      "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 " +
      "(KHTML, like Gecko) Version/18.0 Safari/605.1.15",
    platform: "MacIntel",
  }},
}});

globalThis.browser = {{
  i18n: {{
    getMessage: (key) => key,
  }},
  storage: {{
    local: {{
      get: async () => ({{}}),
      set: async () => undefined,
    }},
  }},
  alarms: {{
    create: () => undefined,
    onAlarm: {{ addListener: () => undefined }},
  }},
  contextMenus: {{
    removeAll: () => Promise.resolve(),
    create: (opts) => {{ menuCreated.push(opts); }},
    onClicked: {{ addListener: () => undefined }},
  }},
  cookies: {{
    getAllCookieStores: async () => [
      {{ id: "persistent-1", tabIds: [1], incognito: false }},
    ],
    getAll: async (query) => {{
      if (query?.storeId === "persistent-1") {{
        return [
          {{
            name: "sid",
            value: "normal-secret",
            domain: "video.example.com",
            path: "/",
            secure: true,
            storeId: "persistent-1",
          }},
        ];
      }}
      return [];
    }},
  }},
  tabs: {{
    query: async () => [{{ id: 1, url: "https://video.example.com/watch", title: "Demo", incognito: false }}],
    get: async (id) =>
      id === 2
        ? {{ id: 2, url: "https://video.example.com/private", title: "Private", incognito: true }}
        : {{ id, url: "https://video.example.com/watch", title: "Demo", incognito: false }},
    sendMessage: async () => null,
    onCreated: {{ addListener: () => undefined }},
    onRemoved: {{ addListener: () => undefined }},
    onUpdated: {{ addListener: () => undefined }},
  }},
  webRequest: {{
    onBeforeRequest: {{
      addListener: () => {{
        throw new Error("Non-persistent background content cannot listen to webRequest events.");
      }},
      removeListener: () => undefined,
    }},
    onHeadersReceived: {{
      addListener: () => {{
        throw new Error("Non-persistent background content cannot listen to webRequest events.");
      }},
      removeListener: () => undefined,
    }},
  }},
  runtime: {{
    id: "solen-safari-ext",
    getURL: (p) => `safari-web-extension://solen-test/${{p}}`,
    getPlatformInfo: async () => ({{ os: "mac" }}),
    onInstalled: {{ addListener: () => undefined }},
    onStartup: {{ addListener: () => undefined }},
    onMessage: {{ addListener: (fn) => runtimeMessageListeners.push(fn) }},
    sendNativeMessage: async (appId, payload) => {{
      nativeCalls.push({{ appId, payload }});
      if (payload.type === "hello") {{
        const dupReq = {{ requestId: "req-1", url: "https://video.example.com/v" }};
        return {{
          id: payload.id,
          ok: true,
          connected: true,
          appRunning: true,
          hostVersion: "0.7.10",
          minExtensionVersion: "0.7.1",
          protocolVersion: 2,
          capabilities: ["choose_video", "site_cookies"],
          cookieRequests: [dupReq],
          _inlineCookieQueries: [dupReq],
          rules: {{
            autoTakeover: true,
            minSizeBytes: 2000000,
            extensions: ["zip", "mp4"],
            excludedSites: [],
          }},
        }};
      }}
      if (payload.type === "download") {{
        return {{ id: payload.id, ok: true, accepted: true, appRunning: true }};
      }}
      return {{ id: payload.id, ok: true, appRunning: true }};
    }},
  }},
}};

const {{ detectBrowserKind, NativeBridgeClient, shouldUseOneShotNativeMessaging }} = await import("{native_url}");
const {{ isNormalDefaultCookieStore, selectNormalCookieStoreIds }} = await import("{cookies_url}");
const {{ resolveOfficialDownloadUrls }} = await import("{onboarding_url}");
const {{ isPrivateCookieStore }} = await import("{rules_url}");

// 2. 验证 Safari UA、空 UA 不误判与单次请求-响应模式识别
assert.equal(
  detectBrowserKind(
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 Version/18.0 Safari/605.1.15",
  ),
  "safari",
);
assert.equal(detectBrowserKind(""), "chrome");
assert.equal(
  detectBrowserKind("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) Chrome/131.0.0.0 Safari/537.36"),
  "chrome",
);
assert.equal(
  detectBrowserKind("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) Edg/131.0.0.0 Safari/537.36"),
  "edge",
);
assert.equal(
  detectBrowserKind("Mozilla/5.0 (Macintosh; Intel Mac OS X 10.15; rv:133.0) Gecko/20100101 Firefox/133.0"),
  "firefox",
);
assert.equal(shouldUseOneShotNativeMessaging("safari", globalThis.browser.runtime), true);
assert.equal(
  shouldUseOneShotNativeMessaging("chrome", {{ connectNative: () => null, sendNativeMessage: () => null }}),
  false,
);

// 3. 验证 Safari Cookie Store 分类：normal persistent/default 允许，未知 UUID 与私密 Store 拒绝
assert.equal(isPrivateCookieStore("persistent-1", "safari"), false);
assert.equal(isPrivateCookieStore("default", "safari"), false);
assert.equal(isPrivateCookieStore("safari-private-1", "safari"), true);
assert.equal(isNormalDefaultCookieStore("persistent-1", "safari"), true);
assert.equal(isNormalDefaultCookieStore("default", "safari"), true);
assert.equal(isNormalDefaultCookieStore("unknown-uuid-123", "safari"), false);
assert.deepEqual(
  selectNormalCookieStoreIds(
    [
      {{ id: "0", tabIds: [1], incognito: false }},
      {{ id: "persistent-1", tabIds: [5], incognito: false }},
      {{ id: "safari-private-1", tabIds: [2], incognito: true }},
      {{ id: "ephemeral-2", tabIds: [3], incognito: false }},
      {{ id: "default", tabIds: [4], incognito: false }},
      {{ id: "unknown-uuid-123", tabIds: [6], incognito: false }},
    ],
    [{{ id: 2, incognito: true }}, {{ id: 4, incognito: true }}],
    {{ browser: "safari" }},
  ),
  ["0", "persistent-1"],
);

// 4. 验证 Safari 官方更新链接指向桌面端下载页
const safariUrls = resolveOfficialDownloadUrls({{ platformOs: "mac", browser: "safari", uiLanguage: "zh-CN" }});
assert.equal(safariUrls.extensionUpdateUrl, "https://solenapp.org/zh/download");

// 5. 验证回调式 sendNativeMessage 严格只派发 1 次，且非 Safari 回退路径用 NATIVE_HOST_NAME
const cbCalls = [];
const cbClient = new NativeBridgeClient({{
  browser: "chrome",
  runtime: {{
    sendNativeMessage: (appId, msg, cb) => {{
      cbCalls.push({{ appId, msg }});
      setTimeout(() => cb({{ id: msg.id, ok: true }}), 5);
    }},
  }},
}});
const cbReply = await cbClient.request("ping", {{}}, 500);
assert.equal(cbReply.ok, true);
assert.equal(cbCalls.length, 1);
assert.equal(cbCalls[0].appId, "org.solenapp.solen");

const timeoutClient = new NativeBridgeClient({{
  browser: "safari",
  runtime: {{
    sendNativeMessage: () => new Promise(() => {{}}),
  }},
}});
await assert.rejects(() => timeoutClient.request("ping", {{}}, 30), /timed out/);

// 6. 加载真实 background.js：确认缺失 downloads 且 webRequest 抛异常时零崩溃，首开即含去重后的待授权请求
await import("{background_url}");
await new Promise((r) => setTimeout(r, 30));

assert.equal(menuCreated.length, 2);
assert.ok(
  nativeCalls.some(
    (c) =>
      c.appId === "app.solen.desktop.safari" &&
      c.payload.type === "hello" &&
      c.payload.browser === "safari",
  ),
);
assert.equal(runtimeMessageListeners.length, 1);

const popupState = await new Promise((resolve) => {{
  runtimeMessageListeners[0](
    {{ type: "popup_state" }},
    {{ id: "solen-safari-ext", url: popupUrl }},
    resolve,
  );
}});
assert.equal(popupState.ok, true);
assert.equal(popupState.browser, "safari");
assert.equal(popupState.capabilities.autoTakeoverSupported, false);
assert.equal(popupState.capabilities.webRequestSupported, false);
assert.equal(popupState.host.appRunning, true);
assert.equal(popupState.cookieAuth, undefined);
await new Promise((r) => setTimeout(r, 40));
const safariCookieDeliver = nativeCalls.find(
  (c) => c.payload.type === "site_cookies_result" && c.payload.requestId === "req-1",
);
assert.ok(safariCookieDeliver);
assert.equal(safariCookieDeliver.payload.status, "granted");
assert.ok(safariCookieDeliver.payload.cookieHeader.includes("sid=normal-secret"));

// 7. 普通窗口（persistent-1）下载携带普通窗口 Cookie；私密窗口（无匹配私密 Store）绝不跨 Store 泄漏普通窗口 Cookie
await new Promise((resolve) => {{
  runtimeMessageListeners[0](
    {{
      type: "dom_media",
      pageUrl: "https://video.example.com/watch",
      items: [{{ url: "https://video.example.com/stream.mp4", title: "Sample" }}],
    }},
    {{ tab: {{ id: 1, url: "https://video.example.com/watch", incognito: false }}, frameId: 0 }},
    resolve,
  );
}});
const normalDownload = await new Promise((resolve) => {{
  runtimeMessageListeners[0](
    {{
      type: "overlay_download_media",
      url: "https://video.example.com/stream.mp4",
      filename: "stream.mp4",
    }},
    {{
      tab: {{ id: 1, url: "https://video.example.com/watch", incognito: false }},
      frameId: 0,
      url: "https://video.example.com/watch",
    }},
    resolve,
  );
}});
assert.equal(normalDownload.ok, true);
assert.equal(normalDownload.accepted, true);
const normalReq = nativeCalls.findLast((c) => c.payload.type === "download");
assert.ok(normalReq.payload.headers.some(([k, v]) => k === "Cookie" && v.includes("sid=normal-secret")));

await new Promise((resolve) => {{
  runtimeMessageListeners[0](
    {{
      type: "dom_media",
      pageUrl: "https://video.example.com/private",
      items: [{{ url: "https://video.example.com/priv.mp4", title: "Priv" }}],
    }},
    {{ tab: {{ id: 2, url: "https://video.example.com/private", incognito: true }}, frameId: 0 }},
    resolve,
  );
}});
const privateDownload = await new Promise((resolve) => {{
  runtimeMessageListeners[0](
    {{
      type: "overlay_download_media",
      url: "https://video.example.com/priv.mp4",
      filename: "priv.mp4",
    }},
    {{
      tab: {{ id: 2, url: "https://video.example.com/private", incognito: true }},
      frameId: 0,
      url: "https://video.example.com/private",
    }},
    resolve,
  );
}});
assert.equal(privateDownload.ok, true);
const privateReq = nativeCalls.findLast((c) => c.payload.type === "download");
assert.equal(privateReq.payload.incognito, true);
assert.equal(privateReq.payload.headers.some(([k]) => k.toLowerCase() === "cookie"), false);
"""
    result = subprocess.run(
        [node, "--input-type=module", "-e", script],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, f"Safari 兼容单测失败：{result.stderr}"


def test_takeover_captured_headers_and_scoped_cookies() -> None:
    """验证自动接管复用浏览器真实发送的登录态请求头、CHIPS 分区 Cookie、非 ASCII 过滤与结构化域透传。"""
    node = shutil.which("node")
    assert node is not None, "测试环境需要 Node.js"
    src_dir = Path(__file__).resolve().parents[1] / "src"
    cookies_url = (src_dir / "shared" / "cookies.js").as_uri()
    background_url = (src_dir / "background.js").as_uri()
    script = f"""
import assert from "node:assert/strict";
import {{
  attachScopedCookiesWithinBudget,
  extractSchemefulSite,
  filterMinimalCookiesForUrl,
  matchScopedCookiesToHeader,
  negotiateHostCapabilities,
  sanitizeCapturedCookieHeader,
}} from "{cookies_url}";

// 1. 能力协商识别 scoped_cookies，旧版宿主默认关闭
assert.equal(negotiateHostCapabilities({{ capabilities: ["scoped_cookies"] }}).scopedCookies, true);
assert.equal(negotiateHostCapabilities({{ capabilities: ["site_cookies"] }}).scopedCookies, false);

// 2. 清洗浏览器实发 Cookie：跳过中文非 ASCII / 控制字符 / 空名项，保留有效 ASCII 登录态
assert.equal(
  sanitizeCapturedCookieHeader("sid=abc123; nick=张三; bad\\r=1; =empty; token=xyz=99"),
  "sid=abc123; token=xyz=99",
);

// 3. filterMinimalCookiesForUrl 过滤非 ASCII 值，并按 topLevelSite 精准放行同顶层 CHIPS 分区 Cookie
const nowMs = 1_750_000_000_000;
const chipsFiltered = filterMinimalCookiesForUrl(
  [
    {{
      name: "SESSION",
      value: "ok-1",
      domain: ".example.com",
      hostOnly: false,
      path: "/",
      secure: true,
      session: true,
      storeId: "0",
    }},
    {{
      name: "CN_NICK",
      value: "测试用户",
      domain: ".example.com",
      hostOnly: false,
      path: "/",
      secure: true,
      session: true,
      storeId: "0",
    }},
    {{
      name: "PART_OK",
      value: "chips-1",
      domain: "dl.cdn.example",
      hostOnly: true,
      path: "/",
      secure: true,
      session: true,
      storeId: "0",
      partitionKey: {{ topLevelSite: "https://app.parent.test" }},
    }},
    {{
      name: "PART_OTHER",
      value: "chips-leak",
      domain: "dl.cdn.example",
      hostOnly: true,
      path: "/",
      secure: true,
      session: true,
      storeId: "0",
      partitionKey: {{ topLevelSite: "https://evil.other.test" }},
    }},
  ],
  "https://dl.cdn.example/files/pack.zip",
  {{ nowMs, topLevelSite: "https://app.parent.test/page" }},
);
assert.deepEqual(
  chipsFiltered.cookies.map((c) => c.name),
  ["PART_OK"],
);
// 协议混淆防御：HTTP 顶层站点绝不能命中 HTTPS 分区 Cookie；公共后缀自身 fail-closed
assert.equal(extractSchemefulSite("https://sub.parent.test:8443/p"), "https://parent.test");
assert.equal(extractSchemefulSite("https://github.io/file"), "");
const schemeConfusion = filterMinimalCookiesForUrl(
  [
    {{
      name: "PART_HTTPS",
      value: "chips-https",
      domain: "dl.cdn.example",
      hostOnly: true,
      path: "/",
      secure: true,
      session: true,
      storeId: "0",
      partitionKey: {{ topLevelSite: "https://app.parent.test" }},
    }},
  ],
  "https://dl.cdn.example/files/pack.zip",
  {{ nowMs, topLevelSite: "http://app.parent.test/page" }},
);
assert.deepEqual(schemeConfusion.cookies, []);
const pslFailClosed = filterMinimalCookiesForUrl(
  [
    {{
      name: "PART_EVIL",
      value: "leak",
      domain: "github.io",
      hostOnly: true,
      path: "/",
      secure: true,
      session: true,
      storeId: "0",
      partitionKey: {{ topLevelSite: "https://evil.test" }},
    }},
  ],
  "https://github.io/file.zip",
  {{ nowMs }},
);
assert.deepEqual(pslFailClosed.cookies, []);

// 同名同值冲突按实发频次上限与最窄域优先（host-only > 宽域），不放大 Cookie 作用域
const narrowed = matchScopedCookiesToHeader(
  [
    {{
      name: "sid",
      value: "dup",
      domain: ".cdn.example",
      path: "/",
      secure: true,
      session: true,
      expirationDate: null,
    }},
    {{
      name: "sid",
      value: "dup",
      domain: "dl.cdn.example",
      path: "/",
      secure: true,
      session: true,
      expirationDate: null,
    }},
  ],
  "sid=dup",
);
assert.equal(narrowed.length, 1);
assert.equal(narrowed[0].domain, "dl.cdn.example");

// 4. matchScopedCookiesToHeader 仅保留实发 Cookie 的结构化元信息，attachScopedCookiesWithinBudget 尊重能力与帧预算
const matchedScoped = matchScopedCookiesToHeader(
  [
    {{
      name: "sid",
      value: "abc",
      domain: ".example.com",
      path: "/",
      secure: true,
      session: true,
      expirationDate: null,
    }},
    {{
      name: "unsent",
      value: "no",
      domain: ".example.com",
      path: "/",
      secure: true,
      session: true,
      expirationDate: null,
    }},
  ],
  "sid=abc; extra=1",
);
assert.deepEqual(matchedScoped.map((c) => c.name), ["sid"]);
const attached = attachScopedCookiesWithinBudget(
  {{ url: "https://dl.example.com/a.zip" }},
  matchedScoped,
  {{ scopedCookies: true }},
);
assert.equal(attached.cookies.length, 1);
assert.equal(attached.cookies[0].domain, ".example.com");
const omittedOldHost = attachScopedCookiesWithinBudget(
  {{ url: "https://dl.example.com/a.zip" }},
  matchedScoped,
  {{ scopedCookies: false }},
);
assert.equal("cookies" in omittedOldHost, false);
const omittedBudget = attachScopedCookiesWithinBudget(
  {{ url: "https://dl.example.com/a.zip" }},
  matchedScoped,
  {{ scopedCookies: true }},
  64,
);
assert.equal("cookies" in omittedBudget, false);

// 5. 模拟真实 background.js 自动接管：验证 extraHeaders 捕获的 Cookie / Basic Auth / Referer 与 scoped_cookies 透传
const nativeCalls = [];
let beforeReqListener = null;
let beforeSendListener = null;
let beforeSendExtraSpec = null;
let headersRecvListener = null;
let determineListener = null;
let hostCaps = ["choose_video", "site_cookies", "scoped_cookies"];

globalThis.chrome = {{
  runtime: {{
    id: "pmollacndcnpihhfnhlmakahlehhinhg",
    lastError: null,
    getURL: (p) => `chrome-extension://pmollacndcnpihhfnhlmakahlehhinhg/${{p}}`,
    onInstalled: {{ addListener: () => {{}} }},
    onStartup: {{ addListener: () => {{}} }},
    onMessage: {{ addListener: () => {{}} }},
    connectNative: () => {{
      let onMsg = null;
      return {{
        onMessage: {{ addListener: (fn) => {{ onMsg = fn; }} }},
        onDisconnect: {{ addListener: () => {{}} }},
        disconnect: () => {{}},
        postMessage: (msg) => {{
          nativeCalls.push(msg);
          queueMicrotask(() => {{
            if (msg.type === "hello") {{
              onMsg({{
                id: msg.id,
                ok: true,
                connected: true,
                appRunning: true,
                hostVersion: "0.9.0",
                minExtensionVersion: "0.7.1",
                protocolVersion: 2,
                capabilities: hostCaps,
                rules: {{
                  autoTakeover: true,
                  minSizeBytes: 1000,
                  extensions: ["zip"],
                  excludedSites: [],
                }},
              }});
            }} else if (msg.type === "download") {{
              onMsg({{ id: msg.id, ok: true, accepted: true, appRunning: true, taskId: 42 }});
            }}
          }});
        }},
      }};
    }},
  }},
  tabs: {{
    onCreated: {{ addListener: () => {{}} }},
    onRemoved: {{ addListener: () => {{}} }},
    onUpdated: {{ addListener: () => {{}} }},
    get: (id, cb) => cb({{ id, url: "http://intranet.example.local/list", title: "Intranet", incognito: false }}),
    query: (_q, cb) => cb([{{ id: 10, url: "http://intranet.example.local/list", incognito: false }}]),
    sendMessage: (_id, _m, _o, cb) => cb?.(null),
  }},
  cookies: {{
    getAllCookieStores: (cb) => cb([{{ id: "0", tabIds: [10], incognito: false }}]),
    getAll: (query, cb) => {{
      if (query.partitionKey) return cb([]);
      cb([
        {{
          name: "SID",
          value: "strict-session-1",
          domain: ".example.local",
          hostOnly: false,
          path: "/",
          secure: false,
          sameSite: "strict",
          session: true,
          storeId: "0",
        }},
        {{
          name: "CN_NAME",
          value: "张三",
          domain: ".example.local",
          hostOnly: false,
          path: "/",
          secure: false,
          sameSite: "lax",
          session: true,
          storeId: "0",
        }},
      ]);
    }},
  }},
  downloads: {{
    onDeterminingFilename: {{ addListener: (fn) => {{ determineListener = fn; }} }},
    cancel: (_id, cb) => cb(),
    erase: (_q, cb) => cb([]),
  }},
  webRequest: {{
    onBeforeRequest: {{ addListener: (fn) => {{ beforeReqListener = fn; }} }},
    onBeforeSendHeaders: {{
      addListener: (fn, _filter, spec) => {{
        beforeSendListener = fn;
        beforeSendExtraSpec = spec;
      }},
    }},
    onHeadersReceived: {{ addListener: (fn) => {{ headersRecvListener = fn; }} }},
    onErrorOccurred: {{ addListener: () => {{}} }},
  }},
  contextMenus: {{
    removeAll: (cb) => cb?.(),
    create: () => {{}},
    onClicked: {{ addListener: () => {{}} }},
  }},
  storage: {{
    local: {{
      get: (_k, cb) => cb({{}}),
      set: (_v, cb) => cb?.(),
    }},
  }},
  i18n: {{ getMessage: () => "" }},
}};

await import("{background_url}");
await new Promise((r) => setTimeout(r, 30));

// 验证 Chromium 启用了 extraHeaders
assert.deepEqual(beforeSendExtraSpec, ["requestHeaders", "extraHeaders"]);

// 模拟 rel="noopener noreferrer" + HTTP Basic Auth + SameSite=Strict Cookie + 中文杂项 Cookie 自动接管
const now = Date.now();
const dlUrl = "http://dl.example.local/private/archive.zip";
beforeReqListener({{
  requestId: "req-auth-1",
  method: "GET",
  url: dlUrl,
  tabId: 10,
  type: "sub_frame",
  timeStamp: now,
  initiator: "null",
}});
beforeSendListener({{
  requestId: "req-auth-1",
  method: "GET",
  url: dlUrl,
  tabId: 10,
  frameId: 2,
  type: "sub_frame",
  requestHeaders: [
    {{ name: "Cookie", value: "SID=strict-session-1; CN_NAME=张三" }},
    {{ name: "Authorization", value: "Basic dXNlcjpwYXNz" }},
    {{ name: "Referer", value: "http://intranet.example.local/list" }},
  ],
}});
headersRecvListener({{
  requestId: "req-auth-1",
  method: "GET",
  url: dlUrl,
  tabId: 10,
  frameId: 2,
  type: "sub_frame",
  statusCode: 200,
  timeStamp: now + 10,
  responseHeaders: [
    {{ name: "Content-Type", value: "application/zip" }},
    {{ name: "Content-Length", value: "5000000" }},
  ],
}});

await new Promise((resolve) => {{
  determineListener(
    {{
      id: 101,
      url: dlUrl,
      finalUrl: dlUrl,
      filename: "archive.zip",
      referrer: "",
      state: "in_progress",
      paused: false,
      incognito: false,
      fileSize: 5000000,
      startTime: new Date(now + 20).toISOString(),
    }},
    resolve,
  );
}});

const dlMsg = nativeCalls.findLast((m) => m.type === "download");
assert.ok(dlMsg, "应触发自动接管");
const headerMap = Object.fromEntries(dlMsg.headers.map(([k, v]) => [k.toLowerCase(), v]));
assert.equal(headerMap["cookie"], "SID=strict-session-1");
assert.equal(headerMap["authorization"], "Basic dXNlcjpwYXNz");
assert.equal(headerMap["referer"], "http://intranet.example.local/list");
assert.equal(dlMsg.pageUrl, "http://intranet.example.local/list");
assert.ok(Array.isArray(dlMsg.cookies) && dlMsg.cookies.length === 1);
assert.equal(dlMsg.cookies[0].domain, ".example.local");
assert.equal(dlMsg.cookies[0].name, "SID");

// 兼容旧版宿主（未宣告 scoped_cookies）：自动省略 cookies 字段但仍保留完整 Cookie 与 Authorization 头
hostCaps = ["choose_video", "site_cookies"];
const now2 = Date.now() + 100;
const dlUrl2 = "http://dl.example.local/private/archive2.zip";
beforeReqListener({{
  requestId: "req-auth-2",
  method: "GET",
  url: dlUrl2,
  tabId: 10,
  type: "main_frame",
  timeStamp: now2,
}});
beforeSendListener({{
  requestId: "req-auth-2",
  method: "GET",
  url: dlUrl2,
  tabId: 10,
  frameId: 0,
  type: "main_frame",
  requestHeaders: [
    {{ name: "Cookie", value: "SID=strict-session-1" }},
    {{ name: "Authorization", value: "Basic dXNlcjpwYXNz" }},
  ],
}});
headersRecvListener({{
  requestId: "req-auth-2",
  method: "GET",
  url: dlUrl2,
  tabId: 10,
  frameId: 0,
  type: "main_frame",
  statusCode: 200,
  timeStamp: now2 + 10,
  responseHeaders: [
    {{ name: "Content-Type", value: "application/zip" }},
    {{ name: "Content-Length", value: "5000000" }},
  ],
}});
await new Promise((resolve) => {{
  determineListener(
    {{
      id: 102,
      url: dlUrl2,
      finalUrl: dlUrl2,
      filename: "archive2.zip",
      referrer: "",
      state: "in_progress",
      paused: false,
      incognito: false,
      fileSize: 5000000,
      startTime: new Date(now2 + 20).toISOString(),
    }},
    resolve,
  );
}});
const dlMsgOld = nativeCalls.findLast((m) => m.type === "download");
assert.equal(dlMsgOld.url, dlUrl2);
assert.equal("cookies" in dlMsgOld, false);
const oldHeaderMap = Object.fromEntries(dlMsgOld.headers.map(([k, v]) => [k.toLowerCase(), v]));
assert.equal(oldHeaderMap["cookie"], "SID=strict-session-1");
assert.equal(oldHeaderMap["authorization"], "Basic dXNlcjpwYXNz");

// 6. 跨站 sub_frame 浏览器权威拒发 Cookie（捕获空 Cookie）时，绝不回退 cookies.getAll 补发 Lax/Strict Cookie
hostCaps = ["choose_video", "site_cookies", "scoped_cookies"];
const now3 = Date.now() + 200;
const dlUrl3 = "http://dl.example.local/private/empty-cookie.zip";
beforeReqListener({{
  requestId: "req-auth-empty",
  method: "GET",
  url: dlUrl3,
  tabId: 10,
  type: "sub_frame",
  timeStamp: now3,
  initiator: "null",
}});
beforeSendListener({{
  requestId: "req-auth-empty",
  method: "GET",
  url: dlUrl3,
  tabId: 10,
  frameId: 3,
  type: "sub_frame",
  requestHeaders: [],
}});
headersRecvListener({{
  requestId: "req-auth-empty",
  method: "GET",
  url: dlUrl3,
  tabId: 10,
  frameId: 3,
  type: "sub_frame",
  statusCode: 200,
  timeStamp: now3 + 10,
  responseHeaders: [
    {{ name: "Content-Type", value: "application/zip" }},
    {{ name: "Content-Length", value: "5000000" }},
  ],
}});
await new Promise((resolve) => {{
  determineListener(
    {{
      id: 103,
      url: dlUrl3,
      finalUrl: dlUrl3,
      filename: "empty-cookie.zip",
      referrer: "",
      state: "in_progress",
      paused: false,
      incognito: false,
      fileSize: 5000000,
      startTime: new Date(now3 + 20).toISOString(),
    }},
    resolve,
  );
}});
const dlMsgEmpty = nativeCalls.findLast((m) => m.type === "download");
assert.equal(dlMsgEmpty.url, dlUrl3);
assert.equal(dlMsgEmpty.headers.some(([k]) => k.toLowerCase() === "cookie"), false);
assert.equal("cookies" in dlMsgEmpty, false);
"""
    result = subprocess.run(
        [node, "--input-type=module", "-e", script],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, f"自动接管登录态单测失败：{result.stderr}"
