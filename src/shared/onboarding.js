// 未安装 / 未启动桌面端的四态诊断判定与官网直达链接生成纯函数。
//
// 五类未就绪状态（加正常就绪态 "ready"）：
// 1. "not_installed"：尚未安装桌面端（提供对应系统官网直达安装包与下载页入口）；
// 2. "host_forbidden"：本机已注册桌面端 Native Messaging 宿主，但当前扩展 ID 未在宿主白名单中；
// 3. "app_not_running"：桌面端已安装并注册 Native Messaging，但主实例未运行；
// 4. "windows_portable_unregistered"：Windows 便携版尚未完成首次宿主注册或移动目录后路径失效；
// 5. "version_outdated"：桌面端版本或浏览器扩展版本低于最低兼容线。

import {
  EXTENSION_VERSION,
  MIN_EXTENSION_VERSION,
  MIN_HOST_VERSION,
  OFFICIAL_SITE_ORIGIN,
} from "./constants.js";

/**
 * 解析三段语义化版本号（允许带 `-prerelease` / `+build` 后缀），与主仓 `browser.rs` 规则一致。
 *
 * @param {string | null | undefined} raw
 * @returns {[number, number, number] | null}
 */
export function parseSemverTriple(raw) {
  if (typeof raw !== "string") {
    return null;
  }
  const core = raw.trim().split(/[-+]/)[0];
  if (!core) {
    return null;
  }
  const parts = core.split(".");
  if (parts.length < 2 || parts.length > 3) {
    return null;
  }
  const major = Number(parts[0]);
  const minor = Number(parts[1]);
  const patch = parts.length === 3 ? Number(parts[2]) : 0;
  if (
    !Number.isInteger(major) ||
    !Number.isInteger(minor) ||
    !Number.isInteger(patch) ||
    major < 0 ||
    minor < 0 ||
    patch < 0 ||
    !/^\d+$/.test(parts[0]) ||
    !/^\d+$/.test(parts[1]) ||
    (parts.length === 3 && !/^\d+$/.test(parts[2]))
  ) {
    return null;
  }
  return [major, minor, patch];
}

/**
 * 格式化展示用版本号标签（带 `v` 前缀；缺失或空白时返回 `"—"`，避免产生 `"vunknown"`）。
 *
 * @param {string | null | undefined} raw
 * @returns {string}
 */
export function formatVersionLabel(raw) {
  if (typeof raw !== "string") {
    return "—";
  }
  const trimmed = raw.trim().replace(/^v/i, "");
  return trimmed ? `v${trimmed}` : "—";
}

/**
 * 判断 `version` 是否低于最低兼容版本 `minimum`（`version` 无法解析时视为过旧）。
 *
 * @param {string | null | undefined} version
 * @param {string | null | undefined} minimum
 * @returns {boolean}
 */
export function isVersionBelowMinimum(version, minimum) {
  const v = parseSemverTriple(version);
  if (!v) {
    return true;
  }
  const min = parseSemverTriple(minimum);
  if (!min) {
    return false;
  }
  for (let i = 0; i < 3; i++) {
    if (v[i] < min[i]) return true;
    if (v[i] > min[i]) return false;
  }
  return false;
}

/**
 * 规范化运行平台标识（`"mac" | "win" | "linux"`）。
 *
 * @param {string | null | undefined} rawPlatform
 * @returns {"mac" | "win" | "linux"}
 */
export function normalizePlatformOs(rawPlatform) {
  const lower = String(rawPlatform || "").trim().toLowerCase();
  if (lower === "win" || lower.includes("win")) {
    return "win";
  }
  if (lower === "mac" || lower.includes("mac") || lower.includes("darwin")) {
    return "mac";
  }
  return "linux";
}

/**
 * 生成严格锁定在 `https://solenapp.org` 官方白名单下的平台下载与扩展升级地址。
 *
 * @param {{
 *   platformOs?: string,
 *   browser?: string,
 *   uiLanguage?: string,
 * }} [params]
 * @returns {{
 *   platformOs: "mac" | "win" | "linux",
 *   downloadPageUrl: string,
 *   directInstallerUrl: string,
 *   portableInstallerUrl: string,
 *   extensionUpdateUrl: string,
 * }}
 */
export function resolveOfficialDownloadUrls(params = {}) {
  const platformOs = normalizePlatformOs(params.platformOs);
  const isZh = /^zh(?:[-_]|$)/i.test(String(params.uiLanguage || "").trim());
  const langPrefix = isZh ? "/zh" : "";
  const installerSlug = platformOs === "mac" ? "macos" : platformOs === "win" ? "windows" : "linux";
  const rawBrowser = String(params.browser || "").toLowerCase();
  const isSafari = rawBrowser === "safari";
  const browserCode = ["chrome", "edge", "firefox"].includes(rawBrowser) ? rawBrowser : "chrome";
  return {
    platformOs,
    downloadPageUrl: `${OFFICIAL_SITE_ORIGIN}${langPrefix}/download`,
    directInstallerUrl: `${OFFICIAL_SITE_ORIGIN}/dl/${installerSlug}`,
    portableInstallerUrl: `${OFFICIAL_SITE_ORIGIN}/dl/windows-portable`,
    extensionUpdateUrl: isSafari
      ? `${OFFICIAL_SITE_ORIGIN}${langPrefix}/download`
      : `${OFFICIAL_SITE_ORIGIN}${langPrefix}/extensions/${browserCode}`,
  };
}

/**
 * 校验外部跳转 URL 是否严格属于官方白名单源 `https://solenapp.org`。
 *
 * @param {string} rawUrl
 * @returns {boolean}
 */
export function isOfficialGuideUrl(rawUrl) {
  try {
    const parsed = new URL(rawUrl);
    return (
      parsed.origin === OFFICIAL_SITE_ORIGIN &&
      parsed.protocol === "https:" &&
      !parsed.username &&
      !parsed.password
    );
  } catch {
    return false;
  }
}

/**
 * 识别浏览器因当前扩展 ID 不在宿主 `allowed_origins` / `allowed_extensions` 白名单而拒绝连接的错误
 * （常见于商店版扩展连接尚未包含商店 ID 的旧版桌面端，或用户手动加载了无 `key` 的 `chromium-store` 包）。
 *
 * @param {string | null | undefined} lastError
 * @returns {boolean}
 */
export function isNativeHostForbiddenError(lastError) {
  const text = String(lastError || "");
  if (!text) return false;
  return /Access to the specified native messaging host is forbidden|native messaging host is forbidden/i.test(
    text,
  );
}

/**
 * 识别 Windows 下 Native Messaging 清单已写入但目标程序路径失效/启动失败的特征
 * （常见于便携版移动目录后未重新在设置中点击注册）。
 *
 * @param {string | null | undefined} lastError
 * @returns {boolean}
 */
export function isWindowsHostStartupFailure(lastError) {
  const text = String(lastError || "");
  if (!text) return false;
  return /Failed to start native messaging host|Access is denied|system cannot find the file|Native host has exited/i.test(
    text,
  );
}

/**
 * 诊断当前桌面端连接状态并返回弹窗引导所需的归一化四态/就绪模型。
 *
 * @param {{
 *   host?: Record<string, any> | null,
 *   extensionVersion?: string,
 *   minHostVersion?: string,
 *   platformOs?: string,
 *   browser?: string,
 *   uiLanguage?: string,
 *   portableMode?: boolean,
 * }} [input]
 * @returns {{
 *   state: "ready" | "not_installed" | "host_forbidden" | "app_not_running" | "windows_portable_unregistered" | "version_outdated",
 *   platformOs: "mac" | "win" | "linux",
 *   outdatedSide: "host" | "extension" | null,
 *   currentVersion: string,
 *   requiredVersion: string,
 *   hostVersion: string,
 *   primaryUrl: string,
 *   directInstallerUrl: string,
 *   downloadPageUrl: string,
 *   canSwitchPortableGuide: boolean,
 * }}
 */
export function diagnoseHostStatus(input = {}) {
  const host = input.host || {};
  const extVer = input.extensionVersion || EXTENSION_VERSION;
  const minHostVer = input.minHostVersion || MIN_HOST_VERSION;
  const urls = resolveOfficialDownloadUrls({
    platformOs: input.platformOs,
    browser: input.browser,
    uiLanguage: input.uiLanguage,
  });
  const hostVer = typeof host.hostVersion === "string" ? host.hostVersion.trim() : "";
  const minExtRequired =
    typeof host.minExtensionVersion === "string" && host.minExtensionVersion.trim()
      ? host.minExtensionVersion.trim()
      : MIN_EXTENSION_VERSION;

  if (host.reachable) {
    if (host.code === "extension-outdated" || isVersionBelowMinimum(extVer, minExtRequired)) {
      return {
        state: "version_outdated",
        platformOs: urls.platformOs,
        outdatedSide: "extension",
        currentVersion: formatVersionLabel(extVer),
        requiredVersion: formatVersionLabel(minExtRequired),
        hostVersion: hostVer,
        primaryUrl: urls.extensionUpdateUrl,
        directInstallerUrl: urls.directInstallerUrl,
        downloadPageUrl: urls.downloadPageUrl,
        canSwitchPortableGuide: false,
      };
    }
    if (host.code === "host-outdated" || isVersionBelowMinimum(hostVer, minHostVer)) {
      return {
        state: "version_outdated",
        platformOs: urls.platformOs,
        outdatedSide: "host",
        currentVersion: formatVersionLabel(hostVer),
        requiredVersion: formatVersionLabel(minHostVer),
        hostVersion: hostVer,
        primaryUrl: urls.downloadPageUrl,
        directInstallerUrl: urls.directInstallerUrl,
        downloadPageUrl: urls.downloadPageUrl,
        canSwitchPortableGuide: false,
      };
    }
    if (host.appRunning) {
      return {
        state: "ready",
        platformOs: urls.platformOs,
        outdatedSide: null,
        currentVersion: formatVersionLabel(extVer),
        requiredVersion: formatVersionLabel(minExtRequired),
        hostVersion: hostVer,
        primaryUrl: "",
        directInstallerUrl: urls.directInstallerUrl,
        downloadPageUrl: urls.downloadPageUrl,
        canSwitchPortableGuide: false,
      };
    }
    return {
      state: "app_not_running",
      platformOs: urls.platformOs,
      outdatedSide: null,
      currentVersion: formatVersionLabel(extVer),
      requiredVersion: formatVersionLabel(minExtRequired),
      hostVersion: hostVer,
      primaryUrl: "",
      directInstallerUrl: urls.directInstallerUrl,
      downloadPageUrl: urls.downloadPageUrl,
      canSwitchPortableGuide: false,
    };
  }

  if (host.code === "host-forbidden" || isNativeHostForbiddenError(host.lastError)) {
    return {
      state: "host_forbidden",
      platformOs: urls.platformOs,
      outdatedSide: null,
      currentVersion: formatVersionLabel(extVer),
      requiredVersion: "v0.7.7",
      hostVersion: "",
      primaryUrl: urls.downloadPageUrl,
      directInstallerUrl: urls.directInstallerUrl,
      downloadPageUrl: urls.downloadPageUrl,
      canSwitchPortableGuide: false,
    };
  }

  const isPortableUnregistered =
    host.code === "windows-portable-unregistered" ||
    (urls.platformOs === "win" &&
      input.portableMode !== false &&
      (input.portableMode === true || isWindowsHostStartupFailure(host.lastError)));
  if (isPortableUnregistered) {
    return {
      state: "windows_portable_unregistered",
      platformOs: urls.platformOs,
      outdatedSide: null,
      currentVersion: extVer,
      requiredVersion: minHostVer,
      hostVersion: "",
      primaryUrl: urls.downloadPageUrl,
      directInstallerUrl: urls.directInstallerUrl,
      downloadPageUrl: urls.downloadPageUrl,
      canSwitchPortableGuide: true,
    };
  }

  return {
    state: "not_installed",
    platformOs: urls.platformOs,
    outdatedSide: null,
    currentVersion: extVer,
    requiredVersion: minHostVer,
    hostVersion: "",
    primaryUrl: urls.downloadPageUrl,
    directInstallerUrl: urls.directInstallerUrl,
    downloadPageUrl: urls.downloadPageUrl,
    canSwitchPortableGuide: urls.platformOs === "win",
  };
}
