"""填写任务链的最新原图/Markdown；旧版本先备份，不改独立任务。"""
import io
import json
import hashlib
import threading
import zipfile
from pathlib import Path
from uuid import uuid4
from PIL import Image

from config import settings
from schemas.task import Task, TaskConfigSnapshot
from features.parameter_extraction import source_originals
from features.shared.parameter_matcher import normalize_sku


_publish_lock = threading.RLock()


def fill_task_root(db, task_id, snapshots=None):
    current, seen, previous = str(task_id), set(), None
    while current not in seen:
        seen.add(current)
        row = snapshots.get(current) if snapshots is not None else db.query(TaskConfigSnapshot).filter_by(task_id=current).first()
        # 旧任务可能引用已归档的父任务，以仍存在的最早填写任务隔离产物。
        if row is None and previous is not None:
            return previous
        if row is None or row.task_type != "fill_parameters":
            raise ValueError("来源必须是参数填写任务")
        config = json.loads(row.config_json or "{}")
        nested = config.get("rerun_by_skus") or config.get("resume_from_markdown") or {}
        parent = str(nested.get("source_task_id") or "")
        if not parent:
            return current
        previous, current = current, parent
    raise ValueError("填写任务链存在循环")


def validate_rerun_slot(db, task_id, skus, *, record_ids=None):
    root = fill_task_root(db, task_id)
    for task, snapshot in db.query(Task, TaskConfigSnapshot).join(TaskConfigSnapshot, Task.id == TaskConfigSnapshot.task_id).filter(
            TaskConfigSnapshot.task_type == "fill_parameters", Task.status.in_(["pending", "running", "awaiting_review"])).all():
        config = json.loads(snapshot.config_json or "{}")
        rerun = config.get("rerun_by_skus") or {}
        overlap = (set(record_ids) & set(rerun["record_ids"]) if record_ids and rerun.get("record_ids")
                   else set(skus) & set(rerun.get("skus") or []))
        if overlap and fill_task_root(db, task.id) == root:
            raise ValueError("同一填写任务链已有这些SKU正在重跑，请先完成或取消：" + "、".join(sorted(overlap)))


def _atomic_bytes(path, content):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(uuid4().hex + ".tmp")
    try:
        temporary.write_bytes(content)
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def _json_bytes(value):
    return json.dumps(value, ensure_ascii=False, indent=2).encode("utf-8")


def _manifest(task_id):
    folder = settings.TASKS_DIR / f"{task_id}_extraction_markdown"
    path = folder / "manifest.json"
    data = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {"images": []}
    if not isinstance(data.get("images"), list):
        raise ValueError("任务Markdown清单格式错误")
    return folder, path, data


def _matching(entries, context):
    matches = [entry for entry in entries if
               (entry.get("record_id") == context["record_id"] and entry.get("table_id") == context["table_id"])
               or (not entry.get("record_id") and normalize_sku(entry.get("sku") or Path(entry.get("image_name", "")).stem.removesuffix("_long")) == context["sku"]
                   and entry.get("category") == context["table_name"])]
    if len(matches) > 1:
        raise ValueError("同一SKU有多个Markdown条目，不能猜选覆盖")
    return matches[0] if matches else None


def publish_fill_artifacts(db, task_id, base_token, contexts):
    """单记录成组替换任务链产物；失败恢复备份，保留其他成功记录。"""
    snapshots = {row.task_id: row for row in db.query(TaskConfigSnapshot).filter_by(task_type="fill_parameters").all()}
    root = fill_task_root(db, task_id, snapshots)
    chain = []
    for key in snapshots:
        try:
            if fill_task_root(db, key, snapshots) == root:
                chain.append(key)
        except ValueError:
            continue
    result = {"root_task_id": root, "updated": [], "errors": {}}
    with _publish_lock:
        for context in contexts:
            try:
                _publish_one(db, task_id, root, chain, base_token, context)
                result["updated"].append({"table_id": context["table_id"], "record_id": context["record_id"], "sku": context["sku"]})
            except (OSError, ValueError, KeyError, zipfile.BadZipFile) as error:
                result["errors"][str(context.get("record_id") or context.get("sku"))] = str(error)
    return result


def _publish_one(db, task_id, root, chain, base_token, context):
    folder, _, manifest = _manifest(task_id)
    entry = _matching(manifest["images"], context)
    if not entry or entry.get("status") != "completed":
        raise ValueError("缺少本次成功提取的Markdown，保留旧产物")
    md = (folder / str(entry["markdown_file"])).resolve()
    if not md.is_relative_to(folder.resolve()) or not md.is_file():
        raise ValueError("Markdown文件缺失或路径不安全")
    image = Path((context.get("image_result") or {}).get("long_image_path") or entry.get("image_path") or "")
    if not image.is_file():
        raise ValueError("本次拼接图缺失，不能只更新Markdown")
    image_bytes, markdown_bytes = image.read_bytes(), md.read_bytes()
    if not image_bytes or not markdown_bytes.strip():
        raise ValueError("拼接图或Markdown为空，保留旧产物")
    with Image.open(io.BytesIO(image_bytes)) as verified:
        verified.verify()
    from features.parameter_extraction.markdown_merge_service import parse_markdown
    parse_markdown(markdown_bytes.decode("utf-8"), source_label="重跑最新Markdown")
    record = {"base_token": base_token, "table_id": context["table_id"], "record_id": context["record_id"],
              "sku": context["sku"], "image_path": context["path"], "fill_source_task_id": root}
    version = hashlib.sha256(image_bytes + markdown_bytes + task_id.encode()).hexdigest()
    identity_hash = hashlib.sha256(json.dumps([context["table_id"], context["record_id"]]).encode()).hexdigest()
    backup = settings.TASKS_DIR / "temp" / "fill-artifact-history" / root / identity_hash / version
    journal = backup / "manifest.json"
    if journal.is_file():
        saved = json.loads(journal.read_text(encoding="utf-8"))
        if saved.get("status") == "completed":
            return
        # 上次进程可能在成组覆盖途中退出，先按已落盘的备份恢复，再重试。
        index = source_originals._record_path(record)
        for item in reversed(saved.get("files") or []):
            path = Path(item["path"])
            if not path.resolve().is_relative_to(settings.TASKS_DIR.resolve()) and path != index:
                raise ValueError("备份恢复路径超出任务范围")
            if item.get("backup"):
                source_backup = (backup / item["backup"]).resolve()
                if not source_backup.is_relative_to(backup.resolve()):
                    raise ValueError("备份文件路径不安全")
                _atomic_bytes(path, source_backup.read_bytes())
            else:
                path.unlink(missing_ok=True)
    plan = {}
    for target_task in chain:
        target_state = db.get(Task, target_task)
        if target_task != task_id and target_state and target_state.status in {"pending", "running", "awaiting_review"}:
            continue
        target, manifest_path, target_manifest = _manifest(target_task)
        row = _matching(target_manifest["images"], context)
        if row is None and target_task not in {root, task_id}:
            continue
        if row is None:
            row = {"index": max([0, *(int(item.get("index") or 0) for item in target_manifest["images"])]) + 1,
                   "markdown_file": identity_hash[:20] + ".md"}
            target_manifest["images"].append(row)
        name = Path(str(row["markdown_file"])).name
        if name != row["markdown_file"] or name in {"", ".", ".."}:
            raise ValueError("原任务Markdown文件名不安全")
        image_name = identity_hash[:20] + image.suffix.lower()
        destination = target / "image" / image_name
        row.update({**entry, "index": row["index"], "markdown_file": name, "image_name": image_name,
                    "image_path": str(destination.resolve()), "table_id": context["table_id"],
                    "record_id": context["record_id"], "sku": context["sku"], "category": context["table_name"],
                    "latest_source_task_id": task_id, "artifact_version": version})
        plan[target / name] = markdown_bytes
        plan[destination] = image_bytes
        for diagnostic in (entry.get("diagnostic_files") or {}).values():
            if Path(str(diagnostic)).name != diagnostic:
                raise ValueError("识别诊断文件名不安全")
            diagnostic_path = (folder / str(diagnostic)).resolve()
            if not diagnostic_path.is_relative_to(folder.resolve()) or not diagnostic_path.is_file():
                raise ValueError("本次识别诊断产物缺失或路径不安全")
            plan[target / diagnostic_path.name] = diagnostic_path.read_bytes()
        plan[manifest_path] = _json_bytes(target_manifest)
        archive = io.BytesIO()
        contents = {path.relative_to(target).as_posix(): path.read_bytes() for path in target.rglob("*") if path.is_file()}
        contents.update({path.relative_to(target).as_posix(): data for path, data in plan.items() if path.is_relative_to(target)})
        with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as output:
            for name, data in contents.items():
                output.writestr(name, data)
        plan[settings.TASKS_DIR / f"{target_task}_extraction_markdown.zip"] = archive.getvalue()
    index = source_originals._record_path(record)
    if index.is_file():
        prior = json.loads(index.read_text(encoding="utf-8"))
        prior_id = str(prior.get("provenance") or "").removeprefix("fill-rerun:")
        previous, current = db.get(Task, prior_id), db.get(Task, task_id)
        if previous and current and previous.created_at > current.created_at:
            raise ValueError("已有较新重跑产物，禁止旧任务晚完成后覆盖")
    old = {}
    for path in [*plan, index]:
        if not path.resolve().is_relative_to(settings.TASKS_DIR.resolve()) and path != index:
            raise ValueError("产物覆盖路径超出任务目录")
        old[path] = path.read_bytes() if path.is_file() else None
    backup.mkdir(parents=True, exist_ok=True)
    files = []
    for number, (path, content) in enumerate(old.items()):
        name = f"{number:04d}.bak"
        if content is not None:
            (backup / name).write_bytes(content)
        files.append({"path": str(path), "backup": name if content is not None else None})
    _atomic_bytes(journal, _json_bytes({"status": "pending", "files": files}))
    try:
        for path, content in plan.items():
            _atomic_bytes(path, content)
        source_originals.save_original(record, image, provenance=f"fill-rerun:{task_id}", markdown=md)
        _atomic_bytes(journal, _json_bytes({"status": "completed", "files": files}))
    except Exception:
        for path, content in reversed(list(old.items())):
            if content is None:
                path.unlink(missing_ok=True)
            else:
                _atomic_bytes(path, content)
        raise
