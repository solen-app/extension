// Solen 内容脚本（自包含，无外部 import）：
// 1. 追踪 Option / Alt 修饰键，按下点击下载链接时即时通知后台放行给浏览器；
// 2. 扫描页面 <video>/<audio>/<source> 收集分辨率（精确宽高）与时长；
// 3. 监听 EME encrypted 事件识别页面与单视频 DRM 保护并通知后台禁用下载；
// 4. 响应右键「下载全部链接」采集当前选区（优先）或整页链接；
// 5. 使用 Shadow DOM 为页面可见且尺寸达标的 <video> 注入克制的悬浮下载操作条（不污染页面样式、不遮挡原生控制栏与全屏、支持一键在此网站关闭）。

(() => {
  const api = typeof globalThis.browser !== "undefined" ? globalThis.browser : globalThis.chrome;
  if (!api || !api.runtime) {
    return;
  }

  const VIDEO_MIN_WIDTH = 200;
  const VIDEO_MIN_HEIGHT = 120;
  const OVERLAY_HOST_TAG = "solen-video-overlay-root";

  function msg(key, substitutions, fallback) {
    try {
      const text = api.i18n?.getMessage?.(key, substitutions);
      if (text) return text;
    } catch {
      // 扩展上下文失效时使用回退文案
    }
    return fallback;
  }

  function sendBg(payload) {
    try {
      if (typeof globalThis.browser !== "undefined") {
        return api.runtime.sendMessage(payload);
      }
      return new Promise((resolve) => {
        api.runtime.sendMessage(payload, (res) => {
          if (api.runtime.lastError) {
            resolve(null);
          } else {
            resolve(res ?? null);
          }
        });
      });
    } catch {
      return Promise.resolve(null);
    }
  }

  // ---------- 1. Option / Alt 临时放行 ----------

  // 点击前通知后台，避免同一标签页紧接着的普通下载也被放行。
  function notifyAltBypass(event) {
    if (!event.isTrusted) return;
    const link = event.composedPath().find((node) => node instanceof HTMLAnchorElement);
    const href = link?.href?.split("#")[0] || "";
    // 按钮与页内锚点可能由点击事件生成下载地址，下一次普通点击会清除这次放行。
    const target = /^https?:\/\//i.test(href) && href !== location.href.split("#")[0] ? href : "";
    void sendBg({ type: "alt_bypass", enabled: event.altKey, url: target }).catch((err) => {
      window.reportError(err);
    });
  }

  window.addEventListener("mousedown", notifyAltBypass, true);
  window.addEventListener("click", notifyAltBypass, true);

  // ---------- 2. EME DRM 与 DOM 媒体扫描 ----------

  /** @type {WeakSet<HTMLMediaElement>} 明确触发过 EME / mediaKeys 的单个媒体元素 */
  const drmElements = new WeakSet();
  /** @type {WeakMap<HTMLMediaElement, number>} 记录每个媒体元素最近一次加载/播放活跃时间戳 */
  const mediaActiveAt = new WeakMap();

  function markMediaActive(event) {
    const target = event?.target;
    if (target instanceof HTMLMediaElement) {
      mediaActiveAt.set(target, Date.now());
    }
  }

  function reportDrm(keySystem, targetEl) {
    if (targetEl instanceof HTMLMediaElement) {
      drmElements.add(targetEl);
    }
    overlayState.drmDetected = true;
    if (keySystem && !overlayState.drmSystem) {
      overlayState.drmSystem = String(keySystem);
    }
    try {
      api.runtime.sendMessage({
        type: "drm_detected",
        keySystem: String(keySystem || "DRM"),
      });
    } catch {
      // 忽略扩展上下文失效
    }
    scheduleOverlaySync();
  }

  document.addEventListener(
    "encrypted",
    (event) => {
      const target = event.target;
      const keySystem =
        (target && target.mediaKeys && target.mediaKeys.keySystem) ||
        event.initDataType ||
        "DRM";
      reportDrm(keySystem, target instanceof HTMLMediaElement ? target : null);
    },
    true,
  );

  function extractMediaElementUrls(el) {
    const urls = new Set();
    if (el.currentSrc && /^https?:\/\//i.test(el.currentSrc)) {
      urls.add(el.currentSrc);
    }
    if (el.src && /^https?:\/\//i.test(el.src)) {
      urls.add(el.src);
    }
    for (const srcEl of el.querySelectorAll("source[src]")) {
      const src = srcEl.getAttribute("src");
      if (src) {
        try {
          const abs = new URL(src, location.href).href;
          if (/^https?:\/\//i.test(abs)) {
            urls.add(abs);
          }
        } catch {
          // 忽略无效相对地址
        }
      }
    }
    return Array.from(urls);
  }

  function scanDomMedia() {
    const nodes = document.querySelectorAll("video, audio");
    if (nodes.length === 0) {
      return;
    }
    const items = [];
    for (const el of nodes) {
      const durationSec =
        Number.isFinite(el.duration) && el.duration > 0 ? Math.round(el.duration) : null;
      let quality = null;
      let width = null;
      let height = null;
      if (el instanceof HTMLVideoElement && el.videoWidth > 0 && el.videoHeight > 0) {
        width = el.videoWidth;
        height = el.videoHeight;
        quality = `${Math.min(width, height)}p`;
      }
      if (el.mediaKeys) {
        reportDrm(el.mediaKeys.keySystem || "DRM", el);
      }
      const urls = extractMediaElementUrls(el);
      for (const url of urls) {
        const heading = el.previousElementSibling;
        const title = (el.getAttribute("aria-label") || el.title ||
          (heading?.matches("h1,h2,h3,h4,h5,h6") ? heading.textContent : "")).replace(/\s+/g, " ").trim().slice(0, 64);
        const current = url === el.currentSrc;
        items.push({ url, title, ...(current ? { quality, width, height, durationSec } : {}) });
      }
    }
    if (items.length > 0) {
      try {
        api.runtime.sendMessage({
          type: "dom_media",
          pageUrl: location.href,
          items,
        });
      } catch {
        // 忽略扩展上下文失效
      }
    }
    scheduleOverlaySync();
  }

  // ---------- 3. 页面 / 选区链接采集（右键「下载全部链接」） ----------

  function extractAnchorEntry(el) {
    const rawHref = el.getAttribute("href") || el.href || "";
    const trimmed = String(rawHref).trim();
    if (!trimmed) return null;
    return {
      href: trimmed,
      text: (el.textContent || el.getAttribute("title") || el.getAttribute("aria-label") || "").trim(),
      download: el.getAttribute("download") || "",
    };
  }

  function collectSelectionLinks() {
    const sel = window.getSelection?.();
    if (!sel || sel.isCollapsed || sel.rangeCount === 0) {
      return [];
    }
    const entries = [];
    const seenNodes = new Set();
    for (let i = 0; i < sel.rangeCount; i++) {
      const range = sel.getRangeAt(i);
      const ancestor = range.commonAncestorContainer;
      const rootEl = ancestor.nodeType === Node.ELEMENT_NODE ? ancestor : ancestor.parentElement;
      if (!rootEl) continue;
      // 若选区落在一个 <a> 内部，直接采集该 <a>
      const closestAnchor = rootEl.closest?.("a[href], area[href]");
      if (closestAnchor && !seenNodes.has(closestAnchor)) {
        seenNodes.add(closestAnchor);
        const item = extractAnchorEntry(closestAnchor);
        if (item) entries.push(item);
      }
      const candidates = rootEl.querySelectorAll?.("a[href], area[href]") || [];
      for (const node of candidates) {
        if (seenNodes.has(node)) continue;
        let intersects = false;
        try {
          intersects = range.intersectsNode(node);
        } catch {
          intersects = false;
        }
        if (intersects) {
          seenNodes.add(node);
          const item = extractAnchorEntry(node);
          if (item) entries.push(item);
        }
      }
    }
    return entries;
  }

  function collectPageLinks(selectionOnly = false) {
    const fromSelection = collectSelectionLinks();
    if (fromSelection.length > 0 || selectionOnly) {
      return { fromSelection: true, links: fromSelection };
    }
    const entries = [];
    for (const el of document.querySelectorAll("a[href], area[href]")) {
      const item = extractAnchorEntry(el);
      if (item) entries.push(item);
    }
    return { fromSelection: false, links: entries };
  }

  // ---------- 4. Shadow DOM 视频悬浮下载条 ----------

  const overlayState = {
    initialized: false,
    enabled: false,
    canSelectMasterQuality: false,
    drmDetected: false,
    drmSystem: null,
    media: [],
  };

  /** @type {HTMLElement | null} */
  let overlayRootHost = null;
  /** @type {ShadowRoot | null} */
  let overlayShadow = null;
  /** @type {HTMLElement | null} */
  let overlayLayer = null;
  /**
   * @type {Map<HTMLVideoElement, {
   *   bar: HTMLElement,
   *   menu: HTMLElement,
   *   menuOpen: boolean,
   *   videoHovered: boolean,
   *   barHovered: boolean,
   *   hideTimer: number | null,
   *   selectedOptionKey: string,
   *   feedbackTimer: number | null,
   *   feedbackText: string,
   *   feedbackErr: boolean,
   *   signature: string,
   * }>}
   */
  const videoOverlays = new Map();
  let syncRaf = 0;
  let lastPointerX = -1;
  let lastPointerY = -1;

  function isInFullscreen() {
    return Boolean(
      document.fullscreenElement ||
      document.webkitFullscreenElement ||
      document.mozFullScreenElement,
    );
  }

  function isVideoInPictureInPicture(video) {
    if (!video) return false;
    if (document.pictureInPictureElement === video) return true;
    if (typeof video.webkitPresentationMode === "string" && video.webkitPresentationMode === "picture-in-picture") {
      return true;
    }
    return false;
  }

  function formatShortBitrate(bps) {
    if (!Number.isFinite(bps) || bps <= 0) return "";
    if (bps >= 1_000_000) return `${(bps / 1_000_000).toFixed(1)} Mbps`;
    return `${Math.round(bps / 1000)} Kbps`;
  }

  function formatShortBytes(bytes) {
    if (!Number.isFinite(bytes) || bytes <= 0) return "";
    const units = ["B", "KB", "MB", "GB"];
    let val = bytes;
    let idx = 0;
    while (idx < units.length - 1 && Math.round(val * 10) / 10 >= 1000) {
      val /= 1000;
      idx += 1;
    }
    return idx === 0 ? `${Math.round(val)} B` : `${val.toFixed(1)} ${units[idx]}`;
  }

  function formatShortDuration(sec) {
    if (!Number.isFinite(sec) || sec <= 0) return "";
    const total = Math.round(sec);
    const h = Math.floor(total / 3600);
    const m = Math.floor((total % 3600) / 60);
    const s = total % 60;
    const pad = (n) => String(n).padStart(2, "0");
    return h > 0 ? `${h}:${pad(m)}:${pad(s)}` : `${pad(m)}:${pad(s)}`;
  }

  function ensureOverlayHost() {
    if (overlayShadow && overlayLayer && overlayRootHost?.isConnected) {
      return overlayLayer;
    }
    if (!document.documentElement) {
      return null;
    }
    overlayRootHost = document.createElement(OVERLAY_HOST_TAG);
    overlayRootHost.style.cssText =
      "position:fixed;inset:0;width:0;height:0;overflow:visible;pointer-events:none;z-index:2147483646;";
    overlayShadow = overlayRootHost.attachShadow({ mode: "closed" });

    const style = document.createElement("style");
    style.textContent = `
      :host { all: initial; }
      .layer {
        position: fixed;
        inset: 0;
        pointer-events: none;
        font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", "PingFang SC", "Noto Sans CJK SC", sans-serif;
        font-size: 12px;
        line-height: 1.35;
        color: rgba(242, 245, 250, 0.96);
      }
      .bar {
        position: fixed;
        pointer-events: auto;
        display: inline-flex;
        align-items: center;
        gap: 4px;
        padding: 3px 5px;
        border-radius: 10px;
        background: rgba(11, 14, 20, 0.84);
        border: 1px solid rgba(255, 255, 255, 0.14);
        backdrop-filter: blur(10px);
        -webkit-backdrop-filter: blur(10px);
        opacity: 0.82;
        transform: translateY(0);
        transition: opacity 150ms ease, transform 150ms ease, border-color 150ms ease;
        user-select: none;
        box-sizing: border-box;
      }
      .bar.visible, .bar:hover, .bar.active {
        opacity: 1;
        border-color: rgba(56, 189, 248, 0.45);
      }
      @media (prefers-reduced-motion: reduce) {
        .bar {
          transition: none;
          transform: none;
        }
      }
      .btn {
        appearance: none;
        border: none;
        margin: 0;
        padding: 4px 8px;
        border-radius: 7px;
        background: transparent;
        color: rgba(242, 245, 250, 0.92);
        font: inherit;
        font-size: 11.5px;
        font-weight: 500;
        cursor: pointer;
        white-space: nowrap;
        display: inline-flex;
        align-items: center;
        gap: 4px;
      }
      .btn:hover:not(:disabled) {
        background: rgba(255, 255, 255, 0.1);
      }
      .btn.primary {
        background: #38bdf8;
        color: #061018;
        font-weight: 600;
      }
      .btn.primary:hover:not(:disabled) {
        background: #5ccbfa;
      }
      .btn.subtle {
        color: rgba(242, 245, 250, 0.68);
        padding: 4px 6px;
      }
      .btn:disabled {
        opacity: 0.55;
        cursor: not-allowed;
      }
      .divider {
        width: 1px;
        height: 14px;
        background: rgba(255, 255, 255, 0.12);
        margin: 0 2px;
      }
      .badge-drm {
        padding: 3px 7px;
        border-radius: 7px;
        background: rgba(248, 113, 113, 0.16);
        color: #f87171;
        font-size: 11px;
        font-weight: 600;
        white-space: nowrap;
      }
      .status-pill {
        padding: 3px 7px;
        font-size: 11px;
        color: #38bdf8;
        white-space: nowrap;
      }
      .status-pill.err {
        color: #f59e0b;
      }
      .menu {
        position: absolute;
        top: calc(100% + 6px);
        right: 0;
        min-width: 240px;
        max-width: 320px;
        max-height: 240px;
        overflow-y: auto;
        padding: 6px;
        border-radius: 12px;
        background: rgba(11, 14, 20, 0.94);
        border: 1px solid rgba(255, 255, 255, 0.14);
        backdrop-filter: blur(12px);
        -webkit-backdrop-filter: blur(12px);
        display: flex;
        flex-direction: column;
        gap: 4px;
        box-sizing: border-box;
      }
      .menu.hidden {
        display: none;
      }
      .menu-item {
        appearance: none;
        border: 1px solid transparent;
        background: rgba(255, 255, 255, 0.03);
        color: rgba(242, 245, 250, 0.94);
        border-radius: 8px;
        padding: 6px 8px;
        text-align: left;
        cursor: pointer;
        font: inherit;
        display: flex;
        flex-direction: column;
        gap: 2px;
      }
      .menu-item:hover, .menu-item.selected {
        border-color: rgba(56, 189, 248, 0.45);
        background: rgba(56, 189, 248, 0.12);
      }
      .menu-name {
        font-size: 11.5px;
        font-weight: 500;
        white-space: nowrap;
        overflow: hidden;
        text-overflow: ellipsis;
      }
      .menu-meta {
        font-size: 10.5px;
        color: rgba(242, 245, 250, 0.64);
        font-variant-numeric: tabular-nums;
      }
      .menu-batch {
        margin-top: 2px;
        border-top: 1px solid rgba(255, 255, 255, 0.1);
        padding-top: 6px;
      }
      .menu-batch .btn {
        width: 100%;
        justify-content: center;
      }
    `;
    overlayLayer = document.createElement("div");
    overlayLayer.className = "layer";
    overlayShadow.appendChild(style);
    overlayShadow.appendChild(overlayLayer);
    document.documentElement.appendChild(overlayRootHost);
    return overlayLayer;
  }

  function destroyAllOverlays() {
    for (const entry of videoOverlays.values()) {
      if (entry.feedbackTimer) clearTimeout(entry.feedbackTimer);
      if (entry.hideTimer) clearTimeout(entry.hideTimer);
      entry.bar.remove();
    }
    videoOverlays.clear();
    if (overlayRootHost) {
      overlayRootHost.remove();
      overlayRootHost = null;
      overlayShadow = null;
      overlayLayer = null;
    }
  }

  const DIRECT_DOWNLOADABLE_FORMATS = {
    m3u8: "HLS",
    mpd: "DASH",
    mp4: "MP4",
    m4v: "MP4",
    m4a: "M4A",
    webm: "WEBM",
    mkv: "MKV",
    mov: "MOV",
    mp3: "MP3",
    opus: "OPUS",
    ogg: "OPUS",
  };
  const SEGMENT_EXT_RE = /\.(m4s|cmfv|cmfa|cmft|ts)(\?|#|$)/i;
  const INIT_SEGMENT_RE = /(?:^|[/_-])(init|seg|chunk|frag)[_-]?\d*\.(mp4|m4s|m4v|m4a)(\?|#|$)/i;

  function classifyDirectDownloadableUrl(rawUrl) {
    let parsed;
    try {
      parsed = new URL(rawUrl);
    } catch {
      return null;
    }
    if (parsed.protocol !== "http:" && parsed.protocol !== "https:") {
      return null;
    }
    const pathname = parsed.pathname.toLowerCase();
    const lastSeg = pathname.split("/").filter(Boolean).pop() || "";
    const dot = lastSeg.lastIndexOf(".");
    const ext = dot > 0 ? lastSeg.slice(dot + 1) : "";
    if (SEGMENT_EXT_RE.test(pathname) && ext !== "m3u8" && ext !== "mpd") {
      return null;
    }
    if ((ext === "mp4" || ext === "m4v" || ext === "m4a") && INIT_SEGMENT_RE.test(pathname)) {
      return null;
    }
    if (lastSeg.includes("format=mpd")) return "DASH";
    if (lastSeg.includes("format=m3u8")) return "HLS";
    return Object.prototype.hasOwnProperty.call(DIRECT_DOWNLOADABLE_FORMATS, ext)
      ? DIRECT_DOWNLOADABLE_FORMATS[ext]
      : null;
  }

  function computeVideoOverlayPosition(video) {
    if (!video || !video.isConnected || isInFullscreen() || isVideoInPictureInPicture(video)) {
      return null;
    }
    const style = window.getComputedStyle(video);
    if (
      !style ||
      style.display === "none" ||
      style.visibility === "hidden" ||
      parseFloat(style.opacity || "1") <= 0.05
    ) {
      return null;
    }
    const rect = video.getBoundingClientRect();
    if (rect.width < VIDEO_MIN_WIDTH || rect.height < VIDEO_MIN_HEIGHT) {
      return null;
    }
    const visTop = Math.max(0, rect.top);
    const visBottom = Math.min(window.innerHeight, rect.bottom);
    const visLeft = Math.max(0, rect.left);
    const visRight = Math.min(window.innerWidth, rect.right);
    if (visBottom - visTop < 96 || visRight - visLeft < 160) {
      return null;
    }
    const BAR_HEIGHT = 34;
    const BOTTOM_CONTROLS_RESERVE = 56;
    const minTop = Math.max(8, rect.top + 10);
    const maxTop = Math.min(
      window.innerHeight - BAR_HEIGHT - 8,
      rect.bottom - BOTTOM_CONTROLS_RESERVE - BAR_HEIGHT,
    );
    if (minTop > maxTop) {
      return null;
    }
    const right = Math.max(8, window.innerWidth - Math.min(window.innerWidth, rect.right) + 10);
    return {
      top: Math.round(minTop),
      right: Math.round(right),
    };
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

  function extractMediaIdTokens(raw) {
    const text = String(raw || "").trim();
    if (!text) return [];
    let target = text;
    try {
      const parsed = new URL(text);
      target = `${parsed.pathname} ${parsed.search}`;
    } catch {
      // 非完整 URL 时按原始字符串提取
    }
    const tokens = new Set();
    for (const match of target.matchAll(/[A-Za-z0-9_-]{8,}/g)) {
      const seg = match[0];
      const lower = seg.toLowerCase();
      if (GENERIC_MEDIA_TOKENS.has(lower) || !/\d/.test(seg)) continue;
      tokens.add(lower);
      for (const part of lower.split(/[_-]+/)) {
        if (part.length >= 8 && /\d/.test(part) && !GENERIC_MEDIA_TOKENS.has(part)) {
          tokens.add(part);
        }
      }
    }
    return Array.from(tokens);
  }

  function collectVideoHintUrls(video) {
    const hints = [];
    if (video.poster) hints.push(video.poster);
    for (const attr of ["data-video-id", "data-media-id", "data-poster", "data-src"]) {
      const val = video.getAttribute(attr);
      if (val) hints.push(val);
    }
    // 仅向上最多 3 层且容器内只包含当前 1 个 <video> 时，采集邻近封面图 <img src>
    let parent = video.parentElement;
    for (let depth = 0; depth < 3 && parent && parent !== document.body; depth++) {
      if (parent.querySelectorAll("video").length !== 1) break;
      for (const img of parent.querySelectorAll("img[src]")) {
        const src = img.getAttribute("src") || img.currentSrc;
        if (src && /^https?:\/\//i.test(src)) hints.push(src);
      }
      parent = parent.parentElement;
    }
    return hints;
  }

  function findCardPermalinkForVideo(video) {
    if (window !== window.top) {
      return null;
    }
    const card = video.closest("article, [role='article']");
    if (!card || card.querySelectorAll("video").length !== 1) {
      return null;
    }
    const pageOrigin = location.origin;
    const candidates = [];
    for (const a of card.querySelectorAll("a[href]")) {
      const rawHref = a.getAttribute("href");
      if (!rawHref) continue;
      let abs;
      try {
        abs = new URL(rawHref, location.href);
      } catch {
        continue;
      }
      if ((abs.protocol !== "http:" && abs.protocol !== "https:") || abs.origin !== pageOrigin) {
        continue;
      }
      if (abs.href.split("#")[0] === location.href.split("#")[0]) continue;
      const p = abs.pathname;
      const hasTimeChild = Boolean(a.querySelector("time"));
      if (hasTimeChild || /\/(?:status|statuses|video|videos|watch|reel|reels|p|tv)\b/i.test(p)) {
        candidates.push({ url: abs.href.split("#")[0], priority: hasTimeChild ? 2 : 1 });
      }
    }
    if (candidates.length === 0) return null;
    candidates.sort((a, b) => b.priority - a.priority);
    return candidates[0].url;
  }

  function isSubstantialVideoElement(video) {
    if (!video || !video.isConnected) return false;
    const style = window.getComputedStyle(video);
    if (
      !style ||
      style.display === "none" ||
      style.visibility === "hidden" ||
      parseFloat(style.opacity || "1") <= 0.05
    ) {
      return false;
    }
    const rect = video.getBoundingClientRect();
    return rect.width >= VIDEO_MIN_WIDTH && rect.height >= VIDEO_MIN_HEIGHT;
  }

  function resolveCandidatesForVideo(video, allVideos = null) {
    const directUrls = extractMediaElementUrls(video);
    const directSet = new Set(directUrls);
    const known = Array.isArray(overlayState.media) ? overlayState.media : [];
    const knownByUrl = new Map();
    for (const item of known) {
      if (item && item.url) knownByUrl.set(item.url, item);
    }

    const matchedDrmItem =
      directUrls.map((u) => knownByUrl.get(u)).find((i) => i && (i.drm || i.status === "drm")) ||
      (directUrls.length === 0 ? known.find((i) => i && (i.drm || i.status === "drm")) : null);
    const videoDrm = Boolean(
      video.mediaKeys || drmElements.has(video) || overlayState.drmDetected || matchedDrmItem,
    );
    if (videoDrm) {
      return {
        drm: true,
        drmSystem: matchedDrmItem?.drmSystem || overlayState.drmSystem || "DRM",
        downloadable: [],
        qualityOptions: [],
        cardPermalink: null,
      };
    }

    const peerVideos = Array.isArray(allVideos) ? allVideos : Array.from(document.querySelectorAll("video"));
    const otherDirectUrls = new Set();
    let substantialVideoCount = 0;
    for (const peer of peerVideos) {
      if (isSubstantialVideoElement(peer)) {
        substantialVideoCount += 1;
      }
      if (peer === video) continue;
      for (const peerUrl of extractMediaElementUrls(peer)) {
        if (!directSet.has(peerUrl)) {
          otherDirectUrls.add(peerUrl);
        }
      }
    }

    const supportedPool = known.filter(
      (item) => item && item.status === "supported" && !item.drm && item.downloadable !== false,
    );
    let downloadable = [];
    if (directSet.size > 0) {
      downloadable = supportedPool.filter((item) => directSet.has(item.url));
    } else {
      const unowned = supportedPool.filter((item) => !otherDirectUrls.has(item.url));
      if (substantialVideoCount <= 1) {
        downloadable = unowned.slice();
      } else {
        // 多视频信息流精准归属：1) 媒体 ID Token -> 2) 分辨率+时长 -> 3) 播放/加载时间窗口
        const hintTokens = new Set();
        for (const hint of collectVideoHintUrls(video)) {
          for (const tok of extractMediaIdTokens(hint)) {
            hintTokens.add(tok);
          }
        }
        if (hintTokens.size > 0) {
          downloadable = unowned.filter((item) =>
            extractMediaIdTokens(item.url).some((tok) => hintTokens.has(tok)),
          );
        }
        if (downloadable.length === 0) {
          const vw = video.videoWidth || 0;
          const vh = video.videoHeight || 0;
          const vDur = Number.isFinite(video.duration) && video.duration > 0 ? Math.round(video.duration) : null;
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
                const exact =
                  (item.width === vw && item.height === vh) ||
                  variants.some((v) => v && v.width === vw && v.height === vh);
                const shortSide = Math.min(vw, vh);
                const shortMatch =
                  !exact &&
                  (Math.min(item.width || 0, item.height || 0) === shortSide ||
                    variants.some((v) => v && v.width > 0 && v.height > 0 && Math.min(v.width, v.height) === shortSide));
                if (exact) score += 5;
                else if (shortMatch) score += 2;
              }
              return { item, score };
            });
            const bestScore = Math.max(...scored.map((s) => s.score));
            if (bestScore >= 5) {
              const winners = scored.filter((s) => s.score === bestScore).map((s) => s.item);
              if (winners.length === 1) {
                downloadable = winners;
              }
            }
          }
        }
        if (downloadable.length === 0) {
          const activeAt = mediaActiveAt.get(video) || 0;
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
              downloadable = [bestItem];
            }
          }
        }
      }
    }

    // 仅对后台尚未收录且命中可下载白名单（排除 FLV / 切片 / 未知格式）的直链补充候选；
    // 已在 knownByUrl 中标记为 drm 或 detected-only 的条目绝不允许伪装为 supported。
    for (const url of directUrls) {
      if (knownByUrl.has(url)) {
        continue;
      }
      const fmt = classifyDirectDownloadableUrl(url);
      if (!fmt) {
        continue;
      }
      const seg = url.split("?")[0].split("/").filter(Boolean).pop() || "video";
      downloadable.push({
        url,
        filename: seg,
        format: fmt,
        quality:
          video.videoWidth > 0 && video.videoHeight > 0
            ? `${Math.min(video.videoWidth, video.videoHeight)}p`
            : null,
        durationSec:
          Number.isFinite(video.duration) && video.duration > 0 ? Math.round(video.duration) : null,
        sizeBytes: null,
        status: "supported",
        downloadable: true,
        drm: false,
      });
    }

    const score = (item) => {
      if (Number.isFinite(item?.height) && item.height > 0) return Number(item.height);
      const m = String(item?.quality || "").match(/(\d+)p/i);
      return m ? Number(m[1]) : 0;
    };
    downloadable.sort((a, b) => {
      const aHit = directSet.has(a.url) ? 1 : 0;
      const bHit = directSet.has(b.url) ? 1 : 0;
      if (aHit !== bHit) return bHit - aHit;
      const qDiff = score(b) - score(a);
      if (qDiff !== 0) return qDiff;
      return (b.sizeBytes || 0) - (a.sizeBytes || 0);
    });
    const qualityOptions = buildQualityOptionsForCandidates(
      downloadable,
      overlayState.canSelectMasterQuality,
    );
    const cardPermalink = downloadable.length === 0 ? findCardPermalinkForVideo(video) : null;
    return { drm: false, drmSystem: null, downloadable, qualityOptions, cardPermalink };
  }

  function buildQualityOptionsForCandidates(downloadableItems, allowMasterQualityHint = false) {
    const raw = [];
    const parsePx = (label, w, h) => {
      if (Number.isFinite(w) && Number.isFinite(h) && w > 0 && h > 0) return Math.min(Number(w), Number(h));
      if (Number.isFinite(h) && h > 0) return Number(h);
      const m = String(label || "").match(/(\d+)p/i);
      return m ? Number(m[1]) : 0;
    };
    for (const item of downloadableItems) {
      if (!item || !item.url) continue;
      const format = item.format || "MEDIA";
      const filename = item.filename || "";
      const variants = Array.isArray(item.variants) ? item.variants : [];
      const usableVariants = variants.filter(
        (v) =>
          v &&
          v.quality &&
          ((!v.hasDetachedAudio && typeof v.url === "string" && v.url) || allowMasterQualityHint),
      );
      if (usableVariants.length >= 2) {
        for (const v of usableVariants) {
          const px = parsePx(v.quality, v.width, v.height);
          const subUrl = !v.hasDetachedAudio && typeof v.url === "string" && v.url ? v.url : null;
          raw.push({
            key: `${subUrl || item.url}|${v.quality}`,
            quality: v.quality,
            score: px,
            format,
            bandwidth: v.bandwidth ?? null,
            sizeBytes: null,
            durationSec: item.durationSec ?? null,
            filename,
            url: subUrl || item.url,
            masterUrl: item.url,
            preferredQuality: v.quality,
            preferredHeight: px > 0 ? px : null,
          });
        }
        continue;
      }
      const px = parsePx(item.quality, item.width, item.height);
      const q = item.quality || (px > 0 ? `${px}p` : null);
      raw.push({
        key: `${item.url}|${q || ""}`,
        quality: q,
        score: px,
        format,
        bandwidth: null,
        sizeBytes: item.sizeBytes ?? null,
        durationSec: item.durationSec ?? null,
        filename,
        url: item.url,
        masterUrl: null,
        preferredQuality: q,
        preferredHeight: px > 0 ? px : null,
      });
    }
    raw.sort((a, b) => {
      if (b.score !== a.score) return b.score - a.score;
      if ((b.bandwidth || 0) !== (a.bandwidth || 0)) return (b.bandwidth || 0) - (a.bandwidth || 0);
      return (b.sizeBytes || 0) - (a.sizeBytes || 0);
    });
    const out = [];
    const seen = new Set();
    for (const opt of raw) {
      if (seen.has(opt.key)) continue;
      seen.add(opt.key);
      out.push(opt);
    }
    return out;
  }

  function updateEntryVisibility(entry) {
    const shouldShow = Boolean(
      entry.videoHovered || entry.barHovered || entry.menuOpen || entry.feedbackText,
    );
    entry.bar.classList.toggle("visible", shouldShow);
    entry.bar.classList.toggle("active", Boolean(entry.menuOpen || entry.feedbackText));
  }

  function refreshEntryHoverTimer(entry) {
    if (entry.videoHovered || entry.barHovered) {
      if (entry.hideTimer) {
        clearTimeout(entry.hideTimer);
        entry.hideTimer = null;
      }
      updateEntryVisibility(entry);
      return;
    }
    if (!entry.hideTimer && (entry.bar.classList.contains("visible") || entry.menuOpen)) {
      entry.hideTimer = window.setTimeout(() => {
        entry.hideTimer = null;
        if (entry.videoHovered || entry.barHovered) {
          return;
        }
        if (entry.menuOpen) {
          entry.menuOpen = false;
          scheduleOverlaySync();
        }
        updateEntryVisibility(entry);
      }, 200);
    }
  }

  function syncPointerHoverAt(clientX, clientY) {
    if (clientX < 0 || clientY < 0) return;
    for (const [video, entry] of videoOverlays) {
      const rect = video.getBoundingClientRect();
      entry.videoHovered =
        clientX >= rect.left &&
        clientX <= rect.right &&
        clientY >= rect.top &&
        clientY <= rect.bottom;
      refreshEntryHoverTimer(entry);
    }
  }

  function setEntryFeedback(entry, text, isErr) {
    if (entry.feedbackTimer) clearTimeout(entry.feedbackTimer);
    entry.feedbackText = text;
    entry.feedbackErr = Boolean(isErr);
    entry.feedbackTimer = window.setTimeout(() => {
      entry.feedbackText = "";
      entry.feedbackErr = false;
      entry.feedbackTimer = null;
      scheduleOverlaySync();
    }, 2600);
    scheduleOverlaySync();
  }

  async function sendOverlayOptionDownload(entry, option) {
    const reply = await sendBg({
      type: "overlay_download_media",
      url: option.url,
      masterUrl: option.masterUrl || "",
      filename: option.filename || "",
      preferredQuality: option.preferredQuality || null,
      preferredHeight: option.preferredHeight || null,
    });
    if (reply && reply.ok && reply.accepted) {
      const suffix = option.quality ? ` · ${option.quality}` : "";
      setEntryFeedback(entry, `${msg("overlaySent", undefined, "Sent to Solen")}${suffix}`, false);
    } else if (reply && reply.code === "app-not-running") {
      setEntryFeedback(entry, msg("overlayErrorNotRunning", undefined, "Solen is not running"), true);
    } else if (reply && reply.code === "host-forbidden") {
      setEntryFeedback(
        entry,
        msg("overlayErrorHostForbidden", undefined, "Update Solen desktop to v0.7.7+"),
        true,
      );
    } else {
      setEntryFeedback(entry, reply?.message || msg("errRequestFailed", undefined, "Request failed"), true);
    }
  }

  function renderVideoBarContent(video, entry, candidates) {
    const { bar, menu } = entry;
    bar.replaceChildren();
    menu.replaceChildren();
    updateEntryVisibility(entry);

    if (entry.feedbackText) {
      const pill = document.createElement("span");
      pill.className = entry.feedbackErr ? "status-pill err" : "status-pill";
      pill.textContent = entry.feedbackText;
      bar.appendChild(pill);
    } else if (candidates.drm) {
      const badge = document.createElement("span");
      badge.className = "badge-drm";
      badge.textContent = candidates.drmSystem
        ? `DRM (${candidates.drmSystem})`
        : msg("overlayDrmLabel", undefined, "DRM · Unavailable");
      bar.appendChild(badge);
    } else if (candidates.qualityOptions.length > 0) {
      const options = candidates.qualityOptions;
      const currentOpt =
        options.find((o) => o.key === entry.selectedOptionKey) || options[0];
      entry.selectedOptionKey = currentOpt.key;

      const dlBtn = document.createElement("button");
      dlBtn.type = "button";
      dlBtn.className = "btn primary";
      dlBtn.dataset.role = "overlay-download";
      dlBtn.textContent = currentOpt.quality
        ? `${msg("overlayBtnDownload", undefined, "Download with Solen")} · ${currentOpt.quality}`
        : msg("overlayBtnDownload", undefined, "Download with Solen");
      dlBtn.addEventListener("click", async (ev) => {
        if (!ev.isTrusted) return;
        ev.stopPropagation();
        ev.preventDefault();
        entry.menuOpen = false;
        dlBtn.disabled = true;
        await sendOverlayOptionDownload(entry, currentOpt);
      });
      bar.appendChild(dlBtn);

      if (options.length > 1) {
        const hasDistinctQualities = new Set(options.map((o) => o.quality).filter(Boolean)).size >= 2;
        const dropdownBtn = document.createElement("button");
        dropdownBtn.type = "button";
        dropdownBtn.className = "btn";
        dropdownBtn.dataset.role = "overlay-quality-toggle";
        dropdownBtn.textContent = hasDistinctQualities && currentOpt.quality
          ? `${msg("overlayBtnQualitySelect", [currentOpt.quality], currentOpt.quality)} ▾`
          : `${msg("overlayBtnStreams", [String(options.length)], `Streams (${options.length})`)} ▾`;
        dropdownBtn.addEventListener("click", (ev) => {
          if (!ev.isTrusted) return;
          ev.stopPropagation();
          ev.preventDefault();
          entry.menuOpen = !entry.menuOpen;
          scheduleOverlaySync();
        });
        bar.appendChild(dropdownBtn);

        for (const optItem of options) {
          const opt = document.createElement("button");
          opt.type = "button";
          opt.className = optItem.key === currentOpt.key ? "menu-item selected" : "menu-item";
          opt.dataset.role = "overlay-quality-option";
          if (optItem.quality) {
            opt.dataset.quality = optItem.quality;
          }
          const nameEl = document.createElement("div");
          nameEl.className = "menu-name";
          nameEl.textContent = optItem.quality
            ? `${optItem.quality}${optItem.filename ? ` · ${optItem.filename}` : ""}`
            : optItem.filename || optItem.format;
          const metaParts = [optItem.format || "MEDIA"];
          const br = formatShortBitrate(optItem.bandwidth);
          if (br) metaParts.push(br);
          const dur = formatShortDuration(optItem.durationSec);
          if (dur) metaParts.push(dur);
          const sz = formatShortBytes(optItem.sizeBytes);
          if (sz) metaParts.push(sz);
          const metaEl = document.createElement("div");
          metaEl.className = "menu-meta";
          metaEl.textContent = metaParts.join(" · ");
          opt.appendChild(nameEl);
          opt.appendChild(metaEl);
          opt.addEventListener("click", async (ev) => {
            if (!ev.isTrusted) return;
            ev.stopPropagation();
            ev.preventDefault();
            entry.selectedOptionKey = optItem.key;
            entry.menuOpen = false;
            await sendOverlayOptionDownload(entry, optItem);
          });
          menu.appendChild(opt);
        }

        if (candidates.downloadable.length > 1) {
          const batchWrap = document.createElement("div");
          batchWrap.className = "menu-batch";
          const batchBtn = document.createElement("button");
          batchBtn.type = "button";
          batchBtn.className = "btn primary";
          batchBtn.dataset.role = "overlay-batch-all";
          batchBtn.textContent = msg(
            "overlayBtnBatchAll",
            [String(candidates.downloadable.length)],
            `Batch preview all (${candidates.downloadable.length})`,
          );
          batchBtn.addEventListener("click", async (ev) => {
            if (!ev.isTrusted) return;
            ev.stopPropagation();
            ev.preventDefault();
            entry.menuOpen = false;
            const reply = await sendBg({
              type: "overlay_download_batch",
              urls: candidates.downloadable.map((i) => i.url),
            });
            if (reply && reply.ok && reply.accepted) {
              setEntryFeedback(entry, msg("btnBatchSent", undefined, "Sent to batch preview"), false);
            } else if (reply && reply.code === "app-not-running") {
              setEntryFeedback(entry, msg("overlayErrorNotRunning", undefined, "Solen is not running"), true);
            } else if (reply && reply.code === "host-forbidden") {
              setEntryFeedback(
                entry,
                msg("overlayErrorHostForbidden", undefined, "Update Solen desktop to v0.7.7+"),
                true,
              );
            } else {
              setEntryFeedback(entry, reply?.message || msg("errRequestFailed", undefined, "Request failed"), true);
            }
          });
          batchWrap.appendChild(batchBtn);
          menu.appendChild(batchWrap);
        }
      }
    } else if (candidates.cardPermalink) {
      const dlBtn = document.createElement("button");
      dlBtn.type = "button";
      dlBtn.className = "btn primary";
      dlBtn.dataset.role = "overlay-download-permalink";
      dlBtn.textContent = msg("overlayBtnDownload", undefined, "Download with Solen");
      dlBtn.addEventListener("click", async (ev) => {
        if (!ev.isTrusted) return;
        ev.stopPropagation();
        ev.preventDefault();
        entry.menuOpen = false;
        dlBtn.disabled = true;
        const reply = await sendBg({
          type: "overlay_download_permalink",
          url: candidates.cardPermalink,
        });
        if (reply && reply.ok && reply.accepted) {
          setEntryFeedback(entry, msg("overlaySent", undefined, "Sent to Solen"), false);
        } else if (reply && reply.code === "app-not-running") {
          setEntryFeedback(entry, msg("overlayErrorNotRunning", undefined, "Solen is not running"), true);
        } else if (reply && reply.code === "host-forbidden") {
          setEntryFeedback(
            entry,
            msg("overlayErrorHostForbidden", undefined, "Update Solen desktop to v0.7.7+"),
            true,
          );
        } else {
          setEntryFeedback(entry, reply?.message || msg("errRequestFailed", undefined, "Request failed"), true);
        }
      });
      bar.appendChild(dlBtn);
    }

    const divider = document.createElement("span");
    divider.className = "divider";
    bar.appendChild(divider);

    const disableBtn = document.createElement("button");
    disableBtn.type = "button";
    disableBtn.className = "btn subtle";
    disableBtn.dataset.role = "overlay-disable-site";
    disableBtn.textContent = msg("overlayBtnDisableSite", undefined, "Hide on this site");
    disableBtn.addEventListener("click", async (ev) => {
      if (!ev.isTrusted) return;
      ev.stopPropagation();
      ev.preventDefault();
      overlayState.enabled = false;
      destroyAllOverlays();
      await sendBg({
        type: "overlay_set_site_enabled",
        enabled: false,
        pageUrl: location.href,
      });
    });
    bar.appendChild(disableBtn);

    menu.classList.toggle("hidden", !entry.menuOpen || candidates.qualityOptions.length <= 1);
    bar.appendChild(menu);
  }

  function buildOverlaySignature(entry, candidates) {
    const optsSig = candidates.qualityOptions
      .map((o) => `${o.key}|${o.bandwidth || ""}|${o.sizeBytes || ""}|${o.durationSec || ""}|${o.format || ""}`)
      .join(";");
    return `${overlayState.canSelectMasterQuality ? "1" : "0"}|${candidates.drm ? "1" : "0"}|${candidates.drmSystem || ""}|${candidates.cardPermalink || ""}|${entry.menuOpen ? "1" : "0"}|${entry.selectedOptionKey}|${entry.feedbackText}|${entry.feedbackErr ? "1" : "0"}|${optsSig}`;
  }

  function syncVideoOverlays() {
    syncRaf = 0;
    if (!overlayState.enabled || isInFullscreen()) {
      destroyAllOverlays();
      return;
    }
    const videos = Array.from(document.querySelectorAll("video"));
    const activeVideos = new Set();

    for (const video of videos) {
      const pos = computeVideoOverlayPosition(video);
      if (!pos) continue;
      const candidates = resolveCandidatesForVideo(video, videos);
      if (!candidates.drm && candidates.downloadable.length === 0 && !candidates.cardPermalink) {
        continue;
      }
      const layer = ensureOverlayHost();
      if (!layer) return;

      activeVideos.add(video);
      let entry = videoOverlays.get(video);
      if (!entry) {
        const bar = document.createElement("div");
        bar.className = "bar";
        const menu = document.createElement("div");
        menu.className = "menu hidden";
        layer.appendChild(bar);
        entry = {
          bar,
          menu,
          menuOpen: false,
          videoHovered: false,
          barHovered: false,
          hideTimer: null,
          selectedOptionKey: "",
          feedbackTimer: null,
          feedbackText: "",
          feedbackErr: false,
          signature: "",
        };
        bar.addEventListener("mouseenter", () => {
          entry.barHovered = true;
          refreshEntryHoverTimer(entry);
        });
        bar.addEventListener("mouseleave", () => {
          entry.barHovered = false;
          if (lastPointerX >= 0 && lastPointerY >= 0) {
            const rect = video.getBoundingClientRect();
            entry.videoHovered =
              lastPointerX >= rect.left &&
              lastPointerX <= rect.right &&
              lastPointerY >= rect.top &&
              lastPointerY <= rect.bottom;
          } else {
            entry.videoHovered = false;
          }
          refreshEntryHoverTimer(entry);
        });
        videoOverlays.set(video, entry);
      }

      entry.bar.style.top = `${pos.top}px`;
      entry.bar.style.right = `${pos.right}px`;
      const nextSig = buildOverlaySignature(entry, candidates);
      if (nextSig !== entry.signature) {
        entry.signature = nextSig;
        renderVideoBarContent(video, entry, candidates);
      } else {
        updateEntryVisibility(entry);
      }
    }

    if (lastPointerX >= 0 && lastPointerY >= 0 && videoOverlays.size > 0) {
      syncPointerHoverAt(lastPointerX, lastPointerY);
    }

    for (const [video, entry] of Array.from(videoOverlays.entries())) {
      if (!activeVideos.has(video)) {
        if (entry.feedbackTimer) clearTimeout(entry.feedbackTimer);
        if (entry.hideTimer) clearTimeout(entry.hideTimer);
        entry.bar.remove();
        videoOverlays.delete(video);
      }
    }
    if (videoOverlays.size === 0 && overlayRootHost) {
      destroyAllOverlays();
    }
  }

  function scheduleOverlaySync() {
    if (syncRaf) return;
    syncRaf = window.requestAnimationFrame(syncVideoOverlays);
  }

  let overlayInitInFlight = false;
  let mediaPushSeq = 0;

  async function initOverlayState() {
    if (overlayState.initialized || overlayInitInFlight) return;
    overlayInitInFlight = true;
    const seqBefore = mediaPushSeq;
    try {
      const res = await sendBg({ type: "overlay_get_state", pageUrl: location.href });
      if (res && res.ok) {
        overlayState.initialized = true;
        overlayState.enabled = Boolean(res.enabled);
        overlayState.canSelectMasterQuality = Boolean(res.canSelectMasterQuality);
        if (mediaPushSeq === seqBefore) {
          overlayState.drmDetected = Boolean(res.drmDetected);
          overlayState.drmSystem = res.drmSystem || null;
          overlayState.media = Array.isArray(res.media) ? res.media : [];
        }
        scheduleOverlaySync();
      }
    } finally {
      overlayInitInFlight = false;
    }
  }

  // 交接结果独立于视频悬浮按钮。快速连续下载时只保留最新提示。
  let notice = null;
  let noticeTimer;
  function showDownloadFeedback(message) {
    if (window !== window.top || !document.documentElement || location.href !== message.pageUrl) return false;
    clearTimeout(noticeTimer);
    notice?.remove();
    notice = document.createElement("div");
    notice.style.cssText =
      "all:initial!important;position:fixed!important;top:18px!important;right:18px!important;z-index:2147483647!important;pointer-events:none!important;";
    const panel = document.createElement("div");
    panel.setAttribute("role", message.ok ? "status" : "alert");
    panel.style.cssText =
      "box-sizing:border-box;max-width:min(420px,calc(100vw - 36px));padding:12px 16px;border-radius:12px;" +
      "font:500 14px/1.5 system-ui,sans-serif;overflow-wrap:anywhere;background:#192432;color:white;" +
      "box-shadow:0 6px 24px #0003;border-left:4px solid " + (message.ok ? "#59dbbb" : "#ffbb65");
    panel.textContent = message.text;
    notice.attachShadow({ mode: "closed" }).appendChild(panel);
    document.documentElement.appendChild(notice);
    noticeTimer = window.setTimeout(() => {
      notice.remove();
      notice = null;
    }, message.ok ? 4500 : 8000);
    return true;
  }

  // ---------- 5. 来自后台的消息响应 ----------

  api.runtime.onMessage.addListener((message, _sender, sendResponse) => {
    if (!message || typeof message !== "object") {
      return false;
    }
    if (message.type === "download_feedback") {
      sendResponse({ ok: showDownloadFeedback(message) });
      return false;
    }
    if (message.type === "collect_page_links") {
      const result = collectPageLinks(Boolean(message.selectionOnly));
      sendResponse({ ok: true, ...result });
      return false;
    }
    if (message.type === "overlay_state_updated") {
      if (window !== window.top) {
        void sendBg({ type: "overlay_get_state", pageUrl: location.href }).then((res) => {
          if (res && res.ok) {
            overlayState.enabled = Boolean(res.enabled);
            overlayState.canSelectMasterQuality = Boolean(res.canSelectMasterQuality);
            if (!overlayState.enabled) destroyAllOverlays();
            else scheduleOverlaySync();
          }
        });
        sendResponse({ ok: true });
        return false;
      }
      overlayState.enabled = Boolean(message.enabled);
      if (!overlayState.enabled) {
        destroyAllOverlays();
      } else {
        scheduleOverlaySync();
      }
      sendResponse({ ok: true });
      return false;
    }
    if (message.type === "overlay_media_updated") {
      mediaPushSeq += 1;
      if (typeof message.enabled === "boolean") {
        overlayState.enabled = message.enabled;
        overlayState.initialized = true;
      } else if (!overlayState.initialized) {
        void initOverlayState();
      }
      overlayState.drmDetected = Boolean(message.drmDetected);
      overlayState.drmSystem = message.drmSystem || null;
      if (typeof message.canSelectMasterQuality === "boolean") {
        overlayState.canSelectMasterQuality = message.canSelectMasterQuality;
      }
      overlayState.media = Array.isArray(message.media) ? message.media : [];
      scheduleOverlaySync();
      sendResponse({ ok: true });
      return false;
    }
    return false;
  });

  let domScanTimer = 0;

  function scheduleDomMediaScan() {
    if (domScanTimer) return;
    domScanTimer = window.setTimeout(() => {
      domScanTimer = 0;
      scanDomMedia();
    }, 120);
  }

  function mutationHasMediaNode(mutations) {
    for (const m of mutations) {
      for (const node of m.addedNodes) {
        if (node.nodeType !== Node.ELEMENT_NODE) continue;
        const el = /** @type {Element} */ (node);
        if (el.tagName === "VIDEO" || el.tagName === "AUDIO" || el.querySelector?.("video, audio")) {
          return true;
        }
      }
    }
    return false;
  }

  function startObservers() {
    scanDomMedia();
    void initOverlayState();
    const observer = new MutationObserver((mutations) => {
      if (mutationHasMediaNode(mutations)) {
        scheduleDomMediaScan();
      }
      scheduleOverlaySync();
    });
    if (document.documentElement) {
      observer.observe(document.documentElement, { childList: true, subtree: true });
    }
    window.addEventListener("scroll", scheduleOverlaySync, { passive: true, capture: true });
    window.addEventListener("resize", scheduleOverlaySync, { passive: true });
    document.addEventListener(
      "mousedown",
      (ev) => {
        if (overlayRootHost && ev.target === overlayRootHost) {
          return;
        }
        let changed = false;
        for (const entry of videoOverlays.values()) {
          if (entry.menuOpen) {
            entry.menuOpen = false;
            changed = true;
          }
        }
        if (changed) {
          scheduleOverlaySync();
        }
      },
      true,
    );
    const handlePointerMove = (ev) => {
      lastPointerX = ev.clientX;
      lastPointerY = ev.clientY;
      if (videoOverlays.size > 0) {
        syncPointerHoverAt(ev.clientX, ev.clientY);
      }
    };
    window.addEventListener("pointermove", handlePointerMove, { passive: true, capture: true });
    window.addEventListener("mousemove", handlePointerMove, { passive: true, capture: true });
    function resetPointerAndCloseMenus() {
      lastPointerX = -1;
      lastPointerY = -1;
      let closedMenu = false;
      for (const entry of videoOverlays.values()) {
        if (entry.hideTimer) {
          clearTimeout(entry.hideTimer);
          entry.hideTimer = null;
        }
        entry.videoHovered = false;
        entry.barHovered = false;
        if (entry.menuOpen) {
          entry.menuOpen = false;
          closedMenu = true;
        }
        updateEntryVisibility(entry);
      }
      if (closedMenu) {
        scheduleOverlaySync();
      }
    }
    document.addEventListener("mouseleave", resetPointerAndCloseMenus, { passive: true });
    window.addEventListener("blur", resetPointerAndCloseMenus, { passive: true });
    document.addEventListener("fullscreenchange", syncVideoOverlays, true);
    document.addEventListener("webkitfullscreenchange", syncVideoOverlays, true);
    document.addEventListener("mozfullscreenchange", syncVideoOverlays, true);
    document.addEventListener("enterpictureinpicture", syncVideoOverlays, true);
    document.addEventListener("leavepictureinpicture", syncVideoOverlays, true);
    document.addEventListener("webkitpresentationmodechanged", syncVideoOverlays, true);
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", startObservers, { once: true });
  } else {
    startObservers();
  }
  document.addEventListener("loadstart", markMediaActive, true);
  document.addEventListener("loadedmetadata", (ev) => {
    markMediaActive(ev);
    scanDomMedia();
  }, true);
  document.addEventListener("play", (ev) => {
    markMediaActive(ev);
    scanDomMedia();
  }, true);
})();
