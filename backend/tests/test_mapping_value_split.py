import json
import zipfile

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from database import Base
from models.task import Parameter
from features.field_review.value_split_service import parse_named_values, parse_split_values, split_parameters
from features.field_review import reviewed_markdown
from features.field_review.mapping_review_v5_service import prepare_mapping_review, save_mapping_review_draft


SOURCE = "技术参数.技术参数.VFL"
RULES = {SOURCE: {"primary": "技术参数", "secondary": "激光参数"}}
VALUE = "工作波长:650nm±20nm,输出功率:2mW(典型),工作模式:CW、1Hz、2Hz"
TABLE_SOURCE = "技术参数.产品尺寸--发射天线技术要求.发射天线(L)"
TABLE_RULE = {"primary": "技术参数", "secondary": "发射天线PA要求", "type": "table",
              "skip_rows": 1, "skip_columns": 0, "name_column": 0, "value_column": 1,
              "names": {"极化方式": "极化"}}
TABLE_VALUE = json.dumps({"type": "table", "rows": [["测试项目", "发射天线(L)"],
    ["工作频率", "1618±10MHz"], ["极化方式", "左旋圆极化"]]}, ensure_ascii=False)


def test_split_replaces_one_parameter_with_three_named_values():
    original = Parameter(一级="技术参数", 二级="技术参数", 参数名称="VFL", 参数值=VALUE)
    parts = split_parameters([original], RULES)
    assert [(item.一级, item.二级, item.参数名称, item.参数值) for item in parts] == [
        ("技术参数", "激光参数", "工作波长", "650nm±20nm"),
        ("技术参数", "激光参数", "输出功率", "2mW(典型)"),
        ("技术参数", "激光参数", "工作模式", "CW、1Hz、2Hz"),
    ]


def test_split_rejects_unparseable_occurrence_instead_of_dropping_it():
    assert parse_named_values(VALUE)[-1] == ("工作模式", "CW、1Hz、2Hz")
    original = Parameter(一级="技术参数", 二级="技术参数", 参数名称="VFL", 参数值="CW、1Hz")
    with pytest.raises(ValueError, match="无法拆分"):
        split_parameters([original], RULES)


def test_table_split_skips_header_and_allows_renaming():
    original = Parameter(一级="技术参数", 二级="产品尺寸--发射天线技术要求", 参数名称="发射天线(L)", 参数值=TABLE_VALUE)
    parts = split_parameters([original], {TABLE_SOURCE: TABLE_RULE})
    assert [(item.一级, item.二级, item.参数名称, item.参数值) for item in parts] == [
        ("技术参数", "发射天线PA要求", "工作频率", "1618±10MHz"),
        ("技术参数", "发射天线PA要求", "极化", "左旋圆极化"),
    ]


def test_table_split_selects_two_columns_after_skipping_one():
    value = json.dumps({"type": "table", "rows": [["序号", "项目", "值", "备注"], ["1", "工作频率", "1618MHz", "舍弃"]]}, ensure_ascii=False)
    rule = {**TABLE_RULE, "skip_columns": 1, "name_column": 1, "value_column": 2}
    assert parse_split_values(value, rule) == [("工作频率", "1618MHz")]
    for invalid in ({**rule, "value_column": 1}, {**rule, "skip_rows": 2}, {**rule, "name_column": 0}):
        with pytest.raises(ValueError):
            parse_split_values(value, invalid)


def test_table_split_rejects_empty_and_duplicate_fields():
    for rows in ([['项目', '值'], ['工作频率', '']], [['项目', '值'], ['工作频率', '1'], ['工作频率', '2']]):
        with pytest.raises(ValueError):
            parse_split_values(json.dumps({"type": "table", "rows": rows}), TABLE_RULE)


def test_downloadable_zip_rewrites_markdown_and_manifest(tmp_path, monkeypatch):
    source = tmp_path / "extraction_markdown.zip"
    with zipfile.ZipFile(source, "w") as archive:
        archive.writestr("0001_source.md", f"{SOURCE}:{VALUE}\n")
        archive.writestr("manifest.json", json.dumps({"images": [{"markdown_file": "0001_source.md", "parameter_count": 1}]}))
    monkeypatch.setattr(reviewed_markdown.settings, "TASKS_DIR", tmp_path)
    monkeypatch.setattr(reviewed_markdown, "load_mapping_review", lambda _task_id: {"draft": {"value_splits": RULES}})
    output = reviewed_markdown.reviewed_markdown_artifact("task", source)
    with zipfile.ZipFile(output) as archive:
        lines = archive.read("0001_source.md").decode().splitlines()
        manifest = json.loads(archive.read("manifest.json"))
    assert lines == [
        "技术参数.激光参数.工作波长:650nm±20nm",
        "技术参数.激光参数.输出功率:2mW(典型)",
        "技术参数.激光参数.工作模式:CW、1Hz、2Hz",
    ]
    assert manifest["images"][0]["parameter_count"] == 3
    with zipfile.ZipFile(source) as archive:
        assert archive.read("0001_source.md").decode() == f"{SOURCE}:{VALUE}\n"


def test_downloadable_markdown_expands_table(tmp_path, monkeypatch):
    source = tmp_path / "source.md"
    source.write_text(f"{TABLE_SOURCE}:{TABLE_VALUE}\n", encoding="utf-8")
    monkeypatch.setattr(reviewed_markdown.settings, "TASKS_DIR", tmp_path)
    monkeypatch.setattr(reviewed_markdown, "load_mapping_review", lambda _task_id: {"draft": {"value_splits": {TABLE_SOURCE: TABLE_RULE}}})
    output = reviewed_markdown.reviewed_markdown_artifact("task", source)
    assert output.read_text(encoding="utf-8").splitlines() == [
        "技术参数.发射天线PA要求.工作频率:1618±10MHz",
        "技术参数.发射天线PA要求.极化:左旋圆极化",
    ]
    assert source.read_text(encoding="utf-8") == f"{TABLE_SOURCE}:{TABLE_VALUE}\n"


def test_review_recalculates_every_sku_after_split(tmp_path, monkeypatch):
    from config import settings

    monkeypatch.setattr(settings, "TASKS_DIR", tmp_path)
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    db = sessionmaker(bind=engine)()
    try:
        contexts = [
            {"sku": sku, "parameters": [Parameter(一级="技术参数", 二级="技术参数", 参数名称="VFL", 参数值=value)]}
            for sku, value in [("SKU-1", VALUE), ("SKU-2", "工作波长:660nm,输出功率:3mW,工作模式:CW")]
        ]
        review, _ = prepare_mapping_review(db, task_id="split-task", phase="extract_premerge", contexts=contexts)
        assert [item["source_path"] for item in review["new_paths"]] == [SOURCE]
        saved = save_mapping_review_draft("split-task", {**review["draft"], "value_splits": RULES}, db=db)
        assert {item["source_path"] for item in saved["new_paths"]} == {
            "技术参数.激光参数.工作波长", "技术参数.激光参数.输出功率", "技术参数.激光参数.工作模式",
        }
        assert all(len(item["occurrences"]) == 2 for item in saved["new_paths"])
        assert saved["draft"]["value_splits"] == RULES
        restored = save_mapping_review_draft("split-task", {**saved["draft"], "value_splits": {}}, db=db)
        assert [item["source_path"] for item in restored["new_paths"]] == [SOURCE]
    finally:
        db.close()
        Base.metadata.drop_all(engine)


def test_review_recalculates_each_sku_after_table_split(tmp_path, monkeypatch):
    from config import settings

    monkeypatch.setattr(settings, "TASKS_DIR", tmp_path)
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    db = sessionmaker(bind=engine)()
    try:
        contexts = [
            {"sku": sku, "parameters": [Parameter(一级="技术参数", 二级="产品尺寸--发射天线技术要求", 参数名称="发射天线(L)", 参数值=value)]}
            for sku, value in [("SKU-1", TABLE_VALUE), ("SKU-2", TABLE_VALUE.replace("1618±10MHz", "1620MHz"))]
        ]
        review, _ = prepare_mapping_review(db, task_id="table-task", phase="extract_premerge", contexts=contexts)
        assert [item["source_path"] for item in review["new_paths"]] == [TABLE_SOURCE]
        saved = save_mapping_review_draft("table-task", {**review["draft"], "value_splits": {TABLE_SOURCE: TABLE_RULE}}, db=db)
        assert {item["source_path"] for item in saved["new_paths"]} == {
            "技术参数.发射天线PA要求.工作频率", "技术参数.发射天线PA要求.极化",
        }
        assert all(len(item["occurrences"]) == 2 for item in saved["new_paths"])
    finally:
        db.close()
        Base.metadata.drop_all(engine)
