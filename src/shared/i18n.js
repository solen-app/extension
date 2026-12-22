// 浏览器扩展 UI 语言归一化与回退消息格式化纯函数。
// 解决 Chromium / Firefox 在 zh-Hans-CN、zh-SG、zh-HK、zh-Hant 等区域标签下
// 因 _locales 仅含 en / zh_CN / zh_TW 而意外回退到 default_locale ("en") 的问题。

export const SUPPORTED_LOCALES = Object.freeze(["zh_CN", "zh_TW", "en"]);

/**
 * 将 BCP 47 / WebExtensions 语言标签归一化到本扩展支持的语言包键（"zh_CN" | "zh_TW" | "en"）。
 * - 简体中文：zh、zh-CN、zh_CN、zh-SG、zh-Hans、zh-Hans-CN、zh-Hans-SG 等 -> "zh_CN"
 * - 繁体中文：zh-TW、zh_TW、zh-HK、zh-MO、zh-Hant、zh-Hant-TW、zh-Hant-HK 等 -> "zh_TW"
 * - 其余语言 -> "en"
 *
 * @param {string | null | undefined} rawLocale
 * @returns {"zh_CN" | "zh_TW" | "en"}
 */
export function normalizeUiLocale(rawLocale) {
  const cleaned = String(rawLocale || "").trim().replace(/_/g, "-").toLowerCase();
  if (!cleaned) {
    return "en";
  }
  const subtags = cleaned.split("-").filter(Boolean);
  if (subtags[0] !== "zh") {
    return "en";
  }
  // 显式 script 优先于 region（例如 zh-Hans-HK / zh-Hans-TW 仍归简体，zh-Hant-CN 归繁体）
  if (subtags.includes("hans")) {
    return "zh_CN";
  }
  if (subtags.includes("hant")) {
    return "zh_TW";
  }
  if (subtags.includes("tw") || subtags.includes("hk") || subtags.includes("mo")) {
    return "zh_TW";
  }
  return "zh_CN";
}

/**
 * 格式化 WebExtensions messages.json 单条消息的占位符（$NAME$ -> $1/$2/...）。
 *
 * @param {Record<string, { message?: string, placeholders?: Record<string, { content?: string }> }> | null} catalog
 * @param {string} key
 * @param {string | string[] | undefined} [substitutions]
 * @returns {string}
 */
export function formatCatalogMessage(catalog, key, substitutions) {
  const entry = catalog && typeof catalog === "object" ? catalog[key] : null;
  if (!entry || typeof entry.message !== "string") {
    return "";
  }
  const args = Array.isArray(substitutions)
    ? substitutions.map((v) => String(v ?? ""))
    : substitutions !== undefined && substitutions !== null
      ? [String(substitutions)]
      : [];
  const placeholderMap = new Map();
  const placeholders = entry.placeholders && typeof entry.placeholders === "object" ? entry.placeholders : null;
  if (placeholders) {
    for (const [phName, phDef] of Object.entries(placeholders)) {
      const content = typeof phDef?.content === "string" ? phDef.content : "";
      const resolved = content.replace(/\$(\d+)/g, (_, idxStr) => {
        const idx = Number(idxStr) - 1;
        return idx >= 0 && idx < args.length ? args[idx] : "";
      });
      placeholderMap.set(phName.toLowerCase(), resolved);
    }
  }
  return entry.message.replace(/\$\$|\$([A-Za-z0-9_@]+)\$/g, (match, phName) => {
    if (match === "$$") {
      return "$";
    }
    const keyLower = String(phName || "").toLowerCase();
    return placeholderMap.has(keyLower) ? placeholderMap.get(keyLower) : match;
  });
}
