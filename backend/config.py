# 飞书参数字段管理系统 - 后端配置

import os
from pathlib import Path
from pydantic_settings import BaseSettings
from typing import Literal


MODEL_OPTIONS = [
    {
        "id": "deepseek-v4-flash-vision-exp",
        "name": "DeepSeek V4 Flash Vision（实验版）",
        "description": "DeepSeek 新视觉模型，使用后端 .env 中的 DEEPSEEK_API_KEY",
        "vision": True,
        "recommended": False,
    },
    {
        "id": "qwen3.8-max",
        "name": "Qwen3.8 Max",
        "description": "旗舰视觉模型，适合复杂参数图识别（1M 上下文、支持结构化输出）",
        "vision": True,
        "recommended": True,
    },
    {
        "id": "qwen3.7-plus",
        "name": "Qwen3.7 Plus",
        "description": "高性价比视觉模型，支持图片理解和结构化输出",
        "vision": True,
        "recommended": False,
    },
    {
        "id": "qwen3.8-flash",
        "name": "Qwen3.8 Flash",
        "description": "视觉参数提取对比模型，支持图片理解和结构化输出",
        "vision": True,
        "recommended": False,
    },
    {
        "id": "qwen3.7-flash",
        "name": "Qwen3.7 Flash",
        "description": "低延迟视觉模型，支持图片理解和结构化输出",
        "vision": True,
        "recommended": False,
    },
    {
        "id": "qwen3-vl-plus",
        "name": "Qwen3 VL Plus",
        "description": "新一代视觉语言模型，支持图片理解、流式输出和 JSON Mode",
        "vision": True,
        "recommended": False,
    },
    {
        "id": "qwen-vl-max",
        "name": "Qwen VL Max",
        "description": "经典视觉模型，适合图片理解",
        "vision": True,
        "recommended": False,
    },
]

JSON_MODELS = {"qwen3.8-max", "qwen3.8-flash", "qwen3.7-plus", "qwen3.7-flash", "qwen3-vl-plus"}
JSON_SCHEMA_MODELS = {"qwen3.8-max", "qwen3.8-flash", "qwen3.7-plus", "qwen3.7-flash"}


# backend/.env 的绝对路径（pydantic_settings 不会自动按 __file__ 解析）
_BACKEND_DIR = Path(__file__).resolve().parent
_ENV_FILE = _BACKEND_DIR / ".env"


class Settings(BaseSettings):
    """应用配置"""

    # 项目根目录
    BASE_DIR: Path = Path(__file__).parent.parent

    # 数据目录
    DATA_DIR: Path = BASE_DIR / "data"
    TASKS_DIR: Path = DATA_DIR / "tasks"
    EXPORTS_DIR: Path = DATA_DIR / "exports"
    CONFIG_DIR: Path = DATA_DIR / "config"
    PRODUCT_DETAIL_ASSETS_DIR: Path = DATA_DIR / "product-detail-assets"

    # 服务器配置
    HOST: str = "0.0.0.0"
    PORT: int = 8000
    DEBUG: bool = True
    # 允许本机与 RFC1918 内网前端访问同一台服务。避免使用 `*`，因为系统
    # 启用了凭据，且不应向公网来源开放跨域写入接口。
    CORS_ALLOW_ORIGIN_REGEX: str = (
        r"^https?://(?:localhost|127\.0\.0\.1|"
        r"10(?:\.\d{1,3}){3}|"
        r"192\.168(?:\.\d{1,3}){2}|"
        r"172\.(?:1[6-9]|2\d|3[01])(?:\.\d{1,3}){2})(?::\d+)?$"
    )

    # 数据库
    DATABASE_URL: str = f"sqlite:///{DATA_DIR}/tasks.db"
    LARK_IMAGE_QUEUE_BASE: str = ""
    LARK_IMAGE_QUEUE_TABLE: str = ""
    LARK_IMAGE_QUEUE_SOURCE_TASK: str = ""
    LARK_IMAGE_QUEUE_REVIEW_URL: str = "http://localhost:3003"
    LARK_IMAGE_QUEUE_INTERVAL: int = 20
    LARK_IMAGE_QUEUE_AUTO_PUBLISH: bool = False
    LARK_IMAGE_QUEUE_REPORT_SOURCE_STATUS: bool = False

    # 图片模式配置
    SKU_IMAGE_MODE: Literal["sku", "long-image"] = "long-image"
    LARK_IMAGE_MODE: Literal["sku", "long-image"] = "sku"
    MAX_CANDIDATES: int = 6
    CONFIDENCE_THRESHOLD: float = 0.65
    OCR_DEVICE: str = "gpu:0"
    LOCATOR_OCR_DEFAULT_CONCURRENCY: int = 3
    # 当前部署为 8GB 单卡，每个并发槽持有独立 PaddleOCR 模型实例。
    LOCATOR_OCR_MAX_CONCURRENCY: int = 3
    # MinerU 必须预先安装在独立 uv 环境；任务运行时不会安装或升级依赖。
    MINERU_EXECUTABLE: str = ""
    MINERU_TIMEOUT_SECONDS: int = 900
    OCR_TITLE_THRESHOLDS_FILE: Path = _BACKEND_DIR / "resources" / "ocr_title_thresholds.json"
    OCR_SPLIT_WIDTH_RATIO: float = 0.70
    OCR_SPLIT_DARK_THRESHOLD: int = 220
    OCR_MIN_SLICE_HEIGHT: int = 420

    # 大模型配置
    DASHSCOPE_API_KEY: str = ""
    # 阿里云百炼 OpenAI 兼容端点；如使用专属部署，可替换为对应地域端点
    DASHSCOPE_BASE_URL: str = "https://dashscope.aliyuncs.com/compatible-mode/v1"
    # qwen3.8-max 是支持视觉理解和结构化输出的官方模型 ID
    DEFAULT_MODEL: str = "qwen3.8-max"
    # Markdown 合并模型独立于视觉识图模型。DeepSeek 仅从后端环境变量读取，
    # 配置接口只暴露是否已配置，不返回密钥内容。
    DEEPSEEK_API_KEY: str = ""
    DEEPSEEK_BASE_URL: str = "https://api.deepseek.com"
    DEFAULT_MERGE_MODEL: str = "deepseek-v4-pro"
    MERGE_REQUEST_TIMEOUT: int = 600
    MERGE_MAX_RETRIES: int = 2
    MERGE_CONTEXT_THRESHOLD_RATIO: float = 0.7
    MERGE_MAX_SKUS_PER_BATCH: int = 10
    MERGE_PROMPT_VERSION: str = "merge-markdown-v1"
    # 单任务默认并发与进程内同模型请求的共享并发硬上限。
    LLM_DEFAULT_CONCURRENCY: int = 5
    LLM_MAX_CONCURRENCY: int = 20
    # 同一模型请求的最小发起间隔（毫秒）。它与并发上限配合，避免任务启动或
    # 同批重试时瞬间把所有请求发给下游；设为 0 可关闭节流。
    LLM_REQUEST_START_INTERVAL_MS: int = 100
    # 百炼突发流量服务端排队时间；客户端超时需覆盖基础请求与排队时间。
    DASHSCOPE_WAIT_TIMEOUT: int = 30
    # 图片流式提取时仅限制首个有效输出分片，首包到达后由总窗口继续兜底。
    DASHSCOPE_REQUEST_TIMEOUT: int = 360
    DASHSCOPE_MAX_RETRIES: int = 5
    # JSON Mode 生成被服务端中止时的专用重试次数。与通用网络重试分开，
    # 避免该已知异常被通用上限放大为过多请求。
    DASHSCOPE_JSON_GENERATION_MAX_RETRIES: int = 3
    # 模型请求成功返回、但响应不是完整 JSON 时，重新发送原图的次数。
    # 它独立于网络重试和目录结构纠错，并继续共享单图总等待窗口。
    DASHSCOPE_INVALID_JSON_MAX_RETRIES: int = 3
    # JSON 合法但四层目录不完整时，携带原图和错误结果自动纠错的次数。
    # 初始请求不计入；设为 2 时最多生成 3 次，且共享单图总等待窗口。
    DASHSCOPE_STRUCTURE_MAX_RETRIES: int = 2
    # 单张图的全部请求（含重试和退避）必须在该时间内结束，避免任务长时间无反馈。
    DASHSCOPE_TOTAL_TIMEOUT: int = 1080
    DASHSCOPE_RETRY_BACKOFF_MAX: int = 8
    # 指数退避中的最小随机等待，防止多个失败请求在同一个时刻再次发起。
    DASHSCOPE_RETRY_JITTER_MIN: float = 5.0

    # 飞书配置
    LARK_APP_ID: str = ""
    LARK_APP_SECRET: str = ""
    LARK_DEFAULT_COLOR: str = "basetoken-table-bg-purple-02"
    LARK_BROWSER_PROFILE_DIR: str = ""

    class Config:
        env_file = str(_ENV_FILE)
        env_file_encoding = "utf-8"

    def ensure_dirs(self):
        """确保必要的目录存在"""
        for dir_path in [self.DATA_DIR, self.TASKS_DIR, self.EXPORTS_DIR, self.CONFIG_DIR, self.PRODUCT_DETAIL_ASSETS_DIR]:
            dir_path.mkdir(parents=True, exist_ok=True)


# 全局配置实例
settings = Settings()
if not os.environ.get("DESIGN_SNAPSHOT_DIR"):
    settings.ensure_dirs()
