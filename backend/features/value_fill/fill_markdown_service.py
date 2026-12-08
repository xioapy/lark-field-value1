"""填写参数的双 Markdown 归并。

审核表提供可写字段及其历史示例值，图片 Markdown 提供当前 SKU 的唯一事实来源。
模型只负责把两者对齐；最终写入值必须逐字来自图片 Markdown。
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import openpyxl

from models.task import Parameter
from features.parameter_extraction.markdown_merge_service import (
    parse_markdown,
    parse_traceable_markdown,
    serialize_markdown,
)
from features.parameter_extraction.merge_model_client import MergeModelClient
from features.shared.parameter_matcher import normalize_parameter_key, parameter_key
from features.parameter_extraction.parameter_normalizer import normalize_parameter_value
from features.review_data.review_artifacts import list_review_workbooks
from features.lark_sync.syncer import is_review_row_retained
from features.workflow.task_preflight_service import normalize_category
from features.review_data.traceability import (
    SourceParameter,
    serialize_traceable_markdown,
    source_parameters_from_markdown,
    traceable_from_source,
)


REVIEW_REQUIRED_HEADERS = ("一级", "二级", "参数名称", "参数值", "人工保留")


class FillMarkdownError(RuntimeError):
    """双 Markdown 填写的输入或模型输出不安全。"""


@dataclass(frozen=True)
class FillMarkdownResolution:
    markdown: str
    parameters: list[Parameter]
    traceable_markdown: str
    source_records: list[SourceParameter]
    unfilled_source_records: list[SourceParameter]
    source_ids_by_target: dict[str, tuple[str, ...]]


def _review_category(workbook: openpyxl.Workbook, path: Path) -> str:
    if "_系统信息" in workbook.sheetnames:
        sheet = workbook["_系统信息"]
        for key, value, *_ in sheet.iter_rows(min_row=2, values_only=True):
            if str(key or "").strip() == "分类名称":
                category = normalize_category(value)
                if category:
                    return category
    return normalize_category(path.stem.split("-", 1)[0])


def _review_parameters(path: Path) -> tuple[str, list[Parameter]]:
    try:
        workbook = openpyxl.load_workbook(path, read_only=True, data_only=True)
    except Exception as error:
        raise FillMarkdownError(f"无法读取审核表 {path.name}: {error}") from error
    try:
        sheet = workbook["审核表"] if "审核表" in workbook.sheetnames else workbook.active
        headers = [cell.value for cell in sheet[1]]
        missing = [header for header in REVIEW_REQUIRED_HEADERS if header not in headers]
        if missing:
            raise FillMarkdownError(f"审核表 {path.name} 缺少列：{'、'.join(missing)}")
        parameters: list[Parameter] = []
        for row in sheet.iter_rows(min_row=2, values_only=True):
            values = dict(zip(headers, row))
            if not is_review_row_retained(values.get("人工保留")):
                continue
            # 空参数值无法提供语义、单位或格式参考；保留该字段也不能把空值
            # 传给模型，否则会触发严格 Markdown 解析并中断整张审核表。
            if not normalize_parameter_value(values.get("参数值")):
                continue
            try:
                parameters.extend(
                    parse_markdown(
                        (
                            f"{values.get('一级') or ''}.{values.get('二级') or ''}."
                            f"{values.get('参数名称') or ''}:{values.get('参数值') or ''}"
                        ),
                        source_label=f"审核表 {path.name}",
                    )
                )
            except ValueError as error:
                raise FillMarkdownError(str(error)) from error
        if not parameters:
            raise FillMarkdownError(f"审核表 {path.name} 没有可保留的参数行")
        return _review_category(workbook, path), parameters
    finally:
        workbook.close()


def build_review_markdown(
    review_input: str | Path,
    *,
    category: str = "",
    target_fields: list[str] | None = None,
) -> str:
    """把上传审核表的保留行转为带参数值的字段参考 Markdown。"""
    input_path = Path(review_input)
    workbooks = list_review_workbooks(input_path)
    wanted_category = normalize_category(category)
    selected: list[Parameter] = []
    for workbook_path in workbooks:
        workbook_category, parameters = _review_parameters(workbook_path)
        if wanted_category and workbook_category.casefold() != wanted_category.casefold():
            continue
        selected.extend(parameters)
    if not selected and len(workbooks) == 1:
        # 单文件审核表常被用于与飞书表不同名的历史分类，允许其作为当前参考。
        _, selected = _review_parameters(workbooks[0])
    if target_fields is not None:
        allowed = {normalize_parameter_key(field).casefold() for field in target_fields}
        selected = [
            item
            for item in selected
            if parameter_key(item).casefold() in allowed
        ]
    if not selected:
        raise FillMarkdownError("审核表中没有与当前飞书字段匹配的保留参数")
    return serialize_markdown(selected)


def build_image_source_records(
    image_markdown: str,
    *,
    sku: str = "",
    source_file: str = "当前图片参数.md",
) -> list[SourceParameter]:
    """为当前图片 Markdown 的每行参数建立稳定序号。"""
    try:
        return source_parameters_from_markdown(
            source_file=source_file,
            sku=sku,
            source_type="fill_image",
            source_order=1,
            markdown=image_markdown,
        )
    except ValueError as error:
        raise FillMarkdownError(str(error)) from error


def build_fill_markdown_prompt(
    review_markdown: str,
    image_traceable_markdown: str,
) -> str:
    return f"""<file role=\"审核表字段参考（含历史参数值）\">
{review_markdown.strip()}
</file>

<file role=\"当前图片识别参数（唯一事实来源）\">
{image_traceable_markdown.strip()}
</file>

任务：根据两个 Markdown，把当前图片中可确认的参数填写到最匹配的审核表已有字段。

规则：
1. 只能使用审核表字段参考中已经存在的完整三级路径，不得创建、改名或省略层级。
2. 审核表中的参数值仅用于理解字段语义、单位和格式；不得把它作为当前 SKU 的填写值。
3. 输出的每个参数值必须逐字来自当前图片识别参数，不能改写、拼接、补全或使用常识推测。
4. 当前图片参数行末的 original_id 是其唯一序号。每个输出行必须携带且只能携带一个对应序号；该序号必须来自图片参数行，且输出值必须与该序号所在行的参数值相同。
5. 一个审核表字段最多输出一次；一个 original_id 最多使用一次；无法可靠对应时宁可省略。
6. 只输出填写结果 Markdown，每行严格为“一级.二级.参数名称:参数值 <!-- original_id=[F001-P001] -->”；层级名称中的英文句点必须保持为“\\.”，反斜杠本身保持为“\\\\”；禁止解释、标题、表格、JSON、代码块。
"""


class FillMarkdownResolver:
    """用 DeepSeek 深度思考把当前图片参数映射至审核表字段。"""

    def __init__(self, client: MergeModelClient | None = None) -> None:
        self.client = client or MergeModelClient(
            "deepseek-v4-pro",
            thinking_enabled=True,
            reasoning_effort="high",
        )

    async def resolve(
        self,
        review_markdown: str,
        image_markdown: str,
        *,
        sku: str = "",
        source_file: str = "当前图片参数.md",
        source_records: list[SourceParameter] | None = None,
    ) -> FillMarkdownResolution:
        review_parameters = parse_markdown(review_markdown, source_label="审核表字段参考")
        records = source_records or build_image_source_records(
            image_markdown,
            sku=sku,
            source_file=source_file,
        )
        image_traceable_markdown = serialize_traceable_markdown(traceable_from_source(records))
        prompt = build_fill_markdown_prompt(review_markdown, image_traceable_markdown)
        raw = await self.client.complete_text(
            "你是严格的商品参数填写审核器。只输出可由当前图片直接支持且可追溯的填写参数行。",
            prompt,
        )
        try:
            traceable = parse_traceable_markdown(raw, source_label="填写参数 Markdown")
        except ValueError as error:
            raise FillMarkdownError(str(error)) from error

        review_paths = {
            parameter_key(item).casefold()
            for item in review_parameters
        }
        source_by_id = {item.original_id: item for item in records}
        used_source_ids: set[str] = set()
        source_ids_by_target: dict[str, tuple[str, ...]] = {}
        parameters: list[Parameter] = []
        for item in traceable:
            parameter = item.parameter
            path = parameter_key(parameter)
            if path.casefold() not in review_paths:
                raise FillMarkdownError(f"填写结果包含审核表不存在的字段：{path}")
            if len(item.original_ids) != 1:
                raise FillMarkdownError(
                    f"填写结果每行必须且只能关联一个图片参数序号：{path}"
                )
            source_id = item.original_ids[0]
            record = source_by_id.get(source_id)
            if record is None or source_id in used_source_ids:
                raise FillMarkdownError(f"填写结果引用了未知或重复的图片参数序号：{source_id}")
            if normalize_parameter_value(parameter.参数值) != normalize_parameter_value(record.value):
                raise FillMarkdownError(
                    f"填写结果的参数值与图片参数序号不一致：{source_id}"
                )
            used_source_ids.add(source_id)
            source_ids_by_target[path] = (source_id,)
            parameters.append(parameter)
        unfilled_source_records = [
            record for record in records if record.original_id not in used_source_ids
        ]
        return FillMarkdownResolution(
            markdown=serialize_markdown(parameters),
            parameters=parameters,
            traceable_markdown=serialize_traceable_markdown(traceable),
            source_records=records,
            unfilled_source_records=unfilled_source_records,
            source_ids_by_target=source_ids_by_target,
        )
