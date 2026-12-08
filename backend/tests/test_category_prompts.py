"""逐图品类提示词及检查点版本。"""

import asyncio

import pytest

from features.parameter_extraction import category_prompts
from features.parameter_extraction.image_markdown_extractor import ImageMarkdownExtractor
from features.parameter_extraction.parameter_extractor import ExtractionOutput, ParameterExtractor
from features.shared.parameter_path import parse_parameter_path
from models.task import Parameter


def test_category_layers_and_missing_minor_rule(tmp_path, monkeypatch):
    monkeypatch.setattr(category_prompts, "CATEGORY_DIR", tmp_path)
    (tmp_path / "射频产品.md").write_text("大类规则", encoding="utf-8")
    scope = ("射频产品", "12G线")
    base = "通用规则\n\n## 内容与输出约束\n输出格式"

    assert category_prompts.compose_category_prompt(base, scope) == (
        "通用规则\n\n大类规则\n\n## 内容与输出约束\n输出格式"
    )
    assert category_prompts.compose_category_prompt(base, None) == base
    assert category_prompts.compose_category_prompt(base, ("../射频产品", "12G线")) == base

    minor_dir = tmp_path / "射频产品"
    minor_dir.mkdir()
    (minor_dir / "12G线.md").write_text("小类规则", encoding="utf-8")
    assert "大类规则\n\n小类规则" in category_prompts.compose_category_prompt(base, scope)


def test_prompt_signature_invalidates_new_entries_but_keeps_legacy(tmp_path, monkeypatch):
    monkeypatch.setattr(category_prompts, "CATEGORY_DIR", tmp_path)
    (tmp_path / "射频产品.md").write_text("旧规则", encoding="utf-8")
    scope = ("射频产品", "12G线")
    old = category_prompts.extraction_prompt_signature("extract_parameters_markdown.md", "12G线", scope)
    entry = {"status": "completed", "actual_engine": "ai", "prompt_signature": old}
    assert category_prompts.reusable_extraction(entry, old)

    (tmp_path / "射频产品.md").write_text("新规则", encoding="utf-8")
    new = category_prompts.extraction_prompt_signature("extract_parameters_markdown.md", "12G线", scope)
    assert old != new
    assert not category_prompts.reusable_extraction(entry, new)
    assert category_prompts.reusable_extraction({"status": "completed"}, new)
    assert category_prompts.reusable_extraction({"status": "completed", "actual_engine": "ocr", "prompt_signature": old}, new)


@pytest.mark.asyncio
async def test_concurrent_images_keep_their_own_scope():
    extractor = object.__new__(ParameterExtractor)

    async def fake_extract(image_path, category="", category_scope=None):
        await asyncio.sleep(0.01 if image_path == "a.jpg" else 0)
        return [category_scope]

    extractor.extract = fake_extract
    scopes = [("射频产品", "12G线"), ("电源产品", "适配器")]
    results = await extractor.extract_many(
        [("a.jpg", "12G线"), ("b.jpg", "适配器")],
        category_scopes=scopes,
        max_concurrency=2,
    )
    assert results == [[scopes[0]], [scopes[1]]]


@pytest.mark.asyncio
async def test_ai_fallback_preserves_failed_images_scope():
    extractor = object.__new__(ImageMarkdownExtractor)
    extractor.engine = "ocr"
    extractor.failure_policy = "ai_fallback"

    class Ocr:
        async def extract_many(self, targets, **_kwargs):
            parameter = Parameter(一级="产品规格信息", 二级="包装信息", 参数名称="数量", 参数值="1")
            return [ExtractionOutput([parameter], "产品规格信息.包装信息.数量:1", actual_engine="ocr"), RuntimeError("OCR 失败")]

    class Ai:
        async def extract_many(self, targets, **kwargs):
            assert targets == [("b.jpg", "12G线")]
            assert kwargs["category_scopes"] == [("射频产品", "12G线")]
            parameter = Parameter(一级="产品规格信息", 二级="射频连接器参数--N公-SMA公", 参数名称="耐插拔次数", 参数值="≥500次")
            return [ExtractionOutput([parameter], "产品规格信息.射频连接器参数--N公-SMA公.耐插拔次数:≥500次")]

    extractor.ocr = Ocr()
    extractor.ai = Ai()
    results = await extractor.extract_many(
        [("a.jpg", "其他"), ("b.jpg", "12G线")],
        category_scopes=[None, ("射频产品", "12G线")],
        max_concurrency=2,
        return_exceptions=True,
    )
    assert results[1].actual_engine == "ai"


def test_combined_second_level_path_is_one_component():
    assert parse_parameter_path("产品规格信息.射频连接器参数--N公-SMA公.耐插拔次数") == (
        "产品规格信息", "射频连接器参数--N公-SMA公", "耐插拔次数",
    )
