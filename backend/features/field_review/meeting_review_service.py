"""任务会议审核：固定清单、两次确认、可恢复 AI 操作和小类事务提交。"""
from __future__ import annotations

from collections import defaultdict
from copy import deepcopy
from datetime import datetime
from io import BytesIO
import hashlib
import json
import os
from pathlib import Path
import uuid

from PIL import Image, ImageDraw, ImageFont
from sqlalchemy import update
from sqlalchemy.orm import Session

from config import settings
from models.task import Parameter
from schemas.task import (Task, TaskConfigSnapshot, TaskMeetingReview, TaskStep,
    CategoryParameterTransformRule, SimilarityGroup, SimilarityGroupMember, MappingVersionChange)
from features.field_review import meeting_ai
from features.field_review.mapping_review_v5_service import (
    _review_locks, _image_provenance, _project_review_snapshot, _write,
    load_mapping_review, mapping_review_v5_path, mapping_category_scope)
from features.field_review.similarity_group_service import (
    apply_value_overrides, value_override_key, current_mapping_version, normalize_full_path, resolve_parameters, commit_changes, runtime_mapping_snapshot)
from features.shared.parameter_matcher import parameter_key
from features.shared.parameter_path import parse_parameter_path
from features.review_data.meeting_workbook import ACTIONS, read_meeting_workbook, write_meeting_workbook
from features.review_data.field_task_artifacts import field_task_directory, task_json_path


class MeetingConflict(ValueError):
    pass


def digest(value) -> str:
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
                                     separators=(",", ":")).encode("utf-8")).hexdigest()


def scope_key(major, minor) -> str:
    return json.dumps([major, minor], ensure_ascii=False)


def parameter_digest(parameters, scope) -> str:
    return digest([list(scope or []), [Parameter.model_validate(item).model_dump() for item in parameters]])


def _task(db, task_id, *, completed=False):
    task = db.get(Task, task_id)
    config = db.query(TaskConfigSnapshot).filter_by(task_id=task_id).first()
    if not task or not config or config.task_type != "sku_field_review":
        raise ValueError("会议审核仅支持 SKU 字段审核任务")
    if not completed and task.status != "awaiting_review":
        raise MeetingConflict("任务当前不是待审核状态")
    return task


def _baseline(db, task_id):
    review = load_mapping_review(task_id)
    version = current_mapping_version(db)
    from features.field_review.category_group_rules import group_baseline
    groups = group_baseline(db) if (review.get("draft") or {}).get("apply_group_rules") else ""
    if groups and review.get("group_baseline") != groups:
        raise MeetingConflict("小组规则或成员已变化，请先保存映射草稿重新计算")
    if review.get("status") != "pending" or review.get("phase") != "extract_premerge":
        raise MeetingConflict("会议审核仅支持字段映射待审核阶段")
    if review.get("base_version") != version:
        raise MeetingConflict("映射基线已过期，请先重新基线化")
    from features.product_detail.product_detail_service import load_category_order
    from features.field_review.global_field_order_service import global_field_order
    scopes = {mapping_category_scope(db, context) for context in review.get("contexts") or []}
    if None in scopes or not scopes:
        raise ValueError("存在无法确定大类、小类的 SKU，请先完善分类")
    transforms = db.query(CategoryParameterTransformRule).all()
    from features.detail_catalog.detail_path_index_service import effective_category_map
    from features.shared.parameter_matcher import normalize_sku
    current_categories = effective_category_map(db)
    return {"mapping_version": version, **({"group_baseline": groups} if groups else {}), "draft": digest(review.get("draft") or {}),
            "contexts": digest(review.get("contexts") or []),
            "sku_categories": digest({str(context.get("sku") or ""): current_categories.get(normalize_sku(context.get("sku"))) for context in review.get("contexts") or []}),
            "orders": {scope_key(*scope): load_category_order(db, *scope)["version"] for scope in scopes},
            "global_order": global_field_order(db)["version"],
            "transforms": digest([{ "id": row.id, "version": row.version, "config": row.config_json}
                                  for row in sorted(transforms, key=lambda row: row.id)
                                  if (row.major_category, row.minor_category) in scopes])}


def _row(db, task_id):
    return db.get(TaskMeetingReview, task_id)


def _state(db, task_id):
    row = _row(db, task_id)
    return json.loads(row.payload_json) if row else {"task_id": task_id, "revision": 0, "status": "empty"}


def _save(db, state, *, expected=None):
    task_id = state["task_id"]
    row = _row(db, task_id)
    previous = int(state.get("revision") or 0) if expected is None else expected
    state["revision"] = previous + 1
    state["updated_at"] = datetime.now().isoformat()
    if row is None:
        if previous:
            raise MeetingConflict("会议草稿已变化，请刷新")
        db.add(TaskMeetingReview(task_id=task_id, revision=state["revision"], payload_json=json.dumps(state, ensure_ascii=False)))
    else:
        changed = db.execute(update(TaskMeetingReview).where(TaskMeetingReview.task_id == task_id,
            TaskMeetingReview.revision == previous).values(revision=state["revision"],
            payload_json=json.dumps(state, ensure_ascii=False), updated_at=datetime.now()))
        if changed.rowcount != 1:
            db.rollback()
            raise MeetingConflict("会议草稿已变化，请刷新")
    db.commit()
    return state


def get_state(db, task_id):
    _task(db, task_id, completed=True)
    state = _state(db, task_id)
    operation = state.get("operation") or {}
    if operation.get("status") in {"queued", "running"} and operation.get("pid") != os.getpid():
        operation.update(status="failed", error="服务重启中断了操作，请重试；已保存结果可继续使用")
        state = _save(db, state)
    if state.get("baseline") and state.get("status") != "completed":
        try:
            state["stale"] = state["baseline"] != _baseline(db, task_id)
        except ValueError:
            state["stale"] = True
    if state.get("status") != "completed":
        try:
            catalog = _catalog(db, task_id)
            state["catalog"] = [{key: field[key] for key in ("id", "source", "major", "minor", "processed")}
                                for field in catalog]
            reviewed = state.get("reviewed_decisions") or {}
            state["remaining_count"] = sum(not field["processed"] and str(field["id"]) not in reviewed
                                           for field in catalog)
        except ValueError:
            state["catalog"] = []
    return state


def _guard(db, state, revision=None, *, busy=False):
    _task(db, state["task_id"])
    if revision is not None and state["revision"] != revision:
        raise MeetingConflict("会议草稿已变化，请刷新")
    if state.get("baseline") != _baseline(db, state["task_id"]):
        raise MeetingConflict("规则、来源或审核草稿已变化，请重新导出或预览")
    if not busy and (state.get("operation") or {}).get("status") in {"queued", "running"}:
        raise MeetingConflict("后台操作正在运行，请等待或取消")


def _catalog(db, task_id):
    review = load_mapping_review(task_id)
    snapshot = _project_review_snapshot(db, review, review.get("draft") or {})
    catalog = {}
    for index, context in enumerate(review["contexts"]):
        scope = mapping_category_scope(db, context)
        provenance = _image_provenance(context)
        # SKU 模式 original_path 通常是主图详情目录，参数图必须取实际提取长图。
        candidate = provenance.get("long_image_path") or context.get("source_file") or provenance.get("image_path")
        from features.field_review.ai_evidence_service import _task_artifact_dirs, _safe_artifact, IMAGE_SUFFIXES, MAX_IMAGE_BYTES
        task_dir, _ = _task_artifact_dirs(task_id)
        image = _safe_artifact(Path(candidate) if candidate else None, roots=(task_dir,),
                               suffixes=IMAGE_SUFFIXES, max_bytes=MAX_IMAGE_BYTES)
        parameters = apply_value_overrides(context.get("parameters") or [], snapshot.get("value_overrides") or {}, value_override_key(context))
        resolution = resolve_parameters(db, parameters, snapshot=snapshot, category_scope=scope, sku=value_override_key(context))
        target_by_source = dict(resolution.targets_by_source)
        for decision in resolution.decisions:
            if decision.get("action") == "map" and decision.get("target_path"):
                target_by_source[decision["source_path"].casefold()] = decision["target_path"]
        for collision in resolution.collisions:
            for member in collision["sources"]:
                target_by_source[member["source_path"].casefold()] = collision["target_path"]
        for parameter in parameters:
            source = normalize_full_path(parameter_key(parameter))
            key = (*scope, source.casefold())
            if key not in catalog:
                review_draft = review.get("draft") or {}
                effective_source = (review_draft.get("path_corrections") or {}).get(source) or source
                target = target_by_source.get(effective_source.casefold())
                assignments = review_draft.get("assignments") or {}
                assignment = assignments.get(source) or assignments.get(f"category:{scope[0]}\x1f{scope[1]}\x1f{source.casefold()}")
                prefill = [{"target": target or effective_source, "action": "映射", "note": ""}]
                if assignment and assignment.get("action") == "discard":
                    prefill = [{"target": "", "action": "忽略", "note": ""}]
                if any(decision.get("source_path", "").casefold() == source.casefold() and decision.get("action") == "delete" for decision in resolution.decisions):
                    prefill = [{"target": "", "action": "忽略", "note": "当前规则排除；本次决定仅作用于任务"}]
                legacy_split = (review.get("draft") or {}).get("value_splits", {}).get(source)
                if legacy_split:
                    from features.field_review.value_split_service import split_parameters
                    targets = set()
                    for other_context in review["contexts"]:
                        if mapping_category_scope(db, other_context) != scope:
                            continue
                        raw_source = [raw for raw in other_context.get("parameters") or [] if parameter_key(Parameter.model_validate(raw)).casefold() == source.casefold()]
                        targets.update(parameter_key(item) for item in split_parameters(raw_source, {source: legacy_split}))
                    prefill = [{"target": target_by_source.get(path.casefold(), path), "action": "拆分映射" if len(targets) >= 2 else "映射", "note": "已有任务拆分草稿"} for path in sorted(targets)]
                previous = db.query(CategoryParameterTransformRule).filter_by(
                    major_category=scope[0], minor_category=scope[1], source_key=source.casefold()).first()
                if previous and not (assignment and assignment.get("action") not in {None, "inherit"} and not assignment.get("rule_prefill")):
                    config = json.loads(previous.config_json)
                    prefill = [{"target": target, "action": config["action"], "note": ""} for target in config["targets"]]
                catalog[key] = {"id": len(catalog) + 1, "source": source, "major": scope[0], "minor": scope[1],
                                "occurrences": [], "prefill": prefill}
            catalog[key]["occurrences"].append({"context_index": index, "sku": str(context.get("sku") or ""),
                "value": parameter.参数值, "detail_path": provenance.get("original_path") or "",
                "image_path": str(image) if image else ""})
    for field in catalog.values():
        occurrences = field["occurrences"]
        field["sample"] = next((row for row in occurrences if row["value"] and row["image_path"]),
                               next((row for row in occurrences if row["value"]), occurrences[0]))
    same_targets = defaultdict(list)
    for field in catalog.values():
        if len(field["prefill"]) == 1 and field["prefill"][0]["action"] == "映射":
            same_targets[(field["major"], field["minor"], field["prefill"][0]["target"].casefold())].append(field)
    for fields in same_targets.values():
        if len(fields) > 1:
            for field in fields:
                field["prefill"][0]["action"] = "合并映射"
    fields = list(catalog.values())
    draft = review.get("draft") or {}
    ranks = {}
    for index, item in enumerate(review.get("new_paths") or []):
        scope = item.get("category_scope") or {}
        key = (scope.get("major"), scope.get("minor"), item["source_path"].casefold())
        ranks[key] = (index, item)
    for field in fields:
        key = (field["major"], field["minor"], field["source"].casefold())
        match = ranks.get(key) or ranks.get((None, None, key[2]))
        if match:
            item = match[1]
            assignment_key = item.get("assignment_key") or item["source_path"]
            field["processed"] = bool(draft.get("assignments", {}).get(assignment_key)
                                      or draft.get("path_corrections", {}).get(item["source_path"]))
            field["review_rank"] = match[0]
        else:
            field["processed"] = True
            field["review_rank"] = len(ranks) + field["id"]
    fields.sort(key=lambda field: (field["review_rank"], field["id"]))
    return fields


def _question_dir(task):
    return field_task_directory(task) / "Excel" / "questions"


def question_image_path(db, task_id, field_id, image_id):
    task = _task(db, task_id, completed=True)
    question = (_state(db, task_id).get("questions") or {}).get(str(field_id)) or {}
    if image_id not in question.get("images", []):
        raise ValueError("疑问图片不存在")
    path = _question_dir(task) / f"{image_id}.png"
    if not path.is_file():
        raise ValueError("疑问图片不存在")
    return path


def _render_question(text, image_paths, destination):
    font_path = Path(__file__).parents[1] / "product_detail" / "assets" / "SourceHanSansCN-Bold.otf"
    font = ImageFont.truetype(str(font_path), 22)
    probe = ImageDraw.Draw(Image.new("RGB", (1, 1)))
    lines = []
    for paragraph in text.split("\n"):
        line = ""
        for char in paragraph:
            if line and probe.textlength(line + char, font=font) > 720:
                lines.append(line)
                line = char
            else:
                line += char
        lines.append(line)
    pictures = []
    for path in image_paths:
        with Image.open(path) as source:
            picture = source.convert("RGB")
        if picture.width > 720:
            picture.thumbnail((720, 2000))
        pictures.append(picture)
    height = 24 + len(lines) * 32 + sum(image.height + 16 for image in pictures)
    if height > 8000:
        raise ValueError("疑问图文过长，请精简后保存")
    canvas = Image.new("RGB", (768, max(height, 64)), "white")
    draw = ImageDraw.Draw(canvas)
    y = 12
    for line in lines:
        draw.text((24, y), line, font=font, fill="#172033")
        y += 32
    for picture in pictures:
        y += 8
        canvas.paste(picture, (24, y))
        y += picture.height + 8
    canvas.save(destination, format="PNG")


def save_question(db, task_id, field_id, revision, text, keep_images, uploads):
    with _review_locks[task_id]:
        task = _task(db, task_id)
        state = _state(db, task_id)
        if state["revision"] != revision:
            raise MeetingConflict("会议草稿已变化，请刷新")
        if (state.get("operation") or {}).get("status") in {"queued", "running"}:
            raise MeetingConflict("后台操作正在运行，请稍后保存疑问")
        baseline = _baseline(db, task_id)
        if state.get("baseline") and state["baseline"] != baseline:
            raise MeetingConflict("规则、来源或审核草稿已变化，请重新导出")
        field = next((field for field in _catalog(db, task_id) if field["id"] == field_id), None)
        if field is None:
            raise ValueError("原字段不存在")
        text = text.strip()
        if (not isinstance(keep_images, list) or any(not isinstance(image_id, str) for image_id in keep_images)
                or len(text) > 4000 or len(uploads) + len(keep_images) > 6):
            raise ValueError("疑问最多 4000 字、6 张图片")
        previous = (state.get("questions") or {}).get(str(field_id)) or {}
        if len(set(keep_images)) != len(keep_images) or not set(keep_images) <= set(previous.get("images") or []):
            raise ValueError("疑问图片清单无效")
        directory = _question_dir(task)
        directory.mkdir(parents=True, exist_ok=True)
        created = []
        try:
            images = list(keep_images)
            for content in uploads:
                if not content or len(content) > 5 * 1024 * 1024:
                    raise ValueError("每张疑问图片必须小于 5 MB")
                try:
                    with Image.open(BytesIO(content)) as source:
                        if source.format not in {"PNG", "JPEG", "WEBP"} or source.width * source.height > 20_000_000:
                            raise ValueError("疑问图片仅支持 PNG、JPEG、WebP，且不能超过 2000 万像素")
                        picture = source.convert("RGB")
                except (OSError, Image.DecompressionBombError) as error:
                    raise ValueError("疑问图片无效") from error
                image_id = str(uuid.uuid4())
                path = directory / f"{image_id}.png"
                picture.save(path)
                created.append(path)
                images.append(image_id)
            rendered = str(uuid.uuid4()) if text or images else ""
            if rendered:
                path = directory / f"{rendered}.png"
                _render_question(text, [directory / f"{image_id}.png" for image_id in images], path)
                created.append(path)
            state["baseline"] = baseline
            state.setdefault("questions", {})[str(field_id)] = {"text": text, "images": images,
                "rendered": rendered, "identity": [field["major"], field["minor"], field["source"]]}
            return _save(db, state)
        except Exception:
            for path in created:
                path.unlink(missing_ok=True)
            raise


def start_operation(db, task_id, kind, revision=None, selected_ids=None):
    with _review_locks[task_id]:
        _task(db, task_id)
        state = _state(db, task_id)
        if kind == "export":
            if (state.get("operation") or {}).get("status") in {"queued", "running"}:
                raise MeetingConflict("已有后台操作正在运行")
            if revision is not None and state["revision"] != revision:
                raise MeetingConflict("会议草稿已变化，请刷新")
            baseline = _baseline(db, task_id)
            old_questions = []
            if state.get("baseline") and state["baseline"] != baseline:
                old_fields = {str(field["id"]): field for field in (state.get("export") or {}).get("fields") or []}
                for number, question in (state.get("questions") or {}).items():
                    identity = question.get("identity")
                    if not identity and number in old_fields:
                        field = old_fields[number]
                        identity = [field["major"], field["minor"], field["source"]]
                    if identity:
                        old_questions.append((identity, question))
                state["previous_draft"] = {key: state.get(key) for key in ("applied", "merge_settings", "values", "orders")}
                for key in ("preview", "applied", "merge_settings", "values", "orders", "results", "target_inventory", "reviewed_decisions", "last_applied_preview_id", "batches", "batch_artifacts", "questions"):
                    state.pop(key, None)
                state["status"] = "empty"
            state["baseline"] = baseline
            fields = _catalog(db, task_id)
            if old_questions:
                state["questions"] = {str(field["id"]): question for field in fields for identity, question in old_questions
                                      if identity == [field["major"], field["minor"], field["source"]]}
            ids = {field["id"] for field in fields}
            if selected_ids is None:
                selected_ids = [field["id"] for field in fields]
            if not selected_ids or any(type(number) is not int for number in selected_ids) or len(set(selected_ids)) != len(selected_ids) or not set(selected_ids) <= ids:
                raise ValueError("请选择当前任务中有效的原字段")
            if "reviewed_decisions" not in state:
                state["reviewed_decisions"] = {str(field["id"]): field["prefill"] for field in fields if field["processed"]}
            state["export"] = {"task_id": task_id, "export_id": str(uuid.uuid4()),
                               "baseline": state["baseline"], "fields": fields, "selected_ids": selected_ids, "orders": {}}
            for field in state["export"]["fields"]:
                question = (state.get("questions") or {}).get(str(field["id"]), {})
                field["question"] = ({"rendered_path": str(_question_dir(_task(db, task_id)) / f"{question['rendered']}.png")}
                                     if question.get("rendered") else {})
            state.setdefault("batches", {})[state["export"]["export_id"]] = selected_ids
        else:
            _guard(db, state, revision)
            if state.get("status") not in {"applied", "prepared"}:
                raise ValueError("请先应用会议决定到任务草稿")
            _validate_merges(state)
        state["operation"] = {"id": str(uuid.uuid4()), "kind": kind, "status": "queued", "pid": os.getpid(), "progress": 0}
        return _save(db, state)


def preview_import(db, task_id, content):
    with _review_locks[task_id]:
        state = _state(db, task_id)
        _guard(db, state)
        metadata, rows = read_meeting_workbook(content)
        export = state.get("export") or {}
        batch_id = metadata.get("export_id")
        batches = state.get("batches") or {export.get("export_id"): [field["id"] for field in export.get("fields") or []]}
        if metadata.get("task_id") != task_id or batch_id not in batches or metadata.get("baseline") != export.get("baseline"):
            raise MeetingConflict("会议表不是当前任务的有效导出批次")
        by_id = {field["id"]: field for field in export["fields"]}
        selected = set(batches[batch_id])
        if metadata.get("selected_ids") is not None and metadata["selected_ids"] != sorted(selected):
            raise ValueError("会议表所选字段清单已改变")
        decisions = defaultdict(list)
        canonical_targets = {}
        for row in rows:
            if type(row["id"]) is not int or row["id"] not in selected:
                raise ValueError(f"{row['location']} 原字段序号无效")
            field = by_id[row["id"]]
            if row["source"] != field["source"] or row["scope"] != [field["major"], field["minor"]]:
                raise ValueError(f"{row['location']} 原字段或小类与序号不匹配")
            if row["action"] not in ACTIONS:
                raise ValueError(f"{row['location']} 尚未选择有效处理方式")
            if row["action"] == "忽略":
                if row["target"]:
                    raise ValueError(f"{row['location']} 忽略时最新字段必须为空")
            else:
                row["target"] = normalize_full_path(row["target"])
                row["target"] = canonical_targets.setdefault((field["major"], field["minor"], row["target"].casefold()), row["target"])
            decisions[row["id"]].append({key: row[key] for key in ("target", "action", "note")})
        if set(decisions) != selected:
            raise ValueError("会议表遗漏原字段，请恢复行或明确选择忽略")
        _validate_decisions(export["fields"], decisions)
        preview = {"id": str(uuid.uuid4()), "decisions": {str(key): value for key, value in decisions.items()},
            "counts": {action: sum(items[0]["action"] == action for items in decisions.values()) for action in ACTIONS}}
        _check_locks(db, export["fields"], preview["decisions"])
        state["preview"] = preview
        return _save(db, state)


def _validate_decisions(fields, decisions, *, complete=False):
    by_id = {field["id"]: field for field in fields}
    targets = defaultdict(list)
    for number, items in decisions.items():
        number = int(number)
        actions = {item["action"] for item in items}
        if len(actions) != 1:
            raise ValueError(f"原字段 {number} 的处理方式不一致")
        action = items[0]["action"]
        if action == "拆分映射":
            if len(items) < 2 or len({item["target"].casefold() for item in items}) != len(items):
                raise ValueError(f"原字段 {number} 拆分须有至少两个不同目标")
        elif len(items) != 1:
            raise ValueError(f"原字段 {number} 仅拆分映射允许重复序号")
        field = by_id[number]
        for item in items:
            if item["action"] != "忽略":
                targets[(field["major"], field["minor"], item["target"].casefold())].append((number, item))
    merges = []
    for (major, minor, _), sources in targets.items():
        if len(sources) > 1:
            if any(item["action"] != "合并映射" for _, item in sources):
                raise ValueError(f"多个来源指向 {sources[0][1]['target']}，请明确选择合并映射")
            merges.append({"key": digest([major, minor, sources[0][1]["target"].casefold()]),
                "major": major, "minor": minor, "target": sources[0][1]["target"],
                "sources": [number for number, _ in sources]})
        elif sources[0][1]["action"] == "合并映射" and complete:
            raise ValueError(f"合并映射 {sources[0][1]['target']} 至少需要两个来源")
    return merges


def _check_locks(db, fields, decisions):
    locked = {member.source_key: member.group.target_path for member in db.query(SimilarityGroupMember).join(SimilarityGroup)
              .filter(SimilarityGroupMember.status == "active", SimilarityGroup.status == "active", SimilarityGroup.is_locked.is_(True)).all()}
    for field in fields:
        if field["source"].casefold() not in locked:
            continue
        items = decisions.get(str(field["id"]))
        if not items:
            continue
        if items[0]["action"] == "忽略":
            continue  # 本任务忽略不修改正式固定规则。
        if len(items) != 1 or items[0]["action"] != "映射" or items[0]["target"].casefold() != locked[field["source"].casefold()].casefold():
            raise ValueError(f"原字段 {field['source']} 属于人工固定规则，请先单独解除固定")


def apply_preview(db, task_id, preview_id, revision):
    with _review_locks[task_id]:
        state = _state(db, task_id)
        _guard(db, state, revision)
        if (state.get("preview") or {}).get("id") != preview_id:
            raise MeetingConflict("预览已更新，请重新核对")
        fields = state["export"]["fields"]
        reviewed = dict(state.get("reviewed_decisions") or {})
        reviewed.update(state["preview"]["decisions"])
        if len(reviewed) < len(fields):
            state.update(status="collecting", reviewed_decisions=reviewed, last_applied_preview_id=preview_id)
            state.pop("applied", None)
            return _save(db, state)
        merges = _validate_decisions(fields, reviewed, complete=True)
        _check_locks(db, fields, reviewed)
        state["reviewed_decisions"] = reviewed
        state["last_applied_preview_id"] = preview_id
        state["preview"] = {"id": preview_id, "decisions": reviewed, "merges": merges,
            "counts": {action: sum(items[0]["action"] == action for items in reviewed.values()) for action in ACTIONS}}
        previous_values = state.get("values", {})
        previous_settings = state.get("merge_settings", {})
        previous_inventory = _target_inventory(state) if state.get("applied") else {}
        previous_orders = state.get("orders", {})
        state.update(status="applied", applied=deepcopy(state["preview"]), merge_settings={}, values={}, orders={}, results={})
        state.pop("inherited", None)
        state.pop("preserve_merge_sources", None)
        for group in state["applied"]["merges"]:
            config = previous_settings.get(group["key"])
            if config and set(config["order"]) == set(group["sources"]):
                state["merge_settings"][group["key"]] = config
        previous_by_target = {(entry["id"], entry["target"]): entry for entry in previous_values.values()}
        for request in _requests(state):
            for target in request["targets"]:
                entry = previous_by_target.get((request["id"], target["path"]))
                if entry and entry["original_value"] == request["value"]:
                    key = value_key(request["id"], target["id"])
                    state["values"][key] = {**entry, "key": key, "target_id": target["id"]}
        for scope, fields in _target_inventory(state).items():
            if fields == previous_inventory.get(scope) and scope in previous_orders:
                state["orders"][scope] = previous_orders[scope]
        state.pop("operation", None)
        return _save(db, state)


def _validate_merges(state):
    for group in state["applied"]["merges"]:
        config = (state.get("merge_settings") or {}).get(group["key"], {})
        if config.get("mode") not in {"priority", "concat"}:
            raise ValueError(f"请设置 {group['target']} 的合并方式")
        order = config.get("order")
        if (not isinstance(order, list) or any(type(number) is not int for number in order)
                or len(order) != len(group["sources"]) or set(order) != set(group["sources"])):
            raise ValueError(f"{group['target']} 来源次序必须完整且不能重复")
        if config["mode"] == "concat" and any(not str(config.get("labels", {}).get(str(number), "")).strip() for number in order):
            raise ValueError("拼接来源标签不能为空")


def save_settings(db, task_id, revision, merge_settings, corrections=None, orders=None):
    with _review_locks[task_id]:
        state = _state(db, task_id)
        _guard(db, state, revision)
        if state.get("status") not in {"applied", "prepared"}:
            raise ValueError("请先应用会议决定")
        state["merge_settings"] = merge_settings
        _validate_merges(state)
        for correction in corrections or []:
            key = correction.get("key")
            if key not in (state.get("values") or {}) or not isinstance(correction.get("value"), str):
                raise ValueError("人工修正来源无效")
            state["values"][key].update(value=correction["value"], status="manual", evidence="人工核对原图", manual=True, confirmed_at=datetime.now().isoformat())
        if orders is not None:
            inventory = _target_inventory(state)
            if set(orders) != set(inventory):
                raise ValueError("最终排序小类不完整")
            for scope, fields in inventory.items():
                meeting_ai.validate_order(orders[scope], [item["id"] for item in fields], {item["id"]: item["path"] for item in fields})
            state["orders"] = orders
        state["status"] = "applied"  # 配置或修正后重建实际 SKU 结果，已完成拆值可复用。
        if state.get("orders") and not any(item["status"] == "needs_review" for item in state.get("values", {}).values()):
            try:
                state["results"] = build_results(state, load_mapping_review(task_id)["contexts"])
                state["status"] = "prepared"
            except ValueError:
                pass
        return _save(db, state)


def cancel_operation(db, task_id, revision):
    with _review_locks[task_id]:
        state = _state(db, task_id)
        if state["revision"] != revision:
            raise MeetingConflict("会议草稿已变化")
        state.setdefault("operation", {}).update(status="cancelled", error="操作已取消")
        return _save(db, state)


def _target_inventory(state):
    result = defaultdict(list)
    seen = defaultdict(set)
    for field in state["export"]["fields"]:
        scope = scope_key(field["major"], field["minor"])
        for decision in state["applied"]["decisions"][str(field["id"])]:
            target = decision["target"]
            if decision["action"] != "忽略" and target.casefold() not in seen[scope]:
                seen[scope].add(target.casefold())
                result[scope].append({"id": len(result[scope]) + 1, "path": target})
    return dict(result)


def _requests(state):
    inventory = _target_inventory(state)
    requests = []
    for field in state["export"]["fields"]:
        decisions = state["applied"]["decisions"][str(field["id"])]
        if decisions[0]["action"] != "拆分映射":
            continue
        by_path = {item["path"].casefold(): item for item in inventory[scope_key(field["major"], field["minor"]) ]}
        for occurrence in field["occurrences"]:
            identifier = f"{field['id']}:{occurrence['context_index']}"
            requests.append({"id": identifier, "source_id": field["id"], "source": field["source"],
                "context_index": occurrence["context_index"], "sku": occurrence["sku"], "value": occurrence["value"],
                "evidence_id": f"{field['id']}-{occurrence['context_index']}",
                "targets": [by_path[item["target"].casefold()] for item in decisions]})
    return requests


def value_key(identifier, target_id):
    return f"{identifier}:{target_id}"


def _batches(requests):
    batch, size = [], 0
    for request in requests:
        count = len(json.dumps(request, ensure_ascii=False).encode("utf-8"))
        if batch and (len(batch) >= 40 or size + count > 260000):
            yield batch
            batch, size = [], 0
        batch.append(request)
        size += count
    if batch:
        yield batch


def build_results(state, contexts):
    """只从服务端来源与已批准的 AI/人工取值计算，不读取 Excel 样例值。"""
    inventory = _target_inventory(state)
    target_ids = {scope: {item["path"].casefold(): item["id"] for item in fields} for scope, fields in inventory.items()}
    results = {str(index): {"sku": str(context.get("sku") or ""), "parameters": [], "trace": []}
               for index, context in enumerate(contexts)}
    contributions = defaultdict(dict)
    display = {}
    for field in state["export"]["fields"]:
        scope = scope_key(field["major"], field["minor"])
        decisions = state["applied"]["decisions"][str(field["id"])]
        for occurrence in field["occurrences"]:
            index = str(occurrence["context_index"])
            for decision in decisions:
                if decision["action"] == "忽略":
                    continue
                target = decision["target"]
                if decision["action"] == "拆分映射":
                    key = value_key(f"{field['id']}:{index}", target_ids[scope][target.casefold()])
                    entry = state.get("values", {}).get(key)
                    if entry is None or entry["status"] == "needs_review":
                        raise ValueError("存在未完成或待人工确认的拆值")
                    value, evidence = entry["value"], entry["evidence"]
                else:
                    value, evidence = occurrence["value"], occurrence["value"]
                group = (index, scope, target.casefold())
                contributions[group][field["id"]] = value
                display[group] = target
                results[index]["trace"].append({"source_id": field["id"], "source": field["source"],
                    "original_value": occurrence["value"], "target": target, "value": value, "evidence": evidence})
    merges = {(scope_key(group["major"], group["minor"]), group["target"].casefold()): group for group in state["applied"]["merges"]}
    for (index, scope, target_key), values in contributions.items():
        group = merges.get((scope, target_key))
        if group:
            config = state["merge_settings"][group["key"]]
            if config["mode"] == "priority":
                value = next((values[number] for number in config["order"] if str(values.get(number) or "").strip()), "")
            else:
                value = "；".join(f"{config['labels'][str(number)]}：{values[number]}" for number in config["order"]
                                 if str(values.get(number) or "").strip())
        elif len(values) == 1:
            value = next(iter(values.values()))
        else:
            raise ValueError("存在未设置处理方式的多来源目标")
        path = display[(index, scope, target_key)]
        primary, secondary, name = parse_parameter_path(path)
        results[index]["parameters"].append(Parameter(一级=primary, 二级=secondary, 参数名称=name, 参数值=value).model_dump())
    return results


def _checkpoint(db, task_id, operation_id, changes):
    with _review_locks[task_id]:
        db.rollback()
        db.expire_all()
        state = _state(db, task_id)
        if (state.get("operation") or {}).get("id") != operation_id or state["operation"]["status"] not in {"queued", "running"}:
            raise MeetingConflict("操作已取消或被新操作替代")
        _guard(db, state, busy=True)
        changes(state)
        state = _save(db, state)
        from api.sse import publish_event
        publish_event(task_id, {"event": "meeting_review_progress", "data": state["operation"]})
        return state


def run_operation(task_id, operation_id):
    from database import SessionLocal
    with SessionLocal() as db:
        try:
            state = _checkpoint(db, task_id, operation_id, lambda state: state["operation"].update(status="running"))
            if state["operation"]["kind"] == "export":
                grouped = defaultdict(list)
                selected = set(state["export"].get("selected_ids") or [field["id"] for field in state["export"]["fields"]])
                for field in state["export"]["fields"]:
                    if field["id"] in selected:
                        grouped[scope_key(field["major"], field["minor"])].append(field["id"])
                state = _checkpoint(db, task_id, operation_id,
                    lambda state: state["export"]["orders"].update(grouped))
                task = _task(db, task_id)
                destination = field_task_directory(task) / "Excel" / f"会议审核_{state['export']['export_id']}.xlsx"
                db.rollback()
                write_meeting_workbook(state["export"], destination)
                def done(state):
                    state["export"]["artifact"] = str(destination)
                    state.setdefault("batch_artifacts", {})[state["export"]["export_id"]] = str(destination)
                    state["operation"].update(status="completed", progress=100)
                _checkpoint(db, task_id, operation_id, done)
                return
            requests = _requests(state)
            processed = 0
            for batch in _batches(requests):
                pending = [item for item in batch if any(value_key(item["id"], target["id"]) not in state.get("values", {}) for target in item["targets"])]
                if pending:
                    db.rollback()
                    empty = [item for item in pending if not item["value"].strip()]
                    oversized = [item for item in pending if len(json.dumps(item, ensure_ascii=False).encode("utf-8")) > 260000]
                    regular = [item for item in pending if item not in empty and item not in oversized]
                    answers = meeting_ai.split_values(task_id, regular) if regular else []
                    answers.extend({"id": item["id"], "target_id": target["id"], "value": "", "evidence": "", "status": "not_present"}
                                   for item in empty for target in item["targets"])
                    answers.extend({"id": item["id"], "target_id": target["id"], "value": "", "evidence": "原值超过AI输入上限，请人工核对", "status": "needs_review"}
                                   for item in oversized for target in item["targets"])
                    request_map = {item["id"]: item for item in pending}
                    def save_values(state):
                        for answer in answers:
                            request = request_map[answer["id"]]
                            target = next(target for target in request["targets"] if target["id"] == answer["target_id"])
                            key = value_key(answer["id"], answer["target_id"])
                            if key in state.get("values", {}):
                                continue
                            state.setdefault("values", {})[key] = {**answer, "key": key, "sku": request["sku"],
                                "source": request["source"], "original_value": request["value"], "target": target["path"],
                                "evidence_id": request["evidence_id"]}
                        state["operation"]["progress"] = round(70 * (processed + len(batch)) / max(1, len(requests)))
                    state = _checkpoint(db, task_id, operation_id, save_values)
                processed += len(batch)
            if any(item["status"] == "needs_review" for item in state.get("values", {}).values()):
                _checkpoint(db, task_id, operation_id, lambda state: state["operation"].update(status="completed", progress=100,
                    message="拆值有待确认项，请核对后保存修正并继续"))
                return
            inventory = _target_inventory(state)
            for scope, fields in inventory.items():
                if scope not in state.get("orders", {}):
                    db.rollback()
                    order = meeting_ai.order_fields(task_id, fields, final=True)
                    review = load_mapping_review(task_id)
                    if (review.get("draft") or {}).get("apply_group_rules"):
                        from features.field_review.category_group_rules import inherited_group_order
                        from features.field_review.field_ordering_service import merge_field_order
                        by_id = {field["id"]: field["path"] for field in fields}
                        by_path = {field["path"]: field["id"] for field in fields}
                        inherited = inherited_group_order(db, *json.loads(scope), [by_id[number] for number in order])
                        if inherited["sources"] and not inherited["conflict"]:
                            order = [by_path[path] for path in merge_field_order([by_id[number] for number in order], inherited["paths"])]
                    state = _checkpoint(db, task_id, operation_id,
                        lambda state, scope=scope, order=order: state.setdefault("orders", {}).update({scope: order}))
            results = build_results(state, load_mapping_review(task_id)["contexts"])
            def prepared(state):
                state.update(status="prepared", results=results, target_inventory=inventory)
                state["operation"].update(status="completed", progress=100)
            _checkpoint(db, task_id, operation_id, prepared)
        except Exception as error:
            with _review_locks[task_id]:
                db.rollback()
                db.expire_all()
                state = _state(db, task_id)
                if (state.get("operation") or {}).get("id") == operation_id and state["operation"]["status"] not in {"cancelled", "completed"}:
                    task = db.get(Task, task_id)
                    state["operation"].update(status="cancelled" if task and task.status == "cancelled" else "failed", error=str(error)[:500])
                    _save(db, state)


def evidence_path(db, task_id, evidence_id):
    state = _state(db, task_id)
    for field in (state.get("export") or {}).get("fields", []):
        for occurrence in field["occurrences"]:
            if f"{field['id']}-{occurrence['context_index']}" == evidence_id:
                from features.field_review.ai_evidence_service import _task_artifact_dirs, _safe_artifact, IMAGE_SUFFIXES, MAX_IMAGE_BYTES
                task_dir, _ = _task_artifact_dirs(task_id)
                candidate = occurrence.get("image_path")
                image = _safe_artifact(Path(candidate) if candidate else None, roots=(task_dir,),
                    suffixes=IMAGE_SUFFIXES, max_bytes=MAX_IMAGE_BYTES)
                if image:
                    return image
    raise ValueError("当前任务的参数原图不存在")


def _order_payload(state, contexts):
    from features.field_review.field_ordering_service import build_order_review
    mapped = [{**context, "parameters": state["results"][str(index)]["parameters"]} for index, context in enumerate(contexts)]
    payload = build_order_review(state["task_id"], mapped)
    paths = []
    for scope, fields in _target_inventory(state).items():
        by_id = {item["id"]: item["path"] for item in fields}
        paths.extend(by_id[number] for number in state["orders"][scope])
    # 跨小类相同字段只占导入表一列；各小类自己的顺序独立保存。
    unique_paths = list(dict.fromkeys(paths))
    from features.field_review.field_ordering_service import merge_field_order
    # 多小类路径并集仍保持一级、二级连续，单小类完全使用 AI 结果。
    combined = merge_field_order(payload["suggested_paths"], unique_paths)
    payload.update(status="completed", ordering_strategy="meeting_ai_ids_v1", suggested_paths=combined, final_paths=combined,
                   meeting_review=True, completed_at=datetime.now().isoformat())
    return payload


def complete(db, task_id, revision):
    with _review_locks[task_id]:
        _task(db, task_id, completed=True)
        row = _row(db, task_id)
        if row and row.committed_json:
            recover_committed(db, task_id)
            return _state(db, task_id)
        state = _state(db, task_id)
        _guard(db, state, revision)
        if state.get("status") != "prepared" or state.get("preview", {}).get("id") != state["applied"]["id"]:
            raise ValueError("请应用最新预览、完成拆值及排序后再确认")
        _validate_merges(state)
        fields = state["export"]["fields"]
        decisions = state["applied"]["decisions"]
        _check_locks(db, fields, decisions)
        review = load_mapping_review(task_id)
        state["results"] = build_results(state, review["contexts"])
        inventory = _target_inventory(state)
        for scope, targets in inventory.items():
            meeting_ai.validate_order(state["orders"].get(scope), [item["id"] for item in targets], {item["id"]: item["path"] for item in targets})
        locked = {row.source_key for row in db.query(SimilarityGroupMember).join(SimilarityGroup).filter(SimilarityGroup.is_locked.is_(True)).all()}
        changes = {}
        for field in fields:
            items = decisions[str(field["id"])]
            if items[0]["action"] == "忽略":
                continue
            if field["id"] in state.get("preserve_merge_sources", []):
                continue  # 后续任务只出现部分来源，不据此缩减已批准的完整合并方法。
            if items[0]["action"] != "拆分映射" and field["source"].casefold() not in locked:
                change = {"operation": "set_category_rule", "major": field["major"], "minor": field["minor"],
                          "source_path": field["source"], "target_path": items[0]["target"], "action": "map", "mode": "override"}
                if items[0]["action"] == "合并映射":
                    group = next(group for group in state["applied"]["merges"] if field["id"] in group["sources"])
                    change["priority"] = state["merge_settings"][group["key"]]["order"].index(field["id"]) + 1
                changes[(field["major"], field["minor"], field["source"].casefold())] = change
        for scope, targets in inventory.items():
            major, minor = json.loads(scope)
            for target in targets:
                if target["path"].casefold() not in locked:
                    changes.setdefault((major, minor, target["path"].casefold()), {"operation": "set_category_rule",
                        "major": major, "minor": minor, "source_path": target["path"], "target_path": target["path"],
                        "action": "map", "mode": "override"})
        from features.product_detail.product_detail_service import save_category_order
        from features.field_review.global_field_order_service import global_field_order
        try:
            # SQLite 写锁建立后再次检查基线，防止校验和写入之间有并发正式提交。
            if db.get_bind().dialect.name == "sqlite":
                from sqlalchemy import text
                db.rollback()
                db.execute(text("BEGIN IMMEDIATE"))
                if state["baseline"] != _baseline(db, task_id):
                    raise MeetingConflict("提交前规则已更新，请重新预览")
                if db.get(TaskMeetingReview, task_id, populate_existing=True).revision != revision:
                    raise MeetingConflict("提交前会议草稿已变化，请刷新")
            result = commit_changes(db, expected_version=state["baseline"]["mapping_version"],
                changes=list(changes.values()), source_task_id=task_id, action="meeting_review", commit=False)
            by_id = {field["id"]: field for field in fields}
            for field in fields:
                items = decisions[str(field["id"])]
                if items[0]["action"] == "忽略" or field["source"].casefold() in locked or field["id"] in state.get("preserve_merge_sources", []):
                    continue
                config = {"action": items[0]["action"], "targets": [item["target"] for item in items]}
                if config["action"] == "合并映射":
                    group = next(group for group in state["applied"]["merges"] if field["id"] in group["sources"])
                    settings = state["merge_settings"][group["key"]]
                    config["merge"] = {"mode": settings["mode"],
                        "order": [by_id[number]["source"] for number in settings["order"]],
                        "labels": {by_id[number]["source"]: settings.get("labels", {}).get(str(number), "") for number in settings["order"]}}
                transform = db.query(CategoryParameterTransformRule).filter_by(major_category=field["major"],
                    minor_category=field["minor"], source_key=field["source"].casefold()).first()
                from features.field_review.similarity_group_service import _transform_json
                before = None if transform is None else _transform_json(transform)
                if transform is None:
                    transform = CategoryParameterTransformRule(major_category=field["major"], minor_category=field["minor"],
                        source_key=field["source"].casefold(), source_path=field["source"])
                    db.add(transform)
                transform.config_json, transform.version, transform.source_task_id = json.dumps(config, ensure_ascii=False), result["version"], task_id
                db.flush()
                db.add(MappingVersionChange(version=result["version"], entity_type="category_transform", entity_id=transform.id,
                    before_json=json.dumps(before, ensure_ascii=False) if before else None,
                    after_json=json.dumps(_transform_json(transform), ensure_ascii=False)))
            for scope, targets in inventory.items():
                by_number = {target["id"]: target["path"] for target in targets}
                save_category_order(db, *json.loads(scope), [by_number[number] for number in state["orders"][scope]],
                    expected_version=state["baseline"]["orders"][scope], expected_global_order_version=global_field_order(db)["version"], commit=False)
            snapshot = runtime_mapping_snapshot(db)
            snapshot["meeting_parameters"] = {parameter_digest(context.get("parameters") or [], mapping_category_scope(db, context)):
                state["results"][str(index)]["parameters"] for index, context in enumerate(review["contexts"])}
            snapshot["meeting_trace"] = state["results"]
            review.update(status="completed", mapping_snapshot=snapshot, committed_version=result["version"],
                          completed_at=datetime.now().isoformat(), meeting_review=True)
            order = _order_payload(state, review["contexts"])
            state.update(status="completed", committed_version=result["version"])
            receipt = {"review": review, "order": order, "source_hash": state["baseline"]["contexts"]}
            row = _row(db, task_id)
            row.committed_json = json.dumps(receipt, ensure_ascii=False)
            row.payload_json = json.dumps({**state, "revision": state["revision"] + 1}, ensure_ascii=False)
            row.revision = state["revision"] + 1
            for step in db.query(TaskStep).filter(TaskStep.task_id == task_id, TaskStep.step.in_(["review_mappings", "review_order"])):
                step.status, step.progress, step.message = "completed", 100, "会议审核已确认"
            task = db.get(Task, task_id)
            task.status, task.updated_at = "running", datetime.now()
            db.commit()
        except Exception:
            db.rollback()
            raise
        recover_committed(db, task_id)
        from features.detail_catalog.detail_path_index_service import schedule_path_index_rebuild
        schedule_path_index_rebuild()
        return _state(db, task_id)


def recover_committed(db, task_id):
    row = _row(db, task_id)
    if row and row.committed_json:
        receipt = json.loads(row.committed_json)
        from features.field_review.field_ordering_service import save_order_review
        _write(mapping_review_v5_path(task_id), receipt["review"])
        save_order_review(task_json_path(task_id, "field_order_review"), receipt["order"])


def invalidate_receipt(db, task_id):
    """显式退回原有审核入口后，旧会议回执不能再覆盖新的人工审核。"""
    row = _row(db, task_id)
    if row and row.committed_json:
        previous = json.loads(row.payload_json)
        row.committed_json = None
        row.revision += 1
        row.payload_json = json.dumps({"task_id": task_id, "revision": row.revision, "status": "empty",
                                      "previous_draft": previous.get("applied")}, ensure_ascii=False)
        db.commit()


def cached_parameters(parameters, snapshot, scope):
    cache = (snapshot or {}).get("meeting_parameters")
    if cache is None:
        return None
    key = parameter_digest(parameters, scope)
    if key not in cache:
        raise MeetingConflict("会议审核来源与已确认快照不一致，请重新审核")
    return [Parameter.model_validate(item) for item in cache[key]]


def seed_inherited_review(db, task_id):
    """后续 SKU 任务继承已批准的转换方法，实际取值仍在本任务中生成和确认。"""
    task = db.get(Task, task_id)
    config = db.query(TaskConfigSnapshot).filter_by(task_id=task_id).first()
    if not task or not config or config.task_type != "sku_field_review" or _row(db, task_id):
        return False
    review = load_mapping_review(task_id)
    if review.get("phase") != "extract_premerge":
        return False
    rules = db.query(CategoryParameterTransformRule).all()
    relevant = {}
    for context in review.get("contexts") or []:
        scope = mapping_category_scope(db, context)
        paths = {parameter_key(Parameter.model_validate(raw)).casefold() for raw in context.get("parameters") or []}
        for rule in rules:
            if scope == (rule.major_category, rule.minor_category) and rule.source_key in paths:
                relevant[rule.id] = rule
    if not relevant:
        return False
    review["status"] = "pending"
    review.pop("mapping_snapshot", None)
    _write(mapping_review_v5_path(task_id), review)
    fields = _catalog(db, task_id)
    decisions = {str(field["id"]): [dict(item, action=item["action"] or "映射") for item in field["prefill"]] for field in fields}
    groups = defaultdict(list)
    for field in fields:
        if decisions[str(field["id"])][0]["action"] == "合并映射":
            groups[(field["major"], field["minor"], decisions[str(field["id"])][0]["target"])].append(field["id"])
    merges, merge_settings, preserve_sources = [], {}, []
    by_id = {field["id"]: field for field in fields}
    for (major, minor, target), ids in groups.items():
        key = digest([major, minor, target.casefold()])
        merges.append({"key": key, "major": major, "minor": minor, "target": target, "sources": ids})
        rule = next(rule for rule in relevant.values() if rule.major_category == major and rule.minor_category == minor
                    and rule.source_key == by_id[ids[0]]["source"].casefold())
        approved = json.loads(rule.config_json)["merge"]
        if len(ids) < len(approved["order"]):
            preserve_sources.extend(ids)
        source_ids = {by_id[number]["source"].casefold(): number for number in ids}
        order = [source_ids[path.casefold()] for path in approved["order"] if path.casefold() in source_ids]
        if len(order) == len(ids):
            merge_settings[key] = {"mode": approved["mode"], "order": order,
                "labels": {str(number): approved["labels"].get(by_id[number]["source"], parse_parameter_path(by_id[number]["source"])[-1]) for number in ids}}
    preview = {"id": str(uuid.uuid4()), "decisions": decisions, "merges": merges,
               "counts": {action: sum(items[0]["action"] == action for items in decisions.values()) for action in ACTIONS}}
    baseline = _baseline(db, task_id)
    state = {"task_id": task_id, "revision": 0, "status": "applied", "inherited": True,
        "baseline": baseline, "export": {"task_id": task_id, "export_id": str(uuid.uuid4()), "baseline": baseline,
                                           "fields": fields, "orders": {}},
        "preview": preview, "applied": deepcopy(preview), "merge_settings": merge_settings,
        "values": {}, "orders": {}, "results": {}, "preserve_merge_sources": preserve_sources}
    _save(db, state)
    return True
