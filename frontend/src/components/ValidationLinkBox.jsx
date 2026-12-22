import { Check, Copy, ExternalLink } from "lucide-react";
import { useEffect, useRef, useState } from "react";
import { copyText, isSafeHttpUrl } from "../utils/errorFormat";

export default function ValidationLinkBox({
  url,
  linkText = "",
  label = "需要完成账号验证，请复制或打开以下链接：",
  className = "",
}) {
  const [copyState, setCopyState] = useState("idle"); // idle | copied | failed
  const timerRef = useRef(null);

  useEffect(() => {
    return () => {
      if (timerRef.current) clearTimeout(timerRef.current);
    };
  }, []);

  if (!isSafeHttpUrl(url)) return null;
  const safeUrl = url.trim();

  const handleCopy = async (e) => {
    e.stopPropagation();
    const ok = await copyText(safeUrl);
    setCopyState(ok ? "copied" : "failed");
    if (timerRef.current) clearTimeout(timerRef.current);
    timerRef.current = setTimeout(() => setCopyState("idle"), 2000);
  };

  return (
    <div
      className={`bg-amber-500/10 border border-amber-500/30 rounded-lg p-3 space-y-2 text-left ${className}`}
      onClick={(e) => e.stopPropagation()}
    >
      <div className="text-xs text-amber-300 font-medium">{label}</div>
      <div className="bg-dark-900 border border-dark-600 rounded-md px-2.5 py-2 text-xs font-mono text-amber-100 break-all select-all max-h-32 overflow-y-auto">
        {safeUrl}
      </div>
      <div className="flex flex-wrap items-center gap-2">
        <button
          type="button"
          onClick={handleCopy}
          className="btn btn-secondary text-xs px-3 py-1.5 flex items-center gap-1.5"
        >
          {copyState === "copied" ? <Check size={13} className="text-green-400" /> : <Copy size={13} />}
          {copyState === "copied"
            ? "已复制"
            : copyState === "failed"
              ? "复制失败，请手动长按复制"
              : "复制验证链接"}
        </button>
        <a
          href={safeUrl}
          target="_blank"
          rel="noopener noreferrer"
          onClick={(e) => e.stopPropagation()}
          className="btn btn-primary text-xs px-3 py-1.5 flex items-center gap-1.5"
        >
          <ExternalLink size={13} />
          {linkText || "打开验证"}
        </a>
      </div>
    </div>
  );
}
