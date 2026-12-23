import { formatCatalogMessage, normalizeUiLocale } from "../shared/i18n.js";
import { canChooseVideo, formatBytes, formatDuration } from "../shared/media.js";
import { api } from "../shared/native.js";
import { diagnoseHostStatus } from "../shared/onboarding.js";

/** @type {Record<string, any> | null} 当浏览器未精确命中规范语言包（如 zh-Hans-CN / zh-SG / zh-HK）时加载的精准回退词典 */
let fallbackLocaleCatalog = null;

async function ensureLocaleCatalog() {
  const uiLang =
    api.i18n?.getUILanguage?.() ||
    (typeof navigator !== "undefined" ? navigator.language : "") ||
    "en";
  const expectedLocale = normalizeUiLocale(uiLang);
  const rawActual = String(api.i18n?.getMessage?.("@@ui_locale") || "")
    .trim()
    .replace(/-/g, "_")
    .toLowerCase();
  const exactHit =
    rawActual === expectedLocale.toLowerCase() ||
    (expectedLocale === "en" && (rawActual === "en" || rawActual.startsWith("en_")));
  if (exactHit) {
    fallbackLocaleCatalog = null;
    return;
  }
  try {
    const url = api.runtime?.getURL?.(`_locales/${expectedLocale}/messages.json`);
    if (!url) return;
    const resp = await fetch(url);
    if (!resp.ok) return;
    const parsed = await resp.json();
    if (parsed && typeof parsed === "object") {
      fallbackLocaleCatalog = parsed;
    }
  } catch {
    fallbackLocaleCatalog = null;
  }
}

function msg(key, substitutions) {
  if (fallbackLocaleCatalog) {
    const override = formatCatalogMessage(fallbackLocaleCatalog, key, substitutions);
    if (override) return override;
  }
  return api.i18n.getMessage(key, substitutions) || key;
}

function sendBg(payload) {
  if (typeof globalThis.browser !== "undefined") {
    return api.runtime.sendMessage(payload);
  }
  return new Promise((resolve, reject) => {
    api.runtime.sendMessage(payload, (res) => {
      if (api.runtime.lastError) {
        reject(new Error(api.runtime.lastError.message));
      } else {
        resolve(res);
      }
    });
  });
}

const elRefresh = document.getElementById("btn-refresh");
const elSettings = document.getElementById("btn-settings");
const elStatusCard = document.getElementById("status-card");
const elStatusDot = document.getElementById("status-dot");
const elStatusTitle = document.getElementById("status-title");
const elStatusDetail = document.getElementById("status-detail");
const elOnboardingGuide = document.getElementById("onboarding-guide");
const elBtnGuidePrimary = document.getElementById("btn-guide-primary");
const elBtnGuideSecondary = document.getElementById("btn-guide-secondary");
const elBtnGuideSwitchPortable = document.getElementById("btn-guide-switch-portable");
const elIncognito = document.getElementById("incognito-banner");
const elSiteOverlayRow = document.getElementById("site-overlay-row");
const elSiteOverlayTitle = document.getElementById("site-overlay-title");
const elSiteOverlayHost = document.getElementById("site-overlay-host");
const elSiteOverlayIncognito = document.getElementById("site-overlay-incognito");
const elChkSiteOverlay = document.getElementById("chk-site-overlay");
const elCookiePromptBox = document.getElementById("cookie-prompt-box");
const elCookiePromptTitle = document.getElementById("cookie-prompt-title");
const elCookiePromptDetail = document.getElementById("cookie-prompt-detail");
const elBtnCookieDeny = document.getElementById("btn-cookie-deny");
const elBtnCookieOnce = document.getElementById("btn-cookie-once");
const elBtnCookieAllow = document.getElementById("btn-cookie-allow");
const elSiteCookieRow = document.getElementById("site-cookie-row");
const elSiteCookieCurrentWrap = document.getElementById("site-cookie-current-wrap");
const elSiteCookieTitle = document.getElementById("site-cookie-title");
const elSiteCookieHost = document.getElementById("site-cookie-host");
const elChkSiteCookie = document.getElementById("chk-site-cookie");
const elCookieSitesManage = document.getElementById("cookie-sites-manage");
const elBtnToggleCookieSites = document.getElementById("btn-toggle-cookie-sites");
const elBtnRevokeAllCookies = document.getElementById("btn-revoke-all-cookies");
const elCookieSitesList = document.getElementById("cookie-sites-list");
const elMediaHeading = document.getElementById("media-heading");
const elMediaSummary = document.getElementById("media-summary");
const elMediaBatchBar = document.getElementById("media-batch-bar");
const elChkSelectAll = document.getElementById("chk-select-all");
const elSelectAllText = document.getElementById("select-all-text");
const elSelectedCount = document.getElementById("selected-count");
const elBtnChooseVideo = document.getElementById("btn-choose-video");
const elBtnDownloadSelected = document.getElementById("btn-download-selected");
const elMediaList = document.getElementById("media-list");
const elMediaEmpty = document.getElementById("media-empty");
const elFeedback = document.getElementById("feedback");
const elShortcut = document.getElementById("shortcut-hint");

/** @type {Set<string>} 当前弹窗勾选的可下载媒体 URL 集合 */
const selectedKeys = new Set();
/** @type {Record<string, any> | null} */
let currentState = null;
/** @type {ReturnType<typeof diagnoseHostStatus> | null} */
let currentDiagnosis = null;
/** @type {boolean | undefined} Windows 便携版首次注册引导与常规安装包视图手动切换覆盖 */
let portableGuideOverride = undefined;
/** @type {(() => void) | null} */
let guidePrimaryHandler = null;
/** @type {(() => void) | null} */
let guideSecondaryHandler = null;
/** @type {(() => void) | null} */
let guideSwitchHandler = null;
let cookieSitesExpanded = false;

function updateShortcutHint(state) {
  const autoTakeoverSupported =
    state?.capabilities?.autoTakeoverSupported !== undefined
      ? Boolean(state.capabilities.autoTakeoverSupported)
      : Boolean(api?.downloads);
  if (!autoTakeoverSupported) {
    elShortcut.textContent = msg("shortcutHintSafari");
    return;
  }
  const isMac = /Mac|iPhone|iPad/i.test(navigator.platform || navigator.userAgent || "");
  elShortcut.textContent = msg(isMac ? "shortcutHintMac" : "shortcutHintOther");
}

function initStaticText() {
  elBtnChooseVideo.textContent = msg("btnChooseVideo");
  elRefresh.textContent = msg("btnRefresh");
  elSettings.textContent = msg("btnOpenApp");
  elMediaHeading.textContent = msg("sectionMedia");
  elMediaEmpty.textContent = msg("mediaEmpty");
  elIncognito.textContent = msg("incognitoNotice");
  elSiteOverlayTitle.textContent = msg("overlayToggleLabel");
  elSiteOverlayIncognito.textContent = msg("overlayToggleIncognitoHint");
  elSiteCookieTitle.textContent = msg("cookieAuthToggleLabel");
  elCookiePromptDetail.textContent = msg("cookiePromptDetail");
  elBtnCookieDeny.textContent = msg("cookieBtnDeny");
  elBtnCookieOnce.textContent = msg("cookieBtnOnce");
  elBtnCookieAllow.textContent = msg("cookieBtnAllowSite");
  elBtnRevokeAllCookies.textContent = msg("cookieBtnRevokeAll");
  elSelectAllText.textContent = msg("selectAllDownloadable");
  updateShortcutHint(null);
}

function showFeedback(text, isOk = false) {
  if (!text) {
    elFeedback.classList.add("hidden");
    elFeedback.textContent = "";
    elFeedback.classList.remove("ok");
    return;
  }
  elFeedback.textContent = text;
  elFeedback.classList.toggle("ok", Boolean(isOk));
  elFeedback.classList.remove("hidden");
}

function isItemSelectable(item) {
  return Boolean(item && item.status === "supported" && !item.drm && item.downloadable !== false);
}

function getDownloadableItems(state) {
  const items = Array.isArray(state?.media) ? state.media : [];
  return items.filter(isItemSelectable);
}

function isHostReady(state) {
  return Boolean(
    currentDiagnosis?.state === "ready" &&
      state?.host?.appRunning &&
      state?.host?.compatible !== false,
  );
}

function platformDisplayName(platformOs) {
  if (platformOs === "mac") return msg("platformMac");
  if (platformOs === "win") return msg("platformWin");
  return msg("platformLinux");
}

async function openOfficialGuideUrl(targetUrl) {
  if (!targetUrl) return;
  try {
    const res = await sendBg({ type: "popup_open_official_url", url: targetUrl });
    if (!res?.ok) {
      showFeedback(msg("sendFailed", [res?.message || "unknown"]));
    }
  } catch (err) {
    showFeedback(msg("sendFailed", [err instanceof Error ? err.message : String(err)]));
  }
}

function configureGuideButtons({
  visible = false,
  primaryLabel = "",
  onPrimary = null,
  secondaryLabel = "",
  onSecondary = null,
  switchLabel = "",
  onSwitch = null,
} = {}) {
  guidePrimaryHandler = onPrimary;
  guideSecondaryHandler = onSecondary;
  guideSwitchHandler = onSwitch;

  elOnboardingGuide.classList.toggle("hidden", !visible);
  elBtnGuidePrimary.textContent = primaryLabel;
  elBtnGuidePrimary.classList.toggle("hidden", !visible || !primaryLabel);
  elBtnGuideSecondary.textContent = secondaryLabel;
  elBtnGuideSecondary.classList.toggle("hidden", !visible || !secondaryLabel);
  elBtnGuideSwitchPortable.textContent = switchLabel;
  elBtnGuideSwitchPortable.classList.toggle("hidden", !visible || !switchLabel);
}

function syncBatchBar() {
  const downloadable = getDownloadableItems(currentState);
  const totalDownloadable = downloadable.length;
  elMediaBatchBar.classList.toggle("hidden", totalDownloadable === 0);
  if (totalDownloadable === 0) {
    return;
  }
  let count = 0;
  for (const item of downloadable) {
    if (selectedKeys.has(item.key)) {
      count += 1;
    }
  }
  const hostReady = isHostReady(currentState);
  elBtnChooseVideo.classList.toggle(
    "hidden",
    !currentState.host?.chooseVideo || currentState.drmDetected || !downloadable.some(canChooseVideo),
  );
  elBtnChooseVideo.disabled =
    !count ||
    !hostReady ||
    downloadable.some((item) => selectedKeys.has(item.key) && !canChooseVideo(item));
  elChkSelectAll.checked = count > 0 && count === totalDownloadable;
  elChkSelectAll.indeterminate = count > 0 && count < totalDownloadable;
  elSelectedCount.textContent = msg("selectedCount", [String(count)]);
  const urlCount = new Set(
    downloadable.filter((item) => selectedKeys.has(item.key)).map((item) => item.url),
  ).size;
  elBtnDownloadSelected.textContent = msg("btnDownloadSelected", [String(urlCount)]);
  elBtnDownloadSelected.disabled = count === 0 || !hostReady;
}

function renderStatus(state) {
  const host = state.host || {};
  const uiLanguage =
    api.i18n?.getUILanguage?.() ||
    (typeof navigator !== "undefined" ? navigator.language : "") ||
    "en";
  const diag = diagnoseHostStatus({
    host,
    extensionVersion: state.extensionVersion,
    platformOs: state.platformOs,
    browser: state.browser,
    uiLanguage,
    portableMode: portableGuideOverride,
  });
  currentDiagnosis = diag;
  elStatusCard.dataset.onboardingState = diag.state;
  elStatusCard.dataset.outdatedSide = diag.outdatedSide || "";
  elStatusDot.className = "dot";

  if (diag.state === "ready") {
    portableGuideOverride = undefined;
    elStatusDot.classList.add("ok");
    elStatusTitle.textContent = msg("statusConnected");
    if (state.capabilities?.autoTakeoverSupported === false) {
      elStatusDetail.textContent = msg("statusConnectedSafariDetail");
    } else {
      const takeoverLabel = host.rules?.autoTakeover ? msg("takeoverOn") : msg("takeoverOff");
      elStatusDetail.textContent = msg("statusConnectedDetail", [takeoverLabel]);
    }
    elSettings.disabled = false;
    configureGuideButtons({ visible: false });
  } else if (diag.state === "host_forbidden") {
    elStatusDot.classList.add("danger");
    elStatusTitle.textContent = msg("statusHostForbiddenTitle");
    elStatusDetail.textContent = msg("statusHostForbiddenDetail");
    elSettings.disabled = true;
    configureGuideButtons({
      visible: true,
      primaryLabel: msg("btnUpdateDesktopApp"),
      onPrimary: () => {
        void openOfficialGuideUrl(diag.primaryUrl);
      },
      secondaryLabel: msg("btnRecheckConnection"),
      onSecondary: () => {
        void refresh();
      },
    });
  } else if (diag.state === "app_not_running") {
    elStatusDot.classList.add("warn");
    elStatusTitle.textContent = diag.hostVersion
      ? msg("statusNotRunningWithVer", [diag.hostVersion])
      : msg("statusNotRunning");
    elStatusDetail.textContent = msg("statusNotRunningDetail");
    elSettings.disabled = true;
    configureGuideButtons({
      visible: true,
      primaryLabel: msg("btnRecheckRunning"),
      onPrimary: () => {
        void refresh();
      },
    });
  } else if (diag.state === "windows_portable_unregistered") {
    elStatusDot.classList.add("warn");
    elStatusTitle.textContent = msg("statusWinPortableTitle");
    elStatusDetail.textContent = msg("statusWinPortableDetail");
    elSettings.disabled = true;
    configureGuideButtons({
      visible: true,
      primaryLabel: msg("btnPortableRegisteredRecheck"),
      onPrimary: () => {
        void refresh();
      },
      secondaryLabel: msg("btnOpenDownloadPage"),
      onSecondary: () => {
        void openOfficialGuideUrl(diag.downloadPageUrl);
      },
      switchLabel: diag.canSwitchPortableGuide ? msg("btnSwitchBackToInstallGuide") : "",
      onSwitch: diag.canSwitchPortableGuide
        ? () => {
            portableGuideOverride = false;
            if (currentState) {
              renderStatus(currentState);
              renderMedia(currentState);
            }
          }
        : null,
    });
  } else if (diag.state === "version_outdated") {
    elStatusDot.classList.add("danger");
    elSettings.disabled = true;
    if (diag.outdatedSide === "extension") {
      elStatusTitle.textContent = msg("statusExtOutdatedTitle");
      elStatusDetail.textContent = msg("statusExtOutdatedDetail", [
        diag.currentVersion,
        diag.requiredVersion,
      ]);
      configureGuideButtons({
        visible: true,
        primaryLabel: msg("btnUpdateExtension"),
        onPrimary: () => {
          void openOfficialGuideUrl(diag.primaryUrl);
        },
        secondaryLabel: msg("btnRecheckConnection"),
        onSecondary: () => {
          void refresh();
        },
      });
    } else {
      elStatusTitle.textContent = msg("statusHostOutdatedTitle");
      elStatusDetail.textContent = msg("statusHostOutdatedDetail", [
        diag.currentVersion,
        diag.requiredVersion,
      ]);
      configureGuideButtons({
        visible: true,
        primaryLabel: msg("btnUpdateDesktopApp"),
        onPrimary: () => {
          void openOfficialGuideUrl(diag.primaryUrl);
        },
        secondaryLabel: msg("btnRecheckConnection"),
        onSecondary: () => {
          void refresh();
        },
      });
    }
  } else {
    elStatusDot.classList.add("warn");
    elStatusTitle.textContent = msg("statusNotInstalled");
    elStatusDetail.textContent = msg("statusNotInstalledDetail");
    elSettings.disabled = true;
    configureGuideButtons({
      visible: true,
      primaryLabel: msg("btnDownloadAppForOs", [platformDisplayName(diag.platformOs)]),
      onPrimary: () => {
        void openOfficialGuideUrl(diag.directInstallerUrl);
      },
      secondaryLabel: msg("btnOpenDownloadPage"),
      onSecondary: () => {
        void openOfficialGuideUrl(diag.downloadPageUrl);
      },
      switchLabel: diag.canSwitchPortableGuide ? msg("btnSwitchToPortableGuide") : "",
      onSwitch: diag.canSwitchPortableGuide
        ? () => {
            portableGuideOverride = true;
            if (currentState) {
              renderStatus(currentState);
              renderMedia(currentState);
            }
          }
        : null,
    });
  }
  updateShortcutHint(state);
  const incognito = Boolean(state.tab?.incognito);
  elIncognito.classList.toggle("hidden", !incognito);

  const siteHost = state.tab?.host || "";
  if (siteHost) {
    elSiteOverlayRow.classList.remove("hidden");
    const silentNote =
      state.overlayDefaultSilent && !state.overlayEnabled
        ? ` · ${msg("overlayDefaultSilentHint")}`
        : "";
    elSiteOverlayHost.textContent = `${siteHost}${silentNote}`;
    elChkSiteOverlay.checked = Boolean(state.overlayEnabled);
    elSiteOverlayIncognito.classList.toggle("hidden", !incognito);
  } else {
    elSiteOverlayRow.classList.add("hidden");
  }

  renderCookieAuthorization(state);
}

function renderCookieAuthorization(state) {
  const incognito = Boolean(state.tab?.incognito);
  const cookieAuth = state.cookieAuth || {};
  const pending = Array.isArray(cookieAuth.pendingRequests) ? cookieAuth.pendingRequests : [];
  const authorizedSites = Array.isArray(cookieAuth.authorizedSites) ? cookieAuth.authorizedSites : [];
  const currentAuthKey = cookieAuth.currentAuthKey || "";
  const currentSite = cookieAuth.currentSite || "";

  if (!incognito && pending.length > 0) {
    const first = pending[0];
    elCookiePromptBox.classList.remove("hidden");
    elCookiePromptTitle.textContent = msg("cookiePromptTitle", [first.site]);
    elCookiePromptBox.dataset.requestId = first.requestId;
  } else {
    elCookiePromptBox.classList.add("hidden");
    delete elCookiePromptBox.dataset.requestId;
  }

  const showCurrentToggle = !incognito && Boolean(currentAuthKey);
  const showManageList = !incognito && authorizedSites.length > 0;
  elSiteCookieRow.classList.toggle("hidden", !showCurrentToggle && !showManageList);

  if (showCurrentToggle) {
    elSiteCookieCurrentWrap.classList.remove("hidden");
    elSiteCookieHost.textContent = `${currentSite} · ${msg("cookieAuthNormalOnlyHint")}`;
    elChkSiteCookie.checked = Boolean(cookieAuth.currentAuthorized);
  } else {
    elSiteCookieCurrentWrap.classList.add("hidden");
  }

  if (showManageList) {
    elCookieSitesManage.classList.remove("hidden");
    elBtnToggleCookieSites.textContent = msg("cookieAuthorizedCount", [String(authorizedSites.length)]);
    elCookieSitesList.classList.toggle("hidden", !cookieSitesExpanded);
    elCookieSitesList.replaceChildren();
    for (const siteKey of authorizedSites) {
      const item = document.createElement("div");
      item.className = "cookie-site-item";
      const label = document.createElement("span");
      label.className = "cookie-site-name";
      label.textContent = siteKey;
      const revokeBtn = document.createElement("button");
      revokeBtn.type = "button";
      revokeBtn.className = "btn-link danger";
      revokeBtn.textContent = msg("cookieBtnRevokeOne");
      revokeBtn.addEventListener("click", async () => {
        revokeBtn.disabled = true;
        try {
          const res = await sendBg({
            type: "popup_cookie_set_site",
            authKey: siteKey,
            authorized: false,
          });
          if (res?.ok) {
            await refresh();
          }
        } finally {
          revokeBtn.disabled = false;
        }
      });
      item.appendChild(label);
      item.appendChild(revokeBtn);
      elCookieSitesList.appendChild(item);
    }
  } else {
    cookieSitesExpanded = false;
    elCookieSitesManage.classList.add("hidden");
    elCookieSitesList.classList.add("hidden");
    elCookieSitesList.replaceChildren();
  }
}

function renderMedia(state) {
  const items = Array.isArray(state.media) ? state.media : [];
  const downloadable = items.filter(isItemSelectable);
  const validKeys = new Set(downloadable.map((i) => i.key));
  for (const existing of Array.from(selectedKeys)) {
    if (!validKeys.has(existing)) {
      selectedKeys.delete(existing);
    }
  }

  elMediaSummary.textContent = msg("mediaSummary", [String(items.length), String(downloadable.length)]);
  elMediaList.replaceChildren();
  elMediaEmpty.classList.toggle("hidden", items.length > 0);
  if (state.lastFeedback) {
    showFeedback(state.lastFeedback.text, state.lastFeedback.ok);
  } else {
    showFeedback("");
  }

  for (const item of items) {
    const selectable = isItemSelectable(item);
    const row = document.createElement("div");
    row.className = "media-item";
    if (!selectable) {
      row.classList.add("unselectable");
    } else if (selectedKeys.has(item.key)) {
      row.classList.add("selected");
    }

    const chk = document.createElement("input");
    chk.type = "checkbox";
    chk.className = "media-checkbox";
    chk.checked = selectable && selectedKeys.has(item.key);
    // DRM 与仅识别不可下载条目严禁勾选
    chk.disabled = !selectable;
    if (item.status === "drm" || item.drm) {
      chk.title = msg("drmHint");
    }
    chk.addEventListener("change", () => {
      if (!selectable) {
        chk.checked = false;
        return;
      }
      if (chk.checked) {
        selectedKeys.add(item.key);
        row.classList.add("selected");
      } else {
        selectedKeys.delete(item.key);
        row.classList.remove("selected");
      }
      syncBatchBar();
    });
    row.appendChild(chk);

    const info = document.createElement("div");
    info.className = "media-info";

    const name = document.createElement("div");
    name.className = "media-name";
    name.textContent = item.title || item.filename || item.url;
    name.title = item.url;
    info.appendChild(name);

    const meta = document.createElement("div");
    meta.className = "media-meta";

    const fmtBadge = document.createElement("span");
    fmtBadge.className = "badge format";
    fmtBadge.textContent = item.format || "MEDIA";
    meta.appendChild(fmtBadge);

    const stateBadge = document.createElement("span");
    if (item.status === "drm" || item.drm) {
      stateBadge.className = "badge drm";
      stateBadge.textContent = item.drmSystem ? `DRM (${item.drmSystem})` : msg("badgeDrm");
      stateBadge.title = msg("drmHint");
    } else if (selectable) {
      stateBadge.className = "badge supported";
      stateBadge.textContent = msg("badgeDownloadable");
    } else {
      stateBadge.className = "badge detected";
      stateBadge.textContent = msg("badgeDetectedOnly");
    }
    meta.appendChild(stateBadge);

    const extras = [];
    if (item.quality) extras.push(item.quality);
    const dur = formatDuration(item.durationSec);
    if (dur) extras.push(dur);
    const sz = formatBytes(item.sizeBytes);
    if (sz) extras.push(sz);
    if (extras.length > 0) {
      const details = document.createElement("span");
      details.textContent = extras.join(" · ");
      meta.appendChild(details);
    }

    info.appendChild(meta);
    row.appendChild(info);

    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = selectable ? "btn btn-primary" : "btn btn-secondary";
    btn.textContent = item.status === "drm" || item.drm ? "DRM" : msg("btnDownload");
    btn.disabled = !selectable || !isHostReady(state);
    if (item.status === "drm" || item.drm) {
      btn.title = msg("drmHint");
    }
    btn.addEventListener("click", async () => {
      if (!selectable) return;
      btn.disabled = true;
      showFeedback("");
      try {
        const res = await sendBg({ type: "popup_download_media", key: item.key, tabId: state.tab.id, pageUrl: state.tab.url });
        if (res && res.ok && res.accepted) {
          btn.textContent = msg("btnSent");
        } else {
          btn.disabled = false;
          showFeedback(msg("sendFailed", [res?.message || "unknown"]));
        }
      } catch (err) {
        btn.disabled = false;
        showFeedback(msg("sendFailed", [err instanceof Error ? err.message : String(err)]));
      }
    });
    row.appendChild(btn);
    elMediaList.appendChild(row);
  }

  syncBatchBar();
}

async function refresh() {
  try {
    const state = await sendBg({ type: "popup_state" });
    if (state && state.ok) {
      currentState = state;
      renderStatus(state);
      renderMedia(state);
    }
  } catch (err) {
    currentState = {
      host: { reachable: false, appRunning: false, lastError: err instanceof Error ? err.message : String(err) },
      tab: null,
      media: [],
    };
    renderStatus(currentState);
    renderMedia(currentState);
  }
}

elChkSelectAll.addEventListener("change", () => {
  const downloadable = getDownloadableItems(currentState);
  selectedKeys.clear();
  if (elChkSelectAll.checked) {
    for (const item of downloadable) {
      selectedKeys.add(item.key);
    }
  }
  if (currentState) {
    renderMedia(currentState);
  }
});

elBtnChooseVideo.addEventListener("click", async () => {
  elBtnChooseVideo.disabled = true;
  try {
    const res = await sendBg({
      type: "popup_choose_video",
      keys: [...selectedKeys],
      tabId: currentState.tab.id,
      pageUrl: currentState.tab.url,
    });
    if (!res?.ok || !res.accepted) throw new Error(res?.message || msg("errRequestFailed"));
    selectedKeys.clear();
    renderMedia(currentState);
    showFeedback(msg("overlaySent"), true);
  } catch (err) {
    showFeedback(msg("sendFailed", [err instanceof Error ? err.message : String(err)]));
    syncBatchBar();
  }
});

elBtnDownloadSelected.addEventListener("click", async () => {
  const downloadable = getDownloadableItems(currentState);
  // 普通下载按地址去重，保留用户实际选中的框架。选片则保留每个框架。
  const chosen = [...new Map(downloadable.filter((item) => selectedKeys.has(item.key))
    .map((item) => [item.url, item.key])).values()];
  if (chosen.length === 0) {
    return;
  }
  elBtnDownloadSelected.disabled = true;
  showFeedback("");
  try {
    const res = await sendBg({ type: "popup_download_media_batch", keys: chosen, tabId: currentState.tab.id, pageUrl: currentState.tab.url });
    if (res && res.ok && res.accepted) {
      showFeedback(
        res.kind === "batch" || chosen.length >= 2 ? msg("btnBatchSent") : msg("btnSent"),
        true,
      );
      selectedKeys.clear();
      if (currentState) {
        renderMedia(currentState);
      }
    } else {
      showFeedback(msg("sendFailed", [res?.message || "unknown"]));
      syncBatchBar();
    }
  } catch (err) {
    showFeedback(msg("sendFailed", [err instanceof Error ? err.message : String(err)]));
    syncBatchBar();
  }
});

elChkSiteOverlay.addEventListener("change", async () => {
  const enabled = elChkSiteOverlay.checked;
  elChkSiteOverlay.disabled = true;
  try {
    const res = await sendBg({
      type: "overlay_set_site_enabled",
      enabled,
      tabId: currentState?.tab?.id ?? -1,
      incognito: Boolean(currentState?.tab?.incognito),
      pageUrl: currentState?.tab?.url || "",
    });
    if (res && res.ok) {
      if (currentState) {
        currentState.overlayEnabled = Boolean(res.enabled);
      }
      elChkSiteOverlay.checked = Boolean(res.enabled);
    } else {
      elChkSiteOverlay.checked = !enabled;
    }
  } catch {
    elChkSiteOverlay.checked = !enabled;
  } finally {
    elChkSiteOverlay.disabled = false;
  }
});

elChkSiteCookie.addEventListener("change", async () => {
  const authorized = elChkSiteCookie.checked;
  const authKey = currentState?.cookieAuth?.currentAuthKey || "";
  if (!authKey) {
    elChkSiteCookie.checked = false;
    return;
  }
  elChkSiteCookie.disabled = true;
  try {
    const res = await sendBg({
      type: "popup_cookie_set_site",
      authKey,
      authorized,
      pageUrl: currentState?.tab?.url || "",
    });
    if (res?.ok) {
      await refresh();
    } else {
      elChkSiteCookie.checked = !authorized;
      if (res?.message) showFeedback(res.message);
    }
  } catch {
    elChkSiteCookie.checked = !authorized;
  } finally {
    elChkSiteCookie.disabled = false;
  }
});

elBtnToggleCookieSites.addEventListener("click", () => {
  cookieSitesExpanded = !cookieSitesExpanded;
  if (currentState) {
    renderCookieAuthorization(currentState);
  }
});

elBtnRevokeAllCookies.addEventListener("click", async () => {
  elBtnRevokeAllCookies.disabled = true;
  try {
    const res = await sendBg({ type: "popup_cookie_revoke_all" });
    if (res?.ok) {
      cookieSitesExpanded = false;
      await refresh();
    }
  } finally {
    elBtnRevokeAllCookies.disabled = false;
  }
});

async function respondCookiePrompt(decision) {
  const requestId = elCookiePromptBox.dataset.requestId;
  if (!requestId) return;
  elBtnCookieDeny.disabled = true;
  elBtnCookieOnce.disabled = true;
  elBtnCookieAllow.disabled = true;
  try {
    const res = await sendBg({
      type: "popup_cookie_respond_request",
      requestId,
      decision,
    });
    if (res?.ok) {
      await refresh();
    } else if (res?.message) {
      showFeedback(res.message);
    }
  } finally {
    elBtnCookieDeny.disabled = false;
    elBtnCookieOnce.disabled = false;
    elBtnCookieAllow.disabled = false;
  }
}

elBtnCookieDeny.addEventListener("click", () => {
  void respondCookiePrompt("deny");
});
elBtnCookieOnce.addEventListener("click", () => {
  void respondCookiePrompt("allow_once");
});
elBtnCookieAllow.addEventListener("click", () => {
  void respondCookiePrompt("allow_remember");
});

elBtnGuidePrimary.addEventListener("click", () => {
  if (guidePrimaryHandler) {
    guidePrimaryHandler();
  }
});

elBtnGuideSecondary.addEventListener("click", () => {
  if (guideSecondaryHandler) {
    guideSecondaryHandler();
  }
});

elBtnGuideSwitchPortable.addEventListener("click", () => {
  if (guideSwitchHandler) {
    guideSwitchHandler();
  }
});

elRefresh.addEventListener("click", () => {
  void refresh();
});

elSettings.addEventListener("click", async () => {
  try {
    const reply = await sendBg({ type: "popup_open_settings" });
    if (!reply?.ok) showFeedback(msg("sendFailed", [reply?.message || msg("statusDisconnectedDetail")]));
  } catch (err) {
    showFeedback(msg("sendFailed", [err instanceof Error ? err.message : String(err)]));
  }
});

void (async () => {
  await ensureLocaleCatalog();
  initStaticText();
  await refresh();
})();
