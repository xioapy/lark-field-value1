"""字段审核必须等全部路径和参数图就绪，选图只允许当前详情目录。"""
import asyncio
import json
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import BackgroundTasks, HTTPException
from PIL import Image
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from components.lark_client import LarkApiError
from api.tasks import (
    confirm_field_images, get_field_image_scan, get_field_processed_image, preview_field_manual_images, rescan_field_images, set_field_image_sku_ignored, run_task,
    save_field_manual_images, rerun_mapping_review_sku_with_manual_images,
)
from database import Base
from models.task import FieldImageIgnoreRequest, FieldImageRescanRequest, ManualSkuRerunRequest
from schemas.task import Task, TaskConfigSnapshot, TaskStep
from features.parameter_extraction.field_image_scan import (
    field_review_image_candidates, load_image_scan, manual_image_preview, prepare_pending_manual_images,
    prepare_mapping_review_sku_rerun, save_manual_images,
)
from features.review_data.field_task_artifacts import field_task_directory, image_scan_path, save_image_scan, task_json_path
from features.workflow.field_workflow_executor import FieldWorkflowExecutor
from features.parameter_extraction.markdown_artifacts import build_markdown_artifact
from features.parameter_extraction.field_image_scan import reusable_image_contexts
from features.parameter_extraction.parameter_extractor import ExtractionOutput
from features.parameter_extraction.image_processor import ImageProcessor
from models.task import Parameter


@pytest.mark.parametrize("blocked_attempts", [2, 8])
def test_scan_checkpoint_retries_file_occupation_and_preserves_data(tmp_path, monkeypatch, blocked_attempts):
    path = tmp_path / "image_scan.json"
    path.write_text('{"old": true}', encoding="utf-8")
    replace = Path.replace
    attempts = []
    def blocked_replace(temporary, target):
        attempts.append(temporary)
        assert temporary != path.with_suffix('.json.tmp')
        if len(attempts) <= blocked_attempts:
            raise PermissionError(5, '拒绝访问')
        return replace(temporary, target)
    monkeypatch.setattr(Path, "replace", blocked_replace)
    monkeypatch.setattr("features.review_data.field_task_artifacts.time.sleep", lambda _: None)
    if blocked_attempts == 8:
        with pytest.raises(PermissionError):
            save_image_scan(path, {"new": "已完成"})
        assert json.loads(path.read_text(encoding="utf-8")) == {"old": True}
        assert json.loads(attempts[-1].read_text(encoding="utf-8")) == {"new": "已完成"}
        assert len(attempts) == 8
    else:
        save_image_scan(path, {"new": "已完成"})
        assert json.loads(path.read_text(encoding="utf-8")) == {"new": "已完成"}
        assert len(attempts) == 3
        assert not list(tmp_path.glob('*.tmp'))


def test_no_detail_directory_lists_current_path_and_child_images_for_manual_review(tmp_path, monkeypatch):
    monkeypatch.setattr("features.review_data.field_task_artifacts.settings.TASKS_DIR", tmp_path / "tasks")
    root = tmp_path / "sku"
    child = root / "主图"
    child.mkdir(parents=True)
    direct_image = root / "参数.jpg"
    child_image = child / "参数.png"
    direct_image.write_bytes(b"image")
    child_image.write_bytes(b"image")
    (root / "说明.txt").write_text("ignore", encoding="utf-8")
    directory, images, fallback = field_review_image_candidates(str(root))
    assert (directory, images, fallback) == (root, [direct_image, child_image], True)

    task = SimpleNamespace(id="fallback", name="选图")
    save_image_scan(image_scan_path(task), {
        "contexts": [{"sku": "123", "record_id": "rec", "path": str(root)}],
        "missing_skus": [], "unavailable_skus": ["123"], "manual_selections": {},
    })
    preview, image_map = manual_image_preview(task, "123")
    assert [item.filename for item in preview.images] == ["参数.jpg", str(Path("主图") / "参数.png")]
    with pytest.raises(ValueError, match="有效"):
        save_manual_images(task, "123", ["outside"])
    save_manual_images(task, "123", [next(key for key, path in image_map.items() if path == child_image)])
    assert load_image_scan(task)["manual_selections"]["rec"]["image_paths"] == [str(child_image)]

    detail = root / "详情"
    detail.mkdir()
    detail_image = detail / "详情.jpg"
    detail_image.write_bytes(b"image")
    assert field_review_image_candidates(str(root)) == (detail, [detail_image], False)


def test_fallback_auto_processor_stitches_detected_images(tmp_path):
    root = tmp_path / "sku"
    child = root / "主图"
    child.mkdir(parents=True)
    first, second, cover = root / "参数1.jpg", child / "参数2.jpg", child / "封面.jpg"
    for path in (first, second, cover):
        Image.new("RGB", (16, 12), "white").save(path)
    processor = ImageProcessor(confidence_threshold=1.0)
    processor.confidence_threshold = 0.65
    processor.output_dir = tmp_path / "output"
    processor.output_stem = "sku"

    result = processor.process_candidate_images(str(root), [cover, second, first], category="设备")

    assert result["processing_mode"] == "fallback-auto"
    assert result["detail_images"] == [str(first), str(second)]
    assert Path(result["long_image_path"]).is_file()
    with Image.open(result["long_image_path"]) as stitched:
        assert stitched.size == (16, 24)


def test_no_detail_directory_auto_stitches_and_manual_selection_can_override(tmp_path, monkeypatch):
    monkeypatch.setattr("features.review_data.field_task_artifacts.settings.TASKS_DIR", tmp_path / "tasks")
    root = tmp_path / "sku"
    child = root / "主图"
    child.mkdir(parents=True)
    image = child / "1.jpg"
    image.write_bytes(b"image")
    task = SimpleNamespace(id="fallback-pipeline", name="选图")
    executor = FieldWorkflowExecutor.__new__(FieldWorkflowExecutor)
    executor.task, executor.task_id = task, task.id
    executor._ensure_active = lambda: None
    executor._step = lambda *args: None
    records = [{"record_id": "rec", "sku": "123", "path": str(root), "table_name": "test"}]
    scan_path = image_scan_path(task)
    scan_path.parent.mkdir(parents=True)
    processed = []
    automatic = []
    def auto_process(path, images, *, category):
        automatic.append((path, images, category))
        return {"long_image_path": str(tmp_path / "auto-long.jpg"), "detail_images": [str(image)]}
    monkeypatch.setattr("features.workflow.field_workflow_executor.create_image_processor", lambda **kwargs: SimpleNamespace(process_candidate_images=auto_process))
    def process(_processor, _contexts, manual_image_selection=None):
        processed.append(manual_image_selection)
        return [{"long_image_path": str(tmp_path / "long.jpg"), "detail_images": manual_image_selection["image_paths"]}]
    executor._process_lark_context_images = process
    executor._load_model_settings = lambda _: SimpleNamespace(image_extraction=SimpleNamespace(model="test", thinking_enabled=False, temperature=0))
    monkeypatch.setattr("features.workflow.field_workflow_executor.ImageMarkdownExtractor", lambda **kwargs: SimpleNamespace(ocr=None))
    async def extract_one(_extractor, items, *args, **kwargs):
        items[0]["parameters"] = [{"参数名称": "型号", "参数值": "123"}]
        items[0]["extraction_result"] = {"status": "completed", "markdown": "型号：123"}
        return items
    executor._extract_contexts = extract_one

    scan = {"contexts": records, "missing_skus": [], "unavailable_skus": [], "manual_selections": {}}
    assert asyncio.run(executor._scan_extract_pipeline({}, records, {}, {}, scan, scan_path)) == records
    assert automatic == [(str(root), [image], "test")]
    assert load_image_scan(task)["unavailable_skus"] == []
    assert load_image_scan(task)["fallback_skus"] == ["123"]
    assert processed == []

    preview, image_map = manual_image_preview(task, "123")
    save_manual_images(task, "123", [next(key for key, path in image_map.items() if path == image)])
    manual = load_image_scan(task)["manual_selections"]
    scan = {"contexts": records, "missing_skus": [], "unavailable_skus": [], "manual_selections": manual}
    assert asyncio.run(executor._scan_extract_pipeline({}, records, {}, manual, scan, scan_path)) == records
    assert processed == [{"sku": "123", "image_paths": [str(image)]}]
    assert load_image_scan(task)["unavailable_skus"] == []


def test_no_detail_directory_without_auto_match_still_allows_manual_selection(tmp_path, monkeypatch):
    monkeypatch.setattr("features.review_data.field_task_artifacts.settings.TASKS_DIR", tmp_path / "tasks")
    root = tmp_path / "sku"
    root.mkdir()
    image = root / "01.jpg"
    image.write_bytes(b"image")
    task = SimpleNamespace(id="no-auto-match", name="选图")
    executor = FieldWorkflowExecutor.__new__(FieldWorkflowExecutor)
    executor.task, executor.task_id = task, task.id
    executor._ensure_active = lambda: None
    executor._step = lambda *args: None
    executor._process_lark_context_images = lambda *_args, **_kwargs: pytest.fail("不应自动提取未选中的图")
    monkeypatch.setattr("features.workflow.field_workflow_executor.create_image_processor", lambda **kwargs: SimpleNamespace(
        process_candidate_images=lambda *_args, **_kwargs: {"long_image_path": None, "detail_images": []},
    ))
    records = [{"record_id": "rec", "sku": "123", "path": str(root), "table_name": "test"}]
    scan_path = image_scan_path(task)
    scan_path.parent.mkdir(parents=True)
    scan = {"contexts": records, "missing_skus": [], "unavailable_skus": [], "manual_selections": {}}
    assert asyncio.run(executor._scan_extract_pipeline({}, records, {}, {}, scan, scan_path)) == []
    assert load_image_scan(task)["fallback_skus"] == ["123"]
    assert load_image_scan(task)["unavailable_skus"] == ["123"]
    assert manual_image_preview(task, "123")[0].images[0].filename == "01.jpg"


def test_processed_fallback_image_preview_only_serves_own_task_artifact(tmp_path, monkeypatch):
    monkeypatch.setattr("features.review_data.field_task_artifacts.settings.TASKS_DIR", tmp_path / "tasks")
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        task = Task(name="预览", status="awaiting_review")
        db.add(task)
        db.flush()
        db.add(TaskConfigSnapshot(task_id=task.id, task_type="sku_field_review", config_json="{}"))
        db.commit()
        image = field_task_directory(task) / "image" / "123_long.jpg"
        image.parent.mkdir(parents=True)
        image.write_bytes(b"image")
        scan_path = image_scan_path(task)
        scan = {"contexts": [{"sku": "123", "record_id": "rec", "image_result": {"long_image_path": str(image)}}],
                "missing_skus": [], "unavailable_skus": [], "fallback_skus": ["123"], "manual_selections": {}}
        save_image_scan(scan_path, scan)
        assert get_field_image_scan(task.id, db)["processed_skus"] == ["123"]
        assert get_field_processed_image(task.id, "123", db).path == str(image)
        scan["contexts"][0].pop("image_result")
        save_image_scan(scan_path, scan)
        assert get_field_image_scan(task.id, db)["unavailable_skus"] == ["123"]
        assert get_field_image_scan(task.id, db)["ready_for_review"] is False
        outside = tmp_path / "outside.jpg"
        outside.write_bytes(b"image")
        scan["contexts"][0]["image_result"] = {}
        scan["contexts"][0]["image_result"]["long_image_path"] = str(outside)
        save_image_scan(scan_path, scan)
        assert get_field_image_scan(task.id, db)["processed_skus"] == []
        with pytest.raises(HTTPException, match="不存在"):
            get_field_processed_image(task.id, "123", db)


def test_rescan_uses_own_saved_records_when_lark_user_authorization_expires(tmp_path, monkeypatch):
    monkeypatch.setattr("features.review_data.field_task_artifacts.settings.TASKS_DIR", tmp_path / "tasks")
    task = SimpleNamespace(id="authorization-expired", name="选图", lark_url="url")
    record = {"table_id": "table", "view_id": "view", "record_id": "rec", "sku": "123", "path": str(tmp_path / "sku")}
    scan_path = image_scan_path(task)
    save_image_scan(scan_path, {"contexts": [record], "manual_selections": {}})
    executor = FieldWorkflowExecutor.__new__(FieldWorkflowExecutor)
    executor.task, executor.task_id = task, task.id
    executor._ensure_active = lambda: None
    steps = []
    executor._step = lambda *args: steps.append(args)
    class ExpiredClient:
        def resolve_url(self, _url):
            raise LarkApiError("need_user_authorization")
    monkeypatch.setattr("features.workflow.field_workflow_executor.LarkClient", ExpiredClient)
    async def inspect_scan(_config, contexts, *_args):
        assert contexts == [record]
        raise RuntimeError("使用已保存路径补扫")
    executor._scan_extract_pipeline = inspect_scan
    config = {"fill_config": {"tables": [{"table_id": "table", "view_id": "view"}]}}
    with pytest.raises(RuntimeError, match="使用已保存路径补扫"):
        asyncio.run(executor._run_sku_review(config))
    assert "沿用本任务已保存" in steps[0][3]

    save_image_scan(scan_path, {"contexts": [{**record, "view_id": "other"}], "manual_selections": {}})
    with pytest.raises(LarkApiError, match="need_user_authorization"):
        asyncio.run(executor._run_sku_review(config))


def test_scan_blocks_all_missing_then_all_unavailable_and_reuses_manual_choice(tmp_path, monkeypatch):
    monkeypatch.setattr("features.review_data.field_task_artifacts.settings.TASKS_DIR", tmp_path / "tasks")
    monkeypatch.setattr("features.workflow.field_workflow_executor.LarkClient", lambda: SimpleNamespace(resolve_url=lambda _: {"base_token": "base"}))
    executor = FieldWorkflowExecutor.__new__(FieldWorkflowExecutor)
    executor.task_id = "unique-id"
    executor.task = SimpleNamespace(id=executor.task_id, name="任务", lark_url="url")
    executor._ensure_active = lambda: None
    executor._step = lambda *args: None
    pauses = []
    executor._pause_for_review = lambda *args: pauses.append(args)
    parents = [tmp_path / "sku1", tmp_path / "sku2"]
    records = [{"record_id": str(i), "sku": f"1000{i}", "path": str(parent), "table_name": "table"}
               for i, parent in enumerate(parents)]
    executor._read_contexts = lambda *args, **kwargs: records
    processed = []
    processor = SimpleNamespace()
    executor._create_image_processor = lambda _: processor
    monkeypatch.setattr("features.workflow.field_workflow_executor.create_image_processor", lambda **kwargs: processor)
    def process(_processor, contexts, manual_image_selection=None):
        processed.append(manual_image_selection)
        return [{"long_image_path": "manual.jpg" if manual_image_selection else None}]
    executor._process_lark_context_images = process
    executor._load_model_settings = lambda _: SimpleNamespace(image_extraction=SimpleNamespace(model="test", thinking_enabled=False, temperature=0))
    monkeypatch.setattr("features.workflow.field_workflow_executor.ImageMarkdownExtractor", lambda **kwargs: SimpleNamespace(ocr=None))
    async def extract_one(_extractor, items, *args, **kwargs):
        items[0]["parameters"] = [{"参数名称": "名称", "参数值": "test"}]
        items[0]["extraction_result"] = {"status": "completed", "markdown": "缓存", "parameters": items[0]["parameters"]}
        return items
    executor._extract_contexts = extract_one
    config = {"fill_config": {"tables": [{}]}}

    asyncio.run(executor._run_sku_review(config))
    assert load_image_scan(executor.task)["missing_skus"] == ["10000", "10001"]
    assert processed == []  # 详情目录未齐全时不进入识图。
    for parent in parents:
        (parent / "详情").mkdir(parents=True)
    asyncio.run(executor._run_sku_review(config))
    assert load_image_scan(executor.task)["missing_skus"] == []
    assert load_image_scan(executor.task)["unavailable_skus"] == ["10000", "10001"]
    assert all(step == "image_process" for step, _ in pauses)

    image = parents[0] / "详情" / "1.jpg"
    image.write_bytes(b"image")
    scan = load_image_scan(executor.task)
    scan["manual_selections"] = {"0": {"path": records[0]["path"], "image_paths": [str(image)]}}
    image_scan_path(executor.task).write_text(json.dumps(scan), encoding="utf-8")
    asyncio.run(executor._run_sku_review(config))
    assert load_image_scan(executor.task)["unavailable_skus"] == ["10001"]
    assert processed[-2]["image_paths"] == [str(image)]
    image.unlink()  # 已删除的人工选择不能绕过扫描。
    processed_before = len(processed)
    asyncio.run(executor._run_sku_review({**config, "manual_image_skus": ["10000"]}))
    assert load_image_scan(executor.task)["unavailable_skus"] == ["10000", "10001"]
    assert len(processed) == processed_before + 1  # 另一 SKU 仍尝试自动找图；预选 SKU 不回退。
    asyncio.run(executor._run_sku_review(config))
    assert load_image_scan(executor.task)["unavailable_skus"] == ["10000", "10001"]

    executor._process_lark_context_images = lambda *args, **kwargs: [{"long_image_path": str(tmp_path / "ready.jpg")}]
    executor._load_model_settings = lambda _: SimpleNamespace(image_extraction=SimpleNamespace(model="test", thinking_enabled=False, temperature=0))
    monkeypatch.setattr("features.workflow.field_workflow_executor.ImageMarkdownExtractor", lambda **kwargs: SimpleNamespace(ocr=None))
    async def reached_extraction(*args, **kwargs):
        raise RuntimeError("全部就绪，进入提取")
    executor._extract_contexts = reached_extraction
    with pytest.raises(RuntimeError, match="全部就绪，进入提取"):
        asyncio.run(executor._run_sku_review(config))
    assert load_image_scan(executor.task)["unavailable_skus"] == []


def test_manual_selection_is_scoped_and_rescan_cannot_start_twice(tmp_path, monkeypatch):
    monkeypatch.setattr("features.review_data.field_task_artifacts.settings.TASKS_DIR", tmp_path / "tasks")
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        task = Task(name="审核", status="awaiting_review")
        db.add(task)
        db.flush()
        db.add(TaskConfigSnapshot(task_id=task.id, task_type="sku_field_review", config_json="{}"))
        db.add(TaskStep(task_id=task.id, step="image_process", status="awaiting_review"))
        db.commit()
        detail = tmp_path / "product" / "详情"
        detail.mkdir(parents=True)
        Image.new("RGB", (16, 12), "white").save(detail / "参数.jpg")
        path = image_scan_path(task)
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps({"contexts": [{"sku": "123", "record_id": "rec", "path": str(detail.parent)}],
                                    "missing_skus": [], "unavailable_skus": ["123"], "manual_selections": {}}), encoding="utf-8")
        preview, _ = manual_image_preview(task, "123")
        with pytest.raises(ValueError):
            manual_image_preview(task, "other-sku")
        with pytest.raises(HTTPException):
            save_field_manual_images(task.id, ManualSkuRerunRequest(sku="123", image_ids=["invalid"]), db)
        save_field_manual_images(task.id, ManualSkuRerunRequest(sku="123", image_ids=[preview.images[0].id]), db)
        scan = load_image_scan(task)
        assert scan["manual_selections"]["rec"]["image_paths"] == [str(detail / "参数.jpg")]
        assert scan["unavailable_skus"] == [], scan["contexts"][0]["image_result"]
        assert Path(scan["contexts"][0]["image_result"]["long_image_path"]).is_file()
        assert get_field_image_scan(task.id, db)["ready_for_review"] is True
        background = BackgroundTasks()
        rescan_field_images(task.id, background, db)
        assert task.status == "running" and len(background.tasks) == 1
        assert load_image_scan(task)["rescan_mode"] == "missing"
        with pytest.raises(HTTPException):
            rescan_field_images(task.id, background, db)
        task.status = "awaiting_review"
        db.query(TaskStep).filter(TaskStep.task_id == task.id, TaskStep.step == "image_process").update({"status": "awaiting_review"})
        db.commit()
        all_background = BackgroundTasks()
        rescan_field_images(task.id, all_background, db, FieldImageRescanRequest(mode="all"))
        assert load_image_scan(task)["rescan_mode"] == "all"
        assert "全部重新拼接" in db.query(TaskStep).filter(TaskStep.task_id == task.id, TaskStep.step == "image_process").one().message


def test_full_rescan_mode_is_recorded_and_skips_reuse(tmp_path, monkeypatch):
    monkeypatch.setattr("features.review_data.field_task_artifacts.settings.TASKS_DIR", tmp_path / "tasks")
    monkeypatch.setattr("features.workflow.field_workflow_executor.LarkClient", lambda: SimpleNamespace(resolve_url=lambda _: {"base_token": "base"}))
    executor = FieldWorkflowExecutor.__new__(FieldWorkflowExecutor)
    executor.task_id = "full-rescan"
    executor.task = SimpleNamespace(id=executor.task_id, name="任务", lark_url="url")
    executor._ensure_active = lambda: None
    executor._step = lambda *args: None
    pauses = []
    executor._pause_for_review = lambda *args: pauses.append(args)
    record = {"record_id": "rec", "sku": "123", "path": str(tmp_path / "missing")}
    executor._read_contexts = lambda *args, **kwargs: [{
        **record, "image_result": {"long_image_path": str(tmp_path / "old.jpg")},
    }]
    monkeypatch.setattr(
        "features.parameter_extraction.field_image_scan.reusable_image_contexts",
        lambda *args, **kwargs: pytest.fail("全量重拼不应复用已有拼接图"),
    )
    scan_path = image_scan_path(executor.task)
    save_image_scan(scan_path, {
        "contexts": [{**record, "image_result": {"long_image_path": str(tmp_path / "old.jpg")}}],
        "manual_selections": {}, "rescan_mode": "all",
    })

    asyncio.run(executor._run_sku_review({"fill_config": {"tables": [{}]}}))

    scan = load_image_scan(executor.task)
    assert scan["missing_skus"] == ["123"]
    assert "image_result" not in scan["contexts"][0]
    assert pauses and "路径无可用图片" in pauses[0][1]


def test_confirm_stitched_images_requires_every_image_and_resumes_once(tmp_path, monkeypatch):
    monkeypatch.setattr("features.review_data.field_task_artifacts.settings.TASKS_DIR", tmp_path / "tasks")
    monkeypatch.setattr("api.tasks.publish_event", lambda *_args, **_kwargs: None)
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        task = Task(name="审核", status="awaiting_review")
        db.add(task)
        db.flush()
        db.add(TaskConfigSnapshot(task_id=task.id, task_type="sku_field_review", config_json='{"image_review_required": true}'))
        db.add(TaskStep(task_id=task.id, step="image_process", status="awaiting_review"))
        db.commit()
        image = field_task_directory(task) / "image" / "123_long.jpg"
        image.parent.mkdir(parents=True)
        image.write_bytes(b"image")
        scan = {"contexts": [{"sku": "123", "record_id": "rec", "image_result": {"long_image_path": str(image)}}],
                "missing_skus": [], "unavailable_skus": [], "manual_selections": {}}
        save_image_scan(image_scan_path(task), scan)
        background = BackgroundTasks()
        assert get_field_image_scan(task.id, db)["ready_for_review"] is True
        scan["unavailable_skus"] = ["123"]
        save_image_scan(image_scan_path(task), scan)
        with pytest.raises(HTTPException) as blocked:
            confirm_field_images(task.id, background, db)
        assert blocked.value.status_code == 409 and not background.tasks
        scan["unavailable_skus"] = []
        save_image_scan(image_scan_path(task), scan)
        confirm_field_images(task.id, background, db)
        assert task.status == "running" and load_image_scan(task)["images_confirmed"] is True
        assert len(background.tasks) == 1
        with pytest.raises(HTTPException):
            confirm_field_images(task.id, background, db)


def test_missing_image_sku_can_be_ignored_and_restored_before_confirm(tmp_path, monkeypatch):
    monkeypatch.setattr("features.review_data.field_task_artifacts.settings.TASKS_DIR", tmp_path / "tasks")
    monkeypatch.setattr("api.tasks.publish_event", lambda *_args, **_kwargs: None)
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        task = Task(name="审核", status="awaiting_review")
        db.add(task)
        db.flush()
        db.add(TaskConfigSnapshot(task_id=task.id, task_type="sku_field_review", config_json='{"image_review_required": true}'))
        db.add(TaskStep(task_id=task.id, step="image_process", status="awaiting_review"))
        db.commit()
        image = field_task_directory(task) / "image" / "456_long.jpg"
        image.parent.mkdir(parents=True)
        image.write_bytes(b"image")
        save_image_scan(image_scan_path(task), {
            "contexts": [
                {"sku": "123", "record_id": "rec-123"},
                {"sku": "456", "record_id": "rec-456", "image_result": {"long_image_path": str(image)}},
            ],
            "missing_skus": ["123"], "unavailable_skus": [], "manual_selections": {},
        })

        set_field_image_sku_ignored(task.id, FieldImageIgnoreRequest(sku="123"), db)
        state = get_field_image_scan(task.id, db)
        assert state["missing_skus"] == []
        assert state["ignored_skus"] == ["123"]
        assert state["ready_for_review"] is True

        set_field_image_sku_ignored(task.id, FieldImageIgnoreRequest(sku="123", ignored=False), db)
        assert get_field_image_scan(task.id, db)["ready_for_review"] is False
        with pytest.raises(HTTPException) as processed:
            set_field_image_sku_ignored(task.id, FieldImageIgnoreRequest(sku="456"), db)
        assert processed.value.status_code == 409

        set_field_image_sku_ignored(task.id, FieldImageIgnoreRequest(sku="123"), db)
        background = BackgroundTasks()
        confirm_field_images(task.id, background, db)
        assert task.status == "running"
        assert load_image_scan(task)["images_confirmed"] is True
        assert len(background.tasks) == 1


def test_ignored_skus_are_removed_before_parameter_extraction(tmp_path, monkeypatch):
    monkeypatch.setattr("features.review_data.field_task_artifacts.settings.TASKS_DIR", tmp_path / "tasks")
    task = SimpleNamespace(id="ignored-image", name="审核", lark_url="url")
    ready = {"record_id": "rec-ready", "sku": "123", "table_id": "table", "view_id": "view", "path": "same"}
    ignored = {"record_id": "rec-ignored", "sku": "456", "table_id": "table", "view_id": "view", "path": "missing"}
    save_image_scan(image_scan_path(task), {
        "contexts": [ready, ignored], "missing_skus": ["456"], "unavailable_skus": [],
        "ignored_skus": ["456"], "images_confirmed": True, "manual_selections": {},
    })
    executor = FieldWorkflowExecutor.__new__(FieldWorkflowExecutor)
    executor.task_id, executor.task = task.id, task
    executor._ensure_active = lambda: None
    executor._step = lambda *_args: None
    monkeypatch.setattr(
        "features.parameter_extraction.field_image_scan.reusable_image_contexts",
        lambda contexts, *_args: {item["record_id"]: item for item in contexts},
    )

    async def stop_at_pipeline(_config, contexts, _reusable, _manual, scan, *_args, **_kwargs):
        assert [item["sku"] for item in contexts] == ["123"]
        assert [item["sku"] for item in scan["contexts"]] == ["123", "456"]
        assert scan["ignored_skus"] == ["456"]
        raise RuntimeError("检查提取输入")

    executor._scan_extract_pipeline = stop_at_pipeline
    with pytest.raises(RuntimeError, match="检查提取输入"):
        asyncio.run(executor._run_sku_review({
            "fill_config": {"tables": [{"table_id": "table", "view_id": "view"}]},
            "image_review_required": True,
        }))


def test_pending_task_requires_each_manual_sku_before_start(tmp_path, monkeypatch):
    monkeypatch.setattr("features.review_data.field_task_artifacts.settings.TASKS_DIR", tmp_path / "tasks")
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        task = Task(name="预选", status="pending")
        db.add(task)
        db.flush()
        db.add(TaskConfigSnapshot(task_id=task.id, task_type="sku_field_review",
                                  config_json=json.dumps({"manual_image_skus": ["123", "456"]})))
        db.add(TaskStep(task_id=task.id, step="image_process", status="pending"))
        db.commit()
        detail = tmp_path / "product" / "详情"
        detail.mkdir(parents=True)
        image = detail / "参数.jpg"
        Image.new("RGB", (16, 12), "white").save(image)
        scan_path = image_scan_path(task)
        save_image_scan(scan_path, {"contexts": [{"sku": "123", "record_id": "rec", "path": str(detail.parent)}],
                                    "missing_skus": [], "unavailable_skus": [], "manual_selections": {}})
        preview = preview_field_manual_images(task.id, ManualSkuRerunRequest(sku="123"), db)
        save_field_manual_images(task.id, ManualSkuRerunRequest(sku="123", image_ids=[preview.images[0].id]), db)
        scan = load_image_scan(task)
        assert get_field_image_scan(task.id, db)["selected_manual_skus"] == ["123"]
        assert Path(scan["contexts"][0]["image_result"]["long_image_path"]).is_file()
        current = {**scan["contexts"][0], "table_id": "table", "view_id": "view"}
        assert reusable_image_contexts([current], scan["contexts"], scan["manual_selections"])["rec"]
        with pytest.raises(HTTPException, match="456"):
            run_task(task.id, BackgroundTasks(), db)


def test_pending_manual_preview_reads_only_configured_view(tmp_path, monkeypatch):
    monkeypatch.setattr("features.review_data.field_task_artifacts.settings.TASKS_DIR", tmp_path / "tasks")
    class Client:
        def resolve_url(self, _url): return {"base_token": "base"}
        def list_tables(self, _base): return [{"table_id": "table", "name": "商品"}]
        def list_views(self, _base, _table): return [{"view_id": "view", "view_name": "目标"}]
        def list_records(self, _base, _table, *, view_id):
            assert view_id == "view"
            return [{"record_id": "rec", "fields": {"商品编号": "123", "主图详情图片路径": str(tmp_path / "product")}}]
    monkeypatch.setattr("features.parameter_extraction.field_image_scan.LarkClient", Client)
    task = SimpleNamespace(id="pending", name="预选", lark_url="url")
    snapshot = SimpleNamespace(config_json=json.dumps({"manual_image_skus": ["123"],
        "fill_config": {"tables": [{"table_id": "table", "view_id": "view"}]}}))
    scan = prepare_pending_manual_images(task, snapshot)
    assert scan["contexts"][0]["record_id"] == "rec"
    assert scan["contexts"][0]["sku"] == "123"
    assert prepare_pending_manual_images(task, snapshot) == scan


def test_mapping_review_manual_rerun_replaces_only_selected_sku_cache(tmp_path, monkeypatch):
    monkeypatch.setattr("features.review_data.field_task_artifacts.settings.TASKS_DIR", tmp_path / "tasks")
    task = SimpleNamespace(id="mapping-rerun", name="字段审核")
    detail = tmp_path / "product" / "详情"
    detail.mkdir(parents=True)
    selected_image = detail / "参数.jpg"
    selected_image.write_bytes(b"image")
    other_image = tmp_path / "other.jpg"
    other_image.write_bytes(b"image")
    save_image_scan(image_scan_path(task), {
        "contexts": [
            {"sku": "123", "record_id": "target", "path": str(detail.parent), "parameters": [{"参数名称": "旧字段"}], "image_result": {"long_image_path": "old.jpg"}},
            {"sku": "456", "record_id": "other", "path": str(tmp_path), "parameters": [{"参数名称": "保留字段"}], "image_result": {"long_image_path": str(other_image)}},
        ], "missing_skus": [], "unavailable_skus": [], "manual_selections": {},
    })
    contexts_path = task_json_path(task.id, "sku_contexts")
    contexts_path.parent.mkdir(parents=True, exist_ok=True)
    contexts_path.write_text(json.dumps({
        "all_contexts": [
            {"record_id": "target", "sku": "123", "path": str(detail.parent), "parameters": [{"参数名称": "旧字段"}], "image_result": {"long_image_path": "old.jpg"}},
            {"record_id": "other", "sku": "456", "path": str(tmp_path), "parameters": [{"参数名称": "保留字段"}], "image_result": {"long_image_path": str(other_image)}},
        ],
        "extracted_contexts": [{"record_id": "target"}, {"record_id": "other"}],
        "image_scan_pending": False,
    }, ensure_ascii=False), encoding="utf-8")
    preview, _ = manual_image_preview(task, "123")

    prepare_mapping_review_sku_rerun(task, "123", [preview.images[0].id])

    scan = load_image_scan(task)
    assert scan["manual_selections"]["target"]["image_paths"] == [str(selected_image)]
    assert "image_result" not in scan["contexts"][0]
    assert scan["contexts"][1]["image_result"]["long_image_path"] == str(other_image)
    cached = json.loads(contexts_path.read_text(encoding="utf-8"))
    assert cached["image_scan_pending"] is True
    assert "image_result" not in cached["all_contexts"][0]
    assert cached["all_contexts"][1]["parameters"] == [{"参数名称": "保留字段"}]
    assert cached["extracted_contexts"] == [{"record_id": "other"}]


def test_mapping_review_manual_rerun_resumes_same_task(tmp_path, monkeypatch):
    monkeypatch.setattr("features.review_data.field_task_artifacts.settings.TASKS_DIR", tmp_path / "tasks")
    monkeypatch.setattr("api.tasks.publish_event", lambda *_args, **_kwargs: None)
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        task = Task(name="审核", status="awaiting_review")
        db.add(task)
        db.flush()
        db.add(TaskConfigSnapshot(task_id=task.id, task_type="sku_field_review", config_json="{}"))
        db.add_all([
            TaskStep(task_id=task.id, step="image_process", status="completed"),
            TaskStep(task_id=task.id, step="extract", status="completed"),
            TaskStep(task_id=task.id, step="review_mappings", status="awaiting_review"),
        ])
        db.commit()
        detail = tmp_path / "product" / "详情"
        detail.mkdir(parents=True)
        image = detail / "参数.jpg"
        image.write_bytes(b"image")
        save_image_scan(image_scan_path(task), {
            "contexts": [{"sku": "123", "record_id": "target", "path": str(detail.parent), "parameters": [], "image_result": {"long_image_path": "old.jpg"}}],
            "missing_skus": [], "unavailable_skus": [], "manual_selections": {},
        })
        contexts_path = task_json_path(task.id, "sku_contexts")
        contexts_path.parent.mkdir(parents=True, exist_ok=True)
        contexts_path.write_text(json.dumps({"all_contexts": [{"record_id": "target", "sku": "123", "path": str(detail.parent), "parameters": []}], "extracted_contexts": [{"record_id": "target"}]}), encoding="utf-8")
        preview, _ = manual_image_preview(task, "123")
        background = BackgroundTasks()

        result = rerun_mapping_review_sku_with_manual_images(task.id, ManualSkuRerunRequest(sku="123", image_ids=[preview.images[0].id]), background, db)

        assert result["sku"] == "123"
        assert task.status == "running"
        assert len(background.tasks) == 1
        assert {step.step: step.status for step in db.query(TaskStep).filter(TaskStep.task_id == task.id)} == {
            "image_process": "running", "extract": "running", "review_mappings": "running",
        }


def test_field_markdown_and_zip_are_inside_named_task_directory(tmp_path, monkeypatch):
    monkeypatch.setattr("features.review_data.field_task_artifacts.settings.TASKS_DIR", tmp_path)
    directory = field_task_directory(SimpleNamespace(name="任务/名", id="task-id"))
    path = build_markdown_artifact("task-id", [("sku_long.jpg", "分类")],
                                   {"0": {"status": "completed", "markdown": "参数", "parameters": []}},
                                   task_directory=directory)
    assert directory.name == "任务_名_task-id"
    assert path == directory / "zip" / "extraction_markdown.zip"
    assert (directory / "markdown" / "0001_sku_long.md").read_text(encoding="utf-8") == "参数"
    assert (directory / "json" / "manifest.json").is_file()
    assert not (directory / "markdown" / "manifest.json").exists()
    assert task_json_path("task-id", "sku_contexts") == directory / "json" / "task-id_sku_contexts.json"
    legacy = tmp_path / "task-id_field_order_review.json"
    legacy.write_text("{}", encoding="utf-8")
    assert task_json_path("task-id", "field_order_review") == legacy
    assert not (tmp_path / "task-id_extraction_markdown").exists()


def test_rescan_reuses_long_image_and_extraction_without_touching_valid_directory(tmp_path, monkeypatch):
    monkeypatch.setattr("features.review_data.field_task_artifacts.settings.TASKS_DIR", tmp_path / "tasks")
    long_image = tmp_path / "long.jpg"
    long_image.write_bytes(b"image")
    task = SimpleNamespace(id="reuse", name="扫描", lark_url="url")
    old = {"record_id": "valid", "sku": "123", "path": str(tmp_path / "do-not-scan"),
           "image_result": {"long_image_path": str(long_image)}, "parameters": [{"参数名称": "功耗"}],
           "extraction_result": {"status": "completed", "markdown": "缓存"}}
    current = {key: old[key] for key in ("record_id", "sku", "path")}
    current["table_name"] = "test"
    assert reusable_image_contexts([current], [old], {}) == {"valid": old}
    assert reusable_image_contexts([{**current, "path": "changed"}], [old], {}) == {}
    scan_path = image_scan_path(task)
    scan_path.parent.mkdir(parents=True)
    scan_path.write_text(json.dumps({"contexts": [old], "manual_selections": {}}), encoding="utf-8")
    executor = FieldWorkflowExecutor.__new__(FieldWorkflowExecutor)
    executor.task, executor.task_id = task, task.id
    executor._ensure_active = lambda: None
    executor._step = lambda *args: None
    executor._pause_for_review = lambda *args: None
    executor._read_contexts = lambda *args, **kwargs: [current, {"record_id": "missing", "sku": "456", "path": ""}]
    monkeypatch.setattr("features.workflow.field_workflow_executor.LarkClient", lambda: SimpleNamespace(resolve_url=lambda _: {"base_token": "base"}))
    monkeypatch.setattr("features.parameter_extraction.field_image_scan.DetailImageLocator.find_detail_directory",
                        lambda *args: pytest.fail("有效路径不应重新扫描"))
    asyncio.run(executor._run_sku_review({"fill_config": {"tables": [{}]}}))
    scan = load_image_scan(task)
    assert scan["missing_skus"] == ["456"]
    assert scan["contexts"][0]["image_result"] == old["image_result"]
    assert scan["contexts"][0]["extraction_result"] == old["extraction_result"]
    long_image.unlink()
    assert reusable_image_contexts([current], [old], {}) == {}


def test_scan_only_waits_for_confirmation_before_extraction(tmp_path, monkeypatch):
    monkeypatch.setattr("features.review_data.field_task_artifacts.settings.TASKS_DIR", tmp_path / "tasks")
    task = SimpleNamespace(id="review", name="确认图")
    executor = FieldWorkflowExecutor.__new__(FieldWorkflowExecutor)
    executor.task, executor.task_id = task, task.id
    executor._ensure_active = lambda: None
    executor._step = lambda *args: None
    monkeypatch.setattr("features.workflow.field_workflow_executor.create_image_processor", lambda **kwargs: SimpleNamespace())
    source = tmp_path / "sku" / "详情"
    source.mkdir(parents=True)
    (source / "参数.jpg").write_bytes(b"image")
    long_image = field_task_directory(task) / "image" / "123_long.jpg"
    long_image.parent.mkdir(parents=True)
    stitched = []
    def stitch(*_args, **_kwargs):
        stitched.append(True)
        long_image.write_bytes(b"image")
        return [{"long_image_path": str(long_image)}]
    executor._process_lark_context_images = stitch
    monkeypatch.setattr("features.workflow.field_workflow_executor.ImageMarkdownExtractor", lambda **kwargs: pytest.fail("确认前不应启动提取"))
    records = [{"record_id": "rec", "sku": "123", "path": str(source.parent), "table_name": "test"}]
    scan_path = image_scan_path(task)
    scan = {"contexts": records, "missing_skus": [], "unavailable_skus": [], "manual_selections": {}}
    assert asyncio.run(executor._scan_extract_pipeline({}, records, {}, {}, scan, scan_path, scan_only=True)) == []
    assert stitched == [True] and load_image_scan(task)["contexts"][0]["image_result"]["long_image_path"] == str(long_image)


def test_new_field_review_pauses_after_stitching_then_resumes_extraction(tmp_path, monkeypatch):
    monkeypatch.setattr("features.review_data.field_task_artifacts.settings.TASKS_DIR", tmp_path / "tasks")
    monkeypatch.setattr("features.workflow.field_workflow_executor.LarkClient", lambda: SimpleNamespace(resolve_url=lambda _: {"base_token": "base"}))
    task = SimpleNamespace(id="gate", name="先看图", lark_url="url")
    executor = FieldWorkflowExecutor.__new__(FieldWorkflowExecutor)
    executor.task, executor.task_id = task, task.id
    executor._ensure_active = lambda: None
    executor._step = lambda *args: None
    pauses = []
    executor._pause_for_review = lambda *args: pauses.append(args)
    record = {"record_id": "rec", "sku": "123", "path": str(tmp_path), "table_name": "test"}
    executor._read_contexts = lambda *args, **kwargs: [record.copy()]
    image = field_task_directory(task) / "image" / "123_long.jpg"
    image.parent.mkdir(parents=True)
    image.write_bytes(b"image")
    async def scan(_config, contexts, _reusable, _manual, result, path, *, scan_only=False):
        if not scan_only:
            raise RuntimeError("确认后开始提取")
        contexts[0]["image_result"] = {"long_image_path": str(image)}
        save_image_scan(path, result)
        return []
    executor._scan_extract_pipeline = scan
    config = {"fill_config": {"tables": [{}]}, "image_review_required": True}
    asyncio.run(executor._run_sku_review(config))
    assert len(pauses) == 1 and pauses[0][0] == "image_process"
    scan_state = load_image_scan(task)
    assert scan_state["images_confirmed"] is False
    scan_state["images_confirmed"] = True
    save_image_scan(image_scan_path(task), scan_state)
    executor._read_contexts = lambda *args, **kwargs: pytest.fail("确认后不应重新读取飞书记录")
    monkeypatch.setattr("features.workflow.field_workflow_executor.LarkClient", lambda: pytest.fail("确认后不应连接飞书"))
    with pytest.raises(RuntimeError, match="确认后开始提取"):
        asyncio.run(executor._run_sku_review(config))


def test_pipeline_extracts_while_next_image_is_stitching_and_keeps_partial_results(tmp_path, monkeypatch):
    monkeypatch.setattr("features.review_data.field_task_artifacts.settings.TASKS_DIR", tmp_path / "tasks")
    executor = FieldWorkflowExecutor.__new__(FieldWorkflowExecutor)
    executor.task = SimpleNamespace(id="pipeline", name="流水线")
    executor.task_id = executor.task.id
    executor._ensure_active = lambda: None
    executor._step = lambda *args: None
    executor._emit_activity = lambda *args: None
    executor.audit_rows = []
    executor.summary = {"records_processed": 0}
    executor._load_model_settings = lambda _: SimpleNamespace(image_extraction=SimpleNamespace(model="test", thinking_enabled=False, temperature=0))
    executor._create_image_processor = lambda _: SimpleNamespace()
    monkeypatch.setattr("features.workflow.field_workflow_executor.create_image_processor", lambda **kwargs: SimpleNamespace())
    records = []
    for index in range(2):
        parent = tmp_path / str(index)
        (parent / "详情").mkdir(parents=True)
        records.append({"record_id": str(index), "sku": str(index), "path": str(parent), "table_name": "test"})
    records.append({"record_id": "missing", "sku": "missing", "path": "", "table_name": "test"})
    extraction_started = threading.Event()
    second_stitching = threading.Event()
    stitched = []
    def process(processor, contexts, **kwargs):
        context = contexts[0]
        if context["record_id"] == "1":
            assert extraction_started.wait(3), "第二张拼接时，第一张应已开始提取"
            second_stitching.set()
        path = tmp_path / f"{context['sku']}_long.jpg"
        path.write_bytes(b"image")
        stitched.append(context["sku"])
        return [{"long_image_path": str(path)}]
    executor._process_lark_context_images = process
    extracted = []
    class Extractor:
        ocr = None
        async def extract_many(self, targets, **kwargs):
            sku = Path(targets[0][0]).stem.split("_")[0]
            if sku == "0":
                extraction_started.set()
                assert await asyncio.to_thread(second_stitching.wait, 3), "第一张提取结束前，应开始第二张拼接"
            extracted.append(sku)
            return [ExtractionOutput(parameters=[Parameter(一级="技术参数", 二级="基本信息", 参数名称="型号", 参数值=sku)], markdown=f"型号：{sku}")]
    monkeypatch.setattr("features.workflow.field_workflow_executor.ImageMarkdownExtractor", lambda **kwargs: Extractor())
    scan_path = image_scan_path(executor.task)
    scan_path.parent.mkdir(parents=True)
    scan = {"contexts": records, "missing_skus": [], "unavailable_skus": [], "manual_selections": {}}
    result = asyncio.run(executor._scan_extract_pipeline({"image_concurrency": 2}, records, {}, {}, scan, scan_path))
    assert [context["sku"] for context in result] == ["0", "1"]
    assert sorted(extracted) == ["0", "1"]
    assert load_image_scan(executor.task)["missing_skus"] == ["missing"]
    assert len(list((field_task_directory(executor.task) / "markdown").glob("*.md"))) == 2
    reusable = reusable_image_contexts(records, records, {})
    result = asyncio.run(executor._scan_extract_pipeline({"image_concurrency": 2}, records, reusable, {},
                        {"contexts": records, "missing_skus": [], "unavailable_skus": [], "manual_selections": {}}, scan_path))
    assert len(result) == 2 and stitched == ["0", "1"] and len(extracted) == 2


def test_confirmed_images_go_directly_to_extraction_without_rescanning(tmp_path, monkeypatch):
    monkeypatch.setattr("features.review_data.field_task_artifacts.settings.TASKS_DIR", tmp_path / "tasks")
    executor = FieldWorkflowExecutor.__new__(FieldWorkflowExecutor)
    executor.task = SimpleNamespace(id="confirmed", name="复用已确认图片")
    executor.task_id = executor.task.id
    executor._ensure_active = lambda: None
    steps = []
    executor._step = lambda *args: steps.append(args)
    executor._load_model_settings = lambda _: SimpleNamespace(
        image_extraction=SimpleNamespace(model="test", thinking_enabled=False, temperature=0)
    )
    monkeypatch.setattr(
        "features.workflow.field_workflow_executor.create_image_processor",
        lambda **kwargs: pytest.fail("确认后不应重新找图或拼接"),
    )
    monkeypatch.setattr(
        "features.workflow.field_workflow_executor.ImageMarkdownExtractor",
        lambda **kwargs: SimpleNamespace(ocr=None),
    )
    async def extract(_extractor, contexts, *_args, **_kwargs):
        contexts[0]["extraction_result"] = {"status": "completed"}
        contexts[0]["parameters"] = []
        return contexts
    executor._extract_contexts = extract
    image_root = field_task_directory(executor.task) / "image"
    image_root.mkdir(parents=True)
    records = []
    for index in range(2):
        image = image_root / f"{index}.jpg"
        image.write_bytes(b"image")
        records.append({
            "record_id": str(index), "sku": str(index), "path": str(tmp_path),
            "table_name": "test", "image_result": {"long_image_path": str(image)},
        })
    scan_path = image_scan_path(executor.task)
    scan = {
        "contexts": records, "missing_skus": [], "unavailable_skus": [],
        "manual_selections": {}, "images_confirmed": True,
    }
    result = asyncio.run(executor._scan_extract_pipeline(
        {"image_concurrency": 2}, records, {str(row["record_id"]): row for row in records},
        {}, scan, scan_path,
    ))
    assert result == records
    assert [step[:2] for step in steps if step[0] == "image_process"] == [("image_process", "completed")]
    assert load_image_scan(executor.task)["images_confirmed"] is True
