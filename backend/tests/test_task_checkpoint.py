"""失败任务续跑检查点测试。"""

from config import settings
from models.task import ExtractionMethod, Parameter
from features.parameter_extraction.merger import MERGE_ORDER_VERSION
from features.workflow.task_executor import TaskExecutor


def test_checkpoint_persists_completed_image_results_and_parameters(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "TASKS_DIR", tmp_path)
    executor = TaskExecutor(None, "resume-task")
    parameter = Parameter(
        一级="设备参数",
        二级="接口参数",
        参数名称="E1接口",
        参数值="2路",
    )

    executor._save_checkpoint(
        stage="extract",
        long_image_results=[{"long_image_path": "D:/images/1.jpg", "category": "PCM"}],
        extractions={"0": {"status": "completed", "parameters": [parameter.model_dump()]}},
    )

    resumed = TaskExecutor(None, "resume-task")
    resumed._load_checkpoint()

    assert resumed._checkpoint["stage"] == "extract"
    assert resumed._checkpoint["extractions"]["0"]["status"] == "completed"
    assert resumed._restore_parameters(
        resumed._checkpoint["extractions"]["0"]["parameters"]
    ) == [parameter]


def test_previous_merge_checkpoint_is_not_reused_but_extractions_remain_available(
    tmp_path,
    monkeypatch,
):
    monkeypatch.setattr(settings, "TASKS_DIR", tmp_path)
    parameter = Parameter(
        一级="E1(2M)接口参数",
        二级="E1(2M)接口参数",
        参数名称="阻抗",
        参数值="75Ω",
    )
    executor = TaskExecutor(None, "old-order")
    executor._save_checkpoint(
        stage="merge",
        merge_order_version=3,
        extractions={
            "0": {"status": "completed", "parameters": [parameter.model_dump()]}
        },
        merged_params=[parameter.model_dump()],
        merge_ordering={"version": 3},
    )

    resumed = TaskExecutor(None, "old-order")
    resumed._load_checkpoint()

    assert resumed._merge_cache_is_current() is False
    assert resumed._checkpoint["extractions"]["0"]["status"] == "completed"


def test_current_merge_checkpoint_can_be_reused(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "TASKS_DIR", tmp_path)
    executor = TaskExecutor(None, "current-order")
    executor._save_checkpoint(
        stage="merge",
        merge_order_version=MERGE_ORDER_VERSION,
        merged_params=[],
        merge_ordering={"version": MERGE_ORDER_VERSION},
    )

    resumed = TaskExecutor(None, "current-order")
    resumed._load_checkpoint()

    assert resumed._merge_cache_is_current() is True


def test_checkpoint_is_reused_only_for_same_extraction_method():
    executor = TaskExecutor(None, "method-switch")
    executor._checkpoint = {
        "extraction_method": "direct-json",
        "long_image_results": [{"long_image_path": "D:/images/1.jpg"}],
        "extractions": {"0": {"status": "completed", "parameters": []}},
        "merged_params": [],
    }

    executor._isolate_checkpoint_for_extraction_method(ExtractionMethod.MARKDOWN)

    assert executor._checkpoint == {
        "long_image_results": [{"long_image_path": "D:/images/1.jpg"}]
    }


def test_legacy_checkpoint_is_treated_as_direct_json():
    executor = TaskExecutor(None, "legacy-method")
    executor._checkpoint = {
        "extractions": {"0": {"status": "completed", "parameters": []}}
    }

    executor._isolate_checkpoint_for_extraction_method(ExtractionMethod.DIRECT_JSON)

    assert "extractions" in executor._checkpoint
