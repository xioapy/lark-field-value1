import asyncio

import openpyxl
import pytest

from features.value_fill.fill_markdown_service import (
    FillMarkdownError,
    FillMarkdownResolver,
    build_review_markdown,
)


def _review_workbook(path):
    workbook = openpyxl.Workbook()
    sheet = workbook.active
    sheet.title = "审核表"
    sheet.append(["一级", "二级", "参数名称", "参数值", "是否新增", "人工保留"])
    sheet.append(["技术参数", "接口", "接口数量", "32 个", False, True])
    sheet.append(["技术参数", "接口", "传输速率", "2048Kb/s", False, True])
    sheet.append(["技术参数", "接口", "空值字段", "", False, True])
    sheet.append(["技术参数", "接口", "废弃字段", "不会被使用", False, False])
    workbook.save(path)
    workbook.close()


def test_review_markdown_uses_retained_rows_and_parameter_values(tmp_path):
    review = tmp_path / "PDH光端机.xlsx"
    _review_workbook(review)

    markdown = build_review_markdown(review)

    assert "技术参数.接口.接口数量:32 个" in markdown
    assert "技术参数.接口.传输速率:2048Kb/s" in markdown
    assert "空值字段" not in markdown
    assert "废弃字段" not in markdown


def test_resolver_passes_two_markdowns_and_rejects_non_image_values():
    captured = {}

    class FakeClient:
        async def complete_text(self, system, prompt):
            captured["system"] = system
            captured["prompt"] = prompt
            return "技术参数.接口.接口数量:2 个 <!-- original_id=[F001-P001] -->"

    review = "技术参数.接口.接口数量:32 个"
    image = "产品规格信息.接口说明.业务端口:2 个"
    result = asyncio.run(FillMarkdownResolver(FakeClient()).resolve(review, image))

    assert result.markdown == "技术参数.接口.接口数量:2 个"
    assert result.source_ids_by_target["技术参数.接口.接口数量"] == ("F001-P001",)
    assert not result.unfilled_source_records
    assert review in captured["prompt"]
    assert image in captured["prompt"]
    assert "original_id=[F001-P001]" in captured["prompt"]

    class InvalidValueClient:
        async def complete_text(self, *_args):
            return "技术参数.接口.接口数量:32 个 <!-- original_id=[F001-P001] -->"

    with pytest.raises(FillMarkdownError, match="与图片参数序号不一致"):
        asyncio.run(FillMarkdownResolver(InvalidValueClient()).resolve(review, image))


def test_resolver_lists_unfilled_image_parameter_ids():
    class FakeClient:
        async def complete_text(self, *_args):
            return "技术参数.接口.接口数量:2 个 <!-- original_id=[F001-P001] -->"

    result = asyncio.run(FillMarkdownResolver(FakeClient()).resolve(
        "技术参数.接口.接口数量:32 个",
        "产品规格.接口.数量:2 个\n产品规格.接口.速率:2048Kb/s",
    ))

    assert [item.original_id for item in result.unfilled_source_records] == ["F001-P002"]
