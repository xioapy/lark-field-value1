"""按任务审核拆分规则提供可下载的 Markdown 派生产物。"""

from __future__ import annotations

import hashlib
import io
import json
import zipfile
from pathlib import Path

from config import settings
from features.field_review.mapping_review_v5_service import load_mapping_review
from features.field_review.value_split_service import parse_split_values
from features.shared.parameter_path import serialize_parameter_path


def _rewrite(text: str, rules: dict[str, dict[str, object]]) -> str:
    by_source = {source.casefold(): rule for source, rule in rules.items()}
    output: list[str] = []
    for line in text.splitlines(keepends=True):
        content = line.rstrip("\r\n")
        path, separator, value = content.partition(":")
        rule = by_source.get(path.casefold()) if separator else None
        if not rule:
            output.append(line)
            continue
        ending = line[len(content):] or "\n"
        for name, part_value in parse_split_values(value, rule):
            target = serialize_parameter_path([rule["primary"], rule["secondary"], name])
            output.append(f"{target}:{part_value}{ending}")
    return "".join(output)


def reviewed_markdown_artifact(task_id: str, artifact: Path) -> Path:
    """原文件保留作提取证据；下载路径指向按当前草稿重建的审核版。"""
    try:
        review = load_mapping_review(task_id)
    except ValueError:
        return artifact
    rules = (review.get("draft") or {}).get("value_splits") or {}
    if not rules:
        return artifact
    digest = hashlib.sha256((str(artifact.resolve()) + json.dumps(rules, ensure_ascii=False, sort_keys=True)).encode()).hexdigest()[:16]
    destination = settings.TASKS_DIR / f"{task_id}_mapping_review_markdown" / f"{artifact.stem}_{digest}{artifact.suffix}"
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = destination.with_suffix(destination.suffix + ".tmp")
    if artifact.suffix.lower() == ".zip":
        with zipfile.ZipFile(artifact, "r") as original, zipfile.ZipFile(temporary, "w") as revised:
            rewritten_counts: dict[str, int] = {}
            contents: list[tuple[zipfile.ZipInfo, bytes]] = []
            for info in original.infolist():
                data = original.read(info.filename)
                if info.filename.lower().endswith(".md"):
                    updated = _rewrite(data.decode("utf-8-sig"), rules)
                    data = updated.encode("utf-8")
                    rewritten_counts[Path(info.filename).name] = len([line for line in updated.splitlines() if line.strip()])
                contents.append((info, data))
            for info, data in contents:
                if info.filename == "manifest.json":
                    manifest = json.loads(data.decode("utf-8-sig"))
                    for image in manifest.get("images") or []:
                        name = image.get("markdown_file")
                        if name in rewritten_counts:
                            image["parameter_count"] = rewritten_counts[name]
                    data = (json.dumps(manifest, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
                revised.writestr(info, data)
    else:
        temporary.write_text(_rewrite(artifact.read_text(encoding="utf-8-sig"), rules), encoding="utf-8")
    temporary.replace(destination)
    return destination
