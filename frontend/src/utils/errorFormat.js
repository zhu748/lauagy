/**
 * 格式化上游错误内容：如果是 HTML 网关错误页（如 ÜberProxy 403 Error Code 69），
 * 提取可读摘要并保留原始 HTML 供折叠查看，避免把整页 HTML 塞进弹窗。
 */
export function formatErrorDisplay(raw) {
  const text = typeof raw === "string" ? raw : raw == null ? "" : JSON.stringify(raw, null, 2);
  const trimmed = text.trim();
  if (!trimmed) {
    return { isHtml: false, summary: "无详细信息", raw: "" };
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
        const msg =
          parsed?.error?.message ||
          parsed?.detail ||
          parsed?.message ||
          (typeof parsed?.error === "string" ? parsed.error : "");
        if (msg) {
          return {
            isHtml: false,
            summary: String(msg),
            raw: JSON.stringify(parsed, null, 2),
          };
        }
      }
    } catch {
      // plain text
    }
    return { isHtml: false, summary: trimmed, raw: trimmed };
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
  };
}
