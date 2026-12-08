"""提取审核 V2：识图合并与新增参数合并两个独立阶段。"""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

from datetime import datetime
from sqlalchemy.orm import Session

from api.sse import publish_event
from config import settings
from models.task import ExtractionMethod, Parameter
from schemas.task import Task, TaskConfigSnapshot, TaskStep
from features.parameter_extraction.markdown_merge_service import (
    FieldMapping,
    MarkdownMergeService,
    SourceMarkdown,
    parse_markdown,
    parse_traceable_markdown,
    serialize_markdown,
)
from features.parameter_extraction.markdown_artifacts import build_markdown_artifact
from features.parameter_extraction.merge_model_client import MergeModelClient
from features.parameter_extraction.image_markdown_extractor import ImageMarkdownExtractor
from features.parameter_extraction.category_prompts import reusable_extraction
from features.parameter_extraction.ocr_extractor import OcrExtractionError
from features.parameter_extraction.parameter_extractor import ExtractionOutput, ParameterExtractor
from features.parameter_extraction.pipeline_artifacts import (
    build_review_artifact,
    build_stage_markdown_artifact,
)
from features.review_data.traceability import (
    SourceParameter,
    TraceableParameter,
    apply_traceability_mappings,
    build_traceability_workbook,
    merge_additional_traceable_parameters,
    serialize_public_markdown,
    source_parameters_from_markdown,
    validate_final_traceability,
)
from features.parameter_extraction.deterministic_merge_service import (
    DETERMINISTIC_MERGE_VERSION,
    DeterministicMergeService,
    UNASSIGNED_PRIMARY,
)
from features.workflow.task_executor import TaskCancelled, TaskExecutor
from features.workflow.task_preflight_service import normalize_category, normalize_sku
from features.shared.parameter_matcher import normalize_parameter_key, normalize_sku as normalize_field_sku, parameter_key
from features.shared.parameter_path import parse_parameter_path, serialize_parameter_path
from features.field_review.mapping_review_v5_service import (
    load_mapping_review,
    mapping_category_scope,
    prepare_mapping_review,
)
from features.field_review.similarity_group_service import (
    current_mapping_version,
    resolve_parameters,
)


class TaskExecutorV2(TaskExecutor):
    GLOBAL_MAPPING_PRE_MERGE_VERSION = 2
    DETERMINISTIC_MERGE_ALGORITHM_VERSION = DETERMINISTIC_MERGE_VERSION
    STEPS = [
        "image_process", "extract", "merge_extracted", "merge_additional",
        "generate_review", "sync",
    ]
    STEP_NAMES = {
        "image_process": "图片处理",
        "extract": "识图提取 Markdown",
        "merge_parameters": "统一参数合并",
        "merge_extracted": "识图参数合并",
        "merge_additional": "新增参数合并",
        "generate_review": "生成审核表",
        "sync": "同步到飞书",
    }

    def __init__(self, db: Session, task_id: str):
        super().__init__(db, task_id)
        self.config: dict = {}

    def _load_config(self) -> None:
        snapshot = self.db.query(TaskConfigSnapshot).filter(
            TaskConfigSnapshot.task_id == self.task_id
        ).first()
        self.config = json.loads(snapshot.config_json or "{}") if snapshot else {}

    def _isolate_checkpoint_for_global_mapping(self) -> None:
        """全局映射规则或预处理算法变化后，不复用旧的 LLM 合并中间结果。"""
        snapshot = self._v5_mapping_snapshot()
        signature = {
            "algorithm": self.GLOBAL_MAPPING_PRE_MERGE_VERSION,
            "global_version": (
                int(snapshot.get("version") or 0)
                if snapshot is not None else current_mapping_version(self.db)
            ),
        }
        if self._checkpoint.get("global_mapping_pre_merge") == signature:
            return
        for key in (
            "merge_batches", "stage_one_by_category", "stage_one_trace_by_category",
            "stage_two_by_category", "final_mappings_by_category",
            "traceability_ledger_by_category", "traceability_reports",
            "unified_merge_progress",
        ):
            self._checkpoint.pop(key, None)
        self._checkpoint["global_mapping_pre_merge"] = signature

    def _isolate_checkpoint_for_deterministic_merge(self) -> None:
        """旧模型合并检查点不能作为确定性合并的输入。"""
        if self._checkpoint.get("deterministic_merge_algorithm") == self.DETERMINISTIC_MERGE_ALGORITHM_VERSION:
            return
        for key in (
            "merge_batches", "stage_one_by_category", "stage_one_trace_by_category",
            "stage_two_by_category", "final_mappings_by_category",
            "traceability_ledger_by_category", "traceability_reports",
            "unified_merge_progress",
        ):
            self._checkpoint.pop(key, None)
        self._checkpoint["deterministic_merge_algorithm"] = self.DETERMINISTIC_MERGE_ALGORITHM_VERSION

    def _publish_partial_result(self, **updates: object) -> None:
        """让已完成阶段的产物在后续阶段运行时即可下载。"""
        result_file = settings.TASKS_DIR / f"{self.task_id}_result.json"
        current: dict = {}
        if result_file.is_file():
            try:
                current = json.loads(result_file.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                current = {}
        current.update(updates)
        result_file.write_text(
            json.dumps(current, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        self.task.result_file = str(result_file)
        self.task.updated_at = datetime.now()
        self.db.commit()

    def _read_additional_by_category(self, categories: list[str]) -> dict[str, list[dict]]:
        result = {category: [] for category in categories}
        if not self.task or not self.task.add_field_file:
            return result
        path = Path(self.task.add_field_file)
        if path.is_dir():
            for category in categories:
                matches = [
                    item for item in path.iterdir()
                    if item.is_file()
                    and item.suffix.lower() == ".xlsx"
                    and normalize_category(item.stem.split("-", 1)[0]) == category
                ]
                if len(matches) > 1:
                    raise ValueError(f"分类 {category} 存在多个新增参数表")
                if matches:
                    result[category] = [
                        {**row, "_source_file": matches[0].name}
                        for row in self._read_excel_rows(matches[0])
                    ]
            return result

        rows = [
            {**row, "_source_file": path.name}
            for row in self._read_excel_rows(path)
        ]
        if len(categories) == 1 and not any("分类" in row for row in rows):
            result[categories[0]] = rows
            return result
        for row_number, row in enumerate(rows, start=2):
            category = normalize_category(row.get("分类"))
            if not category:
                raise ValueError(f"新增参数表第 {row_number} 行分类为空")
            if category not in result:
                raise ValueError(f"新增参数表包含典型 SKU 表不存在的分类：{category}")
            result[category].append(row)
        return result

    def _additional_source(
        self,
        category: str,
        rows: list[dict],
        *,
        source_order: int,
    ) -> SourceMarkdown | None:
        """将新增参数表转换为可审核 Markdown；缺失一级由人工映射审核补全。"""
        if not rows:
            return None
        parameters: list[Parameter] = []
        for row_number, row in enumerate(rows, start=2):
            secondary = str(row.get("二级") or "").strip()
            name = str(row.get("参数名称") or "").strip()
            if not secondary or not name:
                raise ValueError(f"新增参数表第 {row_number} 行缺少二级或参数名称")
            primary = str(row.get("一级") or "").strip() or UNASSIGNED_PRIMARY
            parameters.append(Parameter(
                一级=primary,
                二级=secondary,
                参数名称=name,
                参数值=str(row.get("参数值") or ""),
            ))
        source = SourceMarkdown(
            category=category,
            sku="新增参数表",
            filename=str(rows[0].get("_source_file") or Path(self.task.add_field_file or "新增参数.xlsx").name),
            markdown=serialize_markdown(parameters),
            allow_empty_values=True,
        )
        return self._source_with_traceability(
            source, source_type="additional", source_order=source_order,
        )

    @staticmethod
    def _source_with_traceability(
        source: SourceMarkdown,
        *,
        source_type: str,
        source_order: int,
    ) -> SourceMarkdown:
        records = source_parameters_from_markdown(
            source_file=source.filename,
            sku=source.sku,
            source_type=source_type,
            source_order=source_order,
            markdown=source.markdown,
            allow_empty_values=source.allow_empty_values,
        )
        return replace(
            source,
            source_type=source_type,
            source_order=source_order,
            source_parameters=tuple(records),
        )

    def _v5_mapping_snapshot(self) -> dict | None:
        try:
            payload = load_mapping_review(self.task_id)
        except ValueError:
            return None
        if payload.get("status") != "completed":
            return None
        snapshot = payload.get("mapping_snapshot")
        return snapshot if isinstance(snapshot, dict) else None

    @staticmethod
    def _map_source_with_global_rules(
        source: SourceMarkdown,
        rules: dict[str, str],
    ) -> SourceMarkdown:
        """兼容历史单元测试/离线工具的纯完整路径转换；运行时不读取 V4 表。"""
        normalized_rules = {
            normalize_parameter_key(key).casefold(): normalize_parameter_key(value)
            for key, value in rules.items()
        }
        mapped_parameters: list[Parameter] = []
        mapped_records: list[SourceParameter] = []
        for parameter, record in zip(
            parse_markdown(
                source.markdown,
                source_label=source.filename,
                allow_empty_values=source.allow_empty_values,
            ),
            source.source_parameters,
            strict=True,
        ):
            target_path = normalized_rules.get(
                normalize_parameter_key(parameter_key(parameter)).casefold(),
                parameter_key(parameter),
            )
            primary, secondary, name = parse_parameter_path(target_path)
            mapped_parameters.append(parameter.model_copy(update={
                "一级": primary,
                "二级": secondary,
                "参数名称": name,
            }))
            mapped_records.append(replace(
                record,
                original_path=target_path,
                primary=primary,
                secondary=secondary,
                name=name,
            ))
        return replace(
            source,
            markdown=serialize_markdown(mapped_parameters),
            source_parameters=tuple(mapped_records),
        )

    def _ensure_v5_mapping_review(self, sources: list[SourceMarkdown]) -> bool:
        """合并前强制校验所有逐图原路径，必要时暂停任务。"""
        contexts: list[dict] = []
        needs_review = False
        snapshot = self._v5_mapping_snapshot()
        # 基准 SKU 也会应用已审核的路径规范化规则。因此，新增参数可选的
        # 一级必须取规范化后的基准一级，而不是图片提取出的原始一级。
        baseline_primary_by_category: dict[str, set[str]] = {}
        for source in sources:
            if source.source_type != "base_sku":
                continue
            primary_paths = baseline_primary_by_category.setdefault(source.category, set())
            for record in source.source_parameters:
                resolution = resolve_parameters(
                    self.db,
                    [record.as_parameter()],
                    context=f"{source.category} / {source.sku} / {source.filename}",
                    snapshot=snapshot,
                    category_scope=mapping_category_scope(self.db, {"category": source.category, "sku": source.sku}),
                    sku=source.sku,
                )
                if resolution.removals:
                    continue
                target_path = resolution.targets_by_source.get(
                    normalize_parameter_key(record.original_path).casefold(),
                    record.original_path,
                )
                primary_paths.add(parse_parameter_path(target_path)[0])
        for source in sources:
            parameters = parse_markdown(
                source.markdown,
                source_label=source.filename,
                allow_empty_values=source.allow_empty_values,
            )
            resolution = resolve_parameters(
                self.db,
                parameters,
                context=f"{source.category} / {source.sku} / {source.filename}",
                snapshot=snapshot,
                category_scope=mapping_category_scope(self.db, {"category": source.category, "sku": source.sku}),
                sku=source.sku,
            )
            if source.source_type == "base_sku":
                deleted = {str(item.get("source_path") or "").casefold() for item in resolution.removals}
                for parameter in parameters:
                    source_path = parameter_key(parameter)
                    if source_path.casefold() in deleted:
                        raise ValueError(
                            f"所选基准 SKU 命中删除规则：{source_path}；"
                            "基准字段不能删除，请先在字段映射工作台恢复该字段"
                        )
            needs_review = needs_review or bool(resolution.new_paths or resolution.collisions)
            contexts.append({
                "category": source.category,
                "sku": source.sku,
                "source_file": source.filename,
                "image_path": source.image_path,
                "original_path": source.original_image_path,
                "long_image_path": source.long_image_path,
                "processing_mode": source.image_processing_mode,
                "source_type": source.source_type,
                "allowed_primary": sorted(baseline_primary_by_category.get(source.category, set())),
                "parameters": parameters,
            })
        if not needs_review and snapshot is not None:
            return True
        review, _ = prepare_mapping_review(
            self.db,
            task_id=self.task_id,
            phase="extract_premerge",
            contexts=contexts,
        )
        if review.get("status") == "completed":
            return True
        self.task.status = "awaiting_review"
        self.task.updated_at = datetime.now()
        self._update_step("merge_parameters", "awaiting_review", 0, "等待人工完善全局相似组")
        self._publish_partial_result(
            mapping_review_required=True,
            mapping_review_phase="extract_premerge",
            mapping_review_pending=len(review.get("new_paths") or []),
            mapping_review_conflicts=len(review.get("collisions") or []),
        )
        self.db.commit()
        publish_event(self.task_id, {
            "event": "task_awaiting_review",
            "data": {"message": "发现新原路径或未排序碰撞，请在映射工作台完成审核"},
        })
        return False

    def _prepare_global_mapped_sources(
        self,
        sources: list[SourceMarkdown],
    ) -> tuple[list[SourceMarkdown], list[SourceParameter], dict[str, str], int]:
        """返回供 LLM 使用的标准化来源、原始账本与基准字段允许的标准路径。"""
        original_ledger: list[SourceParameter] = []
        mapped_sources: list[SourceMarkdown] = []
        expected_paths_by_id: dict[str, str] = {}
        removed_audit: list[dict] = []
        retained_audit: list[dict] = []
        snapshot = self._v5_mapping_snapshot()
        for source in sources:
            value_overrides = {path.casefold(): value for path, value in ((snapshot or {}).get("value_overrides") or {}).get(normalize_field_sku(source.sku), {}).items()}
            parameters = parse_markdown(
                source.markdown,
                source_label=source.filename,
                allow_empty_values=source.allow_empty_values,
            )
            resolution = resolve_parameters(
                self.db,
                parameters,
                context=f"{source.category} / {source.sku} / {source.filename}",
                snapshot=snapshot,
                category_scope=mapping_category_scope(self.db, {"category": source.category, "sku": source.sku}),
                sku=source.sku,
            )
            if resolution.new_paths or resolution.collisions:
                raise RuntimeError("V5 映射审核尚未完成")
            removed_keys = {str(item["source_path"]).casefold() for item in resolution.removals}
            retained_records = [
                record for record in source.source_parameters
                if record.original_path.casefold() not in removed_keys
            ]
            original_ledger.extend(retained_records)
            mapped_records: list[SourceParameter] = []
            for record in retained_records:
                target_path = resolution.targets_by_source.get(
                    normalize_parameter_key(record.original_path).casefold(),
                    record.original_path,
                )
                primary, secondary, name = parse_parameter_path(target_path)
                mapped_records.append(replace(
                    record, original_path=target_path, primary=primary, secondary=secondary, name=name,
                    value=value_overrides.get(record.original_path.casefold(), record.value),
                ))
                expected_paths_by_id[record.original_id] = target_path
            mapped_sources.append(replace(
                source,
                markdown=serialize_markdown(resolution.parameters),
                source_parameters=tuple(mapped_records),
            ))
            removed_audit.extend([{**item, "source_file": source.filename, "sku": source.sku} for item in resolution.removals])
            retained_audit.extend([
                {**item, "source_file": source.filename, "sku": source.sku}
                for item in resolution.decisions
                if item.get("retained")
            ])
        if removed_audit:
            self._checkpoint["v5_mapping_removals"] = removed_audit
        if retained_audit:
            self._checkpoint["v5_mapping_retained"] = retained_audit
        mapped_count = sum(
            original.original_path.casefold() != expected_paths_by_id[original.original_id].casefold()
            for original in original_ledger
        )
        return mapped_sources, original_ledger, expected_paths_by_id, mapped_count

    def _prepare_deterministic_records(
        self,
        sources: list[SourceMarkdown],
    ) -> tuple[list[SourceParameter], list[dict], int]:
        """逐条应用人工确认的 V5 规则，保留所有未删除来源证据。"""
        snapshot = self._v5_mapping_snapshot()
        if snapshot is None:
            raise RuntimeError("原始路径映射审核尚未完成")
        records: list[SourceParameter] = []
        removals: list[dict] = []
        mapped_count = 0
        for source in sources:
            value_overrides = {path.casefold(): value for path, value in (snapshot.get("value_overrides") or {}).get(normalize_field_sku(source.sku), {}).items()}
            for record in source.source_parameters:
                resolution = resolve_parameters(
                    self.db,
                    [record.as_parameter()],
                    context=f"{source.category} / {source.sku} / {source.filename}",
                    snapshot=snapshot,
                    category_scope=mapping_category_scope(self.db, {"category": source.category, "sku": source.sku}),
                    sku=source.sku,
                )
                if resolution.new_paths or resolution.collisions:
                    raise RuntimeError("存在未审核或未排序的原始字段路径")
                if resolution.removals:
                    if source.source_type == "base_sku":
                        raise ValueError(f"基准 SKU 字段不能删除：{record.original_path}")
                    removal = resolution.removals[0]
                    removals.append({
                        "original_id": record.original_id,
                        "source_file": record.source_file,
                        "sku": record.sku,
                        "source_type": record.source_type,
                        "original_path": record.original_path,
                        "value": record.value,
                        "target_path": removal.get("target_path", ""),
                        "reason": removal.get("reason", "命中人工删除规则"),
                    })
                    continue
                target_path = resolution.targets_by_source.get(
                    normalize_parameter_key(record.original_path).casefold(), record.original_path,
                )
                primary, secondary, name = parse_parameter_path(target_path)
                if target_path.casefold() != record.original_path.casefold():
                    mapped_count += 1
                records.append(replace(
                    record,
                    original_path=target_path,
                    primary=primary,
                    secondary=secondary,
                    name=name,
                    value=value_overrides.get(record.original_path.casefold(), record.value),
                ))
        return records, removals, mapped_count

    @staticmethod
    def _traceability_field_mappings(
        ledger: list[SourceParameter],
        final_parameters: list[TraceableParameter],
        expected_paths_by_id: dict[str, str],
    ) -> list[FieldMapping]:
        """用全局映射后路径判断是否新映射，候选保存原始路径到最终路径。"""
        by_id = {item.original_id: item for item in ledger}
        mappings: list[FieldMapping] = []
        for final in final_parameters:
            target = final.parameter
            target_path = serialize_parameter_path([
                target.一级, target.二级, target.参数名称,
            ]).casefold()
            for original_id in final.original_ids:
                source = by_id[original_id]
                effective_source_path = expected_paths_by_id.get(
                    original_id, source.original_path
                )
                if effective_source_path.casefold() == target_path:
                    continue
                mappings.append(FieldMapping(
                    来源文件=source.source_file,
                    **{"来源 SKU": source.sku},
                    来源一级=source.primary,
                    来源二级=source.secondary,
                    来源参数名称=source.name,
                    来源示例值=source.value,
                    标准一级=target.一级,
                    标准二级=target.二级,
                    标准参数名称=target.参数名称,
                    标准示例值=target.参数值,
                    映射理由="由 original_id 归并结果回溯",
                    置信度=1.0,
                    启用映射=True,
                    人工备注="",
                ))
        return mappings

    @staticmethod
    def _consolidate_mappings(*groups: list[FieldMapping]) -> list[FieldMapping]:
        # 当前映射唯一键与数据库一致：分类在外层隔离，组内仅按来源完整路径。
        # 来源文件/SKU 是证据列，不参与唯一性，否则人工停用其中一行会被重复行覆盖。
        consolidated: dict[tuple[str, str, str], FieldMapping] = {}
        for group in groups:
            for mapping in group:
                key = (
                    mapping.来源一级.casefold(), mapping.来源二级.casefold(),
                    mapping.来源参数名称.casefold(),
                )
                consolidated[key] = mapping
        return list(consolidated.values())

    @staticmethod
    def _with_additional_flags(
        parameters: list[TraceableParameter], ledger: list[SourceParameter]
    ) -> list[TraceableParameter]:
        by_id = {item.original_id: item for item in ledger}
        result: list[TraceableParameter] = []
        for item in parameters:
            is_new = bool(item.original_ids) and all(
                by_id[original_id].source_type == "additional"
                for original_id in item.original_ids
            )
            result.append(TraceableParameter(
                item.parameter.model_copy(update={"是否新增": is_new}), item.original_ids
            ))
        return result

    async def _run_v3_unified_merge(
        self,
        *,
        sources_by_category: dict[str, list[SourceMarkdown]],
        extraction_artifact: Path,
        image_results: list[dict],
    ) -> None:
        """V3：新增参数与所有参考 SKU 在同一次主合并中完成归并。"""
        self._raise_if_cancelled()
        self._update_step("merge_parameters", "running", 0, "开始统一合并识图与新增参数 Markdown")
        merge_settings = self._model_settings(self.config).merge
        merge_client = MergeModelClient(
            merge_settings.model,
            thinking_enabled=merge_settings.thinking_enabled,
            reasoning_effort=self.config.get("merge_reasoning_effort", "high"),
            temperature=merge_settings.temperature,
        )
        merge_service = MarkdownMergeService(
            merge_client,
            threshold_ratio=float(self.config.get("token_batch_threshold_ratio", settings.MERGE_CONTEXT_THRESHOLD_RATIO)),
            max_skus_per_batch=int(self.config.get("max_skus_per_batch", settings.MERGE_MAX_SKUS_PER_BATCH)),
        )
        schema_settings = self._model_settings(self.config).schema_classification
        schema_extractor = ParameterExtractor(
            model=schema_settings.model,
            enable_thinking=schema_settings.thinking_enabled,
            temperature=schema_settings.temperature,
        )
        additional_by_category = self._read_additional_by_category(list(sources_by_category))
        baselines = self.config.get("baseline_by_category") or {}
        output_dir = settings.EXPORTS_DIR / self.task_id
        final_by_category: dict[str, str] = {}
        final_parameters_by_category: dict[str, list[Parameter]] = {}
        final_mappings_by_category: dict[str, list[FieldMapping]] = {}
        final_trace_by_category: dict[str, list[TraceableParameter]] = {}
        ledger_by_category: dict[str, list[SourceParameter]] = {}
        traceability_reports: dict[str, dict] = {}
        total = max(len(sources_by_category), 1)

        merge_inputs_by_category: dict[str, list[SourceMarkdown]] = {}
        for index, (category, sources) in enumerate(sources_by_category.items(), start=1):
            selected_sku = normalize_sku(baselines.get(category))
            baseline_raw = next((item for item in sources if item.sku == selected_sku), None)
            if baseline_raw is None:
                raise ValueError(f"分类 {category} 未找到基准 SKU {selected_sku}")
            baseline_parameters = parse_markdown(
                baseline_raw.markdown, source_label=f"{category}-基准 SKU"
            )
            additional_rows = additional_by_category.get(category, [])
            self._update_step_progress(
                "merge_parameters", ((index - 1) / total) * 90 + 5,
                f"{category}：正在将 {len(additional_rows)} 条新增参数归入基准 SKU 一级分类",
            )
            classified = (
                await schema_extractor.classify_additional_parameters(additional_rows, baseline_parameters)
                if additional_rows else []
            )
            source_order = {id(item): order for order, item in enumerate(sources, start=1)}
            baseline = self._source_with_traceability(
                baseline_raw, source_type="base_sku", source_order=source_order[id(baseline_raw)]
            )
            additions = [
                self._source_with_traceability(
                    item, source_type="reference_sku", source_order=source_order[id(item)]
                )
                for item in sources if item is not baseline_raw
            ]
            if classified:
                additional_parameters = [
                    Parameter(
                        一级=normalize_category(row.get("一级")),
                        二级=str(row.get("二级") or ""),
                        参数名称=str(row.get("参数名称") or ""),
                        参数值=str(row.get("参数值") or ""),
                    ) for row in classified
                ]
                additional_source = SourceMarkdown(
                    category=category,
                    sku="新增参数表",
                    filename=str(additional_rows[0].get("_source_file") or Path(
                        self.task.add_field_file or "新增参数.xlsx"
                    ).name),
                    markdown=serialize_markdown(additional_parameters),
                    allow_empty_values=True,
                )
                additions.append(self._source_with_traceability(
                    additional_source, source_type="additional", source_order=len(sources) + 1
                ))
            merge_inputs_by_category[category] = [baseline, *additions]

        all_merge_inputs = [
            source
            for sources in merge_inputs_by_category.values()
            for source in sources
        ]
        if not self._ensure_v5_mapping_review(all_merge_inputs):
            return

        for index, (category, sources) in enumerate(sources_by_category.items(), start=1):
            merge_inputs = merge_inputs_by_category[category]
            mapped_sources, ledger, expected_paths_by_id, mapped_count = self._prepare_global_mapped_sources(
                merge_inputs
            )
            baseline, *additions = mapped_sources
            if mapped_count:
                self._update_step_progress(
                    "merge_parameters", ((index - 1) / total) * 90 + 8,
                    f"{category}：已按全局映射统一 {mapped_count} 条来源参数路径，开始主合并",
                )

            async def merge_progress(batch: int, batches: int, current_markdown: str) -> None:
                self._save_checkpoint(
                    stage="merge_parameters",
                    unified_merge_progress={category: {"completed": batch, "trace_markdown": current_markdown}},
                )
                self._update_step_progress(
                    "merge_parameters", ((index - 1) + batch / max(batches, 1)) / total * 90,
                    f"{category}：主合并第 {batch}/{batches} 批完成",
                )

            merged_trace_markdown, _audit = await merge_service.merge(
                baseline, additions, on_progress=merge_progress
            )
            trace = parse_traceable_markdown(
                merged_trace_markdown,
                source_label=f"{category}-统一合并溯源",
                allow_empty_values=any(source.allow_empty_values for source in additions),
            )
            trace = self._with_additional_flags(trace, ledger)
            traceability_reports[category] = validate_final_traceability(
                trace, ledger, expected_paths_by_id=expected_paths_by_id
            )
            final_trace_by_category[category] = trace
            ledger_by_category[category] = ledger
            final_by_category[category] = serialize_public_markdown(trace)
            final_parameters_by_category[category] = [item.parameter for item in trace]
            final_mappings_by_category[category] = self._consolidate_mappings(
                self._traceability_field_mappings(
                    ledger, trace, expected_paths_by_id
                )
            )
            self._update_step_progress(
                "merge_parameters", index / total * 90,
                f"{category}：统一主合并完成",
            )

        merged_artifact, merged_files = build_stage_markdown_artifact(
            self.task_id, self.task.name, "统一参数合并", final_by_category, output_dir,
            model=merge_client.model,
            prompt_version=self.config.get("merge_prompt_version", settings.MERGE_PROMPT_VERSION),
        )
        self._publish_partial_result(
            merged_markdown_artifact=str(merged_artifact),
            merged_markdown_artifact_type="zip" if merged_artifact.suffix.lower() == ".zip" else "md",
            merged_markdown_files=[path.name for path in merged_files],
        )
        self._update_step("merge_parameters", "completed", 100, f"统一参数合并完成，共 {len(merged_files)} 个分类")

        self._update_step("generate_review", "running", 0, "开始生成审核表")
        traceability_artifact = output_dir / "字段对比表.xlsx"
        build_traceability_workbook(final_trace_by_category, ledger_by_category, traceability_artifact)
        review_artifact, review_files = build_review_artifact(
            self.task_id, self.task.name, final_parameters_by_category,
            output_dir, pipeline_version=3,
            prompt_version=self.config.get("merge_prompt_version", settings.MERGE_PROMPT_VERSION),
        )
        self.task.review_file = str(review_artifact)
        merged_parameters = [item for rows in final_parameters_by_category.values() for item in rows]
        self._publish_partial_result(
            parameters=[item.model_dump() for item in merged_parameters],
            images=self._build_image_metadata(image_results),
            review_artifact_type="zip" if review_artifact.suffix.lower() == ".zip" else "xlsx",
            review_files=[path.name for path in review_files],
            markdown_artifact_available=extraction_artifact.is_file(),
            merged_markdown_artifact=str(merged_artifact),
            merged_markdown_artifact_type="zip" if merged_artifact.suffix.lower() == ".zip" else "md",
            merged_markdown_files=[path.name for path in merged_files],
            mapping_count=sum(len(items) for items in final_mappings_by_category.values()),
            traceability_artifact=str(traceability_artifact),
            traceability_artifact_available=traceability_artifact.is_file(),
            traceability_reports=traceability_reports,
            pipeline_version=3,
            merge_model=merge_client.model,
            merge_prompt_version=self.config.get("merge_prompt_version", settings.MERGE_PROMPT_VERSION),
        )
        self._update_step("generate_review", "completed", 100, f"已生成 {len(review_files)} 份审核表")
        self.task.status = "completed"
        self.task.completed_at = datetime.now()
        self.task.updated_at = datetime.now()
        self.db.commit()
        publish_event(self.task_id, {
            "event": "task_complete",
            "data": {"review_file": str(review_artifact), "total_params": len(merged_parameters)},
        })

    async def _run_deterministic_merge(
        self,
        *,
        sources_by_category: dict[str, list[SourceMarkdown]],
        extraction_artifact: Path,
        image_results: list[dict],
    ) -> None:
        """V3 新实现：人工路径审核后，不调用模型的统一参数合并。"""
        self._raise_if_cancelled()
        self._update_step("merge_parameters", "running", 0, "准备原始路径映射审核与确定性合并")
        baselines = self.config.get("baseline_by_category") or {}
        additional_by_category = self._read_additional_by_category(list(sources_by_category))
        inputs_by_category: dict[str, list[SourceMarkdown]] = {}
        total = max(len(sources_by_category), 1)

        for index, (category, sources) in enumerate(sources_by_category.items(), start=1):
            selected_sku = normalize_sku(baselines.get(category))
            baseline_raw = next((item for item in sources if item.sku == selected_sku), None)
            if baseline_raw is None:
                raise ValueError(f"分类 {category} 未找到基准 SKU {selected_sku}")
            source_order = {id(item): order for order, item in enumerate(sources, start=1)}
            baseline = self._source_with_traceability(
                baseline_raw, source_type="base_sku", source_order=source_order[id(baseline_raw)],
            )
            additions = [
                self._source_with_traceability(
                    item, source_type="reference_sku", source_order=source_order[id(item)],
                )
                for item in sources if item is not baseline_raw
            ]
            additional_source = self._additional_source(
                category,
                additional_by_category.get(category, []),
                source_order=len(sources) + 1,
            )
            if additional_source:
                additions.append(additional_source)
            inputs_by_category[category] = [baseline, *additions]
            self._update_step_progress(
                "merge_parameters", index / total * 20,
                f"{category}：已汇总原始字段，等待映射/删除审核",
            )

        all_inputs = [source for group in inputs_by_category.values() for source in group]
        if not self._ensure_v5_mapping_review(all_inputs):
            return

        final_by_category: dict[str, str] = {}
        final_parameters_by_category: dict[str, list[Parameter]] = {}
        final_trace_by_category: dict[str, list[TraceableParameter]] = {}
        ledger_by_category: dict[str, list[SourceParameter]] = {}
        removals_by_category: dict[str, list[dict]] = {}
        traceability_reports: dict[str, dict] = {}
        mapped_total = 0
        for index, (category, inputs) in enumerate(inputs_by_category.items(), start=1):
            records, removals, mapped_count = self._prepare_deterministic_records(inputs)
            mapped_total += mapped_count
            baseline_records = [item for item in records if item.source_type == "base_sku"]
            addition_records = [item for item in records if item.source_type != "base_sku"]
            result = DeterministicMergeService.merge(baseline_records, addition_records)
            trace = result.parameters
            ledger_by_category[category] = records + [
                next(
                    record
                    for source in inputs
                    for record in source.source_parameters
                    if record.original_id == removal["original_id"]
                )
                for removal in removals
            ]
            removals_by_category[category] = removals
            traceability_reports[category] = validate_final_traceability(
                trace,
                ledger_by_category[category],
                expected_paths_by_id={item.original_id: item.original_path for item in records},
                deleted_ids={item["original_id"] for item in removals},
            )
            final_trace_by_category[category] = trace
            final_parameters_by_category[category] = [item.parameter for item in trace]
            final_by_category[category] = serialize_public_markdown(trace)
            self._update_step_progress(
                "merge_parameters", 20 + index / total * 70,
                f"{category}：已完成确定性合并（映射 {mapped_count} 条，删除 {len(removals)} 条）",
            )

        output_dir = settings.EXPORTS_DIR / self.task_id
        merged_artifact, merged_files = build_stage_markdown_artifact(
            self.task_id, self.task.name, "统一参数合并", final_by_category, output_dir,
            model=f"deterministic-v{DETERMINISTIC_MERGE_VERSION}",
            prompt_version=f"deterministic-v{DETERMINISTIC_MERGE_VERSION}",
        )
        self._publish_partial_result(
            merged_markdown_artifact=str(merged_artifact),
            merged_markdown_artifact_type="zip" if merged_artifact.suffix.lower() == ".zip" else "md",
            merged_markdown_files=[path.name for path in merged_files],
        )
        self._update_step("merge_parameters", "completed", 100, "原始路径审核后已完成确定性合并")

        self._update_step("generate_review", "running", 0, "开始生成审核表与删除审计")
        traceability_artifact = output_dir / "字段对比表.xlsx"
        build_traceability_workbook(
            final_trace_by_category, ledger_by_category, traceability_artifact,
            removals_by_category=removals_by_category,
        )
        review_artifact, review_files = build_review_artifact(
            self.task_id, self.task.name, final_parameters_by_category,
            output_dir, pipeline_version=3,
            prompt_version=f"deterministic-v{DETERMINISTIC_MERGE_VERSION}",
        )
        self.task.review_file = str(review_artifact)
        merged_parameters = [item for rows in final_parameters_by_category.values() for item in rows]
        self._publish_partial_result(
            parameters=[item.model_dump() for item in merged_parameters],
            images=self._build_image_metadata(image_results),
            review_artifact_type="zip" if review_artifact.suffix.lower() == ".zip" else "xlsx",
            review_files=[path.name for path in review_files],
            markdown_artifact_available=extraction_artifact.is_file(),
            merged_markdown_artifact=str(merged_artifact),
            merged_markdown_artifact_type="zip" if merged_artifact.suffix.lower() == ".zip" else "md",
            merged_markdown_files=[path.name for path in merged_files],
            mapping_count=mapped_total,
            traceability_artifact=str(traceability_artifact),
            traceability_artifact_available=traceability_artifact.is_file(),
            traceability_reports=traceability_reports,
            pipeline_version=3,
            merge_engine=f"deterministic-v{DETERMINISTIC_MERGE_VERSION}",
            merge_prompt_version=f"deterministic-v{DETERMINISTIC_MERGE_VERSION}",
        )
        self._update_step("generate_review", "completed", 100, f"已生成 {len(review_files)} 份审核表")
        self.task.status = "completed"
        self.task.completed_at = datetime.now()
        self.task.updated_at = datetime.now()
        self.db.commit()
        publish_event(self.task_id, {
            "event": "task_complete",
            "data": {"review_file": str(review_artifact), "total_params": len(merged_parameters)},
        })

    async def run(self) -> None:
        try:
            self.task = self.db.query(Task).filter(Task.id == self.task_id).first()
            if not self.task:
                return
            self._load_config()
            self._load_checkpoint()
            extraction_method = self._extraction_method()
            image_extraction_engine = self._image_extraction_engine()
            ocr_failure_policy = self._ocr_failure_policy()
            self._isolate_checkpoint_for_extraction_settings(
                extraction_method,
                image_extraction_engine,
                ocr_failure_policy,
            )
            self._isolate_checkpoint_for_global_mapping()
            self._isolate_checkpoint_for_deterministic_merge()
            self._raise_if_cancelled()

            # 1. 图片处理
            self._update_step("image_process", "running", 0, "开始处理参数图片")
            sku_data = self._read_sku_file()
            for row_number, row in enumerate(sku_data, start=2):
                category = normalize_category(row.get("分类") or row.get("一级"))
                if not category:
                    raise ValueError(f"典型 SKU 表第 {row_number} 行分类为空")
                row["分类"] = category
                row["sku"] = normalize_sku(row.get("sku") or row.get("商品编号"))
            sku_data = self._resolve_lark_image_paths(sku_data)
            processor = self._create_image_processor(self._locator_ocr_concurrency())
            cached_images = self._checkpoint.get("long_image_results")
            if isinstance(cached_images, list) and cached_images:
                image_results = cached_images
                self._update_step_progress("image_process", 95, "已复用参数图处理检查点")
            else:
                image_results = processor.process_sku_list(
                    sku_data,
                    progress_callback=lambda fraction, message: self._update_step_progress(
                        "image_process", 10 + fraction * 85, message
                    ),
                    activity_callback=lambda activity: self._emit_activity({
                        "step": "image_process",
                        **activity,
                    }),
                )
                self._save_checkpoint(stage="extract", long_image_results=image_results)
            valid_results = [item for item in image_results if item.get("long_image_path")]
            if len(valid_results) != len(sku_data):
                errors = [str(item.get("error")) for item in image_results if item.get("error")]
                raise ValueError("参数图片处理不完整：" + "；".join(errors[:3]))
            self._update_step("image_process", "completed", 100, f"处理完成，共 {len(valid_results)} 张参数图")

            # 2. 识图提取
            self._raise_if_cancelled()
            self._update_step("extract", "running", 0, "开始识图并生成逐图 Markdown")
            image_settings = self._model_settings(self.config).image_extraction
            extractor = (
                ParameterExtractor(
                    model=image_settings.model,
                    enable_thinking=image_settings.thinking_enabled,
                    temperature=image_settings.temperature,
                    extraction_method=extraction_method,
                )
                if extraction_method == ExtractionMethod.DIRECT_JSON
                else ImageMarkdownExtractor(
                    task_id=self.task_id,
                    model=image_settings.model,
                    thinking_enabled=image_settings.thinking_enabled,
                    temperature=image_settings.temperature,
                    engine=image_extraction_engine,
                    failure_policy=ocr_failure_policy,
                )
            )
            targets = [
                (str(item["long_image_path"]), normalize_category(item.get("category")))
                for item in valid_results
            ]
            category_scopes = [
                mapping_category_scope(self.db, item) for item in valid_results
            ]
            prompt_signatures = [
                extractor.prompt_signature(category, scope)
                for (_, category), scope in zip(targets, category_scopes, strict=True)
            ]
            extraction_checkpoint = self._checkpoint.get("extractions")
            extraction_checkpoint = extraction_checkpoint if isinstance(extraction_checkpoint, dict) else {}
            if any(
                isinstance(extraction_checkpoint.get(str(index)), dict)
                and extraction_checkpoint[str(index)].get("status") == "completed"
                and not reusable_extraction(extraction_checkpoint[str(index)], prompt_signatures[index])
                for index in range(len(targets))
            ):
                self._invalidate_extraction_dependents()
            pending = [
                index for index in range(len(targets))
                if not reusable_extraction(extraction_checkpoint.get(str(index)), prompt_signatures[index])
            ]
            if pending:
                async def progress(index: int, total: int, event: str, detail: str) -> None:
                    target_index = pending[index]
                    completed = sum(
                        1 for entry in extraction_checkpoint.values()
                        if isinstance(entry, dict) and entry.get("status") == "completed"
                    )
                    self._update_step_progress(
                        "extract", 5 + 90 * completed / max(len(targets), 1),
                        f"图片 {target_index + 1}/{len(targets)}：{detail}",
                    )
                    if event.startswith("llm_request_") or event.startswith("ocr_"):
                        kind = "llm" if event.startswith("llm_request_") else "ocr"
                        phase = event.removeprefix("llm_request_").removeprefix("ocr_")
                        self._emit_activity({
                            "kind": kind,
                            "scope": "parameter_extraction",
                            "phase": phase,
                            "step": "extract",
                            "image_name": Path(targets[target_index][0]).name,
                            "current": target_index + 1,
                            "total": len(targets),
                            "message": detail,
                        })

                outputs = await extractor.extract_many(
                    [targets[index] for index in pending],
                    category_scopes=[category_scopes[index] for index in pending],
                    max_concurrency=self._image_concurrency(),
                    return_exceptions=True,
                    on_progress=progress,
                    include_raw=True,
                )
                for index, output in zip(pending, outputs, strict=True):
                    if isinstance(output, BaseException):
                        failure_entry: dict[str, object] = {
                            "status": "failed",
                            "error": str(output),
                            "requested_engine": image_extraction_engine.value,
                        }
                        if isinstance(output, OcrExtractionError):
                            failure_path = output.diagnostic_dir / "失败诊断.json"
                            failure_entry.update({
                                "actual_engine": "ocr",
                                "diagnostics": {
                                    "stage": output.stage,
                                    "diagnostic_dir": str(output.diagnostic_dir),
                                },
                                "diagnostic_files": (
                                    {"ocr_failure": str(failure_path)}
                                    if failure_path.is_file() else {}
                                ),
                            })
                        extraction_checkpoint[str(index)] = failure_entry
                    else:
                        if isinstance(output, ExtractionOutput):
                            parameters = output.parameters
                            markdown = output.markdown
                            extraction_metadata = {
                                "requested_engine": output.requested_engine,
                                "actual_engine": output.actual_engine,
                                "fallback_reason": output.fallback_reason,
                                "diagnostics": output.diagnostics,
                                "diagnostic_files": output.diagnostic_files,
                            }
                        else:
                            parameters = output
                            markdown = serialize_markdown(parameters)
                            extraction_metadata = {
                                "requested_engine": "ai",
                                "actual_engine": "ai",
                            }
                        extraction_checkpoint[str(index)] = {
                            "status": "completed",
                            "parameters": [item.model_dump() for item in parameters],
                            "markdown": markdown if isinstance(markdown, str) else serialize_markdown(parameters),
                            "prompt_signature": prompt_signatures[index],
                            **extraction_metadata,
                        }
                    self._save_checkpoint(
                        stage="extract",
                        extraction_method=extraction_method.value,
                        extraction_signature=self._extraction_signature(
                            extraction_method,
                            image_extraction_engine,
                            ocr_failure_policy,
                        ),
                        extractions=extraction_checkpoint,
                    )
            failures = [
                f"图片 {int(index) + 1}: {entry.get('error')}"
                for index, entry in extraction_checkpoint.items()
                if isinstance(entry, dict) and entry.get("status") == "failed"
            ]
            if failures:
                raise ValueError("；".join(failures[:3]))

            extraction_artifact = build_markdown_artifact(self.task_id, targets, extraction_checkpoint)
            sources_by_category: dict[str, list[SourceMarkdown]] = {}
            for index, ((image_path, category), image_result) in enumerate(zip(targets, valid_results, strict=True)):
                entry = extraction_checkpoint[str(index)]
                normalized_markdown = serialize_markdown(
                    parse_markdown(entry["markdown"], source_label=Path(image_path).name)
                )
                source = SourceMarkdown(
                    category=category,
                    sku=normalize_sku(image_result.get("sku")),
                    filename=f"{index + 1:04d}_{Path(image_path).stem}.md",
                    markdown=normalized_markdown,
                    image_path=str(
                        image_result.get("original_path")
                        if image_result.get("processing_mode") == "sku"
                        else image_result.get("long_image_path") or image_result.get("original_path") or image_path
                    ),
                    original_image_path=str(image_result.get("original_path") or ""),
                    long_image_path=str(image_result.get("long_image_path") or ""),
                    image_processing_mode=str(image_result.get("processing_mode") or ""),
                )
                sources_by_category.setdefault(category, []).append(source)
            self._update_step("extract", "completed", 100, f"识图完成，共 {len(targets)} 份 Markdown")

            if int(self.config.get("pipeline_version", 2)) >= 3:
                await self._run_deterministic_merge(
                    sources_by_category=sources_by_category,
                    extraction_artifact=extraction_artifact,
                    image_results=image_results,
                )
                return

            # 3. 识图参数合并
            self._raise_if_cancelled()
            self._update_step("merge_extracted", "running", 0, "开始按分类合并识图 Markdown")
            merge_settings = self._model_settings(self.config).merge
            merge_client = MergeModelClient(
                merge_settings.model,
                thinking_enabled=merge_settings.thinking_enabled,
                reasoning_effort=self.config.get("merge_reasoning_effort", "high"),
                temperature=merge_settings.temperature,
            )
            merge_service = MarkdownMergeService(
                merge_client,
                threshold_ratio=float(self.config.get("token_batch_threshold_ratio", settings.MERGE_CONTEXT_THRESHOLD_RATIO)),
                max_skus_per_batch=int(self.config.get("max_skus_per_batch", settings.MERGE_MAX_SKUS_PER_BATCH)),
            )
            baselines = self.config.get("baseline_by_category") or {}
            stage_one_by_category = self._checkpoint.get("stage_one_by_category")
            stage_one_by_category = stage_one_by_category if isinstance(stage_one_by_category, dict) else {}
            stage_one_trace_by_category = self._checkpoint.get("stage_one_trace_by_category")
            stage_one_trace_by_category = (
                stage_one_trace_by_category if isinstance(stage_one_trace_by_category, dict) else {}
            )
            total_categories = max(len(sources_by_category), 1)
            output_dir = settings.EXPORTS_DIR / self.task_id
            for category_index, (category, sources) in enumerate(sources_by_category.items(), start=1):
                selected_sku = normalize_sku(baselines.get(category))
                baseline_raw = next((item for item in sources if item.sku == selected_sku), None)
                if baseline_raw is None:
                    raise ValueError(f"分类 {category} 未找到基准 SKU {selected_sku}")
                source_order = {id(item): index for index, item in enumerate(sources, start=1)}
                baseline = self._source_with_traceability(
                    baseline_raw, source_type="base_sku", source_order=source_order[id(baseline_raw)],
                )
                additions = [
                    self._source_with_traceability(
                        item, source_type="reference_sku", source_order=source_order[id(item)],
                    )
                    for item in sources if item is not baseline_raw
                ]
                mapped_sources, _stage_one_ledger, _stage_one_expected_paths, stage_one_mapped_count = (
                    self._prepare_global_mapped_sources([baseline, *additions])
                )
                baseline, *additions = mapped_sources
                if stage_one_mapped_count:
                    self._update_step_progress(
                        "merge_extracted", ((category_index - 1) / total_categories) * 90 + 5,
                        f"{category}：已按全局映射统一 {stage_one_mapped_count} 条识图参数路径",
                    )
                category_batches = self._checkpoint.get("merge_batches", {}).get(category, {})

                async def merge_progress(batch: int, total: int, current_markdown: str) -> None:
                    merge_batches = self._checkpoint.get("merge_batches")
                    merge_batches = merge_batches if isinstance(merge_batches, dict) else {}
                    merge_batches[category] = {"completed": batch, "trace_markdown": current_markdown}
                    self._save_checkpoint(stage="merge_extracted", merge_batches=merge_batches)
                    self._update_step_progress(
                        "merge_extracted",
                        ((category_index - 1) + batch / max(total, 1)) / total_categories * 90,
                        f"{category}：第 {batch}/{total} 批完成",
                    )

                if category not in stage_one_trace_by_category:
                    merged_trace_markdown, _audit = await merge_service.merge(
                        baseline,
                        additions,
                        on_progress=merge_progress,
                        resume_markdown=category_batches.get("trace_markdown"),
                        completed_batches=(
                            int(category_batches.get("completed", 0))
                            if category_batches.get("trace_markdown") else 0
                        ),
                    )
                    stage_one_trace_by_category[category] = merged_trace_markdown
                    stage_one_by_category[category] = serialize_public_markdown(
                        parse_traceable_markdown(
                            merged_trace_markdown, source_label=f"{category}-溯源合并"
                        )
                    )
                    self._save_checkpoint(
                        stage="merge_extracted",
                        stage_one_by_category=stage_one_by_category,
                        stage_one_trace_by_category=stage_one_trace_by_category,
                    )
                    partial_artifact, partial_files = build_stage_markdown_artifact(
                        self.task_id, self.task.name, "识图合并", stage_one_by_category,
                        output_dir, model=merge_client.model,
                        prompt_version=self.config.get("merge_prompt_version", settings.MERGE_PROMPT_VERSION),
                    )
                    self._publish_partial_result(
                        pipeline_version=2,
                        merge_model=merge_client.model,
                        stage_one_markdown_artifact=str(partial_artifact),
                        stage_one_markdown_artifact_type="zip" if partial_artifact.suffix.lower() == ".zip" else "md",
                        stage_one_markdown_files=[path.name for path in partial_files],
                    )
                partial_artifact, partial_files = build_stage_markdown_artifact(
                    self.task_id, self.task.name, "识图合并", stage_one_by_category,
                    output_dir, model=merge_client.model,
                    prompt_version=self.config.get("merge_prompt_version", settings.MERGE_PROMPT_VERSION),
                )
                self._publish_partial_result(
                    pipeline_version=2,
                    merge_model=merge_client.model,
                    stage_one_markdown_artifact=str(partial_artifact),
                    stage_one_markdown_artifact_type="zip" if partial_artifact.suffix.lower() == ".zip" else "md",
                    stage_one_markdown_files=[path.name for path in partial_files],
                )

            stage_one_artifact, stage_one_files = build_stage_markdown_artifact(
                self.task_id, self.task.name, "识图合并", stage_one_by_category, output_dir,
                model=merge_client.model,
                prompt_version=self.config.get("merge_prompt_version", settings.MERGE_PROMPT_VERSION),
            )
            self._publish_partial_result(
                pipeline_version=2,
                merge_model=merge_client.model,
                stage_one_markdown_artifact=str(stage_one_artifact),
                stage_one_markdown_artifact_type="zip" if stage_one_artifact.suffix.lower() == ".zip" else "md",
                stage_one_markdown_files=[path.name for path in stage_one_files],
            )
            self._update_step("merge_extracted", "completed", 100, f"识图参数合并完成，共 {len(stage_one_files)} 个分类")

            # 4. 新增参数合并并完善映射
            self._raise_if_cancelled()
            self._update_step("merge_additional", "running", 0, "开始合并新增参数并完善统一字段映射")
            additional_by_category = self._read_additional_by_category(list(sources_by_category))
            schema_settings = self._model_settings(self.config).schema_classification
            schema_extractor = ParameterExtractor(
                model=schema_settings.model,
                enable_thinking=schema_settings.thinking_enabled,
                temperature=schema_settings.temperature,
            )
            stage_two_by_category: dict[str, str] = {}
            final_parameters_by_category: dict[str, list[Parameter]] = {}
            final_mappings_by_category: dict[str, list[FieldMapping]] = {}
            final_trace_by_category: dict[str, list[TraceableParameter]] = {}
            ledger_by_category: dict[str, list[SourceParameter]] = {}
            traceability_reports: dict[str, dict] = {}
            mapping_inputs_by_category: dict[str, list[SourceMarkdown]] = {}
            stage_one_traces_by_category: dict[str, list[TraceableParameter]] = {}
            classified_by_category: dict[str, list[dict]] = {}
            additional_sources_by_category: dict[str, SourceMarkdown | None] = {}
            for category_index, (category, sources) in enumerate(sources_by_category.items(), start=1):
                stage_one_trace = parse_traceable_markdown(
                    stage_one_trace_by_category[category], source_label=f"{category}-识图合并溯源"
                )
                stage_one_parameters = [item.parameter for item in stage_one_trace]
                additional_rows = additional_by_category.get(category, [])
                self._update_step_progress(
                    "merge_additional", ((category_index - 1) / total_categories) * 95 + 5,
                    f"{category}：正在将 {len(additional_rows)} 条新增参数强制归入已有一级",
                )
                classified = await schema_extractor.classify_additional_parameters(additional_rows, stage_one_parameters)
                selected_sku = normalize_sku(baselines.get(category))
                baseline_raw = next((item for item in sources if item.sku == selected_sku), None)
                if baseline_raw is None:
                    raise ValueError(f"分类 {category} 未找到基准 SKU {selected_sku}")
                source_order = {id(item): index for index, item in enumerate(sources, start=1)}
                traced_sources = [
                    self._source_with_traceability(
                        item,
                        source_type="base_sku" if item is baseline_raw else "reference_sku",
                        source_order=source_order[id(item)],
                    )
                    for item in sources
                ]
                additional_source = None
                if classified:
                    additional_parameters = [
                        Parameter(
                            一级=normalize_category(row.get("一级")),
                            二级=str(row.get("二级") or ""),
                            参数名称=str(row.get("参数名称") or ""),
                            参数值=str(row.get("参数值") or ""),
                        ) for row in classified
                    ]
                    additional_source = SourceMarkdown(
                        category=category,
                        sku="新增参数表",
                        filename=str(additional_rows[0].get("_source_file") or Path(
                            self.task.add_field_file or "新增参数.xlsx"
                        ).name),
                        markdown=serialize_markdown(additional_parameters),
                        allow_empty_values=True,
                    )
                    additional_source = self._source_with_traceability(
                        additional_source,
                        source_type="additional",
                        source_order=len(sources) + 1,
                    )
                else:
                    additional_source = None

                original_sources = traced_sources + ([additional_source] if additional_source else [])
                mapping_inputs_by_category[category] = original_sources
                stage_one_traces_by_category[category] = stage_one_trace
                classified_by_category[category] = classified
                additional_sources_by_category[category] = additional_source

            all_mapping_inputs = [
                source
                for sources in mapping_inputs_by_category.values()
                for source in sources
            ]
            if not self._ensure_v5_mapping_review(all_mapping_inputs):
                return

            for category_index, (category, _sources) in enumerate(sources_by_category.items(), start=1):
                stage_one_trace = stage_one_traces_by_category[category]
                classified = classified_by_category[category]
                additional_source = additional_sources_by_category[category]
                original_sources = mapping_inputs_by_category[category]
                historical_mappings: list[FieldMapping] = []
                mapped_sources, ledger, expected_paths_by_id, mapped_count = self._prepare_global_mapped_sources(
                    original_sources
                )
                mapped_ledger = [
                    record for source in mapped_sources for record in source.source_parameters
                ]
                mapped_additional_source = mapped_sources[-1] if additional_source else None
                mapping_inputs = mapped_sources
                if mapped_count:
                    self._update_step_progress(
                        "merge_additional", ((category_index - 1) / total_categories) * 95 + 25,
                        f"{category}：已按全局映射统一 {mapped_count} 条 SKU/新增参数路径",
                    )
                if classified:
                    self._update_step_progress(
                        "merge_additional", ((category_index - 1) / total_categories) * 95 + 30,
                        f"{category}：正在判断新增参数同义关系并复查 SKU 映射",
                    )
                    refined_before_insert = await merge_service.map_sources_to_final(
                        mapping_inputs, stage_one_by_category[category]
                    )
                else:
                    refined_before_insert = []
                combined_before_insert = self._consolidate_mappings(
                    historical_mappings, refined_before_insert,
                )
                additional_records = (
                    list(mapped_additional_source.source_parameters)
                    if mapped_additional_source else []
                )
                final_trace = merge_additional_traceable_parameters(
                    stage_one_trace,
                    additional_records,
                    combined_before_insert,
                )
                stage_two_markdown = serialize_public_markdown(final_trace)
                # 第二阶段使用新增字段作为补充证据，再对完整 SKU 映射做一次补全和去重。
                if classified:
                    self._update_step_progress(
                        "merge_additional", ((category_index - 1) / total_categories) * 95 + 70,
                        f"{category}：正在用新增参数证据补全最终 SKU 统一字段映射",
                    )
                refined_final = (
                    await merge_service.map_sources_to_final(mapping_inputs, stage_two_markdown)
                    if classified else []
                )
                final_trace = apply_traceability_mappings(final_trace, mapped_ledger, refined_final)
                report = validate_final_traceability(
                    final_trace, ledger, expected_paths_by_id=expected_paths_by_id
                )
                stage_two_markdown = serialize_public_markdown(final_trace)
                final_parameters = [item.parameter for item in final_trace]
                final_mappings = self._consolidate_mappings(
                    historical_mappings,
                    refined_before_insert,
                    refined_final,
                    self._traceability_field_mappings(
                        ledger, final_trace, expected_paths_by_id
                    ),
                )
                valid_final_paths = {
                    parameter_key(item).casefold()
                    for item in final_parameters
                }
                final_mappings = [
                    mapping for mapping in final_mappings
                    if serialize_parameter_path([
                        mapping.标准一级, mapping.标准二级, mapping.标准参数名称,
                    ]).casefold()
                    in valid_final_paths
                ]
                stage_two_by_category[category] = stage_two_markdown
                final_parameters_by_category[category] = final_parameters
                final_mappings_by_category[category] = final_mappings
                final_trace_by_category[category] = final_trace
                ledger_by_category[category] = ledger
                traceability_reports[category] = report
                self._save_checkpoint(
                    stage="merge_additional",
                    stage_two_by_category=stage_two_by_category,
                    final_mappings_by_category={
                        key: [item.model_dump(by_alias=True) for item in value]
                        for key, value in final_mappings_by_category.items()
                    },
                    traceability_ledger_by_category={
                        key: [record.to_dict() for record in value]
                        for key, value in ledger_by_category.items()
                    },
                    traceability_reports=traceability_reports,
                )
                partial_stage_two, partial_stage_two_files = build_stage_markdown_artifact(
                    self.task_id, self.task.name, "新增参数合并", stage_two_by_category,
                    output_dir, model=merge_client.model,
                    prompt_version=self.config.get("merge_prompt_version", settings.MERGE_PROMPT_VERSION),
                )
                self._publish_partial_result(
                    stage_two_markdown_artifact=str(partial_stage_two),
                    stage_two_markdown_artifact_type="zip" if partial_stage_two.suffix.lower() == ".zip" else "md",
                    stage_two_markdown_files=[path.name for path in partial_stage_two_files],
                    mapping_count=sum(len(items) for items in final_mappings_by_category.values()),
                )
                self._update_step_progress(
                    "merge_additional", category_index / total_categories * 95,
                    f"已完成 {category_index}/{len(sources_by_category)} 个分类",
                )

            stage_two_artifact, stage_two_files = build_stage_markdown_artifact(
                self.task_id, self.task.name, "新增参数合并", stage_two_by_category, output_dir,
                model=merge_client.model,
                prompt_version=self.config.get("merge_prompt_version", settings.MERGE_PROMPT_VERSION),
            )
            self._publish_partial_result(
                stage_two_markdown_artifact=str(stage_two_artifact),
                stage_two_markdown_artifact_type="zip" if stage_two_artifact.suffix.lower() == ".zip" else "md",
                stage_two_markdown_files=[path.name for path in stage_two_files],
                mapping_count=sum(len(items) for items in final_mappings_by_category.values()),
            )
            self._update_step("merge_additional", "completed", 100, f"新增参数合并完成，共 {len(stage_two_files)} 个分类")

            # 5. 审核表
            self._raise_if_cancelled()
            self._update_step("generate_review", "running", 0, "开始生成三 Sheet 审核表")
            checkpoint_traceability_artifact = self._checkpoint.get("traceability_artifact")
            traceability_artifact = (
                Path(checkpoint_traceability_artifact)
                if checkpoint_traceability_artifact else output_dir / "字段反查表.xlsx"
            )
            if not traceability_artifact.is_file():
                build_traceability_workbook(
                    final_trace_by_category,
                    ledger_by_category,
                    traceability_artifact,
                )
            self._save_checkpoint(
                stage="generate_review",
                traceability_artifact=str(traceability_artifact),
                traceability_reports=traceability_reports,
            )
            review_artifact, review_files = build_review_artifact(
                self.task_id,
                self.task.name,
                final_parameters_by_category,
                output_dir,
                pipeline_version=2,
                prompt_version=self.config.get("merge_prompt_version", settings.MERGE_PROMPT_VERSION),
            )
            self.task.review_file = str(review_artifact)
            merged_parameters = [item for rows in final_parameters_by_category.values() for item in rows]
            result_data = {
                "parameters": [item.model_dump() for item in merged_parameters],
                "images": self._build_image_metadata(image_results),
                "review_artifact_type": "zip" if review_artifact.suffix.lower() == ".zip" else "xlsx",
                "review_files": [path.name for path in review_files],
                "markdown_artifact_available": extraction_artifact.is_file(),
                "stage_one_markdown_artifact": str(stage_one_artifact),
                "stage_one_markdown_artifact_type": "zip" if stage_one_artifact.suffix.lower() == ".zip" else "md",
                "stage_one_markdown_files": [path.name for path in stage_one_files],
                "stage_two_markdown_artifact": str(stage_two_artifact),
                "stage_two_markdown_artifact_type": "zip" if stage_two_artifact.suffix.lower() == ".zip" else "md",
                "stage_two_markdown_files": [path.name for path in stage_two_files],
                "mapping_count": sum(len(items) for items in final_mappings_by_category.values()),
                "traceability_artifact": str(traceability_artifact),
                "traceability_artifact_available": traceability_artifact.is_file(),
                "traceability_reports": traceability_reports,
                "pipeline_version": 2,
                "merge_model": merge_client.model,
                "merge_prompt_version": self.config.get("merge_prompt_version", settings.MERGE_PROMPT_VERSION),
            }
            self._publish_partial_result(**result_data)
            self._update_step("generate_review", "completed", 100, f"已生成 {len(review_files)} 份审核表")
            self.task.status = "completed"
            self.task.completed_at = datetime.now()
            self.task.updated_at = datetime.now()
            self.db.commit()
            publish_event(self.task_id, {
                "event": "task_complete",
                "data": {"review_file": str(review_artifact), "total_params": len(merged_parameters)},
            })
        except TaskCancelled:
            if self.task:
                self.task.status = "cancelled"
                self.task.updated_at = datetime.now()
                self.db.commit()
            publish_event(self.task_id, {"event": "task_cancelled", "data": {"message": "任务已取消"}})
        except Exception as error:
            import traceback
            traceback.print_exc()
            running = self.db.query(TaskStep).filter(
                TaskStep.task_id == self.task_id,
                TaskStep.status == "running",
            ).first()
            if running:
                self._update_step(running.step, "failed", running.progress, error=str(error))
            if self.task:
                self.task.status = "failed"
                self.task.updated_at = datetime.now()
                self.db.commit()
            publish_event(self.task_id, {"event": "task_error", "data": {"error": str(error)}})
