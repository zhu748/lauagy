const VALIDATION_LABEL_URL_RE = /验证链接[:：]\s*(https?:\/\/[^\s"'<>|]+)/i;
const VALIDATION_JSON_URL_RE = /"validation_url"\s*:\s*"(https?:\/\/[^"\s]+)"/i;
const VALIDATION_LINK_TEXT_RE = /"validation_url_link_text"\s*:\s*"([^"]+)"/i;
const VALIDATION_LINE_STRIP_RE = /(?:\r?\n|\s*\|\s*)验证链接[:：]\s*https?:\/\/[^\s"'<>|]+/i;
const CONTROL_CHAR_RE = /[\x00-\x1f\x7f\s]/;

export function isSafeHttpUrl(url) {
  if (typeof url !== "string") return false;
  const cleaned = url.trim();
  if (!cleaned || CONTROL_CHAR_RE.test(cleaned)) return false;
  try {
    const parsed = new URL(cleaned);
    return parsed.protocol === "http:" || parsed.protocol === "https:";
  } catch {
    return false;
  }
}

export async function copyText(text) {
  if (!text) return false;
  try {
    if (navigator.clipboard?.writeText && window.isSecureContext) {
      await navigator.clipboard.writeText(text);
      return true;
    }
    const ta = document.createElement("textarea");
    ta.value = text;
    ta.setAttribute("readonly", "");
    ta.style.position = "fixed";
    ta.style.top = "-9999px";
    ta.style.opacity = "0";
    document.body.appendChild(ta);
    ta.select();
    const ok = document.execCommand("copy");
    document.body.removeChild(ta);
    return Boolean(ok);
  } catch {
    return false;
  }
}

function extractValidationFromObject(parsed) {
  if (!parsed || typeof parsed !== "object") {
    return { validationUrl: "", validationLinkText: "" };
  }
  if (isSafeHttpUrl(parsed.validation_url)) {
    return {
      validationUrl: parsed.validation_url.trim(),
      validationLinkText:
        typeof parsed.validation_url_link_text === "string"
          ? parsed.validation_url_link_text.trim()
          : "",
    };
  }

  const err = parsed.error && typeof parsed.error === "object" ? parsed.error : null;
  const details = Array.isArray(err?.details) ? err.details : [];
  let validationUrl = "";
  let validationLinkText = "";
  let helpUrl = "";
  let helpDescription = "";
  let isValidationRequired =
    String(parsed.error_type || "").toLowerCase() === "validation_required" ||
    /VALIDATION_REQUIRED/i.test(`${err?.status || ""} ${err?.message || ""}`);

  for (const item of details) {
    if (!item || typeof item !== "object") continue;
    if (/VALIDATION_REQUIRED/i.test(String(item.reason || ""))) {
      isValidationRequired = true;
    }
    if (!validationUrl && item.metadata && typeof item.metadata === "object") {
      const candidate = item.metadata.validation_url;
      if (isSafeHttpUrl(candidate)) {
        validationUrl = candidate.trim();
        if (typeof item.metadata.validation_url_link_text === "string") {
          validationLinkText = item.metadata.validation_url_link_text.trim();
        }
      }
    }
    if (!helpUrl && Array.isArray(item.links)) {
      for (const link of item.links) {
        if (link && typeof link === "object" && isSafeHttpUrl(link.url)) {
          helpUrl = link.url.trim();
          if (typeof link.description === "string") {
            helpDescription = link.description.trim();
          }
          break;
        }
      }
    }
  }

  if (validationUrl) {
    return { validationUrl, validationLinkText };
  }
  if (isValidationRequired && helpUrl) {
    return { validationUrl: helpUrl, validationLinkText: helpDescription };
  }
  return { validationUrl: "", validationLinkText: "" };
}

export function extractValidationInfo(input) {
  if (!input) return { validationUrl: "", validationLinkText: "" };
  if (typeof input === "object") {
    return extractValidationFromObject(input);
  }
  const text = String(input).trim();
  if (!text) return { validationUrl: "", validationLinkText: "" };

  try {
    const parsed = JSON.parse(text);
    if (parsed && typeof parsed === "object") {
      const found = extractValidationFromObject(parsed);
      if (found.validationUrl) return found;
    }
  } catch {
    // 非完整 JSON（可能为拼接摘要或被截断日志）
  }

  const labelMatch = text.match(VALIDATION_LABEL_URL_RE);
  if (labelMatch && isSafeHttpUrl(labelMatch[1])) {
    return { validationUrl: labelMatch[1].trim(), validationLinkText: "" };
  }

  if (/validation_url/i.test(text)) {
    const jsonMatch = text.match(VALIDATION_JSON_URL_RE);
    if (
      jsonMatch &&
      !/\[truncated/i.test(jsonMatch[1]) &&
      isSafeHttpUrl(jsonMatch[1])
    ) {
      const textMatch = text.match(VALIDATION_LINK_TEXT_RE);
      return {
        validationUrl: jsonMatch[1].trim(),
        validationLinkText: textMatch ? textMatch[1].trim() : "",
      };
    }
  }

  return { validationUrl: "", validationLinkText: "" };
}

/**
 * 格式化上游错误内容：如果是 HTML 网关错误页（如 ÜberProxy 403 Error Code 69），
 * 提取可读摘要并保留原始 HTML 供折叠查看，避免把整页 HTML 塞进弹窗。
 * 若包含 Google 账号验证链接（VALIDATION_REQUIRED），同时提取 validationUrl 供复制与跳转。
 */
export function formatErrorDisplay(raw) {
  const text = typeof raw === "string" ? raw : raw == null ? "" : JSON.stringify(raw, null, 2);
  const trimmed = text.trim();
  if (!trimmed) {
    return { isHtml: false, summary: "无详细信息", raw: "", validationUrl: "", validationLinkText: "" };
  }

  const looksHtml =
    /^<!doctype\s+html/i.test(trimmed) ||
    /^<html[\s>]/i.test(trimmed) ||
    (/<head[\s>]/i.test(trimmed) && /<body[\s>]/i.test(trimmed));

  if (!looksHtml) {
    // 尝试解析 JSON 错误对象，给出简短摘要
    try {
      const parsed = JSON.parse(trimmed);
      if (parsed && typeof parsed === "object") {
        const validation = extractValidationFromObject(parsed);
        const msg =
          parsed?.error?.message ||
          parsed?.detail ||
          parsed?.message ||
          (typeof parsed?.error === "string" ? parsed.error : "");
        if (msg) {
          const cleanMsg = validation.validationUrl
            ? String(msg).replace(VALIDATION_LINE_STRIP_RE, "").trim()
            : String(msg);
          return {
            isHtml: false,
            summary: cleanMsg || String(msg),
            raw: JSON.stringify(parsed, null, 2),
            validationUrl: validation.validationUrl,
            validationLinkText: validation.validationLinkText,
          };
        }
      }
    } catch {
      // plain text
    }
    const validation = extractValidationInfo(trimmed);
    const cleanSummary = validation.validationUrl
      ? trimmed.replace(VALIDATION_LINE_STRIP_RE, "").trim()
      : trimmed;
    return {
      isHtml: false,
      summary: cleanSummary || trimmed,
      raw: trimmed,
      validationUrl: validation.validationUrl,
      validationLinkText: validation.validationLinkText,
    };
  }

  // 安全提取纯文本（不执行脚本、不注入 HTML 到 DOM）
  let title = "";
  let bodyText = "";
  try {
    const parser = new DOMParser();
    const doc = parser.parseFromString(trimmed, "text/html");
    doc.querySelectorAll("script, style, noscript, svg").forEach((el) => el.remove());
    title = (doc.title || "").trim();
    const h1 = (doc.querySelector("h1")?.textContent || "").trim();
    const code69Match = (doc.body?.textContent || "").match(/Error\s*Code\s*69[^.\n]*/i);
    const urlMatch = trimmed.match(/[?&]url=([^&"'\s<]+)/i);
    const parts = [];
    if (title) parts.push(title);
    if (h1 && h1 !== title) parts.push(h1);
    if (code69Match) {
      parts.push("检测到 sandbox 端点被 Google 内部锁定（Error Code 69），请改用 https://daily-cloudcode-pa.googleapis.com");
    }
    if (urlMatch) {
      try {
        parts.push(`目标 URL: ${decodeURIComponent(urlMatch[1])}`);
      } catch {
        parts.push(`目标 URL: ${urlMatch[1]}`);
      }
    }
    bodyText = parts.join(" — ") || (doc.body?.textContent || "").replace(/\s+/g, " ").trim().slice(0, 240);
  } catch {
    bodyText = title || "上游返回了 HTML 错误页面";
  }

  return {
    isHtml: true,
    summary: bodyText || "上游返回了 HTML 错误页面",
    raw: trimmed,
    validationUrl: "",
    validationLinkText: "",
  };
}
