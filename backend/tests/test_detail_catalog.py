import hashlib
import json
import os
import re
import zipfile
from datetime import datetime, timedelta
from io import BytesIO
from pathlib import Path

import openpyxl
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from config import settings
from database import Base
from schemas.task import (
    DetailSkuCategory,
    DetailSkuCategoryConflict,
    DetailSkuCategoryDecision,
    DetailCatalogMigrationConflict,
    DetailSkuParameter,
    SimilarityGroup,
    SimilarityGroupMember,
    Task,
    TaskConfigSnapshot,
)
from features.detail_catalog.detail_catalog_service import (
    backfill_detail_sku_catalog,
    inspect_category_workbook,
    list_category_reviews,
    list_category_paths,
    preview_category_import,
    replace_category_import,
    replace_sku_catalog_from_contexts,
    refresh_detail_category_reviews,
    resolve_category_reviews,
    search_skus,
    sku_detail,
    original_parameter_sources,
    _task_sku_directories,
)
from features.detail_catalog.legacy_detail_catalog_migration_service import (
    list_legacy_migration_conflicts,
    migrate_requested_legacy_catalogs,
    resolve_legacy_migration_conflict,
)
from features.detail_catalog.detail_path_index_service import (
    invalidate_path_index,
    rebuild_path_index,
)


@pytest.fixture()
def db(monkeypatch):
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine, autoflush=False)()
    monkeypatch.setattr(
        "features.detail_catalog.detail_catalog_service.schedule_path_index_rebuild",
        lambda: False,
    )
    try:
        yield session
    finally:
        session.close()
        Base.metadata.drop_all(engine)


def workbook_bytes(rows, sheet="分类"):
    workbook = openpyxl.Workbook()
    worksheet = workbook.active
    worksheet.title = sheet
    for row in rows:
        worksheet.append(row)
    output = BytesIO()
    workbook.save(output)
    workbook.close()
    return output.getvalue()


def with_truncated_sheet_dimension(content: bytes) -> bytes:
    """模拟 Excel 的维度元数据只声明 A 列，但实际表头有多个列。"""
    source = BytesIO(content)
    output = BytesIO()
    with zipfile.ZipFile(source) as archive, zipfile.ZipFile(output, "w") as rewritten:
        for item in archive.infolist():
            data = archive.read(item.filename)
            if item.filename == "xl/worksheets/sheet1.xml":
                data = re.sub(
                    rb'<dimension ref="[^"]+"/>',
                    b'<dimension ref="A1:A3"/>',
                    data,
                    count=1,
                )
            rewritten.writestr(item, data)
    return output.getvalue()


def add_mapping(db, source, target, action="map"):
    group = SimilarityGroup(target_path=target, target_key=target.casefold(), action=action)
    db.add(group)
    db.flush()
    db.add(SimilarityGroupMember(
        group_id=group.id,
        source_path=source,
        source_key=source.casefold(),
        is_canonical=source == target,
    ))
    if source != target:
        db.add(SimilarityGroupMember(
            group_id=group.id,
            source_path=target,
            source_key=target.casefold(),
            is_canonical=True,
        ))
    db.commit()


def context(sku, parameters, table="光端机"):
    return {
        "sku": sku,
        "table_name": table,
        "source_file": f"{sku}.jpg",
        "parameters": parameters,
    }


def parameter(primary, secondary, name, value):
    return {"一级": primary, "二级": secondary, "参数名称": name, "参数值": value}


def test_original_parameter_skus_and_original_directories(db, tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "TASKS_DIR", tmp_path)
    target, source = "标准.接口.光接口", "原始.接口.光纤接口"
    add_mapping(db, source, target)
    member = db.query(SimilarityGroupMember).filter_by(source_path=source).one()
    member.first_sku = "historical"
    member.source_task_id = "history"
    member.source_file = r"C:\temp\historical_long.jpg"
    db.add(Task(id="history", name="历史审核", status="completed"))
    for sku, override in (("1001", None), ("1002", None), ("elsewhere", "其他.接口.字段")):
        db.add(DetailSkuParameter(
            sku=sku, position=1, source_path=source, source_task_id="task-dir",
            source_file=r"C:\exports\新增参数表.xlsx", standard_path_override=override,
            source_completed_at=datetime.now(),
        ))
    db.commit()
    directory = r"\\server\产品图\1001"
    (tmp_path / "task-dir_sku_contexts.json").write_text(json.dumps({"extracted_contexts": [
        {"sku": "1001", "path": directory, "image_result": {"long_image_path": r"C:\temp\1001_long.jpg"}},
        {"sku": "1002", "source_file": r"C:\exports\新增参数表.xlsx", "image_result": {"long_image_path": r"C:\temp\1002_long.jpg"}},
    ]}), encoding="utf-8")
    result = original_parameter_sources(db, standard_path=target, source_name="光纤接口")
    assert result["total"] == 3
    by_sku = {item["sku"]: item for item in result["items"]}
    assert by_sku["1001"]["directories"] == [directory]
    assert by_sku["1002"]["directories"] == []
    assert by_sku["historical"]["directories"] == []
    assert by_sku["historical"]["historical"] is True
    assert by_sku["historical"]["is_new_version"] is False
    assert by_sku["1001"]["historical"] is False
    assert original_parameter_sources(db, standard_path=target, source_name="不存在")["total"] == 0

    # 没有 SKU 时仍解释映射出处；归档后的记录不得继续展示。
    db.query(DetailSkuParameter).delete()
    member.first_sku = ""
    db.commit()
    result = original_parameter_sources(db, standard_path=target, source_name="光纤接口")
    assert result["total"] == 0
    assert "未记录关联 SKU" in result["message"]
    assert "历史审核" in result["provenance"][0]
    member.status = "archived"
    db.commit()
    assert original_parameter_sources(db, standard_path=target, source_name="光纤接口")["provenance"] == []


@pytest.mark.parametrize("extra_paths, expected", [
    (["技术参数.电气.电压"], True),
    (["技术参数.电气.电压", "技术参数.电气.功率"], True),
    ([], False),
    (["技术参数.电气.电压", "其他.电气.功率"], False),
    (["旧版参数.电气.电压"], False),
    (["技术参数.电气.电压", "不完整路径"], False),
])
def test_original_parameter_new_version_uses_all_source_paths(db, tmp_path, monkeypatch, extra_paths, expected):
    monkeypatch.setattr(settings, "TASKS_DIR", tmp_path)
    source, target = "接口说明.接口.光纤接口", "标准.接口.光接口"
    add_mapping(db, source, target)
    for position, path in enumerate([source, *extra_paths], start=1):
        db.add(DetailSkuParameter(
            sku="1001", position=position, source_path=path, source_task_id="version-test",
            standard_path_override=target if position == 1 else "标准.电气.电压",
            source_completed_at=datetime.now(),
        ))
    db.commit()
    result = original_parameter_sources(db, standard_path=target, source_name="光纤接口")
    assert result["total"] == 1
    assert result["items"][0]["is_new_version"] is expected
    # 审核目录替换后应立即重新判断，无须重新发布设计端。
    db.query(DetailSkuParameter).filter_by(sku="1001").update({"source_path": source})
    db.commit()
    assert original_parameter_sources(db, standard_path=target, source_name="光纤接口")["items"][0]["is_new_version"] is False


def test_directory_cache_reuses_reads_and_refreshes_changed_files(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "TASKS_DIR", tmp_path)
    task_id = "directory-cache"
    path = tmp_path / f"{task_id}_sku_contexts.json"
    assert _task_sku_directories(task_id) == {}
    path.write_text(json.dumps([{"sku": "1001", "path": r"C:\products\1001"}]), encoding="utf-8")
    assert _task_sku_directories(task_id)["1001"] == {r"C:\products\1001"}
    with monkeypatch.context() as patch:
        def unexpected_read(*args, **kwargs):
            raise AssertionError("未修改的文件不应重复读取")
        patch.setattr(Path, "read_text", unexpected_read)
        assert _task_sku_directories(task_id)["1001"] == {r"C:\products\1001"}
    path.write_text(json.dumps([{"sku": "1001", "path": r"C:\new-products\1001"}]), encoding="utf-8")
    assert _task_sku_directories(task_id)["1001"] == {r"C:\new-products\1001"}
    path.unlink()
    assert _task_sku_directories(task_id) == {}


def test_category_import_inspect_preview_replace_and_conflict(db):
    from features.field_review.similarity_group_service import current_mapping_version

    mapping_version = current_mapping_version(db)
    content = workbook_bytes([
        ["产品线", "产品类", "商品编号", "备注"],
        ["传输", "光端机", 1001, "a"],
        ["传输", "光端机", "1001", "重复"],
        ["传输", "转换器", "1002", "b"],
    ])
    inspected = inspect_category_workbook(content)
    assert inspected["sheets"][0]["headers"] == ["产品线", "产品类", "商品编号", "备注"]

    preview = preview_category_import(
        db, content, sheet_name="分类", major_column="产品线",
        minor_column="产品类", sku_column="商品编号",
    )
    assert preview["valid"] is True
    assert preview["row_count"] == 2
    assert preview["duplicate_count"] == 1
    result = replace_category_import(
        db, content, filename="分类.xlsx", sheet_name="分类",
        major_column="产品线", minor_column="产品类", sku_column="商品编号",
        expected_hash=preview["file_hash"], expected_version=preview["expected_version"],
    )
    assert result["version"] == 1
    assert result["major_rule_changes"] == 0
    assert current_mapping_version(db) == mapping_version
    assert db.get(DetailSkuCategory, "1001").minor_category == "光端机"

    conflicting = workbook_bytes([
        ["大类", "小类", "SKU"],
        ["A", "B", "1"],
        ["A", "C", "1"],
    ])
    conflict_preview = preview_category_import(
        db, conflicting, sheet_name="分类", major_column="大类",
        minor_column="小类", sku_column="SKU",
    )
    assert conflict_preview["valid"] is False
    assert "同时属于" in conflict_preview["errors"][0]


def test_category_import_detects_header_below_title_and_serial_row(db):
    content = workbook_bytes([
        ["详情页模板总览"],
        ["序号", "大类", "小类", "SKU", ""],
        [1, "传输", "光端机", "1001"],
        [2, "传输", "转换器", "1002"],
    ], sheet="最新路径总表")

    inspected = inspect_category_workbook(content)
    sheet = inspected["sheets"][0]
    assert sheet["header_row"] == 2
    assert sheet["headers"] == ["序号", "大类", "小类", "SKU", ""]
    assert sheet["samples"][0]["SKU"] == "1001"

    preview = preview_category_import(
        db,
        content,
        sheet_name="最新路径总表",
        major_column="大类",
        minor_column="小类",
        sku_column="SKU",
    )
    assert preview["valid"] is True
    assert preview["row_count"] == 2
    assert preview["sample"][0]["source_row"] == 3


def test_category_import_skips_missing_sku_and_keeps_missing_categories_unclassified(db):
    content = workbook_bytes([
        ["大类", "小类", "SKU"],
        ["传输", "光端机", "1001"],
        ["", "", "1002"],
        ["传输", "", "1003"],
        ["传输", "交换机", ""],
    ])

    preview = preview_category_import(
        db,
        content,
        sheet_name="分类",
        major_column="大类",
        minor_column="小类",
        sku_column="SKU",
    )
    assert preview["valid"] is True
    assert preview["row_count"] == 1
    assert preview["unclassified_sku_count"] == 2
    assert preview["skipped_without_sku_count"] == 1
    assert preview["errors"] == []


def test_category_import_ignores_truncated_excel_dimension_metadata(db):
    content = with_truncated_sheet_dimension(workbook_bytes([
        ["序号", "大类", "小类", "SKU"],
        [1, "传输", "光端机", "1001"],
        [2, "传输", "转换器", "1002"],
    ]))

    inspected = inspect_category_workbook(content)
    assert inspected["sheets"][0]["headers"] == ["序号", "大类", "小类", "SKU"]
    preview = preview_category_import(
        db,
        content,
        sheet_name="分类",
        major_column="大类",
        minor_column="小类",
        sku_column="SKU",
    )
    assert preview["valid"] is True
    assert preview["row_count"] == 2


def test_category_replace_rejects_stale_hash_and_version(db):
    content = workbook_bytes([["大类", "小类", "SKU"], ["A", "B", "1"]])
    preview = preview_category_import(
        db, content, sheet_name="分类", major_column="大类", minor_column="小类", sku_column="SKU"
    )
    with pytest.raises(ValueError, match="文件内容已变化"):
        replace_category_import(
            db, content, filename="a.xlsx", sheet_name="分类", major_column="大类",
            minor_column="小类", sku_column="SKU", expected_hash="wrong", expected_version=0,
        )
    replace_category_import(
        db, content, filename="a.xlsx", sheet_name="分类", major_column="大类",
        minor_column="小类", sku_column="SKU", expected_hash=preview["file_hash"], expected_version=0,
    )
    with pytest.raises(ValueError, match="分类版本已变化"):
        replace_category_import(
            db, content, filename="a.xlsx", sheet_name="分类", major_column="大类",
            minor_column="小类", sku_column="SKU", expected_hash=preview["file_hash"], expected_version=0,
        )

    invalid = workbook_bytes([
        ["大类", "小类", "SKU"],
        ["A", "B", "2"],
        ["A", "C", "2"],
    ])
    with pytest.raises(ValueError, match="同时属于"):
        replace_category_import(
            db, invalid, filename="invalid.xlsx", sheet_name="分类", major_column="大类",
            minor_column="小类", sku_column="SKU",
            expected_hash=hashlib.sha256(invalid).hexdigest(), expected_version=1,
        )
    assert db.query(DetailSkuCategory).count() == 1
    assert db.get(DetailSkuCategory, "1") is not None


def test_sku_catalog_uses_latest_task_current_mapping_and_original_order(db):
    add_mapping(db, "接口参数.光接口参数.接口类型", "接口说明.光接口参数.光接口")
    add_mapping(db, "接口参数.光接口参数.废弃项", "接口说明.光接口参数.废弃项", action="delete")
    add_mapping(db, "接口参数.光接口参数.工作波长", "接口说明.光接口参数.工作波长")
    old_time = datetime.now() - timedelta(days=1)
    new_time = datetime.now()
    replace_sku_catalog_from_contexts(db, [context("1001", [
        parameter("接口参数", "光接口参数", "工作波长", "1310nm"),
    ])], task_id="old", completed_at=old_time)
    replace_sku_catalog_from_contexts(db, [context("1001", [
        parameter("接口参数", "光接口参数", "接口类型", "LC"),
        parameter("接口参数", "光接口参数", "废弃项", "不要展示"),
        parameter("接口参数", "光接口参数", "工作波长", "1550nm"),
    ])], task_id="new", completed_at=new_time)
    db.commit()

    detail = sku_detail(db, "1001")
    assert detail["classified"] is False
    assert [item["name"] for item in detail["items"]] == ["光接口", "工作波长"]
    assert [item["value"] for item in detail["items"]] == ["LC", "1550nm"]
    assert detail["source_task_id"] == "new"
    assert search_skus(db, "001")["items"][0]["sku"] == "1001"

    group = db.query(SimilarityGroup).filter(
        SimilarityGroup.target_path == "接口说明.光接口参数.光接口"
    ).one()
    group.target_path = "接口说明.光接口参数.光口类型"
    group.target_key = group.target_path.casefold()
    db.commit()
    refreshed = sku_detail(db, "1001")
    assert refreshed["items"][0]["name"] == "光口类型"


def test_same_task_recompletion_atomically_replaces_last_committed_catalog(db):
    completed = datetime.now()
    replace_sku_catalog_from_contexts(db, [context("1001", [
        parameter("技术参数", "基本信息", "型号", "旧值"),
    ])], task_id="same-task", completed_at=completed)
    db.commit()

    skipped = replace_sku_catalog_from_contexts(db, [context("1001", [
        parameter("技术参数", "基本信息", "型号", "不应写入"),
    ])], task_id="same-task", completed_at=completed + timedelta(seconds=1))
    assert skipped["updated_skus"] == 0

    replaced = replace_sku_catalog_from_contexts(db, [context("1001", [
        parameter("技术参数", "基本信息", "型号", "新值"),
        parameter("技术参数", "基本信息", "功耗", "5W"),
    ])], task_id="same-task", completed_at=completed + timedelta(seconds=2), replace_same_task=True)
    db.commit()

    rows = db.query(DetailSkuParameter).filter_by(sku="1001").order_by(DetailSkuParameter.position).all()
    assert replaced == {"updated_skus": 1, "skipped_skus": 0, "parameters": 2}
    assert [(row.parameter_value, row.source_task_id) for row in rows] == [
        ("新值", "same-task"), ("5W", "same-task"),
    ]


def test_category_paths_are_scoped_searchable_and_ordered(db):
    add_mapping(db, "接口说明.光接口参数.光接口", "接口说明.光接口参数.光接口")
    add_mapping(db, "接口说明.光接口参数.接口类型", "接口说明.光接口参数.接口类型")
    add_mapping(db, "技术参数.基本信息.型号", "技术参数.基本信息.型号")
    db.add_all([
        DetailSkuCategory(sku="1", major_category="设备", minor_category="光端机", source_row=2, import_version=1),
        DetailSkuCategory(sku="2", major_category="设备", minor_category="转换器", source_row=3, import_version=1),
    ])
    replace_sku_catalog_from_contexts(db, [context("1", [
        parameter("接口说明", "光接口参数", "光接口", "LC"),
        parameter("接口说明", "光接口参数", "接口类型", "单模"),
    ])], task_id="one", completed_at=datetime.now())
    replace_sku_catalog_from_contexts(db, [context("2", [
        parameter("技术参数", "基本信息", "型号", "X"),
    ])], task_id="two", completed_at=datetime.now())
    db.commit()
    rebuild_path_index(db)

    primaries = list_category_paths(db, major="设备", minor="光端机", level="primary", query="接口")
    assert primaries["items"] == ["接口说明"]
    secondaries = list_category_paths(
        db, major="设备", minor="光端机", level="secondary", primary="接口说明", query="接口"
    )
    assert secondaries["items"] == ["光接口参数"]
    names = list_category_paths(
        db, major="设备", minor="光端机", level="name",
        primary="接口说明", secondary="光接口参数", query="接口",
    )
    assert names["items"] == ["光接口", "接口类型"]


def test_path_index_incremental_rebuild_keeps_unaffected_category(db):
    add_mapping(db, "A.B.C", "A.B.C")
    db.add_all([
        DetailSkuCategory(sku="1", major_category="大类1", minor_category="小类1", source_row=2, import_version=1),
        DetailSkuCategory(sku="2", major_category="大类2", minor_category="小类2", source_row=3, import_version=1),
    ])
    replace_sku_catalog_from_contexts(
        db,
        [context("1", [parameter("A", "B", "C", "1")]), context("2", [parameter("A", "B", "C", "2")])],
        task_id="initial",
        completed_at=datetime.now(),
    )
    db.commit()
    first = rebuild_path_index(db)
    assert first["last_mode"] == "full"

    db.query(DetailSkuParameter).filter(DetailSkuParameter.sku == "1").delete()
    replace_sku_catalog_from_contexts(
        db,
        [context("1", [parameter("A", "B", "C", "new")])],
        task_id="updated",
        completed_at=datetime.now() + timedelta(seconds=1),
    )
    invalidate_path_index(db, categories={("大类1", "小类1")})
    db.commit()
    second = rebuild_path_index(db)

    assert second["last_mode"] == "incremental"
    assert list_category_paths(db, major="大类1", minor="小类1", level="name")["items"] == ["C"]
    assert list_category_paths(db, major="大类2", minor="小类2", level="name")["items"] == ["C"]


def test_primary_selection_returns_distinct_paths_across_secondary_titles(db):
    for path in ["接口.光口.类型", "接口.电口.类型", "规格.基本.型号"]:
        add_mapping(db, path, path)
    db.add(DetailSkuCategory(
        sku="1", major_category="设备", minor_category="光端机", source_row=2, import_version=1,
    ))
    replace_sku_catalog_from_contexts(db, [context("1", [
        parameter("接口", "光口", "类型", "LC"),
        parameter("接口", "电口", "类型", "RJ45"),
        parameter("规格", "基本", "型号", "X"),
    ])], task_id="primary-query", completed_at=datetime.now())
    db.commit()
    rebuild_path_index(db)

    result = list_category_paths(db, major="设备", minor="光端机", level="name", primary="接口")
    assert result["items"] == ["类型"]
    assert [item["standard_path"] for item in result["paths"]] == ["接口.光口.类型", "接口.电口.类型"]
    result = list_category_paths(
        db, major="设备", minor="光端机", level="name", primary="接口", secondary="电口",
    )
    assert [item["standard_path"] for item in result["paths"]] == ["接口.电口.类型"]


def test_path_search_matches_active_original_names_and_legacy_overrides(db):
    target = "接口.光口.类型"
    add_mapping(db, r"旧接口.原光口.LC\.接口", target)
    group = db.query(SimilarityGroup).filter_by(target_path=target).one()
    db.add_all([
        SimilarityGroupMember(group_id=group.id, source_path="旧接口.另一光口.接口类型", source_key="旧接口.另一光口.接口类型"),
        SimilarityGroupMember(group_id=group.id, source_path="旧接口.废弃.旧类型", source_key="旧接口.废弃.旧类型", status="deleted"),
        DetailSkuCategory(sku="1", major_category="设备", minor_category="光端机", source_row=2, import_version=1),
    ])
    replace_sku_catalog_from_contexts(db, [context("1", [
        parameter("旧接口", "原光口", "LC.接口", "LC"),
    ])], task_id="alias-query", completed_at=datetime.now())
    db.commit()
    rebuild_path_index(db)

    result = list_category_paths(db, major="设备", minor="光端机", level="name", primary="接口", query=" l c . 接口 ")
    assert result["items"] == ["类型"]
    assert result["paths"][0]["source_names"] == ["LC.接口", "接口类型"]
    assert sku_detail(db, "1")["items"][0]["source_names"] == ["LC.接口", "接口类型"]
    assert not list_category_paths(db, major="设备", minor="光端机", level="name", query="旧类型")["items"]
    assert not list_category_paths(db, major="设备", minor="其他", level="name", query="LC")["items"]

    row = db.query(DetailSkuParameter).filter_by(sku="1").one()
    row.source_path = "历史.光口.历史别名"
    row.standard_path_override = target
    db.commit()
    assert list_category_paths(db, major="设备", minor="光端机", level="name", query="历史别名")["items"] == ["类型"]


def add_task_chain(db, root: str, child: str, rerun: str):
    db.add_all([
        Task(id=root, name=f"根任务-{root}", status="completed"),
        Task(id=child, name=f"子任务-{child}", status="completed"),
        Task(id=rerun, name=f"重跑-{rerun}", status="completed"),
        TaskConfigSnapshot(task_id=root, task_type="sku_field_review", config_json="{}"),
        TaskConfigSnapshot(
            task_id=child,
            task_type="fill_parameters",
            config_json=json.dumps({"source_task_id": root}),
        ),
        TaskConfigSnapshot(
            task_id=rerun,
            task_type="fill_parameters",
            config_json=json.dumps({"rerun_by_skus": {"source_task_id": child}}),
        ),
    ])
    db.commit()


def test_task_chain_unique_category_is_inferred(db):
    add_task_chain(db, "root-one", "child-one", "rerun-one")
    db.add(DetailSkuCategory(
        sku="known", major_category="设备", minor_category="光端机",
        source_row=2, import_version=1,
    ))
    replace_sku_catalog_from_contexts(
        db, [context("known", [parameter("A", "B", "C", "1")])],
        task_id="root-one", completed_at=datetime.now(),
    )
    replace_sku_catalog_from_contexts(
        db, [context("missing", [parameter("A", "B", "C", "2")])],
        task_id="rerun-one", completed_at=datetime.now(),
    )
    refresh_detail_category_reviews(db)
    db.commit()

    decision = db.get(DetailSkuCategoryDecision, "missing")
    assert decision.origin == "inferred"
    assert decision.root_task_id == "root-one"
    assert (decision.major_category, decision.minor_category) == ("设备", "光端机")
    assert db.get(DetailSkuCategoryConflict, "missing") is None


def test_task_chain_multiple_categories_require_explicit_bulk_or_single_resolution(db):
    add_task_chain(db, "root-two", "child-two", "rerun-two")
    db.add_all([
        DetailSkuCategory(
            sku="known-a", major_category="设备", minor_category="光端机",
            source_row=2, import_version=1,
        ),
        DetailSkuCategory(
            sku="known-b", major_category="设备", minor_category="转换器",
            source_row=3, import_version=1,
        ),
    ])
    replace_sku_catalog_from_contexts(
        db, [
            context("known-a", [parameter("A", "B", "C", "1")]),
            context("known-b", [parameter("A", "B", "C", "2")]),
        ], task_id="child-two", completed_at=datetime.now(),
    )
    replace_sku_catalog_from_contexts(
        db, [
            context("missing-a", [parameter("A", "B", "C", "3")]),
            context("missing-b", [parameter("A", "B", "C", "4")]),
        ], task_id="rerun-two", completed_at=datetime.now(),
    )
    refresh_detail_category_reviews(db)
    db.commit()

    reviews = list_category_reviews(db)
    assert reviews["pending_tasks"] == 1
    assert reviews["items"][0]["root_task_id"] == "root-two"
    assert reviews["items"][0]["skus"] == ["missing-a", "missing-b"]
    assert {(item["major"], item["minor"]) for item in reviews["items"][0]["candidates"]} == {
        ("设备", "光端机"), ("设备", "转换器"),
    }

    result = resolve_category_reviews(
        db, skus=["missing-a"], major="设备", minor="光端机",
    )
    assert result["updated"] == 1
    assert db.get(DetailSkuCategoryDecision, "missing-a").origin == "manual"
    assert db.get(DetailSkuCategoryConflict, "missing-a") is None
    assert db.get(DetailSkuCategoryConflict, "missing-b") is not None


def test_pending_no_evidence_skus_are_not_auto_bulk_resolved_after_single_choice(db):
    add_task_chain(db, "root-empty", "child-empty", "rerun-empty")
    replace_sku_catalog_from_contexts(
        db, [
            context("empty-a", [parameter("A", "B", "C", "1")]),
            context("empty-b", [parameter("A", "B", "C", "2")]),
        ], task_id="rerun-empty", completed_at=datetime.now(),
    )
    refresh_detail_category_reviews(db)
    db.commit()
    assert db.get(DetailSkuCategoryConflict, "empty-a") is not None
    assert db.get(DetailSkuCategoryConflict, "empty-b") is not None

    resolve_category_reviews(
        db, skus=["empty-a"], major="手工大类", minor="手工小类",
    )
    assert db.get(DetailSkuCategoryDecision, "empty-a").origin == "manual"
    assert db.get(DetailSkuCategoryDecision, "empty-b") is None
    assert db.get(DetailSkuCategoryConflict, "empty-b").conflict_type == "manual_required"


def test_category_import_preserves_manual_by_default_and_can_override(db):
    db.add(DetailSkuCategoryDecision(
        sku="1001", major_category="人工大类", minor_category="人工小类",
        origin="manual",
    ))
    db.commit()
    content = workbook_bytes([["大类", "小类", "SKU"], ["Excel大类", "Excel小类", "1001"]])
    preview = preview_category_import(
        db, content, sheet_name="分类", major_column="大类", minor_column="小类", sku_column="SKU",
    )
    replace_category_import(
        db, content, filename="one.xlsx", sheet_name="分类",
        major_column="大类", minor_column="小类", sku_column="SKU",
        expected_hash=preview["file_hash"], expected_version=0,
    )
    assert db.get(DetailSkuCategoryDecision, "1001").major_category == "人工大类"

    replace_category_import(
        db, content, filename="two.xlsx", sheet_name="分类",
        major_column="大类", minor_column="小类", sku_column="SKU",
        expected_hash=preview["file_hash"], expected_version=1,
        overwrite_manual=True,
    )
    assert db.get(DetailSkuCategoryDecision, "1001") is None
    assert db.get(DetailSkuCategory, "1001").major_category == "Excel大类"


def test_history_backfill_is_idempotent_and_requires_completed_order(db, tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "TASKS_DIR", tmp_path)
    add_mapping(db, "接口说明.光接口参数.光接口", "接口说明.光接口参数.光接口")
    completed = datetime.now()
    db.add(Task(id="task-1", name="历史", status="completed", completed_at=completed))
    db.commit()
    (tmp_path / "task-1_sku_contexts.json").write_text(json.dumps({
        "extracted_contexts": [context("1001", [parameter("接口说明", "光接口参数", "光接口", "LC")])]
    }, ensure_ascii=False), encoding="utf-8")
    (tmp_path / "task-1_field_order_review.json").write_text(json.dumps({"status": "completed"}), encoding="utf-8")

    first = backfill_detail_sku_catalog(db)
    second = backfill_detail_sku_catalog(db)
    assert first["updated_skus"] == 1
    assert second["updated_skus"] == 0
    assert second["skipped_skus"] == 1
    assert db.query(DetailSkuParameter).count() == 1


def test_fill_history_backfill_preserves_original_paths_and_existing_skus(db, tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "TASKS_DIR", tmp_path)
    completed = datetime.now()
    db.add(DetailSkuParameter(sku="100012681049", position=1, source_path="技术参数.原始.名称",
                             parameter_value="已有", source_task_id="reviewed", source_completed_at=completed))
    for task_id, status, value, time in (("new-fill", "completed", "2.5kg/台", completed),
                                         ("old-fill", "completed", "旧值", completed - timedelta(days=1)),
                                         ("failed-fill", "failed", "草稿", completed)):
        db.add(Task(id=task_id, name=task_id, status=status, completed_at=time))
        db.add(TaskConfigSnapshot(task_id=task_id, task_type="fill_parameters", config_json="{}"))
        directory = tmp_path / f"{task_id}_extraction_markdown"
        directory.mkdir()
        entries = []
        for sku, filename in (("100005547795", "original.md"), ("100012681049（8进16出）", "alias.md")):
            (directory / filename).write_text(f"技术参数.包装规格.裸机重量:{value}", encoding="utf-8")
            entries.append({"sku": sku, "category": "PDH光端机 完成", "status": "completed", "markdown_file": filename})
        (directory / "broken.md").write_text("无法解析", encoding="utf-8")
        entries.append({"sku": "broken", "status": "completed", "markdown_file": "broken.md"})
        (directory / "manifest.json").write_text(json.dumps({"images": entries}), encoding="utf-8")
    db.commit()

    first = backfill_detail_sku_catalog(db)
    second = backfill_detail_sku_catalog(db)
    assert first["updated_skus"] == 1
    assert first["invalid"] == 2
    assert second["updated_skus"] == 0
    assert db.query(DetailSkuParameter).count() == 2
    row = db.query(DetailSkuParameter).filter_by(sku="100005547795").one()
    assert (row.source_path, row.parameter_value, row.source_table_name) == ("技术参数.包装规格.裸机重量", "2.5kg/台", "PDH光端机")
    assert row.source_task_id == "new-fill"
    assert db.query(DetailSkuParameter).filter_by(sku="100012681049").one().parameter_value == "已有"


def test_history_backfill_recovers_a_previously_completed_reopened_review(db, tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "TASKS_DIR", tmp_path)
    task_id = "reopened-task"
    db.add(Task(id=task_id, name="历史审核", status="awaiting_review", completed_at=None))
    db.commit()
    contexts_path = tmp_path / f"{task_id}_sku_contexts.json"
    contexts_path.write_text(json.dumps({
        "extracted_contexts": [context("1001", [parameter("技术参数", "基本信息", "型号", "DVI")])]
    }, ensure_ascii=False), encoding="utf-8")
    order_path = tmp_path / f"{task_id}_field_order_review.json"
    order_path.write_text(json.dumps({"status": "pending", "final_paths": ["技术参数.基本信息.型号"]}), encoding="utf-8")
    result_path = tmp_path / f"{task_id}_result.json"
    result_path.write_text(json.dumps({
        "sku_review_artifact": "历史_SKU字段审核.xlsx",
        "order_review_artifact": str(order_path),
        "summary": {"sku_count": 1, "field_count": 1},
    }, ensure_ascii=False), encoding="utf-8")

    report = backfill_detail_sku_catalog(db)
    repeated = backfill_detail_sku_catalog(db)

    assert report["recovered_reopened_tasks"] == 1
    assert report["updated_skus"] == 1
    assert repeated["updated_skus"] == 0
    assert db.query(DetailSkuParameter).filter_by(sku="1001").one().parameter_value == "DVI"


def test_history_backfill_does_not_publish_contexts_newer_than_last_completed_result(db, tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "TASKS_DIR", tmp_path)
    task_id = "draft-task"
    db.add(Task(id=task_id, name="重新提取中", status="awaiting_review", completed_at=None))
    db.commit()
    result_path = tmp_path / f"{task_id}_result.json"
    result_path.write_text(json.dumps({
        "sku_review_artifact": "旧审核.xlsx",
        "order_review_artifact": "旧排序.json",
        "summary": {"sku_count": 1, "field_count": 1},
    }), encoding="utf-8")
    order_path = tmp_path / f"{task_id}_field_order_review.json"
    order_path.write_text(json.dumps({"status": "pending"}), encoding="utf-8")
    contexts_path = tmp_path / f"{task_id}_sku_contexts.json"
    contexts_path.write_text(json.dumps({
        "extracted_contexts": [context("1001", [parameter("技术参数", "基本信息", "型号", "草稿")])]
    }, ensure_ascii=False), encoding="utf-8")
    newer = result_path.stat().st_mtime_ns + 1_000_000_000
    os.utime(contexts_path, ns=(newer, newer))

    report = backfill_detail_sku_catalog(db)

    assert report["tasks"] == 0
    assert db.query(DetailSkuParameter).count() == 0


def test_legacy_catalog_migration_keeps_conflicts_pending_per_category(db, tmp_path, monkeypatch):
    import features.detail_catalog.legacy_detail_catalog_migration_service as migration

    monkeypatch.setattr(settings, "TASKS_DIR", tmp_path)
    monkeypatch.setattr(migration, "V5_CATEGORIES", (("legacy-task", "综合光端机", "E1协议转换器"),))
    monkeypatch.setattr(migration, "schedule_path_index_rebuild", lambda: False)
    add_mapping(db, "接口.端口.安全字段", "标准.端口.安全字段")
    add_mapping(db, "接口.端口.冲突字段", "标准.端口.当前字段")
    add_mapping(db, "技术参数.基本信息.名称", "技术参数.基本信息.名称")
    db.add(Task(id="legacy-task", name="历史 E1", status="completed", completed_at=datetime.now()))
    db.commit()
    (tmp_path / "legacy-task_mapping_review_v5.json").write_text(json.dumps({
        "status": "completed",
        "contexts": [context("e1-sku", [
            parameter("接口", "端口", "安全字段", "值1"),
            parameter("接口", "端口", "冲突字段", "值2"),
        ], table="E1协议转换器")],
        "decisions": [
            {"source_path": "接口.端口.安全字段", "target_path": "标准.端口.安全字段", "action": "map"},
            {"source_path": "接口.端口.冲突字段", "target_path": "标准.端口.历史字段", "action": "map"},
        ],
    }, ensure_ascii=False), encoding="utf-8")
    pdh_result = tmp_path / "pdh_result.json"
    pdh_result.write_text(json.dumps({"parameters": [
        parameter("技术参数", "基本信息", "名称", "PDH"),
    ]}, ensure_ascii=False), encoding="utf-8")

    report = migrate_requested_legacy_catalogs(db, pdh_result_path=pdh_result)
    assert report["inserted_parameters"] == 2
    assert report["pending_conflict_fields"] == 1
    pending = list_legacy_migration_conflicts(db)
    assert pending["pending_categories"] == 1
    conflict_id = pending["items"][0]["items"][0]["id"]
    assert db.query(DetailCatalogMigrationConflict).count() == 1

    resolved = resolve_legacy_migration_conflict(db, conflict_id=conflict_id, decision="legacy")
    assert resolved["inserted_parameters"] == 1
    migrated = db.query(DetailSkuParameter).filter(
        DetailSkuParameter.sku == "e1-sku",
        DetailSkuParameter.position == 2,
    ).one()
    assert migrated.standard_path_override == "标准.端口.历史字段"
