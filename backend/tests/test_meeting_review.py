from copy import deepcopy
from io import BytesIO
import json
from pathlib import Path
from zipfile import ZipFile

import openpyxl
from PIL import Image
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from config import settings
from database import Base
from models.task import Parameter
from schemas.task import (Task, TaskConfigSnapshot, CategoryMappingRule, CategoryParameterTransformRule,
                          TaskMeetingReview, ProductDetailCategoryOrder)
from features.field_review import meeting_review_service as service, meeting_ai
from features.field_review.mapping_review_v5_service import prepare_mapping_review, load_mapping_review, mapping_review_v5_path
from features.field_review.similarity_group_service import current_mapping_version, ensure_v5_migrated, resolve_parameters, restore_version
from features.review_data.field_task_artifacts import field_task_directory
from features.review_data.meeting_workbook import write_meeting_workbook, read_meeting_workbook, HEADERS


def parameter(name, value):
    return Parameter(一级="技术参数", 二级="基本信息", 参数名称=name, 参数值=value).model_dump()


@pytest.fixture
def env(tmp_path, monkeypatch):
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autoflush=False)
    monkeypatch.setattr("database.SessionLocal", factory)
    monkeypatch.setattr(settings, "TASKS_DIR", tmp_path / "tasks")
    settings.TASKS_DIR.mkdir()
    monkeypatch.setattr("features.detail_catalog.detail_path_index_service.schedule_path_index_rebuild", lambda: None)
    db = factory()
    task = Task(id="meeting-task", name="会议测试", status="awaiting_review")
    db.add(task)
    db.add(TaskConfigSnapshot(task_id=task.id, task_type="sku_field_review", config_json="{}"))
    db.commit()
    ensure_v5_migrated(db)
    root = field_task_directory(task)
    image = root / "image" / "sample.png"
    image.parent.mkdir(parents=True)
    Image.new("RGB", (80, 160), "blue").save(image)
    contexts = []
    for sku, length, width, v1, v2 in [("A", "100", "50", "220V", "230V"), ("B", "200", "80", "", "210V")]:
        contexts.append({"sku": sku, "record_id": f"record-{sku}", "table_id": "table", "table_name": "仪表", "major_category": "工具",
            "minor_category": "仪表", "original_path": f"D:/主图详情/{sku}", "source_file": str(image),
            "image_result": {"long_image_path": str(image)}, "parameters": [parameter("品牌", f"品牌{sku}"),
                parameter("尺寸", f"长:{length}，宽:{width}"), parameter("额定电压", v1), parameter("输入电压", v2),
                parameter("长度", f"{length}mm"), parameter("宽度", f"{width}mm" if sku == "A" else ""), parameter("说明", "不要导入")]})
    prepare_mapping_review(db, task_id=task.id, phase="extract_premerge", contexts=deepcopy(contexts))

    def fake_ai(context, **kwargs):
        if "fields" in context:
            return {"items": [item["id"] for item in sorted(context["fields"], key=lambda item: (not item["path"].endswith("品牌"), item["id"]))]}
        items = []
        for request in context["split_requests"]:
            length, width = ("100", "50") if request["sku"] == "A" else ("200", "80")
            for target in request["targets"]:
                is_length = target["path"].endswith("拆分长度")
                value = length if is_length else width
                items.append({"id": request["id"], "target_id": target["id"], "value": value,
                              "evidence": f"{'长' if is_length else '宽'}:{value}", "status": "extracted"})
        return {"items": items}
    monkeypatch.setattr("features.field_review.codex_app_server_client.generate_recommendations", fake_ai)
    yield db, task, contexts, image, factory
    db.close()
    engine.dispose()


def export(env):
    db, task, *_ = env
    state = service.start_operation(db, task.id, "export", service.get_state(db, task.id)["revision"])
    service.run_operation(task.id, state["operation"]["id"])
    db.expire_all()
    state = service.get_state(db, task.id)
    assert state["operation"]["status"] == "completed", state["operation"]
    return state


def edited_workbook(state, edit=None):
    workbook = openpyxl.load_workbook(state["export"]["artifact"])
    sheet = workbook.worksheets[0]
    # 来源示例任意改写，真正生成值必须继续使用服务器原始上下文。
    for row in list(sheet.iter_rows(min_row=2)):
        name = row[1].value.split(".")[-1]
        row[3].value = "伪造样例，不得写入SKU"
        row[4].value = "映射"
        if name == "尺寸":
            row[2].value = "技术参数.基本信息.拆分长度"
            row[4].value = "拆分映射"
            sheet.append([row[0].value, row[1].value, "技术参数.基本信息.拆分宽度", row[3].value, "拆分映射", None, row[6].value, None])
        elif name in {"额定电压", "输入电压"}:
            row[2].value, row[4].value = "技术参数.基本信息.电压", "合并映射"
        elif name in {"长度", "宽度"}:
            row[2].value, row[4].value = "技术参数.基本信息.外观尺寸", "合并映射"
        elif name == "说明":
            row[2].value, row[4].value = None, "忽略"
    if edit:
        edit(workbook)
    stream = BytesIO(); workbook.save(stream); workbook.close()
    return stream.getvalue()


def applied(env):
    db, task, *_ = env
    state = export(env)
    state = service.preview_import(db, task.id, edited_workbook(state))
    state = service.apply_preview(db, task.id, state["preview"]["id"], state["revision"])
    by_name = {field["source"].split(".")[-1]: field["id"] for field in state["export"]["fields"]}
    config = {}
    for group in state["applied"]["merges"]:
        order = [by_name[name] for name in (["额定电压", "输入电压"] if group["target"].endswith("电压") else ["长度", "宽度"])]
        config[group["key"]] = {"mode": "priority" if group["target"].endswith("电压") else "concat", "order": order,
                                "labels": {str(by_name[name]): name for name in by_name}}
    return service.save_settings(db, task.id, state["revision"], config)


def prepared(env):
    db, task, *_ = env
    state = applied(env)
    state = service.start_operation(db, task.id, "prepare", state["revision"])
    service.run_operation(task.id, state["operation"]["id"])
    db.expire_all()
    state = service.get_state(db, task.id)
    assert state["status"] == "prepared", state.get("operation")
    return state


@pytest.mark.parametrize("value", [[1, 1], [1], [1, 3], [1, 2.0], [1, "2"], [True, 2], {"items": [1, 2]}])
def test_order_rejects_invalid_permutations(value):
    with pytest.raises(ValueError):
        meeting_ai.validate_order(value, [1, 2])


def test_order_rejects_non_contiguous_hierarchy():
    with pytest.raises(ValueError, match="连续"):
        meeting_ai.validate_order([1, 3, 2], [1, 2, 3], {1: "一.甲.A", 2: "一.甲.B", 3: "二.乙.C"})


def test_export_ai_only_orders_source_ids(monkeypatch):
    def fake_ai(context, **kwargs):
        assert context["fields"] == [{"id": 1, "path": "技术参数.基本信息.品牌", "value": "样例"}]
        assert kwargs["output_schema"] == meeting_ai.ORDER_SCHEMA
        assert set(kwargs["output_schema"]["properties"]) == {"items"}
        return {"items": [1]}
    monkeypatch.setattr(meeting_ai.codex, "generate_recommendations", fake_ai)
    assert meeting_ai.order_fields("task", [{"id": 1, "path": "技术参数.基本信息.品牌", "value": "样例"}]) == [1]


def test_order_uses_qwen_when_codex_quota_is_exhausted(monkeypatch):
    fields = [{"id": 1, "path": "技术参数.基本信息.品牌"},
              {"id": 2, "path": "技术参数.基本信息.型号"}]
    calls = []

    def no_quota(*args, **kwargs):
        calls.append("codex")
        raise meeting_ai.codex.CodexRecommendationError("usage limit reached")

    def qwen(context, instruction):
        calls.append("qwen")
        return {"items": [2, 1]}

    monkeypatch.setattr(meeting_ai.codex, "generate_recommendations", no_quota)
    monkeypatch.setattr(meeting_ai, "_qwen_order", qwen)
    assert meeting_ai.order_fields("task", fields) == [2, 1]
    assert calls == ["codex", "qwen"]


def test_order_does_not_fallback_on_other_codex_errors(monkeypatch):
    def failed(*args, **kwargs):
        raise meeting_ai.codex.CodexRecommendationError("只读证据工具未就绪")

    monkeypatch.setattr(meeting_ai.codex, "generate_recommendations", failed)
    monkeypatch.setattr(meeting_ai, "_qwen_order", lambda *args: pytest.fail("不应调用千问"))
    with pytest.raises(meeting_ai.codex.CodexRecommendationError, match="只读证据工具"):
        meeting_ai.order_fields("task", [{"id": 1, "path": "技术参数.基本信息.品牌"}])


def test_qwen_order_still_validates_complete_ids(monkeypatch):
    calls = []

    def no_quota(*args, **kwargs):
        raise meeting_ai.codex.CodexRecommendationError("insufficient_quota")

    def qwen(context, instruction):
        calls.append(context.get("validation_error"))
        return {"items": [1, 1]}

    monkeypatch.setattr(meeting_ai.codex, "generate_recommendations", no_quota)
    monkeypatch.setattr(meeting_ai, "_qwen_order", qwen)
    with pytest.raises(ValueError, match="重试后仍未通过校验"):
        meeting_ai.order_fields("task", [{"id": 1, "path": "技术参数.基本信息.品牌"},
                                         {"id": 2, "path": "技术参数.基本信息.型号"}])
    assert len(calls) == 2
    assert calls[1] and "完整整数序号排列" in calls[1]


def test_export_embeds_original_and_keeps_sku_evidence(env):
    db, task, contexts, image, _ = env
    state = export(env)
    assert len(state["export"]["fields"]) == 7
    with ZipFile(state["export"]["artifact"]) as archive:
        images = [name for name in archive.namelist() if name.startswith("xl/media/")]
        assert images and all(archive.read(name) == image.read_bytes() for name in images)
    workbook = openpyxl.load_workbook(state["export"]["artifact"])
    assert [cell.value for cell in workbook.worksheets[0][1]] == HEADERS
    assert workbook.worksheets[0]["B2"].value.endswith("品牌")
    assert workbook["_系统信息"].sheet_state == "hidden"
    assert workbook["来源明细"].max_row == 15
    assert workbook.worksheets[0]["G2"].value == "D:/主图详情/A"
    assert workbook.worksheets[0].data_validations.count == 1
    assert all(row[4].value == "映射" for row in workbook.worksheets[0].iter_rows(min_row=2))
    assert all(row[2].value == row[1].value for row in workbook.worksheets[0].iter_rows(min_row=2))


def test_unedited_meeting_workbook_previews_as_default_mapping(env):
    db, task, *_ = env
    state = export(env)
    content = Path(state["export"]["artifact"]).read_bytes()
    state = service.preview_import(db, task.id, content)
    assert state["preview"]["counts"] == {"映射": 7, "拆分映射": 0, "合并映射": 0, "忽略": 0}
    assert all(items == [{"target": field["source"], "action": "映射", "note": ""}]
               for field in state["export"]["fields"]
               for items in [state["preview"]["decisions"][str(field["id"])]])


def test_selected_batches_accumulate_without_reimporting_processed_fields(env):
    db, task, *_ = env
    catalog = service._catalog(db, task.id)
    pending = [field["id"] for field in catalog if not field["processed"]]
    assert len(pending) >= 2
    first = service.start_operation(db, task.id, "export", 0, pending[:1])
    service.run_operation(task.id, first["operation"]["id"])
    first = service.get_state(db, task.id)
    workbook = openpyxl.load_workbook(first["export"]["artifact"])
    assert [row[0].value for row in workbook.worksheets[0].iter_rows(min_row=2)] == pending[:1]
    assert workbook.worksheets[0]["B2"].value == catalog[0]["source"]
    workbook.close()
    first = service.preview_import(db, task.id, Path(first["export"]["artifact"]).read_bytes())
    first = service.apply_preview(db, task.id, first["preview"]["id"], first["revision"])
    assert first["status"] == "collecting"
    assert first["reviewed_decisions"][str(pending[0])]
    assert service.get_state(db, task.id)["remaining_count"] == len(pending) - 1
    second = service.start_operation(db, task.id, "export", first["revision"], pending[1:])
    service.run_operation(task.id, second["operation"]["id"])
    second = service.get_state(db, task.id)
    second = service.preview_import(db, task.id, Path(second["export"]["artifact"]).read_bytes())
    second = service.apply_preview(db, task.id, second["preview"]["id"], second["revision"])
    assert second["status"] == "applied"
    assert set(second["applied"]["decisions"]) == {str(field["id"]) for field in catalog}


def test_processed_path_correction_prefills_corrected_target(env):
    db, task, *_ = env
    review = load_mapping_review(task.id)
    source = review["new_paths"][0]["source_path"]
    corrected = "技术参数.基本信息.人工纠正字段"
    review["draft"]["path_corrections"][source] = corrected
    mapping_review_v5_path(task.id).write_text(json.dumps(review, ensure_ascii=False), encoding="utf-8")
    field = next(field for field in service._catalog(db, task.id) if field["source"] == source)
    assert field["processed"]
    assert field["prefill"][0]["target"] == corrected


def test_cross_batch_merge_is_checked_before_full_apply(env):
    db, task, *_ = env
    pending = [field["id"] for field in service._catalog(db, task.id) if not field["processed"]]
    with pytest.raises(ValueError, match="请选择"):
        service.start_operation(db, task.id, "export", 0, [])
    first = service.start_operation(db, task.id, "export", 0, pending[:1])
    service.run_operation(task.id, first["operation"]["id"])
    first = service.get_state(db, task.id)
    workbook = openpyxl.load_workbook(first["export"]["artifact"])
    workbook.worksheets[0]["C2"] = "技术参数.基本信息.共同目标"
    workbook.worksheets[0]["E2"] = "合并映射"
    stream = BytesIO(); workbook.save(stream); workbook.close()
    first = service.preview_import(db, task.id, stream.getvalue())
    first = service.apply_preview(db, task.id, first["preview"]["id"], first["revision"])
    assert first["status"] == "collecting"
    second = service.start_operation(db, task.id, "export", first["revision"], pending[1:])
    service.run_operation(task.id, second["operation"]["id"])
    second = service.get_state(db, task.id)
    workbook = openpyxl.load_workbook(second["export"]["artifact"])
    workbook.worksheets[0]["C2"] = "技术参数.基本信息.共同目标"
    stream = BytesIO(); workbook.save(stream); workbook.close()
    second = service.preview_import(db, task.id, stream.getvalue())
    with pytest.raises(ValueError, match="明确选择合并映射"):
        service.apply_preview(db, task.id, second["preview"]["id"], second["revision"])
    assert len(service.get_state(db, task.id)["reviewed_decisions"]) == 1


def test_reimport_replaces_one_batch_decision_and_legacy_workbook_reads(env):
    db, task, *_ = env
    field_id = service._catalog(db, task.id)[0]["id"]
    state = service.start_operation(db, task.id, "export", 0, [field_id])
    service.run_operation(task.id, state["operation"]["id"])
    state = service.get_state(db, task.id)
    path = Path(state["export"]["artifact"])
    state = service.preview_import(db, task.id, path.read_bytes())
    state = service.apply_preview(db, task.id, state["preview"]["id"], state["revision"])
    workbook = openpyxl.load_workbook(path)
    workbook.worksheets[0]["I2"] = "第二次备注"
    stream = BytesIO(); workbook.save(stream); workbook.close()
    state = service.preview_import(db, task.id, stream.getvalue())
    state = service.apply_preview(db, task.id, state["preview"]["id"], state["revision"])
    assert state["reviewed_decisions"][str(field_id)][0]["note"] == "第二次备注"
    workbook = openpyxl.load_workbook(path)
    workbook.worksheets[0].delete_cols(8)
    for row in workbook["_系统信息"].iter_rows(min_row=2, max_col=2):
        if row[0].value == "format":
            row[1].value = '"lark-meeting-review-v1"'
    stream = BytesIO(); workbook.save(stream); workbook.close()
    assert read_meeting_workbook(stream.getvalue())[1][0]["note"] == ""
    assert service.preview_import(db, task.id, stream.getvalue())["preview"]["counts"]["映射"] == 1


def test_question_text_and_pasted_image_embed_before_empty_note(env):
    db, task, _, image, _ = env
    field_id = service._catalog(db, task.id)[0]["id"]
    state = service.save_question(db, task.id, field_id, 0, "这是什么参数？", [], [image.read_bytes()])
    question = state["questions"][str(field_id)]
    assert service.question_image_path(db, task.id, field_id, question["images"][0]).is_file()
    state = service.start_operation(db, task.id, "export", state["revision"], [field_id])
    service.run_operation(task.id, state["operation"]["id"])
    state = service.get_state(db, task.id)
    with ZipFile(state["export"]["artifact"]) as archive:
        assert len([name for name in archive.namelist() if name.startswith("xl/media/")]) == 2
    workbook = openpyxl.load_workbook(state["export"]["artifact"])
    sheet = workbook.worksheets[0]
    assert [cell.value for cell in sheet[1]] == HEADERS
    assert sheet["H2"].value is None and sheet["I2"].value is None
    assert any(picture.anchor._from.col == 7 for picture in sheet._images)
    sheet["I2"] = "会议填写的备注"
    stream = BytesIO(); workbook.save(stream); workbook.close()
    assert read_meeting_workbook(stream.getvalue())[1][0]["note"] == "会议填写的备注"
    review = load_mapping_review(task.id)
    review["draft"]["default_mapping_scope"] = "category"
    mapping_review_v5_path(task.id).write_text(json.dumps(review, ensure_ascii=False), encoding="utf-8")
    refreshed = service.start_operation(db, task.id, "export", state["revision"], [field_id])
    assert refreshed["questions"][str(field_id)]["rendered"] == question["rendered"]


def test_two_confirmations_sku_values_ignore_and_idempotence(env):
    db, task, contexts, *_ = env
    baseline = current_mapping_version(db)
    state = prepared(env)
    assert db.query(CategoryMappingRule).count() == 0
    assert db.query(CategoryParameterTransformRule).count() == 0
    assert current_mapping_version(db) == baseline
    done = service.complete(db, task.id, state["revision"])
    assert done["status"] == "completed"
    review = load_mapping_review(task.id)
    for context, expected in zip(contexts, [("100", "50", "220V", "长度：100mm；宽度：50mm"), ("200", "80", "210V", "长度：200mm")]):
        result = resolve_parameters(db, context["parameters"], snapshot=review["mapping_snapshot"], category_scope=("工具", "仪表"))
        values = {item.参数名称: item.参数值 for item in result.parameters}
        assert tuple(values[name] for name in ["拆分长度", "拆分宽度", "电压", "外观尺寸"]) == expected
        assert "说明" not in values
        assert all("伪造" not in value for value in values.values())
    assert not db.query(CategoryMappingRule).filter_by(source_key="技术参数.基本信息.说明").first()
    transforms = db.query(CategoryParameterTransformRule).all()
    assert all("100mm" not in row.config_json for row in transforms)
    assert db.query(ProductDetailCategoryOrder).one().version == 1
    assert service.complete(db, task.id, state["revision"])["status"] == "completed"
    assert current_mapping_version(db) == baseline + 1
    # 提交后的文件丢失，可由数据库回执恢复。
    mapping_review_v5_path(task.id).unlink()
    service.recover_committed(db, task.id)
    assert load_mapping_review(task.id)["status"] == "completed"


def test_atomic_commit_rolls_back_mapping_and_transform_on_order_failure(env, monkeypatch):
    db, task, *_ = env
    state = prepared(env); version = current_mapping_version(db)
    def fail(*args, **kwargs):
        raise ValueError("模拟排序保存失败")
    monkeypatch.setattr("features.product_detail.product_detail_service.save_category_order", fail)
    with pytest.raises(ValueError, match="排序保存失败"):
        service.complete(db, task.id, state["revision"])
    assert current_mapping_version(db) == version
    assert db.query(CategoryMappingRule).count() == 0
    assert db.query(CategoryParameterTransformRule).count() == 0
    assert db.query(TaskMeetingReview).one().committed_json is None
    assert load_mapping_review(task.id)["status"] == "pending"


@pytest.mark.parametrize("edit,error", [
    (lambda workbook: workbook.worksheets[0].delete_rows(2), "遗漏"),
    (lambda workbook: setattr(workbook.worksheets[0]["A2"], "value", 999), "序号无效"),
    (lambda workbook: setattr(workbook.worksheets[0]["B2"], "value", "错的原字段"), "不匹配"),
    (lambda workbook: setattr(workbook.worksheets[0]["E2"], "value", ""), "尚未选择"),
    (lambda workbook: setattr(workbook.worksheets[0]["C2"], "value", "=1+1"), "不能使用公式"),
])
def test_import_rejects_missing_forged_and_unreviewed_fields(env, edit, error):
    db, task, *_ = env
    state = export(env)
    with pytest.raises(ValueError, match=error):
        service.preview_import(db, task.id, edited_workbook(state, edit))


def test_stale_draft_during_ai_does_not_apply(env, monkeypatch):
    db, task, *_ = env
    state = applied(env)
    def edit_draft(*args, **kwargs):
        path = mapping_review_v5_path(task.id)
        review = json.loads(path.read_text(encoding="utf-8"))
        review["draft"]["default_mapping_scope"] = "category"
        path.write_text(json.dumps(review, ensure_ascii=False), encoding="utf-8")
        return []
    monkeypatch.setattr(meeting_ai, "split_values", edit_draft)
    state = service.start_operation(db, task.id, "prepare", state["revision"])
    service.run_operation(task.id, state["operation"]["id"])
    db.expire_all()
    state = service.get_state(db, task.id)
    assert state["operation"]["status"] == "failed"
    assert state["stale"]
    assert not state.get("results")


def test_cancel_prevents_late_ai_result(env, monkeypatch):
    db, task, *_ = env
    state = applied(env)
    def cancel(*args, **kwargs):
        state = service.get_state(db, task.id)
        service.cancel_operation(db, task.id, state["revision"])
        return []
    monkeypatch.setattr(meeting_ai, "split_values", cancel)
    state = service.start_operation(db, task.id, "prepare", state["revision"])
    service.run_operation(task.id, state["operation"]["id"])
    db.expire_all()
    assert service.get_state(db, task.id)["operation"]["status"] == "cancelled"


def test_transform_rules_restore_with_mapping_version(env):
    db, task, *_ = env
    baseline = current_mapping_version(db)
    state = prepared(env)
    service.complete(db, task.id, state["revision"])
    assert db.query(CategoryParameterTransformRule).count()
    restore_version(db, target_version=baseline, expected_version=current_mapping_version(db))
    assert db.query(CategoryParameterTransformRule).count() == 0


def test_task_delete_cleans_meeting_payload_but_keeps_approved_rules(env):
    db, task, *_ = env
    state = prepared(env)
    service.complete(db, task.id, state["revision"])
    db.delete(task); db.commit()
    assert db.query(TaskMeetingReview).count() == 0
    assert db.query(CategoryParameterTransformRule).count() > 0


def test_multi_category_same_path_has_distinct_ids_and_sheets(env):
    db, task, contexts, *_ = env
    contexts[1]["minor_category"] = "其他仪表"
    prepare_mapping_review(db, task_id=task.id, phase="extract_premerge", contexts=contexts, reuse_completed=False)
    state = export(env)
    assert len(state["export"]["fields"]) == 14
    workbook = openpyxl.load_workbook(state["export"]["artifact"])
    assert len(workbook.worksheets) == 4
    assert workbook.worksheets[0]["A2"].value != workbook.worksheets[1]["A2"].value
    assert workbook.worksheets[0]["G2"].value.endswith("/A")
    assert workbook.worksheets[1]["G2"].value.endswith("/B")


def test_missing_image_is_explicit_and_never_borrows_from_another_sku(env):
    db, task, contexts, image, _ = env
    contexts[0]["image_result"] = {}
    contexts[0]["source_file"] = str(image.parent / "missing.png")
    # 第二个SKU有图但值为空，应保留有实际值的第一个SKU样例与明确缺图状态。
    contexts[1]["parameters"][0]["参数值"] = ""
    prepare_mapping_review(db, task_id=task.id, phase="extract_premerge", contexts=contexts, reuse_completed=False)
    state = export(env)
    workbook = openpyxl.load_workbook(state["export"]["artifact"])
    assert workbook.worksheets[0]["F2"].value == "原图缺失"
    assert workbook.worksheets[0]["G2"].value.endswith("/A")


def test_unknown_category_blocks_export(env):
    db, task, contexts, *_ = env
    contexts[0].pop("major_category"); contexts[0].pop("minor_category")
    prepare_mapping_review(db, task_id=task.id, phase="extract_premerge", contexts=contexts, reuse_completed=False)
    with pytest.raises(ValueError, match="分类"):
        service.start_operation(db, task.id, "export", 0)


def test_ai_unproved_value_becomes_manual_review_and_can_resume(env, monkeypatch):
    db, task, *_ = env
    state = applied(env)
    original = meeting_ai.codex.generate_recommendations
    def unproved(context, **kwargs):
        result = original(context, **kwargs)
        if "split_requests" in context:
            result["items"][0]["value"] = "999"
        return result
    monkeypatch.setattr(meeting_ai.codex, "generate_recommendations", unproved)
    state = service.start_operation(db, task.id, "prepare", state["revision"])
    service.run_operation(task.id, state["operation"]["id"])
    db.expire_all(); state = service.get_state(db, task.id)
    pending = [item for item in state["values"].values() if item["status"] == "needs_review"]
    assert len(pending) == 1
    assert state["status"] == "applied"
    assert not state.get("results")
    state = service.save_settings(db, task.id, state["revision"], state["merge_settings"], [{"key": pending[0]["key"], "value": "100"}])
    monkeypatch.setattr(meeting_ai, "split_values", lambda *args, **kwargs: pytest.fail("不得重跑已经完成的拆值"))
    state = service.start_operation(db, task.id, "prepare", state["revision"])
    service.run_operation(task.id, state["operation"]["id"])
    db.expire_all(); state = service.get_state(db, task.id)
    assert state["status"] == "prepared"
    assert state["values"][pending[0]["key"]]["status"] == "manual"


def test_inherited_rules_recompute_each_new_task_and_keep_task_ignore_local(env):
    db, task, contexts, *_ = env
    state = prepared(env)
    service.complete(db, task.id, state["revision"])
    followup = Task(id="followup", name="后续任务", status="awaiting_review")
    db.add(followup); db.add(TaskConfigSnapshot(task_id=followup.id, task_type="sku_field_review", config_json="{}")); db.commit()
    review, _ = prepare_mapping_review(db, task_id=followup.id, phase="extract_premerge", contexts=deepcopy(contexts))
    assert review["status"] == "pending"
    state = service.get_state(db, followup.id)
    assert state["inherited"] and state["status"] == "applied"
    assert "忽略" not in {items[0]["action"] for items in state["applied"]["decisions"].values()}
    state = service.start_operation(db, followup.id, "prepare", state["revision"])
    service.run_operation(followup.id, state["operation"]["id"])
    db.expire_all(); state = service.get_state(db, followup.id)
    assert state["status"] == "prepared", state.get("operation")
    assert any(item["参数名称"] == "说明" for item in state["results"]["0"]["parameters"])


def test_final_values_reach_existing_import_workbook_contract(env, tmp_path):
    db, task, contexts, *_ = env
    state = prepared(env)
    service.complete(db, task.id, state["revision"])
    from features.workflow.field_workflow_executor import FieldWorkflowExecutor
    from features.review_data.field_import_workbook import write_field_import_workbook, read_field_import_workbook
    executor = object.__new__(FieldWorkflowExecutor); executor.task, executor.task_id = task, task.id
    mapped = [{**context, "parameters": state["results"][str(index)]["parameters"]} for index, context in enumerate(contexts)]
    from features.field_review.field_ordering_service import load_order_review
    from features.review_data.field_task_artifacts import task_json_path
    order = load_order_review(task_json_path(task.id, "field_order_review"))
    data = executor._sku_import_data(contexts, mapped, order)
    path = write_field_import_workbook(data, tmp_path / "fill.xlsx")
    reread = read_field_import_workbook(path)
    assert [item.path for item in reread.fields] == order["final_paths"]
    assert reread.records[0].values["技术参数.基本信息.拆分长度"] == "100"
    assert reread.records[1].values["技术参数.基本信息.电压"] == "210V"
    assert not any(field.name == "说明" for field in reread.fields)


def test_inherited_sparse_merge_keeps_label_and_complete_approved_method(env):
    db, task, contexts, *_ = env
    state = prepared(env)
    service.complete(db, task.id, state["revision"])
    before = db.query(CategoryParameterTransformRule).filter_by(source_key="技术参数.基本信息.长度").one().config_json
    followup = Task(id="sparse-task", name="部分来源", status="awaiting_review")
    db.add(followup); db.add(TaskConfigSnapshot(task_id=followup.id, task_type="sku_field_review", config_json="{}")); db.commit()
    contexts = deepcopy(contexts[:1])
    contexts[0]["parameters"] = [parameter("长度", "300mm")]
    prepare_mapping_review(db, task_id=followup.id, phase="extract_premerge", contexts=contexts)
    state = service.get_state(db, followup.id)
    state = service.start_operation(db, followup.id, "prepare", state["revision"])
    service.run_operation(followup.id, state["operation"]["id"])
    db.expire_all(); state = service.get_state(db, followup.id)
    assert state["status"] == "prepared", state.get("operation")
    assert state["results"]["0"]["parameters"][0]["参数值"] == "长度：300mm"
    service.complete(db, followup.id, state["revision"])
    assert db.query(CategoryParameterTransformRule).filter_by(source_key="技术参数.基本信息.长度").one().config_json == before


def test_meeting_api_full_flow_and_revision_checks(env, monkeypatch):
    db, task, _, _, factory = env
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from database import get_db
    from api.meeting_review import router
    app = FastAPI(); app.include_router(router)
    def session():
        with factory() as connection:
            yield connection
    app.dependency_overrides[get_db] = session
    monkeypatch.setattr("api.tasks.execute_task_background", lambda task_id: None)
    client = TestClient(app)
    base = f"/api/tasks/{task.id}/meeting-review"
    assert client.post(base + "/export", json={"revision": True}).status_code == 422
    assert client.post(base + "/export", json={"revision": 0}).status_code == 200
    state = client.get(base).json()
    assert state["operation"]["status"] == "completed"
    assert client.get(base + "/download/" + state["export"]["export_id"]).content.startswith(b"PK")
    response = client.post(base + "/import-preview", files={"file": ("meeting.xlsx", edited_workbook(state))})
    assert response.status_code == 200, response.text
    state = response.json()
    assert client.post(base + "/apply", json={"revision": 0, "preview_id": state["preview"]["id"]}).status_code == 409
    response = client.post(base + "/apply", json={"revision": state["revision"], "preview_id": state["preview"]["id"]})
    assert response.status_code == 200
    assert client.get(base + "/evidence/1-0").headers["content-type"] == "image/png"
    assert client.get(base + "/evidence/../../other").status_code == 404


def test_question_api_accepts_text_and_pasted_image(env):
    db, task, _, image, factory = env
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from database import get_db
    from api.meeting_review import router
    app = FastAPI(); app.include_router(router)
    def session():
        with factory() as connection:
            yield connection
    app.dependency_overrides[get_db] = session
    client = TestClient(app)
    field_id = service._catalog(db, task.id)[0]["id"]
    base = f"/api/tasks/{task.id}/meeting-review/questions/{field_id}"
    response = client.put(base, data={"revision": "0", "text": "请确认", "keep_images": "[]"},
                          files=[("files", ("paste.png", image.read_bytes(), "image/png"))])
    assert response.status_code == 200, response.text
    saved = response.json()["questions"][str(field_id)]
    assert saved["text"] == "请确认"
    assert client.get(base + "/images/" + saved["images"][0]).headers["content-type"] == "image/png"
    response = client.put(base, data={"revision": str(response.json()["revision"]), "text": "只有文字", "keep_images": "[]"})
    assert response.status_code == 200, response.text
    assert response.json()["questions"][str(field_id)]["rendered"]
    response = client.put(base, data={"revision": str(response.json()["revision"]), "text": "", "keep_images": "[]"},
                          files=[("files", ("paste.png", image.read_bytes(), "image/png"))])
    assert response.status_code == 200, response.text
    assert response.json()["questions"][str(field_id)]["rendered"]


def test_meeting_evidence_mcp_is_bound_to_task_and_returns_image(monkeypatch):
    from features.field_review.codex_readonly_mcp import ReadonlyMcpServer
    server = ReadonlyMcpServer("meeting-task", "http://127.0.0.1:8117", meeting_mode=True)
    paths = []
    def read(path, **kwargs):
        paths.append(path)
        return b"image", "image/png"
    monkeypatch.setattr(server, "_read", read)
    result = server.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
        "name": "get_meeting_evidence", "arguments": {"evidence_id": "1-0"}}})
    assert result["result"]["content"][1]["type"] == "image"
    assert paths == ["/api/tasks/meeting-task/meeting-review/evidence/1-0"]
    result = server.handle({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {
        "name": "get_meeting_evidence", "arguments": {"evidence_id": "1-0", "task_id": "other"}}})
    assert result["result"]["isError"]
