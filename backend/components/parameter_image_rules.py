"""参数图 OCR 规则的 YAML 加载与热重载。"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from threading import Lock
from typing import Final

import yaml


RULES_DIR: Final = Path(__file__).resolve().parents[1] / "features" / "parameter_extraction" / "rules"
RULE_FILES: Final[dict[str, str]] = {
    "filename-exclude.yaml": "keywords",
    "filename-scoring-keyword.yaml": "keywords",
    "page-title-include.yaml": "titles",
    "page-title-exclude.yaml": "titles",
    "page-title-exclude-continue.yaml": "titles",
    "page-evidence-exclude.yaml": "evidence",
    "scoring-keyword.yaml": "keywords",
}


class ParameterImageRuleError(ValueError):
    """参数图规则文件无法使用。"""


@dataclass(frozen=True)
class ParameterImageRules:
    """按规则类别组织的参数图定位词条。"""

    filename_exclude_keywords: tuple[str, ...]
    filename_scoring_keywords: tuple[str, ...]
    page_title_include: tuple[str, ...]
    page_title_exclude: tuple[str, ...]
    page_title_exclude_continue: tuple[str, ...]
    page_evidence_exclude: tuple[str, ...]
    scoring_keywords: tuple[str, ...]


class ParameterImageRuleLoader:
    """按文件修改时间缓存规则，规则编辑后下一次找图自动生效。"""

    def __init__(self, rules_dir: Path = RULES_DIR) -> None:
        self.rules_dir = Path(rules_dir)
        self._fingerprint: tuple[tuple[str, int, int], ...] | None = None
        self._cached_rules: ParameterImageRules | None = None
        self._lock = Lock()

    def load(self) -> ParameterImageRules:
        fingerprint = self._current_fingerprint()
        with self._lock:
            if self._cached_rules is not None and fingerprint == self._fingerprint:
                return self._cached_rules
            rules = self._read_rules()
            self._fingerprint = fingerprint
            self._cached_rules = rules
            return rules

    def _current_fingerprint(self) -> tuple[tuple[str, int, int], ...]:
        if not self.rules_dir.is_dir():
            raise ParameterImageRuleError(f"参数图规则目录不存在：{self.rules_dir}")
        fingerprint: list[tuple[str, int, int]] = []
        for filename in RULE_FILES:
            path = self.rules_dir / filename
            if not path.is_file():
                raise ParameterImageRuleError(f"参数图规则文件不存在：{path}")
            stat = path.stat()
            fingerprint.append((filename, stat.st_mtime_ns, stat.st_size))
        return tuple(fingerprint)

    def _read_rules(self) -> ParameterImageRules:
        values = {
            filename: self._read_rule_file(self.rules_dir / filename, key)
            for filename, key in RULE_FILES.items()
        }
        return ParameterImageRules(
            filename_exclude_keywords=values["filename-exclude.yaml"],
            filename_scoring_keywords=values["filename-scoring-keyword.yaml"],
            page_title_include=values["page-title-include.yaml"],
            page_title_exclude=values["page-title-exclude.yaml"],
            page_title_exclude_continue=values["page-title-exclude-continue.yaml"],
            page_evidence_exclude=values["page-evidence-exclude.yaml"],
            scoring_keywords=values["scoring-keyword.yaml"],
        )

    @staticmethod
    def _read_rule_file(path: Path, expected_key: str) -> tuple[str, ...]:
        try:
            payload = yaml.safe_load(path.read_text(encoding="utf-8"))
        except (OSError, yaml.YAMLError) as error:
            raise ParameterImageRuleError(f"参数图规则文件无法解析：{path}：{error}") from error

        if not isinstance(payload, dict) or set(payload) != {expected_key}:
            raise ParameterImageRuleError(
                f"参数图规则文件格式错误：{path}，顶层只能包含“{expected_key}”列表"
            )
        items = payload[expected_key]
        if not isinstance(items, list) or any(
            not isinstance(item, str) or not item.strip() for item in items
        ):
            raise ParameterImageRuleError(
                f"参数图规则文件格式错误：{path}，“{expected_key}”必须是非空字符串列表"
            )
        normalized = tuple(item.strip() for item in items)
        if len(set(normalized)) != len(normalized):
            raise ParameterImageRuleError(f"参数图规则文件包含重复词条：{path}")
        return normalized


_default_loader = ParameterImageRuleLoader()


def load_parameter_image_rules() -> ParameterImageRules:
    """加载项目默认规则目录中的参数图 OCR 规则。"""
    return _default_loader.load()


def load_primary_title_bindings() -> dict[str, str]:
    """文件名是目标一级标题，titles 列表是原图一级标题。"""
    bindings = {}
    for path in sorted((RULES_DIR / "bind").glob("*.yaml")):
        for title in ParameterImageRuleLoader._read_rule_file(path, "titles"):
            if title in bindings:
                raise ParameterImageRuleError(f"图片一级标题重复绑定：{title}（{path}）")
            bindings[title] = path.stem
    return bindings


def load_crop_titles() -> tuple[str, ...]:
    """无需字段映射、仅用作裁图结束边界的补充标题。"""
    return ParameterImageRuleLoader._read_rule_file(RULES_DIR / "crop-title-include.yaml", "titles")
