import json
from datetime import datetime

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from database import Base
from models.task import Parameter
from schemas.task import DetailSkuParameter, Task, TaskConfigSnapshot
from features.field_review.field_ordering_service import (
    _field_order, _insertion_gap, _select_anchor, version_priority,
)
from features.product_detail import product_detail_service as service


@pytest.mark.parametrize("paths, expected", [
    (["技术参数.基本信息.名称", "接口说明.光口.类型"], 1),
    (["技术参数.物理特性.尺寸", "接口说明.光口.类型"], 2),
    (["技术参数.基本信息.名称"], 3),
    (["技术参数.物理特性.尺寸"], 4),
    (["接口说明.光口.类型"], 5),
    (["技术参数.基本信息.名称", "接口说明.光口.类型", "其他.其他.其他"], 5),
    ([], 5),
])
def test_original_version_priority(paths, expected):
    items = [Parameter(一级=p, 二级=s, 参数名称=n, 参数值="") for p, s, n in (path.split(".") for path in paths)]
    assert version_priority(items) == expected


def test_priority_applies_to_anchor_pairs_and_insertion_gaps():
    candidates = [{"sequence": ["A"], "source_index": rank, "version_priority": rank,
                   "is_new_version": rank < 5, "sku": str(rank)} for rank in range(1, 6)]
    candidates[-1]["sequence"] = ["A", "B", "C"]
    assert _select_anchor(candidates)["sku"] == "1"
    sequences = [["B", "A"]] * 30 + [["A", "B"], ["B", "C"]]
    ordered, evidence = _field_order(["A", "B", "C"], sequences, [4] * 30 + [5, 1])
    assert ordered == ["A", "B", "C"]
    assert evidence["A"]["pair_evidence"][0]["before"] == 1
    gap, _, _ = _insertion_gap("X", ["A"], [["X", "A"]] * 30 + [["A", "X"]], [4] * 30 + [5])
    assert gap == 1


@pytest.fixture
def source_case(monkeypatch):
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        paths = ["技术参数.基本信息.品牌", "接口说明.光接口参数.光接口", "技术参数.基本信息.名称",
                 "技术参数.物理特性.尺寸", "技术参数.基本信息.已删除字段"]
        db.add_all([DetailSkuParameter(
            id=str(index), sku="7269840", position=index, source_path=path, parameter_value=f"历史值{index}",
            source_task_id="source", source_completed_at=datetime.now(),
        ) for index, path in enumerate(paths)])
        db.commit()
        current = [paths[0], paths[1], "技术参数.基本信息.产品名称", paths[3]]
        source = {"parameter_columns": current, "empty_skus": [], "duplicate_skus": [], "invalid_fields": [],
                  "ignored_fields": [], "records": [{
                      "sku": "7269840", "record_id": "r", "category": ["视频光端机", "SDI全高清光端机"],
                      "product_name": "", "product_model": "", "source_values": {path: f"飞书值{i}" for i, path in enumerate(current)},
                      "source_attachments": {"原产品图": ["token"]}, "attachments": {"原产品图": ["crop.png"]},
                  }]}
        monkeypatch.setattr(service, "active_mapping_map", lambda *_: {})
        monkeypatch.setattr(service, "global_field_order", lambda *_: {"version": 1, "selected_paths": current})
        monkeypatch.setattr(service, "current_mapping_version", lambda *_: 1)
        yield db, source


def decisions_for(checked):
    return {item["key"]: "技术参数.基本信息.产品名称" if item["source_path"].endswith(".名称")
            else "技术参数" if item["kind"] == "image" else ""
            for item in checked["field_differences"]}


def test_rename_removal_and_image_confirmation_use_live_feishu_values(source_case):
    db, source = source_case
    first = service._preflight_source(db, source)
    assert first["valid"] is False
    assert len(first["field_differences"]) == 3
    assert first["records"][0]["ordering_ready"] is False
    assert next(item for item in first["field_differences"] if item["kind"] == "image")["images"] == ["crop.png"]
    checked = service._preflight_source(db, source, field_decisions=decisions_for(first), field_signature=first["field_signature"])
    assert checked["valid"] is True
    record = checked["records"][0]
    assert record["values"] == source["records"][0]["source_values"]
    assert record["ordered_paths"] == ["技术参数.基本信息.品牌", "技术参数.基本信息.产品名称",
                                       "技术参数.物理特性.尺寸", "接口说明.光接口参数.光接口"]
    assert record["attachments"] == {"技术参数": ["crop.png"]}
    assert record["image_field_aliases"]["技术参数.基本信息.产品名称"] == ["名称"]
    assert "技术参数.基本信息.已删除字段" not in record["image_field_aliases"]
    assert record["source_attachments"] == {"技术参数": ["token"]}
    assert "技术参数.基本信息.已删除字段" not in record["ordered_paths"]
    assert all(item["status"] != "pending" for item in checked["field_differences"])


def test_image_field_alias_uses_manual_decision_before_saved_mapping(source_case, monkeypatch):
    db, source = source_case
    original = "技术参数.基本信息.名称"
    old_target = "技术参数.基本信息.产品名称"
    new_target = "技术参数.基本信息.品牌"
    monkeypatch.setattr(service, "active_mapping_map", lambda *_: {original: ("map", old_target)})
    first = service._preflight_source(db, source)
    decisions = decisions_for(first)
    decisions[json.dumps([source["records"][0]["category"], "field", original], ensure_ascii=False, separators=(",", ":"))] = new_target
    checked = service._preflight_source(db, source, field_decisions=decisions)
    aliases = checked["records"][0]["image_field_aliases"]
    assert "名称" in aliases[new_target]
    assert "名称" not in aliases.get(old_target, [])


def test_stale_schema_or_invalid_target_cannot_pass_confirmation(source_case):
    db, source = source_case
    first = service._preflight_source(db, source)
    decisions = decisions_for(first)
    source["parameter_columns"].append("技术参数.基本信息.新字段")
    stale = service._preflight_source(db, source, field_decisions=decisions, field_signature=first["field_signature"])
    assert stale["valid"] is False
    assert any("飞书字段已变化" in item["reason"] for item in stale["errors"])
    decisions[next(iter(decisions))] = "不存在.分组.字段"
    with pytest.raises(ValueError, match="不在当前飞书字段"):
        service._preflight_source(db, source, field_decisions=decisions)


def test_unconfirmed_record_cannot_preview_and_interleaved_titles_are_grouped(source_case):
    db, source = source_case
    checked = service._preflight_source(db, source)
    with pytest.raises(ValueError, match="先确认"):
        service._preview_render_input(checked["records"][0], service.default_template().to_dict(), [])
    fields = source["parameter_columns"]
    template = service.reconcile_template(service.default_template(), fields)
    assert [section.primary for section in template.sections] == ["技术参数", "技术参数", "接口说明"]


@pytest.mark.parametrize("target", ["技术参数", "技术参数.物理特性", "技术参数.物理特性.尺寸"])
def test_picture_is_kept_when_target_has_no_text_value(source_case, tmp_path, target):
    from PIL import Image
    from features.product_detail.renderer import PageRenderer

    db, source = source_case
    picture = tmp_path / "crop.png"
    Image.new("RGB", (20, 10), "white").save(picture)
    source["records"][0]["source_values"] = {}
    source["records"][0]["attachments"] = {"原产品图": [str(picture)]}
    first = service._preflight_source(db, source)
    decisions = decisions_for(first)
    image_key = next(item["key"] for item in first["field_differences"] if item["kind"] == "image")
    decisions[image_key] = target
    checked = service._preflight_source(db, source, field_decisions=decisions)
    assert checked["valid"]
    record = checked["records"][0]
    assert record["values"] == {}
    product, template = service._preview_render_input(record, service.default_template().to_dict(), record["ordered_paths"])
    rendered = PageRenderer().html(product, template).html
    assert rendered.count('<img ') == 1
    if target == "技术参数":
        assert '<h2 ' not in rendered


def test_crop_gate_rejects_removed_target_before_creating_feishu_fields(monkeypatch, tmp_path):
    from features.product_detail import visual_attachment_service as visual
    import components.lark_client

    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    snapshot = tmp_path / "snapshot.json"
    snapshot.write_text(json.dumps({"source": {"base_token": "base", "table_id": "table", "sku_field": "SKU",
                                                "parameter_columns": ["技术参数.基本信息.名称"]},
                                    "records": [{"sku": "s", "values": {"技术参数.基本信息.名称": "产品"}}]}), encoding="utf-8")
    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps({"items": [{"sku": "s", "crops": [{"crop_path": "crop.png",
                        "field_path": "已删除一级", "start_text": "原图", "mapping_status": "resolved"}]}]}), encoding="utf-8")
    monkeypatch.setattr(visual, "visual_snapshot_path", lambda _: snapshot)

    class ReadOnlyClient:
        def list_fields(self, *_):
            return [{"field_name": "技术参数.基本信息.名称", "type": "1"}]

        def create_fields(self, *_):
            pytest.fail("差异确认前不得创建字段")

    monkeypatch.setattr(components.lark_client, "LarkClient", ReadOnlyClient)
    with Session(engine) as db:
        task = Task(id="test-crop-gate", name="图片测试", status="awaiting_review")
        db.add(task)
        db.add(TaskConfigSnapshot(task_id=task.id, task_type="product_detail_visual_sync", summary_json=json.dumps({
            "phase": "review_pilot", "pilot_manifest": str(manifest)})))
        db.commit()
        checked = visual.visual_review(db, task.id)
        assert checked["items"][0]["field_options"] == ["技术参数", "技术参数.基本信息", "技术参数.基本信息.名称"]
        assert checked["items"][0]["crops"][0]["mapping_status"] == "unresolved"
        assert checked["items"][0]["crops"][0]["field_path"] == ""
        with pytest.raises(ValueError, match="不属于当前飞书"):
            visual.approve_visual_sync_pilot(db, task.id, [{"sku": "s", "crop_path": "crop.png", "action": "keep", "field_path": "已删除一级"}])
