// Solen 浏览器扩展共享常量（与主程序 crates/app/src/browser.rs 保持一致）。

export const NATIVE_HOST_NAME = "org.solenapp.solen";
export const SAFARI_NATIVE_APP_ID = "app.solen.desktop.safari";
export const EXTENSION_VERSION = "1.0.6";
export const MIN_EXTENSION_VERSION = "0.7.1";
export const MIN_HOST_VERSION = "0.7.1";
export const NATIVE_PROTOCOL_VERSION = 2;
export const OFFICIAL_SITE_ORIGIN = "https://solenapp.org";

export const CAPABILITY_CHOOSE_VIDEO = "choose_video";
export const CAPABILITY_SITE_COOKIES = "site_cookies";
export const CAPABILITY_STREAM_MANIFEST = "stream_manifest";
export const CAPABILITY_PREFERRED_QUALITY = "preferred_quality";
export const CAPABILITY_SCOPED_COOKIES = "scoped_cookies";
export const EXTENSION_CAPABILITIES = Object.freeze([
  CAPABILITY_CHOOSE_VIDEO,
  CAPABILITY_SITE_COOKIES,
  CAPABILITY_STREAM_MANIFEST,
  CAPABILITY_PREFERRED_QUALITY,
  CAPABILITY_SCOPED_COOKIES,
]);

export const CONTEXT_MENU_DOWNLOAD_ID = "solen-download-single";
export const CONTEXT_MENU_DOWNLOAD_ALL_ID = "solen-download-all-links";

// 与宿主 crates/app/src/intake.rs 的 MAX_LINES 保持一致
export const MAX_BATCH_ITEMS = 2000;

// 普通窗口持久化「已关闭视频悬浮按钮的站点」与「在默认静默站点手动开启的站点」键名（无痕/私密窗口严禁写入 storage.local）
export const STORAGE_KEY_OVERLAY_DISABLED_HOSTS = "solenOverlayDisabledHosts";
export const STORAGE_KEY_OVERLAY_ENABLED_HOSTS = "solenOverlayEnabledHosts";

// 普通窗口持久化「已授权向桌面端提供登录态 Cookie 的站点」键名（无痕/私密窗口严禁读写）
export const STORAGE_KEY_COOKIE_AUTHORIZED_SITES = "solenAuthorizedCookieSites";

// 单条内联流清单最大缓存与透传体积（256 KiB）及单标签页总缓存上限（512 KiB）
export const MAX_INLINE_MANIFEST_BYTES = 256 * 1024;
export const MAX_TAB_MANIFEST_CACHE_BYTES = 512 * 1024;
export const MAX_PENDING_COOKIE_REQUESTS = 16;

// 视频悬浮按钮最小逻辑尺寸阈值（像素），过滤小图标与装饰性动画视频
export const VIDEO_OVERLAY_MIN_WIDTH = 200;
export const VIDEO_OVERLAY_MIN_HEIGHT = 120;

// Option/Alt 按住点击下载的临时放行窗口（毫秒）
export const ALT_BYPASS_WINDOW_MS = 2000;

// HTTP 请求方法短期记忆窗口（毫秒），用于识别非幂等 POST 下载并放行给浏览器
export const METHOD_CACHE_TTL_MS = 30_000;

// 每个标签页最多保留的嗅探媒体条数
export const MAX_MEDIA_PER_TAB = 64;
