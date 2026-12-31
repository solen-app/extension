// 按注册域（eTLD+1）授权向桌面端提供普通窗口站点 Cookie、双向能力协商与流清单透传纯函数。
//
// 安全与隐私硬约束：
// 1. 严格仅查询普通浏览默认 Cookie Store（Chromium "0"、Firefox "firefox-default"），
//    无条件排除无痕 Store（"1"、"firefox-private"）与一切私密/隔离容器（"firefox-container-*"）；
// 2. 首次访问某注册域（eTLD+1，拒绝纯公共后缀自身）须经用户明确确认授权，支持随时查看与一键撤销；
// 3. HTTPS 站点授权严格绑定 https: 目标（严禁向 http: 明文降级回传任何 Cookie，即使 Cookie 未标 Secure），
//    仅回传目标 URL 匹配的最小必要 Cookie，拦截 CRLF 控制字符与跨站分区 Cookie；
// 4. 流清单透传受握手能力协商与 Native Messaging 单帧安全上限（960 KiB < 1 MiB）双重约束。

import {
  CAPABILITY_CHOOSE_VIDEO,
  CAPABILITY_PREFERRED_QUALITY,
  CAPABILITY_SCOPED_COOKIES,
  CAPABILITY_SITE_COOKIES,
  CAPABILITY_STREAM_MANIFEST,
  MAX_INLINE_MANIFEST_BYTES,
} from "./constants.js";
import {
  MAX_BATCH_FRAME_BYTES,
  extractRegistrableSite,
  isHttpsDowngrade,
  isPublicSuffixHost,
  utf8JsonByteLength,
} from "./batch.js";
import { isPrivateCookieStore, normalizeHost } from "./rules.js";

const IPV4_RE = /^(?:\d{1,3}\.){3}\d{1,3}$/;
const HEADER_CONTROL_CHAR_RE = /[\u0000-\u001f\u007f]/;
const VISIBLE_ASCII_COOKIE_VALUE_RE = /^[\t\x20-\x7e]*$/;
const VISIBLE_ASCII_COOKIE_NAME_RE = /^[\x21-\x7e]+$/;

/**
 * 提取 CHIPS 规范定义的 schemeful site（`${protocol}//${eTLD+1}`，localhost/IP 返回 `${protocol}//${hostname}`）。
 * 公共后缀自身、非法 URL 或携带 userinfo 时返回 `""`（fail-closed）。
 *
 * @param {string | null | undefined} rawUrl
 * @returns {string}
 */
export function extractSchemefulSite(rawUrl) {
  const target = parseCookieAuthTarget(String(rawUrl || ""));
  if (!target) {
    return "";
  }
  if (isExactOnlyHost(target.hostname)) {
    return `${target.protocol}//${target.hostname}`;
  }
  if (isPublicSuffixHost(target.hostname)) {
    return "";
  }
  const regSite = extractRegistrableSite(target.hostname);
  if (!regSite || isPublicSuffixHost(regSite)) {
    return "";
  }
  return `${target.protocol}//${regSite}`;
}

/**
 * 解析宿主 `hello` / `ping` 应答中的协议版本与能力集合。
 * 连接旧版桌面端（`<= 0.7.5`）时平滑降级为 v1，不发送任何新协议消息或新扩展字段。
 *
 * @param {Record<string, any> | null | undefined} reply
 * @returns {{
 *   protocolVersion: number,
 *   capabilities: string[],
 *   chooseVideo: boolean,
 *   siteCookies: boolean,
 *   streamManifest: boolean,
 * }}
 */
export function negotiateHostCapabilities(reply) {
  const caps = new Set();
  if (Array.isArray(reply?.capabilities)) {
    for (const raw of reply.capabilities) {
      if (typeof raw === "string" && raw.trim()) {
        caps.add(raw.trim().toLowerCase());
      }
    }
  }
  if (reply?.chooseVideo === true) {
    caps.add(CAPABILITY_CHOOSE_VIDEO);
  }
  if (reply?.siteCookies === true) {
    caps.add(CAPABILITY_SITE_COOKIES);
  }
  if (reply?.streamManifest === true) {
    caps.add(CAPABILITY_STREAM_MANIFEST);
  }
  if (reply?.preferredQuality === true) {
    caps.add(CAPABILITY_PREFERRED_QUALITY);
  }
  if (reply?.scopedCookies === true) {
    caps.add(CAPABILITY_SCOPED_COOKIES);
  }
  const rawProto = Number(reply?.protocolVersion);
  const protocolVersion = Number.isInteger(rawProto) && rawProto >= 1 ? rawProto : 1;
  return {
    protocolVersion,
    capabilities: Array.from(caps).sort(),
    chooseVideo: caps.has(CAPABILITY_CHOOSE_VIDEO),
    siteCookies: caps.has(CAPABILITY_SITE_COOKIES),
    streamManifest: caps.has(CAPABILITY_STREAM_MANIFEST),
    preferredQuality: caps.has(CAPABILITY_PREFERRED_QUALITY),
    scopedCookies: caps.has(CAPABILITY_SCOPED_COOKIES),
  };
}

/**
 * 判断主机是否为不可跨子域泛化的字面主机（localhost / IPv4 / IPv6）。
 *
 * @param {string} host
 * @returns {boolean}
 */
function isExactOnlyHost(host) {
  return host === "localhost" || host.includes(":") || IPV4_RE.test(host);
}

/**
 * 从 URL 解析站点 Cookie 授权目标：
 * - `https:` 且拥有合法可注册域 `eTLD+1`：按注册域 `site`（如 `"bilibili.com"`）生成 HTTPS 专属授权键 `"bilibili.com"`；
 * - `https:` 但主机为 `localhost` / IP / 公共后缀自身：按精确同源 `origin`（如 `"https://localhost:8443"`）绑定；
 * - `http:`：一律禁止按 `eTLD+1` 宽泛授权，仅允许精确同源 `origin`（如 `"http://intranet.example.com:8080"`）。
 *
 * @param {string} rawUrl
 * @returns {{
 *   authKey: string,
 *   site: string,
 *   origin: string,
 *   protocol: "https:" | "http:",
 *   hostname: string,
 *   httpsRegistrable: boolean,
 * } | null}
 */
export function parseCookieAuthTarget(rawUrl) {
  if (!rawUrl || typeof rawUrl !== "string") {
    return null;
  }
  let parsed;
  try {
    parsed = new URL(rawUrl);
  } catch {
    return null;
  }
  if (parsed.protocol !== "https:" && parsed.protocol !== "http:") {
    return null;
  }
  if (parsed.username || parsed.password) {
    return null;
  }
  const hostname = normalizeHost(parsed.hostname.replace(/^\[|\]$/g, ""));
  if (!hostname) {
    return null;
  }
  const origin = parsed.origin.toLowerCase();
  if (parsed.protocol === "https:" && !isExactOnlyHost(hostname) && !isPublicSuffixHost(hostname)) {
    const site = extractRegistrableSite(hostname);
    if (site && !isExactOnlyHost(site) && !isPublicSuffixHost(site)) {
      return {
        authKey: site,
        site,
        origin,
        protocol: "https:",
        hostname,
        httpsRegistrable: true,
      };
    }
  }
  return {
    authKey: origin,
    site: origin,
    origin,
    protocol: parsed.protocol,
    hostname,
    httpsRegistrable: false,
  };
}

/**
 * 规范化持久化的已授权站点列表（去重、过滤非法项与纯公共后缀、按字母序稳定排列）。
 *
 * @param {unknown} rawList
 * @returns {string[]}
 */
export function normalizeAuthorizedCookieSites(rawList) {
  if (!Array.isArray(rawList)) {
    return [];
  }
  const valid = new Set();
  for (const item of rawList) {
    const raw = typeof item === "string" ? item.trim().toLowerCase() : "";
    if (!raw) continue;
    if (raw.startsWith("https://") || raw.startsWith("http://")) {
      const target = parseCookieAuthTarget(raw);
      if (target && target.origin === raw) {
        valid.add(target.authKey);
      }
      continue;
    }
    const host = normalizeHost(raw);
    if (!host || isExactOnlyHost(host) || isPublicSuffixHost(host)) {
      continue;
    }
    const site = extractRegistrableSite(host);
    if (site && site === host) {
      valid.add(site);
    }
  }
  return Array.from(valid).sort();
}

/**
 * 校验目标 URL 是否已获得用户站点授权，并严防 HTTPS -> HTTP 降级。
 * - 注册域级授权（如 `"bilibili.com"`）**仅匹配 `https:` 目标 URL**，任何 `http://` 请求一律返回 false；
 * - 同源级授权（如 `"http://127.0.0.1:8080"`）仅精确匹配同一 `origin`；
 * - 若 `sourceUrl` 为 `https:` 而 `targetUrl` 为 `http:`，无条件拒绝。
 *
 * @param {string} targetUrl
 * @param {Iterable<string>} authorizedSites
 * @param {{ sourceUrl?: string }} [options]
 * @returns {{ authorized: boolean, target: ReturnType<typeof parseCookieAuthTarget>, matchedKey: string | null }}
 */
export function checkUrlCookieAuthorization(targetUrl, authorizedSites, options = {}) {
  const target = parseCookieAuthTarget(targetUrl);
  if (!target) {
    return { authorized: false, target: null, matchedKey: null };
  }
  if (options.sourceUrl && isHttpsDowngrade(options.sourceUrl, targetUrl)) {
    return { authorized: false, target, matchedKey: null };
  }
  const normalizedSet = new Set(normalizeAuthorizedCookieSites(Array.from(authorizedSites || [])));
  if (target.protocol === "https:") {
    if (target.httpsRegistrable && normalizedSet.has(target.authKey)) {
      return { authorized: true, target, matchedKey: target.authKey };
    }
    if (normalizedSet.has(target.origin)) {
      return { authorized: true, target, matchedKey: target.origin };
    }
    return { authorized: false, target, matchedKey: null };
  }
  // http: 目标严禁命中注册域级 HTTPS 授权，仅允许显式精确同源 http:// 授权
  if (normalizedSet.has(target.origin)) {
    return { authorized: true, target, matchedKey: target.origin };
  }
  return { authorized: false, target, matchedKey: null };
}

/**
 * 变更持久化已授权站点集合（无痕窗口严禁调用持久化路径，若 incognito === true 恒返回 shouldPersist: false 且原样保留）。
 *
 * @param {{
 *   authKey: string,
 *   authorized: boolean,
 *   incognito?: boolean,
 *   persistedSites?: string[],
 * }} params
 * @returns {{ persistedSites: string[], shouldPersist: boolean }}
 */
export function applyCookieSiteAuthorization({
  authKey,
  authorized,
  incognito = false,
  persistedSites = [],
}) {
  const base = normalizeAuthorizedCookieSites(persistedSites);
  if (incognito) {
    return { persistedSites: base, shouldPersist: false, normalizedKey: "" };
  }
  const targetCheck = normalizeAuthorizedCookieSites([authKey]);
  if (targetCheck.length === 0) {
    return { persistedSites: base, shouldPersist: false, normalizedKey: "" };
  }
  const validKey = targetCheck[0];
  const next = new Set(base);
  if (authorized) {
    next.add(validKey);
  } else {
    next.delete(validKey);
  }
  const result = Array.from(next).sort();
  const changed = result.length !== base.length || result.some((v, idx) => v !== base[idx]);
  return {
    persistedSites: result,
    shouldPersist: changed,
    normalizedKey: validKey,
  };
}

/**
 * 判断 Cookie Store ID 是否属于严格允许的普通浏览默认 Store。
 * - Chromium 普通窗口唯一默认 Store 为 `"0"`；
 * - Firefox 普通非容器默认 Store 为 `"firefox-default"`；
 * - Safari 仅允许明确普通 Store 标识（`"0"`、`"default"`、`"persistent-*"`），对未知无归属 UUID 保守拒绝；
 * - 任何无痕 Store（`"1"`、`"firefox-private"`、含 `private`/`incognito`/`ephemeral`）与隔离容器（`"firefox-container-*"`）一律拒绝。
 *
 * @param {string | null | undefined} storeId
 * @param {string} [browser]
 * @returns {boolean}
 */
export function isNormalDefaultCookieStore(storeId, browser = "") {
  if (typeof storeId !== "string" || !storeId) {
    return false;
  }
  const kind = String(browser || "").toLowerCase();
  if (isPrivateCookieStore(storeId, kind)) {
    return false;
  }
  if (kind === "safari") {
    if (storeId.startsWith("firefox-container-")) {
      return false;
    }
    return storeId === "0" || storeId === "default" || /^persistent-/i.test(storeId);
  }
  return storeId === "0" || storeId === "firefox-default";
}

/**
 * 从 `cookies.getAllCookieStores()` 结果中筛选安全的普通浏览窗口 Store ID 列表。
 * 若某个 Store 关联了任何 `incognito: true` 标签页或自身标记为 `incognito`，立即剔除。
 *
 * @param {Array<{ id?: string, tabIds?: number[], incognito?: boolean }>} stores
 * @param {Array<{ id?: number, incognito?: boolean }>} [tabs]
 * @param {{ browser?: string }} [options]
 * @returns {string[]}
 */
export function selectNormalCookieStoreIds(stores, tabs = [], options = {}) {
  if (!Array.isArray(stores) || stores.length === 0) {
    return [];
  }
  const incognitoTabIds = new Set();
  if (Array.isArray(tabs)) {
    for (const tab of tabs) {
      if (tab && tab.incognito && typeof tab.id === "number") {
        incognitoTabIds.add(tab.id);
      }
    }
  }
  const browserKind = String(options.browser || "").toLowerCase();
  const out = [];
  const seen = new Set();
  for (const store of stores) {
    if (!store || store.incognito === true) {
      continue;
    }
    const id = typeof store.id === "string" ? store.id : "";
    if (!isNormalDefaultCookieStore(id, browserKind)) {
      continue;
    }
    if (
      incognitoTabIds.size > 0 &&
      Array.isArray(store.tabIds) &&
      store.tabIds.some((tid) => incognitoTabIds.has(tid))
    ) {
      continue;
    }
    if (!seen.has(id)) {
      seen.add(id);
      out.push(id);
    }
  }
  return out;
}

/**
 * RFC 6265 Section 5.1.4 Cookie Path 匹配校验。
 *
 * @param {string} requestPath
 * @param {string} cookiePath
 * @returns {boolean}
 */
export function cookiePathMatches(requestPath, cookiePath) {
  const reqPath = requestPath && requestPath.startsWith("/") ? requestPath : "/";
  const cPath = cookiePath && cookiePath.startsWith("/") ? cookiePath : "/";
  if (reqPath === cPath) {
    return true;
  }
  if (reqPath.startsWith(cPath)) {
    return cPath.endsWith("/") || reqPath[cPath.length] === "/";
  }
  return false;
}

/**
 * 对普通窗口 Store 查询结果执行二次纵深过滤，仅保留目标 URL 严格匹配的最小必要 Cookie：
 * - 二次校验 `cookie.storeId` 必须属于普通默认 Store（拦截任何无痕/容器残留）；
 * - 严禁 HTTPS Cookie（`secure: true` / `__Secure-*` / `__Host-*`）或 HTTPS->HTTP 降级泄漏；
 * - 严格核对 `domain`（区分 `hostOnly` 与公共后缀边界）、`path`、未过期时间、`partitionKey` 与头部控制字符安全。
 *
 * @param {Array<Record<string, any>>} rawCookies
 * @param {string} targetUrl
 * @param {{
 *   sourceUrl?: string,
 *   sourceUrls?: string[],
 *   nowMs?: number,
 *   allowedStorePredicate?: (storeId: string) => boolean,
 *   crossSiteMode?: "same-site" | "top-level-nav" | "subresource",
 * }} [options]
 * @returns {{
 *   cookies: Array<{
 *     name: string,
 *     value: string,
 *     domain: string,
 *     path: string,
 *     secure: boolean,
 *     httpOnly: boolean,
 *     session: boolean,
 *     expirationDate: number | null,
 *   }>,
 *   cookieHeader: string,
 * }}
 */
export function filterMinimalCookiesForUrl(rawCookies, targetUrl, options = {}) {
  const empty = { cookies: [], cookieHeader: "" };
  if (!Array.isArray(rawCookies) || rawCookies.length === 0) {
    return empty;
  }
  const target = parseCookieAuthTarget(targetUrl);
  if (!target) {
    return empty;
  }
  const allSources = [
    ...(options.sourceUrl ? [options.sourceUrl] : []),
    ...(Array.isArray(options.sourceUrls) ? options.sourceUrls : []),
  ].filter(Boolean);
  if (allSources.some((src) => isHttpsDowngrade(src, targetUrl))) {
    return empty;
  }
  const parsedUrl = new URL(targetUrl);
  const isHttps = parsedUrl.protocol === "https:";
  const crossSiteMode = options.crossSiteMode || "same-site";
  // 跨站请求严禁向明文 http: 目标发送任何 Cookie，防止未标 Secure 的会话凭据经跨站页面诱导明文泄漏
  if (crossSiteMode !== "same-site" && !isHttps) {
    return empty;
  }
  const storeCheck =
    typeof options.allowedStorePredicate === "function"
      ? options.allowedStorePredicate
      : isNormalDefaultCookieStore;
  const nowSec = (options.nowMs ?? Date.now()) / 1000;
  const reqPath = parsedUrl.pathname || "/";
  const expectedTopSite = options.topLevelSite
    ? extractSchemefulSite(String(options.topLevelSite))
    : extractSchemefulSite(targetUrl);

  const matched = [];
  for (const c of rawCookies) {
    if (!c || typeof c !== "object") continue;
    if (c.storeId !== undefined && !storeCheck(c.storeId)) {
      continue;
    }
    const name = typeof c.name === "string" ? c.name.trim() : "";
    const value = typeof c.value === "string" ? c.value : "";
    if (
      !name ||
      HEADER_CONTROL_CHAR_RE.test(name) ||
      HEADER_CONTROL_CHAR_RE.test(value) ||
      /[;=]/.test(name) ||
      !VISIBLE_ASCII_COOKIE_NAME_RE.test(name) ||
      !VISIBLE_ASCII_COOKIE_VALUE_RE.test(value)
    ) {
      continue;
    }
    const secure = Boolean(c.secure);
    if (!isHttps && (secure || name.startsWith("__Secure-") || name.startsWith("__Host-"))) {
      continue;
    }
    if (name.startsWith("__Host-") && (!secure || c.hostOnly === false || (c.path && c.path !== "/"))) {
      continue;
    }
    const sameSite = String(c.sameSite || "").toLowerCase();
    if (crossSiteMode === "subresource") {
      if (!isHttps || !secure || sameSite !== "no_restriction") {
        continue;
      }
    } else if (crossSiteMode === "top-level-nav") {
      if (sameSite === "strict") {
        continue;
      }
    }
    if (!c.session && typeof c.expirationDate === "number" && c.expirationDate <= nowSec) {
      continue;
    }
    if (c.partitionKey && typeof c.partitionKey === "object") {
      if (crossSiteMode !== "same-site" && !c.partitionKey.topLevelSite) {
        continue;
      }
      if (c.partitionKey.topLevelSite) {
        const partSite = extractSchemefulSite(String(c.partitionKey.topLevelSite));
        if (!expectedTopSite || !partSite || partSite !== expectedTopSite) {
          continue;
        }
      }
    }
    const rawDomain = normalizeHost(String(c.domain || "").replace(/^\.+/, "").replace(/^\[|\]$/g, ""));
    if (!rawDomain) continue;
    const hostOnly = c.hostOnly !== undefined ? Boolean(c.hostOnly) : !String(c.domain || "").startsWith(".");
    if (hostOnly) {
      if (target.hostname !== rawDomain) continue;
    } else {
      if (isExactOnlyHost(rawDomain) || isPublicSuffixHost(rawDomain)) {
        if (target.hostname !== rawDomain) continue;
      } else if (target.hostname !== rawDomain && !target.hostname.endsWith(`.${rawDomain}`)) {
        continue;
      }
    }
    const cPath = typeof c.path === "string" && c.path.startsWith("/") ? c.path : "/";
    if (!cookiePathMatches(reqPath, cPath)) {
      continue;
    }
    matched.push({
      name,
      value,
      domain: hostOnly ? rawDomain : `.${rawDomain}`,
      path: cPath,
      secure,
      httpOnly: Boolean(c.httpOnly),
      session: Boolean(c.session),
      expirationDate: !c.session && typeof c.expirationDate === "number" ? c.expirationDate : null,
    });
  }

  matched.sort((a, b) => b.path.length - a.path.length);
  const seenPairs = new Set();
  const deduped = [];
  for (const item of matched) {
    const pairKey = `${item.name}\u0000${item.value}\u0000${item.domain}\u0000${item.path}`;
    if (seenPairs.has(pairKey)) continue;
    seenPairs.add(pairKey);
    deduped.push(item);
  }
  return {
    cookies: deduped,
    cookieHeader: deduped.map((c) => `${c.name}=${c.value}`).join("; "),
  };
}

/**
 * 校验并提取可内联透传给宿主的非 DRM HLS / DASH 主清单上下文。
 *
 * @param {Record<string, any> | null | undefined} item
 * @param {{ streamManifest?: boolean } | null | undefined} hostCapabilities
 * @returns {{ format: "hls" | "dash", content: string, capturedAtMs: number } | null}
 */
export function buildStreamManifestAttachment(item, hostCapabilities) {
  if (!hostCapabilities?.streamManifest || !item || item.drm || item.status === "drm") {
    return null;
  }
  const fmt = String(item.format || "").toUpperCase();
  if (fmt !== "HLS" && fmt !== "DASH") {
    return null;
  }
  const text = typeof item.manifestText === "string" ? item.manifestText : "";
  if (!text) {
    return null;
  }
  const trimmed = text.trimStart();
  if (fmt === "HLS" && !trimmed.startsWith("#EXTM3U")) {
    return null;
  }
  if (fmt === "DASH" && !/<(?:\w+:)?MPD\b/i.test(trimmed)) {
    return null;
  }
  const byteLen = new TextEncoder().encode(text).byteLength;
  if (byteLen === 0 || byteLen > MAX_INLINE_MANIFEST_BYTES) {
    return null;
  }
  return {
    format: fmt === "HLS" ? "hls" : "dash",
    content: text,
    capturedAtMs: Number.isFinite(item.manifestCapturedAt) ? item.manifestCapturedAt : Date.now(),
  };
}

/**
 * 在单条下载或选片交接负载上按帧大小预算（960 KiB < 1 MiB）可选附加 `streamManifest`。
 * 若附加后超出帧预算，自动回退剥离清单文本，确保交接请求绝不因清单体积超限失败。
 *
 * @param {Record<string, any>} basePayload
 * @param {{ format: "hls" | "dash", content: string, capturedAtMs: number } | null} attachment
 * @param {number} [maxBytes]
 * @returns {Record<string, any>}
 */
export function attachManifestWithinBudget(basePayload, attachment, maxBytes = MAX_BATCH_FRAME_BYTES) {
  if (!attachment) {
    return basePayload;
  }
  const candidate = { ...basePayload, streamManifest: attachment };
  if (utf8JsonByteLength(candidate) <= maxBytes) {
    return candidate;
  }
  return basePayload;
}

/**
 * 清洗浏览器经 `webRequest.onBeforeSendHeaders` 实际发出的 `Cookie` 请求头字符串：
 * 逐条过滤控制字符、非可见 ASCII（避免单条中文 Cookie 导致桌面端整条请求头校验失败）与空名项。
 *
 * @param {string | null | undefined} rawHeader
 * @returns {string}
 */
export function sanitizeCapturedCookieHeader(rawHeader) {
  if (typeof rawHeader !== "string" || !rawHeader.trim()) {
    return "";
  }
  const validPairs = [];
  for (const part of rawHeader.split(";")) {
    if (HEADER_CONTROL_CHAR_RE.test(part)) continue;
    const trimmed = part.trim();
    if (!trimmed) continue;
    const eqIdx = trimmed.indexOf("=");
    if (eqIdx <= 0) continue;
    const name = trimmed.slice(0, eqIdx).trim();
    const value = trimmed.slice(eqIdx + 1).trim();
    if (
      !name ||
      /[;=]/.test(name) ||
      !VISIBLE_ASCII_COOKIE_NAME_RE.test(name) ||
      !VISIBLE_ASCII_COOKIE_VALUE_RE.test(value)
    ) {
      continue;
    }
    validPairs.push(`${name}=${value}`);
  }
  return validPairs.join("; ");
}

/**
 * 仅保留与浏览器实发 `Cookie` 请求头中 `(name, value)` 一致的结构化 Cookie 元信息，
 * 确保传给桌面端的域作用域 Cookie 严格不超出浏览器实际发送范围。
 *
 * @param {Array<Record<string, any>>} structuredCookies
 * @param {string} cookieHeader
 * @returns {Array<Record<string, any>>}
 */
export function matchScopedCookiesToHeader(structuredCookies, cookieHeader) {
  if (!Array.isArray(structuredCookies) || structuredCookies.length === 0 || !cookieHeader) {
    return [];
  }
  const remainingCounts = new Map();
  for (const part of cookieHeader.split(";")) {
    const trimmed = part.trim();
    const eqIdx = trimmed.indexOf("=");
    if (eqIdx <= 0) continue;
    const name = trimmed.slice(0, eqIdx).trim();
    const value = trimmed.slice(eqIdx + 1).trim();
    if (name) {
      const key = `${name}\u0000${value}`;
      remainingCounts.set(key, (remainingCounts.get(key) || 0) + 1);
    }
  }
  if (remainingCounts.size === 0) {
    return [];
  }
  // 同名同值冲突时按最窄作用域优先：host-only > 更具体域名 > 更长路径，防止未发送的宽域 Cookie 混入扩大作用域
  const ranked = structuredCookies
    .filter((c) => c && typeof c.name === "string" && typeof c.value === "string")
    .slice()
    .sort((a, b) => {
      const aHostOnly = !String(a.domain || "").startsWith(".");
      const bHostOnly = !String(b.domain || "").startsWith(".");
      if (aHostOnly !== bHostOnly) return aHostOnly ? -1 : 1;
      const aDomLen = String(a.domain || "").replace(/^\.+/, "").length;
      const bDomLen = String(b.domain || "").replace(/^\.+/, "").length;
      if (aDomLen !== bDomLen) return bDomLen - aDomLen;
      return String(b.path || "/").length - String(a.path || "/").length;
    });
  const out = [];
  for (const c of ranked) {
    const key = `${c.name}\u0000${c.value}`;
    const left = remainingCounts.get(key) || 0;
    if (left <= 0) continue;
    remainingCounts.set(key, left - 1);
    out.push(c);
  }
  return out;
}

/**
 * 在单条下载交接负载上按帧大小预算（960 KiB < 1 MiB）可选附加结构化 `cookies` 域作用域信息。
 * 若宿主未声明 `scopedCookies` 能力或附加后超出帧预算，自动省略，保持与旧版桌面端 100% 兼容。
 *
 * @param {Record<string, any>} basePayload
 * @param {Array<Record<string, any>> | null | undefined} scopedCookies
 * @param {{ scopedCookies?: boolean } | null | undefined} hostCapabilities
 * @param {number} [maxBytes]
 * @returns {Record<string, any>}
 */
export function attachScopedCookiesWithinBudget(
  basePayload,
  scopedCookies,
  hostCapabilities,
  maxBytes = MAX_BATCH_FRAME_BYTES,
) {
  if (!hostCapabilities?.scopedCookies || !Array.isArray(scopedCookies) || scopedCookies.length === 0) {
    return basePayload;
  }
  const compact = scopedCookies.map((c) => ({
    name: c.name,
    value: c.value,
    domain: c.domain,
    path: c.path || "/",
    secure: Boolean(c.secure),
    session: Boolean(c.session),
    expirationDate: !c.session && Number.isFinite(c.expirationDate) ? c.expirationDate : null,
  }));
  const candidate = { ...basePayload, cookies: compact };
  if (utf8JsonByteLength(candidate) <= maxBytes) {
    return candidate;
  }
  return basePayload;
}
