import io
from types import SimpleNamespace

import pytest
from PIL import Image

from features.product_detail import design_content as content
from features.product_detail.models import FieldConfig, ProductRecord, SectionConfig, TemplateConfig
from features.product_detail.renderer import PageRenderer


VALUE = "技术参数.基本信息.示例"
IMAGE = "图片｜技术参数.基本信息"
CAPTION = "图注｜技术参数.基本信息"


def test_preview_names_keep_original_style_keys_and_paginated_primary_label():
    section = SectionConfig(key="技术参数.基本信息", primary="技术参数", title="基本信息",
                            fields=[FieldConfig(key=VALUE, label="示例")])
    template = TemplateConfig(sections=[section])
    item = ProductRecord(0, "1001", "", "", "", {}, {}, values={VALUE: "原值"},
                         display_names={"技术参数": "参数新标题", "技术参数.基本信息": "基本资料", VALUE: "新名字"})
    html = PageRenderer().html(item, template).html
    assert 'data-layout-key="技术参数" data-original-title="参数新标题"' in html
    assert '<span>基本资料</span>' in html
    assert '<span>新</span><span>名</span><span>字</span>' in html


def sample_for(record_id):
    fields = {"商品编号": "1000" + record_id, VALUE: "原值"}
    schemas = [{"id": field_id, "name": name, "type": kind} for field_id, name, kind in (
        ("sku", "商品编号", "text"), ("value", VALUE, "text"), ("image", IMAGE, "attachment"),
        ("caption", CAPTION, "text"),
    )]
    return SimpleNamespace(state={"base_token": "base", "table_id": "table", "schemas": schemas, "request": {}},
        request={}, fields=fields, record={"record_id": record_id, "sku": fields["商品编号"],
            "values": {VALUE: "原值"}, "assets": [], "input_attachments": {IMAGE: ["first", "second", "third"]}})


def test_drafts_are_visible_at_separate_scopes_and_rename_uses_field_ids(tmp_path, monkeypatch):
    monkeypatch.setattr(content.settings, "TASKS_DIR", tmp_path)
    first, second = sample_for("1"), sample_for("2")
    content.save_cell(first, "value", path=VALUE, value="草稿值")
    edits = content.save_name(first, "技术参数.基本信息", "基础资料")
    assert edits["name_changes"] == [
        {"before": VALUE, "after": "技术参数.基础资料.示例"},
        {"before": IMAGE, "after": "图片｜技术参数.基础资料"},
        {"before": CAPTION, "after": "图注｜技术参数.基础资料"},
    ]
    assert content.public(second)["values"][VALUE]["value"] == "原值"
    assert content.public(second)["name_changes"] == edits["name_changes"]
    assert content.apply(first, first.record) == {}
    assert first.record["values"][VALUE] == "草稿值"
    renamed = []
    schemas = first.state["schemas"]

    def rename(base, table, field_id, before, after):
        target = next(field for field in schemas if field["id"] == field_id)
        assert target["name"] == before
        target["name"] = after
        renamed.append(field_id)

    client = SimpleNamespace(list_fields=lambda *_: schemas, rename_bitable_field=rename)
    monkeypatch.setattr(content, "LarkClient", lambda: client)
    with pytest.raises(ValueError, match="草稿已有更新"):
        content.publish(first, "names", "wrong-signature")
    content.publish(first, "names", edits["name_signature"])
    assert renamed == ["value", "image", "caption"]
    assert not content.public(first)["name_changes"]
    assert content.public(first)["cell_changes"]


def test_saved_and_transient_sku_display_names_keep_table_and_other_sku_unchanged(tmp_path, monkeypatch):
    monkeypatch.setattr(content.settings, "TASKS_DIR", tmp_path)
    first, second = sample_for("1"), sample_for("2")
    updated = content.save_display_name(first, "技术参数.基本信息", "单个 SKU 标题")
    assert updated["names"] == {"技术参数.基本信息": "单个 SKU 标题"}
    assert content.public_names(first)["changes"] == []
    assert content.public(second)["names"] == {}
    assert content.apply(first, first.record, {"kind": "name", "path": "技术参数.基本信息", "value": "临时名称"}) == {
        "技术参数.基本信息": "临时名称",
    }
    assert content.apply(first, first.record) == {"技术参数.基本信息": "单个 SKU 标题"}


def test_writes_scaled_attachment_in_place_and_detects_changes(tmp_path, monkeypatch):
    monkeypatch.setattr(content.settings, "TASKS_DIR", tmp_path)
    sample = sample_for("1")
    raw = io.BytesIO()
    Image.new("RGB", (120, 80)).save(raw, format="PNG")
    draft = content.save_cell(sample, "image", field=IMAGE, index=1, image_bytes=raw.getvalue(), filename="test.png", width=60)
    assert content.apply(sample, sample.record, {"kind": "value", "path": VALUE, "value": "临时值"}) == {}
    assert sample.record["values"][VALUE] == "临时值"
    assert len(sample.record["assets"]) == 1
    actual = {**sample.fields, IMAGE: [{"file_token": token} for token in ("first", "second", "third")]}
    writes = []

    def upload(base, path):
        with Image.open(path) as image:
            assert image.size == (60, 40)
        return "replacement"

    def update(base, table, record_id, changes):
        assert record_id == "1"
        writes.append(changes)
        actual.update(changes)

    client = SimpleNamespace(list_fields=lambda *_: sample.state["schemas"], get_record=lambda *_: {"fields": actual},
        upload_attachment_image=upload, update_attachment_fields=update)
    monkeypatch.setattr(content, "LarkClient", lambda: client)
    actual[IMAGE][1]["file_token"] = "edited elsewhere"
    with pytest.raises(ValueError, match="飞书单元格已变化"):
        content.publish(sample, "sku", draft["cell_signature"])
    actual[IMAGE][1]["file_token"] = "second"
    content.publish(sample, "sku", draft["cell_signature"])
    assert writes == [{IMAGE: [{"file_token": token} for token in ("first", "replacement", "third")]}]
    assert not content.public(sample)["cell_changes"]
