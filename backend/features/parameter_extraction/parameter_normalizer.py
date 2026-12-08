"""参数文本及目录层级的统一归一化规则。"""

from __future__ import annotations

import re
import unicodedata


COMPARISON_SYMBOL_SPACES = re.compile(r"\s*([<>≤≥])\s*")
COMMA_SPACES = re.compile(r"\s*[,，]\s*")
# 技术规格中常见的负号/连字符字形统一为 ASCII hyphen-minus。
# 仅用于参数值：字段层级中的字符保持原样，避免改动字段语义。
SPECIFICATION_DASH_TRANSLATION = str.maketrans({
    "‐": "-",  # U+2010 HYPHEN
    "‑": "-",  # U+2011 NON-BREAKING HYPHEN
    "‒": "-",  # U+2012 FIGURE DASH
    "–": "-",  # U+2013 EN DASH
    "—": "-",  # U+2014 EM DASH
    "―": "-",  # U+2015 HORIZONTAL BAR
    "−": "-",  # U+2212 MINUS SIGN
    "﹣": "-",  # U+FE63 SMALL HYPHEN-MINUS
    "－": "-",  # U+FF0D FULLWIDTH HYPHEN-MINUS
})
UNIT_SPACES = re.compile(
    r"(?<=\d)\s+(?=(?:GHz|MHz|kHz|Hz|dBm|dBc|dB|kV|mV|V|kA|mA|A|kW|mW|W|"
    r"Ω|ohm|μs|us|ns|ms|s|km|cm|mm|m|℃|°C|%)(?=$|[\s,，;；)）\]】<>≤≥]))"
)
CIRCLED_NUMBER_PATTERN = re.compile(r"([\u2460-\u2473\u24ea\u3251-\u325f\u32b1-\u32bf])")


def _cell_text(value: object) -> str:
    """将输入值规范为文本。"""
    return "" if value is None else str(value).strip()


def normalize_compatibility_text(value: object) -> str:
    """执行兼容归一化，但保留字段标题中的圈号数字。"""
    parts = CIRCLED_NUMBER_PATTERN.split(_cell_text(value))
    return "".join(part if index % 2 else unicodedata.normalize("NFKC", part)
                   for index, part in enumerate(parts))


def normalize_parameter_text(value: object) -> str:
    """统一参数文本中的兼容字符、括号、空白及比较符号两侧空格。"""
    normalized = normalize_compatibility_text(value)
    normalized = normalized.replace("（", "(").replace("）", ")")
    normalized = " ".join(normalized.split())
    return COMPARISON_SYMBOL_SPACES.sub(r"\1", normalized)


def normalize_parameter_value(value: object) -> str:
    """按审核规则统一技术规格值的标点与白名单单位写法。"""
    normalized = normalize_parameter_text(unicodedata.normalize("NFKC", _cell_text(value)))
    normalized = normalized.translate(SPECIFICATION_DASH_TRANSLATION)
    normalized = COMMA_SPACES.sub(",", normalized)
    return UNIT_SPACES.sub("", normalized)


def normalize_parameter_hierarchy(level: str, value: object) -> str:
    """仅执行字符级层级清洗，不再通过硬编码同义词改写标题。"""
    del level  # 保留参数以兼容现有调用签名。
    return normalize_parameter_text(value)
