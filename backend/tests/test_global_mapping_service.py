from pathlib import Path

import openpyxl
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from database import Base
from models.task import Parameter
from schemas.task import GlobalFieldMapping, GlobalFieldMappingHistory
from features.value_fill.fill_parameter_executor import FillParameterExecutor
from features.field_review.global_mapping_service import (
    active_global_targets,
    export_global_mappings,
    global_mapping_summary,
    merge_task_audit,
    preview_global_replacement,
    replace_global_mappings,
)
from features.review_data.mapping_excel import build_mapping_workbook, parse_mapping_workbook


@pytest.fixture()
def db():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine)()
    try:
        yield session
    finally:
        session.close()
        Base.metadata.drop_all(engine)


def _row(source: str, target: str, *, status: str = "enabled") -> dict:
    return {
        "category": "交换机",
        "source_path": source,
        "target_path": target,
        "source_type": "审核合并",
        "status": status,
        "confidence": 1,
        "reason": "人工确认",
        "first_sku": "SKU-1",
        "hit_count": 0,
        "source_task_id": "task-1",
        "source_file": "审计.xlsx",
        "note": "",
    }


def _workbook_bytes(
    tmp_path: Path,
    rows: list[dict],
    name: str = "mapping.xlsx",
    allowed_targets: list[str] | None = None,
) -> bytes:
    path = tmp_path / name
    build_mapping_workbook(
        rows,
        path,
        file_type="global_mapping",
        allowed_targets=allowed_targets or [row["target_path"] for row in rows],
    )
    return path.read_bytes()


def test_shared_excel_turns_multiple_enabled_targets_into_conflicts(tmp_path: Path):
    source = "产品信息.基本参数.型号"
    content = _workbook_bytes(tmp_path, [
        _row(source, "技术参数.基本信息.型号"),
        _row(source, "产品参数.规格.产品型号"),
    ])

    parsed = parse_mapping_workbook(content)

    assert {row["status"] for row in parsed.rows} == {"conflict"}
    assert len(parsed.rows) == 2


def test_shared_excel_derives_mapping_levels_and_accepts_legacy_files(tmp_path: Path):
    content = _workbook_bytes(tmp_path, [
        _row("产品信息", "技术参数"),
        _row("产品参数.接口", "飞书字段.接口"),
        _row("产品信息.基本参数.型号", "技术参数.基本信息.型号"),
    ])

    parsed = parse_mapping_workbook(content)
    workbook = openpyxl.load_workbook(Path(tmp_path / "mapping.xlsx"), data_only=True)
    try:
        sheet = workbook["映射规则"]
        assert sheet["C2"].value == "一级"
        assert sheet["C3"].value == "一级.二级"
        assert sheet["C4"].value == "完整路径"
        assert sheet["F2"].value == "启用"
    finally:
        workbook.close()
    assert {row["mapping_level"] for row in parsed.rows} == {"一级", "一级.二级", "完整路径"}

    workbook = openpyxl.load_workbook(Path(tmp_path / "mapping.xlsx"))
    workbook["映射规则"]["C2"] = "完整路径"
    workbook.save(Path(tmp_path / "mapping.xlsx"))
    workbook.close()
    assert parse_mapping_workbook(Path(tmp_path / "mapping.xlsx")).rows[0]["mapping_level"] == "一级"

    legacy = tmp_path / "legacy-without-level.xlsx"
    legacy.write_bytes(content)
    workbook = openpyxl.load_workbook(legacy)
    workbook["映射规则"].delete_cols(3)
    workbook.save(legacy)
    workbook.close()
    assert len(parse_mapping_workbook(legacy).rows) == 3


def test_shared_excel_rejects_different_source_and_target_levels(tmp_path: Path):
    source = tmp_path / "invalid.xlsx"
    build_mapping_workbook(
        [_row("产品信息", "技术参数")], source, file_type="global_mapping"
    )
    workbook = openpyxl.load_workbook(source)
    workbook["映射规则"]["D2"] = "技术参数.基本信息"
    workbook.save(source)
    workbook.close()

    with pytest.raises(ValueError, match="层级必须一致"):
        parse_mapping_workbook(source)


def test_replace_preview_is_read_only_and_replace_deletes_missing_with_history(db, tmp_path: Path):
    first = _workbook_bytes(tmp_path, [
        _row("产品信息.基本参数.型号", "技术参数.基本信息.型号"),
        _row("产品信息.基本参数.名称", "技术参数.基本信息.产品名称"),
    ], "first.xlsx")
    preview = preview_global_replacement(db, first)
    assert preview["created"] == 2
    assert db.query(GlobalFieldMapping).count() == 0
    result = replace_global_mappings(
        db, first, expected_hash=preview["file_hash"],
        expected_version=preview["version"], source_file="first.xlsx",
    )
    assert result["version"] == 1

    second = _workbook_bytes(tmp_path, [
        _row("产品信息.基本参数.型号", "飞书参数.产品信息.型号"),
    ], "second.xlsx")
    preview = preview_global_replacement(db, second)
    assert preview["created"] == 1
    assert preview["deleted"] == 2
    replace_global_mappings(
        db, second, expected_hash=preview["file_hash"],
        expected_version=preview["version"], source_file="second.xlsx",
    )

    assert db.query(GlobalFieldMapping).count() == 1
    assert active_global_targets(db) == {
        "产品信息.基本参数.型号".casefold(): "飞书参数.产品信息.型号"
    }
    assert db.query(GlobalFieldMappingHistory).filter(
        GlobalFieldMappingHistory.action == "deleted_by_replace"
    ).count() == 2


def test_replacing_same_file_with_blank_source_file_is_idempotent(db, tmp_path: Path):
    row = _row("产品信息.基本参数.型号", "技术参数.基本信息.型号")
    row["source_file"] = ""
    content = _workbook_bytes(tmp_path, [row], "blank-source.xlsx")
    preview = preview_global_replacement(db, content)
    replace_global_mappings(
        db, content, expected_hash=preview["file_hash"],
        expected_version=preview["version"], source_file="blank-source.xlsx",
    )

    second_preview = preview_global_replacement(db, content)

    assert second_preview["created"] == 0
    assert second_preview["updated"] == 0
    assert second_preview["deleted"] == 0


def test_task_audit_merge_keeps_unmentioned_global_rules(db, tmp_path: Path):
    initial = _workbook_bytes(tmp_path, [
        _row("产品信息.基本参数.型号", "技术参数.基本信息.型号"),
        _row("产品信息.基本参数.名称", "技术参数.基本信息.产品名称"),
    ], "initial.xlsx")
    preview = preview_global_replacement(db, initial)
    replace_global_mappings(
        db, initial, expected_hash=preview["file_hash"],
        expected_version=preview["version"], source_file="initial.xlsx",
    )
    audit = _workbook_bytes(tmp_path, [
        _row("产品信息.基本参数.型号", "飞书参数.产品信息.型号"),
    ], "audit.xlsx")

    result = merge_task_audit(
        db, audit, task_id="task-1", task_name="任务一", source_file="audit.xlsx",
        fallback_allowed_targets={"飞书参数.产品信息.型号".casefold()},
    )

    assert result["created"] == 1
    assert db.query(GlobalFieldMapping).count() == 3
    targets = active_global_targets(db)
    assert targets["产品信息.基本参数.型号".casefold()] == "飞书参数.产品信息.型号"
    assert targets["产品信息.基本参数.名称".casefold()] == "技术参数.基本信息.产品名称"


def test_task_audit_merge_allows_target_prefix_of_current_task_fields(db, tmp_path: Path):
    audit = _workbook_bytes(
        tmp_path,
        [_row("产品信息.基本参数", "飞书参数.产品信息")],
        "partial-audit.xlsx",
        allowed_targets=["飞书参数.产品信息.型号"],
    )

    result = merge_task_audit(
        db, audit, task_id="task-1", task_name="任务一", source_file="partial-audit.xlsx",
        fallback_allowed_targets={"飞书参数.产品信息.型号".casefold()},
    )

    assert result["created"] == 1
    assert active_global_targets(db)["产品信息.基本参数".casefold()] == "飞书参数.产品信息"


def test_task_audit_merge_rejects_target_prefix_outside_current_task_fields(db, tmp_path: Path):
    audit = _workbook_bytes(
        tmp_path,
        [_row("产品信息.基本参数", "无关字段.产品信息")],
        "invalid-partial-audit.xlsx",
        allowed_targets=["飞书参数.产品信息.型号"],
    )

    with pytest.raises(ValueError, match="映射目标不属于当前任务允许字段"):
        merge_task_audit(
            db, audit, task_id="task-1", task_name="任务一", source_file="invalid-partial-audit.xlsx",
            fallback_allowed_targets={"飞书参数.产品信息.型号".casefold()},
        )


def test_global_export_uses_shared_sheet_and_history(db, tmp_path: Path):
    content = _workbook_bytes(tmp_path, [
        _row("产品信息.基本参数.型号", "技术参数.基本信息.型号"),
    ])
    preview = preview_global_replacement(db, content)
    replace_global_mappings(
        db, content, expected_hash=preview["file_hash"],
        expected_version=preview["version"], source_file="mapping.xlsx",
    )

    output = export_global_mappings(db, tmp_path / "global.xlsx")
    workbook = openpyxl.load_workbook(output, data_only=True)
    assert "映射规则" in workbook.sheetnames
    assert "变更历史" in workbook.sheetnames
    assert workbook["映射规则"]["C2"].value == "完整路径"
    assert workbook["映射规则"]["F2"].value == "启用"
    assert global_mapping_summary(db)["enabled"] == 1
    workbook.close()
