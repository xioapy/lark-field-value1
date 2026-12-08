from __future__ import annotations

import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
from PIL import Image

from config import settings
from models.task import Parameter
from features.parameter_extraction.image_markdown_extractor import ImageMarkdownExtractor
from features.parameter_extraction.markdown_merge_service import parse_markdown
from features.parameter_extraction.ocr_extractor import OcrExtractionError, OcrMarkdownExtractor
from features.parameter_extraction.ocr_markdown_converter import (
    OcrMarkdownConversionError,
    convert_ocr_items,
)
from features.parameter_extraction.parameter_extractor import ExtractionOutput


def title(text: str, level: int) -> dict:
    return {"type": "title", "text": text, "text_level": level}


def parameter(text: str) -> dict:
    return {"type": "text", "text": text}


def document(*items: dict) -> list[dict]:
    return [title("接口说明", 1), title("光接口参数", 2), *items]


def test_duplicate_paths_are_repaired_with_first_matching_instance_group():
    markdown, diagnostics = convert_ocr_items(document(
        parameter("光接口1:FC(圆口)/单纤"),
        parameter("光接口2:FC(圆口)/单纤"),
        parameter("工作波长:CWDM波分复用"),
        parameter("工作波长:CWDM波分复用"),
        parameter("传输距离:40Km"),
        parameter("传输距离:80Km"),
    ))

    assert markdown.splitlines() == [
        "接口说明.光接口参数.光接口1:FC(圆口)/单纤",
        "接口说明.光接口参数.光接口2:FC(圆口)/单纤",
        "接口说明.光接口参数.光接口1工作波长:CWDM波分复用",
        "接口说明.光接口参数.光接口2工作波长:CWDM波分复用",
        "接口说明.光接口参数.光接口1传输距离:40Km",
        "接口说明.光接口参数.光接口2传输距离:80Km",
    ]
    assert diagnostics["validation"] == "passed"
    assert len(parse_markdown(markdown)) == 6


def test_ocr_converter_preserves_circled_number_in_field_name():
    markdown, _ = convert_ocr_items(document(parameter("①内部导体:镀银铜")))
    assert "接口说明.光接口参数.①内部导体:镀银铜" in markdown


@pytest.mark.parametrize(
    ("instances", "expected"),
    [
        (["端口1", "端口2", "端口3"], "端口3速率"),
        (["端口１", "端口２"], "端口2速率"),
        (["RS232接口1", "RS232接口2"], "RS232接口2速率"),
    ],
)
def test_numbered_instance_variants(instances: list[str], expected: str):
    items = [parameter(f"{name}:实例") for name in instances]
    items.extend(parameter(f"速率:{index}M") for index in range(1, len(instances) + 1))
    markdown, _ = convert_ocr_items(document(*items))
    assert f"接口说明.光接口参数.{expected}:{len(instances)}M" in markdown


def test_known_inline_parameters_are_split():
    markdown, diagnostics = convert_ocr_items(document(
        parameter("接口阻抗:75Ω 单E1速率:2048Kb/s±50ppm 码型:HDB3"),
    ))
    assert "接口说明.光接口参数.单E1速率:2048Kb/s±50ppm" in markdown
    assert "接口说明.光接口参数.码型:HDB3" in markdown
    assert len(diagnostics["inline_splits"]) == 1


@pytest.mark.parametrize(
    "items",
    [
        document(parameter("端口1:A"), parameter("端口2:B"), parameter("速率:1"), parameter("速率:2"), parameter("速率:3")),
        document(parameter("类型:A"), parameter("速率:1"), parameter("速率:2")),
        document(parameter("端口1:A"), parameter("端口2:B"), parameter("端口1速率:已有"), parameter("速率:1"), parameter("速率:2")),
    ],
)
def test_ambiguous_duplicate_repair_fails(items: list[dict]):
    with pytest.raises(OcrMarkdownConversionError):
        convert_ocr_items(items)


def _prepare_ocr_environment(tmp_path: Path, monkeypatch) -> Path:
    executable = tmp_path / "mineru.exe"
    executable.write_bytes(b"stub")
    monkeypatch.setattr(settings, "MINERU_EXECUTABLE", str(executable))
    monkeypatch.setattr(settings, "TASKS_DIR", tmp_path / "tasks")
    monkeypatch.setattr(settings, "MINERU_TIMEOUT_SECONDS", 10)
    image = tmp_path / "sample.jpg"
    Image.new("RGB", (200, 600), "white").save(image)
    return image


def test_ocr_service_runs_mineru_and_returns_unified_output(tmp_path, monkeypatch):
    image = _prepare_ocr_environment(tmp_path, monkeypatch)

    def fake_run(command, **_kwargs):
        output_root = Path(command[command.index("-o") + 1])
        output = output_root / "part_001" / "ocr"
        output.mkdir(parents=True)
        (output / "part_001_content_list.json").write_text(
            json.dumps(document(parameter("型号:A")), ensure_ascii=False),
            encoding="utf-8",
        )
        return SimpleNamespace(returncode=0, stdout="ok", stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setattr(
        OcrMarkdownExtractor,
        "_collect_metrics",
        lambda self, path: ({"width": 200, "height": 600, "body_height": 20}, []),
    )
    monkeypatch.setattr(
        OcrMarkdownExtractor,
        "_optimize_titles",
        lambda self, items, image_info, metrics: items,
    )

    output = OcrMarkdownExtractor("task-ocr")._extract_sync(str(image), "设备")

    assert output.requested_engine == output.actual_engine == "ocr"
    assert output.markdown == "接口说明.光接口参数.型号:A"
    assert output.diagnostics["final_parameter_count"] == 1
    assert all(Path(path).is_file() for path in output.diagnostic_files.values())


def test_ocr_service_reports_timeout_with_diagnostic_path(tmp_path, monkeypatch):
    image = _prepare_ocr_environment(tmp_path, monkeypatch)

    def timeout(*_args, **_kwargs):
        raise subprocess.TimeoutExpired("mineru", 10)

    monkeypatch.setattr(subprocess, "run", timeout)
    with pytest.raises(OcrExtractionError, match="超过 10 秒") as caught:
        OcrMarkdownExtractor("task-timeout")._extract_sync(str(image), "设备")
    assert caught.value.diagnostic_dir.is_dir()


def test_ocr_service_rejects_missing_mineru_output(tmp_path, monkeypatch):
    image = _prepare_ocr_environment(tmp_path, monkeypatch)
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *_args, **_kwargs: SimpleNamespace(returncode=0, stdout="ok", stderr=""),
    )
    with pytest.raises(OcrExtractionError, match="content_list") as caught:
        OcrMarkdownExtractor("task-missing")._extract_sync(str(image), "设备")
    failure = json.loads((caught.value.diagnostic_dir / "失败诊断.json").read_text(encoding="utf-8"))
    assert failure["stage"] == "合并 content_list"


@pytest.mark.asyncio
async def test_strict_ocr_stops_after_first_failed_image(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "TASKS_DIR", tmp_path)
    extractor = OcrMarkdownExtractor("task-strict")
    calls: list[str] = []

    def fail_first(image_path: str, _category: str):
        calls.append(image_path)
        raise OcrExtractionError(image_path, "转换", "失败", tmp_path)

    monkeypatch.setattr(extractor, "_extract_with_gpu_lock", fail_first)
    results = await extractor.extract_many(
        [("one.jpg", "设备"), ("two.jpg", "设备")],
        return_exceptions=True,
        stop_on_error=True,
    )
    assert calls == ["one.jpg"]
    assert len(results) == 2
    assert "未执行" in str(results[1])


@pytest.mark.asyncio
async def test_ocr_failure_can_fallback_to_ai(monkeypatch):
    ocr_error = OcrExtractionError("image.jpg", "转换", "重复路径", Path("diagnostics"))

    class FakeOcr:
        def __init__(self, _task_id):
            pass

        async def extract_many(self, *_args, **_kwargs):
            return [ocr_error]

    class FakeAi:
        def __init__(self, **_kwargs):
            pass

        async def extract_many(self, *_args, **_kwargs):
            parameter = Parameter(一级="技术参数", 二级="基本信息", 参数名称="型号", 参数值="A")
            return [ExtractionOutput([parameter], "技术参数.基本信息.型号:A")]

    monkeypatch.setattr("features.parameter_extraction.image_markdown_extractor.OcrMarkdownExtractor", FakeOcr)
    monkeypatch.setattr("features.parameter_extraction.image_markdown_extractor.ParameterExtractor", FakeAi)
    extractor = ImageMarkdownExtractor(
        task_id="task",
        model="qwen3.8-max",
        engine="ocr",
        failure_policy="ai_fallback",
    )
    result = (await extractor.extract_many(
        [("image.jpg", "设备")],
        max_concurrency=3,
        return_exceptions=True,
    ))[0]

    assert isinstance(result, ExtractionOutput)
    assert result.requested_engine == "ocr"
    assert result.actual_engine == "ai"
    assert "重复路径" in result.fallback_reason
