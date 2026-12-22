import { useEffect, useRef } from "react";
import { AlertCircle, AlertTriangle, CheckCircle, Info, X } from "lucide-react";

/**
 * 通用消息弹窗
 * type: success / error / warning / info
 * size: sm / md / lg
 */
export default function Modal({ type = "info", size = "md", title, children, onClose }) {
  const backdropDownRef = useRef(false);
  const closeBtnRef = useRef(null);

  useEffect(() => {
    const prevActive = document.activeElement;
    closeBtnRef.current?.focus();
    const onKey = (e) => {
      if (e.key === "Escape") onClose?.();
    };
    document.addEventListener("keydown", onKey);
    return () => {
      document.removeEventListener("keydown", onKey);
      prevActive?.focus?.();
    };
  }, [onClose]);

  const typeMap = {
    success: { icon: <CheckCircle size={20} className="text-green-400" />, border: "border-green-500/40", iconBg: "bg-green-500/15" },
    error: { icon: <AlertCircle size={20} className="text-red-400" />, border: "border-red-500/40", iconBg: "bg-red-500/15" },
    warning: { icon: <AlertTriangle size={20} className="text-amber-400" />, border: "border-amber-500/40", iconBg: "bg-amber-500/15" },
    info: { icon: <Info size={20} className="text-blue-400" />, border: "border-blue-500/40", iconBg: "bg-blue-500/15" },
  };
  const styles = typeMap[type] || typeMap.info;
  const maxWidthClass = size === "lg" ? "max-w-2xl" : size === "sm" ? "max-w-sm" : "max-w-md";

  return (
    <div
      className="fixed inset-0 z-50 flex items-center justify-center p-4 bg-black/60"
      onMouseDown={(e) => {
        backdropDownRef.current = e.target === e.currentTarget;
      }}
      onClick={(e) => {
        if (backdropDownRef.current && e.target === e.currentTarget) onClose?.();
        backdropDownRef.current = false;
      }}
    >
      <div
        role="dialog"
        aria-modal="true"
        aria-label={title || "提示"}
        className={`card ${maxWidthClass} w-full border ${styles.border} p-0 overflow-hidden`}
        onClick={(e) => e.stopPropagation()}
      >
        <div className="flex items-center justify-between px-4 py-3 border-b border-dark-700">
          <div className="flex items-center gap-2 min-w-0">
            <span className={`p-1.5 rounded-lg shrink-0 ${styles.iconBg}`}>{styles.icon}</span>
            <h3 className="text-sm font-semibold text-gray-200 truncate">{title}</h3>
          </div>
          <button
            ref={closeBtnRef}
            type="button"
            aria-label="关闭弹窗"
            onClick={onClose}
            className="text-gray-400 hover:text-white shrink-0"
          >
            <X size={16} />
          </button>
        </div>
        <div className="px-4 py-3 text-sm text-gray-300 max-h-[65vh] overflow-y-auto break-words">
          {children}
        </div>
        <div className="px-4 py-3 border-t border-dark-700 text-right">
          <button type="button" onClick={onClose} className="btn btn-secondary text-xs px-4 py-1.5">
            关闭
          </button>
        </div>
      </div>
    </div>
  );
}
