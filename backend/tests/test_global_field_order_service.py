from datetime import datetime

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from api.field_ordering import router
from database import Base, get_db
from schemas.task import (
    CategoryMappingRule,
    DetailSkuCategory,
    DetailSkuParameter,
    MappingVersion,
    SimilarityGroup,
    SimilarityGroupMember,
)
from features.field_review.global_field_order_service import (
    GlobalFieldOrderDraftConflict,
    GlobalFieldOrderVersionConflict,
    generate_global_field_order_draft,
    global_field_order,
    global_field_order_draft,
    refresh_global_field_order_draft_if_needed,
    replace_global_field_order,
)
from models.task import Parameter


def test_global_field_order_only_accepts_active_mapping_targets():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine)()
    try:
        active = SimilarityGroup(target_path="技术参数.基本信息.型号", target_key="技术参数.基本信息.型号", action="map", status="active")
        deleted = SimilarityGroup(target_path="技术参数.基本信息.废弃", target_key="技术参数.基本信息.废弃", action="delete", status="active")
        archived = SimilarityGroup(target_path="技术参数.基本信息.旧字段", target_key="技术参数.基本信息.旧字段", action="map", status="archived")
        session.add_all([active, deleted, archived])
        session.commit()

        initial = global_field_order(session)
        assert initial["candidates"] == ["技术参数.基本信息.型号"]
        assert initial["selected_paths"] == ["技术参数.基本信息.型号"]
        saved = replace_global_field_order(
            session,
            expected_version=0,
            selected_paths=["技术参数.基本信息.型号"],
        )
        assert saved["version"] == 1
        assert saved["selected_paths"] == ["技术参数.基本信息.型号"]
        with pytest.raises(ValueError, match="不在当前启用"):
            replace_global_field_order(session, expected_version=1, selected_paths=["技术参数.基本信息.废弃"])
        with pytest.raises(GlobalFieldOrderVersionConflict):
            replace_global_field_order(session, expected_version=0, selected_paths=[])
    finally:
        session.close()


def test_global_field_order_api_rejects_stale_save():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine)
    with factory() as db:
        db.add(SimilarityGroup(
            target_path="技术参数.基本信息.型号",
            target_key="技术参数.基本信息.型号",
            action="map",
            status="active",
        ))
        db.commit()
    app = FastAPI()
    app.include_router(router)

    def override_db():
        db = factory()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = override_db
    client = TestClient(app)
    assert client.get("/api/field-ordering/global").json()["candidates"] == ["技术参数.基本信息.型号"]
    preview = client.post("/api/field-ordering/global/suggest")
    assert preview.status_code == 200
    assert preview.json()["review"]["evidence_policy"] == "new_first"
    assert preview.json()["selected_paths"] == ["技术参数.基本信息.型号"]
    assert preview.json()["draft"]["status"] == "ready"
    draft = client.get("/api/field-ordering/global/draft").json()
    assert draft["selected_paths"] == ["技术参数.基本信息.型号"]
    assert client.get("/api/field-ordering/global").json()["version"] == 0
    saved = client.put("/api/field-ordering/global", json={
        "expected_version": 0,
        "selected_paths": ["技术参数.基本信息.型号"],
        "draft_revision": draft["revision"],
    })
    assert saved.status_code == 200
    assert client.get("/api/field-ordering/global/draft").json()["status"] == "none"
    stale = client.put("/api/field-ordering/global", json={
        "expected_version": 0,
        "selected_paths": [],
    })
    assert stale.status_code == 409


def test_new_unsaved_field_automatically_creates_persistent_draft():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    with sessionmaker(bind=engine)() as db:
        path = "技术参数.基本信息.型号"
        group = SimilarityGroup(
            target_path=path,
            target_key=path.casefold(),
            action="map",
            status="active",
        )
        db.add(group)
        db.flush()
        db.add(SimilarityGroupMember(
            group_id=group.id,
            source_path=path,
            source_key=path.casefold(),
            is_canonical=True,
            status="active",
        ))
        db.add(DetailSkuParameter(
            sku="sku-1",
            position=0,
            source_path=path,
            parameter_value="A",
            source_task_id="task-1",
            source_completed_at=datetime.now(),
        ))
        db.commit()

        generated = refresh_global_field_order_draft_if_needed(
            db, trigger_task_id="task-1",
        )

        assert generated["draft"]["status"] == "ready"
        assert generated["draft"]["trigger_task_id"] == "task-1"
        assert generated["draft"]["selected_paths"] == [path]
        assert global_field_order(db)["version"] == 0
        assert global_field_order_draft(db)["revision"] == 1

        saved = replace_global_field_order(
            db,
            expected_version=0,
            selected_paths=[path],
            draft_revision=1,
        )
        assert saved["version"] == 1
        assert global_field_order_draft(db)["status"] == "none"
        assert refresh_global_field_order_draft_if_needed(db)["status"] == "none"


def test_global_draft_includes_current_task_order_evidence():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    with sessionmaker(bind=engine)() as db:
        paths = [f"技术参数.基本信息.{name}" for name in ["A", "B", "C"]]
        for path in paths:
            group = SimilarityGroup(
                target_path=path, target_key=path.casefold(), action="map", status="active",
            )
            db.add(group)
            db.flush()
            db.add(SimilarityGroupMember(
                group_id=group.id, source_path=path, source_key=path.casefold(),
                is_canonical=True, status="active",
            ))
        for position, path in enumerate([paths[0], paths[2]]):
            db.add(DetailSkuParameter(
                sku="old", position=position, source_path=path, parameter_value="",
                source_task_id="old-task", source_completed_at=datetime.now(),
            ))
        db.commit()

        generated = generate_global_field_order_draft(db, current_contexts=[{
            "sku": "current",
            "parameters": [
                Parameter(一级="技术参数", 二级="基本信息", 参数名称=name, 参数值="")
                for name in ["A", "B", "C"]
            ],
        }])

        assert generated["selected_paths"] == paths
        assert generated["source_sku_count"] == 2


def test_global_draft_includes_category_targets_and_keeps_category_evidence():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    with sessionmaker(bind=engine)() as db:
        source = "技术参数.卡式收发器以太网电口(RJ45)参数.POE供电"
        global_target = "接口说明.以太网接口参数.POE供电"
        category_target = "技术参数.卡式收发器以太网接口参数.POE供电"
        group = SimilarityGroup(
            target_path=global_target, target_key=global_target.casefold(), action="map", status="active",
        )
        db.add(group)
        db.flush()
        db.add_all([
            SimilarityGroupMember(
                group_id=group.id, source_path=global_target, source_key=global_target.casefold(),
                is_canonical=True, status="active",
            ),
            SimilarityGroupMember(
                group_id=group.id, source_path=source, source_key=source.casefold(),
                is_canonical=False, status="active",
            ),
            CategoryMappingRule(
                major_category="收发器", minor_category="收发器机架",
                source_path=source, source_key=source.casefold(), mode="override",
                target_path=category_target, target_key=category_target.casefold(),
                action="map", status="active",
            ),
            DetailSkuCategory(
                sku="old", major_category="收发器", minor_category="收发器机架",
                source_row=1, import_version=1,
            ),
            DetailSkuParameter(
                sku="old", position=0, source_path=source, parameter_value="支持",
                source_task_id="old-task", source_completed_at=datetime.now(),
            ),
        ])
        db.commit()

        generated = generate_global_field_order_draft(db, current_contexts=[{
            "sku": "current",
            "major_category": "收发器",
            "minor_category": "收发器机架",
            "original_parameters": [Parameter(
                一级="技术参数", 二级="卡式收发器以太网电口(RJ45)参数",
                参数名称="POE供电", 参数值="支持",
            )],
            "parameters": [Parameter(
                一级="技术参数", 二级="卡式收发器以太网接口参数",
                参数名称="POE供电", 参数值="支持",
            )],
        }])

        assert set(generated["selected_paths"]) == {global_target, category_target}
        category_field = next(
            item for group in generated["review"]["groups"]
            for item in group["fields"] if item["path"] == category_target
        )
        assert category_field["coverage"] == 2


def test_draft_cannot_apply_after_mapping_version_changes():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    with sessionmaker(bind=engine)() as db:
        path = "技术参数.基本信息.型号"
        group = SimilarityGroup(
            target_path=path,
            target_key=path.casefold(),
            action="map",
            status="active",
        )
        db.add(group)
        db.flush()
        db.add(SimilarityGroupMember(
            group_id=group.id,
            source_path=path,
            source_key=path.casefold(),
            is_canonical=True,
            status="active",
        ))
        db.commit()
        draft = refresh_global_field_order_draft_if_needed(db)["draft"]

        db.add(MappingVersion(version=1, action="test", summary_json="{}"))
        db.commit()

        assert global_field_order_draft(db)["status"] == "stale"
        with pytest.raises(GlobalFieldOrderDraftConflict, match="已过期"):
            replace_global_field_order(
                db,
                expected_version=0,
                selected_paths=[path],
                draft_revision=int(draft["revision"]),
            )
