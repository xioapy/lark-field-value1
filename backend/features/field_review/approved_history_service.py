"""只读汇总已完成字段映射审核的原始历史；缺失记录也是覆盖证据。"""

from __future__ import annotations

from collections import defaultdict
import hashlib
import json
from pathlib import Path
from typing import Any

from sqlalchemy.orm import Session

from config import settings
from schemas.task import DetailSkuCategory, DetailSkuParameter, MappingVersion, Task, TaskStep
from features.field_review.ai_evidence_service import _contains_link
from features.field_review.mapping_review_v5_service import _history_image_path
from features.review_data.field_task_artifacts import task_json_path
from features.shared.parameter_matcher import normalize_sku
from features.shared.parameter_path import normalize_parameter_path, parse_parameter_path, serialize_parameter_path


_SUFFIXES = ("mapping_review_v5", "task_mappings", "checkpoint", "sku_contexts")
_ADDITIONAL_SKU = "新增参数表"


def _hash(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True, default=str).encode()).hexdigest()


def _text(value: Any) -> str:
    return str(value if value is not None else "").strip()


def collect_approved_history(db: Session, *, include_auto: bool = False) -> dict[str, Any]:
    """不写目录或数据库，不从当前 SKU 分类猜测历史分类。

    include_auto 决定是否纳入未出现人工提交标记的自动继承任务。
    旧 review_rules 只能证明局部规则被审核，无法证明全任务通过，保留缺口。
    """
    result: dict[str, Any] = {key: [] for key in ("rows", "tasks", "categories", "differences", "gaps", "excluded")}
    root = settings.TASKS_DIR.resolve()
    known = {task.id: task for task in db.query(Task).order_by(Task.id).all()}
    submitted = {item.source_task_id for item in db.query(MappingVersion).filter_by(action="v5_mapping_review").all() if item.source_task_id}
    step_approved = {step.task_id for step in db.query(TaskStep).filter_by(step="review_mappings", status="completed").all()}
    excel_by_sku: dict[str, set[tuple[str, str]]] = defaultdict(set)
    for sku, major, minor in db.query(DetailSkuCategory.sku, DetailSkuCategory.major_category,
                                       DetailSkuCategory.minor_category).all():
        category = _text(major), _text(minor)
        if normalize_sku(sku) == _ADDITIONAL_SKU or not all(category):
            continue
        excel_by_sku[normalize_sku(sku)].add(category)
    catalog: dict[tuple[str, str, str], list[Any]] = defaultdict(list)
    task_sku_sources: dict[tuple[str, str], set[tuple[str, str]]] = defaultdict(set)
    for row in db.query(DetailSkuParameter).order_by(DetailSkuParameter.id).all():
        normalized = normalize_sku(row.sku)
        catalog[row.source_task_id, normalized, row.source_path.casefold()].append(row)
        if normalized and normalized != _ADDITIONAL_SKU and _text(row.source_table_name):
            task_sku_sources[row.source_task_id, _text(row.source_table_name)].add((normalized, "catalog"))
    catalog_tasks = {key[0] for key in catalog if key[0]}
    files: dict[str, dict[str, list[Path]]] = defaultdict(lambda: defaultdict(list))
    file_hashes: list[dict[str, str]] = []

    def gap(task_id: str, reason: str, *, artifact_file: str = "", sku: str = "", major: str = "", minor: str = "", message: str = "") -> str:
        record = dict(task_id=task_id, reason=reason, artifact_file=artifact_file, sku=sku, major=major, minor=minor, message=message)
        record["id"] = "history-gap:" + _hash(record)
        record.update(difference_id="", row_ids=[], current_major="", current_minor="",
                      current_category_basis="", sku_evidence=[], sku_evidence_status="missing_sku")
        result["gaps"].append(record)
        return record["id"]

    if _contains_link(settings.TASKS_DIR):
        gap("", "unsafe_task_root", message="任务根目录包含链接，未读取历史文件")
    else:
        # 只扫描旧平铺与标准 task/json 布局，避免 recovery/临时/其他任务拷贝。
        candidates = []
        for suffix in _SUFFIXES:
            candidates.extend(root.glob(f"*_{suffix}.json"))
            candidates.extend(root.glob(f"*/json/*_{suffix}.json"))
        for path in sorted(set(candidates), key=lambda item: str(item)):
            suffix = next(item for item in _SUFFIXES if path.name.endswith(f"_{item}.json"))
            task_id = path.name[:-len(f"_{suffix}.json")]
            if not task_id or task_id.startswith("."):
                continue
            if _contains_link(path) or not path.resolve().is_relative_to(root):
                gap(task_id, "unsafe_artifact", artifact_file=str(path))
                continue
            if path.parent != root and not path.parent.parent.name.endswith(f"_{task_id}"):
                gap(task_id, "artifact_task_mismatch", artifact_file=str(path))
                continue
            files[task_id][suffix].append(path)

    task_ids = sorted(set(known) | set(files) | submitted | step_approved | catalog_tasks)
    for task_id in task_ids:
        task = known.get(task_id)
        task_files = files.get(task_id, {})
        review_paths = task_files.get("mapping_review_v5", [])
        legacy_paths = task_files.get("task_mappings", [])
        task_record = dict(task_id=task_id, name=task.name if task else "", status=task.status if task else "deleted",
                           deleted_task=task is None, artifact_file="", artifact_files=[], approval_kind="unknown",
                           approval_state="unknown", approved_at="", sku_count=0, row_count=0, issues=[])
        start_gap, start_row = len(result["gaps"]), len(result["rows"])

        def read(path: Path) -> Any | None:
            try:
                if path.stat().st_size > 64 * 1024 * 1024:
                    raise ValueError("产物超过64MB读取限制，需人工检查")
                content = path.read_bytes()
                file_hashes.append({"file": str(path.relative_to(root)), "sha256": hashlib.sha256(content).hexdigest()})
                return json.loads(content.decode("utf-8-sig"))
            except (OSError, ValueError, UnicodeError) as error:
                gap(task_id, "unreadable_artifact", artifact_file=str(path), message=str(error))
                return None

        def register_sku_contexts(contexts: Any, source: str) -> None:
            if not isinstance(contexts, list):
                return
            for item in contexts:
                if not isinstance(item, dict):
                    continue
                normalized = normalize_sku(_text(item.get("sku")))
                minor = _text(item.get("table_name") or item.get("minor_category") or item.get("category"))
                if normalized and normalized != _ADDITIONAL_SKU and minor:
                    task_sku_sources[task_id, minor].add((normalized, source))

        # 旧审核文件只记录品类标签；原始 SKU 上下文和目录可作为分类来源，
        # 但不能作为整任务已批准的证明。
        if not review_paths:
            for context_path in task_files.get("sku_contexts", []):
                context_payload = read(context_path)
                if not isinstance(context_payload, dict):
                    continue
                register_sku_contexts(context_payload.get("all_contexts") or
                                      context_payload.get("extracted_contexts"), "sku_contexts")

        if not review_paths:
            legacy = [read(path) for path in legacy_paths]
            if legacy_paths:
                gap(task_id, "legacy_approval_unknown", artifact_file=str(legacy_paths[0]),
                    message="旧规则文件包含局部review_rules及LLM规则，缺少全任务字段审核批准标记")
                task_record["artifact_file"] = str(legacy_paths[0])
                task_record["artifact_files"] = [str(path) for path in legacy_paths]
                # 登记旧已审规则的品类标签；只做覆盖缺口，不能当成已批准参数。
                for payload in legacy:
                    if isinstance(payload, dict):
                        labels = payload.get("review_categories") or {}
                        if isinstance(labels, dict):
                            for label in sorted({_text(value) for value in labels.values()}):
                                gap(task_id, "legacy_category_pending", minor=label, artifact_file=task_record["artifact_file"])
            elif task_id in submitted | step_approved | catalog_tasks:
                gap(task_id, "missing_review_artifact", message="历史审批或目录来源存在，但字段审核原始产物缺失")
            elif task and task.status == "completed" and task.review_file:
                gap(task_id, "legacy_approval_unknown", artifact_file=str(task.review_file),
                    message="旧任务已有审核表，但缺少可证明字段映射审批完成的产物")
                task_record["artifact_file"] = str(task.review_file)
            else:
                task_record.update(approval_state="unapproved", approval_kind="none")
            if len(result["gaps"]) > start_gap:
                task_record["issues"] = sorted({item["reason"] for item in result["gaps"][start_gap:]})
                result["tasks"].append(task_record)
            result["excluded"].append({"task_id": task_id, "status": task_record["status"], "approval_kind": task_record["approval_kind"],
                                       "reason": "approval_unknown" if task_record["issues"] else "not_mapping_approved"})
            continue

        selected_path = task_json_path(task_id, "mapping_review_v5")
        if len(review_paths) > 1:
            gap(task_id, "duplicate_review_artifacts", artifact_file=str(selected_path), message="同一任务存在多份审核产物；保留所有来源并阻止完整覆盖认定")
        task_record["artifact_files"] = [str(path) for path in review_paths]
        task_record["artifact_file"] = str(selected_path if selected_path in review_paths else review_paths[0])
        kinds: set[str] = set()
        for path in review_paths:
            payload = read(path)
            if not isinstance(payload, dict):
                if payload is not None:
                    gap(task_id, "invalid_review_payload", artifact_file=str(path))
                continue
            if _text(payload.get("task_id") or task_id) != task_id:
                gap(task_id, "artifact_task_mismatch", artifact_file=str(path))
                continue
            if payload.get("status") != "completed":
                result["excluded"].append({"task_id": task_id, "status": payload.get("status"), "approval_kind": "none", "reason": "not_mapping_approved", "artifact_file": str(path)})
                if task_id in submitted:
                    gap(task_id, "approved_context_reopened", artifact_file=str(path),
                        message="任务存在历史人工提交版本，当前审核已重新打开；原批准上下文需核对")
                continue
            kind = ("manual" if payload.get("completed_at") or task_id in submitted
                    else "auto" if isinstance(payload.get("mapping_snapshot"), dict) and "committed_version" in payload
                    else "unknown")
            kinds.add(kind)
            task_record["approved_at"] = _text(payload.get("completed_at") or payload.get("updated_at") or payload.get("created_at"))
            if kind == "unknown" or (kind == "auto" and not include_auto):
                register_sku_contexts(payload.get("contexts"), "review_context")
                gap(task_id, "approval_scope_pending" if kind == "auto" else "approval_marker_unknown", artifact_file=str(path), message="需确认自动继承范围" if kind == "auto" else "完成状态缺少可信审批来源")
                result["excluded"].append({"task_id": task_id, "status": "completed", "approval_kind": kind, "reason": "approval_scope_pending" if kind == "auto" else "approval_unknown", "artifact_file": str(path)})
                continue
            task_record["approval_state"] = "mapping_approved"
            contexts = payload.get("contexts")
            if not isinstance(contexts, list) or not contexts:
                gap(task_id, "missing_original_contexts", artifact_file=str(path), message="已批准任务缺少原始参数上下文，不能用当前目录替代")
                continue
            snapshot = payload.get("mapping_snapshot") or {}
            corrections = snapshot.get("path_corrections") or {}
            discarded = {_text(item).casefold() for item in snapshot.get("discarded_source_paths") or []}
            member_mappings = {_text(item.get("source_key")).casefold(): item
                               for item in snapshot.get("members") or [] if isinstance(item, dict)}
            category_mappings: dict[tuple[str, str, str], dict[str, Any]] = {}
            for item in snapshot.get("category_rules") or []:
                if not isinstance(item, dict) or item.get("mode") == "inherit":
                    continue
                key = (_text(item.get("source_key")).casefold(), _text(item.get("major_category")),
                       "" if item.get("scope_level") == "major" else _text(item.get("minor_category")))
                category_mappings[key] = item
            for context_index, context in enumerate(contexts):
                if not isinstance(context, dict):
                    gap(task_id, "invalid_context", artifact_file=str(path), message=f"上下文#{context_index}")
                    continue
                sku = _text(context.get("sku"))
                major = _text(context.get("major_category"))
                minor = _text(context.get("minor_category") or context.get("table_name") or context.get("category"))
                current_major, current_minor = ("", "")
                normalized_sku = normalize_sku(sku)
                if normalized_sku and normalized_sku != _ADDITIONAL_SKU and minor:
                    task_sku_sources[task_id, minor].add((normalized_sku, "review_context"))
                if not sku:
                    gap(task_id, "missing_sku", artifact_file=str(path), major=major, minor=minor)
                if not major or not minor:
                    gap(task_id, "historical_category_unknown", artifact_file=str(path), sku=sku, major=major, minor=minor)
                parameters = context.get("parameters")
                if not isinstance(parameters, list) or not parameters:
                    gap(task_id, "missing_original_parameters", artifact_file=str(path), sku=sku, major=major, minor=minor)
                    continue
                for parameter_index, raw in enumerate(parameters):
                    try:
                        if not isinstance(raw, dict):
                            raise ValueError("原参数不是对象")
                        source = (serialize_parameter_path([raw.get("一级"), raw.get("二级"), raw.get("参数名称")])
                                  if any(key in raw for key in ("一级", "二级", "参数名称"))
                                  else normalize_parameter_path(raw.get("source_path") or raw.get("original_path")))
                        if len(parse_parameter_path(source)) != 3:
                            raise ValueError("原参数路径必须包含三级")
                        value = raw.get("参数值", raw.get("value", ""))
                    except (TypeError, ValueError) as error:
                        gap(task_id, "invalid_original_parameter", artifact_file=str(path), sku=sku, major=major, minor=minor, message=f"上下文#{context_index}参数#{parameter_index}: {error}")
                        continue
                    evidence_id = "history:" + _hash([task_id, str(path.relative_to(root)), context_index, parameter_index])
                    matching = catalog.get((task_id, normalize_sku(sku), source.casefold()), [])
                    matching = [item for item in matching if str(item.parameter_value or "") == str(value if value is not None else "")]
                    corrected = corrections.get(source.casefold(), source)
                    corrected_key = corrected.casefold()
                    historical_scope, historical_action, historical_target = "unmapped", "map", corrected
                    if source.casefold() in discarded:
                        historical_scope, historical_action, historical_target = "task_discard", "discard", ""
                    else:
                        member = member_mappings.get(corrected_key)
                        if member:
                            historical_scope = "persistent" if member.get("is_persistent") else "global"
                            historical_action = _text(member.get("action")) or "map"
                            historical_target = _text(member.get("target_path")) if historical_action == "map" else ""
                        for category_key in ((corrected_key, major, ""), (corrected_key, major, minor)):
                            rule = category_mappings.get(category_key)
                            if rule:
                                historical_scope = "major" if rule.get("scope_level") == "major" else "minor"
                                historical_action = "map" if rule.get("mode") == "disabled" else _text(rule.get("action")) or "map"
                                historical_target = (corrected if rule.get("mode") == "disabled" else _text(rule.get("target_path"))) if historical_action == "map" else ""
                    result["rows"].append({
                        "id": evidence_id, "evidence_id": evidence_id, "task_id": task_id, "source_task_id": task_id,
                        "sku": sku, "source_path": source, "corrected_path": corrected,
                        "value": str(value if value is not None else ""), "major": major, "minor": minor,
                        "current_major": current_major, "current_minor": current_minor,
                        "current_category_basis": "", "source_file": _history_image_path(context),
                        "artifact_file": str(path), "context_index": context_index, "parameter_index": parameter_index,
                        "image_file": _text(context.get("long_image_path") or context.get("image_path")),
                        "markdown_file": _text(context.get("markdown_file") or context.get("markdown_path")),
                        "source_type": _text(context.get("source_type")), "source_table_name": _text(context.get("table_name")),
                        "approved_at": task_record["approved_at"], "approval_kind": kind, "approval_state": "mapping_approved", "difference_id": "",
                        "mapping_action": historical_action, "historical_scope": historical_scope,
                        "historical_target_path": historical_target,
                        "catalog_evidence_ids": [item.id for item in matching],
                        "artifact_source_files": sorted({_text(item.source_file) for item in matching if item.source_file}),
                    })
        task_rows = result["rows"][start_row:]
        task_record.update(approval_kind=next(iter(kinds)) if len(kinds) == 1 else "mixed" if kinds else "none",
                           row_count=len(task_rows), sku_count=len({row["sku"] for row in task_rows if row["sku"]}),
                           issues=sorted({item["reason"] for item in result["gaps"][start_gap:]}))
        if task_record["approval_state"] == "mapping_approved" or task_record["issues"]:
            result["tasks"].append(task_record)

    # 来源中的小类只是关联 SKU 的线索，实际大类/小类始终取 Excel。
    # 同一历史小类在不同任务出现时，只有所有 Excel 命中一致才可推断。
    historical_sources: dict[str, set[tuple[str, str]]] = defaultdict(set)
    for row in result["rows"]:
        normalized = normalize_sku(row["sku"])
        if row["minor"] and normalized != _ADDITIONAL_SKU and excel_by_sku.get(normalized):
            historical_sources[row["minor"]].add((normalized, row["task_id"]))

    def source_artifact(task_id: str, source: str) -> str:
        suffix = "sku_contexts" if source == "sku_contexts" else "mapping_review_v5" if source == "review_context" else ""
        paths = files.get(task_id, {}).get(suffix, []) if suffix else []
        return str(paths[0]) if len(paths) == 1 else ""

    def category_evidence(task_id: str, sku: str, minor: str) -> tuple[tuple[str, str], str, list[dict[str, str]], str]:
        normalized = normalize_sku(sku)
        direct = excel_by_sku.get(normalized, set()) if normalized != _ADDITIONAL_SKU else set()
        source_skus = (task_sku_sources.get((task_id, minor), set()) if minor else
                       {source for (source_task_id, _), sources in task_sku_sources.items()
                        if source_task_id == task_id for source in sources})
        if not normalized and not source_skus:
            return ("", ""), "", [], "missing_sku"
        evidence = [{"sku": source_sku, "major": major, "minor": excel_minor,
                     "source": source, "artifact_file": source_artifact(task_id, source)}
                    for source_sku, source in sorted(source_skus)
                    for major, excel_minor in sorted(excel_by_sku.get(source_sku, set()) or {("", "")})]
        if direct:
            evidence = [{"sku": normalized, "major": major, "minor": excel_minor,
                         "source": "excel_sku", "artifact_file": ""}
                        for major, excel_minor in sorted(direct)] + evidence
            categories = direct
            basis = "excel_sku"
        else:
            task_categories = {(item["major"], item["minor"]) for item in evidence
                               if item["major"] and item["minor"]}
            history_categories = {category for source_sku, _ in historical_sources.get(minor, set())
                                  for category in excel_by_sku[source_sku]}
            # 真实 SKU 未命中时，只能借所属任务的同小类 SKU 推定；
            # 已审核的跨任务同名小类只用于“新增参数表”占位 SKU。
            categories = task_categories | (history_categories if normalized == _ADDITIONAL_SKU else set())
            basis = "task_sku" if task_categories else "historical_minor"
            if normalized == _ADDITIONAL_SKU and not task_categories and history_categories:
                evidence.extend({"sku": source_sku, "major": major, "minor": excel_minor,
                                 "source": "historical_minor", "artifact_file": source_artifact(source_task_id, "review_context")}
                                for source_sku, source_task_id in sorted(historical_sources[minor])
                                for major, excel_minor in sorted(excel_by_sku[source_sku]))
        if normalized and normalized != _ADDITIONAL_SKU and not source_skus and not direct:
            evidence.append({"sku": normalized, "major": "", "minor": "",
                             "source": "review_context", "artifact_file": source_artifact(task_id, "review_context")})
        evidence = list({(item["sku"], item["major"], item["minor"], item["source"]): item
                         for item in evidence}.values())
        if len(categories) == 1:
            return next(iter(categories)), basis, evidence, "matched"
        if len(categories) > 1:
            return ("", ""), "", evidence, "conflict"
        if not normalized or normalized == _ADDITIONAL_SKU and not source_skus:
            return ("", ""), "", evidence, "missing_sku"
        return ("", ""), "", evidence, "excel_missing"

    evidence_cache: dict[tuple[str, str, str], tuple[tuple[str, str], str, list[dict[str, str]], str]] = {}

    def cached_evidence(task_id: str, sku: str, minor: str) -> tuple[tuple[str, str], str, list[dict[str, str]], str]:
        key = task_id, sku, minor
        if key not in evidence_cache:
            evidence_cache[key] = category_evidence(*key)
        return evidence_cache[key]

    for row in result["rows"]:
        category, basis, _, status = cached_evidence(row["task_id"], row["sku"], row["minor"])
        row["current_major"], row["current_minor"] = category
        row["current_category_basis"] = basis
        row["current_category_status"] = status
    for item in result["gaps"]:
        category, basis, evidence, status = cached_evidence(item["task_id"], item["sku"], item["minor"])
        if normalize_sku(item["sku"]) == _ADDITIONAL_SKU and not any(
            source_task_id == item["task_id"] and (not item["minor"] or source_minor == item["minor"])
            for source_task_id, source_minor in task_sku_sources
        ):
            category, basis, evidence, status = ("", ""), "", [], "missing_sku"
        item["current_major"], item["current_minor"] = category
        item["current_category_basis"] = basis
        item["sku_evidence"] = evidence
        item["sku_evidence_status"] = status

    categories: dict[tuple[str, str], dict[str, Any]] = {}
    differences: dict[str, dict[str, Any]] = {}
    for row in result["rows"]:
        historical = row["major"], row["minor"]
        present = row["current_major"], row["current_minor"]
        category = categories.setdefault(historical, {"id": "history-category:" + _hash(historical), "major": historical[0], "minor": historical[1], "task_ids": set(), "skus": set(), "source_paths": set(), "row_count": 0})
        category["task_ids"].add(row["task_id"])
        if row["sku"]:
            category["skus"].add(row["sku"])
        category["row_count"] += 1
        category["source_paths"].add(row["source_path"])
        if historical != present or not all(historical) or not all(present):
            identifier = "history-category-difference:" + _hash([row["task_id"], row["sku"], historical, present])
            reason = "historical_unknown" if not all(historical) else "current_unknown" if not all(present) else "changed"
            difference = differences.setdefault(identifier, dict(id=identifier, task_id=row["task_id"], sku=row["sku"], historical_major=historical[0], historical_minor=historical[1], current_major=present[0], current_minor=present[1], current_category_basis=row["current_category_basis"], current_category_status=row["current_category_status"], reason=reason, row_ids=[]))
            difference["row_ids"].append(row["id"])
            row["difference_id"] = identifier
    # 即使没有可读参数，已知历史品类标签仍在清单上显示，不能靠行数消失。
    for item in result["gaps"]:
        scope = item["major"], item["minor"]
        if any(scope):
            category = categories.setdefault(scope, {"id": "history-category:" + _hash(scope), "major": scope[0], "minor": scope[1], "task_ids": set(), "skus": set(), "source_paths": set(), "row_count": 0})
            category["task_ids"].add(item["task_id"])
            if item["sku"]:
                category["skus"].add(item["sku"])
    for scope, category in sorted(categories.items()):
        category["task_ids"] = sorted(category["task_ids"])
        category["sku_count"] = len(category.pop("skus"))
        category["source_paths"] = sorted(category["source_paths"])
        category["source_path_count"] = len(category["source_paths"])
        category["issue_count"] = sum((gap["major"], gap["minor"]) == scope for gap in result["gaps"])
        result["categories"].append(category)
    result["differences"] = sorted(differences.values(), key=lambda item: item["id"])
    by_context: dict[tuple[str, str, str, str], list[dict[str, Any]]] = defaultdict(list)
    for row in result["rows"]:
        by_context[row["task_id"], row["sku"], row["major"], row["minor"]].append(row)
    for item in result["gaps"]:
        related = [row for row in by_context[item["task_id"], item["sku"], item["major"], item["minor"]]
                   if not item["artifact_file"] or row["artifact_file"] == item["artifact_file"]]
        item["row_ids"] = [row["id"] for row in related]
        linked = {row["difference_id"] for row in related if row["difference_id"]}
        if len(linked) == 1:
            item["difference_id"] = linked.pop()
    for key in ("rows", "gaps"):
        result[key].sort(key=lambda item: item["id"])
    result["counts"] = dict(approved_task_count=sum(item["approval_state"] == "mapping_approved" for item in result["tasks"]),
                            excluded_task_count=len({item["task_id"] for item in result["excluded"]}), category_count=len(result["categories"]),
                            sku_count=len({row["sku"] for row in result["rows"] if row["sku"]}), row_count=len(result["rows"]),
                            gap_count=len(result["gaps"]), difference_count=len(result["differences"]))
    result["summary"] = result["counts"]
    result["include_auto"] = include_auto
    result["revision"] = _hash({"coverage": result, "artifacts": sorted(file_hashes, key=lambda item: item["file"])})
    return result
