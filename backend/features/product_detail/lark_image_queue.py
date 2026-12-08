"""从飞书中转表读取参数图重跑请求。"""

import asyncio
import logging
import re

from components.lark_client import LarkApiError, LarkClient
from config import settings
from database import SessionLocal
from features.shared.parameter_matcher import cell_text, normalize_sku

from . import batch_service, batch_store

logger = logging.getLogger(__name__)

FIELDS = ["task_type", "source_app_token", "source_table_id", "source_record_id", "sku", "status",
          "generation_task_id"]
PENDING = "待执行"
RUNNING = "执行中"


class ImageQueue:
    def __init__(self):
        self.base = settings.LARK_IMAGE_QUEUE_BASE
        self.table = settings.LARK_IMAGE_QUEUE_TABLE
        self.source_task = settings.LARK_IMAGE_QUEUE_SOURCE_TASK
        self.client = LarkClient()

    def _update(self, record_id, **fields):
        self.client.batch_update_records(self.base, self.table, {record_id: fields})

    def _source_status(self, target, status):
        if not settings.LARK_IMAGE_QUEUE_REPORT_SOURCE_STATUS:
            return True
        base, table, record_id = target
        try:
            self.client.batch_update_records(base, table, {record_id: {batch_service.REQUEST_STATUS_FIELD: status}})
        except Exception:
            logger.exception("飞书来源记录请求状态回填失败：%s", record_id)
            return False
        return True

    def _finish(self, queue_id, target, status, *, source_status=None, error="", **fields):
        if not self._source_status(target, source_status or status):
            error = "；".join(filter(None, [error, "A 表请求状态回填失败"]))[-1000:]
        self._update(queue_id, status=status, error=error, **fields)

    def _find_source(self, db, target, sku):
        base, table, record_id = target
        source = batch_store.metadata(db, self.source_task)
        if (base, table) == (source["base_token"], source["table_id"]):
            rows = batch_store.records(db, self.source_task, [record_id])
            if rows and rows[0]["sku"] == sku and rows[0].get("generated"):
                return self.source_task
        return batch_store.image_queue_source(db, base, table, record_id, sku)

    def _missing_source(self, queue_id, target, sku):
        base, table, record_id = target
        if not (re.fullmatch(r"[A-Za-z0-9]+", base) and re.fullmatch(r"tbl[A-Za-z0-9]+", table)
                and re.fullmatch(r"rec[A-Za-z0-9]+", record_id)):
            raise ValueError("来源数据表或记录 ID 无效")
        try:
            record = self.client.get_record(base, table, record_id, field_names=["商品编号"])
        except LarkApiError:
            raise ValueError("来源记录无法读取") from None
        if normalize_sku(cell_text(record.get("fields", {}).get("商品编号"))) != sku:
            raise ValueError("来源记录的商品编号和请求不一致")
        self._finish(queue_id, target, "失败", source_status="生成失败 · 未找到历史成图",
                     error="该记录没有可用于重跑的历史生成批次，请先生成一次参数图")

    def _run(self, queue_id):
        fresh = self.client.get_record(self.base, self.table, queue_id, field_names=FIELDS)
        fields = {name: cell_text(value).strip() for name, value in fresh["fields"].items()}
        if fields.get("task_type") != "image_process" or fields.get("status") not in {PENDING, RUNNING}:
            return

        base, table, source_record = (fields.get(key, "") for key in
                                      ("source_app_token", "source_table_id", "source_record_id"))
        target = (base, table, source_record)
        sku = normalize_sku(fields.get("sku", ""))
        if not all(target) or not sku:
            raise ValueError("生成请求缺少来源表、记录或商品编号")
        with SessionLocal() as db:
            child_id = fields.get("generation_task_id")
            if child_id:
                child = batch_store.metadata(db, child_id)
                summaries = batch_store.summaries(db, child_id)
                if ((child.get("base_token"), child.get("table_id")) != (base, table)
                        or not child.get("source_task_id") or not child.get("image_queue_signature")
                        or [(row["record_id"], row["sku"]) for row in summaries] != [(source_record, sku)]):
                    raise ValueError("队列中的生成任务不属于该来源记录")
            else:
                source_task = self._find_source(db, target, sku)
                if not source_task:
                    self._missing_source(queue_id, target, sku)
                    return
                self._source_status(target, "已受理")
                try:
                    child_id = batch_service.create_queued_rerun(db, source_task, source_record)
                except ValueError as error:
                    self._finish(queue_id, target, "失败", source_status="生成失败 · 请检查附件和来源记录",
                                 error=str(error)[:1000])
                    return
                child = batch_store.metadata(db, child_id)

        self._update(queue_id, status=RUNNING, generation_task_id=child_id, error="")
        operation = child.get("operation")
        if operation in {"prepare", "publish"}:
            self._source_status(target, "生成中" if operation == "prepare" else "写回中")
            batch_service.run_operation(child_id)

        with SessionLocal() as db:
            row, = batch_store.records(db, child_id)
            if (settings.LARK_IMAGE_QUEUE_AUTO_PUBLISH and row["status"] in {"needs_review", "approved"}
                    and row.get("generated") and not row.get("warnings")):
                ids = [row["record_id"]]
                revisions = {row["record_id"]: row["revision"]}
                if row["status"] == "needs_review":
                    batch_service.review_action(db, child_id, ids, "approve", revisions)
                batch_service.reserve(db, child_id, "publish", ids, revisions, generated_only=True)
                self._source_status(target, "写回中")
                batch_service.run_operation(child_id)
                db.expire_all()
                row, = batch_store.records(db, child_id)
        details = "；".join(row.get("issues") or [])[:1000]
        if row["status"] == "prepare_failed":
            self._finish(queue_id, target, "失败", source_status="生成失败 · 请检查附件或查看队列记录",
                         error=details or "生成失败")
            return
        if not row.get("generated"):
            self._finish(queue_id, target, "待处理", source_status="待处理 · 尚无可审核的生成图",
                         error=details or "尚无可审核的生成图")
            return
        review_url = f"{settings.LARK_IMAGE_QUEUE_REVIEW_URL.rstrip('/')}/product-detail-generator/batch/{child_id}"
        status = {"blocked": "待处理", "publish_failed": "写回失败", "published": "已写回"}.get(row["status"], "待审核")
        notes = details or "；".join(row.get("warnings") or [])[:1000]
        source_status = {"待处理": "待处理 · 请查看审核结果", "写回失败": "写回失败 · 请查看审核结果"}.get(status)
        self._finish(queue_id, target, status, source_status=source_status, review_url=review_url, error=notes)

    def poll(self):
        rows = self.client.list_records(
            self.base, self.table, field_names=["status"], filter_spec={"logic": "or", "conditions": [
                ["status", "==", PENDING], ["status", "==", RUNNING],
            ]},
        )
        for row in rows:
            queue_id = row["record_id"]
            try:
                self._run(queue_id)
            except ValueError as error:
                self._update(queue_id, status="失败", error=str(error)[:1000])
            except Exception:
                logger.exception("飞书图片任务读取或回写失败，将在下一轮重试：%s", queue_id)


async def run_queue():
    while True:
        try:
            await asyncio.to_thread(lambda: ImageQueue().poll())
        except Exception:
            logger.exception("飞书图片任务队列读取失败，将在下一轮重试")
        await asyncio.sleep(max(5, settings.LARK_IMAGE_QUEUE_INTERVAL))
