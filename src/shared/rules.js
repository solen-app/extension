// 接管与放行判定纯函数（可在浏览器与 Node.js 测试中共同运行）。

import { METHOD_CACHE_TTL_MS } from "./constants.js";

/**
 * 规范化主机名（小写、去掉尾点）。
 * @param {string} host
 * @returns {string}
 */
export function normalizeHost(host) {
  return String(host || "").trim().replace(/\.+$/, "").toLowerCase();
}

/**
 * 从 URL 提取主机名；非法或非 http(s) URL 返回空串。
 * @param {string} rawUrl
 * @returns {string}
 */
export function extractHttpHost(rawUrl) {
  try {
    const parsed = new URL(rawUrl);
    if (parsed.protocol !== "http:" && parsed.protocol !== "https:") {
      return "";
    }
    return normalizeHost(parsed.hostname);
  } catch {
    return "";
  }
}

/**
 * 判断站点主机是否命中「不接管的网站」列表（支持子域名匹配：example.com 匹配 sub.example.com）。
 * @param {string} host
 * @param {string[]} excludedSites
 * @returns {boolean}
 */
export function isSiteExcluded(host, excludedSites) {
  const normalized = normalizeHost(host);
  if (!normalized || !Array.isArray(excludedSites)) {
    return false;
  }
  for (const raw of excludedSites) {
    const pattern = normalizeHost(raw);
    if (!pattern) {
      continue;
    }
    if (normalized === pattern || normalized.endsWith(`.${pattern}`)) {
      return true;
    }
  }
  return false;
}

/**
 * 从文件名或 URL 路径提取小写扩展名（不含点）。
 * @param {string} filename
 * @param {string} rawUrl
 * @returns {string}
 */
export function extractExtension(filename, rawUrl) {
  const fromName = extractExtFromName(filename);
  if (fromName) {
    return fromName;
  }
  try {
    const parsed = new URL(rawUrl);
    const segments = parsed.pathname.split("/").filter(Boolean);
    if (segments.length > 0) {
      const last = decodeURIComponent(segments[segments.length - 1]);
      return extractExtFromName(last);
    }
  } catch {
    // 忽略无法解析的 URL
  }
  return "";
}

/**
 * @param {string} name
 * @returns {string}
 */
function extractExtFromName(name) {
  const base = String(name || "").trim().split(/[\\/]/).pop() || "";
  const dot = base.lastIndexOf(".");
  if (dot <= 0 || dot === base.length - 1) {
    return "";
  }
  const ext = base.slice(dot + 1).toLowerCase();
  return /^[a-z0-9+_-]{1,16}$/.test(ext) ? ext : "";
}

/**
 * 判断 Cookie Store ID 是否属于无痕/私密浏览上下文。
 * - Firefox 固定为 `"firefox-private"`（严禁把 `"firefox-default"` 或 Multi-Account Containers 的 `"firefox-container-*"` 当作私密 Store）；
 * - Safari 仅将明确带有私密特征（`private` / `incognito` / `ephemeral`）的 Store ID 判为私密，
 *   避免将 `"default"` / `"persistent-*"` 普通 Store 误判为私密 Store；
 * - Chromium 默认普通 Store 为 `"0"`，无痕窗口使用独立的非 `"0"` Store。
 * @param {string | null | undefined} storeId
 * @param {string} [browser]
 * @returns {boolean}
 */
export function isPrivateCookieStore(storeId, browser = "") {
  if (typeof storeId !== "string" || !storeId) {
    return false;
  }
  const kind = String(browser || "").toLowerCase();
  if (kind === "safari") {
    return /(?:private|incognito|ephemeral)/i.test(storeId);
  }
  if (storeId === "firefox-private") {
    return true;
  }
  if (storeId === "0" || storeId === "firefox-default" || storeId.startsWith("firefox-container-")) {
    return false;
  }
  return !storeId.startsWith("firefox-");
}

const REDIRECT_STATUS_CODES = new Set([301, 302, 303, 307, 308]);
const REDIRECT_HANDOFF_TTL_MS = 3_000;

/**
 * 去除 URL 末尾 fragment（`#...`），用于文档页地址与 DownloadItem.url 对齐比较。
 * @param {string | null | undefined} rawUrl
 * @returns {string}
 */
function stripUrlHash(rawUrl) {
  const s = String(rawUrl || "").trim();
  if (!s) return "";
  const hashIdx = s.indexOf("#");
  return hashIdx >= 0 ? s.slice(0, hashIdx) : s;
}

/**
 * 提取 http(s) URL 的规范化 origin，非法或非 http(s) 返回空串。
 * @param {string} rawUrl
 * @returns {string}
 */
function extractHttpOrigin(rawUrl) {
  try {
    const parsed = new URL(rawUrl);
    if (parsed.protocol !== "http:" && parsed.protocol !== "https:") {
      return "";
    }
    return parsed.origin;
  } catch {
    return "";
  }
}

/**
 * 基于当前请求地址解析 HTTP 3xx Location 目标，仅接受 http/https 并移除 fragment。
 * 无法解析或非 http/https 时返回空串。
 * @param {string} baseUrl
 * @param {string | null | undefined} locationHeader
 * @returns {string}
 */
export function resolveRedirectUrl(baseUrl, locationHeader) {
  const raw = String(locationHeader || "").trim();
  if (!raw) return "";
  try {
    const parsed = new URL(raw, baseUrl);
    if (parsed.protocol !== "http:" && parsed.protocol !== "https:") {
      return "";
    }
    parsed.hash = "";
    return parsed.href;
  } catch {
    return "";
  }
}

/**
 * webRequest 在同源重定向链内保持 requestId 不变，但 Chromium 在同源 `<a download>`
 * 触发跨源 3xx 重定向时会中止原 `other` 请求并分配新 `main_frame` requestId 继续导航下载。
 * 仅在同标签页、同 Cookie Store、跨源、短时间窗且无歧义前提下衔接全链路状态，
 * 原 requestId 保留不可逆占位并在发生并发冲突时双向 fail-closed。
 * 只接管可唯一匹配到成功响应、且全链路均为 GET 的下载。
 */
export class DownloadRequests {
  byId = new Map();

  // 仅新请求可以消费一次临时放行，同链重定向与跨 requestId 衔接沿用首跳决定。
  // 发生跨 requestId 接力时返回前驱 requestId，供调用方同步挂起下载关联；否则返回 null。
  observe(
    {
      requestId,
      method,
      url,
      tabId,
      type,
      statusCode,
      timeStamp,
      sizeBytes,
      cookieStoreId,
      initiator,
      originUrl,
      redirectUrl,
    },
    now = Date.now(),
    identify,
  ) {
    if (!requestId || !["main_frame", "sub_frame", "other"].includes(type)) return null;
    const prior = this.byId.get(requestId);
    let transferredConflict = false;
    if (prior?.transferredTo) {
      // 原 requestId 实际未中止却已转出，说明发生并发抢占：双向 fail-closed 放行给浏览器。
      transferredConflict = true;
      const stolen = this.byId.get(prior.transferredTo);
      if (stolen) {
        stolen.get = false;
        stolen.redirectUrl = "";
        stolen.redirectAt = 0;
      }
      prior.transferredTo = "";
    }
    let predecessor = null;
    let ambiguousPredecessor = false;
    if (!prior && statusCode === undefined && tabId >= 0 && type === "main_frame") {
      const storeKey = cookieStoreId ?? "";
      const targetOrigin = extractHttpOrigin(url);
      const matched = [];
      for (const candidate of this.byId.values()) {
        if (candidate.type !== "other") continue;
        if (!candidate.redirectUrl || candidate.redirectUrl !== url) continue;
        if (now - candidate.redirectAt > REDIRECT_HANDOFF_TTL_MS) continue;
        if (candidate.tabId !== tabId) continue;
        if (candidate.responded || candidate.downloadId !== undefined || candidate.transferredTo) continue;
        if ((candidate.cookieStoreId ?? "") !== storeKey) continue;
        const srcOrigin = extractHttpOrigin(candidate.url);
        if (!srcOrigin || !targetOrigin || srcOrigin === targetOrigin) continue;
        matched.push(candidate);
      }
      if (matched.length === 1) {
        predecessor = matched[0];
        predecessor.redirectUrl = "";
        predecessor.redirectAt = 0;
        predecessor.transferredTo = requestId;
      } else if (matched.length > 1) {
        // 保留冲突前驱在短窗口内的 redirectUrl，使同批后续到达的 main_frame 同样命中歧义并 fail-closed。
        ambiguousPredecessor = true;
      }
    }
    const base = prior ?? predecessor;
    const hosts = new Set(base?.hosts ?? []);
    hosts.add(extractHttpHost(url));
    const isHttps = String(url || "").trim().toLowerCase().startsWith("https:");
    const rawInitiator = String(initiator || originUrl || "").trim();
    const isOpaqueWebOrigin =
      rawInitiator === "null" || /^(?:moz-nullprincipal|data|blob):/i.test(rawInitiator);
    const webInitiator = extractHttpHost(rawInitiator)
      ? rawInitiator
      : isOpaqueWebOrigin
        ? "null"
        : "";
    const sawRedirect = Boolean(base?.sawRedirect) || REDIRECT_STATUS_CODES.has(statusCode);
    const nextRedirectUrl =
      !ambiguousPredecessor && !transferredConflict && REDIRECT_STATUS_CODES.has(statusCode)
        ? resolveRedirectUrl(url, redirectUrl)
        : "";
    const effectiveGet =
      !ambiguousPredecessor &&
      !transferredConflict &&
      method === "GET" &&
      (prior ? prior.get : statusCode === undefined && (!predecessor || predecessor.get));
    this.byId.set(requestId, {
      hosts,
      requestId,
      type,
      origin: ambiguousPredecessor ? null : base ? base.origin : identify?.(),
      initiator: prior ? prior.initiator : predecessor ? predecessor.initiator || webInitiator : webInitiator,
      cookieStoreId: base ? base.cookieStoreId : cookieStoreId,
      initial: base?.initial ?? url,
      sawHttps: Boolean(base?.sawHttps) || isHttps,
      sawRedirect,
      started: base ? base.started : Math.floor(timeStamp),
      sizeBytes,
      url,
      tabId: base?.tabId ?? tabId,
      get: effectiveGet,
      responded: statusCode >= 200 && statusCode < 300,
      redirectUrl: nextRedirectUrl,
      redirectAt: nextRedirectUrl ? now : 0,
      transferredTo: "",
      at: now,
    });
    if (this.byId.size > 512) this.prune(now);
    return predecessor ? predecessor.requestId : null;
  }

  clearRedirectTarget(requestId) {
    const request = this.byId.get(requestId);
    if (request) {
      request.redirectUrl = "";
      request.redirectAt = 0;
    }
  }

  invalidateTabRedirects(tabId) {
    if (typeof tabId !== "number" || tabId < 0) return;
    for (const request of this.byId.values()) {
      if (request.tabId === tabId) {
        request.redirectUrl = "";
        request.redirectAt = 0;
      }
    }
  }

  prune(now) {
    for (const [key, request] of this.byId) {
      if (now - request.at > METHOD_CACHE_TTL_MS) this.byId.delete(key);
    }
  }

  // undefined 表示尚未观察到请求，null 表示已排除交接。歧义和非 GET 不可在记录过期后重新匹配。
  candidate(item, now = Date.now(), resolveTabPageUrl = null) {
    this.prune(now);
    if (item.method && item.method !== "GET") return null;
    const itemStart = Date.parse(item.startTime);
    let match;
    for (const request of this.byId.values()) {
      if (request.transferredTo && !request.responded) continue;
      if (request.downloadId !== undefined && request.downloadId !== item.id) continue;
      if (item.finalUrl) {
        if (request.initial !== item.url || request.url !== item.finalUrl) continue;
      } else if (request.initial !== item.url && request.url !== item.url) {
        continue;
      }
      if (request.started > itemStart) {
        if (!request.get) return null;
        continue;
      }
      if (match || !request.get || request.tabId < 0) return null;
      match = request;
    }
    if (match || !item.finalUrl || item.url === item.finalUrl) {
      return match;
    }

    // Chromium 对页面通过 window.location.href / <meta http-equiv="refresh"> 发起的客户端跳转下载，
    // 会将前驱文档页 URL 写入 DownloadItem.url、实际下载最终地址写入 DownloadItem.finalUrl；
    // 两者在 webRequest 中属于独立请求。仅在不存在同起点服务端 3xx 前驱、finalUrl 唯一无歧义且全链路 GET，
    // 并验证 item.url 确实为同一标签页同 Cookie Store 的已响应文档页（或同源活跃文档）时才衔接。
    const itemPageUrl = stripUrlHash(item.url);
    const itemPageOrigin = extractHttpOrigin(itemPageUrl);
    if (!itemPageOrigin) return undefined;

    for (const request of this.byId.values()) {
      if (request.transferredTo && !request.responded) continue;
      if (request.downloadId !== undefined && request.downloadId !== item.id) continue;
      if (stripUrlHash(request.initial) !== itemPageUrl) continue;
      if (request.started > itemStart) {
        if (!request.get) return null;
        continue;
      }
      const isSelfLandingDocument =
        request.responded &&
        (request.type === "main_frame" || request.type === "sub_frame") &&
        stripUrlHash(request.url) === itemPageUrl;
      if (!isSelfLandingDocument && (request.sawRedirect || !request.responded)) {
        return null;
      }
    }

    let finalMatch;
    for (const request of this.byId.values()) {
      if (request.transferredTo && !request.responded) continue;
      if (request.downloadId !== undefined && request.downloadId !== item.id) continue;
      if (request.url !== item.finalUrl) continue;
      if (request.started > itemStart) {
        if (!request.get) return null;
        continue;
      }
      if (finalMatch || !request.get || request.tabId < 0) return null;
      finalMatch = request;
    }
    if (!finalMatch) return undefined;

    const storeKey = finalMatch.cookieStoreId ?? "";
    let matchedPageReq = null;
    for (const pageReq of this.byId.values()) {
      if (!pageReq.responded) continue;
      if (pageReq.type !== "main_frame" && pageReq.type !== "sub_frame") continue;
      if (pageReq.tabId !== finalMatch.tabId) continue;
      if ((pageReq.cookieStoreId ?? "") !== storeKey) continue;
      if (pageReq.started > finalMatch.started) continue;
      if (stripUrlHash(pageReq.url) === itemPageUrl) {
        if (!matchedPageReq || pageReq.started >= matchedPageReq.started) {
          matchedPageReq = pageReq;
        }
      }
    }
    let hasClientRedirectPage = Boolean(matchedPageReq);
    if (!hasClientRedirectPage && typeof resolveTabPageUrl === "function") {
      const activePageUrl = stripUrlHash(resolveTabPageUrl(finalMatch.tabId));
      const initOrigin = extractHttpOrigin(finalMatch.initiator);
      if (activePageUrl === itemPageUrl && (!finalMatch.initiator || initOrigin === itemPageOrigin)) {
        hasClientRedirectPage = true;
      }
    }
    if (!hasClientRedirectPage) return null;
    finalMatch.clientRedirectFrom = matchedPageReq;
    return finalMatch;
  }

  match(item, now = Date.now(), resolveTabPageUrl = null) {
    const request = this.candidate(item, now, resolveTabPageUrl);
    if (!request?.responded) return null;
    request.downloadId = item.id;
    return request;
  }
}

export function validRules(rules) {
  const strings = (items) => Array.isArray(items) && items.every((item) => typeof item === "string" && item.trim());
  return typeof rules?.autoTakeover === "boolean"
    && Number.isSafeInteger(rules.minSizeBytes) && rules.minSizeBytes >= 0
    && strings(rules.extensions) && strings(rules.excludedSites);
}

/**
 * 综合判定是否应自动接管一次浏览器下载。
 *
 * 严格遵循零丢单与安全红线：
 * - 仅接管幂等 GET 请求（POST / PUT 等一律放行给浏览器）；
 * - 仅接管 http / https 协议；
 * - 按住 Option / Alt 时放行给浏览器；
 * - 主程序未连接或总开关关闭时放行；
 * - 排除站点命中（来源页或下载地址）时放行；
 * - 已知大小小于 minSizeBytes 时放行；
 * - 扩展名列表非空且不匹配时放行。
 *
 * @param {{
 *   url: string,
 *   referrer?: string,
 *   filename?: string,
 *   fileSize?: number,
 *   method?: string,
 *   altBypass?: boolean,
 *   appRunning?: boolean,
 *   rules?: object,
 *   hosts?: Set<string>,
 * }} candidate
 * @returns {{ takeover: boolean, reason: string }}
 */
export function shouldAutoTakeover(candidate) {
  if (!candidate || !candidate.appRunning) {
    return { takeover: false, reason: "app-not-running" };
  }
  const rules = candidate.rules;
  if (!validRules(rules)) return { takeover: false, reason: "invalid-rules" };
  if (!rules.autoTakeover) {
    return { takeover: false, reason: "takeover-disabled" };
  }
  if (candidate.altBypass) {
    return { takeover: false, reason: "modifier-bypass" };
  }
  const method = String(candidate.method || "").trim().toUpperCase();
  if (!method) {
    return { takeover: false, reason: "unknown-method" };
  }
  if (method !== "GET") {
    return { takeover: false, reason: "non-get" };
  }
  const downloadHost = extractHttpHost(candidate.url);
  if (!downloadHost) {
    return { takeover: false, reason: "unsupported-scheme" };
  }
  const referrerHost = extractHttpHost(candidate.referrer || "");
  if (
    isSiteExcluded(downloadHost, rules.excludedSites) ||
    Array.from(candidate.hosts ?? []).some((host) => isSiteExcluded(host, rules.excludedSites)) ||
    (referrerHost && isSiteExcluded(referrerHost, rules.excludedSites))
  ) {
    return { takeover: false, reason: "site-excluded" };
  }
  const minSize = rules.minSizeBytes;
  const fileSize = Number(candidate.fileSize);
  if (minSize > 0 && Number.isFinite(fileSize) && fileSize > 0 && fileSize < minSize) {
    return { takeover: false, reason: "below-min-size" };
  }
  const allowedExts = rules.extensions.map((e) => e.trim().replace(/^\./, "").toLowerCase());
  if (allowedExts.length > 0) {
    const ext = extractExtension(candidate.filename || "", candidate.url);
    if (!ext || !allowedExts.includes(ext)) {
      return { takeover: false, reason: "extension-filtered" };
    }
  }
  return { takeover: true, reason: "matched" };
}
