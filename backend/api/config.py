"""
配置管理 API
"""
from fastapi import APIRouter, HTTPException
import json
from datetime import datetime, timezone

from models.task import (
    ConfigResponse, ConfigUpdate, LarkConfig, ModelSettings, ParameterImageDefaults,
)
from features.field_review.mapping_policy import load_mapping_review_defaults, save_mapping_review_defaults
from config import settings
from llm_config import (
    DEFAULT_SCHEMA_MODEL,
    MERGE_MODEL_OPTIONS,
    MODEL_OPTIONS,
    SCHEMA_MODEL_OPTIONS,
    normalize_merge_model,
    normalize_model,
)

router = APIRouter(prefix="/api/config", tags=["config"])


def load_lark_config() -> dict:
    """加载飞书配置"""
    config_file = settings.CONFIG_DIR / "lark.json"
    defaults = {
        "app_id": settings.LARK_APP_ID,
        "app_secret": settings.LARK_APP_SECRET,
        "default_color": settings.LARK_DEFAULT_COLOR,
        "tables_cache": [],
    }
    if config_file.exists():
        with open(config_file, "r", encoding="utf-8") as f:
            stored = json.load(f)

        return {
            **defaults,
            "app_id": stored.get("app_id", defaults["app_id"]),
            "app_secret": stored.get("app_secret", defaults["app_secret"]),
            "default_color": stored.get(
                "default_color_token",
                stored.get("default_color", defaults["default_color"]),
            ),
            "tables_cache": stored.get("tables_cache", defaults["tables_cache"]),
        }
    return defaults


def save_lark_config(config: dict):
    """保存飞书配置"""
    config_file = settings.CONFIG_DIR / "lark.json"
    config_file.parent.mkdir(parents=True, exist_ok=True)
    persisted = {
        "app_id": config.get("app_id", settings.LARK_APP_ID),
        "app_secret": config.get("app_secret", settings.LARK_APP_SECRET),
        "default_color_token": config.get(
            "default_color",
            config.get("default_color_token", settings.LARK_DEFAULT_COLOR),
        ),
        "tables_cache": config.get("tables_cache", []),
        "updated_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
    }
    temp_file = config_file.with_suffix(".json.tmp")
    with open(temp_file, "w", encoding="utf-8") as f:
        json.dump(persisted, f, ensure_ascii=False, indent=2)
        f.write("\n")
    temp_file.replace(config_file)


def load_model_defaults() -> ModelSettings:
    """读取全局模型默认值；损坏或缺失时回退为内置安全默认值。"""
    config_file = settings.CONFIG_DIR / "model_defaults.json"
    if not config_file.exists():
        return ModelSettings()
    try:
        return ModelSettings.model_validate_json(config_file.read_text(encoding="utf-8"))
    except (OSError, ValueError, json.JSONDecodeError):
        return ModelSettings()


def save_model_defaults(model_defaults: ModelSettings) -> None:
    """原子保存完整的四阶段全局模型默认设置。"""
    config_file = settings.CONFIG_DIR / "model_defaults.json"
    config_file.parent.mkdir(parents=True, exist_ok=True)
    temp_file = config_file.with_suffix(".json.tmp")
    temp_file.write_text(
        json.dumps(model_defaults.model_dump(mode="json"), ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    temp_file.replace(config_file)


def load_parameter_image_defaults() -> ParameterImageDefaults:
    """读取参数图提取的引擎、回退策略与并发默认值。"""
    config_file = settings.CONFIG_DIR / "parameter_image_defaults.json"
    defaults = ParameterImageDefaults(image_concurrency=settings.LLM_DEFAULT_CONCURRENCY)
    if not config_file.is_file():
        return defaults
    try:
        return ParameterImageDefaults.model_validate_json(config_file.read_text(encoding="utf-8"))
    except (OSError, ValueError, json.JSONDecodeError):
        return defaults


def save_parameter_image_defaults(value: ParameterImageDefaults) -> None:
    config_file = settings.CONFIG_DIR / "parameter_image_defaults.json"
    config_file.parent.mkdir(parents=True, exist_ok=True)
    temporary = config_file.with_suffix(".json.tmp")
    temporary.write_text(
        json.dumps(value.model_dump(mode="json"), ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    temporary.replace(config_file)


@router.get("", response_model=ConfigResponse)
def get_config():
    """获取配置"""
    lark_config = load_lark_config()
    model_defaults = load_model_defaults()
    from features.parameter_extraction.ocr_extractor import OcrMarkdownExtractor

    try:
        OcrMarkdownExtractor.validate_environment()
        ocr_available, ocr_message = True, "MinerU OCR 已就绪"
    except ValueError as error:
        ocr_available, ocr_message = False, str(error)
    
    return ConfigResponse(
        sku_image_mode=settings.SKU_IMAGE_MODE,
        lark_image_mode=settings.LARK_IMAGE_MODE,
        max_candidates=settings.MAX_CANDIDATES,
        confidence_threshold=settings.CONFIDENCE_THRESHOLD,
        model=normalize_model(settings.DEFAULT_MODEL),
        models=MODEL_OPTIONS,
        schema_model=DEFAULT_SCHEMA_MODEL,
        schema_models=SCHEMA_MODEL_OPTIONS,
        merge_model=normalize_merge_model(settings.DEFAULT_MERGE_MODEL),
        merge_models=MERGE_MODEL_OPTIONS,
        deepseek_configured=bool(settings.DEEPSEEK_API_KEY),
        ocr_available=ocr_available,
        ocr_message=ocr_message,
        llm_default_concurrency=settings.LLM_DEFAULT_CONCURRENCY,
        llm_max_concurrency=settings.LLM_MAX_CONCURRENCY,
        lark=LarkConfig(**lark_config),
        model_defaults=model_defaults,
        mapping_review_defaults=load_mapping_review_defaults(),
        parameter_image_defaults=load_parameter_image_defaults(),
    )


@router.put("")
def update_config(config_update: ConfigUpdate):
    """更新配置"""
    # 更新环境变量（仅对当前会话有效）
    if config_update.sku_image_mode is not None:
        settings.SKU_IMAGE_MODE = config_update.sku_image_mode.value
    if config_update.lark_image_mode is not None:
        settings.LARK_IMAGE_MODE = config_update.lark_image_mode.value
    if config_update.max_candidates is not None:
        settings.MAX_CANDIDATES = config_update.max_candidates
    if config_update.confidence_threshold is not None:
        settings.CONFIDENCE_THRESHOLD = config_update.confidence_threshold
    if config_update.model is not None:
        settings.DEFAULT_MODEL = normalize_model(config_update.model)
    if config_update.model_defaults is not None:
        save_model_defaults(config_update.model_defaults)
    if config_update.mapping_review_defaults is not None:
        save_mapping_review_defaults(config_update.mapping_review_defaults)
    if config_update.parameter_image_defaults is not None:
        save_parameter_image_defaults(config_update.parameter_image_defaults)
    
    # 更新飞书配置
    if config_update.lark is not None:
        lark_config = load_lark_config()
        lark_config.update(
            config_update.lark.model_dump(exclude_unset=True, exclude_none=True)
        )
        save_lark_config(lark_config)
    
    return {
        "message": "配置已更新",
        "model": normalize_model(settings.DEFAULT_MODEL),
        "model_defaults": load_model_defaults().model_dump(mode="json"),
        "mapping_review_defaults": load_mapping_review_defaults().model_dump(mode="json"),
        "parameter_image_defaults": load_parameter_image_defaults().model_dump(mode="json"),
    }


@router.get("/lark-tables")
def get_lark_tables():
    """获取飞书多维表格列表（从缓存）"""
    lark_config = load_lark_config()
    return lark_config.get("tables_cache", [])
