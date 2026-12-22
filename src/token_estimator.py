"""简单的 token 估算，不追求精确"""
from __future__ import annotations

from typing import Any, Dict


def estimate_input_tokens(payload: Dict[str, Any]) -> int:
    """粗略估算 token 数：字符数 / 4 + 图片固定值（跳过 base64 图片数据）"""
    total_chars = 0
    image_count = 0

    def count_str(obj: Any) -> None:
        nonlocal total_chars, image_count
        if isinstance(obj, str):
            total_chars += len(obj)
        elif isinstance(obj, dict):
            obj_type = obj.get("type")
            if obj_type == "image":
                image_count += 1
                source = obj.get("source")
                if isinstance(source, dict) and source.get("type") == "base64":
                    return
            if obj_type == "image_url":
                image_count += 1
                image_url = obj.get("image_url")
                url_val = image_url.get("url") if isinstance(image_url, dict) else image_url
                if isinstance(url_val, str) and url_val.startswith("data:"):
                    return
            if "inlineData" in obj or "inline_data" in obj:
                image_count += 1
                for k, v in obj.items():
                    if k in ("inlineData", "inline_data"):
                        continue
                    count_str(v)
                return
            for k, v in obj.items():
                if k == "data" and isinstance(v, str) and len(v) > 256 and obj.get("type") == "base64":
                    continue
                count_str(v)
        elif isinstance(obj, list):
            for item in obj:
                count_str(item)

    count_str(payload)

    # 粗略估算：字符数/4 + 每张图片300 tokens
    return max(1, total_chars // 4 + image_count * 300)
