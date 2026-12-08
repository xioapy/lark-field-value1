"""审核开关的全站默认值；已有任务只使用自己的草稿。"""
import json

from config import settings
from models.task import MappingReviewDefaults


def load_mapping_review_defaults() -> MappingReviewDefaults:
    path = settings.CONFIG_DIR / "mapping_review_defaults.json"
    try:
        return MappingReviewDefaults.model_validate_json(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return MappingReviewDefaults()


def save_mapping_review_defaults(value: MappingReviewDefaults) -> None:
    path = settings.CONFIG_DIR / "mapping_review_defaults.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".json.tmp")
    temporary.write_text(json.dumps(value.model_dump(), ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temporary.replace(path)
