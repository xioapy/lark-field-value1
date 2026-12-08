"""
数据库表模型
"""
from sqlalchemy import Boolean, Column, String, DateTime, Float, Integer, Text, ForeignKey, UniqueConstraint, Index, text
from sqlalchemy.orm import relationship, deferred
from datetime import datetime
import uuid

from database import Base


def generate_uuid():
    return str(uuid.uuid4())


class Task(Base):
    """任务表"""
    __tablename__ = "tasks"
    
    id = Column(String(36), primary_key=True, default=generate_uuid)
    name = Column(String(255), nullable=False)
    status = Column(String(20), nullable=False, default="pending")
    
    # 文件路径
    sku_file = Column(String(500), nullable=True)
    add_field_file = Column(String(500), nullable=True)
    lark_url = Column(String(500), nullable=True)
    
    # 结果文件
    result_file = Column(String(500), nullable=True)
    review_file = Column(String(500), nullable=True)
    
    # 配置快照
    sku_image_mode = Column(String(20), default="long-image")
    lark_image_mode = Column(String(20), default="sku")
    model = Column(String(80), default="qwen3.8-max")
    
    # 时间戳
    created_at = Column(DateTime, default=datetime.now)
    updated_at = Column(DateTime, default=datetime.now, onupdate=datetime.now)
    completed_at = Column(DateTime, nullable=True)
    
    # 关系
    steps = relationship("TaskStep", back_populates="task", cascade="all, delete-orphan")
    config_snapshot = relationship(
        "TaskConfigSnapshot",
        back_populates="task",
        cascade="all, delete-orphan",
        uselist=False,
    )
    meeting_review = relationship("TaskMeetingReview", back_populates="task", cascade="all, delete-orphan", uselist=False)
    batch_state = relationship("ProductDetailBatchState", cascade="all, delete-orphan", uselist=False)
    batch_records = relationship("ProductDetailBatchRecord", cascade="all, delete-orphan")


class TaskStep(Base):
    """任务步骤表"""
    __tablename__ = "task_steps"
    
    id = Column(String(36), primary_key=True, default=generate_uuid)
    task_id = Column(String(36), ForeignKey("tasks.id", ondelete="CASCADE"), nullable=False)
    
    step = Column(String(50), nullable=False)  # image_process, extract, merge, generate_review, sync
    status = Column(String(20), nullable=False, default="pending")  # pending, running, completed, failed
    progress = Column(Float, default=0.0)
    message = Column(Text, nullable=True)
    error = Column(Text, nullable=True)
    
    created_at = Column(DateTime, default=datetime.now)
    
    # 关系
    task = relationship("Task", back_populates="steps")


class TaskConfigSnapshot(Base):
    """任务运行配置与填写参数产物。

    使用独立表保证已有 SQLite 数据库无需修改 tasks 表结构。
    """

    __tablename__ = "task_configs"

    id = Column(String(36), primary_key=True, default=generate_uuid)
    task_id = Column(
        String(36),
        ForeignKey("tasks.id", ondelete="CASCADE"),
        nullable=False,
        unique=True,
    )
    task_type = Column(String(32), nullable=False, default="extract_review")
    config_json = Column(Text, nullable=True)
    log_file = Column(String(500), nullable=True)
    summary_json = Column(Text, nullable=True)
    created_at = Column(DateTime, default=datetime.now)

    task = relationship("Task", back_populates="config_snapshot")


class ProductDetailBatchState(Base):
    """批次公共配置；SKU状态另存，避免反复写入整批快照。"""

    __tablename__ = "product_detail_batch_states"
    task_id = Column(String(36), ForeignKey("tasks.id", ondelete="CASCADE"), primary_key=True)
    payload_json = Column(Text, nullable=False)
    ordering_json = deferred(Column(Text, nullable=True))


class ProductDetailBatchRecord(Base):
    __tablename__ = "product_detail_batch_records"
    task_id = Column(String(36), ForeignKey("tasks.id", ondelete="CASCADE"), primary_key=True)
    record_id = Column(String(100), primary_key=True)
    position = Column(Integer, nullable=False)
    payload_json = Column(Text, nullable=False)
    summary_json = Column(Text, nullable=False)


class ProductDetailOrderSettings(Base):
    """生成顺序覆盖：全局图片、小类、飞书记录；独立于只读映射来源。"""

    __tablename__ = "product_detail_order_settings"
    scope_key = Column(String(1000), primary_key=True)
    version = Column(Integer, nullable=False)
    payload_json = Column(Text, nullable=False)


class ProductDetailCaptionReplacements(Base):
    """所有批次共用的图注文字替换。"""

    __tablename__ = "product_detail_caption_replacements"
    scope = Column(String(16), primary_key=True)
    version = Column(Integer, nullable=False)
    rules_json = Column(Text, nullable=False)


class ProductDetailImageRules(Base):
    __tablename__ = "product_detail_image_rules"

    major_category = Column(String(255), primary_key=True)
    minor_category = Column(String(255), primary_key=True)
    version = Column(Integer, nullable=False)
    rules_json = Column(Text, nullable=False)


class ProductDetailTemplate(Base):
    """全局或品类当前参数图模板。"""

    __tablename__ = "product_detail_templates"
    __table_args__ = (
        UniqueConstraint("scope", "major_category", "minor_category", name="uq_product_detail_template_scope"),
    )

    id = Column(String(36), primary_key=True, default=generate_uuid)
    scope = Column(String(16), nullable=False, default="global")
    major_category = Column(String(255), nullable=False, default="")
    minor_category = Column(String(255), nullable=False, default="")
    version = Column(Integer, nullable=False, default=1)
    template_json = Column(Text, nullable=False)
    created_at = Column(DateTime, default=datetime.now)
    updated_at = Column(DateTime, default=datetime.now, onupdate=datetime.now)


class ProductDetailNamedTemplate(Base):
    """参数图工作台的命名模板草稿。"""

    __tablename__ = "product_detail_named_templates"

    id = Column(String(36), primary_key=True, default=generate_uuid)
    name = Column(String(80), nullable=False)
    name_key = Column(String(255), nullable=False, unique=True)
    version = Column(Integer, nullable=False)
    template_json = Column(Text, nullable=False)


class ProductDetailDesignBinding(Base):
    """每个生效范围所使用的模板快照。"""

    __tablename__ = "product_detail_base_design_bindings"

    base_token = Column(String(100), primary_key=True)
    scope = Column(String(16), primary_key=True)
    major_category = Column(String(255), primary_key=True)
    minor_category = Column(String(255), primary_key=True)
    template_id = Column(String(36), nullable=False)
    template_name = Column(String(80), nullable=False)
    template_version = Column(Integer, nullable=False)
    template_json = Column(Text, nullable=False)


class ProductDetailSkuDesign(Base):
    """单条飞书记录的参数图样式覆盖。"""

    __tablename__ = "product_detail_sku_designs"

    base_token = Column(String(100), primary_key=True)
    table_id = Column(String(100), primary_key=True)
    record_id = Column(String(100), primary_key=True)
    version = Column(Integer, nullable=False)
    rules_json = Column(Text, nullable=False)


class ProductDetailCategoryOrder(Base):
    """仅作用于一个商品品类的参数字段顺序。"""

    __tablename__ = "product_detail_category_orders"
    __table_args__ = (
        UniqueConstraint("major_category", "minor_category", name="uq_product_detail_category_order"),
    )

    id = Column(String(36), primary_key=True, default=generate_uuid)
    major_category = Column(String(255), nullable=False)
    minor_category = Column(String(255), nullable=False)
    version = Column(Integer, nullable=False, default=1)
    global_order_version = Column(Integer, nullable=False)
    paths_json = Column(Text, nullable=False)
    created_at = Column(DateTime, default=datetime.now)
    updated_at = Column(DateTime, default=datetime.now, onupdate=datetime.now)


class ProductDetailDraft(Base):
    """参数图编辑任务草稿；workspace_key 保存对应任务 ID。"""

    __tablename__ = "product_detail_drafts"

    id = Column(String(36), primary_key=True, default=generate_uuid)
    workspace_key = Column(String(64), nullable=False, unique=True, default="default")
    revision = Column(Integer, nullable=False, default=1)
    payload_json = Column(Text, nullable=False)
    created_at = Column(DateTime, default=datetime.now)
    updated_at = Column(DateTime, default=datetime.now, onupdate=datetime.now)


class ProductDetailPreflightCache(Base):
    """参数图编辑任务最近一次成功返回的预检结果，用于 URL 快速恢复。"""

    __tablename__ = "product_detail_preflight_caches"

    id = Column(String(36), primary_key=True, default=generate_uuid)
    task_id = Column(String(36), nullable=False, unique=True, index=True)
    source_json = Column(Text, nullable=False)
    result_json = Column(Text, nullable=False)
    created_at = Column(DateTime, default=datetime.now)
    updated_at = Column(DateTime, default=datetime.now, onupdate=datetime.now)


class FieldMappingCurrent(Base):
    """按分类保存的当前字段映射。"""

    __tablename__ = "field_mappings"
    __table_args__ = (
        UniqueConstraint(
            "category", "source_primary", "source_secondary", "source_name",
            name="uq_field_mapping_source",
        ),
    )

    id = Column(String(36), primary_key=True, default=generate_uuid)
    category = Column(String(255), nullable=False, index=True)
    source_primary = Column(String(255), nullable=False)
    source_secondary = Column(String(255), nullable=False)
    source_name = Column(String(255), nullable=False)
    target_primary = Column(String(255), nullable=False)
    target_secondary = Column(String(255), nullable=False)
    target_name = Column(String(255), nullable=False)
    source_example = Column(Text, nullable=True)
    target_example = Column(Text, nullable=True)
    source_file = Column(String(500), nullable=True)
    source_sku = Column(String(255), nullable=True)
    reason = Column(Text, nullable=True)
    confidence = Column(Float, nullable=False, default=0)
    enabled = Column(Boolean, nullable=False, default=True)
    note = Column(Text, nullable=True)
    mapping_origin = Column(String(20), nullable=False, default="manual")
    task_id = Column(String(36), nullable=True, index=True)
    updated_at = Column(DateTime, default=datetime.now, onupdate=datetime.now)


class FieldMappingHistory(Base):
    """字段映射的不可变变更历史。"""

    __tablename__ = "field_mapping_history"

    id = Column(String(36), primary_key=True, default=generate_uuid)
    mapping_id = Column(String(36), nullable=True, index=True)
    task_id = Column(String(36), nullable=True, index=True)
    category = Column(String(255), nullable=False, index=True)
    source_path = Column(String(800), nullable=False)
    previous_json = Column(Text, nullable=True)
    current_json = Column(Text, nullable=False)
    action = Column(String(40), nullable=False)
    review_file = Column(String(500), nullable=True)
    created_at = Column(DateTime, default=datetime.now)


class GlobalFieldMapping(Base):
    """跨分类共享的全局字段映射候选。"""

    __tablename__ = "global_field_mappings"
    __table_args__ = (
        UniqueConstraint("source_key", "target_key", name="uq_global_mapping_pair"),
    )

    id = Column(String(36), primary_key=True, default=generate_uuid)
    source_key = Column(String(800), nullable=False, index=True)
    target_key = Column(String(800), nullable=False)
    source_path = Column(String(800), nullable=False)
    target_path = Column(String(800), nullable=False)
    category = Column(String(255), nullable=True)
    source_type = Column(String(40), nullable=False, default="人工上传")
    status = Column(String(20), nullable=False, default="enabled", index=True)
    confidence = Column(Float, nullable=False, default=0)
    reason = Column(Text, nullable=True)
    first_sku = Column(String(255), nullable=True)
    hit_count = Column(Integer, nullable=False, default=0)
    source_task_id = Column(String(36), nullable=True, index=True)
    source_file = Column(String(500), nullable=True)
    note = Column(Text, nullable=True)
    created_at = Column(DateTime, default=datetime.now)
    updated_at = Column(DateTime, default=datetime.now, onupdate=datetime.now)


class GlobalFieldMappingHistory(Base):
    """全局规则经人工上传产生的不可变版本历史。"""

    __tablename__ = "global_field_mapping_history"

    id = Column(String(36), primary_key=True, default=generate_uuid)
    mapping_id = Column(String(36), nullable=True, index=True)
    source_key = Column(String(800), nullable=False, index=True)
    source_path = Column(String(800), nullable=False)
    action = Column(String(40), nullable=False)
    previous_json = Column(Text, nullable=True)
    current_json = Column(Text, nullable=True)
    source_task_id = Column(String(36), nullable=True, index=True)
    source_file = Column(String(500), nullable=True)
    created_at = Column(DateTime, default=datetime.now)


class GlobalFieldMappingState(Base):
    """全局映射快照版本与一次性旧表迁移状态。"""

    __tablename__ = "global_field_mapping_state"

    id = Column(Integer, primary_key=True, default=1)
    version = Column(Integer, nullable=False, default=0)
    legacy_migrated = Column(Boolean, nullable=False, default=False)
    updated_at = Column(DateTime, default=datetime.now, onupdate=datetime.now)


class GlobalFieldOrderState(Base):
    """全局字段排序的独立版本。"""

    __tablename__ = "global_field_order_state"

    id = Column(Integer, primary_key=True, default=1)
    version = Column(Integer, nullable=False, default=0)
    updated_at = Column(DateTime, default=datetime.now, onupdate=datetime.now)


class GlobalFieldOrderItem(Base):
    """被人工选入全局字段骨架的标准完整路径。"""

    __tablename__ = "global_field_order_items"

    id = Column(String(36), primary_key=True, default=generate_uuid)
    path = Column(String(800), nullable=False)
    path_key = Column(String(800), nullable=False, unique=True, index=True)
    position = Column(Integer, nullable=False)


class GlobalFieldOrderDraft(Base):
    """新增字段触发的待人工确认全局排序草案。"""

    __tablename__ = "global_field_order_draft"

    id = Column(Integer, primary_key=True, default=1)
    revision = Column(Integer, nullable=False, default=0)
    status = Column(String(20), nullable=False, default="ready")
    base_order_version = Column(Integer, nullable=False, default=0)
    mapping_version = Column(Integer, nullable=False, default=0)
    selected_paths_json = Column(Text, nullable=False, default="[]")
    review_json = Column(Text, nullable=False, default="{}")
    source_sku_count = Column(Integer, nullable=False, default=0)
    skipped_skus_json = Column(Text, nullable=False, default="[]")
    trigger_task_id = Column(String(36), nullable=True, index=True)
    error_message = Column(Text, nullable=True)
    created_at = Column(DateTime, default=datetime.now)
    updated_at = Column(DateTime, default=datetime.now, onupdate=datetime.now)


class CategoryRecommendationGroup(Base):
    """同一大类内的小类推荐分组，不改变正式映射作用范围。"""

    __tablename__ = "category_recommendation_groups"
    id = Column(String(36), primary_key=True, default=generate_uuid)
    major = Column(String(200), nullable=False, index=True)
    name = Column(String(200), nullable=False)
    minors_json = Column(Text, nullable=False)
    updated_at = Column(DateTime, default=datetime.now, onupdate=datetime.now)


class SimilarityGroup(Base):
    """V5 全局字段相似组当前态。"""

    __tablename__ = "similarity_groups"

    id = Column(String(36), primary_key=True, default=generate_uuid)
    target_path = Column(String(800), nullable=False)
    target_key = Column(String(800), nullable=False, unique=True, index=True)
    action = Column(String(20), nullable=False, default="map", index=True)
    is_persistent = Column(Boolean, nullable=False, default=False, index=True)
    is_locked = Column(Boolean, nullable=False, default=False)
    delete_reason = Column(Text, nullable=True)
    status = Column(String(20), nullable=False, default="active", index=True)
    note = Column(Text, nullable=True)
    created_at = Column(DateTime, default=datetime.now)
    updated_at = Column(DateTime, default=datetime.now, onupdate=datetime.now)

    members = relationship(
        "SimilarityGroupMember",
        back_populates="group",
        cascade="all, delete-orphan",
    )


class SimilarityGroupMember(Base):
    """已审核原路径；标准成员的 source_path 与组目标相同。"""

    __tablename__ = "similarity_group_members"
    __table_args__ = (
        Index(
            "uq_similarity_member_active_source",
            "source_key",
            unique=True,
            sqlite_where=text("status = 'active'"),
        ),
        Index("ix_similarity_member_group_status", "group_id", "status"),
    )

    id = Column(String(36), primary_key=True, default=generate_uuid)
    group_id = Column(
        String(36),
        ForeignKey("similarity_groups.id", ondelete="CASCADE"),
        nullable=False,
    )
    source_path = Column(String(800), nullable=False)
    source_key = Column(String(800), nullable=False, index=True)
    priority = Column(Integer, nullable=True)
    is_canonical = Column(Boolean, nullable=False, default=False)
    status = Column(String(20), nullable=False, default="active", index=True)
    source_task_id = Column(String(36), nullable=True, index=True)
    first_category = Column(String(255), nullable=True)
    first_sku = Column(String(255), nullable=True)
    hit_count = Column(Integer, nullable=False, default=0)
    source_file = Column(String(500), nullable=True)
    first_parameter_value = Column(Text, nullable=True)
    note = Column(Text, nullable=True)
    created_at = Column(DateTime, default=datetime.now)
    updated_at = Column(DateTime, default=datetime.now, onupdate=datetime.now)

    group = relationship("SimilarityGroup", back_populates="members")
    features = relationship(
        "SimilarityFeature",
        back_populates="member",
        cascade="all, delete-orphan",
    )


class CategoryMappingRule(Base):
    """某个大类/小类对全局字段映射的确认或例外。"""

    __tablename__ = "category_mapping_rules"
    __table_args__ = (
        UniqueConstraint(
            "major_category", "minor_category", "source_key",
            name="uq_category_mapping_rule_scope_source",
        ),
        Index("ix_category_mapping_rule_scope", "major_category", "minor_category", "status"),
    )

    id = Column(String(36), primary_key=True, default=generate_uuid)
    major_category = Column(String(255), nullable=False)
    minor_category = Column(String(255), nullable=False)
    scope_level = Column(String(20), nullable=False, default="minor", index=True)
    origin = Column(String(20), nullable=False, default="manual", index=True)
    source_path = Column(String(800), nullable=False)
    source_key = Column(String(800), nullable=False)
    mode = Column(String(20), nullable=False, default="inherit")
    target_path = Column(String(800), nullable=True)
    target_key = Column(String(800), nullable=True)
    action = Column(String(20), nullable=False, default="map")
    priority = Column(Integer, nullable=True)
    status = Column(String(20), nullable=False, default="active")
    source_task_id = Column(String(36), nullable=True, index=True)
    first_sku = Column(String(255), nullable=True)
    hit_count = Column(Integer, nullable=False, default=0)
    source_file = Column(String(500), nullable=True)
    first_parameter_value = Column(Text, nullable=True)
    created_at = Column(DateTime, default=datetime.now)
    updated_at = Column(DateTime, default=datetime.now, onupdate=datetime.now)


class CategoryParameterTransformRule(Base):
    """已批准的小类参数转换方法，不包含任何 SKU 的实际参数值。"""

    __tablename__ = "category_parameter_transform_rules"
    __table_args__ = (UniqueConstraint("major_category", "minor_category", "source_key",
                                      name="uq_category_parameter_transform_source"),)
    id = Column(String(36), primary_key=True, default=generate_uuid)
    major_category = Column(String(255), nullable=False)
    minor_category = Column(String(255), nullable=False)
    source_path = Column(String(800), nullable=False)
    source_key = Column(String(800), nullable=False)
    config_json = Column(Text, nullable=False)
    version = Column(Integer, nullable=False)
    source_task_id = Column(String(36), nullable=False)
    updated_at = Column(DateTime, default=datetime.now, onupdate=datetime.now)


class TaskMeetingReview(Base):
    """任务会议草稿与提交回执；数据库提交后可幂等恢复任务产物。"""

    __tablename__ = "task_meeting_reviews"
    task_id = Column(String(36), ForeignKey("tasks.id", ondelete="CASCADE"), primary_key=True)
    revision = Column(Integer, nullable=False, default=0)
    payload_json = Column(Text, nullable=False, default="{}")
    committed_json = Column(Text, nullable=True)
    updated_at = Column(DateTime, default=datetime.now, onupdate=datetime.now)
    task = relationship("Task", back_populates="meeting_review")


class MappingVersion(Base):
    """V5 不可变全局映射版本头。"""

    __tablename__ = "mapping_versions"

    version = Column(Integer, primary_key=True)
    action = Column(String(40), nullable=False)
    summary_json = Column(Text, nullable=False, default="{}")
    source_task_id = Column(String(36), nullable=True, index=True)
    source_file = Column(String(500), nullable=True)
    created_at = Column(DateTime, default=datetime.now)


class MappingVersionChange(Base):
    """一个版本内每个组/成员的完整前后镜像。"""

    __tablename__ = "mapping_version_changes"
    __table_args__ = (
        Index("ix_mapping_change_entity_version", "entity_type", "entity_id", "version"),
    )

    id = Column(String(36), primary_key=True, default=generate_uuid)
    version = Column(Integer, ForeignKey("mapping_versions.version"), nullable=False, index=True)
    entity_type = Column(String(20), nullable=False)
    entity_id = Column(String(36), nullable=False)
    before_json = Column(Text, nullable=True)
    after_json = Column(Text, nullable=True)
    created_at = Column(DateTime, default=datetime.now)


class SimilarityFeature(Base):
    """成员分层文本特征的 SQLite 倒排索引。"""

    __tablename__ = "similarity_features"
    __table_args__ = (
        UniqueConstraint(
            "member_id", "level", "feature_type", "feature",
            name="uq_similarity_feature",
        ),
        Index("ix_similarity_feature_lookup", "level", "feature_type", "feature"),
    )

    id = Column(String(36), primary_key=True, default=generate_uuid)
    member_id = Column(
        String(36),
        ForeignKey("similarity_group_members.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    level = Column(Integer, nullable=False)
    feature_type = Column(String(20), nullable=False)
    feature = Column(String(255), nullable=False)

    member = relationship("SimilarityGroupMember", back_populates="features")


class DetailCategoryImportState(Base):
    """详情页 SKU 分类 Excel 的当前全量版本。"""

    __tablename__ = "detail_category_import_state"

    id = Column(Integer, primary_key=True, default=1)
    version = Column(Integer, nullable=False, default=0)
    source_file = Column(String(500), nullable=True)
    sheet_name = Column(String(255), nullable=True)
    major_column = Column(String(255), nullable=True)
    minor_column = Column(String(255), nullable=True)
    sku_column = Column(String(255), nullable=True)
    row_count = Column(Integer, nullable=False, default=0)
    file_hash = Column(String(64), nullable=True)
    updated_at = Column(DateTime, default=datetime.now, onupdate=datetime.now)


class DetailSkuCategory(Base):
    """由当前分类 Excel 全量维护的 SKU 大类/小类关系。"""

    __tablename__ = "detail_sku_categories"

    sku = Column(String(255), primary_key=True)
    major_category = Column(String(255), nullable=False, index=True)
    minor_category = Column(String(255), nullable=False, index=True)
    source_row = Column(Integer, nullable=False)
    import_version = Column(Integer, nullable=False, index=True)
    updated_at = Column(DateTime, default=datetime.now, onupdate=datetime.now)


class DetailSkuCategoryDecision(Base):
    """人工确认或任务链唯一分类推断，不受分类 Excel 全量替换直接删除。"""

    __tablename__ = "detail_sku_category_decisions"

    sku = Column(String(255), primary_key=True)
    major_category = Column(String(255), nullable=False, index=True)
    minor_category = Column(String(255), nullable=False, index=True)
    origin = Column(String(20), nullable=False, index=True)  # manual / inferred
    root_task_id = Column(String(36), nullable=True, index=True)
    source_task_id = Column(String(36), nullable=True, index=True)
    updated_at = Column(DateTime, default=datetime.now, onupdate=datetime.now)


class DetailSkuCategoryConflict(Base):
    """任务链中无法唯一推断分类、等待人工处理的 SKU。"""

    __tablename__ = "detail_sku_category_conflicts"

    sku = Column(String(255), primary_key=True)
    root_task_id = Column(String(36), nullable=False, index=True)
    source_task_id = Column(String(36), nullable=False, index=True)
    conflict_type = Column(String(20), nullable=False)  # multiple / no_evidence
    candidates_json = Column(Text, nullable=False, default="[]")
    updated_at = Column(DateTime, default=datetime.now, onupdate=datetime.now)


class DetailSkuParameter(Base):
    """面向设计查询的 SKU 有序参数目录。"""

    __tablename__ = "detail_sku_parameters"
    __table_args__ = (
        UniqueConstraint("sku", "position", name="uq_detail_sku_parameter_position"),
        Index("ix_detail_sku_parameter_source", "source_task_id", "sku"),
    )

    id = Column(String(36), primary_key=True, default=generate_uuid)
    sku = Column(String(255), nullable=False, index=True)
    position = Column(Integer, nullable=False)
    source_path = Column(String(800), nullable=False)
    parameter_value = Column(Text, nullable=True)
    source_task_id = Column(String(36), nullable=False, index=True)
    source_table_name = Column(String(255), nullable=True)
    source_file = Column(String(500), nullable=True)
    # 历史目录迁移中若用户明确采用旧标准路径，仅对该 SKU 参数生效，避免改写
    # 全局相似组并影响其他任务。
    standard_path_override = Column(String(800), nullable=True)
    source_completed_at = Column(DateTime, nullable=False, index=True)
    updated_at = Column(DateTime, default=datetime.now, onupdate=datetime.now)


class DetailCatalogMigrationConflict(Base):
    """历史详情目录迁移中按品类等待人工确认的字段映射冲突。"""

    __tablename__ = "detail_catalog_migration_conflicts"
    __table_args__ = (
        UniqueConstraint(
            "migration_key", "major_category", "minor_category", "source_path",
            name="uq_detail_catalog_migration_conflict",
        ),
        Index(
            "ix_detail_catalog_migration_conflict_category",
            "status", "major_category", "minor_category",
        ),
    )

    id = Column(String(36), primary_key=True, default=generate_uuid)
    migration_key = Column(String(80), nullable=False, index=True)
    major_category = Column(String(255), nullable=False)
    minor_category = Column(String(255), nullable=False)
    source_path = Column(String(800), nullable=False)
    legacy_target_path = Column(String(800), nullable=True)
    current_action = Column(String(20), nullable=True)
    current_target_path = Column(String(800), nullable=True)
    affected_rows_json = Column(Text, nullable=False, default="[]")
    status = Column(String(20), nullable=False, default="pending", index=True)
    resolved_at = Column(DateTime, nullable=True)


class DetailCatalogPathIndexState(Base):
    """详情路径预计算索引的活动代次与待重建范围。"""

    __tablename__ = "detail_catalog_path_index_state"

    id = Column(Integer, primary_key=True, default=1)
    active_generation = Column(Integer, nullable=False, default=0)
    request_version = Column(Integer, nullable=False, default=0)
    built_request_version = Column(Integer, nullable=False, default=0)
    status = Column(String(20), nullable=False, default="empty")
    pending_full = Column(Boolean, nullable=False, default=True)
    pending_categories_json = Column(Text, nullable=False, default="[]")
    last_mode = Column(String(20), nullable=True)
    last_duration_ms = Column(Integer, nullable=True)
    error_message = Column(Text, nullable=True)
    built_at = Column(DateTime, nullable=True)
    updated_at = Column(DateTime, default=datetime.now, onupdate=datetime.now)


class DetailCatalogCategoryIndex(Base):
    """按索引代次保存大类、小类及其 SKU 数量。"""

    __tablename__ = "detail_catalog_category_index"
    __table_args__ = (
        UniqueConstraint(
            "generation", "major_category", "minor_category",
            name="uq_detail_catalog_category_generation",
        ),
        Index(
            "ix_detail_catalog_category_lookup",
            "generation", "major_category", "minor_category",
        ),
    )

    id = Column(String(36), primary_key=True, default=generate_uuid)
    generation = Column(Integer, nullable=False, index=True)
    major_category = Column(String(255), nullable=False)
    minor_category = Column(String(255), nullable=False)
    sku_count = Column(Integer, nullable=False, default=0)


class DetailCatalogPathIndex(Base):
    """按分类和稳定顺序保存详情页标准字段路径。"""

    __tablename__ = "detail_catalog_path_index"
    __table_args__ = (
        UniqueConstraint(
            "generation", "major_category", "minor_category", "standard_path",
            name="uq_detail_catalog_path_generation",
        ),
        Index(
            "ix_detail_catalog_path_lookup",
            "generation", "major_category", "minor_category", "position",
        ),
        Index(
            "ix_detail_catalog_path_levels",
            "generation", "major_category", "minor_category", "primary_title", "secondary_title",
        ),
    )

    id = Column(String(36), primary_key=True, default=generate_uuid)
    generation = Column(Integer, nullable=False, index=True)
    major_category = Column(String(255), nullable=False)
    minor_category = Column(String(255), nullable=False)
    standard_path = Column(String(800), nullable=False)
    primary_title = Column(String(255), nullable=False)
    secondary_title = Column(String(255), nullable=False)
    parameter_name = Column(String(255), nullable=False)
    position = Column(Integer, nullable=False)
    sku_count = Column(Integer, nullable=False, default=0)
