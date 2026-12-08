"""按商品品类为逐图提取追加提示词，并生成可复用结果的指纹。"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any


PROMPTS_DIR = Path(__file__).resolve().parent / "prompts"
CATEGORY_DIR = PROMPTS_DIR / "category"
OUTPUT_SECTIONS = ("## 七、输出约束", "## 内容与输出约束")

CategoryScope = tuple[str, str] | None


def _safe_category_name(value: str) -> str:
    name = str(value or "").strip()
    if name in {".", ".."} or any(char in name for char in '/\\<>:"|?*\0'):
        return ""
    return name


def _category_paths(scope: CategoryScope) -> list[Path]:
    if not scope:
        return []
    major = _safe_category_name(scope[0])
    minor = _safe_category_name(scope[1])
    if not major:
        return []
    paths = [CATEGORY_DIR / f"{major}.md"]
    if minor:
        paths.append(CATEGORY_DIR / major / f"{minor}.md")
    return paths


def category_prompt_text(scope: CategoryScope) -> str:
    """只加载已存在的本品类文件；小类规则排在大类规则之后。"""
    fragments: list[str] = []
    root = CATEGORY_DIR.resolve()
    for path in _category_paths(scope):
        if not path.is_file() or not path.resolve().is_relative_to(root):
            continue
        content = path.read_text(encoding="utf-8").strip()
        if content:
            fragments.append(content)
    return "\n\n".join(fragments)


def compose_category_prompt(base_prompt: str, scope: CategoryScope) -> str:
    """把品类规则放在输出约束之前，保留原模板的输出要求。"""
    addition = category_prompt_text(scope)
    if not addition:
        return base_prompt
    for marker in OUTPUT_SECTIONS:
        if marker in base_prompt:
            return base_prompt.replace(marker, f"{addition}\n\n{marker}", 1)
    return f"{base_prompt.rstrip()}\n\n{addition}"


def extraction_prompt_signature(
    prompt_file: str,
    category: str,
    scope: CategoryScope,
) -> str:
    """包含基础模板、实际加载的品类规则和本图分类上下文。"""
    base = (PROMPTS_DIR / prompt_file).read_text(encoding="utf-8")
    payload = json.dumps(
        {
            "base": base,
            "category": str(category or "").strip() or "未分类",
            "scope": list(scope) if scope else None,
            "category_rules": category_prompt_text(scope),
        },
        ensure_ascii=False,
        sort_keys=True,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def reusable_extraction(entry: Any, prompt_signature: str | None) -> bool:
    """保留历史无指纹结果；新结果按指纹失效，纯 OCR 不受影响。"""
    if not isinstance(entry, dict) or entry.get("status") != "completed":
        return False
    if (prompt_signature is None or entry.get("actual_engine") == "ocr"
            or "prompt_signature" not in entry):
        return True
    return entry.get("prompt_signature") == prompt_signature
