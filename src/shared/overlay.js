// 视频悬浮按钮的可见性过滤、办公/会议站默认静默名单、站点开关策略（无痕零持久化）与清晰度直选匹配纯函数。

import { VIDEO_OVERLAY_MIN_HEIGHT, VIDEO_OVERLAY_MIN_WIDTH } from "./constants.js";
import { collapseSubordinateMediaItems } from "./media.js";
import { normalizeHost } from "./rules.js";

/**
 * 高频在线会议、协同文档、云桌面、网页邮箱与在线剪辑域名默认静默名单（支持根域名及子域名匹配）。
 * 命中此名单的站点默认零 Shadow DOM 注入，用户仍可在扩展弹窗手动对当前站点开启。
 */
export const DEFAULT_SILENT_OVERLAY_DOMAINS = Object.freeze([
  // 1. 在线会议与实时音视频协同
  "meet.google.com",
  "zoom.us",
  "zoom.com",
  "teams.microsoft.com",
  "teams.live.com",
  "webex.com",
  "meeting.tencent.com",
  "wemeet.tencent.com",
  "voovmeeting.com",
  "feishu.cn",
  "larksuite.com",
  "dingtalk.com",
  "whereby.com",
  "gather.town",
  "jitsi.org",
  "8x8.vc",
  "chime.aws",
  "gotomeeting.com",
  "discord.com",
  "slack.com",
  // 2. 协同文档、白板与项目管理
  "docs.google.com",
  "drive.google.com",
  "sheets.google.com",
  "slides.google.com",
  "office.com",
  "office365.com",
  "sharepoint.com",
  "onedrive.live.com",
  "notion.so",
  "notion.site",
  "figma.com",
  "miro.com",
  "canva.com",
  "airtable.com",
  "coda.io",
  "linear.app",
  "atlassian.net",
  "confluence.com",
  "trello.com",
  "asana.com",
  "monday.com",
  "clickup.com",
  "kdocs.cn",
  "wps.cn",
  "shimo.im",
  "yuque.com",
  "wolai.com",
  "excalidraw.com",
  "tldraw.com",
  // 3. 云桌面、远程控制与云端 IDE / 控制台
  "remotedesktop.google.com",
  "parsec.app",
  "w365.microsoft.com",
  "citrix.com",
  "anydesk.com",
  "teamviewer.com",
  "github.dev",
  "codespaces.new",
  "stackblitz.com",
  "codesandbox.io",
  "replit.com",
  "gitpod.io",
  "idx.google.com",
  "console.cloud.google.com",
  "portal.azure.com",
  "dash.cloudflare.com",
  "aws.amazon.com",
  // 4. 网页邮箱
  "mail.google.com",
  "outlook.live.com",
  "outlook.office.com",
  "outlook.office365.com",
  "mail.yahoo.com",
  "proton.me",
  "tuta.com",
  "fastmail.com",
  "icloud.com",
  "mail.qq.com",
  "exmail.qq.com",
  "mail.163.com",
  "mail.126.com",
  "zoho.com",
  // 5. 在线剪辑与录播导播工作台
  "clipchamp.com",
  "capcut.com",
  "jianying.com",
  "descript.com",
  "wevideo.com",
  "kapwing.com",
  "veed.io",
  "riverside.fm",
  "streamyard.com",
  "restream.io",
  "vdo.ninja",
  "photopea.com",
]);

/**
 * 判断站点主机是否命中内置办公/会议/云桌面/邮箱/在线剪辑默认静默名单。
 *
 * @param {string} host
 * @returns {boolean}
 */
export function isDefaultSilentOverlayHost(host) {
  const normalized = normalizeHost(host);
  if (!normalized) {
    return false;
  }
  for (const domain of DEFAULT_SILENT_OVERLAY_DOMAINS) {
    if (normalized === domain || normalized.endsWith(`.${domain}`)) {
      return true;
    }
  }
  return false;
}

/**
 * 判断某个 `<video>` 元素是否满足注入悬浮下载条的条件：
 * - 逻辑宽高均不低于阈值（过滤微小图标、装饰动画与跟踪像素）；
 * - 处于可见态（非 display:none / visibility:hidden / opacity === 0）；
 * - 不处于全屏态（Fullscreen）或画中画态（Picture-in-Picture）。
 *
 * @param {{
 *   width: number,
 *   height: number,
 *   visible?: boolean,
 *   opacity?: number,
 *   inFullscreen?: boolean,
 *   inPictureInPicture?: boolean,
 *   minWidth?: number,
 *   minHeight?: number,
 * }} metrics
 * @returns {boolean}
 */
export function shouldAttachVideoOverlay(metrics) {
  if (!metrics || typeof metrics !== "object") {
    return false;
  }
  if (metrics.inFullscreen || metrics.inPictureInPicture) {
    return false;
  }
  if (metrics.visible === false) {
    return false;
  }
  if (typeof metrics.opacity === "number" && metrics.opacity <= 0.05) {
    return false;
  }
  const minW = Number(metrics.minWidth ?? VIDEO_OVERLAY_MIN_WIDTH);
  const minH = Number(metrics.minHeight ?? VIDEO_OVERLAY_MIN_HEIGHT);
  const w = Number(metrics.width);
  const h = Number(metrics.height);
  if (!Number.isFinite(w) || !Number.isFinite(h)) {
    return false;
  }
  return w >= minW && h >= minH;
}

/**
 * 计算视频悬浮条在视口中的安全定位，确保：
 * - 视频与视口的可见交集达到最小可用尺寸（避免只剩底部播放栏露出时硬钉在顶部）；
 * - 悬浮条严格留在视频右上角内侧且远离底部原生控制栏与全屏按钮（预留底部 56px），不漂移到视频外部。
 * 无法安全摆放时返回 null（隐藏悬浮条）。
 *
 * @param {{ top: number, bottom: number, left: number, right: number, width: number, height: number }} rect
 * @param {{ width: number, height: number }} viewport
 * @returns {{ top: number, right: number } | null}
 */
export function computeVideoOverlayPosition(rect, viewport) {
  if (!rect || !viewport) {
    return null;
  }
  if (rect.width < VIDEO_OVERLAY_MIN_WIDTH || rect.height < VIDEO_OVERLAY_MIN_HEIGHT) {
    return null;
  }
  const visTop = Math.max(0, rect.top);
  const visBottom = Math.min(viewport.height, rect.bottom);
  const visLeft = Math.max(0, rect.left);
  const visRight = Math.min(viewport.width, rect.right);
  const visHeight = visBottom - visTop;
  const visWidth = visRight - visLeft;
  if (visHeight < 96 || visWidth < 160) {
    return null;
  }
  // 底部预留 56px 原生播放控制栏与全屏按钮区域 + 悬浮条自身高 34px
  const BAR_HEIGHT = 34;
  const BOTTOM_CONTROLS_RESERVE = 56;
  const minTop = Math.max(8, rect.top + 10);
  const maxTop = Math.min(viewport.height - BAR_HEIGHT - 8, rect.bottom - BOTTOM_CONTROLS_RESERVE - BAR_HEIGHT);
  if (minTop > maxTop) {
    return null;
  }
  const right = Math.max(8, viewport.width - Math.min(viewport.width, rect.right) + 10);
  return {
    top: Math.round(minTop),
    right: Math.round(right),
  };
}

/**
 * 综合计算指定站点的视频悬浮按钮启用状态与原因：
 * 优先级：无痕会话覆盖 > 用户显式关闭 > 用户显式开启 > 默认静默名单 > 默认开启。
 *
 * @param {string} host
 * @param {{
 *   persistedDisabledHosts?: string[],
 *   persistedEnabledHosts?: string[],
 *   sessionOverrides?: Record<string, boolean>,
 * }} [prefs]
 * @returns {{
 *   enabled: boolean,
 *   defaultSilent: boolean,
 *   reason: "invalid-host" | "session-override" | "user-disabled" | "user-enabled" | "default-silent" | "default-enabled",
 * }}
 */
export function resolveOverlaySitePolicy(
  host,
  { persistedDisabledHosts = [], persistedEnabledHosts = [], sessionOverrides = {} } = {},
) {
  const normalized = normalizeHost(host);
  if (!normalized) {
    return { enabled: false, defaultSilent: false, reason: "invalid-host" };
  }
  const defaultSilent = isDefaultSilentOverlayHost(normalized);
  if (sessionOverrides && Object.prototype.hasOwnProperty.call(sessionOverrides, normalized)) {
    const disabled = Boolean(sessionOverrides[normalized]);
    return { enabled: !disabled, defaultSilent, reason: "session-override" };
  }
  if (Array.isArray(persistedDisabledHosts) && persistedDisabledHosts.some((h) => normalizeHost(h) === normalized)) {
    return { enabled: false, defaultSilent, reason: "user-disabled" };
  }
  if (Array.isArray(persistedEnabledHosts) && persistedEnabledHosts.some((h) => normalizeHost(h) === normalized)) {
    return { enabled: true, defaultSilent, reason: "user-enabled" };
  }
  if (defaultSilent) {
    return { enabled: false, defaultSilent: true, reason: "default-silent" };
  }
  return { enabled: true, defaultSilent: false, reason: "default-enabled" };
}

/**
 * 判断指定站点当前是否禁用了视频悬浮按钮。
 *
 * @param {string} host
 * @param {string[]} persistedDisabledHosts 普通窗口持久化禁用列表
 * @param {Record<string, boolean>} [sessionOverrides] 无痕会话内存覆盖（true=禁用，false=开启）
 * @param {string[]} [persistedEnabledHosts] 普通窗口在默认静默站点手动开启列表
 * @returns {boolean}
 */
export function isOverlayDisabledForHost(
  host,
  persistedDisabledHosts,
  sessionOverrides = {},
  persistedEnabledHosts = [],
) {
  return !resolveOverlaySitePolicy(host, {
    persistedDisabledHosts,
    persistedEnabledHosts,
    sessionOverrides,
  }).enabled;
}

/**
 * 处理「在此网站关闭/开启视频悬浮按钮」切换：
 * - 普通窗口（`incognito === false`）：
 *   - 默认静默站点开启时写入 `persistedEnabledHosts`、关闭时从中移除；
 *   - 常规默认开启站点关闭时写入 `persistedDisabledHosts`、开启时从中移除；
 * - 无痕/私密窗口（`incognito === true`）：**严禁修改任何持久化列表**，返回 `shouldPersist: false`，
 *   仅在内存 `sessionOverrides` 中记录当前会话覆盖，杜绝向 `storage.local` 泄露无痕浏览过的域名。
 *
 * @param {{
 *   host: string,
 *   enabled: boolean,
 *   incognito: boolean,
 *   persistedDisabledHosts?: string[],
 *   persistedEnabledHosts?: string[],
 *   sessionOverrides?: Record<string, boolean>,
 * }} params
 * @returns {{
 *   persistedDisabledHosts: string[],
 *   persistedEnabledHosts: string[],
 *   sessionOverrides: Record<string, boolean>,
 *   shouldPersist: boolean,
 *   disabled: boolean,
 * }}
 */
export function applyOverlaySiteToggle({
  host,
  enabled,
  incognito,
  persistedDisabledHosts = [],
  persistedEnabledHosts = [],
  sessionOverrides = {},
}) {
  const normalized = normalizeHost(host);
  const nextDisabled = Array.isArray(persistedDisabledHosts)
    ? Array.from(new Set(persistedDisabledHosts.map(normalizeHost).filter(Boolean))).sort()
    : [];
  const nextEnabled = Array.isArray(persistedEnabledHosts)
    ? Array.from(new Set(persistedEnabledHosts.map(normalizeHost).filter(Boolean))).sort()
    : [];
  const nextSession = { ...(sessionOverrides || {}) };
  if (!normalized) {
    return {
      persistedDisabledHosts: nextDisabled,
      persistedEnabledHosts: nextEnabled,
      sessionOverrides: nextSession,
      shouldPersist: false,
      disabled: true,
    };
  }
  if (incognito) {
    // 无痕红线：绝不写入或改动任何持久化列表，仅写内存 sessionOverrides
    nextSession[normalized] = !enabled;
    return {
      persistedDisabledHosts: nextDisabled,
      persistedEnabledHosts: nextEnabled,
      sessionOverrides: nextSession,
      shouldPersist: false,
      disabled: !enabled,
    };
  }
  // 普通窗口操作绝不触碰或清除无痕会话的 sessionOverrides，严格保持会话隔离
  const filteredDisabled = nextDisabled.filter((h) => h !== normalized);
  const filteredEnabled = nextEnabled.filter((h) => h !== normalized);
  const isSilentByDefault = isDefaultSilentOverlayHost(normalized);
  if (enabled) {
    if (isSilentByDefault) {
      filteredEnabled.push(normalized);
      filteredEnabled.sort();
    }
  } else if (!isSilentByDefault) {
    filteredDisabled.push(normalized);
    filteredDisabled.sort();
  }
  return {
    persistedDisabledHosts: filteredDisabled,
    persistedEnabledHosts: filteredEnabled,
    sessionOverrides: nextSession,
    shouldPersist: true,
    disabled: !enabled,
  };
}

function parseQualityPixels(qualityLabel, width, height) {
  if (Number.isFinite(width) && Number.isFinite(height) && width > 0 && height > 0) {
    return Math.min(Number(width), Number(height));
  }
  if (Number.isFinite(height) && height > 0) {
    return Number(height);
  }
  const m = String(qualityLabel || "").match(/(\d+)p/i);
  return m ? Number(m[1]) : 0;
}

function qualityScore(item) {
  return parseQualityPixels(item?.quality, item?.width, item?.height);
}

/**
 * 格式化码率（bps -> Mbps / Kbps）。
 *
 * @param {number | null | undefined} bps
 * @returns {string | null}
 */
export function formatBitrate(bps) {
  if (!Number.isFinite(bps) || bps <= 0) {
    return null;
  }
  if (bps >= 1_000_000) {
    return `${(bps / 1_000_000).toFixed(1)} Mbps`;
  }
  return `${Math.round(bps / 1000)} Kbps`;
}

/**
 * 将视频关联的可下载流及 HLS/DASH 清单变体汇总为可直接下拉点选的清晰度/流选项列表。
 * - 无分离音轨的 HLS 变体直接指向对应子播放列表 `url`，实现一键直下；
 * - 含分离音轨的 HLS 或 DASH 变体指向主清单 `masterUrl`，并携带 `preferredQuality` / `preferredHeight`。
 *
 * @param {Array<Record<string, any>>} downloadableItems
 * @param {{ allowMasterQualityHint?: boolean }} [options]
 */
export function buildOverlayQualityOptions(downloadableItems, options = {}) {
  if (!Array.isArray(downloadableItems) || downloadableItems.length === 0) {
    return [];
  }
  const allowMasterQualityHint = Boolean(options.allowMasterQualityHint);
  const collapsed = collapseSubordinateMediaItems(downloadableItems);
  const rawOptions = [];
  for (const item of collapsed) {
    if (!item || !item.url || item.drm || item.downloadable === false) {
      continue;
    }
    const format = item.format || "MEDIA";
    const filename = item.filename || "";
    const variants = Array.isArray(item.variants) ? item.variants : [];
    const usableVariants = variants.filter(
      (v) => v && v.quality && ((!v.hasDetachedAudio && typeof v.url === "string" && v.url) || allowMasterQualityHint),
    );
    if (usableVariants.length >= 2) {
      for (const v of usableVariants) {
        const score = parseQualityPixels(v.quality, v.width, v.height);
        const directSubUrl = !v.hasDetachedAudio && typeof v.url === "string" && v.url ? v.url : null;
        rawOptions.push({
          quality: v.quality,
          score,
          format,
          bandwidth: v.bandwidth ?? null,
          sizeBytes: null,
          durationSec: item.durationSec ?? null,
          filename,
          url: directSubUrl || item.url,
          masterUrl: item.url,
          preferredQuality: v.quality,
          preferredHeight: score > 0 ? score : null,
        });
      }
      continue;
    }
    const score = qualityScore(item);
    const quality = item.quality || (score > 0 ? `${score}p` : null);
    rawOptions.push({
      quality,
      score,
      format,
      bandwidth: null,
      sizeBytes: item.sizeBytes ?? null,
      durationSec: item.durationSec ?? null,
      filename,
      url: item.url,
      masterUrl: null,
      preferredQuality: quality,
      preferredHeight: score > 0 ? score : null,
    });
  }

  rawOptions.sort((a, b) => {
    if (b.score !== a.score) return b.score - a.score;
    if ((b.bandwidth || 0) !== (a.bandwidth || 0)) return (b.bandwidth || 0) - (a.bandwidth || 0);
    return (b.sizeBytes || 0) - (a.sizeBytes || 0);
  });

  const deduped = [];
  const seen = new Set();
  for (const opt of rawOptions) {
    const key = `${opt.url}|${opt.preferredQuality || ""}`;
    if (seen.has(key)) continue;
    seen.add(key);
    deduped.push({
      id: `${deduped.length}:${opt.preferredQuality || opt.format}:${opt.url}`,
      ...opt,
    });
  }
  return deduped;
}

const GENERIC_MEDIA_TOKENS = new Set([
  "video",
  "videos",
  "audio",
  "media",
  "stream",
  "streams",
  "playlist",
  "master",
  "index",
  "manifest",
  "poster",
  "thumb",
  "thumbnail",
  "preview",
  "default",
  "content",
  "uploads",
  "static",
  "assets",
  "public",
  "images",
  "image",
]);

/**
 * 从 URL 或属性字符串中提取具有区分度的媒体 ID Token（长度 >= 8 的数字串或含数字的字母数字混合串），
 * 用于在多视频信息流页面中将 `<video poster>` / 邻近缩略图与网络嗅探流精确配对。
 *
 * @param {string | null | undefined} raw
 * @returns {string[]}
 */
export function extractMediaIdTokens(raw) {
  const text = String(raw || "").trim();
  if (!text) {
    return [];
  }
  let target = text;
  try {
    const parsed = new URL(text);
    target = `${parsed.pathname} ${parsed.search}`;
  } catch {
    // 非完整 URL 时直接按原始字符串提取
  }
  const tokens = new Set();
  for (const match of target.matchAll(/[A-Za-z0-9_-]{8,}/g)) {
    const seg = match[0];
    const lower = seg.toLowerCase();
    if (GENERIC_MEDIA_TOKENS.has(lower)) continue;
    // 至少包含数字（纯英文长单词如 "ext_tw_video_thumb" 不是唯一媒体 ID）
    if (!/\d/.test(seg)) continue;
    tokens.add(lower);
    // 同时拆分下划线/连字符子段，提取其中的长数字/混合 ID
    for (const part of lower.split(/[_-]+/)) {
      if (part.length >= 8 && /\d/.test(part) && !GENERIC_MEDIA_TOKENS.has(part)) {
        tokens.add(part);
      }
    }
  }
  return Array.from(tokens);
}

/**
 * 在多 `<video>` 页面中，为单个 MSE（`blob:`）视频从本 frame 已嗅探流池中精确归属属于它自己的流，
 * 避免将全页所有其他视频的流全部塞进当前视频的悬浮窗下拉菜单。
 *
 * 归属优先级：
 * 1. 单视频页面或流池仅 1 条：直接返回；
 * 2. 媒体 ID Token 精确命中（如 poster URL 与 m3u8 URL 共享同一媒体 ID）；
 * 3. 物理元数据精确匹配（分辨率宽高 + 时长）；
 * 4. 播放/加载活跃时间窗口内最近捕获的单条流；
 * 5. 无法唯一归属时返回空数组（由调用方降级到卡片永久链接或弹窗入口，绝不倾倒全页全部流）。
 *
 * @param {{
 *   videoCount: number,
 *   directUrls?: string[],
 *   otherDirectUrls?: string[],
 *   hintUrls?: string[],
 *   videoWidth?: number,
 *   videoHeight?: number,
 *   durationSec?: number | null,
 *   activeAt?: number | null,
 *   isPlaying?: boolean,
 * }} videoMeta
 * @param {Array<Record<string, any>>} downloadablePool
 * @returns {Array<Record<string, any>>}
 */
export function matchMediaForVideoElement(videoMeta, downloadablePool) {
  const pool = Array.isArray(downloadablePool)
    ? downloadablePool.filter((i) => i && i.status === "supported" && !i.drm && i.downloadable !== false)
    : [];
  if (pool.length === 0) {
    return [];
  }
  const directSet = new Set(Array.isArray(videoMeta?.directUrls) ? videoMeta.directUrls : []);
  if (directSet.size > 0) {
    return pool.filter((item) => directSet.has(item.url));
  }
  const otherSet = new Set(Array.isArray(videoMeta?.otherDirectUrls) ? videoMeta.otherDirectUrls : []);
  const unowned = pool.filter((item) => !otherSet.has(item.url));
  if (unowned.length === 0) {
    return [];
  }
  if ((videoMeta?.videoCount ?? 1) <= 1 || unowned.length === 1) {
    return unowned;
  }

  // 1. 媒体 ID Token 精确匹配（poster / 邻近缩略图 URL 与流 URL 共享 ID）
  const hintTokens = new Set();
  for (const hint of Array.isArray(videoMeta?.hintUrls) ? videoMeta.hintUrls : []) {
    for (const tok of extractMediaIdTokens(hint)) {
      hintTokens.add(tok);
    }
  }
  if (hintTokens.size > 0) {
    const tokenMatched = unowned.filter((item) => {
      const urlTokens = extractMediaIdTokens(item.url);
      return urlTokens.some((tok) => hintTokens.has(tok));
    });
    if (tokenMatched.length > 0) {
      return tokenMatched;
    }
  }

  // 2. 物理元数据匹配（分辨率 + 时长）
  const vw = Number(videoMeta?.videoWidth || 0);
  const vh = Number(videoMeta?.videoHeight || 0);
  const vDur = Number.isFinite(videoMeta?.durationSec) && videoMeta.durationSec > 0
    ? Math.round(videoMeta.durationSec)
    : null;
  if ((vw > 0 && vh > 0) || vDur !== null) {
    const scored = unowned.map((item) => {
      let score = 0;
      if (vDur !== null && Number.isFinite(item.durationSec) && item.durationSec > 0) {
        const diff = Math.abs(Math.round(item.durationSec) - vDur);
        if (diff <= 1) score += 6;
        else if (diff <= 3) score += 3;
        else score -= 4;
      }
      if (vw > 0 && vh > 0) {
        const variants = Array.isArray(item.variants) ? item.variants : [];
        const exactMatch =
          (item.width === vw && item.height === vh) ||
          variants.some((v) => v && v.width === vw && v.height === vh);
        const shortSide = Math.min(vw, vh);
        const shortMatch =
          !exactMatch &&
          (Math.min(item.width || 0, item.height || 0) === shortSide ||
            variants.some((v) => v && v.width > 0 && v.height > 0 && Math.min(v.width, v.height) === shortSide));
        if (exactMatch) score += 5;
        else if (shortMatch) score += 2;
      }
      return { item, score };
    });
    const bestScore = Math.max(...scored.map((s) => s.score));
    if (bestScore >= 5) {
      const winners = scored.filter((s) => s.score === bestScore).map((s) => s.item);
      if (winners.length === 1) {
        return winners;
      }
    }
  }

  // 3. 播放/加载活跃时间窗口匹配（仅保留时间差最近的单条流）
  const activeAt = Number(videoMeta?.activeAt || 0);
  if (activeAt > 0) {
    let bestItem = null;
    let bestDelta = 4000;
    for (const item of unowned) {
      const seenAt = Number(item.seenAt || 0);
      if (seenAt <= 0) continue;
      const delta = Math.abs(seenAt - activeAt);
      if (delta <= bestDelta) {
        bestDelta = delta;
        bestItem = item;
      }
    }
    if (bestItem) {
      return [bestItem];
    }
  }

  return [];
}

/**
 * 为页面 `<video>` 元素匹配可供悬浮按钮展示与一键交接的媒体候选。
 *
 * @param {string[]} videoSources
 * @param {Array<Record<string, any>>} tabMediaItems
 * @param {{ videoDrm?: boolean, pageDrm?: boolean, drmSystem?: string | null }} [drmInfo]
 * @returns {{
 *   drm: boolean,
 *   drmSystem: string | null,
 *   downloadable: Array<Record<string, any>>,
 *   allItems: Array<Record<string, any>>,
 *   bestItem: Record<string, any> | null,
 * }}
 */
export function selectOverlayMediaForVideo(videoSources, tabMediaItems, drmInfo = {}) {
  const items = Array.isArray(tabMediaItems) ? tabMediaItems : [];
  const drmDetected = Boolean(drmInfo.videoDrm || drmInfo.pageDrm || items.some((i) => i.drm || i.status === "drm"));
  const drmSystem = drmInfo.drmSystem || items.find((i) => i.drmSystem)?.drmSystem || (drmDetected ? "DRM" : null);
  if (drmDetected) {
    return {
      drm: true,
      drmSystem,
      downloadable: [],
      allItems: items,
      bestItem: null,
    };
  }
  const srcSet = new Set(
    (Array.isArray(videoSources) ? videoSources : []).filter((u) => typeof u === "string" && /^https?:\/\//i.test(u)),
  );
  const downloadable = collapseSubordinateMediaItems(
    items.filter((i) => i && i.status === "supported" && !i.drm && i.downloadable !== false),
  ).sort((a, b) => {
    const aMatch = srcSet.has(a.url) ? 1 : 0;
    const bMatch = srcSet.has(b.url) ? 1 : 0;
    if (aMatch !== bMatch) return bMatch - aMatch;
    const qDiff = qualityScore(b) - qualityScore(a);
    if (qDiff !== 0) return qDiff;
    return (b.sizeBytes || 0) - (a.sizeBytes || 0);
  });
  const qualityOptions = buildOverlayQualityOptions(downloadable, {
    allowMasterQualityHint: Boolean(drmInfo.allowMasterQualityHint),
  });
  return {
    drm: false,
    drmSystem: null,
    downloadable,
    qualityOptions,
    allItems: items,
    bestItem: downloadable[0] || null,
  };
}
