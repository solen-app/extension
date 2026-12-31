// Native Messaging 通信：兼容 Chrome / Edge (chrome.*)、Firefox (browser.*) 与 Safari Web Extension (sendNativeMessage)。

import {
  EXTENSION_CAPABILITIES,
  EXTENSION_VERSION,
  NATIVE_HOST_NAME,
  NATIVE_PROTOCOL_VERSION,
  SAFARI_NATIVE_APP_ID,
} from "./constants.js";

export const api = typeof globalThis.browser !== "undefined" ? globalThis.browser : globalThis.chrome;

/**
 * 检测当前运行的浏览器类型（chrome / edge / firefox / safari）。
 * @param {string} [uaOverride]
 * @returns {"chrome" | "edge" | "firefox" | "safari"}
 */
export function detectBrowserKind(uaOverride) {
  const ua =
    typeof uaOverride === "string"
      ? uaOverride
      : typeof navigator !== "undefined"
        ? navigator.userAgent || ""
        : "";
  if (/Firefox\//i.test(ua)) {
    return "firefox";
  }
  if (/Edg(?:A|iOS)?\//i.test(ua)) {
    return "edge";
  }
  if (
    /Safari\//i.test(ua) &&
    !/(?:Chrome|Chromium|CriOS|FxiOS|OPR|Opera|Vivaldi|Brave)\//i.test(ua)
  ) {
    return "safari";
  }
  if (
    typeof uaOverride !== "string" &&
    typeof api?.runtime?.sendNativeMessage === "function" &&
    typeof api?.runtime?.connectNative !== "function"
  ) {
    return "safari";
  }
  return "chrome";
}

/**
 * 判断当前是否应走 Safari App Extension 单次请求-响应模式（`sendNativeMessage`）。
 * @param {string} browserKind
 * @param {any} [runtime]
 * @returns {boolean}
 */
export function shouldUseOneShotNativeMessaging(browserKind, runtime = api?.runtime) {
  if (browserKind === "safari") {
    return true;
  }
  return (
    typeof runtime?.sendNativeMessage === "function" &&
    typeof runtime?.connectNative !== "function"
  );
}

/**
 * 维护与 Solen Native Messaging 宿主的请求-响应通信。
 */
export class NativeBridgeClient {
  /**
   * @param {{
   *   onHostQuery?: (frame: Record<string, any>) => Promise<Record<string, any> | null>,
   *   browser?: "chrome" | "edge" | "firefox" | "safari",
   *   runtime?: any,
   * }} [options]
   */
  constructor(options = {}) {
    this.runtime = options.runtime || null;
    this.browser = options.browser || detectBrowserKind();
    this.nextId = 1;
    this.onHostQuery = typeof options.onHostQuery === "function" ? options.onHostQuery : null;
    this._pushPort = null;
  }

  _runtime() {
    return this.runtime || api?.runtime;
  }

  _buildMessage(id, type, payload = {}) {
    const extraHandshake =
      type === "hello" || type === "ping" || type === "listen_host_queries"
        ? {
            protocolVersion: NATIVE_PROTOCOL_VERSION,
            capabilities: [...EXTENSION_CAPABILITIES],
          }
        : {};
    return {
      id,
      type,
      browser: this.browser,
      extensionVersion: EXTENSION_VERSION,
      ...extraHandshake,
      ...payload,
    };
  }

  async _requestOneShot(id, message, timeoutMs) {
    const runtime = this._runtime();
    if (!runtime || typeof runtime.sendNativeMessage !== "function") {
      throw new Error("Native Messaging API unavailable");
    }
    const targetAppId = this.browser === "safari" ? SAFARI_NATIVE_APP_ID : NATIVE_HOST_NAME;
    const isBrowserPromiseRuntime =
      typeof globalThis.browser !== "undefined" && runtime === globalThis.browser.runtime;
    let timer;
    try {
      const reply = await new Promise((resolve, reject) => {
        let settled = false;
        const finish = (fn, val) => {
          if (settled) return;
          settled = true;
          fn(val);
        };
        timer = setTimeout(
          () => finish(reject, new Error("Native Messaging request timed out")),
          timeoutMs,
        );
        try {
          if (isBrowserPromiseRuntime) {
            // 标准 browser.* Promise API：严格单次 2 参调用，绝不二次重发
            const maybePromise = runtime.sendNativeMessage(targetAppId, message);
            if (maybePromise && typeof maybePromise.then === "function") {
              maybePromise.then(
                (res) => finish(resolve, res),
                (err) => finish(reject, err instanceof Error ? err : new Error(String(err))),
              );
            } else if (maybePromise && typeof maybePromise === "object") {
              finish(resolve, maybePromise);
            } else {
              finish(reject, new Error("Unexpected Native Messaging reply"));
            }
            return;
          }
          // 回调式 chrome.* 或自定义注入 runtime：单次 3 参调用，同时兼容回调与 Promise 返回值
          const maybePromise = runtime.sendNativeMessage(targetAppId, message, (res) => {
            if (runtime.lastError) {
              finish(reject, new Error(runtime.lastError.message || "Native host error"));
            } else {
              finish(resolve, res);
            }
          });
          if (maybePromise && typeof maybePromise.then === "function") {
            maybePromise.then(
              (res) => finish(resolve, res),
              (err) => finish(reject, err instanceof Error ? err : new Error(String(err))),
            );
          }
        } catch (err) {
          finish(reject, err instanceof Error ? err : new Error(String(err)));
        }
      });
      if (!reply || typeof reply !== "object") {
        throw new Error("Unexpected Native Messaging reply");
      }
      if (reply.id !== undefined && reply.id !== id) {
        throw new Error("Unexpected Native Messaging reply");
      }
      return reply;
    } finally {
      clearTimeout(timer);
    }
  }

  // Windows 更新时需替换宿主程序。端口仅在本次请求期间存活，超时或断线不影响并发交接。
  // Safari Web Extension 走 App Extension 单次请求-响应（sendNativeMessage）。
  async request(type, payload = {}, timeoutMs = 4000) {
    const id = this.nextId++;
    const message = this._buildMessage(id, type, payload);
    const runtime = this._runtime();
    if (shouldUseOneShotNativeMessaging(this.browser, runtime)) {
      return this._requestOneShot(id, message, timeoutMs);
    }
    if (!runtime || typeof runtime.connectNative !== "function") {
      throw new Error("Native Messaging API unavailable");
    }
    const port = runtime.connectNative(NATIVE_HOST_NAME);
    let timer;
    let settled = false;
    const pendingHostQueries = new Set();
    try {
      return await new Promise((resolve, reject) => {
        const finish = (fn, val) => {
          if (settled) return;
          settled = true;
          fn(val);
        };
        timer = setTimeout(() => finish(reject, new Error("Native Messaging request timed out")), timeoutMs);
        port.onDisconnect.addListener(() => {
          const error = runtime.lastError || port.error;
          finish(reject, new Error(error?.message || "Native host disconnected"));
        });
        port.onMessage.addListener((reply) => {
          if (
            reply &&
            typeof reply === "object" &&
            reply.id !== id &&
            (reply.type === "query_site_cookies" || reply.type === "get_site_cookies") &&
            this.onHostQuery
          ) {
            const job = Promise.resolve(this.onHostQuery(reply))
              .then((queryReply) => {
                if (!settled && queryReply && typeof queryReply === "object") {
                  port.postMessage({
                    ...(reply.id !== undefined ? { id: reply.id } : {}),
                    ...(reply.requestId !== undefined ? { requestId: reply.requestId } : {}),
                    ...queryReply,
                  });
                }
              })
              .catch(() => {
                if (!settled) {
                  port.postMessage({
                    ...(reply.id !== undefined ? { id: reply.id } : {}),
                    ...(reply.requestId !== undefined ? { requestId: reply.requestId } : {}),
                    type: "site_cookies_result",
                    ok: false,
                    status: "error",
                    cookies: [],
                    cookieHeader: "",
                  });
                }
              })
              .finally(() => {
                pendingHostQueries.delete(job);
              });
            pendingHostQueries.add(job);
            return;
          }
          if (reply?.id === id) {
            Promise.allSettled([...pendingHostQueries]).then(() => finish(resolve, reply));
          } else {
            finish(reject, new Error("Unexpected Native Messaging reply"));
          }
        });
        port.postMessage(message);
      });
    } finally {
      clearTimeout(timer);
      port.disconnect();
    }
  }

  /**
   * 维护单条面向本机桌面端的轻量推送监听通道（`listen_host_queries`），使桌面端粘贴链接时可毫秒级拉取普通窗口 Cookie。
   * 桌面端退出或更新时通道立即收到关闭通知并断开，绝不空转或阻塞 Windows 更新。
   */
  ensureHostQueryListener() {
    if (this._pushPort || !this.onHostQuery) {
      return false;
    }
    const runtime = this._runtime();
    if (
      shouldUseOneShotNativeMessaging(this.browser, runtime) ||
      !runtime ||
      typeof runtime.connectNative !== "function"
    ) {
      return false;
    }
    let port;
    try {
      port = runtime.connectNative(NATIVE_HOST_NAME);
    } catch {
      return false;
    }
    this._pushPort = port;
    const safePost = (payload) => {
      if (this._pushPort !== port) {
        return;
      }
      try {
        port.postMessage(payload);
      } catch {
        this.stopHostQueryListener();
      }
    };
    port.onDisconnect.addListener(() => {
      // 消费 Chromium runtime.lastError / port.error，避免宿主正常退出时产生 Unchecked runtime.lastError 告警
      void runtime.lastError;
      void port.error;
      if (this._pushPort === port) {
        this._pushPort = null;
      }
    });
    port.onMessage.addListener((reply) => {
      if (this._pushPort !== port || !reply || typeof reply !== "object") {
        return;
      }
      if (reply.type === "host_closing" || reply.appRunning === false) {
        this.stopHostQueryListener();
        return;
      }
      if (
        (reply.type === "query_site_cookies" || reply.type === "get_site_cookies") &&
        this.onHostQuery
      ) {
        void Promise.resolve()
          .then(() => this.onHostQuery(reply))
          .then((queryReply) => {
            if (queryReply && typeof queryReply === "object") {
              safePost({
                ...(reply.id !== undefined ? { id: reply.id } : {}),
                ...(reply.requestId !== undefined ? { requestId: reply.requestId } : {}),
                ...queryReply,
              });
            }
          })
          .catch(() => {
            safePost({
              ...(reply.id !== undefined ? { id: reply.id } : {}),
              ...(reply.requestId !== undefined ? { requestId: reply.requestId } : {}),
              type: "site_cookies_result",
              ok: false,
              status: "error",
              cookies: [],
              cookieHeader: "",
            });
          });
      }
    });
    try {
      port.postMessage(this._buildMessage("push-listen", "listen_host_queries", {}));
    } catch {
      this.stopHostQueryListener();
      return false;
    }
    return true;
  }

  stopHostQueryListener() {
    const port = this._pushPort;
    this._pushPort = null;
    if (port) {
      try {
        port.disconnect();
      } catch {
        // 忽略已断开端口异常
      }
    }
  }
}
