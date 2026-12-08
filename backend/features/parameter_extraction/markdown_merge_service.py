"""以基准 SKU 为结构核心的第一阶段 Markdown 合并与同义映射。"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Awaitable, Callable

from pydantic import BaseModel, Field, ValidationError

from models.task import Parameter
from features.parameter_extraction.merge_model_client import MergeModelClient
from features.parameter_extraction.parameter_normalizer import (
    normalize_parameter_hierarchy,
    normalize_parameter_text,
    normalize_parameter_value,
)
from features.shared.parameter_path import parse_parameter_path, serialize_parameter_path


MERGE_PROMPT_VERSION = "merge-markdown-v1"
PROMPTS_DIR = Path(__file__).resolve().parent / "prompts"
TRACEABLE_MERGE_PROMPT_FILE = "merge_markdown.md"


def load_traceable_merge_prompt_template() -> str:
    """读取可由业务人员直接维护的审核合并提示词模板。"""
    prompt_path = PROMPTS_DIR / TRACEABLE_MERGE_PROMPT_FILE
    if not prompt_path.is_file():
        raise FileNotFoundError(f"审核合并提示词文件不存在：{prompt_path}")
    return prompt_path.read_text(encoding="utf-8")


@dataclass(frozen=True)
class SourceMarkdown:
    category: str
    sku: str
    filename: str
    markdown: str
    # 新增参数表允许参数值为空；该空值会在审核同步时清空整列。
    allow_empty_values: bool = False
    # V2 内部溯源信息；公开 Markdown 仍不会写入这些字段。
    source_type: str = "reference_sku"
    source_order: int = 0
    source_parameters: tuple[object, ...] = ()
    image_path: str = ""
    original_image_path: str = ""
    long_image_path: str = ""
    image_processing_mode: str = ""


class FieldMapping(BaseModel):
    来源文件: str
    来源SKU: str = Field(alias="来源 SKU")
    来源一级: str
    来源二级: str
    来源参数名称: str
    来源示例值: str
    标准一级: str
    标准二级: str
    标准参数名称: str
    标准示例值: str
    映射理由: str
    置信度: float = Field(ge=0, le=1)
    启用映射: bool = True
    人工备注: str = ""

    model_config = {"populate_by_name": True}


class MappingEnvelope(BaseModel):
    mappings: list[FieldMapping] = Field(default_factory=list)


def parameter_path(parameter: Parameter) -> str:
    return serialize_parameter_path([parameter.一级, parameter.二级, parameter.参数名称])


def serialize_markdown(parameters: list[Parameter]) -> str:
    return "\n".join(f"{parameter_path(item)}:{item.参数值}" for item in parameters)


def parse_markdown(
    markdown: str,
    *,
    source_label: str = "Markdown",
    allow_empty_values: bool = False,
) -> list[Parameter]:
    """严格解析逐行参数格式，忽略同路径同值重复项并拒绝值冲突。"""
    text = str(markdown or "").strip()
    if not text:
        raise ValueError(f"{source_label} 为空")
    if "```" in text or text.lstrip().startswith(("{", "[", "#", "|", "<file")):
        raise ValueError(f"{source_label} 包含非参数 Markdown 内容")
    result: list[Parameter] = []
    by_key: dict[tuple[str, str, str], str] = {}
    for line_number, raw_line in enumerate(text.splitlines(), start=1):
        line = raw_line.strip()
        if not line:
            continue
        if ":" not in line:
            raise ValueError(f"{source_label} 第 {line_number} 行缺少英文冒号")
        raw_path, raw_value = line.split(":", 1)
        try:
            parts = parse_parameter_path(raw_path)
        except ValueError as error:
            raise ValueError(f"{source_label} 第 {line_number} 行路径格式错误：{error}") from error
        if len(parts) != 3:
            raise ValueError(
                f"{source_label} 第 {line_number} 行必须恰好包含三级路径；"
                "字段名称中的点号请写成 \\."
            )
        primary, secondary, name = parts
        value = normalize_parameter_value(raw_value)
        if not primary or not secondary or not name:
            raise ValueError(f"{source_label} 第 {line_number} 行存在空层级或空参数名称")
        if not value and not allow_empty_values:
            raise ValueError(f"{source_label} 第 {line_number} 行参数值为空")
        parameter = Parameter(
            一级=primary,
            二级=secondary,
            参数名称=name,
            参数值=value,
            是否新增=False,
            人工保留=True,
        )
        key = (primary.casefold(), secondary.casefold(), name.casefold())
        existing = by_key.get(key)
        if existing is not None:
            if existing != value:
                raise ValueError(f"{source_label} 同一路径存在冲突值：{parameter_path(parameter)}")
            # 识图模型偶尔会重复输出同一行；内容相同不构成映射歧义，保留首次出现即可。
            continue
        by_key[key] = value
        result.append(parameter)
    if not result:
        raise ValueError(f"{source_label} 没有有效参数行")
    return result


def _strip_code_fence(text: str) -> str:
    stripped = str(text or "").strip()
    if stripped.startswith("```"):
        stripped = stripped.split("\n", 1)[1] if "\n" in stripped else ""
        stripped = stripped.rsplit("```", 1)[0].strip()
    return stripped


TRACE_LINE_PATTERN = re.compile(
    r"^(?P<path>[^\r\n:]+):(?P<value>.*?)\s*<!--\s*original_id="
    r"\[(?P<ids>[^\]\r\n]+)\]\s*-->\s*$"
)


def parse_traceable_markdown(
    markdown: str,
    *,
    source_label: str = "带溯源 Markdown",
    allow_empty_values: bool = False,
) -> list["TraceableParameter"]:
    """解析仅供内部使用的带 original_id 注释的 Markdown。"""
    from features.review_data.traceability import TraceableParameter

    rows: list[TraceableParameter] = []
    for line_number, raw_line in enumerate(str(markdown or "").splitlines(), start=1):
        line = raw_line.strip()
        if not line:
            continue
        match = TRACE_LINE_PATTERN.fullmatch(line)
        if not match:
            raise ValueError(f"{source_label} 第 {line_number} 行不符合 original_id 注释格式")
        parameters = parse_markdown(
            f"{match.group('path')}:{match.group('value')}",
            source_label=f"{source_label} 第 {line_number} 行",
            allow_empty_values=allow_empty_values,
        )
        ids = tuple(item.strip() for item in match.group("ids").split(",") if item.strip())
        if not ids or len(ids) != len(set(ids)):
            raise ValueError(f"{source_label} 第 {line_number} 行 original_id 为空或重复")
        rows.append(TraceableParameter(parameters[0], ids))
    if not rows:
        raise ValueError(f"{source_label} 为空")
    return rows


def _source_trace_parameters(source: SourceMarkdown) -> list["TraceableParameter"]:
    from features.review_data.traceability import source_parameters_from_markdown, traceable_from_source

    records = list(source.source_parameters)
    if not records:
        # 保持旧调用方可运行；V2 执行器总会显式写入稳定账本。
        records = source_parameters_from_markdown(
            source_file=source.filename,
            sku=source.sku,
            source_type=source.source_type,
            source_order=source.source_order or 1,
            markdown=source.markdown,
            allow_empty_values=source.allow_empty_values,
        )
    return traceable_from_source(records)


def build_traceable_merge_prompt(
    current: list["TraceableParameter"],
    additions: list[SourceMarkdown],
    error: str = "",
) -> str:
    from features.review_data.traceability import serialize_traceable_markdown

    error_section = f"\n上次输出校验错误：{error}\n请修正后重新输出完整结果。\n" if error else ""
    empty_value_rule = (
        "输入来源中明确为空的参数值可保持为空，不得为其臆造值；"
        if any(source.allow_empty_values for source in additions)
        else ""
    )
    current_text = serialize_traceable_markdown(current)
    addition_documents = []
    for source in additions:
        addition_documents.append(
            f'<file role="待合并文件" name="{source.filename}" sku="{source.sku}">\n'
            f"{serialize_traceable_markdown(_source_trace_parameters(source))}\n</file>"
        )
    return load_traceable_merge_prompt_template().format(
        current_document=current_text,
        addition_documents="\n".join(addition_documents),
        empty_value_rule=empty_value_rule,
        error_section=error_section,
    )


def _validate_traceable_merged(
    previous: list["TraceableParameter"],
    candidate: list["TraceableParameter"],
    batch_sources: list[SourceMarkdown],
    allowed_primary: set[str],
) -> None:
    """验证本批全部输入 ID 的全覆盖归并和既有字段保护。"""
    from features.review_data.traceability import SourceParameter

    previous_ids = [original_id for item in previous for original_id in item.original_ids]
    expected_ids = set(previous_ids)
    previous_id_set = set(previous_ids)
    source_by_id: dict[str, SourceParameter] = {}
    for source in batch_sources:
        records = list(source.source_parameters)
        if records:
            for record in records:
                source_by_id[record.original_id] = record
                expected_ids.add(record.original_id)
        else:
            for trace_item in _source_trace_parameters(source):
                expected_ids.update(trace_item.original_ids)
    seen: dict[str, int] = {}
    for row_index, item in enumerate(candidate, start=1):
        for original_id in item.original_ids:
            if original_id not in expected_ids:
                raise ValueError(f"合并结果引用未知 ID：{original_id}")
            if original_id in seen:
                raise ValueError(f"ID {original_id} 同时出现在第 {seen[original_id]}、{row_index} 行")
            seen[original_id] = row_index
        records = [source_by_id[item_id] for item_id in item.original_ids if item_id in source_by_id]
        if records and not (set(item.original_ids) & previous_id_set):
            if item.parameter.参数值 not in {record.value for record in records}:
                raise ValueError(f"第 {row_index} 行参数值没有来源 ID 依据")
    missing = sorted(expected_ids - set(seen))
    if missing:
        raise ValueError(f"合并结果遗漏 ID：{'、'.join(missing[:8])}")
    _validate_merged(
        [item.parameter for item in previous],
        [item.parameter for item in candidate],
        allowed_primary,
    )


def _validate_merged(
    previous: list[Parameter],
    candidate: list[Parameter],
    allowed_primary: set[str],
) -> None:
    previous_by_path = {parameter_path(item): item for item in previous}
    candidate_by_path = {parameter_path(item): item for item in candidate}
    missing = [path for path in previous_by_path if path not in candidate_by_path]
    if missing:
        raise ValueError(f"合并结果删除了已有字段：{'、'.join(missing[:5])}")
    for path, previous_item in previous_by_path.items():
        if candidate_by_path[path].参数值 != previous_item.参数值:
            raise ValueError(f"合并结果覆盖了已有字段值：{path}")
    candidate_positions = [
        next(index for index, item in enumerate(candidate) if parameter_path(item) == path)
        for path in previous_by_path
    ]
    if candidate_positions != sorted(candidate_positions):
        raise ValueError("合并结果改变了基准或既有字段顺序")
    previous_path_set = set(previous_by_path)
    previous_index_by_path = {
        parameter_path(item): index for index, item in enumerate(previous)
    }
    for candidate_index, item in enumerate(candidate):
        path = parameter_path(item)
        if path in previous_path_set:
            continue
        same_secondary = [
            index for index, previous_item in enumerate(previous)
            if previous_item.一级 == item.一级 and previous_item.二级 == item.二级
        ]
        same_primary = [
            index for index, previous_item in enumerate(previous)
            if previous_item.一级 == item.一级
        ]
        expected_anchor = (
            same_secondary[-1] if same_secondary
            else same_primary[-1] if same_primary
            else None
        )
        if expected_anchor is None:
            raise ValueError(f"合并结果创建了新的一级：{item.一级}")
        preceding_original = [
            previous_index_by_path[parameter_path(before)]
            for before in candidate[:candidate_index]
            if parameter_path(before) in previous_index_by_path
        ]
        if not preceding_original or preceding_original[-1] != expected_anchor:
            raise ValueError(f"新增字段插入位置不符合分组末尾规则：{path}")
    illegal_primary = sorted({item.一级 for item in candidate} - allowed_primary)
    if illegal_primary:
        raise ValueError(f"合并结果创建了新的一级：{'、'.join(illegal_primary)}")


def _prompt_document(source: SourceMarkdown, *, baseline: bool = False) -> str:
    role = "基准文件" if baseline else "待合并文件"
    return (
        f'<file role="{role}" name="{source.filename}" sku="{source.sku}">\n'
        f"{source.markdown.strip()}\n</file>"
    )


def build_merge_prompt(current: SourceMarkdown, additions: list[SourceMarkdown], error: str = "") -> str:
    error_section = f"\n上次输出校验错误：{error}\n请修正后重新输出完整结果。\n" if error else ""
    return f"""{_prompt_document(current, baseline=True)}

{chr(10).join(_prompt_document(item) for item in additions)}

任务：
以基准文件的参数结构、已有字段顺序和已有参数值为准，合并待合并文件中语义不同且基准不存在的参数字段。字段是否同义要同时参考完整路径、参数名称和参数值，例如“型号”和“产品型号”属于同一字段。不得用待合并文件覆盖基准已有字段值。待合并文件中的一级不存在时，必须归入基准已有的最合适一级，不得创建新一级。新字段放在相同二级的末尾；新二级放在相同一级的末尾。

输出约束：
最终只能输出 Markdown 参数行，每行严格采用“一级.二级.参数名称:参数值”。禁止输出 JSON、表格、标题、项目符号、编号、分析过程、字段匹配说明、代码块、file 标签或其他解释。一级、二级、参数名称、参数值均不能为空。参数值允许包含英文冒号。层级名称中的英文句点必须写成反斜杠转义形式“\\.”，反斜杠本身写成“\\\\”。必须输出完整合并结果，不能只输出新增字段。

输出示例：
技术参数.商品概述.名称:1路E1(2M)转1路RS232数据协议转换器
技术参数.商品概述.型号:BY-E1R1
技术参数.物理特性.业务端口:1路E1(2M)接口+1路RS232数据接口
{error_section}"""


def _estimate_tokens(text: str) -> int:
    # 中英文混合规格文本按字符数估算更保守，避免中文按 4 字符/token 低估。
    return max(1, len(text))


def build_batches(
    baseline: SourceMarkdown,
    additions: list[SourceMarkdown],
    *,
    context_window: int,
    threshold_ratio: float,
    max_skus: int,
) -> list[list[SourceMarkdown]]:
    batches: list[list[SourceMarkdown]] = []
    current: list[SourceMarkdown] = []
    budget = max(1, int(context_window * threshold_ratio))
    for source in additions:
        proposed = current + [source]
        prompt = build_merge_prompt(baseline, proposed)
        if current and (len(proposed) > max_skus or _estimate_tokens(prompt) > budget):
            batches.append(current)
            current = [source]
        else:
            current = proposed
    if current:
        batches.append(current)
    return batches


class MarkdownMergeService:
    SYSTEM_PROMPT = "你是产品规格字段合并器。严格服从输出格式，不输出分析过程。"
    MAPPING_SYSTEM_PROMPT = "你是产品规格同义字段审计器。只输出符合要求的 JSON object。"

    def __init__(
        self,
        client: MergeModelClient,
        *,
        threshold_ratio: float = 0.7,
        max_skus_per_batch: int = 10,
        validation_retries: int = 2,
    ) -> None:
        self.client = client
        self.threshold_ratio = threshold_ratio
        self.max_skus_per_batch = max_skus_per_batch
        self.validation_retries = validation_retries

    async def merge(
        self,
        baseline: SourceMarkdown,
        additions: list[SourceMarkdown],
        *,
        on_progress: Callable[[int, int, str], Awaitable[None] | None] | None = None,
        resume_markdown: str | None = None,
        completed_batches: int = 0,
    ) -> tuple[str, list[dict]]:
        """返回仅供检查点使用的带 original_id Markdown。"""
        from features.review_data.traceability import serialize_traceable_markdown

        baseline_parameters = parse_markdown(baseline.markdown, source_label=baseline.filename)
        allowed_primary = {item.一级 for item in baseline_parameters}
        normalized_baseline = SourceMarkdown(
            category=baseline.category,
            sku=baseline.sku,
            filename=baseline.filename,
            markdown=serialize_markdown(baseline_parameters),
        )
        for source in additions:
            parse_markdown(
                source.markdown,
                source_label=source.filename,
                allow_empty_values=source.allow_empty_values,
            )
        batches = build_batches(
            normalized_baseline,
            additions,
            context_window=self.client.context_window,
            threshold_ratio=self.threshold_ratio,
            max_skus=self.max_skus_per_batch,
        )
        allow_empty_values = any(source.allow_empty_values for source in additions)
        current = (
            parse_traceable_markdown(resume_markdown, source_label="批次检查点")
            if resume_markdown and completed_batches > 0
            else _source_trace_parameters(baseline)
        )
        audits: list[dict] = []
        for batch_index, batch in enumerate(batches, start=1):
            if batch_index <= completed_batches:
                continue
            previous = current
            validation_error = ""
            raw = ""
            for attempt in range(self.validation_retries + 1):
                raw = await self.client.complete_text(
                    self.SYSTEM_PROMPT,
                    build_traceable_merge_prompt(current, batch, validation_error),
                )
                try:
                    candidate = parse_traceable_markdown(
                        _strip_code_fence(raw),
                        source_label="模型合并结果",
                        allow_empty_values=allow_empty_values,
                    )
                    _validate_traceable_merged(previous, candidate, batch, allowed_primary)
                    current = candidate
                    audits.append({
                        "batch": batch_index,
                        "attempt": attempt + 1,
                        "source_skus": [item.sku for item in batch],
                        "parameter_count": len(candidate),
                        "input_id_count": sum(len(item.original_ids) for item in candidate),
                    })
                    break
                except ValueError as error:
                    validation_error = str(error)
                    if attempt >= self.validation_retries:
                        raise ValueError(
                            f"第 {batch_index}/{len(batches)} 批合并校验失败：{validation_error}"
                        ) from error
            if on_progress:
                progress = on_progress(batch_index, len(batches), serialize_traceable_markdown(current))
                if hasattr(progress, "__await__"):
                    await progress
        return serialize_traceable_markdown(current), audits

    async def map_sources_to_final(
        self,
        sources: list[SourceMarkdown],
        final_markdown: str,
    ) -> list[FieldMapping]:
        # 最终 Markdown 可能包含新增参数表显式给出的空值；该值会在审核同步时
        # 清空整列。仅当任一来源明确允许空值时放宽最终产物的值校验。
        final_parameters = parse_markdown(
            final_markdown,
            source_label="最终 Markdown",
            allow_empty_values=any(source.allow_empty_values for source in sources),
        )
        final_paths = {parameter_path(item): item for item in final_parameters}
        source_index: dict[tuple[str, str, str, str, str], Parameter] = {}
        payload_sources: list[dict] = []
        for source in sources:
            parameters = parse_markdown(
                source.markdown,
                source_label=source.filename,
                allow_empty_values=source.allow_empty_values,
            )
            rows = []
            for item in parameters:
                rows.append({"path": parameter_path(item), "value": item.参数值})
                source_index[(source.filename, source.sku, item.一级, item.二级, item.参数名称)] = item
            payload_sources.append({"来源文件": source.filename, "来源 SKU": source.sku, "parameters": rows})

        prompt = f"""来源 SKU 参数：
{json.dumps(payload_sources, ensure_ascii=False)}

最终标准字段白名单：
{json.dumps([{"path": path, "value": item.参数值} for path, item in final_paths.items()], ensure_ascii=False)}

找出来源完整路径与最终标准路径不同、但含义相同的字段。结合字段名称、层级和示例值判断。只允许使用输入中的来源字段和标准字段，不得创建路径。完全相同路径不要返回。每个来源字段最多一个目标。

仅输出 JSON object：
{{"mappings":[{{"来源文件":"文件.md","来源 SKU":"SKU","来源一级":"一级","来源二级":"二级","来源参数名称":"名称","来源示例值":"值","标准一级":"一级","标准二级":"二级","标准参数名称":"名称","标准示例值":"值","映射理由":"简要理由","置信度":0.9,"启用映射":true,"人工备注":""}}]}}"""
        last_error = ""
        for attempt in range(self.validation_retries + 1):
            raw = await self.client.complete_json(
                self.MAPPING_SYSTEM_PROMPT,
                prompt + (f"\n上次校验错误：{last_error}" if last_error else ""),
            )
            try:
                envelope = MappingEnvelope.model_validate(json.loads(_strip_code_fence(raw)))
                validated: list[FieldMapping] = []
                seen_sources: set[tuple[str, str, str, str, str]] = set()
                for mapping in envelope.mappings:
                    source_key = (
                        mapping.来源文件,
                        mapping.来源SKU,
                        mapping.来源一级,
                        mapping.来源二级,
                        mapping.来源参数名称,
                    )
                    source = source_index.get(source_key)
                    target_path = serialize_parameter_path([
                        mapping.标准一级, mapping.标准二级, mapping.标准参数名称,
                    ])
                    target = final_paths.get(target_path)
                    source_path = serialize_parameter_path([
                        mapping.来源一级, mapping.来源二级, mapping.来源参数名称,
                    ])
                    if source is None or target is None:
                        raise ValueError("映射引用了输入中不存在的来源或目标字段")
                    if source_path == target_path:
                        continue
                    if source_key in seen_sources:
                        raise ValueError("同一来源字段返回了多个标准目标")
                    mapping.来源示例值 = source.参数值
                    mapping.标准示例值 = target.参数值
                    seen_sources.add(source_key)
                    validated.append(mapping)
                return validated
            except (json.JSONDecodeError, ValidationError, ValueError) as error:
                last_error = str(error)
                if attempt >= self.validation_retries:
                    raise ValueError(f"字段映射校验失败：{last_error}") from error
        return []
