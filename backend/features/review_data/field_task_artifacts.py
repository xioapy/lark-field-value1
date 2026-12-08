"""字段审核任务的文件类型目录。"""
import json
import time
import uuid
from pathlib import Path

from config import settings


def field_task_directory(task) -> Path:
    name = str(task.name or "字段审核").strip()
    for character in '<>:"/\\|?*':
        name = name.replace(character, "_")
    name = name.rstrip(". ")[:100] or "字段审核"
    return settings.TASKS_DIR / f"{name}_{task.id}"


def image_scan_path(task) -> Path:
    return field_task_directory(task) / "json" / "image_scan.json"


def save_image_scan(path: Path, scan: dict) -> None:
    """原子保存检查点；Windows 读文件或杀毒扫描可能短暂阻止替换。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    temporary.write_text(json.dumps(scan, ensure_ascii=False, default=str), encoding="utf-8")
    for attempt in range(8):
        try:
            temporary.replace(path)
            return
        except PermissionError:
            if attempt == 7:
                # 保留临时检查点供恢复，不覆盖或删除旧的有效文件。
                raise
            time.sleep(0.05 * (attempt + 1))


def task_json_path(task_id: str, suffix: str) -> Path:
    """旧任务保留原位置，新字段审核任务按文件类型存放。"""
    from features.product_detail.data_source import tasks_dir
    legacy = tasks_dir() / f"{task_id}_{suffix}.json"
    if legacy.is_file():
        return legacy
    directories = [path for path in tasks_dir().glob(f"*_{task_id}") if path.is_dir()]
    return directories[0] / "json" / legacy.name if len(directories) == 1 else legacy
