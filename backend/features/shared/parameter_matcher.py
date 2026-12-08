"""填写参数任务的确定性匹配与大模型字段映射。"""

from __future__ import annotations

import json
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any

from config import settings
from llm_config import JSON_MODELS, normalize_model
from models.task import Parameter
from features.parameter_extraction.parameter_normalizer import (
    normalize_parameter_value,
)
from features.shared.parameter_path import normalize_parameter_path, serialize_parameter_path


def normalize_sku(value: Any) -> str:
    """把飞书中的数值/文本 SKU 归一为稳定字符串。"""
    if value is None:
        return ""
    if isinstance(value, dict):
        value = value.get("text") or value.get("value") or value.get("name") or ""
    if isinstance(value, list):
        value = value[0] if value else ""
    text = str(value).strip()
    if not text:
        return ""
    try:
        number = Decimal(text)
        if number == number.to_integral_value():
            return format(number.quantize(Decimal("1")), "f")
    except (InvalidOperation, ValueError):
        pass
    return text


def cell_text(value: Any) -> str:
    """从常见飞书 CellValue 中提取用于路径/SKU 判断的文本。"""
    if value is None:
        return ""
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, (int, float, Decimal)):
        return str(value)
    if isinstance(value, dict):
        for key in ("text", "value", "name", "link", "url"):
            if value.get(key) not in (None, ""):
                return cell_text(value[key])
        return ""
    if isinstance(value, list):
        parts = [cell_text(item) for item in value]
        return "".join(part for part in parts if part).strip()
    return str(value).strip()


def is_blank(value: Any) -> bool:
    if value is None:
        return True
    if isinstance(value, str):
        return not value.strip()
    if isinstance(value, (list, tuple, dict, set)):
        return len(value) == 0
    return False


def normalize_parameter_key(value: str) -> str:
    return normalize_parameter_path(value)


def parameter_key(parameter: Parameter) -> str:
    return serialize_parameter_path(
        [parameter.一级, parameter.二级, parameter.参数名称]
    )


@dataclass(frozen=True)
class ParameterSplitResult:
    """参数精确匹配的分类结果。"""

    exact: dict[str, Parameter]
    unmatched: list[Parameter]
    conflicts: list[tuple[str, list[Parameter]]]
    ambiguous: list[tuple[str, list[Parameter], list[str]]]
    excluded_target_fields: set[str]


def split_exact_parameters(
    parameters: list[Parameter],
    target_fields: list[str],
) -> ParameterSplitResult:
    """返回唯一精确匹配、未匹配、来源冲突和目标字段歧义。"""
    fields_by_key: dict[str, list[str]] = {}
    for field in target_fields:
        key = normalize_parameter_key(field)
        if key:
            fields_by_key.setdefault(key, []).append(field)
    field_by_key = {
        key: fields[0]
        for key, fields in fields_by_key.items()
        if len(fields) == 1
    }
    ambiguous_fields = {
        key: fields
        for key, fields in fields_by_key.items()
        if len(fields) > 1
    }
    grouped: dict[str, list[Parameter]] = {}
    for parameter in parameters:
        grouped.setdefault(parameter_key(parameter), []).append(parameter)

    exact: dict[str, Parameter] = {}
    unmatched: list[Parameter] = []
    conflicts: list[tuple[str, list[Parameter]]] = []
    ambiguous: list[tuple[str, list[Parameter], list[str]]] = []
    for key, items in grouped.items():
        values = {normalize_parameter_value(item.参数值) for item in items}
        if len(values) > 1:
            conflicts.append((key, items))
            continue
        if key in ambiguous_fields:
            ambiguous.append((key, items, ambiguous_fields[key]))
            continue
        field_name = field_by_key.get(key)
        if field_name:
            exact[field_name] = items[0]
        else:
            unmatched.append(items[0])
    return ParameterSplitResult(
        exact=exact,
        unmatched=unmatched,
        conflicts=conflicts,
        ambiguous=ambiguous,
        excluded_target_fields={
            field
            for fields in ambiguous_fields.values()
            for field in fields
        },
    )


@dataclass(frozen=True)
class FieldMapping:
    source_key: str
    target_field: str
    value: str
    reason: str
    confidence: float


class ParameterFieldMapper:
    """把精确匹配失败的参数映射到现有字段白名单。"""

    def __init__(
        self, model: str, *, thinking_enabled: bool = False, temperature: float = 0,
    ):
        from langchain_openai import ChatOpenAI

        self.model = normalize_model(model)
        llm = ChatOpenAI(
            model=self.model,
            api_key=settings.DASHSCOPE_API_KEY,
            base_url=settings.DASHSCOPE_BASE_URL,
            temperature=temperature,
            top_p=0.9,
            **({"extra_body": {"enable_thinking": True}} if thinking_enabled else {}),
        )
        self.llm = (
            llm.bind(response_format={"type": "json_object"})
            if self.model in JSON_MODELS
            else llm
        )

    async def map_parameters(
        self,
        parameters: list[Parameter],
        target_fields: list[str],
        *,
        category: str = "",
        target_field_values: dict[str, str] | None = None,
    ) -> list[FieldMapping]:
        if not parameters or not target_fields:
            return []
        target_groups: dict[str, list[str]] = {}
        for field in target_fields:
            key = normalize_parameter_key(field)
            if key:
                target_groups.setdefault(key, []).append(field)
        target_by_key = {
            key: fields[0]
            for key, fields in target_groups.items()
            if len(fields) == 1
        }
        if not target_by_key:
            return []
        sources = [
            {
                "source_key": parameter_key(item),
                "value": normalize_parameter_value(item.参数值),
            }
            for item in parameters
        ]
        target_references = [
            {
                "target_field": target_key,
                "review_value": normalize_parameter_value(
                    (target_field_values or {}).get(target_field, "")
                ),
            }
            for target_key, target_field in target_by_key.items()
        ]
        prompt = f"""你是一名通信设备产品规格与技术参数结构化提取专家，熟悉光通信设备、协议转换器、接口转换设备、数据通信设备、语音通信设备等产品的规格参数与接口术语。

产品品类“{category.strip() or '未分类'}”仅用于提供所属产品领域的语境，辅助理解图片中的专业术语和参数含义；禁止将品类名称写入结果，禁止依据品类常识补充、推测或修改图片中未明确出现的内容。

任务：把来源参数映射到最合适的现有飞书字段。

来源参数：
{json.dumps(sources, ensure_ascii=False)}

允许的目标字段参考：
{json.dumps(target_references, ensure_ascii=False)}

规则：
1. source_key 必须逐字来自来源参数，target_field 必须逐字来自目标字段参考，不得创建字段。
2. 没有可靠语义对应关系时不要返回该来源参数。
3. 同一个 target_field 最多使用一次。
4. review_value 来自审核表中同名字段，仅用于理解目标字段的语义、单位和格式；禁止把 review_value 作为当前 SKU 的填写值。
5. value 必须与来源值规范化后相同，不得改写语义、补充内容或使用品类常识推测。
6. confidence 为 0 到 1，reason 简要说明字段语义对应依据。
7. 仅返回 JSON object，不要 Markdown。

返回格式：
{{"mappings":[{{"source_key":"一级.二级.参数名称","target_field":"字段名","value":"参数值","reason":"依据","confidence":0.9}}]}}
"""
        from langchain_core.messages import HumanMessage

        raw = await self.llm.ainvoke([HumanMessage(content=prompt)])
        content = raw.content if hasattr(raw, "content") else raw
        if isinstance(content, list):
            content = "".join(
                item.get("text", "") if isinstance(item, dict) else str(item)
                for item in content
            )
        text = str(content or "").strip()
        if text.startswith("```"):
            text = text.split("\n", 1)[1] if "\n" in text else text
            text = text.rsplit("```", 1)[0].strip()
        data = json.loads(text)

        source_values = {item["source_key"]: item["value"] for item in sources}
        used_fields: set[str] = set()
        result: list[FieldMapping] = []
        for item in (data or {}).get("mappings", []):
            if not isinstance(item, dict):
                continue
            source_key = normalize_parameter_key(str(item.get("source_key", "")))
            target_key = normalize_parameter_key(str(item.get("target_field", "")))
            target_field = target_by_key.get(target_key)
            if source_key not in source_values or target_field is None:
                continue
            if target_field in used_fields:
                continue
            value = normalize_parameter_value(item.get("value", ""))
            source_value = normalize_parameter_value(source_values[source_key])
            if value != source_value:
                continue
            try:
                confidence = max(0.0, min(1.0, float(item.get("confidence", 0))))
            except (TypeError, ValueError):
                confidence = 0.0
            result.append(
                FieldMapping(
                    source_key=source_key,
                    target_field=target_field,
                    value=source_value,
                    reason=str(item.get("reason", "")).strip(),
                    confidence=confidence,
                )
            )
            used_fields.add(target_field)
        return result
