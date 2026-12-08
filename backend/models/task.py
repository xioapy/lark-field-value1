"""
Pydantic 模型 - 请求/响应数据结构
"""
from pydantic import BaseModel, Field, StringConstraints, field_validator, model_validator
from typing import Any, Annotated, Optional, Literal
from datetime import datetime
from enum import Enum

from llm_config import (
    DEFAULT_SCHEMA_MODEL,
    model_supports_thinking,
    normalize_model,
    normalize_merge_model,
    normalize_schema_model,
)


class TaskStatus(str, Enum):
    """任务状态"""
    PENDING = "pending"
    RUNNING = "running"
    AWAITING_REVIEW = "awaiting_review"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


class ImageMode(str, Enum):
    """图片处理模式"""
    SKU = "sku"  # SKU路径模式：定位+拼接
    LONG_IMAGE = "long-image"  # 参数图路径模式：直接使用


class ExtractionMethod(str, Enum):
    """参数图提取方式。"""

    DIRECT_JSON = "direct-json"
    MARKDOWN = "markdown"


class ImageExtractionEngine(str, Enum):
    """新任务选择的图片参数提取引擎。"""

    AI = "ai"
    OCR = "ocr"


class OcrFailurePolicy(str, Enum):
    """OCR 无法生成严格 Markdown 时的处理方式。"""

    STRICT = "strict"
    AI_FALLBACK = "ai_fallback"


class TaskType(str, Enum):
    """任务类型。"""

    EXTRACT_REVIEW = "extract_review"
    SKU_FIELD_REVIEW = "sku_field_review"
    ADDITIONAL_FIELD_REVIEW = "additional_field_review"
    FILL_PARAMETERS = "fill_parameters"
    PRODUCT_DETAIL_GENERATION = "product_detail_generation"
    PRODUCT_DETAIL_VISUAL_SYNC = "product_detail_visual_sync"
    PRODUCT_DETAIL_BATCH = "product_detail_batch"


class FillTableSelection(BaseModel):
    """填写参数任务中的数据表与视图选择。"""

    table_id: str = Field(..., min_length=1)
    view_id: str = Field(..., min_length=1)


class FillTaskConfig(BaseModel):
    """填写参数任务配置。"""

    tables: list[FillTableSelection] = Field(..., min_length=1)
    sku_field: str = Field("商品编号", min_length=1)
    path_field: str = Field("主图详情图片路径", min_length=1)
    overwrite_existing_values: bool = True

    @model_validator(mode="after")
    def path_field_must_differ_from_sku_field(self) -> "FillTaskConfig":
        if self.path_field.strip() == self.sku_field.strip():
            raise ValueError("图片路径字段不能与 SKU 字段相同")
        return self


class BaselineCandidate(BaseModel):
    """预检得到的单个基准候选。"""

    row_index: int
    category: str
    sku: str
    image_path: str
    image_name: str
    auto_baseline: bool = False


class PreflightCategory(BaseModel):
    """单分类预检结果。"""

    category: str
    candidates: list[BaselineCandidate]
    auto_selected_sku: Optional[str] = None
    requires_selection: bool = True
    error: Optional[str] = None


class TaskPreflightRequest(BaseModel):
    sku_file: str = Field(..., min_length=1)
    add_field_file: Optional[str] = None


class TaskPreflightResponse(BaseModel):
    categories: list[PreflightCategory]
    errors: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    ready: bool = False


# ============ 任务相关 ============

class TaskStep(BaseModel):
    """任务步骤"""
    step: str
    status: str = "pending"  # pending, running, completed, failed
    progress: float = 0.0
    message: str = ""
    error: Optional[str] = None


class ModelStageSettings(BaseModel):
    """单个大模型调用阶段的可持久化设置。"""

    model: str
    thinking_enabled: bool = False
    temperature: float = Field(default=0, ge=0, lt=2)


class ModelSettings(BaseModel):
    """四个实际调用大模型阶段的完整设置。"""

    image_extraction: ModelStageSettings = Field(
        default_factory=lambda: ModelStageSettings(
            model="qwen3.8-max", temperature=0.1,
        )
    )
    field_mapping: ModelStageSettings = Field(
        default_factory=lambda: ModelStageSettings(
            model="qwen3.8-max", temperature=0,
        )
    )
    schema_classification: ModelStageSettings = Field(
        default_factory=lambda: ModelStageSettings(
            model=DEFAULT_SCHEMA_MODEL, temperature=0.1,
        )
    )
    merge: ModelStageSettings = Field(
        default_factory=lambda: ModelStageSettings(
            model="deepseek-v4-pro", thinking_enabled=True, temperature=0,
        )
    )

    @classmethod
    def from_legacy(
        cls,
        *,
        model: str = "qwen3.8-max",
        schema_model: str = DEFAULT_SCHEMA_MODEL,
        merge_model: str = "deepseek-v4-pro",
        merge_thinking_enabled: bool = True,
    ) -> "ModelSettings":
        return cls(
            image_extraction={"model": normalize_model(model), "temperature": 0.1},
            field_mapping={"model": normalize_model(model), "temperature": 0},
            schema_classification={
                "model": normalize_schema_model(schema_model), "temperature": 0.1,
            },
            merge={
                "model": normalize_merge_model(merge_model),
                "thinking_enabled": merge_thinking_enabled,
                "temperature": 0,
            },
        )

    @model_validator(mode="after")
    def normalize_and_validate(self):
        stage_normalizers = {
            "image_extraction": normalize_model,
            "field_mapping": normalize_model,
            "schema_classification": normalize_schema_model,
            "merge": normalize_merge_model,
        }
        for stage, normalizer in stage_normalizers.items():
            value = getattr(self, stage)
            value.model = normalizer(value.model)
            if value.thinking_enabled and not model_supports_thinking(
                value.model, stage="merge" if stage == "merge" else "vision"
            ):
                raise ValueError(f"模型 {value.model} 不支持阶段 {stage} 的深度思考")
            if (
                value.model == "qwen3.8-max"
                and value.thinking_enabled
                and value.temperature < 0.6
            ):
                value.temperature = 0.6
        return self


class MappingReviewPreReplace(BaseModel):
    """任务级单条预替换草稿；必填层级在点击预览时校验。"""

    mode: Literal["level1", "level1_level2", "level2", "level3", "regex"]
    sku: str = ""
    processing_scope: Literal["pending", "processed", "all"] = "pending"
    source_level1: str = ""
    target_level1: str = ""
    source_level2: str = ""
    target_level2: str = ""
    source_parameter_name: str = ""
    target_parameter_name: str = ""
    target_choices: dict[str, str] = Field(default_factory=dict)
    source_pattern: str = ""
    replacement_template: str = ""
    excluded_source_paths: list[str] = Field(default_factory=list)
    standard_scope: Literal["global", "major", "category", "feishu"] = "global"
    standard_category_scope: dict[str, str] | None = None

class MappingReviewDefaults(BaseModel):
    inherit_global_mapping: bool = False
    inherit_persistent_mapping: bool = True
    apply_major_rules: bool = True
    apply_category_rules: bool = True
    apply_group_rules: bool = True


class MappingReviewDraft(BaseModel):
    """V5 映射审核草稿；新增字段均提供旧草稿兼容默认值。"""

    assignments: dict[str, dict] = Field(default_factory=dict)
    priorities: dict[str, dict[str, int | None]] = Field(default_factory=dict)
    field_actions: dict[str, Literal["create_field", "disabled"]] = Field(default_factory=dict)
    path_corrections: dict[str, str] = Field(default_factory=dict)
    value_splits: dict[str, dict[str, Any]] = Field(default_factory=dict)
    value_overrides: dict[str, dict[str, str]] = Field(default_factory=dict)
    pre_replace: MappingReviewPreReplace | None = None
    default_mapping_scope: Literal["global", "category"] = "global"
    inherit_global_mapping: bool = False
    inherit_persistent_mapping: bool = True
    apply_major_rules: bool = True
    apply_category_rules: bool = True
    apply_group_rules: bool = False


class MappingReviewFocusedSuggestionRequest(BaseModel):
    draft: MappingReviewDraft
    source_path: str = Field(..., min_length=1)
    search: str = ""
    limit: int = Field(5, ge=1, le=50)
    stage: Literal["category", "all"] = "all"
    category_group_id: str = ""


class MappingReviewPreReplaceRequest(BaseModel):
    draft: MappingReviewDraft


class MappingSuggestionLevel(BaseModel):
    ngram: float
    rapidfuzz: float
    token: float
    score: float


class MappingSuggestionResponse(BaseModel):
    group_id: str
    target_path: str
    action: Literal["map", "delete"]
    delete_reason: str = ""
    matched_member_path: str
    member_count: int = 0
    score: float
    levels: list[MappingSuggestionLevel]
    is_draft: bool = False
    is_current: bool = False
    recommendation_scope: dict[str, str] = Field(default_factory=lambda: {"type": "global"})
    recommendation_scopes: list[dict[str, str]] = Field(default_factory=list)
    standard_scopes: list[dict[str, str]] = Field(default_factory=list)


class MappingDraftGroupResponse(BaseModel):
    group_id: str
    selectable_group_id: str = ""
    target_path: str
    action: Literal["map", "delete"]
    delete_reason: str = ""
    member_count: int
    members: list[dict[str, Any]]
    draft_member_sources: list[str] = Field(default_factory=list)
    recommendation_scope: dict[str, str] = Field(default_factory=lambda: {"type": "global"})
    recommendation_scopes: list[dict[str, str]] = Field(default_factory=list)


class FeishuFieldSuggestionResponse(BaseModel):
    target_path: str
    score: float


class MappingReviewFocusedSuggestionResponse(BaseModel):
    task_id: str
    base_version: int
    source_path: str
    effective_source_path: str
    mode: Literal["source", "draft_group"]
    subject_path: str
    current_group_id: str = ""
    affected_source_paths: list[str]
    suggestions: list[MappingSuggestionResponse]
    feishu_fields: list[FeishuFieldSuggestionResponse] = Field(default_factory=list)
    draft_groups: list[MappingDraftGroupResponse]


class MappingReviewPreReplaceRowResponse(BaseModel):
    source_path: str
    assignment_key: str = ""
    effective_source_path: str
    preview_path: str
    matched: bool
    match_kind: Literal["target", "member", ""]
    group_source: Literal["global", "draft", "feishu", ""] = ""
    matched_member_path: str = ""
    group_id: str = ""
    target_path: str = ""
    action: Literal["map", "delete", ""]
    delete_reason: str = ""
    excluded: bool
    selected_by_default: bool
    reason: str = ""
    candidates: list[str] = Field(default_factory=list)
    requires_choice: bool = False


class MappingReviewPreReplaceResponse(BaseModel):
    task_id: str
    mode: Literal["level1", "level1_level2", "level2", "level3", "regex"]
    rows: list[MappingReviewPreReplaceRowResponse]
    matched: int
    selected: int
    options: dict[str, list[str]]


class TaskCreate(BaseModel):
    """创建任务请求"""
    name: str = Field(..., description="任务名称")
    sku_file: Optional[Annotated[
        str,
        StringConstraints(strip_whitespace=True, min_length=1),
    ]] = Field(None, description="典型SKU表路径")
    add_field_file: Optional[str] = Field(None, description="新增字段表路径")
    lark_url: Optional[str] = Field(None, description="飞书多维表格URL")
    sku_image_mode: ImageMode = ImageMode.LONG_IMAGE
    lark_image_mode: ImageMode = ImageMode.SKU
    model: str = "qwen3.8-max"
    schema_model: str = DEFAULT_SCHEMA_MODEL
    extraction_method: ExtractionMethod = ExtractionMethod.MARKDOWN
    image_extraction_engine: ImageExtractionEngine = ImageExtractionEngine.AI
    ocr_failure_policy: OcrFailurePolicy = OcrFailurePolicy.STRICT
    image_concurrency: int = Field(default=5, ge=1, le=20)
    locator_ocr_concurrency: int = Field(default=3, ge=1, le=3)
    task_type: TaskType = TaskType.EXTRACT_REVIEW
    fill_config: Optional[FillTaskConfig] = None
    import_file: Optional[str] = Field(None, description="方便填写参数导入数据路径")
    source_task_id: Optional[str] = Field(None, description="可复用产物的上游任务 ID")
    manual_image_skus: list[str] = Field(default_factory=list, description="启动前需人工选择参数图的 SKU")
    # 省略时使用当前统一主合并流水线；旧任务版本继续可执行。
    pipeline_version: int = Field(default=3, ge=1, le=3)
    baseline_by_category: dict[str, str] = Field(default_factory=dict)
    merge_model: str = "deepseek-v4-pro"
    merge_thinking_enabled: bool = True
    merge_reasoning_effort: Literal["low", "medium", "high"] = "high"
    model_settings: Optional[ModelSettings] = None

    @field_validator("schema_model")
    @classmethod
    def validate_schema_model(cls, value: str) -> str:
        return normalize_schema_model(value)

    @field_validator("merge_model")
    @classmethod
    def validate_merge_model(cls, value: str) -> str:
        return normalize_merge_model(value)

    @model_validator(mode="after")
    def validate_task_input(self):
        if self.model_settings is None:
            self.model_settings = ModelSettings.from_legacy(
                model=self.model,
                schema_model=self.schema_model,
                merge_model=self.merge_model,
                merge_thinking_enabled=self.merge_thinking_enabled,
            )
        self.model = self.model_settings.image_extraction.model
        self.schema_model = self.model_settings.schema_classification.model
        self.merge_model = self.model_settings.merge.model
        self.merge_thinking_enabled = self.model_settings.merge.thinking_enabled
        if (
            self.image_extraction_engine == ImageExtractionEngine.OCR
            and self.extraction_method != ExtractionMethod.MARKDOWN
        ):
            raise ValueError("OCR 提取必须使用 Markdown 中转方式")
        if self.task_type == TaskType.EXTRACT_REVIEW and not self.sku_file:
            raise ValueError("提取审核任务必须提供典型 SKU 表")
        if self.task_type == TaskType.SKU_FIELD_REVIEW:
            if not self.lark_url or not self.lark_url.strip():
                raise ValueError("SKU 字段审核必须提供飞书多维表格 URL")
            if self.fill_config is None or len(self.fill_config.tables) != 1:
                raise ValueError("SKU 字段审核必须且只能选择一个数据表和视图")
        if self.manual_image_skus:
            from features.shared.parameter_matcher import normalize_sku
            if self.task_type != TaskType.SKU_FIELD_REVIEW:
                raise ValueError("仅 SKU 字段审核支持启动前人工选图")
            self.manual_image_skus = list(dict.fromkeys(normalize_sku(value) for value in self.manual_image_skus))
            if not all(self.manual_image_skus):
                raise ValueError("人工选图 SKU 不能为空")
        if self.task_type == TaskType.ADDITIONAL_FIELD_REVIEW:
            if not self.add_field_file:
                raise ValueError("新增参数字段审核必须提供新增字段表")
            if not self.import_file and not self.source_task_id:
                raise ValueError("新增参数字段审核必须提供导入数据或上游任务")
        if self.task_type == TaskType.FILL_PARAMETERS:
            if (not self.lark_url or not self.lark_url.strip()) and not self.source_task_id:
                raise ValueError("填写参数任务必须提供飞书多维表格 URL")
            if not self.import_file and not self.source_task_id and self.fill_config is None:
                raise ValueError("填写参数任务必须提供数据表、视图和字段配置")
        if self.fill_config is not None:
            table_ids = [item.table_id for item in self.fill_config.tables]
            if len(table_ids) != len(set(table_ids)):
                raise ValueError("同一数据表只能选择一次")
        return self


class SkuRerunRequest(BaseModel):
    """从既有填写任务创建按 SKU 重新找图的子任务。"""

    skus: list[str] = Field(..., min_length=1)


class ManualSkuRerunRequest(BaseModel):
    """从既有填写任务创建手动选图的单 SKU 重跑子任务。"""

    sku: str = Field(..., min_length=1)
    image_ids: list[str] = Field(default_factory=list)
    record_id: str = ""


class ManualBatchRerunRequest(BaseModel):
    selections: list[ManualSkuRerunRequest] = Field(..., min_length=1)


class FieldImageRescanRequest(BaseModel):
    """字段审核参数图补扫方式。"""

    mode: Literal["missing", "all"] = "missing"


class FieldImageIgnoreRequest(BaseModel):
    """字段审核中单个无参数图 SKU 的忽略状态。"""

    sku: str = Field(..., min_length=1)
    ignored: bool = True


class ManualSkuRerunImage(BaseModel):
    """可供人工选择的详情图元数据。"""

    id: str
    filename: str
    width: int
    height: int


class ManualSkuRerunPreflightResponse(BaseModel):
    """单 SKU 手动选图重跑的预校验结果。"""

    sku: str
    table_name: str
    view_name: str
    record_id: str
    image_path: str
    images: list[ManualSkuRerunImage]


class ParameterImageDefaults(BaseModel):
    """参数图提取的非模型全局默认值。模型参数仍由 model_defaults 管理。"""

    image_extraction_engine: ImageExtractionEngine = ImageExtractionEngine.AI
    ocr_failure_policy: OcrFailurePolicy = OcrFailurePolicy.STRICT
    image_concurrency: int = Field(default=3, ge=1, le=20)
    locator_ocr_concurrency: int = Field(default=3, ge=1, le=3)


class SkuRerunPreflightItem(BaseModel):
    sku: str
    status: Literal["valid", "not_found", "ambiguous", "missing_path", "invalid_path"]
    can_create: bool = False
    table_id: str = ""
    table_name: str = ""
    view_id: str = ""
    view_name: str = ""
    record_id: str = ""
    image_path: str = ""
    reason: str = ""
    matches: int = 0


class SkuRerunPreflightResponse(BaseModel):
    normalized_skus: list[str]
    items: list[SkuRerunPreflightItem]
    can_create: bool
    warnings: list[str] = Field(default_factory=list)


class ValueReviewDraftUpdate(BaseModel):
    expected_revision: int = Field(..., ge=0)
    actions: dict[str, Literal["apply", "keep"]] = Field(default_factory=dict)
    bulk_action: Literal["apply", "keep"] | None = None
    bulk_sku: str | None = None


class ValueReviewCompleteRequest(BaseModel):
    expected_revision: int = Field(..., ge=0)


class TaskResponse(BaseModel):
    """任务响应"""
    id: str
    name: str
    status: TaskStatus
    sku_file: Optional[str] = None
    add_field_file: Optional[str] = None
    lark_url: Optional[str] = None
    result_file: Optional[str] = None
    review_file: Optional[str] = None
    created_at: datetime
    updated_at: datetime
    model: str
    schema_model: str = DEFAULT_SCHEMA_MODEL
    extraction_method: ExtractionMethod = ExtractionMethod.DIRECT_JSON
    image_extraction_engine: ImageExtractionEngine = ImageExtractionEngine.AI
    ocr_failure_policy: OcrFailurePolicy = OcrFailurePolicy.STRICT
    sku_image_mode: ImageMode = ImageMode.LONG_IMAGE
    lark_image_mode: ImageMode = ImageMode.SKU
    image_concurrency: int = Field(default=3, ge=1, le=20)
    locator_ocr_concurrency: int = Field(default=3, ge=1, le=3)
    task_type: TaskType = TaskType.EXTRACT_REVIEW
    fill_config: Optional[FillTaskConfig] = None
    fill_summary: Optional[dict] = None
    mapping_review: Optional[dict] = None
    markdown_resume: Optional[dict] = None
    sku_rerun: Optional[dict] = None
    value_review: Optional[dict] = None
    fill_log_available: bool = False
    source_task_id: Optional[str] = None
    import_file_available: bool = False
    order_review: Optional[dict] = None
    next_action: Literal[
        "start", "running", "mapping_review", "order_review", "value_review",
        "awaiting_review", "completed", "failed", "cancelled",
    ] = "start"
    fill_import_available: bool = False
    completed_at: Optional[datetime] = None
    steps: list[TaskStep] = Field(default_factory=list)
    pipeline_version: int = 1
    baseline_by_category: dict[str, str] = Field(default_factory=dict)
    merge_model: str = "deepseek-v4-pro"
    merge_thinking_enabled: bool = True
    merge_reasoning_effort: Literal["low", "medium", "high"] = "high"
    model_settings: ModelSettings = Field(default_factory=ModelSettings)


class TaskListResponse(BaseModel):
    """任务列表响应"""
    items: list[TaskResponse]
    total: int
    page: int = 1
    page_size: int = 10


# ============ 配置相关 ============

class LarkConfig(BaseModel):
    """飞书配置"""
    app_id: str = ""
    app_secret: str = ""
    default_color: str = "basetoken-table-bg-purple-02"
    tables_cache: list[dict] = Field(default_factory=list)


class LarkConfigUpdate(BaseModel):
    """飞书配置局部更新请求"""
    app_id: Optional[str] = None
    app_secret: Optional[str] = None
    default_color: Optional[str] = None
    tables_cache: Optional[list[dict]] = None


class ConfigResponse(BaseModel):
    """配置响应"""
    sku_image_mode: ImageMode
    lark_image_mode: ImageMode
    max_candidates: int
    confidence_threshold: float
    model: str
    models: list[dict] = Field(default_factory=list)
    schema_model: str = DEFAULT_SCHEMA_MODEL
    schema_models: list[dict] = Field(default_factory=list)
    merge_model: str = "deepseek-v4-pro"
    merge_models: list[dict] = Field(default_factory=list)
    deepseek_configured: bool = False
    ocr_available: bool = False
    ocr_message: str = ""
    llm_default_concurrency: int
    llm_max_concurrency: int
    lark: LarkConfig
    model_defaults: ModelSettings = Field(default_factory=ModelSettings)
    mapping_review_defaults: MappingReviewDefaults = Field(default_factory=MappingReviewDefaults)
    parameter_image_defaults: ParameterImageDefaults = Field(default_factory=ParameterImageDefaults)


class ConfigUpdate(BaseModel):
    """配置更新请求"""
    sku_image_mode: Optional[ImageMode] = None
    lark_image_mode: Optional[ImageMode] = None
    max_candidates: Optional[int] = Field(default=None, ge=1, le=20)
    confidence_threshold: Optional[float] = Field(default=None, ge=0, le=1)
    model: Optional[str] = None
    lark: Optional[LarkConfigUpdate] = None
    model_defaults: Optional[ModelSettings] = None
    mapping_review_defaults: Optional[MappingReviewDefaults] = None
    parameter_image_defaults: Optional[ParameterImageDefaults] = None


# ============ 参数相关 ============

class Parameter(BaseModel):
    """单个参数"""
    一级: str
    二级: str
    三级: Optional[str] = None  # 兼容旧格式
    参数名称: str
    参数值: str
    是否新增: bool = False
    人工保留: bool = True


class ParameterResult(BaseModel):
    """参数提取结果 - 用于 LangChain JSON 解析"""
    parameters: list[dict]


# ============ 文件相关 ============

class FileUploadResponse(BaseModel):
    """文件上传响应"""
    filename: str
    path: str
    size: int


# ============ SSE 事件 ============

class SSEEvent(BaseModel):
    """SSE事件"""
    event: str  # step_start, step_progress, step_complete, step_error, task_complete, task_error
    data: dict
