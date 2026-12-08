"""
飞书参数字段管理系统 - FastAPI 后端
"""
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from contextlib import asynccontextmanager
from contextlib import suppress
import asyncio
import logging
from threading import Thread

from config import settings
from database import init_db
from api import tasks, files, config, sse, sync, lark, field_mappings, field_mapping_groups, field_ordering, detail_catalog, product_detail
from api import global_ai_review
from api import meeting_review


logger = logging.getLogger(__name__)


async def _run_global_scan_schedule() -> None:
    """每周扫描与手动扫描共用服务；等待期间不占用请求线程。"""
    from features.field_review.global_ai_review_service import scheduler_tick

    while True:
        await asyncio.sleep(30)
        try:
            await asyncio.to_thread(scheduler_tick)
        except Exception:
            logger.exception("全局字段每周扫描触发失败")


def _run_initial_migrations() -> None:
    """执行必须在服务监听前完成的轻量数据库迁移。"""
    from database import SessionLocal
    from features.field_review.global_mapping_service import migrate_legacy_global_mappings
    from features.field_review.similarity_group_service import (
        ensure_auto_major_rules_retired, ensure_major_rules_migrated, ensure_v5_migrated,
    )

    with SessionLocal() as db:
        migrate_legacy_global_mappings(db)
        migration_report = ensure_v5_migrated(db)
        logger.info("V5 全局相似组迁移报告：%s", migration_report)
        major_report = ensure_major_rules_migrated(db)
        logger.info("存量小类规则回填报告：%s", major_report)
        retired_report = ensure_auto_major_rules_retired(db)
        logger.info("旧自动大类规则撤销报告：%s", retired_report)


def _run_history_backfills() -> None:
    """在后台回填历史产物；失败只记录日志，不能影响 API 可用性。"""
    from database import SessionLocal
    from features.field_review.mapping_review_v5_service import backfill_similarity_group_member_samples
    from features.detail_catalog.detail_catalog_service import backfill_detail_sku_catalog

    try:
        with SessionLocal() as db:
            provenance_report = backfill_similarity_group_member_samples(db)
            logger.info("V5 成员历史图片地址回填报告：%s", provenance_report)
            catalog_report = backfill_detail_sku_catalog(db)
            logger.info("详情页 SKU 查询目录回填报告：%s", catalog_report)
    except Exception:
        logger.exception("后台历史数据回填失败")


def _fail_interrupted_tasks() -> None:
    """进程重启后，旧进程的后台线程已消失，不能继续展示为运行中。"""
    from datetime import datetime
    from database import SessionLocal
    from schemas.task import Task, TaskStep, TaskConfigSnapshot

    with SessionLocal() as db:
        tasks = db.query(Task).filter(Task.status == "running").all()
        for task in tasks:
            snapshot = db.query(TaskConfigSnapshot).filter(TaskConfigSnapshot.task_id == task.id).first()
            if snapshot and snapshot.task_type == "product_detail_batch":
                from features.product_detail.batch_service import interrupt_operation
                try:
                    interrupt_operation(db, task.id)
                    continue
                except Exception:
                    logger.exception("恢复批量参数图审核状态失败：%s", task.id)
            task.status = "failed"
            task.updated_at = datetime.now()
            for step in db.query(TaskStep).filter(TaskStep.task_id == task.id, TaskStep.status == "running"):
                step.status = "failed"
                step.message = "服务重启，任务已中断，请重试"
                step.error = step.message
        if tasks:
            db.commit()
            logger.warning("已将 %s 个中断的后台任务标记为失败", len(tasks))


@asynccontextmanager
async def lifespan(app: FastAPI):
    """应用生命周期管理"""
    # 启动时
    init_db()
    # 必要的数据库迁移保持同步；扫描历史任务文件的回填则不应阻塞健康检查。
    _run_initial_migrations()
    _fail_interrupted_tasks()
    from features.field_review.similarity_group_service import warm_similarity_tokenizer
    warm_similarity_tokenizer()
    # OCR 是可选能力：启动时检查并记录状态，但不阻断纯 AI 任务。
    from features.parameter_extraction.ocr_extractor import OcrMarkdownExtractor
    try:
        executable = OcrMarkdownExtractor.validate_environment()
        logger.info("MinerU OCR 已就绪：%s", executable)
    except ValueError as error:
        logger.warning("MinerU OCR 当前不可用：%s", error)
    Thread(
        target=_run_history_backfills,
        name="history-data-backfill",
        daemon=True,
    ).start()
    scan_scheduler = asyncio.create_task(_run_global_scan_schedule())
    image_queue = None
    if settings.LARK_IMAGE_QUEUE_BASE and settings.LARK_IMAGE_QUEUE_TABLE and settings.LARK_IMAGE_QUEUE_SOURCE_TASK:
        from features.product_detail.lark_image_queue import run_queue
        image_queue = asyncio.create_task(run_queue())
    try:
        yield
    finally:
        if image_queue:
            image_queue.cancel()
            with suppress(asyncio.CancelledError):
                await image_queue
        scan_scheduler.cancel()
        with suppress(asyncio.CancelledError):
            await scan_scheduler


# 创建 FastAPI 应用
app = FastAPI(
    title="飞书参数字段管理系统",
    description="从典型SKU表读取参数图 → 大模型提取参数 → 人工审核 → 同步到飞书多维表格",
    version="0.1.0",
    lifespan=lifespan
)

# 配置 CORS
app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://localhost:3000", "http://127.0.0.1:3000"],
    allow_origin_regex=settings.CORS_ALLOW_ORIGIN_REGEX,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)
app.add_middleware(GZipMiddleware, minimum_size=1000)

# 注册路由
app.include_router(tasks.router)
app.include_router(files.router)
app.include_router(config.router)
app.include_router(sse.router)
app.include_router(sync.router)
app.include_router(lark.router)
app.include_router(field_mappings.router)
app.include_router(field_mapping_groups.router)
app.include_router(field_mapping_groups.version_router)
app.include_router(field_ordering.router)
app.include_router(detail_catalog.router)
app.include_router(product_detail.router)
app.include_router(global_ai_review.router)
app.include_router(meeting_review.router)


@app.get("/")
def root():
    """根路径"""
    return {
        "name": "飞书参数字段管理系统",
        "version": "0.1.0",
        "docs": "/docs"
    }


@app.get("/health")
def health():
    """健康检查"""
    return {"status": "healthy"}


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(
        "main:app",
        host=settings.HOST,
        port=settings.PORT,
        reload=settings.DEBUG
    )
