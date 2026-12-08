from datetime import datetime
import json

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from database import Base
from config import settings
from api.field_mapping_groups import get_field_evidence_file, inspect_field_mapping
from features.field_review.ai_evidence_service import (
    evidence_artifact_path,
    effective_field_mapping,
    field_evidence,
    field_inventory,
    preview_field_impact,
)
from features.field_review.similarity_group_service import MappingVersionConflict, current_mapping_version
from schemas.task import (
    CategoryMappingRule, DetailCatalogPathIndexState, DetailSkuCategoryDecision, DetailSkuParameter,
    MappingVersion, SimilarityGroup, SimilarityGroupMember,
)


@pytest.fixture()
def db():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine, autoflush=False)()
    try:
        yield session
    finally:
        session.close()
        Base.metadata.drop_all(engine)


def test_evidence_layers_and_dry_run_do_not_commit(db):
    source = "接口参数.音频接口.旧称"
    target = "接口参数.音频接口.标准称"
    db.add(SimilarityGroup(id="group-1", target_path=target, target_key=target.casefold(),
                           action="map", is_persistent=False, status="active"))
    db.add(SimilarityGroupMember(id="member-1", group_id="group-1", source_path=source,
                                 source_key=source.casefold(), status="active"))
    db.add(SimilarityGroupMember(id="member-canonical", group_id="group-1", source_path=target,
                                 source_key=target.casefold(), is_canonical=True, status="active"))
    db.add(CategoryMappingRule(id="rule-1", major_category="光模块", minor_category="DAC",
                               scope_level="minor", source_path=source, source_key=source.casefold(),
                               mode="disabled", target_path=source, target_key=source.casefold(),
                               action="map", status="active"))
    db.add(DetailSkuCategoryDecision(sku="SKU-1", major_category="光模块", minor_category="DAC", origin="manual"))
    db.add(DetailSkuCategoryDecision(sku="SKU-2", major_category="线缆", minor_category="铜缆", origin="manual"))
    db.add(DetailSkuParameter(id="evidence-1", sku="SKU-1", position=0, source_path=source,
                              parameter_value="10 dB", source_task_id="task-1", source_file="sample.png",
                              standard_path_override="接口参数.音频接口.历史人工目标",
                              source_completed_at=datetime.now()))
    db.add(DetailSkuParameter(id="evidence-2", sku="SKU-2", position=0, source_path=source,
                              parameter_value="8 dB", source_task_id="task-2",
                              source_completed_at=datetime.now()))
    db.add(DetailSkuParameter(id="evidence-raw", sku="SKU-2", position=1,
                              source_path="接口参数.音频接口.未登记", parameter_value="A",
                              source_task_id="task-2", source_completed_at=datetime.now()))
    db.commit()

    inventory = field_inventory(db, scope="all", query="旧称")
    assert inventory["total"] == 2
    evidence = field_evidence(db, source_path=source)
    assert evidence["items"][0]["evidence_id"] == "evidence-1"
    assert evidence["items"][0]["historical_standard_path_override"] == "接口参数.音频接口.历史人工目标"
    effective = effective_field_mapping(db, source_path=source, major="光模块", minor="DAC")
    assert effective["basis"] == "current_rules_preview"
    assert effective["effective"]["scope"] == "minor"
    assert effective["effective"]["target_path"] == source
    assert effective_field_mapping(db, source_path="接口参数.音频接口.未登记", major="线缆", minor="铜缆")["effective"] == {
        "scope": "unmapped", "mode": "unmapped", "target_path": "", "action": "unmapped",
    }
    assert field_inventory(db, scope="observed")["items"][0]["source_path"] == "接口参数.音频接口.未登记"

    preview = preview_field_impact(db, expected_version=0, changes=[
        {"operation": "set_group_persistent", "group_id": "group-1", "is_persistent": True},
    ])
    assert preview["valid"] is True, preview
    assert preview["affected_sku_count"] == 1
    assert preview["affected_skus"] == ["SKU-2"]
    assert preview["matched_source_sku_count"] == 2
    assert preview["impact_basis"] == "current_rules_by_effective_category_not_catalog_display"
    assert current_mapping_version(db) == 0
    assert db.query(MappingVersion).count() == 0
    assert db.query(DetailCatalogPathIndexState).count() == 0
    assert db.get(SimilarityGroup, "group-1").is_persistent is False

    conflict = preview_field_impact(db, expected_version=0, changes=[
        {"operation": "move_member", "member_id": "missing", "target_group_id": "group-1"},
    ])
    assert conflict["valid"] is False
    assert current_mapping_version(db) == 0
    with pytest.raises(MappingVersionConflict):
        preview_field_impact(db, expected_version=1, changes=[])

    scoped = preview_field_impact(db, expected_version=0, changes=[{
        "operation": "set_category_rule", "major": "光模块", "minor": "DAC",
        "scope_level": "minor", "source_path": source, "mode": "override",
        "target_path": "接口参数.音频接口.新目标", "action": "map",
    }])
    assert scoped["valid"] is True, scoped
    assert scoped["affected_skus"] == ["SKU-1"]


def test_evidence_files_are_linked_by_row_and_restricted_to_tasks_dir(db, tmp_path, monkeypatch):
    trusted = tmp_path / "trusted"
    trusted.mkdir()
    monkeypatch.setattr(settings, "TASKS_DIR", trusted)
    task_dir = trusted / "field_task-1"
    task_dir.mkdir()
    image = task_dir / "parameter.png"
    image.write_bytes(b"image")
    artifact_dir = trusted / "task-1_extraction_markdown"
    artifact_dir.mkdir()
    (artifact_dir / "001_parameter.md").write_text("# 参数", encoding="utf-8")
    (artifact_dir / "manifest.json").write_text(json.dumps({"images": [{
        "image_name": image.name, "markdown_file": "001_parameter.md",
    }]}), encoding="utf-8")
    source = "接口参数.音频接口.图示字段"
    db.add(DetailSkuParameter(id="inside", sku="SKU-1", position=0, source_path=source,
                              parameter_value="A", source_task_id="task-1", source_file=str(image),
                              source_completed_at=datetime.now()))
    other_task_dir = trusted / "field_task-2"
    other_task_dir.mkdir()
    outside = other_task_dir / "parameter.png"
    outside.write_bytes(b"image")
    db.add(DetailSkuParameter(id="outside", sku="SKU-2", position=0, source_path=source,
                              parameter_value="B", source_task_id="task-1", source_file=str(outside),
                              source_completed_at=datetime.now()))
    db.commit()

    rows = {item["evidence_id"]: item for item in field_evidence(db, source_path=source)["items"]}
    assert rows["inside"]["source_path"] == source
    assert rows["inside"]["image_available"] and rows["inside"]["markdown_available"]
    assert rows["inside"]["markdown_url"] == "/api/field-mapping-groups/evidence/inside/markdown"
    assert not rows["outside"]["image_available"]
    assert not rows["outside"]["markdown_available"]
    assert evidence_artifact_path(db.get(DetailSkuParameter, "outside"), "image") is None
    assert evidence_artifact_path(db.get(DetailSkuParameter, "outside"), "markdown") is None
    foreign_markdown = other_task_dir / "private.md"
    foreign_markdown.write_text("private", encoding="utf-8")
    assert evidence_artifact_path(DetailSkuParameter(
        source_task_id="task-1", source_file=str(foreign_markdown),
    ), "markdown") is None
    inspection = inspect_field_mapping(query="图示字段", source_path=source, major="", minor="",
                                       inventory_cursor="", evidence_cursor="", limit=50, db=db)
    assert inspection["inventory"]["total"] == 1
    assert inspection["evidence"]["total"] == 2
    assert inspection["effective"] is None
    assert get_field_evidence_file("inside", "markdown", db).path == str(artifact_dir / "001_parameter.md")


def test_symlink_task_and_ancestor_directories_cannot_expose_other_task(tmp_path, monkeypatch):
    trusted = tmp_path / "trusted"
    trusted.mkdir()
    monkeypatch.setattr(settings, "TASKS_DIR", trusted)
    other = trusted / "field_task-2"
    other.mkdir()
    (other / "secret.png").write_bytes(b"image")
    (other / "secret.md").write_text("secret", encoding="utf-8")
    linked_task = trusted / "field_task-1"
    linked_legacy = trusted / "task-1_extraction_markdown"
    try:
        linked_task.symlink_to(other, target_is_directory=True)
        linked_legacy.symlink_to(other, target_is_directory=True)
    except OSError as error:
        pytest.skip(f"当前环境无法创建目录符号链接：{error}")

    assert evidence_artifact_path(DetailSkuParameter(
        source_task_id="task-1", source_file=str(linked_task / "secret.png"),
    ), "image") is None
    assert evidence_artifact_path(DetailSkuParameter(
        source_task_id="task-1", source_file=str(linked_legacy / "secret.md"),
    ), "markdown") is None

    linked_task.unlink()
    linked_task.mkdir()
    owned = linked_task / "owned"
    owned.mkdir()
    (owned / "photo.png").write_bytes(b"image")
    ancestor_link = linked_task / "alias"
    ancestor_link.symlink_to(owned, target_is_directory=True)
    assert evidence_artifact_path(DetailSkuParameter(
        source_task_id="task-1", source_file=str(ancestor_link / "photo.png"),
    ), "image") is None
