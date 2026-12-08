"""Markdown 中转参数提取测试。"""

import json
import zipfile
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from langchain_core.messages import AIMessageChunk, HumanMessage
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from api import tasks as task_api
from config import settings
from database import Base, get_db
from models.task import ExtractionMethod, ImageExtractionEngine, OcrFailurePolicy, ModelSettings
from schemas.task import Task, TaskConfigSnapshot
from features.parameter_extraction.parameter_extractor import (
    ExtractionOutput,
    ParameterExtractor,
    ParameterStructureError,
)
from features.parameter_extraction.markdown_artifacts import build_markdown_artifact
from features.workflow.task_executor import TaskExecutor


def test_extraction_checkpoint_signature_is_reusable_when_settings_unchanged():
    executor = object.__new__(TaskExecutor)
    executor._checkpoint = {
        "long_image_results": [{"long_image_path": "C:/images/parameter.png"}],
        "extractions": {"0": {"status": "completed", "markdown": "技术参数.基本信息.型号:A"}},
    }
    model_settings = ModelSettings()
    executor._model_settings = lambda: model_settings
    signature = executor._extraction_signature(
        ExtractionMethod.MARKDOWN,
        ImageExtractionEngine.AI,
        OcrFailurePolicy.STRICT,
    )
    executor._checkpoint["extraction_signature"] = signature

    executor._isolate_checkpoint_for_extraction_settings(
        ExtractionMethod.MARKDOWN,
        ImageExtractionEngine.AI,
        OcrFailurePolicy.STRICT,
    )

    assert executor._checkpoint["extractions"]["0"]["status"] == "completed"


def _markdown_extractor() -> ParameterExtractor:
    extractor = object.__new__(ParameterExtractor)
    extractor.model = "qwen3.8-max"
    extractor.extraction_method = ExtractionMethod.MARKDOWN
    return extractor


def test_markdown_prompt_uses_mustache_and_preserves_table_json():
    extractor = ParameterExtractor(
        model="qwen3.7-plus",
        api_key="test-key",
        extraction_method=ExtractionMethod.MARKDOWN,
    )

    rendered = extractor.prompt.format(category="PCM复用设备")

    assert '图片来源分类“PCM复用设备”' in rendered
    assert '{"type":"table","rows":' in rendered
    assert '必须按原列位置写为 `""`' in rendered
    assert extractor.prompt.input_variables == ["category"]


def test_markdown_parser_accepts_rectangular_table_with_blank_cells():
    table = {"type": "table", "rows": [
        ["接口", "类型", "编号", "备注"],
        ["X1.1", "Tip", "1", "R0"],
        ["X1.2", "Ring", "", ""],
    ]}
    raw = "接口说明.引脚分配.接线表:" + json.dumps(table, ensure_ascii=False, separators=(",", ":"))

    result = _markdown_extractor()._parse_markdown_result(raw)

    assert len(result) == 1
    assert json.loads(result[0].参数值)["rows"][2] == ["X1.2", "Ring", "", ""]


@pytest.mark.parametrize(
    "rows, message",
    [
        ([["接口", "编号"], ["X1.2"]], "空白单元格"),
        ([], "非空二维数组"),
        ([["接口", "编号"], ["X1.2", 1]], "字符串"),
    ],
)
def test_markdown_parser_rejects_invalid_table_shape(rows, message):
    raw = "接口说明.引脚分配.接线表:" + json.dumps({"type": "table", "rows": rows}, ensure_ascii=False)

    with pytest.raises(ParameterStructureError, match=message):
        _markdown_extractor()._parse_markdown_result(raw)


def test_markdown_parser_preserves_value_colons_and_normalizes_text():
    result = _markdown_extractor()._parse_markdown_result(
        "技术参数.物理特性. 产品尺寸 : 宽105×深100×高30（mm）\n"
        "接口说明.E1接口.标准:ITU-T G.703:2001\n"
        "产品规格信息.产品概述.产品名称:2路E1(2M)切换器"
    )

    assert [item.model_dump() for item in result] == [
        {
            "一级": "技术参数",
            "二级": "物理特性",
            "三级": None,
            "参数名称": "产品尺寸",
            "参数值": "宽105×深100×高30(mm)",
            "是否新增": False,
            "人工保留": True,
        },
        {
            "一级": "接口说明",
            "二级": "E1接口",
            "三级": None,
            "参数名称": "标准",
            "参数值": "ITU-T G.703:2001",
            "是否新增": False,
            "人工保留": True,
        },
        {
            "一级": "产品规格信息",
            "二级": "产品概述",
            "三级": None,
            "参数名称": "产品名称",
            "参数值": "2路E1(2M)切换器",
            "是否新增": False,
            "人工保留": True,
        },
    ]


def test_markdown_parser_accepts_escaped_dot_inside_level():
    result = _markdown_extractor()._parse_markdown_result(
        r"接口说明.3\.5mm音频接口参数.音频接口:1个"
    )

    assert result[0].一级 == "接口说明"
    assert result[0].二级 == "3.5mm音频接口参数"
    assert result[0].参数名称 == "音频接口"


@pytest.mark.parametrize(
    "raw",
    [
        "说明：以下是结果",
        "# 技术参数",
        "| 一级 | 二级 |",
        '{"parameters": []}',
        "一级.二级参数:值",
        "一级.二级.额外.名称:值",
        "一级..名称:值",
        "一级.二级.名称:",
        "```md\n一级.二级.名称:值",
        "一级.二级.名称:值\n```",
    ],
)
def test_markdown_parser_rejects_non_parameter_lines(raw):
    with pytest.raises(ParameterStructureError):
        _markdown_extractor()._parse_markdown_result(raw)


def test_markdown_parser_allows_blank_output_blank_lines_and_one_wrapper():
    extractor = _markdown_extractor()
    assert extractor._parse_markdown_result("  \n") == []
    result = extractor._parse_markdown_result(
        "```markdown\n\n技术参数.切换特性.切换时间:≤50ms\n\n```"
    )
    assert [(item.一级, item.二级, item.参数名称, item.参数值) for item in result] == [
        ("技术参数", "切换特性", "切换时间", "≤50ms")
    ]


@pytest.mark.asyncio
async def test_markdown_format_error_retries_and_returns_raw(monkeypatch):
    calls = []

    class RepairingLlm:
        async def astream(self, messages):
            calls.append(messages)
            content = "解释文字" if len(calls) == 1 else "技术参数.切换特性.切换时间:≤50ms"
            yield AIMessageChunk(content=content, response_metadata={"finish_reason": "stop"})

    extractor = _markdown_extractor()
    extractor.image_llm = RepairingLlm()
    extractor._build_message = lambda _path, _category: HumanMessage(content="原图")
    monkeypatch.setattr(settings, "DASHSCOPE_MAX_RETRIES", 0)
    monkeypatch.setattr(settings, "DASHSCOPE_STRUCTURE_MAX_RETRIES", 1)
    monkeypatch.setattr(settings, "DASHSCOPE_TOTAL_TIMEOUT", 60)
    monkeypatch.setattr(settings, "LLM_REQUEST_START_INTERVAL_MS", 0)

    result = await extractor.extract("参数图.jpg", include_raw=True)

    assert isinstance(result, ExtractionOutput)
    assert result.markdown == "技术参数.切换特性.切换时间:≤50ms"
    assert len(result.parameters) == 1
    assert len(calls) == 2
    assert "严格使用" in calls[1][2].content


@pytest.mark.asyncio
async def test_ragged_table_retries_with_blank_cell_instruction(monkeypatch):
    calls = []
    prefix = "接口说明.引脚分配.接线表:"
    invalid = prefix + '{"type":"table","rows":[["接口","编号"],["X1.2"]]}'
    corrected = prefix + '{"type":"table","rows":[["接口","编号"],["X1.2",""]]}'

    class RepairingLlm:
        async def astream(self, messages):
            calls.append(messages)
            yield AIMessageChunk(
                content=invalid if len(calls) == 1 else corrected,
                response_metadata={"finish_reason": "stop"},
            )

    extractor = _markdown_extractor()
    extractor.image_llm = RepairingLlm()
    extractor._build_message = lambda _path, _category: HumanMessage(content="原图")
    monkeypatch.setattr(settings, "DASHSCOPE_MAX_RETRIES", 0)
    monkeypatch.setattr(settings, "DASHSCOPE_STRUCTURE_MAX_RETRIES", 1)
    monkeypatch.setattr(settings, "DASHSCOPE_TOTAL_TIMEOUT", 60)
    monkeypatch.setattr(settings, "LLM_REQUEST_START_INTERVAL_MS", 0)

    result = await extractor.extract("引脚表.jpg", include_raw=True)

    assert result.markdown == corrected
    assert len(calls) == 2
    assert '空白单元格用 "" 补齐' in calls[1][2].content


@pytest.mark.asyncio
async def test_successful_empty_markdown_is_not_treated_as_missing_output(monkeypatch):
    class EmptySuccessfulLlm:
        async def astream(self, _messages):
            yield AIMessageChunk(content="", response_metadata={"finish_reason": "stop"})

    extractor = _markdown_extractor()
    extractor.image_llm = EmptySuccessfulLlm()
    extractor._build_message = lambda _path, _category: HumanMessage(content="原图")
    monkeypatch.setattr(settings, "DASHSCOPE_MAX_RETRIES", 0)
    monkeypatch.setattr(settings, "DASHSCOPE_STRUCTURE_MAX_RETRIES", 0)
    monkeypatch.setattr(settings, "DASHSCOPE_TOTAL_TIMEOUT", 60)
    monkeypatch.setattr(settings, "LLM_REQUEST_START_INTERVAL_MS", 0)

    assert await extractor.extract("无参数.jpg") == []


def test_markdown_artifact_contains_safe_files_and_manifest(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "TASKS_DIR", tmp_path)
    executor = object.__new__(TaskExecutor)
    executor.task_id = "task-1"
    targets = [
        (str(tmp_path / "设备 参数图.png"), "E1倒换设备"),
        (str(tmp_path / "另一个.png"), "PCM复用设备"),
    ]
    diagnostic = tmp_path / "转换诊断.json"
    diagnostic.write_text('{"validation":"passed"}', encoding="utf-8")
    checkpoint = {
        "0": {
            "status": "completed",
            "markdown": "一级.二级.名称:值",
            "parameters": [{}],
            "requested_engine": "ocr",
            "actual_engine": "ai",
            "fallback_reason": "OCR 路径重复",
            "diagnostic_files": {"conversion": str(diagnostic)},
        },
        "1": {"status": "completed", "markdown": "", "parameters": []},
    }

    archive_path = executor._build_markdown_artifact(targets, checkpoint)

    with zipfile.ZipFile(archive_path) as archive:
        names = set(archive.namelist())
        assert "manifest.json" in names
        assert all("/" not in name and "\\" not in name for name in names)
        manifest = json.loads(archive.read("manifest.json").decode("utf-8"))
    assert manifest["images"][0]["image_name"] == "设备 参数图.png"
    assert manifest["images"][0]["parameter_count"] == 1
    assert manifest["images"][0]["requested_engine"] == "ocr"
    assert manifest["images"][0]["actual_engine"] == "ai"
    assert manifest["images"][0]["fallback_reason"] == "OCR 路径重复"
    assert manifest["images"][0]["diagnostic_files"]["conversion"] in names
    assert "image_path" not in manifest["images"][0]


def test_fill_markdown_artifact_keeps_failures_in_manifest(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "TASKS_DIR", tmp_path)
    archive_path = build_markdown_artifact(
        "fill-task",
        [("success.jpg", "交换机"), ("failed.jpg", "交换机")],
        {
            "0": {
                "status": "completed",
                "markdown": "一级.二级.名称:值",
                "parameters": [{}],
                "sku": "SKU-001",
            },
            "1": {"status": "failed", "error": "模型限流"},
        },
        allow_failed=True,
    )

    with zipfile.ZipFile(archive_path) as archive:
        manifest = json.loads(archive.read("manifest.json").decode("utf-8"))
        assert any(name.endswith("success.md") for name in archive.namelist())
        assert not any(name.endswith("failed.md") for name in archive.namelist())
    assert manifest["images"][0]["status"] == "completed"
    assert manifest["images"][0]["sku"] == "SKU-001"
    assert manifest["images"][1]["status"] == "failed"
    assert manifest["images"][1]["error"] == "模型限流"


def _task_client():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    session_factory = sessionmaker(bind=engine, autoflush=False, autocommit=False)

    def override_db():
        db = session_factory()
        try:
            yield db
        finally:
            db.close()

    app = FastAPI()
    app.dependency_overrides[get_db] = override_db
    app.include_router(task_api.router)
    return TestClient(app), session_factory


def test_markdown_download_requires_markdown_task_and_existing_artifact(
    tmp_path,
    monkeypatch,
):
    monkeypatch.setattr(settings, "TASKS_DIR", tmp_path)
    client, session_factory = _task_client()
    response = client.post(
        "/api/tasks",
        json={"name": "Markdown 审计", "sku_file": "sku.xlsx"},
    )
    task_id = response.json()["id"]
    assert client.get(f"/api/tasks/{task_id}/extraction-markdown").status_code == 404

    artifact = tmp_path / f"{task_id}_extraction_markdown.zip"
    artifact.write_bytes(b"zip-content")
    download = client.get(f"/api/tasks/{task_id}/extraction-markdown")
    assert download.status_code == 200
    assert download.content == b"zip-content"

    with session_factory() as db:
        snapshot = db.query(TaskConfigSnapshot).filter(
            TaskConfigSnapshot.task_id == task_id
        ).one()
        snapshot.config_json = json.dumps({"extraction_method": "direct-json"})
        db.commit()
    # 下载能力以产物是否存在为准，兼容 OCR 和旧任务。
    assert client.get(f"/api/tasks/{task_id}/extraction-markdown").status_code == 200


def test_ocr_task_configuration_round_trips_and_run_checks_mineru(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "MINERU_EXECUTABLE", "")
    client, session_factory = _task_client()
    response = client.post(
        "/api/tasks",
        json={
            "name": "OCR 配置",
            "sku_file": "sku.xlsx",
            "image_extraction_engine": "ocr",
            "ocr_failure_policy": "ai_fallback",
        },
    )
    assert response.status_code == 200
    payload = response.json()
    assert payload["image_extraction_engine"] == "ocr"
    assert payload["ocr_failure_policy"] == "ai_fallback"
    with session_factory() as db:
        snapshot = db.query(TaskConfigSnapshot).filter(
            TaskConfigSnapshot.task_id == payload["id"]
        ).one()
        config = json.loads(snapshot.config_json)
    assert config["extraction_method"] == "markdown"
    run = client.post(f"/api/tasks/{payload['id']}/run")
    assert run.status_code == 400
    assert "MINERU_EXECUTABLE" in run.json()["detail"]


def test_delete_task_removes_markdown_artifacts(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "TASKS_DIR", tmp_path)
    monkeypatch.setattr(settings, "EXPORTS_DIR", tmp_path / "exports")
    client, _ = _task_client()
    task_id = client.post(
        "/api/tasks",
        json={"name": "待删除", "sku_file": "sku.xlsx"},
    ).json()["id"]
    artifact_dir = tmp_path / f"{task_id}_extraction_markdown"
    artifact_dir.mkdir()
    (artifact_dir / "0001_image.md").write_text("一级.二级.名称:值", encoding="utf-8")
    artifact_zip = tmp_path / f"{task_id}_extraction_markdown.zip"
    artifact_zip.write_bytes(b"zip")
    ocr_dir = tmp_path / f"{task_id}_ocr"
    ocr_dir.mkdir()
    (ocr_dir / "diagnostic.json").write_text("{}", encoding="utf-8")
    sku_contexts = tmp_path / f"{task_id}_sku_contexts.json"
    sku_contexts.write_text("{}", encoding="utf-8")
    order_review = tmp_path / f"{task_id}_field_order_review.json"
    order_review.write_text("{}", encoding="utf-8")

    assert client.delete(f"/api/tasks/{task_id}").status_code == 200
    assert not artifact_dir.exists()
    assert not artifact_zip.exists()
    assert not ocr_dir.exists()
    assert not sku_contexts.exists()
    assert not order_review.exists()


def test_traceability_excel_download_and_result_availability(tmp_path):
    client, session_factory = _task_client()
    task_id = client.post(
        "/api/tasks",
        json={"name": "溯源下载", "sku_file": "sku.xlsx", "pipeline_version": 2},
    ).json()["id"]
    result_path = tmp_path / "result.json"
    result_path.write_text("{}", encoding="utf-8")
    with session_factory() as db:
        task = db.query(task_api.Task).filter(task_api.Task.id == task_id).one()
        task.result_file = str(result_path)
        db.commit()
    assert client.get(f"/api/tasks/{task_id}/traceability-excel").status_code == 404

    artifact = tmp_path / "字段反查表.xlsx"
    artifact.write_bytes(b"xlsx-content")
    result_path.write_text(
        json.dumps({"traceability_artifact": str(artifact)}, ensure_ascii=False),
        encoding="utf-8",
    )
    result = client.get(f"/api/tasks/{task_id}/result")
    assert result.json()["traceability_artifact_available"] is True
    download = client.get(f"/api/tasks/{task_id}/traceability-excel")
    assert download.status_code == 200
    assert download.content == b"xlsx-content"


def test_v3_merged_markdown_and_llm_mapping_export_downloads(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "EXPORTS_DIR", tmp_path / "exports")
    client, session_factory = _task_client()
    task_id = client.post(
        "/api/tasks",
        json={"name": "V3 统一合并", "sku_file": "sku.xlsx", "pipeline_version": 3},
    ).json()["id"]
    result_path = tmp_path / "result.json"
    merged_artifact = tmp_path / "统一参数合并.md"
    merged_artifact.write_text("技术参数.基本信息.型号:A", encoding="utf-8")
    result_path.write_text(
        json.dumps({"merged_markdown_artifact": str(merged_artifact)}, ensure_ascii=False),
        encoding="utf-8",
    )
    with session_factory() as db:
        task = db.query(task_api.Task).filter(task_api.Task.id == task_id).one()
        task.result_file = str(result_path)
        db.commit()

    result = client.get(f"/api/tasks/{task_id}/result")
    assert result.json()["merged_markdown_available"] is True
    merged_download = client.get(f"/api/tasks/{task_id}/merged-markdown")
    assert merged_download.status_code == 200
    assert merged_download.content == merged_artifact.read_bytes()
    # 全局 LLM 映射导出已移除；映射只保存在当前填写任务中。
    assert client.get("/api/tasks/field-mappings/llm-export").status_code == 404
