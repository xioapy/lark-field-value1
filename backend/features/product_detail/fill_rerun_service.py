"""参数图衔接现有填写重跑；不复制选图、提取或填写流程。"""
import json
from datetime import datetime

from schemas.task import Task, TaskConfigSnapshot
from features.workflow.fill_artifact_service import fill_task_root
from features.value_fill.fill_markdown_resume_service import resolve_inherited_fill_config
from features.workflow.sku_rerun_service import preflight_fill_sku_rerun
from features.parameter_extraction.source_originals import find_original, find_original_markdown


def source_tasks(db, task_id, selected_id=""):
    from . import batch_service as batch
    with batch._lock(task_id):
        state = batch.batch_store.metadata(db, task_id)
    resolved, result = {}, []
    rows = db.query(Task, TaskConfigSnapshot).join(TaskConfigSnapshot, Task.id == TaskConfigSnapshot.task_id).filter(
        TaskConfigSnapshot.task_type == "fill_parameters").order_by(Task.created_at.desc()).all()
    for task, snapshot in rows:
        if selected_id and task.id != selected_id:
            continue
        try:
            config = resolve_inherited_fill_config(db, snapshot)
            if not any(item.get("table_id") == state["table_id"] for item in config.get("tables", [])):
                continue
            if task.lark_url not in resolved:
                resolved[task.lark_url] = batch.LarkClient().resolve_url(task.lark_url)
            source = resolved[task.lark_url]
            if (source.get("base_token") or source.get("app_token")) != state["base_token"]:
                continue
            result.append({"id": task.id, "name": task.name, "status": task.status,
                           "root_task_id": fill_task_root(db, task.id), "created_at": task.created_at.isoformat()})
        except (ValueError, OSError) as error:
            if selected_id:
                raise ValueError(f"无法确认来源填写任务：{error}") from error
    return result


def register(db, task_id, source_id, child_id):
    from . import batch_service as batch
    candidates = source_tasks(db, task_id, source_id)
    if len(candidates) != 1:
        raise ValueError("请选择绑定同一多维表和数据表的填写任务")
    child, source = db.get(Task, child_id), db.get(Task, source_id)
    snapshot = db.query(TaskConfigSnapshot).filter_by(task_id=child_id).first()
    config = json.loads(snapshot.config_json or "{}") if snapshot else {}
    rerun = config.get("rerun_by_skus") or {}
    if (not child or child.status != "pending" or not snapshot or snapshot.task_type != "fill_parameters"
            or rerun.get("source_task_id") != source_id):
        raise ValueError("只能关联由所选填写任务新建、尚未启动的重跑任务")
    source_snapshot = db.query(TaskConfigSnapshot).filter_by(task_id=source_id).one()
    preview = preflight_fill_sku_rerun(source, source_snapshot, rerun.get("skus") or [], db=db,
                                     record_ids=rerun.get("record_ids"))
    if not preview.can_create:
        raise ValueError("SKU重跑预检未通过，请重新校验")
    with batch._lock(task_id):
        state = batch._load(db, task_id)
        if state.get("operation"):
            raise ValueError("参数图批次正在处理，请稍后关联")
        ids = {item.record_id for item in preview.items}
        selected = [row for row in state["records"] if row["record_id"] in ids]
        if len(selected) != len(ids) or any(item.table_id != state["table_id"] for item in preview.items):
            raise ValueError("重跑SKU必须属于当前参数图批次及数据表")
        if any(row["status"] != "published" and (row["journal"] or row.get("attachment_write") or row.get("text_journal")) for row in selected):
            raise ValueError("目标SKU有未完成的写回，请先恢复写回")
        root = candidates[0]["root_task_id"]
        followup = {"batch_task_id": task_id, "record_ids": sorted(ids), "fill_source_task_id": root,
                    "status": "waiting_fill", "revisions": {row["record_id"]: row["revision"] for row in selected}}
        if config.get("parameter_chart_followup") not in (None, followup):
            raise ValueError("重跑任务已关联其他生成请求")
        config["parameter_chart_followup"] = followup
        snapshot.config_json = json.dumps(config, ensure_ascii=False)
        state.setdefault("fill_reruns", [])
        if child_id not in state["fill_reruns"]:
            state["fill_reruns"].append(child_id)
        state["fill_source_task_id"] = source_id
        batch._save(db, task_id, state)
    return {"id": child_id}


def followups(db, ids):
    result = []
    for child_id in ids:
        task = db.get(Task, child_id)
        snapshot = db.query(TaskConfigSnapshot).filter_by(task_id=child_id).first()
        if task and snapshot:
            config = json.loads(snapshot.config_json or "{}")
            summary = json.loads(snapshot.summary_json or "{}")
            result.append({"id": child_id, "name": task.name, "task_status": task.status,
                           **(config.get("parameter_chart_followup") or {}),
                           "artifact_errors": (summary.get("latest_artifacts") or {}).get("errors", {})})
    return result


def resume(db, child_id):
    from . import batch_service as batch
    task = db.get(Task, child_id)
    snapshot = db.query(TaskConfigSnapshot).filter_by(task_id=child_id).first()
    if not task or not snapshot or task.status != "completed":
        return []
    config = json.loads(snapshot.config_json or "{}")
    followup = config.get("parameter_chart_followup")
    if not followup or followup.get("status") in {"generating", "completed"}:
        return []
    batch_id = followup["batch_task_id"]
    with batch._lock(batch_id):
        state = batch._load(db, batch_id)
        if state.get("operation"):
            return []
        summary = json.loads(snapshot.summary_json or "{}")
        outcome = summary.get("latest_artifacts") or {}
        available = {item["record_id"] for item in outcome.get("updated", []) if item["table_id"] == state["table_id"]}
        try:
            selected = [row for row in state["records"] if row["record_id"] in followup["record_ids"]]
            if any(row["record_id"] not in available for row in selected):
                raise ValueError("部分SKU未完成重填或产物更新，请先处理填写任务中的错误")
            if any(row["status"] != "published" and row["revision"] != followup["revisions"].get(row["record_id"]) for row in selected):
                raise ValueError("选图期间参数图已被修改，保留当前决定，请重新确认后生成")
            if any(row["status"] != "published" and (row["journal"] or row.get("attachment_write") or row.get("text_journal")) for row in selected):
                raise ValueError("参数图已有未完成写回，不能覆盖")
            request = {**state["request"], "record_scope": "table", "record_ids": followup["record_ids"],
                       "all_records": False, "image_source_mode": "extract", "fill_source_task_id": followup["fill_source_task_id"]}
            source = batch.read_source(request)
            if source["base_token"] != state["base_token"] or source["table_id"] != state["table_id"]:
                raise ValueError("来源多维表或数据表已变化，请重新关联")
            raw = {row["record_id"]: row for row in source["records"]}
            if any(row["record_id"] not in raw for row in selected):
                raise ValueError("重填后目标记录已不存在，不能自动生成")
            parameters, _, invalid = batch.detail._parameter_columns([batch._name(field) for field in source["schemas"]
                if not batch._is_attachment(field) and not batch.is_output(batch._name(field)) and not batch._name(field).startswith(batch.IMAGE_PREFIX)],
                {request.get("sku_field", "商品编号"), request.get("name_field", ""), request.get("model_field", ""), "主图详情图片路径"})
            if invalid:
                raise ValueError(f"当前参数字段路径无效：{invalid[0]}")
            attachments = [batch._name(field) for field in source["schemas"] if batch._is_attachment(field) and not batch.is_output(batch._name(field))]
            fresh = batch._freeze_records([raw[row["record_id"]] for row in selected], source, request, parameters,
                                          attachments, batch.effective_category_map(db))
            for row in fresh:
                identity = {**row, "base_token": state["base_token"], "table_id": state["table_id"]}
                if not find_original(identity) or not find_original_markdown(identity):
                    raise ValueError("最新拼接图与Markdown不齐全，保留原生成结果")
            original = {row["record_id"]: row for row in selected}
            published = [row["record_id"] for row in selected if row["status"] == "published"]
            run_ids = []
            if published:
                child = batch.create_task(db, {**request, "record_ids": published,
                    "name": f"{state['name']}_选图重填后生成"}, source=source)
                child_state = batch._load(db, child.id)
                child_state["source_task_id"] = batch_id
                batch._save(db, child.id, child_state)
                run_ids.append(child.id)
            replacements = {}
            for row in fresh:
                previous = original[row["record_id"]]
                if row["record_id"] in published:
                    continue
                row.update(revision=previous["revision"] + 1, image_source_mode="extract")
                replacements[row["record_id"]] = row
            if replacements:
                state["records"] = [replacements.get(row["record_id"], row) for row in state["records"]]
                state.update(schemas=source["schemas"], columns=[target for _, target in parameters],
                             operation="prepare", operation_ids=list(replacements), error="")
                batch._save(db, batch_id, state)
                run_ids.append(batch_id)
            followup.update(status="generating", generated_task_ids=run_ids, error="", updated_at=datetime.now().isoformat())
        except (ValueError, OSError) as error:
            followup.update(status="error", error=str(error))
            run_ids = []
        config["parameter_chart_followup"] = followup
        snapshot.config_json = json.dumps(config, ensure_ascii=False)
        db.commit()
        return run_ids


def run_followup(child_id):
    from database import SessionLocal
    try:
        _run_followup(child_id)
    except Exception as error:
        # 参数已回读成功，后续生成失败不能把填写任务改为失败并重写。
        with SessionLocal() as db:
            snapshot = db.query(TaskConfigSnapshot).filter_by(task_id=child_id).first()
            if snapshot:
                config = json.loads(snapshot.config_json or "{}")
                if config.get("parameter_chart_followup"):
                    config["parameter_chart_followup"].update(status="error", error=str(error))
                    snapshot.config_json = json.dumps(config, ensure_ascii=False)
                    db.commit()


def _run_followup(child_id):
    from database import SessionLocal
    from . import batch_service as batch
    with SessionLocal() as db:
        ids = resume(db, child_id)
    for task_id in ids:
        batch.run_operation(task_id)
    with SessionLocal() as db:
        snapshot = db.query(TaskConfigSnapshot).filter_by(task_id=child_id).first()
        if not snapshot:
            return
        config = json.loads(snapshot.config_json or "{}")
        followup = config.get("parameter_chart_followup") or {}
        if followup.get("status") != "generating":
            return
        states = [batch._load(db, task_id) for task_id in followup.get("generated_task_ids", [])]
        if any(state.get("operation") for state in states):
            return
        errors = [f"{row['sku']}：{'；'.join(row['issues'])}" for state in states for row in state["records"]
                  if row["record_id"] in followup["record_ids"] and row["status"] == "prepare_failed"]
        followup.update(status="error" if errors else "completed", error="；".join(errors))
        config["parameter_chart_followup"] = followup
        snapshot.config_json = json.dumps(config, ensure_ascii=False)
        db.commit()
