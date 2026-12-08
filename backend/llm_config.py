"""大模型配置与可用模型目录。"""

from typing import Any


MODEL_OPTIONS: list[dict[str, Any]] = [
    {
        "id": "deepseek-v4-flash-vision-exp",
        "name": "DeepSeek V4 Flash Vision（实验版）",
        "description": "DeepSeek 新视觉模型，适合快速识别参数图；使用后端 .env 中的 DEEPSEEK_API_KEY",
        "provider": "deepseek",
        "vision": True,
        "recommended": False,
        "supports_thinking": False,
    },
    {
        "id": "qwen3.8-max",
        "name": "Qwen3.8 Max",
        "description": "旗舰视觉模型，适合复杂参数图识别（1M 上下文、支持结构化输出）",
        "provider": "dashscope",
        "vision": True,
        "recommended": True,
        "supports_thinking": True,
    },
    {
        "id": "qwen3.7-plus",
        "name": "Qwen3.7 Plus",
        "description": "高性价比视觉模型，支持图片理解和结构化输出",
        "provider": "dashscope",
        "vision": True,
        "recommended": False,
        "supports_thinking": True,
    },
    {
        "id": "qwen3.8-flash",
        "name": "Qwen3.8 Flash",
        "description": "视觉参数提取对比模型，支持图片理解与结构化输出",
        "provider": "dashscope",
        "vision": True,
        "recommended": False,
        "supports_thinking": True,
    },
    {
        "id": "qwen3.7-flash",
        "name": "Qwen3.7 Flash",
        "description": "低延迟视觉模型，支持图片理解和结构化输出",
        "provider": "dashscope",
        "vision": True,
        "recommended": False,
        "supports_thinking": True,
    },
    {
        "id": "qwen3-vl-plus",
        "name": "Qwen3 VL Plus",
        "description": "新一代视觉语言模型，支持图片理解、流式输出和 JSON Mode",
        "provider": "dashscope",
        "vision": True,
        "recommended": False,
        "supports_thinking": True,
    },
    {
        "id": "qwen-vl-max",
        "name": "Qwen VL Max",
        "description": "经典视觉模型，适合图片理解",
        "provider": "dashscope",
        "vision": True,
        "recommended": False,
        "supports_thinking": False,
    },
]

MODEL_IDS = {item["id"] for item in MODEL_OPTIONS}
JSON_MODELS = {
    "qwen3.8-max",
    "qwen3.8-flash",
    "qwen3.7-plus",
    "qwen3.7-flash",
    "qwen3-vl-plus",
}
SCHEMA_MODEL_OPTIONS: list[dict[str, Any]] = [
    {
        "id": "qwen3.8-max",
        "name": "Qwen3.8 Max",
        "description": "旗舰模型，适合复杂的新增参数一级目录归类",
        "vision": True,
        "recommended": False,
        "supports_thinking": True,
    },
    {
        "id": "qwen3.7-plus",
        "name": "Qwen3.7 Plus",
        "description": "能力与成本均衡，支持严格 JSON Schema 输出",
        "vision": True,
        "recommended": True,
        "supports_thinking": True,
    },
    {
        "id": "qwen3.8-flash",
        "name": "Qwen3.8 Flash",
        "description": "视觉与结构化输出对比模型",
        "vision": True,
        "recommended": False,
        "supports_thinking": True,
    },
    {
        "id": "qwen3.7-flash",
        "name": "Qwen3.7 Flash",
        "description": "低延迟、低成本，支持严格 JSON Schema 输出",
        "vision": True,
        "recommended": False,
        "supports_thinking": True,
    },
]
JSON_SCHEMA_MODELS = {item["id"] for item in SCHEMA_MODEL_OPTIONS}
DEFAULT_SCHEMA_MODEL = "qwen3.8-max"

MERGE_MODEL_OPTIONS: list[dict[str, Any]] = [
    {
        "id": "deepseek-v4-pro",
        "name": "DeepSeek V4 Pro",
        "description": "默认合并模型，开启思考模式并以高强度推理判断同义字段",
        "provider": "deepseek",
        "context_window": 1_048_576,
        "recommended": True,
        "supports_thinking": True,
    },
    {
        "id": "qwen3.8-max",
        "name": "Qwen3.8 Max",
        "description": "可选合并模型，复用百炼 OpenAI-compatible 接口",
        "provider": "dashscope",
        "context_window": 1_000_000,
        "recommended": False,
        "supports_thinking": True,
    },
]
MERGE_MODEL_IDS = {item["id"] for item in MERGE_MODEL_OPTIONS}


def get_model_provider(model: str) -> str:
    """返回视觉模型所属的 OpenAI-compatible 服务商。"""
    normalized = normalize_model(model)
    option = next(item for item in MODEL_OPTIONS if item["id"] == normalized)
    return str(option.get("provider", "dashscope"))


def normalize_model(model: str | None) -> str:
    """兼容旧配置中的模型名，并返回官方 Model ID。"""
    aliases = {
        "qwen-3.8-max": "qwen3.8-max",
        "qwen-max": "qwen3.8-max",
        "qwen-plus": "qwen3.7-plus",
    }
    normalized = aliases.get((model or "").strip(), (model or "").strip())
    return normalized if normalized in MODEL_IDS else "qwen3.8-max"


def normalize_schema_model(model: str | None) -> str:
    """规范化新增参数归类模型，并拒绝不支持 JSON Schema 的模型。"""
    aliases = {
        "qwen-3.8-max": "qwen3.8-max",
        "qwen-max": "qwen3.8-max",
        "qwen-plus": "qwen3.7-plus",
    }
    normalized = aliases.get((model or "").strip(), (model or "").strip())
    if normalized not in JSON_SCHEMA_MODELS:
        supported = "、".join(item["id"] for item in SCHEMA_MODEL_OPTIONS)
        raise ValueError(f"新增参数归类模型必须支持 JSON Schema，可选模型：{supported}")
    return normalized


def normalize_merge_model(model: str | None) -> str:
    """规范化 Markdown 合并模型；未知值不做静默降级。"""
    aliases = {
        "deepseek-v4pro": "deepseek-v4-pro",
        "deepseek-v4-pro-thinking": "deepseek-v4-pro",
        "qwen-3.8-max": "qwen3.8-max",
    }
    normalized = aliases.get((model or "").strip(), (model or "").strip())
    if normalized not in MERGE_MODEL_IDS:
        supported = "、".join(item["id"] for item in MERGE_MODEL_OPTIONS)
        raise ValueError(f"Markdown 合并模型不可用，可选模型：{supported}")
    return normalized


def model_supports_thinking(model: str, *, stage: str) -> bool:
    """返回某阶段可用模型是否支持可开关的深度思考。"""
    options = MERGE_MODEL_OPTIONS if stage == "merge" else MODEL_OPTIONS
    return bool(next(
        (item.get("supports_thinking", False) for item in options if item["id"] == model),
        False,
    ))
