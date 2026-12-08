"""Independent HTTP checks for task mapping AI suggestions and human draft approval."""

from __future__ import annotations

import json
import sqlite3
from copy import deepcopy
from datetime import datetime

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from api.tasks import router as tasks_router
from config import settings
from database import Base, get_db
from features.field_review.mapping_review_v5_service import (
    load_mapping_review,
    mapping_review_v5_path,
    prepare_mapping_review,
    save_mapping_review_draft,
)
from models.task import Parameter
from schemas.task import MappingVersion, SimilarityGroup, SimilarityGroupMember, Task


SOURCE = "技术参数.物理特性.产品尺寸"
OTHER_SOURCE = "技术参数.物理特性.产品重量"
TARGET = "技术参数.物理特性.外形尺寸"
GROUP_TARGET = "技术参数.物理特性.标准尺寸"
TASK_ID = "task-ai-approval"


def _database_snapshot(path):
    with sqlite3.connect(path) as connection:
        tables = [name for (name,) in connection.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
        )]
        return {name: connection.execute(f'SELECT * FROM "{name}" ORDER BY rowid').fetchall()
                for name in tables}


@pytest.fixture()
def review_client(tmp_path, monkeypatch):
    database_path = tmp_path / "review.sqlite"
    engine = create_engine(f"sqlite:///{database_path}", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    session_factory = sessionmaker(bind=engine, autoflush=False)
    monkeypatch.setattr(settings, "TASKS_DIR", tmp_path / "tasks")
    with session_factory() as db:
        db.add(Task(id=TASK_ID, name="AI 审核测试", status="awaiting_review"))
        db.add(SimilarityGroup(id="existing-group", target_path=GROUP_TARGET,
                               target_key=GROUP_TARGET.casefold(), action="map", status="active"))
        db.add(SimilarityGroupMember(id="existing-canonical", group_id="existing-group",
                                     source_path=GROUP_TARGET, source_key=GROUP_TARGET.casefold(),
                                     is_canonical=True, status="active"))
        db.commit()
        review, _ = prepare_mapping_review(db, task_id=TASK_ID, phase="extract_premerge", contexts=[{
            "sku": "SKU-TEST-1", "major_category": "光模块", "minor_category": "百兆",
            "parameters": [
                Parameter(一级="技术参数", 二级="物理特性", 参数名称="产品尺寸", 参数值="10×20 mm"),
                Parameter(一级="技术参数", 二级="物理特性", 参数名称="产品重量", 参数值="15 g"),
            ],
        }])
        assert {item["source_path"] for item in review["new_paths"]} == {SOURCE, OTHER_SOURCE}

    app = FastAPI()
    app.include_router(tasks_router)

    def override_db():
        with session_factory() as db:
            yield db

    app.dependency_overrides[get_db] = override_db
    with TestClient(app) as client:
        yield client, database_path, session_factory
    engine.dispose()


def _proposal(source=SOURCE, *, target=TARGET, group_id="", evidence_refs=None):
    return {
        "assignment_key": source,
        "scope": "category",
        "action": "map",
        "target_path": target,
        "group_id": group_id,
        "reason": "来源样例值与同类字段一致",
        "evidence_refs": evidence_refs if evidence_refs is not None else [f"path:{source}"],
        "confidence": 0.85,
    }


def _generate(client, monkeypatch, items):
    from features.field_review import codex_app_server_client

    monkeypatch.setattr(codex_app_server_client, "generate_recommendations",
                        lambda context, **kwargs: {"items": items})
    response = client.post(f"/api/tasks/{TASK_ID}/mapping-review/ai-recommendations/generate")
    assert response.status_code == 200, response.text
    return response.json()


def _apply(client, recommendation, selected):
    return client.post(f"/api/tasks/{TASK_ID}/mapping-review/ai-recommendations/apply", json={
        "recommendation_id": recommendation["recommendation_id"],
        "selected_assignment_keys": selected,
        "expected_base_version": recommendation["base_version"],
        "expected_draft_sha256": recommendation["draft_sha256"],
    })


def test_human_selection_only_fills_draft_and_preserves_other_rows(review_client, monkeypatch):
    client, database_path, _ = review_client
    before_db = _database_snapshot(database_path)
    before_review = load_mapping_review(TASK_ID)

    from api import tasks as task_api

    def forbidden_complete(*args, **kwargs):
        raise AssertionError("AI 审批不能完成审核或提交正式规则")

    monkeypatch.setattr(task_api, "complete_mapping_review", forbidden_complete)
    recommendation = _generate(client, monkeypatch, [_proposal(), _proposal(OTHER_SOURCE, target=GROUP_TARGET,
                                                                          group_id="existing-group",
                                                                          evidence_refs=[f"path:{OTHER_SOURCE}",
                                                                                         "group:existing-group"])])
    assert recommendation["items"] and recommendation["recommendation_id"]
    assert load_mapping_review(TASK_ID)["draft"] == before_review["draft"]
    assert _database_snapshot(database_path) == before_db

    result = _apply(client, recommendation, [SOURCE])
    assert result.status_code == 200, result.text
    draft = load_mapping_review(TASK_ID)["draft"]
    assert draft["assignments"][SOURCE]["action"] == "map"
    assert TARGET in draft["assignments"][SOURCE].values()
    assert OTHER_SOURCE not in draft["assignments"]
    assert load_mapping_review(TASK_ID)["status"] == "pending"
    assert _database_snapshot(database_path) == before_db


def test_stale_mapping_version_and_draft_hash_block_apply(review_client, monkeypatch):
    client, _, session_factory = review_client
    recommendation = _generate(client, monkeypatch, [_proposal()])
    before = load_mapping_review(TASK_ID)["draft"]
    with session_factory() as db:
        db.add(MappingVersion(version=int(recommendation["base_version"]) + 1,
                              action="other-review", summary_json="{}"))
        db.commit()
    stale_version = _apply(client, recommendation, [SOURCE])
    assert stale_version.status_code == 409, stale_version.text
    assert load_mapping_review(TASK_ID)["draft"] == before

    with session_factory() as db:
        db.query(MappingVersion).delete()
        db.commit()
    # Another reviewer changes the current draft without changing the mapping version.
    save_mapping_review_draft(TASK_ID, {**before, "default_mapping_scope": "category"})
    changed = load_mapping_review(TASK_ID)["draft"]
    stale_draft = _apply(client, recommendation, [SOURCE])
    assert stale_draft.status_code == 409, stale_draft.text
    assert load_mapping_review(TASK_ID)["draft"] == changed


def test_bad_target_and_unknown_selection_do_not_change_draft(review_client, monkeypatch):
    client, _, _ = review_client
    before = load_mapping_review(TASK_ID)["draft"]
    duplicate_global_target = _proposal(target=GROUP_TARGET)
    duplicate_global_target["scope"] = "global"
    recommendation = _generate(client, monkeypatch, [
        duplicate_global_target,  # Global canonical targets must reuse their group.
        _proposal(OTHER_SOURCE, target="bad-path", evidence_refs=[f"path:{OTHER_SOURCE}"]),
    ])
    assert recommendation["items"] == []
    assert load_mapping_review(TASK_ID)["draft"] == before
    response = _apply(client, recommendation, ["不在当前审核任务中的字段"])
    assert response.status_code in {400, 404, 409, 422}, response.text
    assert load_mapping_review(TASK_ID)["draft"] == before


def test_codex_failure_can_retry_without_partial_sheet_or_draft(review_client, monkeypatch):
    client, _, _ = review_client
    from features.field_review import codex_app_server_client

    calls = 0

    def unreliable(context, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RuntimeError("Codex app-server 暂时不可用")
        return {"items": [_proposal()]}

    monkeypatch.setattr(codex_app_server_client, "generate_recommendations", unreliable)
    before = load_mapping_review(TASK_ID)["draft"]
    failed = client.post(f"/api/tasks/{TASK_ID}/mapping-review/ai-recommendations/generate")
    assert failed.status_code >= 500
    assert load_mapping_review(TASK_ID)["draft"] == before
    empty = client.get(f"/api/tasks/{TASK_ID}/mapping-review/ai-recommendations")
    assert empty.status_code in {200, 404}
    if empty.status_code == 200:
        assert not empty.json().get("items")
    retried = client.post(f"/api/tasks/{TASK_ID}/mapping-review/ai-recommendations/generate")
    assert retried.status_code == 200, retried.text
    assert calls == 2
    assert retried.json()["items"]
    assert load_mapping_review(TASK_ID)["draft"] == before


def test_legacy_review_without_assignment_key_can_generate(review_client, monkeypatch):
    client, _, _ = review_client
    path = mapping_review_v5_path(TASK_ID)
    legacy = json.loads(path.read_text(encoding="utf-8"))
    for item in legacy["new_paths"]:
        item.pop("assignment_key", None)
    legacy["draft"].pop("apply_major_rules", None)
    path.write_text(json.dumps(legacy, ensure_ascii=False), encoding="utf-8")

    recommendation = _generate(client, monkeypatch, [_proposal()])
    assert recommendation["items"]
    assert load_mapping_review(TASK_ID)["status"] == "pending"


def test_generation_blocks_if_human_changes_draft_while_model_runs(review_client, monkeypatch):
    client, _, _ = review_client
    from features.field_review import codex_app_server_client

    def generate_after_edit(context, **kwargs):
        draft = load_mapping_review(TASK_ID)["draft"]
        save_mapping_review_draft(TASK_ID, {**draft, "default_mapping_scope": "category"})
        return {"items": [_proposal()]}

    monkeypatch.setattr(codex_app_server_client, "generate_recommendations", generate_after_edit)
    response = client.post(f"/api/tasks/{TASK_ID}/mapping-review/ai-recommendations/generate")
    assert response.status_code == 409, response.text
    assert not load_mapping_review(TASK_ID)["draft"]["assignments"]
    assert not client.get(f"/api/tasks/{TASK_ID}/mapping-review/ai-recommendations").json()["items"]


def test_task_recommendations_are_isolated_for_legacy_flat_task_files(review_client, monkeypatch):
    client, _, session_factory = review_client
    other_task = "another-ai-approval"
    with session_factory() as db:
        db.add(Task(id=other_task, name="另一任务", status="awaiting_review"))
        db.commit()
        prepare_mapping_review(db, task_id=other_task, phase="extract_premerge", contexts=[{
            "sku": "SKU-OTHER", "major_category": "光模块", "minor_category": "百兆",
            "parameters": [Parameter(一级="技术参数", 二级="物理特性", 参数名称="产品尺寸", 参数值="999 mm")],
        }])
    first = _generate(client, monkeypatch, [_proposal()])
    assert client.get(f"/api/tasks/{other_task}/mapping-review/ai-recommendations").json()["items"] == []
    second_response = client.post(f"/api/tasks/{other_task}/mapping-review/ai-recommendations/generate")
    assert second_response.status_code == 200, second_response.text
    second = second_response.json()
    assert first["recommendation_id"] != second["recommendation_id"]
    assert client.get(f"/api/tasks/{TASK_ID}/mapping-review/ai-recommendations").json()["recommendation_id"] == first["recommendation_id"]
    wrong_task = client.post(f"/api/tasks/{other_task}/mapping-review/ai-recommendations/apply", json={
        "recommendation_id": first["recommendation_id"], "selected_assignment_keys": [SOURCE],
        "expected_base_version": first["base_version"], "expected_draft_sha256": first["draft_sha256"],
    })
    assert wrong_task.status_code == 409, wrong_task.text
    assert not load_mapping_review(other_task)["draft"]["assignments"]


def test_failed_regeneration_keeps_previous_sheet_and_allows_retry(review_client, monkeypatch):
    client, _, _ = review_client
    previous = _generate(client, monkeypatch, [_proposal()])
    from features.field_review import codex_app_server_client

    def fail(context, **kwargs):
        raise codex_app_server_client.CodexRecommendationError("Codex 只读证据工具未就绪，原建议保留，请重试")

    monkeypatch.setattr(codex_app_server_client, "generate_recommendations", fail)
    response = client.post(f"/api/tasks/{TASK_ID}/mapping-review/ai-recommendations/generate")
    assert response.status_code == 502
    assert client.get(f"/api/tasks/{TASK_ID}/mapping-review/ai-recommendations").json()["recommendation_id"] == previous["recommendation_id"]
    retry = _generate(client, monkeypatch, [_proposal()])
    assert retry["recommendation_id"] != previous["recommendation_id"]
    assert _apply(client, retry, [SOURCE]).status_code == 200


def test_duplicate_selection_and_replay_do_not_write_draft(review_client, monkeypatch):
    client, _, _ = review_client
    recommendation = _generate(client, monkeypatch, [_proposal()])
    before = load_mapping_review(TASK_ID)["draft"]
    assert _apply(client, recommendation, [SOURCE, SOURCE]).status_code == 400
    assert load_mapping_review(TASK_ID)["draft"] == before
    assert _apply(client, recommendation, [SOURCE]).status_code == 200
    applied = load_mapping_review(TASK_ID)["draft"]
    assert _apply(client, recommendation, [SOURCE]).status_code == 200
    assert load_mapping_review(TASK_ID)["draft"] == applied


def test_mcp_rejects_write_tools_task_override_and_non_loopback_urls(monkeypatch):
    from features.field_review.codex_readonly_mcp import ReadonlyMcpServer, TOOLS
    server = ReadonlyMcpServer(TASK_ID, "http://127.0.0.1:8001")
    calls = []
    monkeypatch.setattr(server, "_get", lambda path, params=None: calls.append((path, params)) or {"task_id": TASK_ID})
    assert server.call("get_task_context", {})["task_id"] == TASK_ID
    assert calls == [(f"/api/tasks/{TASK_ID}/mapping-review/ai-context", None)]
    for name, args in [("get_task_context", {"task_id": "other"}),
                       ("search_field_inventory", {"limit": True}),
                       ("search_field_inventory", {"limit": 51})]:
        response = server.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                  "params": {"name": name, "arguments": args}})
        assert response["result"]["isError"]
    for name in ["apply_recommendations", "save_draft", "delete_field", "write_file"]:
        response = server.handle({"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                                  "params": {"name": name, "arguments": {}}})
        assert "error" in response
    assert len(calls) == 1
    assert all(tool["annotations"]["readOnlyHint"] for tool in TOOLS)
    for url in ["https://example.org", "http://127.0.0.1:8001/write", "http://user:pass@localhost:8001"]:
        with pytest.raises(ValueError):
            ReadonlyMcpServer(TASK_ID, url)
    for task_id in ["../other", "task?write=true", ""]:
        with pytest.raises(ValueError):
            ReadonlyMcpServer(task_id, "http://127.0.0.1:8001")


def test_receipt_write_failure_rolls_back_draft_and_allows_same_request_retry(review_client, monkeypatch):
    client, _, _ = review_client
    from features.field_review import ai_mapping_recommendation_service as service
    sheet = _generate(client, monkeypatch, [_proposal()])
    before = load_mapping_review(TASK_ID)["draft"]
    write = service._write

    def fail(task_id, payload):
        raise OSError("disk unavailable")

    monkeypatch.setattr(service, "_write", fail)
    with pytest.raises(OSError):
        _apply(client, sheet, [SOURCE])
    assert load_mapping_review(TASK_ID)["draft"] == before
    assert client.get(f"/api/tasks/{TASK_ID}/mapping-review/ai-recommendations").json()["status"] == "ready"
    monkeypatch.setattr(service, "_write", write)
    assert _apply(client, sheet, [SOURCE]).status_code == 200


@pytest.mark.parametrize("level,scope,minor", [("major", "major", ""), ("minor", "category", "百兆")])
def test_scoped_virtual_candidate_is_saved_as_category_target(review_client, monkeypatch, level, scope, minor):
    client, database_path, session_factory = review_client
    from schemas.task import CategoryMappingRule
    from features.field_review import codex_app_server_client
    with session_factory() as db:
        db.add(CategoryMappingRule(id="scoped-rule", major_category="光模块", minor_category=minor,
                                   scope_level=level, source_path="技术参数.物理特性.机身尺寸",
                                   source_key="技术参数.物理特性.机身尺寸", mode="override",
                                   target_path=TARGET, target_key=TARGET.casefold(), action="map"))
        db.commit()
    before_db = _database_snapshot(database_path)

    def choose_candidate(context, **kwargs):
        item = next(item for item in context["pending_paths"] if item["source_path"] == SOURCE)
        candidates = [candidate for candidate in item["candidates"] if candidate["target_path"] == TARGET]
        assert candidates, context
        proposal = _proposal(target=TARGET, group_id=candidates[0]["group_id"],
                             evidence_refs=[f"path:{SOURCE}", candidates[0]["ref"]])
        proposal["scope"] = scope
        return {"items": [proposal]}

    monkeypatch.setattr(codex_app_server_client, "generate_recommendations", choose_candidate)
    response = client.post(f"/api/tasks/{TASK_ID}/mapping-review/ai-recommendations/generate")
    assert response.status_code == 200, response.text
    sheet = response.json()
    assert sheet["items"] and sheet["items"][0]["group_id"] == ""
    assert _apply(client, sheet, [SOURCE]).status_code == 200
    assignment = load_mapping_review(TASK_ID)["draft"]["assignments"][SOURCE]
    assert assignment["new_target_path"] == TARGET
    assert assignment["mapping_scope"] == scope
    assert assignment["category_scope"] == {"major": "光模块", "minor": minor}
    assert _database_snapshot(database_path) == before_db


def test_deep_rule_reference_is_verified_and_retained_in_evidence_catalog(review_client, monkeypatch):
    client, _, session_factory = review_client
    from schemas.task import CategoryMappingRule
    with session_factory() as db:
        db.add(CategoryMappingRule(id="deep-rule", major_category="光模块", minor_category="百兆",
                                   scope_level="minor", source_path="技术参数.物理特性.完全不同名称",
                                   source_key="技术参数.物理特性.完全不同名称", mode="override",
                                   target_path=TARGET, target_key=TARGET.casefold(), action="map"))
        db.commit()
    sheet = _generate(client, monkeypatch, [_proposal(evidence_refs=[f"path:{SOURCE}", "rule:deep-rule"])])
    assert sheet["items"]
    assert sheet["evidence_catalog"]["rule:deep-rule"]["target_path"] == TARGET
    assert _apply(client, sheet, [SOURCE]).status_code == 200


def test_all_pending_paths_beyond_first_batch_are_considered(review_client, monkeypatch):
    client, _, _ = review_client
    from features.field_review import codex_app_server_client
    review = load_mapping_review(TASK_ID)
    prototype = review["new_paths"][0]
    review["new_paths"] = []
    for index in range(81):
        row = deepcopy(prototype)
        row["source_path"] = row["assignment_key"] = f"技术参数.物理特性.批量字段{index}"
        review["new_paths"].append(row)
    mapping_review_v5_path(TASK_ID).write_text(json.dumps(review, ensure_ascii=False), encoding="utf-8")
    seen = []

    def skip_uncertain(context, **kwargs):
        seen.extend(item["assignment_key"] for item in context["pending_paths"])
        assert 0 < kwargs["timeout"] <= 240
        return {"items": []}

    monkeypatch.setattr(codex_app_server_client, "generate_recommendations", skip_uncertain)
    response = client.post(f"/api/tasks/{TASK_ID}/mapping-review/ai-recommendations/generate")
    assert response.status_code == 200, response.text
    sheet = response.json()
    assert len(seen) == len(set(seen)) == 81
    assert sheet["considered_path_count"] == sheet["pending_path_count"] == 81
    assert sheet["batch_count"] == 2 and sheet["skipped_path_count"] == 81


def test_evidence_from_other_minor_category_cannot_support_task_recommendation(review_client, monkeypatch):
    client, _, session_factory = review_client
    from schemas.task import DetailSkuCategoryDecision, DetailSkuParameter
    with session_factory() as db:
        db.add(DetailSkuCategoryDecision(sku="OTHER-CATEGORY-SKU", major_category="光模块",
                                        minor_category="千兆", origin="manual"))
        db.add(DetailSkuParameter(id="other-evidence", sku="OTHER-CATEGORY-SKU", position=1,
                                 source_path=SOURCE, parameter_value="large size",
                                 source_task_id="old-task", source_completed_at=datetime.now()))
        db.commit()
    sheet = _generate(client, monkeypatch, [_proposal(evidence_refs=[f"path:{SOURCE}", "evidence:other-evidence"])])
    assert sheet["items"] == []
    assert not load_mapping_review(TASK_ID)["draft"]["assignments"]


def test_fixed_category_exception_cannot_be_discarded(review_client, monkeypatch):
    client, _, _ = review_client
    path = mapping_review_v5_path(TASK_ID)
    review = load_mapping_review(TASK_ID)
    next(row for row in review["new_paths"] if row["source_path"] == SOURCE)["category_scope"] = {
        "major": "光模块", "minor": "百兆",
    }
    path.write_text(json.dumps(review, ensure_ascii=False), encoding="utf-8")
    suggestion = _proposal(target="")
    suggestion["action"] = "discard"
    sheet = _generate(client, monkeypatch, [suggestion])
    assert sheet["items"] == []


def test_mcp_reads_markdown_before_image_without_arbitrary_file_or_url_access(monkeypatch):
    import base64
    from features.field_review.codex_readonly_mcp import ReadonlyMcpServer
    server = ReadonlyMcpServer(TASK_ID, "http://127.0.0.1:8001")
    calls = []

    def read(path, params=None, **kwargs):
        calls.append((path, kwargs))
        return (("\ufeff# 原始产品尺寸\n10×20 mm".encode("utf-8"), "text/markdown")
                if path.endswith("/markdown") else (b"image-bytes", "image/png"))

    monkeypatch.setattr(server, "_read", read)
    markdown = server.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
        "name": "get_evidence_markdown", "arguments": {"evidence_id": "evidence-1"},
    }})
    assert markdown["result"]["structuredContent"]["text"] == "# 原始产品尺寸\n10×20 mm"
    image = server.handle({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {
        "name": "get_evidence_image", "arguments": {"evidence_id": "evidence-1"},
    }})
    block = image["result"]["content"][1]
    assert block["type"] == "image" and block["mimeType"] == "image/png"
    assert base64.b64decode(block["data"]) == b"image-bytes"
    assert [call[0] for call in calls] == [
        "/api/field-mapping-groups/evidence/evidence-1/markdown",
        "/api/field-mapping-groups/evidence/evidence-1/image",
    ]
    assert [call[1]["max_bytes"] for call in calls] == [1024 * 1024, 25 * 1024 * 1024]
    for arguments in [{"evidence_id": "../tasks.db"}, {"evidence_id": "https://example.com/image"},
                      {"evidence_id": "evidence-1", "url": "http://localhost:8001/write"}]:
        result = server.handle({"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {
            "name": "get_evidence_image", "arguments": arguments,
        }})
        assert result["result"]["isError"]
    assert len(calls) == 2
    monkeypatch.setattr(server, "_read", lambda *args, **kwargs: (b"<script/>", "text/html"))
    result = server.handle({"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {
        "name": "get_evidence_image", "arguments": {"evidence_id": "evidence-1"},
    }})
    assert result["result"]["isError"]


def test_context_byte_limit_splits_paths_with_correct_coverage_counts(review_client, monkeypatch):
    client, _, session_factory = review_client
    from features.field_review import ai_mapping_recommendation_service as service, codex_app_server_client
    with session_factory() as db:
        context = service._context(db, TASK_ID, load_mapping_review(TASK_ID), 0)
    assert len(context["pending_paths"]) == 2
    size = len(json.dumps(context, ensure_ascii=False).encode("utf-8"))
    monkeypatch.setattr(service, "MAX_CONTEXT_BYTES", size - 150)
    seen = []

    def skip(context, **kwargs):
        assert len(context["pending_paths"]) == 1
        seen.append(context["pending_paths"][0]["assignment_key"])
        active = {row["assignment_key"] for row in context["pending_paths"]}
        assert all(ref.removeprefix("path:") in active for ref in context["evidence_catalog"] if ref.startswith("path:"))
        return {"items": []}

    monkeypatch.setattr(codex_app_server_client, "generate_recommendations", skip)
    response = client.post(f"/api/tasks/{TASK_ID}/mapping-review/ai-recommendations/generate")
    assert response.status_code == 200, response.text
    assert set(seen) == {SOURCE, OTHER_SOURCE}
    assert response.json()["batch_count"] == 2
    assert response.json()["considered_path_count"] == 2


@pytest.mark.parametrize("scenario", [
    "ready", "rpc_before_ack", "bad_json", "empty_catalog", "null_model",
    "tools_missing", "no_queries", "failed_queries", "foreign_server", "query_error", "extra_server",
])
def test_codex_isolated_config_uses_own_catalog_and_exposes_only_readonly_tools(tmp_path, monkeypatch, scenario):
    from pathlib import Path
    from queue import Queue
    from types import SimpleNamespace
    import tomllib
    from features.field_review import codex_app_server_client as codex
    from features.field_review.codex_readonly_mcp import TOOLS

    cache = {"models": [{"slug": "model-one", "apply_patch_tool_type": "freeform", "shell_type": "local"},
                         {"slug": "model-two", "experimental_supported_tools": ["write"]}]}
    if scenario == "bad_json":
        cache = "not-json"
    elif scenario == "empty_catalog":
        cache = {"models": []}
    elif scenario == "null_model":
        cache = {"models": [None]}

    source_home = tmp_path / "user-home"
    source_home.mkdir()
    source_home.joinpath("auth.json").write_text('{"fake_test_login":true}', encoding="utf-8")
    source_home.joinpath("models_cache.json").write_text("desktop-schema-must-not-be-copied", encoding="utf-8")
    source_home.joinpath("config.toml").write_text('[mcp_servers.write_service]\ncommand="write"', encoding="utf-8")
    monkeypatch.setenv("CODEX_HOME", str(source_home))
    monkeypatch.setenv("CODEX_FIELD_REVIEW_API_BASE_URL", "http://127.0.0.1:8001")
    inbox = Queue()
    methods = []

    def launch(command, **options):
        isolated_home = Path(options["env"]["CODEX_HOME"])
        config = tomllib.loads(isolated_home.joinpath("config.toml").read_text(encoding="utf-8"))
        assert set(config["mcp_servers"]) == {"field_review_readonly"}
        assert "--task-id" in config["mcp_servers"]["field_review_readonly"]["args"]
        assert TASK_ID in config["mcp_servers"]["field_review_readonly"]["args"]
        assert not config["features"]["shell_tool"] and not config["features"]["plugins"]
        assert config["web_search"] == "disabled"
        assert config["mcp_servers"]["field_review_readonly"]["env"]["PYTHONIOENCODING"] == "utf-8"
        assert not isolated_home.joinpath("models_cache.json").exists()
        assert isolated_home.joinpath("auth.json").is_file()

        def write(line):
            request = json.loads(line)
            method = request["method"]
            methods.append(method)
            if "id" not in request:
                return
            if method == "model/list":
                raw = cache if isinstance(cache, str) else json.dumps(cache)
                isolated_home.joinpath("models_cache.json").write_text(raw, encoding="utf-8")
            if method == "thread/start":
                params = request["params"]
                assert params["sandbox"] == "read-only" and params["approvalPolicy"] == "never"
                catalog = json.loads(Path(params["config"]["model_catalog_json"]).read_text(encoding="utf-8"))
                assert len(catalog["models"]) == 2
                for model in catalog["models"]:
                    assert model["apply_patch_tool_type"] is None and model["shell_type"] == "disabled"
                    assert not model["supports_search_tool"] and model["experimental_supported_tools"] == []
                    assert model["node_repl_disabled"]
            result = {"thread": {"id": "test-thread"}}
            if method == "mcpServerStatus/list":
                assert request["params"]["threadId"] == "test-thread"
                tools = {f"mcp__field_review_readonly__{tool['name']}": {"name": tool["name"]} for tool in TOOLS}
                if scenario == "tools_missing":
                    tools.pop(next(iter(tools)))
                result = {"data": [{"name": "field_review_readonly", "tools": tools}]}
                if scenario == "extra_server":
                    result["data"].append({"name": "write_service", "tools": {"write": {"name": "write"}}})
            query_messages = [{"method": "item/completed", "params": {"item": {
                "type": "mcpToolCall", "status": "completed",
                "server": "other_server" if scenario == "foreign_server" else "field_review_readonly",
                "tool": tool, "result": {"isError": scenario == "failed_queries"},
                "error": {"message": "tool query failed"} if scenario == "query_error" else None,
            }}} for tool in ("get_task_context", "search_field_inventory")]
            if method == "turn/start" and scenario == "rpc_before_ack":
                for message in query_messages:
                    inbox.put(message)
            inbox.put({"id": request["id"], "result": result})
            if method == "turn/start":
                if scenario not in {"no_queries", "rpc_before_ack"}:
                    for message in query_messages:
                        inbox.put(message)
                inbox.put({"method": "item/completed", "params": {"item": {
                    "type": "agentMessage", "text": '{"items":[]}',
                }}})
                inbox.put({"method": "turn/completed", "params": {"turn": {"status": "completed"}}})

        return SimpleNamespace(stdin=SimpleNamespace(write=write, flush=lambda: None), stdout=object(),
                               poll=lambda: 0, terminate=lambda: None, wait=lambda **kwargs: 0)

    monkeypatch.setattr(codex, "_command", lambda: ["fake-codex"])
    monkeypatch.setattr(codex.subprocess, "Popen", launch)
    monkeypatch.setattr(codex, "Queue", lambda: inbox)
    monkeypatch.setattr(codex, "Thread", lambda **kwargs: SimpleNamespace(start=lambda: None))
    if scenario in {"ready", "rpc_before_ack"}:
        result = codex.generate_recommendations({"task_id": TASK_ID}, timeout=5)
        assert result["items"] == []
        assert set(result["query_tools_used"]) == {"get_task_context", "search_field_inventory"}
        assert methods.index("model/list") < methods.index("thread/start") < methods.index("turn/start")
        assert methods.index("mcpServerStatus/list") < methods.index("turn/start")
    elif scenario in {"no_queries", "failed_queries", "foreign_server", "query_error"}:
        result = codex.generate_recommendations({"task_id": TASK_ID}, timeout=5)
        assert result["items"] == []
        assert result["query_tools_used"] == []
    elif scenario == "extra_server":
        with pytest.raises(codex.CodexRecommendationError, match="非授权 MCP"):
            codex.generate_recommendations({"task_id": TASK_ID}, timeout=5)
        assert "turn/start" not in methods
    elif scenario == "tools_missing":
        with pytest.raises(codex.CodexRecommendationError, match="只读证据工具未就绪"):
            codex.generate_recommendations({"task_id": TASK_ID}, timeout=5)
        assert "turn/start" not in methods
    else:
        with pytest.raises(codex.CodexRecommendationError, match="未生成可用模型目录"):
            codex.generate_recommendations({"task_id": TASK_ID}, timeout=5)
        assert "thread/start" not in methods and "turn/start" not in methods
