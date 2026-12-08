"""
大模型参数提取服务。

通过 OpenAI-compatible 端点调用视觉模型。Qwen 使用阿里云百炼，
DeepSeek 视觉模型使用后端 .env 中已有的 DEEPSEEK_API_KEY。
"""

import asyncio
import base64
import inspect
import json
import random
import re
import threading
import time
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Awaitable, Callable, Optional

from langchain_core.messages import AIMessage, BaseMessage, HumanMessage
from langchain_core.output_parsers import JsonOutputParser
from langchain_core.prompts import PromptTemplate
from langchain_openai import ChatOpenAI

from features.parameter_extraction.category_prompts import (
    CategoryScope,
    compose_category_prompt,
    extraction_prompt_signature,
)

from config import settings
from llm_config import (
    JSON_MODELS,
    JSON_SCHEMA_MODELS,
    get_model_provider,
    normalize_model,
)
from models.task import ExtractionMethod, Parameter, ParameterResult
from features.parameter_extraction.parameter_normalizer import (
    normalize_parameter_hierarchy,
    normalize_parameter_text,
    normalize_parameter_value,
)
from features.shared.parameter_path import parse_parameter_path

PROMPTS_DIR = Path(__file__).resolve().parent / "prompts"


def load_prompt_template(filename: str) -> str:
    """从 prompts 目录加载提示词模板。"""
    prompt_path = PROMPTS_DIR / filename
    if not prompt_path.exists():
        raise FileNotFoundError(f"提示词文件不存在: {prompt_path}")
    return prompt_path.read_text(encoding="utf-8")


class ParameterExtractionError(RuntimeError):
    """视觉模型请求或结果解析失败。"""


@dataclass(frozen=True)
class ModelOutputDiagnostics:
    """模型输出异常的可审计信息。"""

    finish_reason: str = ""
    response_length: int = 0
    last_chunk_metadata: dict[str, Any] | None = None
    response_tail: str = ""


class ModelOutputError(ParameterExtractionError):
    """携带模型响应诊断信息的提取异常。"""

    def __init__(self, message: str, diagnostics: ModelOutputDiagnostics):
        super().__init__(message)
        self.diagnostics = diagnostics


class EmptyModelOutputError(ModelOutputError):
    """流正常结束，但没有返回任何有效文本。"""


class InvalidJsonModelOutputError(ModelOutputError):
    """模型返回了非完整 JSON；必须重新请求原图，不能接受残缺结果。"""


class ParameterStructureError(ValueError):
    """模型输出的参数目录不满足四层结构。"""


class ParameterValueConflictError(ParameterStructureError):
    """同一图片对同一路径给出了多个不同参数值。"""

    def __init__(self, path: str, values: list[str]):
        self.path = path
        self.values = values
        candidates = "；".join(values)
        super().__init__(f"同一路径存在冲突值：{path}（候选值：{candidates}）")


@dataclass(frozen=True)
class ExtractionOutput:
    """AI/OCR 共用的逐图参数提取结果。"""

    parameters: list[Parameter]
    markdown: str | None = None
    requested_engine: str = "ai"
    actual_engine: str = "ai"
    fallback_reason: str | None = None
    diagnostics: dict[str, Any] | None = None
    diagnostic_files: dict[str, str] | None = None


@dataclass
class _RequestWindow:
    """单张图片跨网络重试与结构纠错共享的总等待窗口。"""

    deadline: float
    json_window_reset_used: bool = False


ImageProgressCallback = Callable[[int, int, str, str], Awaitable[None] | None]
RetryCallback = Callable[[int, int, float, Exception], Awaitable[None] | None]
RequestProgressCallback = Callable[[str, int, int, str], Awaitable[None] | None]


class ModelRequestGate:
    """可跨后台线程和事件循环共享的模型并发闸门与请求节流器。"""

    def __init__(self, limit: int):
        self.limit = max(1, limit)
        self._semaphore = threading.BoundedSemaphore(self.limit)
        self._pacing_lock = threading.Lock()
        self._next_start_monotonic = 0.0

    async def __aenter__(self) -> "ModelRequestGate":
        # 非阻塞轮询不会把 asyncio.Semaphore 绑定到某一个后台事件循环，
        # 也不会在协程取消后遗留一个已被工作线程占用的槽位。
        acquired = False
        try:
            while not self._semaphore.acquire(blocking=False):
                await asyncio.sleep(0.01)
            acquired = True

            # 限制的是“发起请求”的节奏，不是完成速度：并发上限仍由 semaphore
            # 保证。这样首批任务和恰好同时醒来的重试都会被稳定地错开。
            interval = max(
                0.0,
                float(settings.LLM_REQUEST_START_INTERVAL_MS) / 1000,
            )
            if interval:
                # 不能提前为所有等待协程预分配时间点：Windows 事件循环在繁忙
                # 时可能让某个协程错过自己的时间点，随后多个请求会紧挨着发起。
                # 每次醒来重新竞争并以“实际开始时刻”推进下一槽位，保证相邻
                # 的真实发起时间始终满足最小间隔。
                while True:
                    with self._pacing_lock:
                        now = time.monotonic()
                        wait_seconds = self._next_start_monotonic - now
                        if wait_seconds <= 0:
                            self._next_start_monotonic = now + interval
                            break
                    await asyncio.sleep(wait_seconds)
            return self
        except BaseException:
            if acquired:
                self._semaphore.release()
            raise

    async def __aexit__(self, *_exc_info: object) -> None:
        self._semaphore.release()


_MODEL_GATES: dict[str, ModelRequestGate] = {}
_MODEL_GATES_LOCK = threading.Lock()


def get_model_request_gate(model: str) -> ModelRequestGate:
    """按规范化模型 ID 获取进程内共享闸门。"""
    normalized = normalize_model(model)
    with _MODEL_GATES_LOCK:
        gate = _MODEL_GATES.get(normalized)
        if gate is None:
            gate = ModelRequestGate(settings.LLM_MAX_CONCURRENCY)
            _MODEL_GATES[normalized] = gate
        return gate


class ParameterExtractor:
    """从参数图中提取结构化产品参数。"""

    DEFAULT_PROMPT_FILE = "extract_parameters.md"
    MARKDOWN_PROMPT_FILE = "extract_parameters_markdown.md"

    def __init__(
        self,
        model: str = "qwen3.8-max",
        api_key: Optional[str] = None,
        base_url: Optional[str] = None,
        prompt_file: Optional[str] = None,
        enable_thinking: bool = False,
        temperature: float = 0.1,
        extraction_method: ExtractionMethod | str = ExtractionMethod.DIRECT_JSON,
    ):
        self.model = normalize_model(model)
        self.provider = get_model_provider(self.model)
        if self.provider == "deepseek":
            self.api_key = api_key or settings.DEEPSEEK_API_KEY
            self.base_url = base_url or settings.DEEPSEEK_BASE_URL
            if not self.api_key:
                raise ParameterExtractionError(
                    "DeepSeek 未配置：请在后端 .env 设置 DEEPSEEK_API_KEY"
                )
        else:
            self.api_key = api_key or settings.DASHSCOPE_API_KEY
            self.base_url = base_url or settings.DASHSCOPE_BASE_URL
        self.extraction_method = ExtractionMethod(extraction_method)
        self.prompt_file = prompt_file or (
            self.MARKDOWN_PROMPT_FILE
            if self.extraction_method == ExtractionMethod.MARKDOWN
            else self.DEFAULT_PROMPT_FILE
        )
        self.enable_thinking = enable_thinking
        self.temperature = temperature
        self._setup_chain()

    def _load_prompt_template(self) -> str:
        return load_prompt_template(self.prompt_file)

    def _setup_chain(self):
        self.parser = JsonOutputParser(pydantic_object=ParameterResult)
        template_format = "mustache" if self._uses_markdown() else "f-string"
        self.prompt = PromptTemplate.from_template(
            self._load_prompt_template(),
            template_format=template_format,
            partial_variables={
                "format_instructions": self.parser.get_format_instructions()
            },
        )

        # 支持 JSON Mode 的百炼模型直接约束图片提取输出；其余模型依赖提示词。
        llm_kwargs: dict[str, Any] = {
            "model": self.model,
            "api_key": self.api_key,
            "base_url": self.base_url,
            "temperature": self.temperature,
            "top_p": 0.95,
            "request_timeout": settings.DASHSCOPE_REQUEST_TIMEOUT,
            "max_retries": settings.DASHSCOPE_MAX_RETRIES,
        }
        if self.provider == "dashscope":
            llm_kwargs["default_headers"] = {
                "X-DashScope-Wait-Timeout": str(settings.DASHSCOPE_WAIT_TIMEOUT),
            }
        if self.enable_thinking:
            llm_kwargs["extra_body"] = {"enable_thinking": True}
        # 新增参数归类沿用 SDK 重试；图片提取单独管理重试，以便把重试与总等待
        # 时间实时反馈到任务进度。
        self.llm = ChatOpenAI(**llm_kwargs)
        image_llm_kwargs = {**llm_kwargs, "max_retries": 0}
        self.image_llm = ChatOpenAI(**image_llm_kwargs)
        self.json_llm = (
            self.image_llm.bind(response_format={"type": "json_object"})
            if self.model in JSON_MODELS
            else self.image_llm
        )

    def _uses_markdown(self) -> bool:
        """兼容未走构造函数的轻量测试实例。"""
        return getattr(
            self,
            "extraction_method",
            ExtractionMethod.DIRECT_JSON,
        ) == ExtractionMethod.MARKDOWN

    def _image_output_llm(self) -> Any:
        return self.image_llm if self._uses_markdown() else self.json_llm

    @staticmethod
    def _primary_assignment_response_format(
        primary_candidates: list[str],
    ) -> dict[str, Any]:
        """把现有一级目录作为 enum 注入新增参数归类 Schema。"""
        if not primary_candidates:
            raise ValueError("新增参数归类缺少一级候选项")
        return {
            "type": "json_schema",
            "json_schema": {
                "name": "additional_parameter_primary_assignment",
                "strict": True,
                "schema": {
                    "type": "object",
                    "properties": {
                        "assignments": {
                            "type": "array",
                            "items": {
                                "type": "object",
                                "properties": {
                                    "row_index": {"type": "integer", "minimum": 0},
                                    "一级": {
                                        "type": "string",
                                        "enum": primary_candidates,
                                    },
                                },
                                "required": ["row_index", "一级"],
                                "additionalProperties": False,
                            },
                        }
                    },
                    "required": ["assignments"],
                    "additionalProperties": False,
                },
            },
        }

    def reload_prompt(self):
        """重新加载提示词模板。"""
        self._setup_chain()

    def _build_image_data_uri(self, image_path: str) -> str:
        """把本地图片转为 data URI；远程路径原样作为 URL 传递。"""
        if image_path.startswith("file://"):
            image_path = image_path[7:]
        path = Path(image_path)
        if not path.exists():
            return image_path

        mime = {
            ".jpg": "image/jpeg",
            ".jpeg": "image/jpeg",
            ".png": "image/png",
            ".webp": "image/webp",
            ".bmp": "image/bmp",
        }.get(path.suffix.lower(), "image/jpeg")
        encoded = base64.b64encode(path.read_bytes()).decode("ascii")
        return f"data:{mime};base64,{encoded}"

    def prompt_signature(self, category: str, category_scope: CategoryScope = None) -> str:
        """当前图片实际可用提示词的版本，用于提取检查点失效。"""
        return extraction_prompt_signature(self.prompt_file, category, category_scope)

    def _build_message(
        self,
        image_path: str,
        category: str = "",
        category_scope: CategoryScope = None,
    ) -> HumanMessage:
        prompt_text = self.prompt.format(category=category.strip() or "未分类")
        prompt_text = compose_category_prompt(prompt_text, category_scope)
        return HumanMessage(
            content=[
                {"type": "text", "text": prompt_text},
                {
                    "type": "image_url",
                    "image_url": {"url": self._build_image_data_uri(image_path)},
                },
            ]
        )

    @staticmethod
    def _content_to_text(content: Any) -> str:
        """兼容字符串和新版多块 content 返回值。"""
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            return "".join(
                item.get("text", "") if isinstance(item, dict) else str(item)
                for item in content
            )
        return str(content or "")

    @classmethod
    def _response_diagnostics(
        cls,
        raw: Any,
        *,
        last_chunk_metadata: dict[str, Any] | None = None,
    ) -> ModelOutputDiagnostics:
        """提取结束原因、响应长度和尾部摘要，避免日志保存完整模型输出。"""
        content = raw.content if hasattr(raw, "content") else raw
        text = cls._content_to_text(content)
        metadata = last_chunk_metadata
        if metadata is None:
            candidate = getattr(raw, "response_metadata", None)
            metadata = dict(candidate) if isinstance(candidate, dict) else {}
        finish_reason = metadata.get("finish_reason") or metadata.get("finishReason") or ""
        return ModelOutputDiagnostics(
            finish_reason=str(finish_reason),
            response_length=len(text),
            last_chunk_metadata=metadata,
            response_tail=text[-500:].replace("\r", "\\r").replace("\n", "\\n"),
        )

    def _parse_result(self, raw: Any, category: str = "") -> list[Parameter]:
        content = raw.content if hasattr(raw, "content") else raw
        text = self._content_to_text(content).strip()
        # 少数兼容端点会返回 ```json ...```，在解析前安全去除围栏。
        if text.startswith("```"):
            text = text.split("\n", 1)[1] if "\n" in text else text
            text = text.rsplit("```", 1)[0].strip()
        data = json.loads(text)

        params: list[Parameter] = []
        structure_issues: list[str] = []
        for item in (data or {}).get("parameters", []):
            if not isinstance(item, dict):
                continue
            # 图片识别的所有文本在进入检查点和审核表前先统一格式，避免
            # 同一规格因全半角、括号或比较符两侧空格不同而产生多个写法。
            name = normalize_parameter_text(item.get("参数名称", ""))
            value = normalize_parameter_value(item.get("参数值", ""))
            if not name or not value:
                continue
            primary = normalize_parameter_hierarchy("一级", item.get("一级", ""))
            secondary = normalize_parameter_hierarchy("二级", item.get("二级", ""))
            if not primary or not secondary:
                if not primary and not secondary:
                    missing = "一级或二级"
                else:
                    missing = "一级" if not primary else "二级"
                structure_issues.append(f"参数“{name}”缺少{missing}")
                continue
            params.append(
                Parameter(
                    一级=primary,
                    二级=secondary,
                    参数名称=name,
                    参数值=value,
                    是否新增=False,
                    人工保留=True,
                )
            )
        if structure_issues:
            preview = "；".join(structure_issues[:8])
            remaining = len(structure_issues) - 8
            if remaining > 0:
                preview += f"；另有 {remaining} 条"
            raise ParameterStructureError(f"模型未返回完整四层结构：{preview}")
        self._raise_on_conflicting_parameter_values(params)
        return params

    @staticmethod
    def _raise_on_conflicting_parameter_values(parameters: list[Parameter]) -> None:
        """阻止同图同路径多值进入后续合并，并触发模型基于原图纠错。"""
        values_by_path: dict[tuple[str, str, str], list[str]] = {}
        for item in parameters:
            path = (item.一级, item.二级, item.参数名称)
            values = values_by_path.setdefault(path, [])
            if item.参数值 not in values:
                values.append(item.参数值)
        for (primary, secondary, name), values in values_by_path.items():
            if len(values) > 1:
                raise ParameterValueConflictError(
                    f"{primary}.{secondary}.{name}",
                    values,
                )

    @staticmethod
    def _strip_markdown_wrapper(text: str) -> str:
        """只移除空行和包裹整段输出的单个代码围栏。"""
        stripped = text.strip()
        if not stripped:
            return ""
        if stripped.startswith("```"):
            match = re.fullmatch(
                r"```(?:markdown|md)?[ \t]*\r?\n([\s\S]*?)\r?\n```",
                stripped,
                flags=re.IGNORECASE,
            )
            if not match:
                raise ParameterStructureError("Markdown 代码围栏未完整包裹全部输出")
            stripped = match.group(1).strip()
            if "```" in stripped:
                raise ParameterStructureError("Markdown 输出包含额外代码围栏")
        elif "```" in stripped:
            raise ParameterStructureError("Markdown 输出包含未包裹的代码围栏")
        return stripped

    def _parse_markdown_result(self, raw: Any) -> list[Parameter]:
        """严格解析一级.二级.参数名称:参数值逐行格式。"""
        content = raw.content if hasattr(raw, "content") else raw
        text = self._strip_markdown_wrapper(self._content_to_text(content))
        if not text:
            return []

        parameters: list[Parameter] = []
        issues: list[str] = []
        for line_number, raw_line in enumerate(text.splitlines(), start=1):
            line = raw_line.strip()
            if not line:
                continue
            if ":" not in line:
                issues.append(f"第 {line_number} 行缺少英文冒号")
                continue
            path, raw_value = line.split(":", 1)
            try:
                parts = parse_parameter_path(path)
            except ValueError as error:
                issues.append(f"第 {line_number} 行路径格式错误：{error}")
                continue
            if len(parts) != 3:
                issues.append(
                    f"第 {line_number} 行必须包含一级、二级和参数名称；"
                    "字段名称中的点号请写成 \\."
                )
                continue
            primary, secondary, name = parts
            if raw_value.lstrip().startswith("{"):
                try:
                    self._validate_markdown_table_value(raw_value)
                except ParameterStructureError as error:
                    issues.append(f"第 {line_number} 行表格格式错误：{error}")
                    continue
            value = normalize_parameter_value(raw_value)
            missing = [
                label
                for label, item in (
                    ("一级", primary),
                    ("二级", secondary),
                    ("参数名称", name),
                    ("参数值", value),
                )
                if not item
            ]
            if missing:
                issues.append(f"第 {line_number} 行缺少{'、'.join(missing)}")
                continue
            parameters.append(
                Parameter(
                    一级=primary,
                    二级=secondary,
                    参数名称=name,
                    参数值=value,
                    是否新增=False,
                    人工保留=True,
                )
            )
        if issues:
            preview = "；".join(issues[:8])
            if len(issues) > 8:
                preview += f"；另有 {len(issues) - 8} 条"
            raise ParameterStructureError(f"Markdown 参数行格式错误：{preview}")
        self._raise_on_conflicting_parameter_values(parameters)
        return parameters

    @staticmethod
    def _validate_markdown_table_value(raw_value: str) -> None:
        """在归一化前校验表格 JSON，避免丢失空白单元格的列位置。"""
        try:
            table = json.loads(raw_value)
        except json.JSONDecodeError as error:
            raise ParameterStructureError("参数值以 { 开头时必须是合法的表格 JSON") from error
        if not isinstance(table, dict) or table.get("type") != "table":
            raise ParameterStructureError("JSON 参数值必须是 type=table 的表格")
        rows = table.get("rows")
        if not isinstance(rows, list) or not rows or not isinstance(rows[0], list) or not rows[0]:
            raise ParameterStructureError("rows 必须是非空二维数组")
        width = len(rows[0])
        if any(not isinstance(row, list) or len(row) != width for row in rows):
            raise ParameterStructureError("rows 每行列数必须相同，空白单元格用 \"\" 补齐")
        if any(not isinstance(cell, str) for row in rows for cell in row):
            raise ParameterStructureError("rows 的每个单元格必须是字符串")

    @staticmethod
    def _build_conflict_repair_prompt(error: ParameterValueConflictError) -> str:
        """生成适用于任意参数路径和值冲突的视觉复核指令。"""
        candidates = "\n".join(f"- {value}" for value in error.values)
        return f"""上一次识别中，同一完整路径出现了多个不同的候选参数值，无法同时保留：
路径：{error.path}
候选值：
{candidates}

请重新查看原图并返回全部参数。处理冲突时必须遵守：
1. 仅保留能在原图中直接找到“参数名称 + 完整数值”文字证据的一条记录；不得依据产品类型、历史规格、常识或相似图片猜测。
2. 示意图、引线、箭头、局部数字、尺寸辅助标注只能用于核对，不能独立推导、补全或替换参数值；若存在明确文字规格行，以该文字行的完整值为准。
3. 若原图明确使用不同参数名称区分多个值（例如“机身尺寸”和“含挂耳尺寸”），可分别输出，但必须保留原图中的不同参数名称；不得把它们都写成同一路径。
4. 若无法确认某个候选值的完整文字证据，宁可省略该参数，也不得保留猜测值。
5. 每个“一级.二级.参数名称”最多输出一条记录，且不得改动其他已确认参数。
"""

    @staticmethod
    def _build_structure_repair_messages(
        original_message: HumanMessage,
        raw: Any,
        error: ParameterStructureError,
    ) -> list[BaseMessage]:
        """让模型结合原图纠正目录，而不是由后端猜测或静默补值。"""
        content = raw.content if hasattr(raw, "content") else raw
        previous_json = ParameterExtractor._content_to_text(content).strip()
        if isinstance(error, ParameterValueConflictError):
            repair_prompt = ParameterExtractor._build_conflict_repair_prompt(error) + "\n最终只输出合法 JSON object。"
            return [
                original_message,
                AIMessage(content=previous_json),
                HumanMessage(content=repair_prompt),
            ]

        repair_prompt = f"""上一次 JSON 未通过四层目录校验：{error}

请重新审阅原图并返回完整的 parameters JSON，不要只机械填补空字符串：
1. 页面字号最大、黑色粗体主标题作为一级；遇到后续同等级黑色主标题时切换一级。
2. 蓝色粗体或明显的分区标题作为二级。
3. 每个普通参数继承它上方最近出现的一级和二级；“名称、型号、尺寸”等参数名称不能作为目录。
   不添加图片中没有的一级、二级标题；只有一个有效标题时一级、二级均使用该标题，缺少二级时二级重复当前一级。例如技术参数.技术参数.品牌。出现真实二级后使用真实二级，完全没有可确认标题时不猜分类。
4. 保留上次已正确识别的参数名称、参数值和图片顺序，只纠正有问题的目录或其他明确识别错误。
5. 输出前逐条检查一级、二级、参数名称、参数值均为非空字符串；仅输出合法 JSON object。
"""
        return [
            original_message,
            AIMessage(content=previous_json),
            HumanMessage(content=repair_prompt),
        ]

    @staticmethod
    def _build_markdown_repair_messages(
        original_message: HumanMessage,
        raw: Any,
        error: ParameterStructureError,
    ) -> list[BaseMessage]:
        previous_text = ParameterExtractor._content_to_text(
            raw.content if hasattr(raw, "content") else raw
        ).strip()
        if isinstance(error, ParameterValueConflictError):
            repair_prompt = ParameterExtractor._build_conflict_repair_prompt(error) + (
                "\n每个参数单独一行，严格使用“一级.二级.参数名称:参数值”；"
                "层级名称中的英文句点必须写成“\\.”；"
                "只输出参数行，不输出解释、独立标题、Markdown 表格、外层 JSON 或代码块。"
            )
            return [
                original_message,
                AIMessage(content=previous_text),
                HumanMessage(content=repair_prompt),
            ]

        return [
            original_message,
            AIMessage(content=previous_text),
            HumanMessage(content=(
                f"上一次 Markdown 未通过程序校验：{error}\n"
                "请重新审阅原图并返回全部参数。每个参数单独一行，严格使用"
                "“一级.二级.参数名称:参数值”；四项均不得为空。"
                "不添加图片中没有的一级、二级标题；只有一个有效标题时一级、二级均使用该标题，"
                "缺少二级时二级重复当前一级。例如技术参数.技术参数.品牌:博扬。"
                "出现真实二级后使用真实二级，完全没有可确认标题时不猜分类。"
                "层级名称中的英文句点必须写成“\\.”。"
                "表格参数值继续使用单行 JSON，同一张表每行列数必须相同，空白单元格用 \"\" 补齐。"
                "只输出参数行，不输出解释、独立标题、Markdown 表格、外层 JSON 或代码块。"
                "如果原图没有任何可确认参数，返回空内容。"
            )),
        ]

    @staticmethod
    def _normalize_primary(value: Any) -> str:
        text = unicodedata.normalize("NFKC", str(value or ""))
        return " ".join(text.split())

    async def classify_additional_parameters(
        self,
        add_field_params: list[dict],
        extracted_params: list[Parameter],
    ) -> list[dict]:
        """将新增参数的一级限制到识图结果已有目录，并保留原始其他字段。"""
        rows = [dict(row) for row in add_field_params]
        if not rows:
            return rows

        primary_candidates: list[str] = []
        canonical_by_key: dict[str, str] = {}
        hierarchy: dict[str, list[str]] = {}
        for parameter in extracted_params:
            primary = self._normalize_primary(parameter.一级)
            secondary = self._normalize_primary(parameter.二级)
            key = primary.casefold()
            if not primary:
                continue
            if key in canonical_by_key:
                canonical = canonical_by_key[key]
                if secondary and secondary not in hierarchy[canonical]:
                    hierarchy[canonical].append(secondary)
                continue
            canonical_by_key[key] = primary
            primary_candidates.append(primary)
            hierarchy[primary] = [secondary] if secondary else []

        if not primary_candidates:
            raise ParameterExtractionError("识图结果中没有可供新增参数归类的一级候选项")

        unresolved: list[dict[str, Any]] = []
        for row_index, row in enumerate(rows):
            supplied = self._normalize_primary(row.get("一级"))
            canonical = canonical_by_key.get(supplied.casefold()) if supplied else None
            if canonical:
                row["一级"] = canonical
                continue
            unresolved.append({
                "row_index": row_index,
                "二级": self._normalize_primary(row.get("二级")),
                "参数名称": self._normalize_primary(row.get("参数名称")),
                "参数值": str(row.get("参数值") or "").strip(),
            })

        if not unresolved:
            return rows
        if self.model not in JSON_SCHEMA_MODELS:
            raise ParameterExtractionError(
                f"模型 {self.model} 不支持新增参数一级候选项的 JSON Schema 归类"
            )

        prompt = (
            "请把以下新增参数归入最匹配的现有一级目录。"
            "一级只能从给定候选项选择，不得创建新目录。"
            "请结合现有一级与二级目录结构、参数名称和参数值判断。"
            "仅返回 JSON object，不要 Markdown。\n\n"
            f"现有目录结构：{json.dumps(hierarchy, ensure_ascii=False)}\n"
            f"待归类参数：{json.dumps(unresolved, ensure_ascii=False)}"
        )
        response_format = self._primary_assignment_response_format(primary_candidates)
        schema_llm = self.llm.bind(response_format=response_format)
        original_message = HumanMessage(content=prompt)
        messages: list[BaseMessage] = [original_message]
        structure_max_retries = max(
            0,
            int(settings.DASHSCOPE_STRUCTURE_MAX_RETRIES),
        )
        last_error: Exception | None = None

        for structure_attempt in range(structure_max_retries + 1):
            response_text = ""
            try:
                result = await schema_llm.ainvoke(messages)
                content = result.content if hasattr(result, "content") else result
                response_text = self._content_to_text(content).strip()
                data = json.loads(response_text)
                assignments = data.get("assignments", []) if isinstance(data, dict) else []
                expected_indexes = {item["row_index"] for item in unresolved}
                validated_assignments: dict[int, str] = {}
                for assignment in assignments:
                    if not isinstance(assignment, dict):
                        raise ValueError("新增参数一级归类结果包含无效记录")
                    row_index = assignment.get("row_index")
                    primary = self._normalize_primary(assignment.get("一级"))
                    if (
                        type(row_index) is not int
                        or row_index not in expected_indexes
                        or row_index in validated_assignments
                    ):
                        raise ValueError(f"新增参数一级归类返回无效行号: {row_index}")
                    canonical = canonical_by_key.get(primary.casefold())
                    if not canonical:
                        raise ValueError(f"新增参数一级不在候选项中: {primary}")
                    validated_assignments[row_index] = canonical
                missing = expected_indexes - validated_assignments.keys()
                if missing:
                    raise ValueError(f"新增参数一级归类缺少行: {sorted(missing)}")
                for row_index, canonical in validated_assignments.items():
                    rows[row_index]["一级"] = canonical
                return rows
            except (json.JSONDecodeError, TypeError, ValueError) as error:
                last_error = error
                if structure_attempt >= structure_max_retries:
                    break
                messages = [
                    original_message,
                    AIMessage(content=response_text or "{}"),
                    HumanMessage(content=(
                        f"上一次 JSON Schema 结果校验失败：{error}\n"
                        "请重新返回全部待归类行。不得遗漏、重复或增加行号，"
                        "一级必须从 Schema enum 候选项中选择；仅输出 JSON object。"
                    )),
                ]
            except Exception as error:
                raise ParameterExtractionError(
                    f"新增参数一级归类请求失败：{error}"
                ) from error

        raise ParameterExtractionError(
            f"新增参数一级归类失败：{last_error}"
        ) from last_error

    @staticmethod
    async def _notify(callback: Callable[..., Awaitable[None] | None], *args: Any) -> None:
        result = callback(*args)
        if inspect.isawaitable(result):
            await result

    @staticmethod
    def _is_retryable_request_error(error: Exception) -> bool:
        """只对网络、限流和服务端暂时性故障重试。"""
        if isinstance(error, EmptyModelOutputError):
            return True
        if isinstance(error, (TimeoutError, OSError)):
            return True
        status_code = getattr(error, "status_code", None)
        response = getattr(error, "response", None)
        if status_code is None and response is not None:
            status_code = getattr(response, "status_code", None)
        if status_code in {408, 409, 429, 500, 502, 503, 504}:
            return True
        name = type(error).__name__.casefold()
        return any(token in name for token in ("timeout", "connection", "ratelimit", "internalserver", "serviceunavailable"))

    @staticmethod
    def _is_json_generation_abort(error: Exception) -> bool:
        """识别百炼在 JSON Mode 生成阶段中止的可恢复服务端异常。"""
        message = str(error)
        return (
            "InternalError.Algo.InvalidParameter" in message
            and "Model output became abnormal while generating a JSON response"
            in message
            and "response_format" in message
        )

    @staticmethod
    def _retry_delay(attempt: int, remaining: float) -> float:
        """带抖动的指数退避，且绝不超过当前图片的总等待窗口。"""
        exponential_ceiling = min(
            float(2 ** (attempt - 1)),
            float(settings.DASHSCOPE_RETRY_BACKOFF_MAX),
            max(0.0, remaining),
        )
        if exponential_ceiling <= 0:
            return 0.0
        configured_floor = max(0.0, float(settings.DASHSCOPE_RETRY_JITTER_MIN))
        # 当最小抖动高于早期指数窗口时，直接在配置的最小值和退避上限间
        # 取随机数。例如 5 秒最小抖动、8 秒上限时，每次都会落在 5~8 秒，
        # 仍能打散同批重试，而不是在 1/2/4 秒处重新同步。
        if configured_floor > exponential_ceiling:
            ceiling = min(
                max(0.0, remaining),
                float(settings.DASHSCOPE_RETRY_BACKOFF_MAX),
            )
        else:
            ceiling = exponential_ceiling
        if ceiling <= 0:
            return 0.0
        floor = min(ceiling, configured_floor)
        return random.uniform(floor, ceiling)

    async def _invoke_image_stream(
        self,
        messages: list[BaseMessage],
        deadline: float,
    ) -> Any:
        """接收 JSON Mode 流式响应。

        ``DASHSCOPE_REQUEST_TIMEOUT`` 只约束首个非空内容分片；一旦模型开始
        输出，单次请求的时间限制立即解除，仍由调用方传入的总窗口兜底。
        """
        stream = self._image_output_llm().astream(messages)
        first_content_deadline = min(
            deadline,
            time.monotonic() + max(1, int(settings.DASHSCOPE_REQUEST_TIMEOUT)),
        )
        first_content_received = False
        combined: Any = None
        last_chunk_metadata: dict[str, Any] = {}
        try:
            while True:
                remaining_total = deadline - time.monotonic()
                if remaining_total <= 0:
                    raise asyncio.TimeoutError("模型流式响应超过单张图片总等待上限")
                wait_timeout = remaining_total
                if not first_content_received:
                    wait_timeout = min(
                        wait_timeout,
                        first_content_deadline - time.monotonic(),
                    )
                    if wait_timeout <= 0:
                        raise asyncio.TimeoutError("等待模型首个有效输出分片超时")
                try:
                    chunk = await asyncio.wait_for(anext(stream), timeout=wait_timeout)
                except StopAsyncIteration:
                    break
                combined = chunk if combined is None else combined + chunk
                chunk_metadata = getattr(chunk, "response_metadata", None)
                if isinstance(chunk_metadata, dict):
                    last_chunk_metadata = dict(chunk_metadata)
                if self._content_to_text(getattr(chunk, "content", chunk)).strip():
                    first_content_received = True
            if not first_content_received:
                diagnostics = self._response_diagnostics(
                    combined,
                    last_chunk_metadata=last_chunk_metadata,
                )
                if (
                    self._uses_markdown()
                    and combined is not None
                    and diagnostics.finish_reason.casefold() in {"stop", "end_turn"}
                ):
                    return combined
                raise EmptyModelOutputError(
                    "模型流式响应未返回有效内容",
                    diagnostics,
                )
            return combined
        finally:
            close_stream = getattr(stream, "aclose", None)
            if close_stream is not None:
                result = close_stream()
                if inspect.isawaitable(result):
                    await result

    async def _invoke_image_with_retries(
        self,
        messages: list[BaseMessage],
        image_name: str,
        on_retry: Optional[RetryCallback],
        request_window: _RequestWindow | None = None,
        on_request: Optional[RequestProgressCallback] = None,
    ) -> Any:
        """在单张图片的总等待窗口内显式重试，从而可向调用方报告每次重试。"""
        total_timeout = max(1, int(settings.DASHSCOPE_TOTAL_TIMEOUT))
        max_retries = max(0, int(settings.DASHSCOPE_MAX_RETRIES))
        max_attempts = max_retries + 1
        max_json_generation_retries = max(
            0,
            int(settings.DASHSCOPE_JSON_GENERATION_MAX_RETRIES),
        )
        if request_window is None:
            request_window = _RequestWindow(time.monotonic() + total_timeout)
        last_error: Exception | None = None
        json_generation_retries = 0

        for attempt in range(1, max_attempts + 1):
            remaining = request_window.deadline - time.monotonic()
            if remaining <= 0:
                raise ParameterExtractionError(
                    f"图片 {image_name} 提取总等待超时（上限 {total_timeout} 秒，已尝试 {attempt - 1} 次）"
                ) from last_error
            try:
                queued_at = time.monotonic()
                async with get_model_request_gate(self.model):
                    request_started = time.monotonic()
                    # 同模型任务在门控队列中的等待不属于本张图的模型响应超时。
                    request_window.deadline += request_started - queued_at
                    if on_request:
                        await self._notify(
                            on_request,
                            "started",
                            attempt,
                            max_attempts,
                            f"第 {attempt}/{max_attempts} 次模型请求已发送",
                        )
                    try:
                        result = await self._invoke_image_stream(
                            messages,
                            request_window.deadline,
                        )
                    except BaseException as request_error:
                        if on_request:
                            await self._notify(
                                on_request,
                                "failed",
                                attempt,
                                max_attempts,
                                (
                                    f"第 {attempt}/{max_attempts} 次模型请求失败"
                                    f"（{time.monotonic() - request_started:.1f} 秒）：{request_error}"
                                ),
                            )
                        raise
                    if on_request:
                        await self._notify(
                            on_request,
                            "completed",
                            attempt,
                            max_attempts,
                            (
                                f"第 {attempt}/{max_attempts} 次模型请求完成"
                                f"（{time.monotonic() - request_started:.1f} 秒）"
                            ),
                        )
                    return result
            except asyncio.TimeoutError as error:
                last_error = error if str(error) else TimeoutError(
                    f"第 {attempt} 次请求超过 {min(float(settings.DASHSCOPE_REQUEST_TIMEOUT), remaining):.0f} 秒"
                )
            except Exception as error:
                last_error = error

            is_json_generation_abort = self._is_json_generation_abort(last_error)
            if is_json_generation_abort and not request_window.json_window_reset_used:
                # 服务端已经明确说明 JSON 生成被中止；仅首次给予新的总窗口，
                # 避免同一异常反复出现时单张图片无限等待。
                request_window.json_window_reset_used = True
                request_window.deadline = time.monotonic() + total_timeout

            # JSON Mode 的这类服务端生成中止最多单独重试指定次数；首次请求
            # 不计入次数。因此设为 3 时，最多会发起 1 次初始请求 + 3 次重试。
            if (
                is_json_generation_abort
                and json_generation_retries >= max_json_generation_retries
            ):
                raise last_error
            if (
                not (self._is_retryable_request_error(last_error) or is_json_generation_abort)
                or attempt >= max_attempts
            ):
                raise last_error
            if is_json_generation_abort:
                json_generation_retries += 1

            remaining = request_window.deadline - time.monotonic()
            if remaining <= 0:
                raise ParameterExtractionError(
                    f"图片 {image_name} 提取总等待超时（上限 {total_timeout} 秒，已尝试 {attempt} 次）"
                ) from last_error
            delay = self._retry_delay(attempt, remaining)
            if on_retry:
                await self._notify(on_retry, attempt, max_attempts, delay, last_error)
            await asyncio.sleep(delay)

        raise ParameterExtractionError(f"图片 {image_name} 模型请求未返回结果") from last_error

    async def extract_many(
        self,
        targets: list[tuple[str, str]],
        *,
        category_scopes: list[CategoryScope] | None = None,
        max_concurrency: int = 5,
        return_exceptions: bool = False,
        on_progress: Optional[ImageProgressCallback] = None,
        include_raw: bool = False,
    ) -> list[list[Parameter] | ExtractionOutput | BaseException]:
        """按输入顺序并发提取长图，可选择逐项返回异常。"""
        if max_concurrency < 1:
            raise ValueError("模型最大并发数必须大于等于 1")
        if category_scopes is not None and len(category_scopes) != len(targets):
            raise ValueError("图片品类作用域数量与提取图片数量不一致")
        if not targets:
            return []

        semaphore = asyncio.Semaphore(
            min(max_concurrency, settings.LLM_MAX_CONCURRENCY)
        )

        total = len(targets)

        async def extract_one(
            index: int,
            image_path: str,
            category: str,
            category_scope: CategoryScope,
        ) -> list[Parameter] | ExtractionOutput:
            async with semaphore:
                if on_progress:
                    await self._notify(on_progress, index, total, "started", "模型请求已发送")
                try:
                    if on_progress:
                        extract_kwargs: dict[str, Any] = {
                            "category": category,
                            "on_retry": lambda attempt, max_attempts, delay, error: self._notify(
                                on_progress,
                                index,
                                total,
                                "retry",
                                (
                                    f"结构校验失败，正在第 {attempt}/{max_attempts} 次自动纠错：{error}"
                                    if isinstance(error, ParameterStructureError)
                                    else f"第 {attempt}/{max_attempts} 次请求失败，{delay:.0f} 秒后重试：{error}"
                                ),
                            ),
                            "on_request": lambda phase, attempt, max_attempts, detail: self._notify(
                                on_progress,
                                index,
                                total,
                                f"llm_request_{phase}",
                                detail,
                            ),
                        }
                        if include_raw:
                            extract_kwargs["include_raw"] = True
                        if category_scope is not None:
                            extract_kwargs["category_scope"] = category_scope
                        result = await self.extract(image_path, **extract_kwargs)
                    else:
                        extract_kwargs = {"category": category}
                        if include_raw:
                            extract_kwargs["include_raw"] = True
                        if category_scope is not None:
                            extract_kwargs["category_scope"] = category_scope
                        result = await self.extract(image_path, **extract_kwargs)
                except asyncio.CancelledError:
                    raise
                except Exception as error:
                    if on_progress:
                        await self._notify(on_progress, index, total, "failed", str(error))
                    raise
                if on_progress:
                    await self._notify(on_progress, index, total, "completed", "提取完成")
                return result

        tasks = [
            asyncio.create_task(extract_one(
                index, image_path, category,
                category_scopes[index] if category_scopes is not None else None,
            ))
            for index, (image_path, category) in enumerate(targets)
        ]
        if return_exceptions:
            return await asyncio.gather(*tasks, return_exceptions=True)
        try:
            # asyncio.gather 保持输入顺序，便于结果和原长图稳定对应。
            return await asyncio.gather(*tasks)
        except BaseException:
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            raise

    async def extract(
        self,
        image_path: str,
        category: str = "",
        on_retry: Optional[RetryCallback] = None,
        on_request: Optional[RequestProgressCallback] = None,
        include_raw: bool = False,
        category_scope: CategoryScope = None,
    ) -> list[Parameter] | ExtractionOutput:
        """异步提取参数；请求或解析失败时明确终止当前任务。"""
        try:
            original_message = (
                self._build_message(image_path, category, category_scope)
                if category_scope is not None
                else self._build_message(image_path, category)
            )
            messages: list[BaseMessage] = [original_message]
            total_timeout = max(1, int(settings.DASHSCOPE_TOTAL_TIMEOUT))
            request_window = _RequestWindow(time.monotonic() + total_timeout)
            structure_max_retries = max(
                0,
                int(settings.DASHSCOPE_STRUCTURE_MAX_RETRIES),
            )
            invalid_json_max_retries = max(
                0,
                int(settings.DASHSCOPE_INVALID_JSON_MAX_RETRIES),
            )
            structure_attempt = 0
            invalid_json_retries = 0

            while True:
                result = await self._invoke_image_with_retries(
                    messages,
                    Path(image_path).name,
                    on_retry,
                    request_window,
                    on_request,
                )
                try:
                    parameters = (
                        self._parse_markdown_result(result)
                        if self._uses_markdown()
                        else self._parse_result(result, category)
                    )
                    if include_raw:
                        raw_markdown = (
                            self._content_to_text(
                                result.content if hasattr(result, "content") else result
                            )
                            if self._uses_markdown()
                            else None
                        )
                        return ExtractionOutput(parameters, raw_markdown)
                    return parameters
                except json.JSONDecodeError as error:
                    diagnostics = self._response_diagnostics(result)
                    invalid_output = InvalidJsonModelOutputError(
                        (
                            "模型返回的 JSON 不完整或无效"
                            f"（{error.msg}，第 {error.lineno} 行第 {error.colno} 列）"
                        ),
                        diagnostics,
                    )
                    if invalid_json_retries >= invalid_json_max_retries:
                        raise invalid_output from error

                    remaining = request_window.deadline - time.monotonic()
                    if remaining <= 0:
                        raise ParameterExtractionError(
                            f"图片 {Path(image_path).name} 提取总等待超时（上限 {total_timeout} 秒）"
                        ) from error
                    invalid_json_retries += 1
                    delay = self._retry_delay(invalid_json_retries, remaining)
                    if on_retry:
                        await self._notify(
                            on_retry,
                            invalid_json_retries,
                            invalid_json_max_retries,
                            delay,
                            invalid_output,
                        )
                    # 截断内容不能作为纠错依据；重新发送原图和原始提示词。
                    messages = [original_message]
                    await asyncio.sleep(delay)
                except ParameterStructureError as error:
                    if structure_attempt >= structure_max_retries:
                        raise
                    structure_attempt += 1
                    if on_retry:
                        await self._notify(
                            on_retry,
                            structure_attempt,
                            structure_max_retries,
                            0.0,
                            error,
                        )
                    messages = (
                        self._build_markdown_repair_messages(
                            original_message,
                            result,
                            error,
                        )
                        if self._uses_markdown()
                        else self._build_structure_repair_messages(
                            original_message,
                            result,
                            error,
                        )
                    )

        except ParameterExtractionError:
            raise
        except Exception as error:
            raise ParameterExtractionError(
                f"参数提取失败（模型 {self.model}，图片 {Path(image_path).name}）：{error}"
            ) from error

    def extract_sync(
        self, image_path: str, category: str = "", category_scope: CategoryScope = None,
    ) -> list[Parameter]:
        """同步提取参数。"""
        try:
            result = self._image_output_llm().invoke(
                [self._build_message(image_path, category, category_scope)]
            )
            return (
                self._parse_markdown_result(result)
                if self._uses_markdown()
                else self._parse_result(result, category)
            )
        except Exception as error:
            raise ParameterExtractionError(
                f"参数提取失败（模型 {self.model}，图片 {Path(image_path).name}）：{error}"
            ) from error
