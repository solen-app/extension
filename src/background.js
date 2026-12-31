// Solen 浏览器扩展后台脚本（Chrome / Edge MV3 Service Worker 与 Firefox MV3 Event Page 共用）。
//
// 职责：
// 1. 维护与 Solen 桌面端的 Native Messaging 握手与规则同步（仅存内存，私密窗口零持久化）；
// 2. 自动接管幂等 GET 下载（按应用设置过滤总开关/最小大小/扩展名/排除站点、支持 Option/Alt 临时放行）；
//    - 仅在主程序明确返回 { ok: true, accepted: true } 后才取消浏览器下载；
//    - 主程序未运行、超时、拒绝或建单失败时严禁取消浏览器下载，实现零丢单；
// 3. 右键菜单「用 Solen 下载」单条链接/媒体，以及「用 Solen 下载全部链接」（选区优先，严格按目标源隔离 Cookie，
//    严禁向第三方跨站外链混发主页面 Cookie，提交至宿主批量预览且默认批次标题为网页标题）；
// 4. 嗅探当前标签页媒体流（HLS / DASH / MP4 / FLV 等），合并页面 DOM 与 EME DRM 信号，
//    支持弹窗多选批量提交（DRM/不可下载项禁选禁提交）与可按站点关闭的视频悬浮按钮（无痕站点开关绝不写 storage.local）。

import {
  ALT_BYPASS_WINDOW_MS,
  CONTEXT_MENU_DOWNLOAD_ALL_ID,
  CONTEXT_MENU_DOWNLOAD_ID,
  EXTENSION_VERSION,
  MAX_BATCH_ITEMS,
  MAX_INLINE_MANIFEST_BYTES,
  MAX_MEDIA_PER_TAB,
  MAX_PENDING_COOKIE_REQUESTS,
  MAX_TAB_MANIFEST_CACHE_BYTES,
  METHOD_CACHE_TTL_MS,
  MIN_HOST_VERSION,
  STORAGE_KEY_COOKIE_AUTHORIZED_SITES,
  STORAGE_KEY_OVERLAY_DISABLED_HOSTS,
  STORAGE_KEY_OVERLAY_ENABLED_HOSTS,
} from "./shared/constants.js";
import {
  MAX_BATCH_FRAME_BYTES,
  buildTargetHeaders,
  collectDownloadableLinks,
  filterSelectableMediaItems,
  isHttpsDowngrade,
  isSameSiteForCookies,
  packBatchItemsWithHeaderTable,
  utf8JsonByteLength,
} from "./shared/batch.js";
import {
  applyCookieSiteAuthorization,
  attachManifestWithinBudget,
  attachScopedCookiesWithinBudget,
  buildStreamManifestAttachment,
  checkUrlCookieAuthorization,
  extractSchemefulSite,
  filterMinimalCookiesForUrl,
  isNormalDefaultCookieStore,
  matchScopedCookiesToHeader,
  negotiateHostCapabilities,
  normalizeAuthorizedCookieSites,
  parseCookieAuthTarget,
  sanitizeCapturedCookieHeader,
  selectNormalCookieStoreIds,
} from "./shared/cookies.js";
import {
  canChooseVideo,
  classifyMediaResource,
  collapseSubordinateMediaItems,
  evaluateObservedMediaSize,
  formatDuration,
  formatDrmSystem,
  inspectDashManifest,
  inspectHlsManifest,
  resolveSupportStatus,
} from "./shared/media.js";
import { NativeBridgeClient, api } from "./shared/native.js";
import {
  applyOverlaySiteToggle,
  isDefaultSilentOverlayHost,
  isOverlayDisabledForHost,
} from "./shared/overlay.js";
import {
  diagnoseHostStatus,
  isNativeHostForbiddenError,
  isOfficialGuideUrl,
  normalizePlatformOs,
} from "./shared/onboarding.js";
import {
  extractHttpHost,
  isPrivateCookieStore,
  DownloadRequests,
  shouldAutoTakeover,
  validRules,
} from "./shared/rules.js";

const bridge = new NativeBridgeClient({
  onHostQuery: (frame) => handleHostCookieQueryFrame(frame),
});

let appRunning = false;
let hostCompatible = false;
let hostCapabilities = negotiateHostCapabilities(null);
let cachedPlatformOs = "";
const autoTakeoverSupported = Boolean(api?.downloads);
let webRequestSupported = false;
/** onBeforeSendHeaders 是否可观测浏览器实发 Cookie（Chromium extraHeaders 或 Firefox 原生 requestHeaders） */
let beforeSendHeadersObservesCookie = false;
let lastObservedPruneAt = 0;

async function detectPlatformOs() {
  if (cachedPlatformOs) {
    return cachedPlatformOs;
  }
  if (api.runtime?.getPlatformInfo) {
    try {
      const info = await promisify(api.runtime.getPlatformInfo.bind(api.runtime));
      if (info?.os) {
        cachedPlatformOs = normalizePlatformOs(info.os);
        return cachedPlatformOs;
      }
    } catch {
      // 回退 navigator 探测
    }
  }
  const navHint =
    typeof navigator !== "undefined" ? navigator.platform || navigator.userAgent || "" : "";
  cachedPlatformOs = normalizePlatformOs(navHint);
  return cachedPlatformOs;
}

/** 普通窗口持久化的禁用与在默认静默站点手动开启的视频悬浮按钮站点列表 */
let persistedDisabledOverlayHosts = [];
let persistedEnabledOverlayHosts = [];
let overlayPrefsLoaded = false;

/** 普通窗口持久化的已授权向桌面端提供站点 Cookie 的站点列表（无痕窗口严禁读写） */
let persistedAuthorizedCookieSites = [];
let cookieAuthLoaded = false;

/** @type {Map<string, { requestId: string, url: string, sourceUrl: string, authKey: string, site: string, protocol: string, createdAt: number }>} */
const pendingCookieRequests = new Map();

/**
 * 按 requestId 追踪重定向链的首跳源与协议，防止跨源或 HTTPS->HTTP 重定向泄漏敏感请求头。
 * @type {Map<string, { initialOrigin: string, sawHttps: boolean, crossOrigin: boolean, downgraded: boolean, url: string, headers: [string, string][], cookieHeader: string, tabId: number, frameId: number | null, at: number }>}
 */
const observedMediaHeaders = new Map();

/**
 * 为自动接管保留浏览器实际发出的最终跳上下文头（Cookie / Authorization / Referer / Origin），
 * 仅在 onDeterminingFilename / evaluateAndTakeoverDownload 消费或 TTL 过期时清理。
 * @type {Map<string, { initialOrigin: string, sawHttps: boolean, crossOrigin: boolean, downgraded: boolean, url: string, headers: [string, string][], cookieHeader: string, cookieStoreId?: string, tabId: number, frameId: number | null, at: number }>}
 */
const observedDownloadHeaders = new Map();

function pruneObservedHeaders(now = Date.now(), force = false) {
  if (!force && now - lastObservedPruneAt < 10_000 && observedMediaHeaders.size <= 256 && observedDownloadHeaders.size <= 256) {
    return;
  }
  lastObservedPruneAt = now;
  for (const [k, v] of observedMediaHeaders) {
    if (now - v.at > METHOD_CACHE_TTL_MS) observedMediaHeaders.delete(k);
  }
  for (const [k, v] of observedDownloadHeaders) {
    if (now - v.at > METHOD_CACHE_TTL_MS) observedDownloadHeaders.delete(k);
  }
  while (observedMediaHeaders.size > 256) {
    const oldest = observedMediaHeaders.keys().next().value;
    if (!oldest) break;
    observedMediaHeaders.delete(oldest);
  }
  while (observedDownloadHeaders.size > 256) {
    const oldest = observedDownloadHeaders.keys().next().value;
    if (!oldest) break;
    observedDownloadHeaders.delete(oldest);
  }
}

function purgeObservedHeadersForTab(tabId, includeDownloads = true) {
  for (const [k, v] of observedMediaHeaders) {
    if (v.tabId === tabId) observedMediaHeaders.delete(k);
  }
  if (includeDownloads) {
    for (const [k, v] of observedDownloadHeaders) {
      if (v.tabId === tabId) observedDownloadHeaders.delete(k);
    }
  }
}

/** 无痕/私密会话内按站点覆盖视频悬浮按钮开关（仅存内存，绝不写入 storage.local） */
let sessionOverlayOverrides = {};

/** @type {Map<number, { text: string, ok: boolean, at: number }>} 标签页最近一次交接结果，不写入浏览器存储。 */
const tabLastFeedback = new Map();

const requests = new DownloadRequests();

/** @type {Map<number, Map<string, { until: number, owner: Promise<string | null> }>>} Option/Alt 点击只放行首个匹配的请求 */
const altBypassByTab = new Map();

let documentSequence = 0;
/** @typedef {{tabId: number, origin: string, sequence: number}} SourceDocument */
/** @type {Map<number, { document: SourceDocument, pageUrl: string, incognito: boolean, drmDetected: boolean, drmSystem: string | null, items: Map<string, object> }>} */
const tabMedia = new Map();

/** @type {Map<number, Promise<SourceDocument | null>>} 空白窗口的首次导航与打开关系可以乱序到达。 */
const pendingOpeners = new Map();
/** @type {Map<number, Promise<SourceDocument | null>>} 新标签页与打开者的短期关联，供跨页客户端重定向继承精确 URL 的 Option/Alt 放行。 */
const tabOpeners = new Map();

/** @type {Map<number, ReturnType<typeof setTimeout>>} 按 tabId 防抖推送媒体更新给视频悬浮条 */
const overlayPushTimers = new Map();

/** @type {Set<number>} 已完成最终判定的浏览器下载 ID，避免重复接管 */
const handledDownloads = new Set();

// Firefox 的下载创建、文件名确定与响应头通知没有固定顺序。仅保留仍在下载、尚未交接的条目。
const pendingDownloads = new Map();

function getTabPageUrl(tabId) {
  return tabMedia.get(tabId)?.pageUrl || "";
}

function matchDownload(item, requestId) {
  const request = requests.candidate(item, Date.now(), getTabPageUrl);
  if (request === null || (requestId !== undefined && request?.requestId !== requestId)) {
    pendingDownloads.delete(item.id);
    return;
  }
  if (request?.responded && item.filename) {
    pendingDownloads.delete(item.id);
    void evaluateAndTakeoverDownload(item);
    return;
  }
  if (!pendingDownloads.has(item.id)) {
    setTimeout(() => pendingDownloads.delete(item.id), METHOD_CACHE_TTL_MS);
  }
  pendingDownloads.set(item.id, { item, requestId: request?.requestId });
}

function i18nMsg(key, fallback) {
  try {
    const text = api.i18n?.getMessage?.(key);
    if (text) return text;
  } catch {
    // 忽略
  }
  return fallback;
}

function promisify(fn, ...args) {
  if (typeof globalThis.browser !== "undefined") {
    return fn(...args);
  }
  return new Promise((resolve, reject) => {
    fn(...args, (result) => {
      if (api.runtime.lastError) {
        reject(new Error(api.runtime.lastError.message));
      } else {
        resolve(result);
      }
    });
  });
}

function sendTabMessage(tabId, message, options) {
  if (!api.tabs?.sendMessage || typeof tabId !== "number" || tabId < 0) {
    return Promise.resolve(null);
  }
  try {
    if (typeof globalThis.browser !== "undefined") {
      return options ? api.tabs.sendMessage(tabId, message, options) : api.tabs.sendMessage(tabId, message);
    }
    return new Promise((resolve) => {
      const cb = (res) => {
        if (api.runtime.lastError) {
          resolve(null);
        } else {
          resolve(res ?? null);
        }
      };
      if (options) {
        api.tabs.sendMessage(tabId, message, options, cb);
      } else {
        api.tabs.sendMessage(tabId, message, cb);
      }
    });
  } catch {
    return Promise.resolve(null);
  }
}

async function ensureOverlayPrefsLoaded() {
  if (overlayPrefsLoaded) {
    return persistedDisabledOverlayHosts;
  }
  overlayPrefsLoaded = true;
  if (!api.storage?.local) {
    return persistedDisabledOverlayHosts;
  }
  try {
    const stored = await promisify(
      api.storage.local.get.bind(api.storage.local),
      [STORAGE_KEY_OVERLAY_DISABLED_HOSTS, STORAGE_KEY_OVERLAY_ENABLED_HOSTS],
    );
    const disabledList = stored?.[STORAGE_KEY_OVERLAY_DISABLED_HOSTS];
    if (Array.isArray(disabledList)) {
      persistedDisabledOverlayHosts = disabledList.filter((s) => typeof s === "string" && s.trim());
    }
    const enabledList = stored?.[STORAGE_KEY_OVERLAY_ENABLED_HOSTS];
    if (Array.isArray(enabledList)) {
      persistedEnabledOverlayHosts = enabledList.filter((s) => typeof s === "string" && s.trim());
    }
  } catch {
    // 忽略存储读取错误，保持内置默认策略
  }
  return persistedDisabledOverlayHosts;
}

function isOverlayEnabledForTab(pageUrl, incognito) {
  const host = extractHttpHost(pageUrl);
  if (!host) {
    return false;
  }
  const overrides = incognito ? sessionOverlayOverrides : {};
  return !isOverlayDisabledForHost(
    host,
    persistedDisabledOverlayHosts,
    overrides,
    persistedEnabledOverlayHosts,
  );
}

function isOverlayEnabledForFrame(tabUrl, frameUrl, incognito) {
  if (!isOverlayEnabledForTab(tabUrl, incognito)) {
    return false;
  }
  const frameHost = extractHttpHost(frameUrl);
  if (frameHost && frameHost !== extractHttpHost(tabUrl)) {
    return isOverlayEnabledForTab(frameUrl, incognito);
  }
  return true;
}

async function setOverlaySiteEnabled(host, enabled, incognito) {
  await ensureOverlayPrefsLoaded();
  const next = applyOverlaySiteToggle({
    host,
    enabled: Boolean(enabled),
    incognito: Boolean(incognito),
    persistedDisabledHosts: persistedDisabledOverlayHosts,
    persistedEnabledHosts: persistedEnabledOverlayHosts,
    sessionOverrides: sessionOverlayOverrides,
  });
  persistedDisabledOverlayHosts = next.persistedDisabledHosts;
  persistedEnabledOverlayHosts = next.persistedEnabledHosts;
  sessionOverlayOverrides = next.sessionOverrides;
  // 私密窗口零持久化铁律：incognito === true 时 shouldPersist 恒为 false，绝不触碰 storage.local
  if (next.shouldPersist && api.storage?.local) {
    try {
      await promisify(api.storage.local.set.bind(api.storage.local), {
        [STORAGE_KEY_OVERLAY_DISABLED_HOSTS]: persistedDisabledOverlayHosts,
        [STORAGE_KEY_OVERLAY_ENABLED_HOSTS]: persistedEnabledOverlayHosts,
      });
    } catch {
      // 存储写入失败不影响当前内存态
    }
  }
  await broadcastOverlayStateToHost(host, !next.disabled, Boolean(incognito));
  return !next.disabled;
}

async function broadcastOverlayStateToHost(targetHost, enabled, incognito) {
  if (!api.tabs?.query) {
    return;
  }
  try {
    const tabs = await promisify(api.tabs.query.bind(api.tabs), {});
    if (!Array.isArray(tabs)) {
      return;
    }
    for (const tab of tabs) {
      if (!tab || typeof tab.id !== "number") continue;
      if (Boolean(tab.incognito) !== Boolean(incognito)) continue;
      const tabHost = extractHttpHost(tab.url || "");
      const tabEnabled = isOverlayEnabledForTab(tab.url || "", Boolean(tab.incognito));
      if (tabHost === targetHost) {
        void sendTabMessage(tab.id, {
          type: "overlay_state_updated",
          enabled: incognito ? enabled : tabEnabled,
          targetHost,
        });
      }
    }
  } catch {
    // 忽略广播错误
  }
}

async function maybeClearSessionOverlayOverrides(removedTabId = -1) {
  if (Object.keys(sessionOverlayOverrides).length === 0 || !api.tabs?.query) {
    return;
  }
  try {
    const tabs = await promisify(api.tabs.query.bind(api.tabs), {});
    const hasIncognito =
      Array.isArray(tabs) &&
      tabs.some((t) => t && t.id !== removedTabId && Boolean(t.incognito));
    if (!hasIncognito) {
      sessionOverlayOverrides = {};
    }
  } catch {
    // 忽略查询异常
  }
}

function recordTabFeedback(tabId, text, ok = false) {
  if (typeof tabId !== "number" || tabId < 0 || !text) {
    return;
  }
  tabLastFeedback.set(tabId, { text: String(text), ok, at: Date.now() });
}

function consumeTabFeedback(tabId) {
  const entry = tabLastFeedback.get(tabId);
  if (!entry) {
    return null;
  }
  tabLastFeedback.delete(tabId);
  if (Date.now() - entry.at > 120_000) {
    return null;
  }
  return { text: entry.text, ok: entry.ok };
}

// 只给来源页顶层框架发送用户可见的结果。私密窗口不发送文件名，错误不回显请求参数。
function reportHandoff(request, ctx, filename, text, ok = false) {
  const { source } = request;
  const tabId = source?.tabId;
  const owner = tabMedia.get(tabId);
  if (!ctx || !owner || owner.document !== source) return;
  const pageUrl = tabId === request.tabId ? ctx.pageUrl : owner.pageUrl;
  if (!pageUrl) return;
  const name = ctx.incognito || owner.incognito ? "" : filename.split(/[\\/]/).pop()
    .split(/[?#]/)[0].replace(/[\u0000-\u001f\u202a-\u202e\u2066-\u2069]/gu, "").slice(0, 120);
  const summary = name ? text + " · " + name : text;
  recordTabFeedback(tabId, summary, ok);
  void sendTabMessage(tabId, {
    type: "download_feedback", pageUrl, text: summary, ok,
  }, { frameId: 0 }).catch(() => {
    // 来源页关闭或不允许内容脚本时，结果仍可在扩展弹窗查看。
    console.debug("Solen feedback page unavailable", tabId);
  });
}

async function ensureCookieAuthLoaded() {
  if (cookieAuthLoaded) {
    return persistedAuthorizedCookieSites;
  }
  cookieAuthLoaded = true;
  if (!api.storage?.local) {
    return persistedAuthorizedCookieSites;
  }
  try {
    const stored = await promisify(
      api.storage.local.get.bind(api.storage.local),
      [STORAGE_KEY_COOKIE_AUTHORIZED_SITES],
    );
    persistedAuthorizedCookieSites = normalizeAuthorizedCookieSites(
      stored?.[STORAGE_KEY_COOKIE_AUTHORIZED_SITES],
    );
  } catch {
    persistedAuthorizedCookieSites = [];
  }
  return persistedAuthorizedCookieSites;
}

function updateActionBadge() {
  const actionApi = api.action || api.browserAction;
  if (!actionApi?.setBadgeText) {
    return;
  }
  const count = pendingCookieRequests.size;
  const text = count > 0 ? (count > 9 ? "9+" : String(count)) : "";
  try {
    void actionApi.setBadgeText({ text });
    if (count > 0 && actionApi.setBadgeBackgroundColor) {
      void actionApi.setBadgeBackgroundColor({ color: "#38bdf8" });
    }
  } catch {
    // 忽略浏览器不支持徽标的异常
  }
}

async function setCookieSiteAuthorized(authKey, authorized, incognito = false) {
  if (incognito) {
    return { ok: false, code: "incognito-forbidden", sites: [], normalizedKey: "" };
  }
  await ensureCookieAuthLoaded();
  const next = applyCookieSiteAuthorization({
    authKey,
    authorized: Boolean(authorized),
    incognito: false,
    persistedSites: persistedAuthorizedCookieSites,
  });
  if (!next.normalizedKey) {
    return { ok: false, code: "invalid-site", sites: persistedAuthorizedCookieSites, normalizedKey: "" };
  }
  persistedAuthorizedCookieSites = next.persistedSites;
  if (next.shouldPersist && api.storage?.local) {
    try {
      await promisify(api.storage.local.set.bind(api.storage.local), {
        [STORAGE_KEY_COOKIE_AUTHORIZED_SITES]: persistedAuthorizedCookieSites,
      });
    } catch {
      // 存储写入失败不回滚当前内存撤权结果
    }
  }
  return { ok: true, sites: persistedAuthorizedCookieSites, normalizedKey: next.normalizedKey };
}

async function revokeAllAuthorizedCookieSites(incognito = false) {
  if (incognito) {
    return { ok: false, code: "incognito-forbidden", sites: [] };
  }
  await ensureCookieAuthLoaded();
  persistedAuthorizedCookieSites = [];
  if (api.storage?.local) {
    try {
      await promisify(api.storage.local.set.bind(api.storage.local), {
        [STORAGE_KEY_COOKIE_AUTHORIZED_SITES]: [],
      });
    } catch {
      // 忽略存储写入异常
    }
  }
  return { ok: true, sites: [] };
}

/**
 * 在用户已授权的前提下，严格仅从普通浏览默认 Cookie Store 读取匹配目标 URL 的最小必要 Cookie。
 * 任何无痕标记、无痕/容器 Store、未授权域名或 HTTPS->HTTP 降级请求一律拒绝并返回空集。
 */
async function readAuthorizedNormalSiteCookies(
  targetUrl,
  { sourceUrl = "", incognito = false, transientAllowedKey = "" } = {},
) {
  if (incognito) {
    return {
      ok: false,
      status: "rejected-incognito",
      code: "incognito-forbidden",
      site: "",
      url: String(targetUrl || ""),
      cookies: [],
      cookieHeader: "",
    };
  }
  await ensureCookieAuthLoaded();
  const persistedVerdict = checkUrlCookieAuthorization(targetUrl, persistedAuthorizedCookieSites, {
    sourceUrl,
  });
  let authorized = persistedVerdict.authorized;
  const target = persistedVerdict.target;
  if (!authorized && target && transientAllowedKey) {
    const transientVerdict = checkUrlCookieAuthorization(targetUrl, [transientAllowedKey], {
      sourceUrl,
    });
    authorized = transientVerdict.authorized;
  }
  if (!target) {
    return {
      ok: false,
      status: "invalid-url",
      code: "invalid-url",
      site: "",
      url: String(targetUrl || ""),
      cookies: [],
      cookieHeader: "",
    };
  }
  if (sourceUrl && isHttpsDowngrade(sourceUrl, targetUrl)) {
    return {
      ok: false,
      status: "rejected-downgrade",
      code: "https-downgrade",
      site: target.site,
      url: targetUrl,
      cookies: [],
      cookieHeader: "",
    };
  }
  if (!authorized) {
    return {
      ok: false,
      status: "authorization-required",
      code: "site-not-authorized",
      site: target.site,
      authKey: target.authKey,
      url: targetUrl,
      cookies: [],
      cookieHeader: "",
    };
  }
  if (!api.cookies?.getAllCookieStores || !api.cookies?.getAll) {
    return {
      ok: true,
      status: "granted",
      site: target.site,
      authKey: target.authKey,
      url: targetUrl,
      cookies: [],
      cookieHeader: "",
    };
  }
  let stores = [];
  let tabs = [];
  try {
    [stores, tabs] = await Promise.all([
      promisify(api.cookies.getAllCookieStores.bind(api.cookies)),
      api.tabs?.query ? promisify(api.tabs.query.bind(api.tabs), {}) : Promise.resolve([]),
    ]);
  } catch {
    return {
      ok: true,
      status: "granted",
      site: target.site,
      authKey: target.authKey,
      url: targetUrl,
      cookies: [],
      cookieHeader: "",
    };
  }
  const normalStoreIds = selectNormalCookieStoreIds(stores, tabs, { browser: bridge.browser });
  if (normalStoreIds.length === 0) {
    return {
      ok: true,
      status: "granted",
      site: target.site,
      authKey: target.authKey,
      url: targetUrl,
      cookies: [],
      cookieHeader: "",
    };
  }
  const normalStoreIdSet = new Set(normalStoreIds);
  const rawCollected = [];
  for (const storeId of normalStoreIds) {
    try {
      const storeCookies = await promisify(api.cookies.getAll.bind(api.cookies), {
        url: targetUrl,
        storeId,
      });
      if (Array.isArray(storeCookies)) {
        for (const c of storeCookies) {
          rawCollected.push({ ...c, storeId: c?.storeId === undefined ? storeId : c.storeId });
        }
      }
    } catch {
      // 单个 Store 查询异常不回退其他未校验 Store
    }
  }
  const filtered = filterMinimalCookiesForUrl(rawCollected, targetUrl, {
    sourceUrl,
    allowedStorePredicate: (sid) => normalStoreIdSet.has(sid),
  });
  return {
    ok: true,
    status: "granted",
    site: target.site,
    authKey: target.authKey,
    url: targetUrl,
    cookies: filtered.cookies,
    cookieHeader: filtered.cookieHeader,
  };
}

function enqueuePendingCookieRequest(req) {
  const requestId = String(req?.requestId ?? req?.id ?? "").trim();
  const url = String(req?.url || "").trim();
  const sourceUrl = String(req?.sourceUrl || req?.pageUrl || "").trim();
  if (!requestId || !url || req?.incognito === true) {
    return null;
  }
  if (sourceUrl && isHttpsDowngrade(sourceUrl, url)) {
    return null;
  }
  const target = parseCookieAuthTarget(url);
  if (!target) {
    return null;
  }
  const entry = {
    requestId,
    url,
    sourceUrl,
    authKey: target.authKey,
    site: target.site,
    protocol: target.protocol,
    createdAt: Date.now(),
  };
  pendingCookieRequests.set(requestId, entry);
  while (pendingCookieRequests.size > MAX_PENDING_COOKIE_REQUESTS) {
    const oldest = pendingCookieRequests.keys().next().value;
    if (!oldest) break;
    pendingCookieRequests.delete(oldest);
  }
  updateActionBadge();
  return entry;
}

async function handleHostCookieQueryFrame(frame) {
  const url = String(frame?.url || "").trim();
  const sourceUrl = String(frame?.sourceUrl || frame?.pageUrl || "").trim();
  const incognito = Boolean(frame?.incognito);
  const result = await readAuthorizedNormalSiteCookies(url, {
    sourceUrl,
    incognito,
  });
  if (result.status === "authorization-required") {
    enqueuePendingCookieRequest(frame);
  }
  return {
    type: "site_cookies_result",
    ok: result.ok,
    status: result.status,
    code: result.code,
    site: result.site,
    url: result.url,
    cookies: result.cookies,
    cookieHeader: result.cookieHeader,
  };
}

async function deliverSiteCookiesResultToHost(requestId, resultPayload) {
  if (!hostCapabilities.siteCookies) {
    return { ok: false, skipped: true };
  }
  try {
    return await bridge.request(
      "site_cookies_result",
      {
        requestId,
        ...resultPayload,
      },
      4000,
    );
  } catch {
    return { ok: false };
  }
}

async function processHostCookieRequests(rawRequests) {
  if (!hostCapabilities.siteCookies || !Array.isArray(rawRequests) || rawRequests.length === 0) {
    return;
  }
  const seenRequestIds = new Set();
  const pendingDeliveries = [];
  for (const req of rawRequests) {
    if (!req || typeof req !== "object") continue;
    const requestId = String(req.requestId ?? req.id ?? "").trim();
    const url = String(req.url || "").trim();
    if (!requestId || !url || seenRequestIds.has(requestId)) continue;
    seenRequestIds.add(requestId);
    const sourceUrl = String(req.sourceUrl || req.pageUrl || "").trim();
    const result = await readAuthorizedNormalSiteCookies(url, {
      sourceUrl,
      incognito: Boolean(req.incognito),
    });
    if (result.status === "granted") {
      pendingCookieRequests.delete(requestId);
      updateActionBadge();
      pendingDeliveries.push(
        deliverSiteCookiesResultToHost(requestId, {
          ok: true,
          status: "granted",
          site: result.site,
          url: result.url,
          cookies: result.cookies,
          cookieHeader: result.cookieHeader,
        }),
      );
    } else if (result.status === "authorization-required") {
      enqueuePendingCookieRequest({ ...req, requestId, url, sourceUrl });
    } else {
      pendingDeliveries.push(
        deliverSiteCookiesResultToHost(requestId, {
          ok: false,
          status: result.status,
          code: result.code,
          site: result.site,
          url: result.url,
          cookies: [],
          cookieHeader: "",
        }),
      );
    }
  }
  if (pendingDeliveries.length > 0) {
    void Promise.allSettled(pendingDeliveries);
  }
}

async function syncHostAndRules() {
  try {
    const reply = await bridge.request("hello", {}, 3000);
    const explicitOutdated =
      reply?.code === "extension-outdated" || reply?.code === "host-outdated";
    if (
      !explicitOutdated &&
      (reply.ok !== true ||
        (reply.appRunning !== false &&
          (reply.appRunning !== true || reply.connected !== true || !validRules(reply.rules))))
    ) {
      throw new Error(reply.message || i18nMsg("errRequestFailed", "Invalid host reply"));
    }
    const rawHostState = {
      reachable: true,
      appRunning: Boolean(reply.appRunning),
      hostVersion: reply.hostVersion,
      minExtensionVersion: reply.minExtensionVersion,
      code: reply.code,
    };
    const diag = diagnoseHostStatus({
      host: rawHostState,
      extensionVersion: EXTENSION_VERSION,
      minHostVersion: MIN_HOST_VERSION,
    });
    const compatible = diag.state !== "version_outdated";
    hostCompatible = compatible;
    appRunning = Boolean(reply.appRunning && hostCompatible);
    hostCapabilities = appRunning ? negotiateHostCapabilities(reply) : negotiateHostCapabilities(null);
    if (appRunning && hostCapabilities.siteCookies) {
      const incomingQueries = [
        ...(Array.isArray(reply.cookieRequests) ? reply.cookieRequests : []),
        ...(Array.isArray(reply._inlineCookieQueries) ? reply._inlineCookieQueries : []),
      ];
      if (incomingQueries.length > 0) {
        await processHostCookieRequests(incomingQueries);
      }
    }
    return {
      reachable: true,
      appRunning: Boolean(reply.appRunning),
      compatible,
      code: reply.code,
      hostVersion: reply.hostVersion,
      minExtensionVersion: reply.minExtensionVersion,
      protocolVersion: hostCapabilities.protocolVersion,
      capabilities: hostCapabilities.capabilities,
      rules: compatible ? reply.rules : null,
      chooseVideo: hostCapabilities.chooseVideo,
      siteCookies: hostCapabilities.siteCookies,
      streamManifest: hostCapabilities.streamManifest,
    };
  } catch (err) {
    hostCompatible = false;
    appRunning = false;
    hostCapabilities = negotiateHostCapabilities(null);
    return {
      reachable: false,
      appRunning: false,
      compatible: false,
      lastError: err instanceof Error ? err.message : String(err),
    };
  }
}

let contextMenuSetupChain = Promise.resolve();

function setupContextMenu() {
  if (!api?.contextMenus?.create || !api?.contextMenus?.removeAll) {
    return;
  }
  const createOne = (opts) => {
    try {
      api.contextMenus.create(opts);
    } catch {
      // 单条菜单创建失败不影响其余菜单项
    }
  };
  const createMenus = () => {
    createOne({
      id: CONTEXT_MENU_DOWNLOAD_ID,
      title: api.i18n?.getMessage?.("contextDownloadLink") || "Download with Solen",
      contexts: ["link", "video", "audio"],
    });
    createOne({
      id: CONTEXT_MENU_DOWNLOAD_ALL_ID,
      title: api.i18n?.getMessage?.("contextDownloadAllLinks") || "Download all links with Solen",
      contexts: ["page", "selection", "link"],
    });
  };
  contextMenuSetupChain = contextMenuSetupChain.then(
    () =>
      new Promise((resolve) => {
        try {
          if (typeof globalThis.browser !== "undefined") {
            const res = api.contextMenus.removeAll();
            if (res && typeof res.then === "function") {
              res.then(
                () => {
                  createMenus();
                  resolve();
                },
                () => {
                  createMenus();
                  resolve();
                },
              );
            } else {
              createMenus();
              resolve();
            }
          } else {
            api.contextMenus.removeAll(() => {
              createMenus();
              resolve();
            });
          }
        } catch {
          resolve();
        }
      }),
  );
}

function getTabMediaBucket(tabId, pageUrl = "", incognito = false) {
  let bucket = tabMedia.get(tabId);
  if (!bucket) {
    bucket = {
      document: { tabId, origin: "", sequence: ++documentSequence },
      pageUrl,
      incognito,
      drmDetected: false,
      drmSystem: null,
      items: new Map(),
    };
    tabMedia.set(tabId, bucket);
  } else {
    if (pageUrl) bucket.pageUrl = pageUrl;
    if (incognito) bucket.incognito = true;
  }
  if (pageUrl && extractHttpHost(pageUrl)) bucket.document.origin = new URL(pageUrl).origin;
  return bucket;
}

async function downloadSource(details, now) {
  const { tabId, requestId, type, url } = details;
  if (tabId < 0) return null;
  const opener = type === "main_frame" && pendingOpeners.get(tabId);
  const inheritedOpener = opener || (type === "main_frame" && tabOpeners.get(tabId));
  const document = opener ? tabMedia.get(tabId)?.document : getTabMediaBucket(tabId).document;
  const initiator = details.initiator || details.originUrl;
  const site = extractHttpHost(initiator) && new URL(initiator).origin;
  let origin = Promise.resolve(document);
  let openerOrigin = Promise.resolve(null);
  if (opener) {
    pendingOpeners.delete(tabId);
    origin = opener.then((parent) => (site && parent?.origin === site ? parent : document));
  }
  if (inheritedOpener) {
    openerOrigin = inheritedOpener.then((parent) => (site && parent?.origin === site ? parent : null));
  }

  // 先按请求到达顺序登记，再等待窗口来源。较晚的请求不能抢先或重复消费同一次点击。
  const claims = new Map();
  for (const [id, targets] of altBypassByTab) {
    const isSameTab = id === tabId;
    const allowExactFromOpener = !opener && !isSameTab && Boolean(inheritedOpener);
    if (!opener && !isSameTab && !allowExactFromOpener) continue;
    const exact = targets.get(url);
    const button = allowExactFromOpener ? null : targets.get("");
    const key = exact && (!button || exact.until >= button.until) ? url : button ? "" : null;
    if (key === null) continue;
    const click = targets.get(key);
    if (!click || now >= click.until) continue;
    const ownerSource = allowExactFromOpener ? openerOrigin : origin;
    click.owner = Promise.all([click.owner, ownerSource]).then(([owner, source]) => {
      if (owner !== null || source?.tabId !== id) return owner;
      if (targets.get(key) === click) targets.delete(key);
      return requestId;
    });
    claims.set(id, click.owner);
  }
  const source = await origin;
  if (!source) return null;
  let altBypass = (await claims.get(source.tabId)) === requestId;
  if (!altBypass && !opener && inheritedOpener) {
    const parent = await openerOrigin;
    if (parent && claims.has(parent.tabId)) {
      altBypass = (await claims.get(parent.tabId)) === requestId;
    }
  }
  return { source, altBypass };
}

function sanitizeMediaItemForUi(item) {
  if (!item || typeof item !== "object") {
    return item;
  }
  const { manifestText, manifestCapturedAt, requestHeaders, capturedCookieHeader, ...safeItem } = item;
  return {
    ...safeItem,
    hasManifest: Boolean(manifestText),
  };
}

function frameMedia(bucket, frameId, { forUi = false } = {}) {
  if (!bucket) return [];
  const rawItems = [...bucket.items.values()].filter((item) => item.frameId === frameId);
  const items = forUi ? collapseSubordinateMediaItems(rawItems) : rawItems;
  return forUi ? items.map(sanitizeMediaItemForUi) : items;
}

function enforceTabManifestCacheBudget(bucket) {
  if (!bucket?.items) return;
  let totalBytes = 0;
  const withManifest = [];
  for (const item of bucket.items.values()) {
    if (typeof item.manifestText === "string" && item.manifestText.length > 0) {
      const size = new TextEncoder().encode(item.manifestText).byteLength;
      totalBytes += size;
      withManifest.push({ item, size });
    }
  }
  if (totalBytes <= MAX_TAB_MANIFEST_CACHE_BYTES) {
    return;
  }
  withManifest.sort((a, b) => (a.item.manifestCapturedAt || 0) - (b.item.manifestCapturedAt || 0));
  for (const entry of withManifest) {
    if (totalBytes <= MAX_TAB_MANIFEST_CACHE_BYTES) break;
    entry.item.manifestText = null;
    entry.item.manifestCapturedAt = null;
    totalBytes -= entry.size;
  }
}

function scheduleOverlayMediaPush(tabId) {
  if (typeof tabId !== "number" || tabId < 0) {
    return;
  }
  if (overlayPushTimers.has(tabId)) {
    return;
  }
  const timer = setTimeout(() => {
    overlayPushTimers.delete(tabId);
    void (async () => {
      await ensureOverlayPrefsLoaded();
      const bucket = tabMedia.get(tabId);
      if (!bucket) return;
      // 媒体地址可能携带签名。跨框架只广播限制状态。
      const frames = bucket.drmDetected ? [null] :
        new Set([...bucket.items.values()].map((item) => item.frameId).filter(Number.isInteger));
      const tabEnabled = bucket.pageUrl
        ? isOverlayEnabledForTab(bucket.pageUrl, Boolean(bucket.incognito))
        : undefined;
      for (const frameId of frames) {
        const itemsForFrame = frameId === null ? [] : frameMedia(bucket, frameId, { forUi: true });
        let enabled;
        if (frameId === 0) {
          enabled = tabEnabled;
        } else if (frameId !== null && frameId > 0 && bucket.pageUrl) {
          const sampleFrameUrl = itemsForFrame.find((i) => i?.frameUrl)?.frameUrl || "";
          if (sampleFrameUrl) {
            enabled = isOverlayEnabledForFrame(bucket.pageUrl, sampleFrameUrl, Boolean(bucket.incognito));
          }
        }
        void sendTabMessage(tabId, {
          type: "overlay_media_updated",
          ...(typeof enabled === "boolean" ? { enabled } : {}),
          drmDetected: Boolean(bucket.drmDetected),
          drmSystem: bucket.drmSystem || null,
          canSelectMasterQuality: Boolean(hostCapabilities.preferredQuality),
          media: itemsForFrame,
        }, frameId === null ? undefined : { frameId }).catch(() => {
          console.debug("Solen overlay frame unavailable", tabId, frameId);
        });
      }
    })();
  }, 150);
  overlayPushTimers.set(tabId, timer);
}

// 同一地址在不同框架中的登录上下文不同。低延迟 HLS 刷新只更新地址，不占用新名额。
function mediaKey(rawItem) {
  const url = new URL(rawItem.url);
  url.hash = "";
  if (rawItem.format === "HLS") {
    url.search = url.search.slice(1).split("&")
      .filter((part) => !/^_HLS_(msn|part|skip)(=|$)/.test(part)).join("&");
  }
  return JSON.stringify([rawItem.frameId ?? null, url.href]);
}

function recordMediaItem(tabId, rawItem) {
  if (tabId < 0 || !rawItem || !rawItem.url) {
    return;
  }
  const bucket = getTabMediaBucket(tabId, rawItem.pageUrl || "", Boolean(rawItem.incognito));
  const key = mediaKey(rawItem);
  const existing = bucket.items.get(key);
  const drm = Boolean(rawItem.drm || existing?.drm || bucket.drmDetected);
  const drmSystem = rawItem.drmSystem || existing?.drmSystem || bucket.drmSystem || null;
  // DOM 和清单元数据不表示请求方法。只有同一框架内实际成功的 GET 能解除方法限制。
  const nonGet = existing?.nonGet === false ? false : rawItem.nonGet ?? existing?.nonGet;
  const downloadable = !nonGet && (rawItem.downloadable ?? existing?.downloadable ?? true);
  const manifestText = drm ? null : (rawItem.manifestText ?? existing?.manifestText ?? null);
  const manifestCapturedAt = manifestText
    ? (rawItem.manifestCapturedAt ?? existing?.manifestCapturedAt ?? Date.now())
    : null;
  const requestHeaders = Array.isArray(rawItem.requestHeaders) && rawItem.requestHeaders.length > 0
    ? rawItem.requestHeaders
    : (existing?.requestHeaders ?? null);
  const capturedCookieHeader =
    typeof rawItem.capturedCookieHeader === "string" && rawItem.capturedCookieHeader
      ? rawItem.capturedCookieHeader
      : (existing?.capturedCookieHeader ?? "");
  const variants = drm
    ? []
    : Array.isArray(rawItem.variants) && rawItem.variants.length > 0
      ? rawItem.variants
      : (existing?.variants ?? []);
  const childUrls = drm
    ? []
    : Array.isArray(rawItem.childUrls) && rawItem.childUrls.length > 0
      ? rawItem.childUrls
      : (existing?.childUrls ?? []);
  const hasDetachedAudio = Boolean(rawItem.hasDetachedAudio ?? existing?.hasDetachedAudio ?? false);
  const merged = {
    url: existing?.nonGet === false && rawItem.nonGet !== false ? existing.url : rawItem.url,
    key,
    frameId: rawItem.frameId ?? null,
    nonGet,
    format: rawItem.format || existing?.format || "MEDIA",
    filename: rawItem.filename || existing?.filename || deriveNameFromUrl(rawItem.url),
    sizeBytes: rawItem.sizeBytes ?? existing?.sizeBytes ?? null,
    durationSec: rawItem.durationSec ?? existing?.durationSec ?? null,
    title: rawItem.title || existing?.title || null,
    quality: rawItem.quality || existing?.quality || null,
    width: rawItem.width ?? existing?.width ?? null,
    height: rawItem.height ?? existing?.height ?? null,
    contentType: rawItem.contentType || existing?.contentType || null,
    frameUrl: rawItem.frameUrl || existing?.frameUrl || "",
    pageUrl: rawItem.pageUrl || existing?.pageUrl || bucket.pageUrl || "",
    downloadable,
    drm,
    drmSystem,
    variants,
    childUrls,
    hasDetachedAudio,
    manifestText,
    manifestCapturedAt,
    requestHeaders,
    capturedCookieHeader,
    status: resolveSupportStatus({ downloadable, drm }),
    seenAt: existing?.seenAt || Date.now(),
  };
  bucket.items.set(key, merged);
  enforceTabManifestCacheBudget(bucket);
  if (bucket.items.size > MAX_MEDIA_PER_TAB) {
    const oldestKey = bucket.items.keys().next().value;
    if (oldestKey) bucket.items.delete(oldestKey);
  }
  scheduleOverlayMediaPush(tabId);
}

function deriveNameFromUrl(rawUrl) {
  try {
    const parsed = new URL(rawUrl);
    const seg = parsed.pathname.split("/").filter(Boolean).pop();
    return seg ? decodeURIComponent(seg) : parsed.hostname;
  } catch {
    return rawUrl;
  }
}

function isCookieStoreIdValidForContext(storeId, wantIncognito, browserKind = bridge.browser) {
  if (typeof storeId !== "string" || !storeId) {
    return false;
  }
  if (browserKind === "safari") {
    return wantIncognito
      ? isPrivateCookieStore(storeId, "safari")
      : isNormalDefaultCookieStore(storeId, "safari");
  }
  return isPrivateCookieStore(storeId, browserKind) === Boolean(wantIncognito);
}

/**
 * 解析标签页对应的 Cookie Store ID：
 * - Chromium 往往不提供 `tab.cookieStoreId`，需要经 `cookies.getAllCookieStores()` 按 `tabId` 查找；
 * - 无痕/私密窗口（`incognito === true`）严禁回退普通默认 store（`"0"` / `"firefox-default"` / `"default"` / `"persistent-*"`）
 *   或 Firefox Multi-Account Containers（`"firefox-container-*"`），仅允许按 `tabId` 精确匹配独立私密 store；
 *   找不到精确匹配的私密 store 时直接返回 `null`，避免跨窗口把普通窗口登录态混入无痕下载。
 */
async function resolveCookieStoreId(tabId, incognito, explicitStoreId) {
  const wantIncognito = Boolean(incognito);
  if (explicitStoreId) {
    return isCookieStoreIdValidForContext(explicitStoreId, wantIncognito) ? explicitStoreId : null;
  }
  const fallbackStore =
    wantIncognito || bridge.browser === "firefox" || bridge.browser === "safari" ? null : undefined;
  if (!api.cookies?.getAllCookieStores) {
    return fallbackStore;
  }
  try {
    const stores = await promisify(api.cookies.getAllCookieStores.bind(api.cookies));
    if (!Array.isArray(stores)) {
      return fallbackStore;
    }
    if (typeof tabId === "number" && tabId >= 0) {
      const matched = stores.find(
        (store) => Array.isArray(store.tabIds) && store.tabIds.includes(tabId),
      );
      if (matched?.id) {
        if (matched.incognito === true) {
          return wantIncognito ? matched.id : null;
        }
        if (matched.incognito === false && wantIncognito) {
          return null;
        }
        return isCookieStoreIdValidForContext(matched.id, wantIncognito) ? matched.id : null;
      }
    }
    if (wantIncognito) {
      // 未按 tabId 精确匹配私密 Store 时绝不盲目回退，避免在 Safari/Chromium 中串用普通窗口 Store
      return null;
    }
    const defaultNormal = stores.find(
      (store) =>
        store &&
        store.incognito !== true &&
        isNormalDefaultCookieStore(store.id, bridge.browser),
    );
    if (defaultNormal?.id) {
      return defaultNormal.id;
    }
    return fallbackStore;
  } catch {
    return fallbackStore;
  }
}

/**
 * 仅允许不会破坏宿主 `hs-m3u8` `check_option_header`、且不会在跨源分片请求中被无条件广播泄露凭据的请求头：
 * - 显式排除 `Range` / `If-*` / `Accept-Encoding` / `Proxy-Authorization` 等受控头，以及任意 `X-*` 自定义头
 *   （宿主 `Http::headers` 不会对 `X-*` 按源剥离，仅 `Authorization` 进入按源隔离的 `Http::credentials`）；
 * - 严格校验 HTTP Header token 名称与可见 ASCII 值；
 * - 跨源重定向跳或曾经过 `https:` 后降级为 `http:` 的请求一律剥离 `Authorization`。
 */
const SAFE_CONTEXT_HEADER_NAMES = new Set([
  "accept",
  "accept-language",
  "authorization",
  "origin",
  "referer",
]);
const HTTP_TOKEN_NAME_RE = /^[!#$%&'*+\-.^_`|~0-9A-Za-z]+$/;
const VISIBLE_ASCII_HEADER_VALUE_RE = /^[\t\x20-\x7e]+$/;

function extractCapturedHeaderEntries(
  rawHeaders,
  { allowCredentials = true, allowReferer = true, allowCookie = false } = {},
) {
  if (!Array.isArray(rawHeaders) || rawHeaders.length === 0) {
    return { headers: [], cookieHeader: "" };
  }
  const out = [];
  const cookieParts = [];
  for (const entry of rawHeaders) {
    const name = String(entry?.name || "").trim();
    const value = typeof entry?.value === "string" ? entry.value.trim() : "";
    if (!name || !value || !HTTP_TOKEN_NAME_RE.test(name)) {
      continue;
    }
    const lower = name.toLowerCase();
    if (lower === "cookie") {
      if (allowCookie) {
        const sanitized = sanitizeCapturedCookieHeader(value);
        if (sanitized) {
          cookieParts.push(sanitized);
        }
      }
      continue;
    }
    if (!VISIBLE_ASCII_HEADER_VALUE_RE.test(value)) {
      continue;
    }
    if (!SAFE_CONTEXT_HEADER_NAMES.has(lower)) {
      continue;
    }
    if (lower === "authorization" && !allowCredentials) {
      continue;
    }
    if ((lower === "origin" || lower === "referer") && !allowReferer) {
      continue;
    }
    out.push([name, value]);
  }
  return {
    headers: out,
    cookieHeader: cookieParts.join("; "),
  };
}

function hasAnyHttpsDowngrade(targetUrl, ...sourceUrls) {
  return sourceUrls.some((src) => Boolean(src) && isHttpsDowngrade(src, targetUrl));
}

function mergeCapturedRequestHeaders(
  baseHeaders,
  capturedHeaders,
  sourceUrls,
  downloadUrl,
  { allowHttpAuthorization = false } = {},
) {
  if (
    !Array.isArray(capturedHeaders) ||
    capturedHeaders.length === 0 ||
    hasAnyHttpsDowngrade(downloadUrl, ...sourceUrls)
  ) {
    return baseHeaders;
  }
  const isHttpsTarget = /^https:\/\//i.test(downloadUrl);
  const existingNames = new Set(baseHeaders.map(([k]) => k.toLowerCase()));
  const merged = [...baseHeaders];
  for (const [name, value] of capturedHeaders) {
    const lower = name.toLowerCase();
    if (!SAFE_CONTEXT_HEADER_NAMES.has(lower) || existingNames.has(lower)) {
      continue;
    }
    if ((lower === "referer" || lower === "origin") && isHttpsDowngrade(value, downloadUrl)) {
      continue;
    }
    if (lower === "authorization" && !isHttpsTarget && !allowHttpAuthorization) {
      continue;
    }
    existingNames.add(lower);
    merged.push([name, value]);
  }
  return merged;
}

async function queryCookiesForUrl(downloadUrl, cookieStoreId, topLevelPageUrl = "") {
  if (!api.cookies?.getAll) {
    return [];
  }
  const baseQuery = { url: downloadUrl };
  if (cookieStoreId) {
    baseQuery.storeId = cookieStoreId;
  }
  const rawUnpartitioned = await promisify(api.cookies.getAll.bind(api.cookies), baseQuery);
  const combined = Array.isArray(rawUnpartitioned) ? [...rawUnpartitioned] : [];
  const topSite = extractSchemefulSite(topLevelPageUrl) || extractSchemefulSite(downloadUrl);
  if (topSite) {
    try {
      const partQuery = { ...baseQuery, partitionKey: { topLevelSite: topSite } };
      const rawPartitioned = await promisify(api.cookies.getAll.bind(api.cookies), partQuery);
      if (Array.isArray(rawPartitioned)) {
        for (const item of rawPartitioned) {
          combined.push(item);
        }
      }
    } catch {
      // 不支持 CHIPS partitionKey 的浏览器静默忽略
    }
  }
  return combined;
}

async function collectRequestContext(
  downloadUrl,
  pageUrl,
  cookieStoreId,
  incognito = false,
  {
    strictSameSiteCookies = false,
    capturedHeaders = null,
    capturedCookieHeader = "",
    capturedCookieObserved = false,
    extraSourceUrls = [],
    requestKind = "navigation",
    topLevelPageUrl = "",
    allowHttpAuthorization = false,
  } = {},
) {
  if (!downloadUrl || !/^https?:\/\//i.test(downloadUrl)) {
    return { headers: [], scopedCookies: [] };
  }
  const userAgent = typeof navigator !== "undefined" && navigator.userAgent ? navigator.userAgent : "";
  let cookieHeader = "";
  let scopedCookies = [];
  const capturedContextUrls = Array.isArray(capturedHeaders)
    ? capturedHeaders
        .filter(([k]) => {
          const lower = String(k || "").toLowerCase();
          return lower === "referer" || lower === "origin";
        })
        .map(([, v]) => String(v || ""))
        .filter(Boolean)
    : [];
  const sourceUrls = [pageUrl, ...(Array.isArray(extraSourceUrls) ? extraSourceUrls : [])].filter(Boolean);
  const downgrade = hasAnyHttpsDowngrade(downloadUrl, ...sourceUrls, ...capturedContextUrls);
  const allSameSite =
    sourceUrls.length > 0 && sourceUrls.every((src) => isSameSiteForCookies(src, downloadUrl));
  const crossSiteMode = allSameSite
    ? "same-site"
    : requestKind === "subresource"
      ? "subresource"
      : "top-level-nav";
  const storeValid =
    cookieStoreId !== null &&
    (cookieStoreId
      ? isCookieStoreIdValidForContext(cookieStoreId, Boolean(incognito))
      : !incognito && bridge.browser !== "firefox" && bridge.browser !== "safari");

  const sanitizedCapturedCookie =
    !downgrade && storeValid && (!strictSameSiteCookies || allSameSite)
      ? sanitizeCapturedCookieHeader(capturedCookieHeader)
      : "";

  const allowCookiesApi =
    Boolean(api.cookies) &&
    !downgrade &&
    storeValid &&
    (!strictSameSiteCookies || allSameSite) &&
    (Boolean(sanitizedCapturedCookie) || crossSiteMode === "same-site" || /^https:\/\//i.test(downloadUrl));

  if (sanitizedCapturedCookie) {
    cookieHeader = sanitizedCapturedCookie;
    if (allowCookiesApi) {
      try {
        const rawCookies = await queryCookiesForUrl(downloadUrl, cookieStoreId, topLevelPageUrl || pageUrl);
        const filterOpts = {
          sourceUrls,
          topLevelSite: topLevelPageUrl || pageUrl,
          allowedStorePredicate: (sid) =>
            cookieStoreId ? sid === cookieStoreId : isCookieStoreIdValidForContext(sid, Boolean(incognito)),
        };
        const strictFiltered = filterMinimalCookiesForUrl(rawCookies, downloadUrl, {
          ...filterOpts,
          crossSiteMode,
        });
        let matched = matchScopedCookiesToHeader(strictFiltered.cookies, sanitizedCapturedCookie);
        // 若浏览器在权威实发中包含 SameSite=Strict 等放宽项，仅在精准模式未覆盖完整对数时补足
        const sentPairCount = sanitizedCapturedCookie.split(";").filter((p) => p.includes("=")).length;
        if (matched.length < sentPairCount && crossSiteMode !== "same-site") {
          const wideFiltered = filterMinimalCookiesForUrl(rawCookies, downloadUrl, {
            ...filterOpts,
            crossSiteMode: "same-site",
          });
          matched = matchScopedCookiesToHeader(wideFiltered.cookies, sanitizedCapturedCookie);
        }
        scopedCookies = matched;
      } catch {
        scopedCookies = [];
      }
    }
  } else if (!capturedCookieObserved && allowCookiesApi) {
    // 仅在未能通过可观测 Cookie 的 onBeforeSendHeaders 确认浏览器实发结果时，才回退 cookies.getAll
    const rawCookies = await queryCookiesForUrl(downloadUrl, cookieStoreId, topLevelPageUrl || pageUrl);
    const filtered = filterMinimalCookiesForUrl(rawCookies, downloadUrl, {
      sourceUrls,
      crossSiteMode,
      topLevelSite: topLevelPageUrl || pageUrl,
      allowedStorePredicate: (sid) =>
        cookieStoreId ? sid === cookieStoreId : isCookieStoreIdValidForContext(sid, Boolean(incognito)),
    });
    cookieHeader = filtered.cookieHeader;
    scopedCookies = filtered.cookies;
  }

  const capturedReferer = Array.isArray(capturedHeaders)
    ? capturedHeaders.find(([k]) => String(k || "").toLowerCase() === "referer")?.[1] || ""
    : "";
  const effectiveReferer = downgrade ? "" : pageUrl || capturedReferer;
  const base = buildTargetHeaders({
    targetUrl: downloadUrl,
    pageUrl: effectiveReferer,
    userAgent,
    cookieHeader,
    strictSameSiteCookies,
  });
  // 确保 scopedCookies 与最终发出的 Cookie 请求头保持严格一致（不经 payload.cookies 绕过 strictSameSiteCookies）
  if (!base.some(([k]) => k.toLowerCase() === "cookie")) {
    scopedCookies = [];
  }
  const headers = mergeCapturedRequestHeaders(
    base,
    capturedHeaders,
    [...sourceUrls, ...capturedContextUrls],
    downloadUrl,
    { allowHttpAuthorization },
  );
  return { headers, scopedCookies };
}

async function collectHeaders(downloadUrl, pageUrl, cookieStoreId, incognito = false, options = {}) {
  const { headers } = await collectRequestContext(downloadUrl, pageUrl, cookieStoreId, incognito, options);
  return headers;
}

async function resolveTabContext(tabId, fallbackIncognito = false) {
  if (typeof tabId === "number" && tabId >= 0) {
    try {
      const tab = await promisify(api.tabs.get.bind(api.tabs), tabId);
      if (tab) {
        const incognito = Boolean(tab.incognito || fallbackIncognito);
        const cookieStoreId = await resolveCookieStoreId(tabId, incognito, tab.cookieStoreId);
        return {
          pageUrl: tab.url || "",
          pageTitle: tab.title || "",
          incognito,
          cookieStoreId,
        };
      }
    } catch {
      // 标签页可能已关闭
    }
  }
  const incognito = Boolean(fallbackIncognito);
  const cookieStoreId = await resolveCookieStoreId(-1, incognito, undefined);
  return {
    pageUrl: "",
    pageTitle: "",
    incognito,
    cookieStoreId,
  };
}

/**
 * 将单条下载提交给 Solen 桌面端（自动接管 / 右键 / 弹窗 / 悬浮条共用）。
 * 返回主程序原始应答；调用方仅在 `reply.ok && reply.accepted` 时才可取消浏览器下载。
 */
async function submitSingleDownload({
  cookieStoreId,
  strictSameSiteCookies = false,
  extraSourceUrls = [],
  mediaItem = null,
  ...download
}) {
  const { url, pageUrl, incognito, mode } = download;
  const capturedHeaders = mediaItem?.url === url ? mediaItem.requestHeaders : null;
  const capturedCookieHeader = mediaItem?.url === url ? mediaItem.capturedCookieHeader || "" : "";
  const itemSources = [mediaItem?.pageUrl, mediaItem?.frameUrl, ...extraSourceUrls].filter(Boolean);
  const { headers, scopedCookies } = await collectRequestContext(
    url,
    pageUrl,
    cookieStoreId,
    Boolean(incognito),
    {
      strictSameSiteCookies,
      capturedHeaders,
      capturedCookieHeader,
      extraSourceUrls: itemSources,
      topLevelPageUrl: mediaItem?.pageUrl || pageUrl,
      requestKind: mode === "media" ? "subresource" : "navigation",
    },
  );
  const streamManifest = buildStreamManifestAttachment(mediaItem, hostCapabilities);
  return sendSingleDownload({ ...download, streamManifest, scopedCookies }, headers);
}

async function sendSingleDownload(
  {
    mode,
    url,
    pageUrl,
    filename,
    incognito,
    method = "GET",
    streamManifest = null,
    scopedCookies = null,
    preferredQuality = null,
    preferredHeight = null,
  },
  headers,
) {
  const qualityExtras =
    hostCapabilities.preferredQuality && (preferredQuality || preferredHeight)
      ? {
          ...(typeof preferredQuality === "string" && preferredQuality ? { preferredQuality } : {}),
          ...(Number.isInteger(preferredHeight) && preferredHeight > 0 ? { preferredHeight } : {}),
        }
      : {};
  const basePayload = {
    mode,
    // 为主程序建单和返回确认预留两秒，避免它在浏览器已放行后才收到排队的请求。
    expiresAtMs: mode === "auto" ? Date.now() + 4000 : undefined,
    url,
    pageUrl: pageUrl || null,
    filename: filename || null,
    headers,
    incognito: Boolean(incognito),
    method,
    ...qualityExtras,
  };
  const withManifest = attachManifestWithinBudget(basePayload, streamManifest, MAX_BATCH_FRAME_BYTES);
  const payload = attachScopedCookiesWithinBudget(
    withManifest,
    scopedCookies,
    hostCapabilities,
    MAX_BATCH_FRAME_BYTES,
  );
  const reply = await bridge.request("download", payload, 6000);
  if (typeof reply.appRunning === "boolean") {
    appRunning = Boolean(reply.appRunning && hostCompatible);
  }
  return reply;
}

/**
 * 将批量链接或多选媒体提交给 Solen 桌面端进入第 7 批批量预览。
 */
async function submitBatchDownload({ pageUrl, pageTitle, incognito, items }) {
  const packed = packBatchItemsWithHeaderTable(items);
  let payload = {
    pageUrl: pageUrl || null,
    pageTitle: pageTitle || null,
    incognito: Boolean(incognito),
    headerTable: packed.headerTable,
    items: packed.items,
  };
  if (utf8JsonByteLength(payload) > MAX_BATCH_FRAME_BYTES && packed.items.some((i) => i.streamManifest)) {
    payload = {
      ...payload,
      items: packed.items.map(({ streamManifest, ...rest }) => rest),
    };
  }
  if (utf8JsonByteLength(payload) > MAX_BATCH_FRAME_BYTES) {
    return {
      ok: false,
      accepted: false,
      appRunning,
      code: "frame-too-large",
      message: i18nMsg(
        "errBatchTooLarge",
        "Batch payload exceeds messaging frame limit. Select fewer links and retry.",
      ),
    };
  }
  const reply = await bridge.request("download_batch", payload, 10_000);
  if (typeof reply.appRunning === "boolean") {
    appRunning = Boolean(reply.appRunning && hostCompatible);
  }
  return reply;
}

/**
 * 分批并发收集多条链接/媒体的请求头，严格按目标源隔离 Cookie。
 */
async function buildBatchSubmissionItems(
  rawEntries,
  { pageUrl, extraSourceUrls = [], cookieStoreId, incognito, strictSameSiteCookies, requestKind = "navigation" },
) {
  const out = new Array(rawEntries.length);
  const CONCURRENCY = 16;
  let cursor = 0;
  async function worker() {
    while (cursor < rawEntries.length) {
      const idx = cursor++;
      const entry = rawEntries[idx];
      const itemPageUrl = entry.pageUrl || pageUrl;
      const capturedHeaders = Array.isArray(entry.requestHeaders) ? entry.requestHeaders : null;
      const capturedCookieHeader =
        typeof entry.capturedCookieHeader === "string" ? entry.capturedCookieHeader : "";
      const sources = [pageUrl, entry.frameUrl, ...extraSourceUrls].filter(Boolean);
      const headers = await collectHeaders(entry.url, itemPageUrl, cookieStoreId, Boolean(incognito), {
        strictSameSiteCookies,
        capturedHeaders,
        capturedCookieHeader,
        extraSourceUrls: sources,
        topLevelPageUrl: pageUrl,
        requestKind,
      });
      const streamManifest = buildStreamManifestAttachment(entry, hostCapabilities);
      out[idx] = {
        url: entry.url,
        filename: entry.filename || null,
        format: entry.format || null,
        mediaKind: entry.mediaKind || entry.format || null,
        sizeBytes: entry.sizeBytes ?? null,
        durationSec: entry.durationSec ?? null,
        width: entry.width ?? null,
        height: entry.height ?? null,
        ...(streamManifest ? { streamManifest } : {}),
        headers,
      };
    }
  }
  const workers = [];
  const count = Math.min(CONCURRENCY, rawEntries.length);
  for (let i = 0; i < count; i++) {
    workers.push(worker());
  }
  await Promise.all(workers);
  return out;
}

async function submitContextLinks(info, tab, ctx, source) {
  const tabId = tab.id;
  const pageUrl = ctx.pageUrl || info.pageUrl || "";
  const pageTitle = ctx.pageTitle || tab.title || "";

  let rawLinks = [];
  // 若右键发生在子 frame，优先尝试采集该 frame 的选区链接
  if (typeof info.frameId === "number" && info.frameId > 0) {
    const subResp = await sendTabMessage(
      tabId,
      { type: "collect_page_links", selectionOnly: true },
      { frameId: info.frameId },
    );
    if (subResp && Array.isArray(subResp.links) && subResp.links.length > 0) {
      rawLinks = subResp.links;
    }
  }
  if (rawLinks.length === 0) {
    const topResp = await sendTabMessage(
      tabId,
      { type: "collect_page_links", selectionOnly: false },
      { frameId: 0 },
    );
    if (topResp && Array.isArray(topResp.links)) {
      rawLinks = topResp.links;
    }
  }

  const collected = collectDownloadableLinks(rawLinks, info.frameUrl || pageUrl, MAX_BATCH_ITEMS);
  if (tabMedia.get(tabId)?.document !== source) return;
  if (collected.length === 0) return { code: "no-links" };
  const frameSourceUrls = [info.frameUrl, info.pageUrl, ctx.pageUrl].filter(Boolean);
  if (collected.length === 1) {
    return submitSingleDownload({
      mode: "manual",
      url: collected[0].url,
      pageUrl,
      extraSourceUrls: frameSourceUrls,
      filename: collected[0].filename || "",
      incognito: ctx.incognito,
      cookieStoreId: ctx.cookieStoreId,
      strictSameSiteCookies: true,
    });
  }
  const items = await buildBatchSubmissionItems(collected, {
    pageUrl,
    extraSourceUrls: frameSourceUrls,
    cookieStoreId: ctx.cookieStoreId,
    incognito: ctx.incognito,
    strictSameSiteCookies: true,
    requestKind: "navigation",
  });
  return submitBatchDownload({ pageUrl, pageTitle, incognito: ctx.incognito, items });
}

// 建单后回写失败时，宿主也可能返回 accepted: false，不能据此引导用户重复提交。
function handoffOutcome(reply) {
  if (reply?.ok === true && reply.accepted === true) return "accepted";
  if (reply?.accepted === false && !["bridge-error", "create-failed"].includes(reply.code)) return "declined";
  return "unknown";
}

function unknownHandoff() {
  return i18nMsg("handoffUnknown", "Check Solen and browser downloads before trying again.");
}

async function handleContextDownload(info, tab) {
  const tabId = tab?.id ?? -1;
  const all = info.menuItemId === CONTEXT_MENU_DOWNLOAD_ALL_ID;
  const url = info.linkUrl || info.srcUrl;
  if (tabId < 0 || (!all && (info.menuItemId !== CONTEXT_MENU_DOWNLOAD_ID || !url))) return;
  const source = getTabMediaBucket(tabId, tab.url, Boolean(tab.incognito)).document;
  const ctx = await resolveTabContext(tabId, Boolean(tab.incognito));
  if (tabMedia.get(tabId)?.document !== source) return;
  const report = (text, ok) => reportHandoff({ tabId, source }, ctx, "", text, ok);
  try {
    const reply = all
      ? await submitContextLinks(info, tab, ctx, source)
      : await submitSingleDownload({
          mode: "manual",
          url,
          pageUrl: info.pageUrl || ctx.pageUrl,
          extraSourceUrls: [info.frameUrl, ctx.pageUrl].filter(Boolean),
          filename: "",
          incognito: ctx.incognito,
          cookieStoreId: ctx.cookieStoreId,
        });
    const outcome = handoffOutcome(reply);
    if (outcome === "accepted") {
      report(reply.kind === "batch" ? i18nMsg("btnBatchSent", "Sent to batch preview")
        : i18nMsg("handoffAdded", "Added to Solen"), true);
    } else if (reply?.code === "no-links") {
      report(i18nMsg("batchNoLinks", "No downloadable links found on this page or selection"));
    } else if (reply?.code === "frame-too-large") {
      report(i18nMsg("errBatchTooLarge", "Select fewer links and retry."));
    } else if (outcome === "unknown") {
      report(unknownHandoff());
    } else if (reply?.appRunning === false) {
      report(i18nMsg("overlayErrorNotRunning", "Solen is not running"));
    } else {
      report(i18nMsg("errSolenRejected", "Solen rejected the download request"));
    }
  } catch {
    report(unknownHandoff());
  }
}

function markDownloadHandled(id) {
  handledDownloads.add(id);
  setTimeout(() => handledDownloads.delete(id), 60_000);
}

async function evaluateAndTakeoverDownload(item) {
  const request = requests.match(item, Date.now(), getTabPageUrl);
  if (!request || item.state !== "in_progress" || item.paused || handledDownloads.has(item.id)) {
    return;
  }
  const observed = observedDownloadHeaders.get(request.requestId);
  observedDownloadHeaders.delete(request.requestId);
  markDownloadHandled(item.id);
  const origin = await request.origin;
  const pageOrigin = request.clientRedirectFrom ? await request.clientRedirectFrom.origin : null;
  if (
    !origin ||
    origin.altBypass ||
    pageOrigin?.altBypass ||
    requests.candidate(item, Date.now(), getTabPageUrl) !== request
  ) {
    return;
  }
  const { tabId, url: downloadUrl, hosts } = request;
  const { source } = origin;
  const handoff = { tabId, source };
  const filename = item.filename || "";
  let accepted = false;
  let canceled = false;
  const declined = i18nMsg("handoffRejected", "Solen did not take over. Check browser downloads.");
  let failure = declined;
  let ctx;
  try {
    let host;
    [host, ctx] = await Promise.all([
      syncHostAndRules(),
      resolveTabContext(tabId, Boolean(item.incognito)),
    ]);
    // Firefox 容器标签可能先于下载通知关闭。只使用浏览器为这次请求确认的存储区。
    const stores = new Set([request.cookieStoreId, item.cookieStoreId, ctx.cookieStoreId].filter(Boolean));
    const [store] = stores;
    if (stores.size > 1 || (!store && (ctx.incognito || bridge.browser === "firefox")) ||
        (store && isPrivateCookieStore(store) !== ctx.incognito)) return;
    // 站点规则需要知道来源，但不能用当前标签页重建被浏览器隐藏的 Referer。
    const referrer = item.referrer || "";
    const sourceOrigin = source.origin;
    const downgradedInChain =
      (Boolean(request.sawHttps) || Boolean(request.clientRedirectFrom?.sawHttps)) &&
      /^http:\/\//i.test(downloadUrl);
    const observedFresh =
      observed &&
      Date.now() - observed.at <= METHOD_CACHE_TTL_MS &&
      observed.url === downloadUrl &&
      observed.tabId === tabId &&
      (!observed.cookieStoreId || !store || observed.cookieStoreId === store) &&
      !observed.downgraded &&
      !downgradedInChain
        ? observed
        : null;
    const observedContextUrls = observedFresh
      ? observedFresh.headers
          .filter(([k]) => {
            const lower = String(k || "").toLowerCase();
            return lower === "referer" || lower === "origin";
          })
          .map(([, v]) => String(v || ""))
          .filter(Boolean)
      : [];
    if (
      downgradedInChain ||
      hasAnyHttpsDowngrade(
        downloadUrl,
        ctx.pageUrl,
        referrer,
        sourceOrigin,
        request.initial,
        item.url,
        request.clientRedirectFrom?.initial,
        ...observedContextUrls,
      )
    ) {
      return;
    }

    const effectiveHosts = new Set(hosts);
    for (const h of request.clientRedirectFrom?.hosts ?? []) {
      effectiveHosts.add(h);
    }
    const itemHost = extractHttpHost(item.url);
    if (itemHost) effectiveHosts.add(itemHost);
    const capturedReferer = observedFresh
      ? observedFresh.headers.find(([k]) => String(k || "").toLowerCase() === "referer")?.[1] || ""
      : "";
    const capturedRefererHost = extractHttpHost(capturedReferer);
    if (capturedRefererHost) effectiveHosts.add(capturedRefererHost);

    const verdict = shouldAutoTakeover({
      url: downloadUrl,
      referrer: referrer || capturedReferer || sourceOrigin || ctx.pageUrl,
      filename,
      fileSize: item.fileSize > 0 ? item.fileSize : item.totalBytes > 0 ? item.totalBytes : request.sizeBytes,
      method: "GET",
      hosts: effectiveHosts,
      appRunning: Boolean(host.appRunning && host.compatible !== false),
      rules: host.rules,
    });

    if (!verdict.takeover) return;

    // 下载通知可能先于同址 POST。握手、读取 Cookie 和暂停期间到达的新请求会使原匹配失效。
    const takeoverSources = [
      request.initiator,
      item.url,
      request.initial,
      request.clientRedirectFrom?.initial,
      sourceOrigin,
      ctx.pageUrl,
    ].filter((u) => u === "null" || Boolean(extractHttpHost(u)));
    const { headers, scopedCookies } = await collectRequestContext(
      downloadUrl,
      referrer,
      store,
      ctx.incognito,
      {
        extraSourceUrls: takeoverSources,
        topLevelPageUrl: ctx.pageUrl || referrer || capturedReferer,
        capturedHeaders: observedFresh ? observedFresh.headers : null,
        capturedCookieHeader: observedFresh ? observedFresh.cookieHeader : "",
        capturedCookieObserved: Boolean(observedFresh && beforeSendHeadersObservesCookie),
        allowHttpAuthorization: Boolean(observedFresh),
        requestKind: request.type === "sub_frame" ? "subresource" : "navigation",
      },
    );
    if (requests.candidate(item, Date.now(), getTabPageUrl) !== request) return;

    // Chromium 在 suggest 前不会完成下载。Firefox 不提供此事件，先暂停，拒绝或通信失败时恢复。
    const pause = !api.downloads.onDeterminingFilename;
    if (pause) {
      try {
        await promisify(api.downloads.pause.bind(api.downloads), item.id);
      } catch (error) {
        // 文件可能在读取规则和请求头期间已保存。此时未向宿主提交下载。
        const [current] = await promisify(api.downloads.search.bind(api.downloads), { id: item.id });
        if (current?.state === "complete") return;
        throw error;
      }
    }
    try {
      if (pause && requests.candidate(item, Date.now(), getTabPageUrl) !== request) return;
      failure = unknownHandoff();
      const effectivePageUrl =
        referrer ||
        headers.find(([k]) => String(k || "").toLowerCase() === "referer")?.[1] ||
        "";
      const reply = await sendSingleDownload({
        mode: "auto",
        url: downloadUrl,
        pageUrl: effectivePageUrl,
        filename: filename.split(/[\\/]/).pop(),
        incognito: ctx.incognito,
        method: "GET",
        scopedCookies,
      }, headers);
      const outcome = handoffOutcome(reply);
      accepted = outcome === "accepted";
      if (!accepted) {
        if (outcome === "declined") failure = declined;
        reportHandoff(handoff, ctx, filename, failure);
        return;
      }
      await promisify(api.downloads.cancel.bind(api.downloads), item.id);
      canceled = true;
      reportHandoff(handoff, ctx, filename, i18nMsg("handoffAdded", "Added to Solen"), true);
      // cancel 也可能在下载已完成时成功返回，绝不删除已完成的历史。
      await promisify(api.downloads.erase.bind(api.downloads), { id: item.id, state: "interrupted", error: "USER_CANCELED" });
    } finally {
      if (pause && !accepted) {
        await promisify(api.downloads.resume.bind(api.downloads), item.id);
      }
    }
  } catch {
    if (canceled && source === tabMedia.get(source.tabId)?.document) {
      recordTabFeedback(source.tabId, i18nMsg("handoffHistory", "Added to Solen. Could not clear browser download history."));
    } else {
      reportHandoff(handoff, ctx, filename, accepted
        ? i18nMsg("handoffBoth", "Added to Solen. Check the browser for a duplicate download.") : failure);
    }
  }
}

async function getActiveTabSafe() {
  try {
    const tabs = await promisify(api.tabs.query.bind(api.tabs), {
      active: true,
      lastFocusedWindow: true,
    });
    return tabs?.[0] || null;
  } catch {
    return null;
  }
}

async function chooseVideo(msg) {
  const tab = await getActiveTabSafe();
  const bucket = tabMedia.get(msg.tabId);
  const invalid = () => new Error(i18nMsg("errNoDownloadableMedia", "No downloadable media items selected"));
  if (!tab || tab.id !== msg.tabId || tab.url !== msg.pageUrl || !bucket ||
      bucket.pageUrl !== tab.url || bucket.drmDetected || !Array.isArray(msg.keys) || !msg.keys.length) {
    throw invalid();
  }
  const selected = [...new Set(msg.keys)].map((key) => bucket.items.get(key));
  if (selected.length !== msg.keys.length || !selected.every((item) => item && canChooseVideo(item))) throw invalid();
  const incognito = Boolean(tab.incognito || bucket.incognito);
  const store = await resolveCookieStoreId(tab.id, incognito, tab.cookieStoreId);
  const origin = new URL(tab.url).origin;
  const items = await Promise.all(selected.map(async (item) => {
    if (item.pageUrl !== tab.url) throw invalid();
    const { url, frameId, drm, downloadable } = item;
    // 宿主 choose_browser_video 严格限定请求头白名单为 User-Agent、Referer(${origin}/) 与顶层同源 Cookie
    const headers = new URL(url).origin === origin && frameId === 0
      ? await collectHeaders(url, origin + "/", store, incognito, {
          strictSameSiteCookies: true,
          extraSourceUrls: [item.frameUrl].filter(Boolean),
          requestKind: "subresource",
        })
      : buildTargetHeaders({ targetUrl: url, userAgent: navigator.userAgent });
    const label = item.title || (["HLS", "DASH"].includes(item.format) ? null :
      [item.quality, formatDuration(item.durationSec)].filter(Boolean).join(" · ") || null);
    const streamManifest = buildStreamManifestAttachment(item, hostCapabilities);
    return {
      url,
      frameId,
      headers,
      label,
      drm,
      downloadable,
      ...(streamManifest ? { streamManifest } : {}),
    };
  }));
  const current = await getActiveTabSafe();
  if (current?.id !== tab.id || current.url !== tab.url || tabMedia.get(tab.id) !== bucket ||
      bucket.drmDetected || !selected.every((item) => {
        const current = bucket.items.get(item.key);
        return current?.url === item.url && canChooseVideo(current);
      })) {
    throw invalid();
  }
  let payload = { pageUrl: tab.url, incognito, items };
  if (utf8JsonByteLength(payload) > MAX_BATCH_FRAME_BYTES && items.some((i) => i.streamManifest)) {
    payload = {
      pageUrl: tab.url,
      incognito,
      items: items.map(({ streamManifest, ...rest }) => rest),
    };
  }
  if (utf8JsonByteLength(payload) > MAX_BATCH_FRAME_BYTES) {
    throw new Error(i18nMsg("errBatchTooLarge", "Select fewer videos and retry."));
  }
  return bridge.request("choose_video", payload, 10_000);
}

async function inspectManifestForTab(tabId, url, format, incognito, cookieStoreId, frameId) {
  // 私密窗口或非普通默认 Cookie Store（如 Firefox Multi-Account Containers）不发起后台 fetch，防止跨容器串用 Cookie
  if (
    incognito ||
    (format !== "HLS" && format !== "DASH") ||
    cookieStoreId === null ||
    (cookieStoreId !== undefined && !isNormalDefaultCookieStore(cookieStoreId, bridge.browser))
  ) {
    return;
  }
  const bucket = tabMedia.get(tabId);
  try {
    const resp = await fetch(url, { method: "GET", credentials: "include" });
    if (!resp.ok) return;
    const text = await resp.text();
    if (text.length > 512 * 1024) return;
    if (bucket !== tabMedia.get(tabId) || bucket?.items.get(mediaKey({url, format, frameId}))?.url !== url) return;
    const parsed = format === "HLS" ? inspectHlsManifest(text, url) : inspectDashManifest(text);
    const byteLen = new TextEncoder().encode(text).byteLength;
    const canCacheManifest = !parsed.drm && byteLen > 0 && byteLen <= MAX_INLINE_MANIFEST_BYTES;
    recordMediaItem(tabId, {
      url,
      frameId,
      format,
      quality: parsed.quality,
      width: parsed.width,
      height: parsed.height,
      durationSec: parsed.durationSec,
      drm: parsed.drm,
      drmSystem: parsed.drmSystem,
      variants: parsed.variants,
      childUrls: parsed.childUrls || [],
      hasDetachedAudio: parsed.hasDetachedAudio,
      manifestText: canCacheManifest ? text : null,
      manifestCapturedAt: canCacheManifest ? Date.now() : null,
    });
  } catch {
    // 跨域或鉴权限制时保持已有基础识别信息
  }
}

// ---------- 事件监听注册 ----------

if (api?.runtime?.onInstalled) {
  api.runtime.onInstalled.addListener(() => {
    setupContextMenu();
    void ensureOverlayPrefsLoaded();
    void ensureCookieAuthLoaded();
    void syncHostAndRules();
  });
}

if (api?.runtime?.onStartup) {
  api.runtime.onStartup.addListener(() => {
    setupContextMenu();
    void ensureOverlayPrefsLoaded();
    void ensureCookieAuthLoaded();
    void syncHostAndRules();
  });
}

if (api?.alarms?.create && api?.alarms?.onAlarm) {
  try {
    api.alarms.create("solen-keepalive", { periodInMinutes: 5 });
    api.alarms.onAlarm.addListener((alarm) => {
      if (alarm.name === "solen-keepalive") {
        void syncHostAndRules();
      }
    });
  } catch {
    // 部分浏览器在特定生命周期下禁用 alarms 时静默降级
  }
}

if (api?.downloads?.onDeterminingFilename) {
  api.downloads.onDeterminingFilename.addListener((item, suggest) => {
    void evaluateAndTakeoverDownload(item).finally(() => suggest());
    return true;
  });
} else if (api?.downloads) {
  if (api.downloads.onCreated) {
    api.downloads.onCreated.addListener((item) => {
      if (item.state !== "in_progress" || item.paused) return;
      matchDownload(item);
    });
  }
  if (api.downloads.onChanged) {
    api.downloads.onChanged.addListener((delta) => {
      const pending = pendingDownloads.get(delta.id);
      if (!pending) return;
      if (delta.paused?.current || (delta.state && delta.state.current !== "in_progress")) {
        pendingDownloads.delete(delta.id);
      } else if (delta.filename?.current) {
        matchDownload({ ...pending.item, filename: delta.filename.current }, pending.requestId);
      }
    });
  }
}

if (api?.contextMenus?.onClicked) {
  api.contextMenus.onClicked.addListener((info, tab) => {
    void handleContextDownload(info, tab);
  });
}

if (api?.webRequest?.onBeforeRequest && api?.webRequest?.onHeadersReceived) {
  const onBeforeRequestListener = (details) => {
    const now = Date.now();
    const handoffFrom = requests.observe(details, now, () => downloadSource(details, now));
    if (handoffFrom) {
      observedDownloadHeaders.delete(handoffFrom);
      observedMediaHeaders.delete(handoffFrom);
    }
    // Firefox 可能先送达下载项，再通知发起请求。发起时间晚于下载开始时间的请求不能与其关联。
    for (const entry of pendingDownloads.values()) {
      if (handoffFrom && entry.requestId === handoffFrom) {
        entry.requestId = details.requestId;
        matchDownload(entry.item, details.requestId);
      } else if (entry.requestId === undefined && entry.item.url === details.url) {
        matchDownload(entry.item);
      }
    }
  };
  const onBeforeSendHeadersListener = (details) => {
    if (details.tabId < 0 || !details.requestId) return;
    let parsed;
    try {
      parsed = new URL(details.url);
    } catch {
      return;
    }
    if (parsed.protocol !== "http:" && parsed.protocol !== "https:") return;
    const now = Date.now();
    const isDownloadCandidate = ["main_frame", "sub_frame", "other"].includes(details.type);
    const prior =
      observedMediaHeaders.get(details.requestId) ||
      (isDownloadCandidate ? observedDownloadHeaders.get(details.requestId) : null);
    const initialOrigin = prior ? prior.initialOrigin : parsed.origin;
    const sawHttps = Boolean(prior?.sawHttps) || parsed.protocol === "https:";
    const crossOrigin = Boolean(prior?.crossOrigin) || parsed.origin !== initialOrigin;
    const downgraded = Boolean(prior?.downgraded) || (sawHttps && parsed.protocol === "http:");
    const isGet = details.method === "GET";
    const mediaCaptured = isGet
      ? extractCapturedHeaderEntries(details.requestHeaders, {
          allowCredentials: !crossOrigin && !downgraded && parsed.protocol === "https:",
          allowReferer: !downgraded,
          allowCookie: !downgraded,
        })
      : { headers: [], cookieHeader: "" };
    observedMediaHeaders.set(details.requestId, {
      initialOrigin,
      sawHttps,
      crossOrigin,
      downgraded,
      url: details.url,
      headers: mediaCaptured.headers,
      cookieHeader: mediaCaptured.cookieHeader,
      tabId: details.tabId,
      frameId: details.frameId >= 0 ? details.frameId : null,
      at: now,
    });
    if (isDownloadCandidate) {
      const downloadCaptured = isGet
        ? extractCapturedHeaderEntries(details.requestHeaders, {
            allowCredentials: !downgraded,
            allowReferer: !downgraded,
            allowCookie: !downgraded,
          })
        : { headers: [], cookieHeader: "" };
      observedDownloadHeaders.set(details.requestId, {
        initialOrigin,
        sawHttps,
        crossOrigin,
        downgraded,
        url: details.url,
        headers: downloadCaptured.headers,
        cookieHeader: downloadCaptured.cookieHeader,
        cookieStoreId: details.cookieStoreId,
        tabId: details.tabId,
        frameId: details.frameId >= 0 ? details.frameId : null,
        at: now,
      });
    }
    pruneObservedHeaders(now);
  };
  const onHeadersReceivedListener = (details) => {
    const headers = Array.isArray(details.responseHeaders) ? details.responseHeaders : [];
    let contentType = "";
    let contentRange = "";
    let sizeBytes = null;
    let locationHeader = "";
    let locationAmbiguous = false;
    for (const h of headers) {
      const name = String(h.name || "").toLowerCase();
      if (name === "content-type") contentType = String(h.value || "");
      if (name === "content-range") contentRange = String(h.value || "");
      if (name === "location") {
        const value = String(h.value || "").trim();
        if (value) {
          if (locationHeader && locationHeader !== value) {
            locationAmbiguous = true;
          } else {
            locationHeader = value;
          }
        }
      }
      if (name === "content-length") {
        const parsed = Number(h.value);
        if (Number.isFinite(parsed) && parsed > 0) sizeBytes = parsed;
      }
    }
    const redirectUrl = locationAmbiguous ? "" : locationHeader;
    requests.observe({ ...details, sizeBytes, redirectUrl });
    for (const { item, requestId } of pendingDownloads.values()) {
      if (requestId === details.requestId) matchDownload(item, requestId);
    }
    // 仅对 2xx 最终响应收录媒体并消费请求头快照，3xx 重定向继续保留链状态追踪跨源与降级
    if (details.statusCode >= 300 && details.statusCode < 400) return;
    if (details.requestId && details.statusCode >= 400 && details.statusCode !== 401 && details.statusCode !== 407) {
      observedDownloadHeaders.delete(details.requestId);
    }
    const capturedEntry = details.requestId ? observedMediaHeaders.get(details.requestId) : null;
    if (details.requestId) observedMediaHeaders.delete(details.requestId);
    if (details.tabId < 0 || details.statusCode < 200 || details.statusCode >= 300) return;
    const classified = classifyMediaResource(details.url, contentType);
    if (!classified) return;
    const sizeEval = evaluateObservedMediaSize({
      format: classified.format,
      statusCode: details.statusCode,
      contentLength: sizeBytes,
      contentRange,
    });
    if (sizeEval.ignore) return;
    const frameUrl = details.documentUrl || details.initiator || details.originUrl || "";
    if (capturedEntry?.downgraded || hasAnyHttpsDowngrade(details.url, frameUrl)) {
      if (capturedEntry) {
        capturedEntry.headers = [];
        capturedEntry.cookieHeader = "";
        capturedEntry.downgraded = true;
      }
    }
    const bucket = getTabMediaBucket(details.tabId);
    void (async () => {
      const ctx = await resolveTabContext(details.tabId);
      if (tabMedia.get(details.tabId) !== bucket || !ctx.pageUrl) return;
      const matchedHeaders =
        capturedEntry && capturedEntry.url === details.url && !capturedEntry.downgraded
          ? capturedEntry.headers
          : null;
      const matchedCookieHeader =
        capturedEntry && capturedEntry.url === details.url && !capturedEntry.downgraded
          ? capturedEntry.cookieHeader || ""
          : "";
      recordMediaItem(details.tabId, {
        frameId: details.frameId >= 0 ? details.frameId : null,
        nonGet: details.method !== "GET",
        url: details.url,
        format: classified.format,
        downloadable: classified.downloadable,
        sizeBytes: sizeEval.sizeBytes,
        contentType: contentType.split(";")[0].trim() || null,
        pageUrl: ctx.pageUrl,
        frameUrl,
        incognito: ctx.incognito,
        requestHeaders: matchedHeaders,
        capturedCookieHeader: matchedCookieHeader,
      });
      if (details.method === "GET" && (classified.format === "HLS" || classified.format === "DASH")) {
        void inspectManifestForTab(
          details.tabId,
          details.url,
          classified.format,
          ctx.incognito,
          ctx.cookieStoreId,
          details.frameId >= 0 ? details.frameId : null,
        );
      }
    })();
  };

  let beforeRequestAttached = false;
  try {
    api.webRequest.onBeforeRequest.addListener(onBeforeRequestListener, {
      urls: ["http://*/*", "https://*/*"],
    });
    beforeRequestAttached = true;
    api.webRequest.onHeadersReceived.addListener(
      onHeadersReceivedListener,
      { urls: ["http://*/*", "https://*/*"] },
      ["responseHeaders"],
    );
    webRequestSupported = true;
    if (api.webRequest.onBeforeSendHeaders) {
      const registerBeforeSendHeaders = () => {
        try {
          api.webRequest.onBeforeSendHeaders.addListener(
            onBeforeSendHeadersListener,
            { urls: ["http://*/*", "https://*/*"] },
            ["requestHeaders", "extraHeaders"],
          );
          beforeSendHeadersObservesCookie = true;
          return;
        } catch {
          // Firefox 等不支持 "extraHeaders" 标记时回退标准 ["requestHeaders"]（原生已含 Cookie/Referer/Origin）
        }
        try {
          api.webRequest.onBeforeSendHeaders.addListener(
            onBeforeSendHeadersListener,
            { urls: ["http://*/*", "https://*/*"] },
            ["requestHeaders"],
          );
          beforeSendHeadersObservesCookie = bridge.browser === "firefox";
        } catch (err) {
          // 可选请求头捕获不可用时不影响 onBeforeRequest 与 onHeadersReceived
          console.debug("Solen webRequest.onBeforeSendHeaders unavailable", err);
        }
      };
      registerBeforeSendHeaders();
    }
    if (api.webRequest.onErrorOccurred) {
      try {
        api.webRequest.onErrorOccurred.addListener(
          (details) => {
            if (
              details?.requestId &&
              details.error !== "net::ERR_ABORTED" &&
              details.error !== "NS_BINDING_ABORTED"
            ) {
              requests.clearRedirectTarget(details.requestId);
              observedDownloadHeaders.delete(details.requestId);
              observedMediaHeaders.delete(details.requestId);
            }
          },
          { urls: ["http://*/*", "https://*/*"] },
        );
      } catch (err) {
        console.debug("Solen webRequest.onErrorOccurred unavailable", err);
      }
    }
  } catch (err) {
    if (beforeRequestAttached && api.webRequest.onBeforeRequest?.removeListener) {
      try {
        api.webRequest.onBeforeRequest.removeListener(onBeforeRequestListener);
      } catch {
        // 忽略清理异常
      }
    }
    // Safari MV3 非持久背景页不支持或限制 webRequest 时优雅降级为 DOM 媒体扫描、悬浮条与右键投递
    webRequestSupported = false;
    console.debug("Solen webRequest unavailable, falling back to DOM/context menu mode", err);
  }
}

if (api.tabs) {
  api.tabs.onCreated.addListener((tab) => {
    if (tab.id == null || (tab.url && tab.url !== "about:blank")) return;
    const { id, incognito } = tab;
    getTabMediaBucket(id, "", Boolean(incognito));
    const created = documentSequence;
    const parent = (current) => {
      const entry = tabMedia.get(current?.openerTabId);
      if (!entry || entry.document.sequence > created || entry.incognito !== Boolean(incognito)) return null;
      return entry.document;
    };
    // 独立窗口创建时可能尚无 openerTabId。首次导航直接持有查询，避免在应答前丢失来源。
    const opener = tab.openerTabId == null
      ? promisify(api.tabs.get.bind(api.tabs), id).then(parent, () => null)
      : Promise.resolve(parent(tab));
    pendingOpeners.set(id, opener);
    tabOpeners.set(id, opener);
    // Firefox 可能先关闭临时标签，再送达下载请求。
    setTimeout(() => {
      pendingOpeners.delete(id);
      if (tabOpeners.get(id) === opener) tabOpeners.delete(id);
    }, METHOD_CACHE_TTL_MS);
  });
  api.tabs.onRemoved.addListener((tabId) => {
    const wasIncognito = Boolean(tabMedia.get(tabId)?.incognito);
    requests.invalidateTabRedirects(tabId);
    tabOpeners.delete(tabId);
    tabMedia.delete(tabId);
    altBypassByTab.delete(tabId);
    tabLastFeedback.delete(tabId);
    // 无痕标签立即清空所有捕获的敏感请求头；普通标签（target="_blank" 下载页可能先关闭再触发 onDeterminingFilename）短暂延迟后清理
    purgeObservedHeadersForTab(tabId, wasIncognito);
    if (!wasIncognito) {
      setTimeout(() => purgeObservedHeadersForTab(tabId, true), 5_000);
    }
    const t = overlayPushTimers.get(tabId);
    if (t) {
      clearTimeout(t);
      overlayPushTimers.delete(tabId);
    }
    void maybeClearSessionOverlayOverrides(tabId);
  });
  api.tabs.onUpdated.addListener((tabId, changeInfo, tab) => {
    if (changeInfo.url && changeInfo.url !== "about:blank") {
      requests.invalidateTabRedirects(tabId);
    }
    if (changeInfo.status === "loading" || changeInfo.url) {
      const url = changeInfo.url || tab.url;
      // 新标签的初始空白页可能先于目标地址加载。
      if (url && url !== "about:blank") pendingOpeners.delete(tabId);
      tabMedia.delete(tabId);
      tabLastFeedback.delete(tabId);
      getTabMediaBucket(tabId, url, Boolean(tab?.incognito));
    }
  });
}

api.runtime.onMessage.addListener((msg, sender, sendResponse) => {
  if (!msg || typeof msg !== "object") {
    return false;
  }

  // 来自内容脚本：Option / Alt 临时放行按键
  if (msg.type === "alt_bypass") {
    if (sender.tab && typeof sender.tab.id === "number") {
      const tabId = sender.tab.id;
      getTabMediaBucket(tabId, sender.tab.url, Boolean(sender.tab.incognito));
      const targets = altBypassByTab.get(tabId) ?? new Map();
      if (!msg.enabled) {
        targets.delete("");
        targets.delete(msg.url);
        sendResponse({ ok: true });
        return false;
      }
      const click = { until: Date.now() + ALT_BYPASS_WINDOW_MS, owner: Promise.resolve(null) };
      targets.set(msg.url, click);
      altBypassByTab.set(tabId, targets);
      setTimeout(() => {
        if (targets.get(msg.url) === click) targets.delete(msg.url);
        if (!targets.size && altBypassByTab.get(tabId) === targets) altBypassByTab.delete(tabId);
      }, ALT_BYPASS_WINDOW_MS);
    }
    sendResponse({ ok: true });
    return false;
  }

  // 来自内容脚本：DOM 媒体元素元信息
  if (msg.type === "dom_media" && sender.tab && typeof sender.tab.id === "number") {
    const tabId = sender.tab.id;
    const incognito = Boolean(sender.tab.incognito);
    const pageUrl = sender.tab.url || msg.pageUrl || "";
    const frameUrl = sender.url || msg.pageUrl || "";
    const entries = Array.isArray(msg.items) ? msg.items : [];
    for (const entry of entries) {
      const classified = classifyMediaResource(entry.url, entry.contentType || "");
      if (classified) {
        recordMediaItem(tabId, {
          url: entry.url,
          frameId: sender.frameId,
          drm: entry.drm,
          format: classified.format,
          downloadable: classified.downloadable,
          title: entry.title,
          quality: ["HLS", "DASH"].includes(classified.format) ? null : entry.quality,
          width: entry.width ?? null,
          height: entry.height ?? null,
          durationSec: entry.durationSec || null,
          pageUrl,
          frameUrl,
          incognito,
        });
      } else if (entry.drm) {
        const bucket = getTabMediaBucket(tabId, pageUrl, incognito);
        bucket.drmDetected = true;
        bucket.drmSystem = entry.drmSystem || bucket.drmSystem || "DRM";
        scheduleOverlayMediaPush(tabId);
      }
    }
    sendResponse({ ok: true });
    return false;
  }

  // 来自内容脚本：EME DRM 信号（Widevine / FairPlay / PlayReady）
  if (msg.type === "drm_detected" && sender.tab && typeof sender.tab.id === "number") {
    const tabId = sender.tab.id;
    const bucket = getTabMediaBucket(tabId, sender.tab.url || "", Boolean(sender.tab.incognito));
    bucket.drmDetected = true;
    bucket.drmSystem = formatDrmSystem(msg.keySystem || "");
    for (const [url, item] of bucket.items) {
      bucket.items.set(url, {
        ...item,
        drm: true,
        drmSystem: item.drmSystem || bucket.drmSystem,
        variants: [],
        childUrls: [],
        manifestText: null,
        manifestCapturedAt: null,
        status: "drm",
      });
    }
    scheduleOverlayMediaPush(tabId);
    sendResponse({ ok: true });
    return false;
  }

  // 来自内容脚本：查询当前页视频悬浮按钮状态与嗅探到的媒体列表
  if (msg.type === "overlay_get_state" && sender.tab && typeof sender.tab.id === "number") {
    void (async () => {
      await ensureOverlayPrefsLoaded();
      const tabId = sender.tab.id;
      const pageUrl = sender.tab.url || "";
      const frameUrl = sender.url || msg.pageUrl || "";
      const incognito = Boolean(sender.tab.incognito);
      const host = extractHttpHost(pageUrl || frameUrl);
      const enabled = isOverlayEnabledForFrame(pageUrl || frameUrl, frameUrl, incognito);
      const bucket = tabMedia.get(tabId);
      sendResponse({
        ok: true,
        enabled,
        host,
        incognito,
        appRunning,
        canSelectMasterQuality: Boolean(hostCapabilities.preferredQuality),
        drmDetected: Boolean(bucket?.drmDetected),
        drmSystem: bucket?.drmSystem || null,
        media: frameMedia(bucket, sender.frameId, { forUi: true }),
      });
    })();
    return true;
  }

  // 来自内容脚本（仅允许关闭当前站点）或弹窗（可开启/关闭目标标签页站点）：切换视频悬浮按钮开关
  if (msg.type === "overlay_set_site_enabled") {
    void (async () => {
      const popupBaseUrl = api.runtime.getURL("popup/popup.html");
      const senderCleanUrl = typeof sender.url === "string" ? sender.url.split(/[?#]/)[0] : "";
      const isPopupCaller = sender.id === api.runtime.id && senderCleanUrl === popupBaseUrl;
      let host = "";
      // 默认按最保守无痕态兜底：除非明确解析到非无痕目标标签页，否则绝不允许写入 storage.local
      let incognito = true;
      if (!isPopupCaller) {
        if (!sender.tab || typeof sender.tab.id !== "number" || Boolean(msg.enabled) !== false) {
          sendResponse({ ok: false, code: "invalid-caller" });
          return;
        }
        host = extractHttpHost(sender.tab.url || sender.url || "");
        incognito = Boolean(sender.tab.incognito);
      } else {
        let targetTab = null;
        if (typeof msg.tabId === "number" && msg.tabId >= 0) {
          try {
            targetTab = await promisify(api.tabs.get.bind(api.tabs), msg.tabId);
          } catch {
            targetTab = null;
          }
        }
        if (!targetTab) {
          targetTab = await getActiveTabSafe();
        }
        if (targetTab && targetTab.url && extractHttpHost(targetTab.url)) {
          host = extractHttpHost(targetTab.url);
          incognito = Boolean(targetTab.incognito || msg.incognito);
        } else {
          // 查不到有效目标标签页时即使回退 msg.pageUrl，也强制视为无痕态不落盘
          host = extractHttpHost(msg.pageUrl || "");
          incognito = true;
        }
      }
      if (!host) {
        sendResponse({ ok: false, message: i18nMsg("errNoActiveSite", "Current tab is not a configurable website") });
        return;
      }
      const nextEnabled = await setOverlaySiteEnabled(host, Boolean(msg.enabled), incognito);
      sendResponse({ ok: true, host, enabled: nextEnabled, incognito });
    })();
    return true;
  }

  // 来自视频悬浮按钮：下载单条媒体流
  if (msg.type === "overlay_download_media" && sender.tab && typeof sender.tab.id === "number") {
    void (async () => {
      const tabId = sender.tab.id;
      const ctx = await resolveTabContext(tabId, Boolean(sender.tab.incognito));
      const bucket = tabMedia.get(tabId);
      const targetUrl = String(msg.url || "");
      const masterUrl = String(msg.masterUrl || "");
      const senderFrame = sender.frameId ?? null;
      const item = bucket && [...bucket.items.values()].find((entry) =>
        entry.url === targetUrl && entry.frameId === senderFrame);
      const masterItem =
        !item && masterUrl && bucket
          ? [...bucket.items.values()].find(
              (entry) =>
                entry.url === masterUrl &&
                entry.frameId === senderFrame &&
                entry.status === "supported" &&
                !entry.drm &&
                Array.isArray(entry.variants) &&
                entry.variants.some((v) => v && v.url === targetUrl && !v.hasDetachedAudio),
            )
          : null;
      if (bucket?.drmDetected || item?.drm || item?.status === "drm" || masterItem?.drm) {
        sendResponse({
          ok: false,
          accepted: false,
          code: "drm-restricted",
          message: i18nMsg("errDrmRestricted", "DRM-protected media cannot be downloaded"),
        });
        return;
      }
      const differentFrame =
        !item &&
        !masterItem &&
        bucket &&
        [...bucket.items.values()].some((entry) => entry.url === targetUrl);
      if (differentFrame || (item && item.status !== "supported")) {
        sendResponse({
          ok: false,
          accepted: false,
          code: "unsupported-media",
          message: i18nMsg("errUnsupportedMedia", "This media format is not supported for direct download"),
        });
        return;
      }
      if (!targetUrl || !/^https?:\/\//i.test(targetUrl)) {
        sendResponse({
          ok: false,
          accepted: false,
          code: "invalid-url",
          message: i18nMsg("errInvalidUrl", "Invalid download URL"),
        });
        return;
      }
      // 未在 tabMedia 或已验证主清单变体中命中的直链必须经 classifyMediaResource 二次核验，严禁放行 FLV / 切片 / 未知格式
      if (!item && !masterItem) {
        const classified = classifyMediaResource(targetUrl, "");
        if (!classified || !classified.downloadable) {
          sendResponse({
            ok: false,
            accepted: false,
            code: "unsupported-media",
            message: i18nMsg("errUnsupportedMedia", "This media format is not supported for direct download"),
          });
          return;
        }
      }
      try {
        const frameUrl = sender.url || "";
        const contextOwner = item || masterItem;
        const canShareMasterHeaders =
          masterItem &&
          (() => {
            try {
              return new URL(masterItem.url).origin === new URL(targetUrl).origin;
            } catch {
              return false;
            }
          })();
        const effectiveMediaItem = item
          ? item
          : masterItem
            ? {
                url: targetUrl,
                pageUrl: masterItem.pageUrl,
                frameUrl: masterItem.frameUrl,
                requestHeaders: canShareMasterHeaders ? masterItem.requestHeaders : null,
              }
            : null;
        const preferredQuality =
          typeof msg.preferredQuality === "string" ? msg.preferredQuality.trim().slice(0, 16) : null;
        const preferredHeight =
          Number.isInteger(msg.preferredHeight) && msg.preferredHeight > 0 ? msg.preferredHeight : null;
        const reply = await submitSingleDownload({
          mode: "media",
          url: targetUrl,
          pageUrl: contextOwner?.pageUrl || ctx.pageUrl,
          extraSourceUrls: [frameUrl, ctx.pageUrl].filter(Boolean),
          strictSameSiteCookies: !contextOwner,
          filename: contextOwner?.filename || msg.filename || "",
          incognito: ctx.incognito,
          cookieStoreId: ctx.cookieStoreId,
          method: "GET",
          preferredQuality,
          preferredHeight,
          mediaItem: effectiveMediaItem,
        });
        sendResponse(reply);
      } catch (err) {
        const errMsg = err instanceof Error ? err.message : String(err);
        sendResponse({
          ok: false,
          accepted: false,
          ...(isNativeHostForbiddenError(errMsg) ? { code: "host-forbidden" } : {}),
          message: errMsg,
        });
      }
    })();
    return true;
  }

  // 来自视频悬浮按钮：多视频信息流中将单条卡片永久链接交由桌面端解析下载（仅允许顶层 frame 且严格同源）
  if (msg.type === "overlay_download_permalink" && sender.tab && typeof sender.tab.id === "number") {
    void (async () => {
      if (sender.frameId !== 0) {
        sendResponse({
          ok: false,
          accepted: false,
          code: "invalid-caller",
          message: i18nMsg("errInvalidUrl", "Invalid download URL"),
        });
        return;
      }
      const tabId = sender.tab.id;
      const ctx = await resolveTabContext(tabId, Boolean(sender.tab.incognito));
      const bucket = tabMedia.get(tabId);
      if (bucket?.drmDetected) {
        sendResponse({
          ok: false,
          accepted: false,
          code: "drm-restricted",
          message: i18nMsg("errDrmRestricted", "DRM-protected media cannot be downloaded"),
        });
        return;
      }
      const targetUrl = String(msg.url || "").trim();
      let sameOrigin = false;
      try {
        const parsedTarget = new URL(targetUrl);
        const parsedPage = new URL(ctx.pageUrl || sender.tab.url || "");
        const parsedSender = new URL(sender.url || "");
        sameOrigin =
          (parsedTarget.protocol === "http:" || parsedTarget.protocol === "https:") &&
          parsedTarget.origin === parsedPage.origin &&
          parsedTarget.origin === parsedSender.origin;
      } catch {
        sameOrigin = false;
      }
      if (!sameOrigin) {
        sendResponse({
          ok: false,
          accepted: false,
          code: "invalid-url",
          message: i18nMsg("errInvalidUrl", "Invalid download URL"),
        });
        return;
      }
      try {
        const frameUrl = sender.url || "";
        const reply = await submitSingleDownload({
          mode: "manual",
          url: targetUrl,
          pageUrl: ctx.pageUrl,
          extraSourceUrls: [frameUrl, ctx.pageUrl].filter(Boolean),
          strictSameSiteCookies: true,
          filename: "",
          incognito: ctx.incognito,
          cookieStoreId: ctx.cookieStoreId,
          method: "GET",
        });
        sendResponse(reply);
      } catch (err) {
        const errMsg = err instanceof Error ? err.message : String(err);
        sendResponse({
          ok: false,
          accepted: false,
          ...(isNativeHostForbiddenError(errMsg) ? { code: "host-forbidden" } : {}),
          message: errMsg,
        });
      }
    })();
    return true;
  }

  // 来自视频悬浮按钮：将该视频对应的多条可下载流全部提交进批量预览
  if (msg.type === "overlay_download_batch" && sender.tab && typeof sender.tab.id === "number") {
    void (async () => {
      const tabId = sender.tab.id;
      const ctx = await resolveTabContext(tabId, Boolean(sender.tab.incognito));
      const bucket = tabMedia.get(tabId);
      if (bucket?.drmDetected) {
        sendResponse({
          ok: false,
          accepted: false,
          code: "drm-restricted",
          message: i18nMsg("errDrmRestricted", "DRM-protected media cannot be downloaded"),
        });
        return;
      }
      const allItems = frameMedia(bucket, sender.frameId);
      const selected = filterSelectableMediaItems(allItems, Array.isArray(msg.urls) ? msg.urls : []);
      if (selected.length === 0) {
        sendResponse({
          ok: false,
          accepted: false,
          code: "no-downloadable-media",
          message: i18nMsg("errNoDownloadableMedia", "No downloadable media items selected"),
        });
        return;
      }
      try {
        const frameUrl = sender.url || "";
        if (selected.length === 1) {
          const reply = await submitSingleDownload({
            mode: "media",
            url: selected[0].url,
            pageUrl: selected[0].pageUrl || ctx.pageUrl,
            extraSourceUrls: [frameUrl, ctx.pageUrl].filter(Boolean),
            filename: selected[0].filename || "",
            incognito: ctx.incognito,
            cookieStoreId: ctx.cookieStoreId,
            method: "GET",
            mediaItem: selected[0],
          });
          sendResponse(reply);
          return;
        }
        const items = await buildBatchSubmissionItems(selected, {
          pageUrl: ctx.pageUrl,
          extraSourceUrls: [frameUrl].filter(Boolean),
          cookieStoreId: ctx.cookieStoreId,
          incognito: ctx.incognito,
          strictSameSiteCookies: false,
          requestKind: "subresource",
        });
        const reply = await submitBatchDownload({
          pageUrl: ctx.pageUrl,
          pageTitle: ctx.pageTitle,
          incognito: ctx.incognito,
          items,
        });
        sendResponse(reply);
      } catch (err) {
        const errMsg = err instanceof Error ? err.message : String(err);
        sendResponse({
          ok: false,
          accepted: false,
          ...(isNativeHostForbiddenError(errMsg) ? { code: "host-forbidden" } : {}),
          message: errMsg,
        });
      }
    })();
    return true;
  }

  const POPUP_ONLY_TYPES = new Set([
    "popup_choose_video",
    "popup_download_media",
    "popup_download_media_batch",
    "popup_state",
    "popup_open_settings",
    "popup_open_official_url",
    "popup_cookie_set_site",
    "popup_cookie_revoke_all",
    "popup_cookie_respond_request",
  ]);
  if (POPUP_ONLY_TYPES.has(msg.type)) {
    const popupBaseUrl = api.runtime.getURL("popup/popup.html");
    const senderCleanUrl = typeof sender.url === "string" ? sender.url.split(/[?#]/)[0] : "";
    if (sender.id !== api.runtime.id || senderCleanUrl !== popupBaseUrl) {
      sendResponse({ ok: false, accepted: false, code: "invalid-caller" });
      return false;
    }
  }
  if (msg.type === "popup_choose_video") {
    chooseVideo(msg).then(sendResponse, (err) => sendResponse({
      ok: false, accepted: false, message: err instanceof Error ? err.message : String(err),
    }));
    return true;
  }

  // 来自弹窗：获取当前状态、本页嗅探到的媒体列表、站点悬浮开关与普通窗口站点 Cookie 授权信息
  if (msg.type === "popup_state") {
    void (async () => {
      await Promise.all([ensureOverlayPrefsLoaded(), ensureCookieAuthLoaded()]);
      const [state, platformOs, tab] = await Promise.all([
        syncHostAndRules(),
        detectPlatformOs(),
        getActiveTabSafe(),
      ]);
      const tabId = tab?.id ?? -1;
      const bucket = tabMedia.get(tabId);
      const items = bucket
        ? collapseSubordinateMediaItems(Array.from(bucket.items.values())).map(sanitizeMediaItemForUi)
        : [];
      const tabUrl = tab?.url || "";
      const incognito = Boolean(tab?.incognito);
      const siteHost = extractHttpHost(tabUrl);
      const cookieTarget = !incognito && tabUrl ? parseCookieAuthTarget(tabUrl) : null;
      const cookieAuthVerdict =
        !incognito && cookieTarget
          ? checkUrlCookieAuthorization(tabUrl, persistedAuthorizedCookieSites)
          : { authorized: false };
      sendResponse({
        ok: true,
        extensionVersion: EXTENSION_VERSION,
        browser: bridge.browser,
        platformOs,
        capabilities: {
          autoTakeoverSupported,
          webRequestSupported,
        },
        host: state,
        tab: tab
          ? {
              id: tab.id,
              url: tabUrl,
              title: tab.title || "",
              incognito,
              host: siteHost,
            }
          : null,
        overlayEnabled: siteHost ? isOverlayEnabledForTab(tabUrl, incognito) : false,
        overlayDefaultSilent: siteHost ? isDefaultSilentOverlayHost(siteHost) : false,
        cookieAuth: {
          currentSite: cookieTarget ? cookieTarget.site : "",
          currentAuthKey: cookieTarget ? cookieTarget.authKey : "",
          currentAuthorized: Boolean(cookieAuthVerdict.authorized),
          authorizedSites: incognito ? [] : [...persistedAuthorizedCookieSites],
          pendingRequests: incognito ? [] : Array.from(pendingCookieRequests.values()),
        },
        lastFeedback: tabId >= 0 ? consumeTabFeedback(tabId) : null,
        drmDetected: Boolean(bucket?.drmDetected),
        drmSystem: bucket?.drmSystem || null,
        media: items,
      });
    })();
    return true;
  }

  // 来自弹窗：按站点（eTLD+1 或同源 HTTP）授予或撤销普通窗口 Cookie 共享权限
  if (msg.type === "popup_cookie_set_site") {
    void (async () => {
      const tab = await getActiveTabSafe();
      const incognito = Boolean(tab?.incognito || msg.incognito);
      if (incognito) {
        sendResponse({
          ok: false,
          code: "incognito-forbidden",
          message: i18nMsg("cookieAuthIncognitoDisabled", "Site cookie sharing is disabled in private windows"),
        });
        return;
      }
      let authKey = typeof msg.authKey === "string" ? msg.authKey.trim().toLowerCase() : "";
      if (!authKey && typeof msg.pageUrl === "string" && msg.pageUrl) {
        const parsed = parseCookieAuthTarget(msg.pageUrl);
        authKey = parsed ? parsed.authKey : "";
      }
      if (!authKey) {
        sendResponse({
          ok: false,
          code: "invalid-site",
          message: i18nMsg("errNoActiveSite", "Current tab is not a configurable website"),
        });
        return;
      }
      const updated = await setCookieSiteAuthorized(authKey, Boolean(msg.authorized), false);
      if (!updated.ok || !updated.normalizedKey) {
        sendResponse({
          ok: false,
          code: updated.code || "invalid-site",
          message: i18nMsg("errNoActiveSite", "Current tab is not a configurable website"),
        });
        return;
      }
      const normKey = updated.normalizedKey;
      const matchingPending = Array.from(pendingCookieRequests.values()).filter(
        (pending) => pending.authKey === normKey,
      );
      for (const pending of matchingPending) {
        pendingCookieRequests.delete(pending.requestId);
      }
      if (matchingPending.length > 0) {
        updateActionBadge();
        for (const pending of matchingPending) {
          if (msg.authorized) {
            const result = await readAuthorizedNormalSiteCookies(pending.url, {
              sourceUrl: pending.sourceUrl,
              incognito: false,
            });
            void deliverSiteCookiesResultToHost(pending.requestId, {
              ok: result.ok,
              status: result.status,
              code: result.code,
              site: result.site,
              url: result.url,
              cookies: result.cookies,
              cookieHeader: result.cookieHeader,
            });
          } else {
            void deliverSiteCookiesResultToHost(pending.requestId, {
              ok: false,
              status: "denied",
              code: "site-revoked",
              site: pending.site,
              url: pending.url,
              cookies: [],
              cookieHeader: "",
            });
          }
        }
      }
      sendResponse({
        ok: true,
        authorizedSites: updated.sites,
        currentAuthorized: updated.sites.includes(normKey),
      });
    })();
    return true;
  }

  // 来自弹窗：一键撤销全部已授权站点
  if (msg.type === "popup_cookie_revoke_all") {
    void (async () => {
      const tab = await getActiveTabSafe();
      if (tab?.incognito) {
        sendResponse({
          ok: false,
          code: "incognito-forbidden",
          message: i18nMsg("cookieAuthIncognitoDisabled", "Site cookie sharing is disabled in private windows"),
        });
        return;
      }
      const res = await revokeAllAuthorizedCookieSites(false);
      for (const [reqId, pending] of Array.from(pendingCookieRequests.entries())) {
        pendingCookieRequests.delete(reqId);
        void deliverSiteCookiesResultToHost(reqId, {
          ok: false,
          status: "denied",
          code: "site-revoked",
          site: pending.site,
          url: pending.url,
          cookies: [],
          cookieHeader: "",
        });
      }
      updateActionBadge();
      sendResponse({ ok: res.ok, authorizedSites: res.sites });
    })();
    return true;
  }

  // 来自弹窗：确认或拒绝桌面端发起的待授权站点 Cookie 请求
  if (msg.type === "popup_cookie_respond_request") {
    void (async () => {
      const tab = await getActiveTabSafe();
      if (tab?.incognito) {
        sendResponse({
          ok: false,
          code: "incognito-forbidden",
          message: i18nMsg("cookieAuthIncognitoDisabled", "Site cookie sharing is disabled in private windows"),
        });
        return;
      }
      const reqId = String(msg.requestId || "");
      const pending = pendingCookieRequests.get(reqId);
      if (!pending) {
        sendResponse({ ok: false, code: "request-not-found", message: "Cookie request already handled" });
        return;
      }
      const decision = String(msg.decision || "deny");
      // 同一注册域下的挂起请求一并决议
      const siblings = Array.from(pendingCookieRequests.values()).filter(
        (item) => item.authKey === pending.authKey,
      );
      for (const item of siblings) {
        pendingCookieRequests.delete(item.requestId);
      }
      updateActionBadge();

      if (decision === "allow_remember") {
        await setCookieSiteAuthorized(pending.authKey, true, false);
      } else if (decision !== "allow_once") {
        for (const item of siblings) {
          await deliverSiteCookiesResultToHost(item.requestId, {
            ok: false,
            status: "denied",
            code: "user-denied",
            site: item.site,
            url: item.url,
            cookies: [],
            cookieHeader: "",
          });
        }
        sendResponse({
          ok: true,
          decision: "deny",
          authorizedSites: [...persistedAuthorizedCookieSites],
          pendingRequests: Array.from(pendingCookieRequests.values()),
        });
        return;
      }

      for (const item of siblings) {
        const result = await readAuthorizedNormalSiteCookies(item.url, {
          sourceUrl: item.sourceUrl,
          incognito: false,
          transientAllowedKey: decision === "allow_once" ? pending.authKey : "",
        });
        await deliverSiteCookiesResultToHost(item.requestId, {
          ok: result.ok,
          status: result.status,
          code: result.code,
          site: result.site,
          url: result.url,
          cookies: result.cookies,
          cookieHeader: result.cookieHeader,
        });
      }
      sendResponse({
        ok: true,
        decision,
        authorizedSites: [...persistedAuthorizedCookieSites],
        pendingRequests: Array.from(pendingCookieRequests.values()),
      });
    })();
    return true;
  }

  // 来自弹窗：单条媒体下载交接（DRM 条目与仅识别条目严禁提交）
  if (msg.type === "popup_download_media") {
    void (async () => {
      const tab = await getActiveTabSafe();
      const tabId = tab?.id ?? -1;
      const bucket = tabMedia.get(tabId);
      const item = bucket?.items.get(msg.key);
      if (!item || bucket.drmDetected || tabId !== msg.tabId || tab?.url !== msg.pageUrl || item.pageUrl !== tab.url) {
        sendResponse({ ok: false, message: i18nMsg("errNoDownloadableMedia", "No downloadable media items selected") });
        return;
      }
      if (item.status === "drm" || item.drm) {
        sendResponse({
          ok: false,
          code: "drm-restricted",
          message: i18nMsg("errDrmRestricted", "DRM-protected media cannot be downloaded"),
        });
        return;
      }
      if (item.status !== "supported") {
        sendResponse({
          ok: false,
          code: "unsupported-media",
          message: i18nMsg("errUnsupportedMedia", "This media format is not supported for direct download"),
        });
        return;
      }
      const ctx = await resolveTabContext(tabId, Boolean(tab?.incognito));
      try {
        const reply = await submitSingleDownload({
          mode: "media",
          url: item.url,
          pageUrl: item.pageUrl || ctx.pageUrl,
          filename: item.filename || "",
          incognito: ctx.incognito,
          cookieStoreId: ctx.cookieStoreId,
          method: "GET",
          mediaItem: item,
        });
        sendResponse(reply);
      } catch (err) {
        sendResponse({
          ok: false,
          accepted: false,
          message: err instanceof Error ? err.message : String(err),
        });
      }
    })();
    return true;
  }

  // 来自弹窗：多选媒体批量提交（1 条走单任务，2+ 条进批量预览；严禁 DRM 与不可下载项通过）
  if (msg.type === "popup_download_media_batch") {
    void (async () => {
      const tab = await getActiveTabSafe();
      const tabId = tab?.id ?? -1;
      const bucket = tabMedia.get(tabId);
      const keys = Array.isArray(msg.keys) ? msg.keys : [];
      const selected = keys.map((key) => bucket?.items.get(key));
      if (!selected.length || bucket?.drmDetected || tabId !== msg.tabId || tab?.url !== msg.pageUrl ||
          new Set(keys).size !== keys.length || selected.some((item) =>
            !item || item.pageUrl !== tab.url || item.drm || !item.downloadable || item.status !== "supported")) {
        sendResponse({
          ok: false,
          accepted: false,
          code: "no-downloadable-media",
          message: i18nMsg("errNoDownloadableMedia", "No downloadable media items selected"),
        });
        return;
      }
      const ctx = await resolveTabContext(tabId, Boolean(tab?.incognito));
      try {
        if (selected.length === 1) {
          const one = selected[0];
          const reply = await submitSingleDownload({
            mode: "media",
            url: one.url,
            pageUrl: one.pageUrl || ctx.pageUrl,
            filename: one.filename || "",
            incognito: ctx.incognito,
            cookieStoreId: ctx.cookieStoreId,
            method: "GET",
            mediaItem: one,
          });
          sendResponse({ ...reply, kind: "single" });
          return;
        }
        const items = await buildBatchSubmissionItems(selected, {
          pageUrl: ctx.pageUrl,
          cookieStoreId: ctx.cookieStoreId,
          incognito: ctx.incognito,
          strictSameSiteCookies: false,
          requestKind: "subresource",
        });
        const reply = await submitBatchDownload({
          pageUrl: ctx.pageUrl,
          pageTitle: ctx.pageTitle || tab?.title || "",
          incognito: ctx.incognito,
          items,
        });
        sendResponse(reply);
      } catch (err) {
        sendResponse({
          ok: false,
          accepted: false,
          message: err instanceof Error ? err.message : String(err),
        });
      }
    })();
    return true;
  }

  // 来自弹窗：打开官方白名单下载或扩展升级页面
  if (msg.type === "popup_open_official_url") {
    void (async () => {
      const targetUrl = typeof msg.url === "string" ? msg.url.trim() : "";
      if (!isOfficialGuideUrl(targetUrl)) {
        sendResponse({ ok: false, code: "invalid-guide-url", message: "Blocked non-official URL" });
        return;
      }
      try {
        if (api.tabs?.create) {
          await promisify(api.tabs.create.bind(api.tabs), { url: targetUrl });
        }
        sendResponse({ ok: true, url: targetUrl });
      } catch (err) {
        sendResponse({ ok: false, message: err instanceof Error ? err.message : String(err) });
      }
    })();
    return true;
  }

  // 来自弹窗：打开 Solen 桌面端设置「浏览器扩展」组
  if (msg.type === "popup_open_settings") {
    void (async () => {
      try {
        const reply = await bridge.request("open_app", { section: "browser" }, 3000);
        sendResponse(reply);
      } catch (err) {
        sendResponse({ ok: false, message: err instanceof Error ? err.message : String(err) });
      }
    })();
    return true;
  }

  return false;
});

// 启动时同步一次状态、菜单与站点悬浮开关
setupContextMenu();
void ensureOverlayPrefsLoaded();
void ensureCookieAuthLoaded();
void syncHostAndRules();
