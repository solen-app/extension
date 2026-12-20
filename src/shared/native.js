// Native Messaging 通信：兼容 Chrome / Edge (chrome.*) 与 Firefox (browser.*)。

import {
  EXTENSION_CAPABILITIES,
  EXTENSION_VERSION,
  NATIVE_HOST_NAME,
  NATIVE_PROTOCOL_VERSION,
} from "./constants.js";

export const api = typeof globalThis.browser !== "undefined" ? globalThis.browser : globalThis.chrome;

/**
 * 检测当前运行的浏览器类型（chrome / edge / firefox）。
 * @returns {"chrome" | "edge" | "firefox"}
 */
export function detectBrowserKind() {
  const ua = typeof navigator !== "undefined" ? navigator.userAgent : "";
  if (/Firefox\//i.test(ua)) {
    return "firefox";
  }
  if (/Edg\//i.test(ua)) {
    return "edge";
  }
  return "chrome";
}

/**
 * 维护与 Solen Native Messaging 宿主的请求-响应通信。
 */
export class NativeBridgeClient {
  /**
   * @param {{ onHostQuery?: (frame: Record<string, any>) => Promise<Record<string, any> | null> }} [options]
   */
  constructor(options = {}) {
    this.browser = detectBrowserKind();
    this.nextId = 1;
    this.onHostQuery = typeof options.onHostQuery === "function" ? options.onHostQuery : null;
  }

  // Windows 更新时需替换宿主程序。端口仅在本次请求期间存活，超时或断线不影响并发交接。
  async request(type, payload = {}, timeoutMs = 4000) {
    const id = this.nextId++;
    const port = api.runtime.connectNative(NATIVE_HOST_NAME);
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
          const error = api.runtime.lastError || port.error;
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
        const extraHandshake =
          type === "hello" || type === "ping"
            ? {
                protocolVersion: NATIVE_PROTOCOL_VERSION,
                capabilities: [...EXTENSION_CAPABILITIES],
              }
            : {};
        port.postMessage({
          id,
          type,
          browser: this.browser,
          extensionVersion: EXTENSION_VERSION,
          ...extraHandshake,
          ...payload,
        });
      });
    } finally {
      clearTimeout(timer);
      port.disconnect();
    }
  }
}
