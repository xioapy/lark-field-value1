"""Independent isolated checks for global proposals and approval intent."""

from datetime import datetime, timezone
import sqlite3
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from config import settings
from database import Base, get_db
from features.field_review import global_ai_review_service as service
from features.field_review.similarity_group_service import MappingVersionConflict
from schemas.task import CategoryMappingRule, DetailSkuCategoryDecision, DetailSkuParameter, MappingVersion
from seed_stage3_review_demo import seed_rules


def _snapshot(path):
    with sqlite3.connect(path) as connection:
        names = [name for (name,) in connection.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name")]
        return {name: connection.execute(f'SELECT * FROM "{name}" ORDER BY rowid').fetchall() for name in names}


@pytest.fixture
def fixture(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "DATA_DIR", tmp_path)
    monkeypatch.setattr(settings, "TASKS_DIR", tmp_path / "tasks")
    service._active.clear()
    path = tmp_path / "tasks.db"
    engine = create_engine(f"sqlite:///{path}", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine)
    with factory() as db:
        samples = seed_rules(db)
    yield factory, samples, path
    service._active.clear()
    engine.dispose()


def _proposal(samples, label, action="migrate", scope="persistent", target="", major="", minor=""):
    source = samples[label]
    source_id = ("group:" + source["group_id"] if "group_id" in source else "rule:" + source["rule_id"])
    target_id = ""
    if target:
        row = samples[target]
        target_id = ("group:" + row["group_id"] if "group_id" in row else "rule:" + row["rule_id"])
    return {"source_id": source_id, "action": action, "target_scope": scope,
            "major_category": major, "minor_category": minor, "target_id": target_id,
            "reason": "核对原路径、分类与相同示例值后提出建议，待人工确认",
            "evidence_refs": [source_id, *([target_id] if target_id else []),
                              *["evidence:" + evidence_id for evidence_id in source["evidence_ids"]]],
            "confidence": 0.85}


def _proposals(samples):
    items = [
        _proposal(samples, "persistent-migration"),
        _proposal(samples, "major-migration", scope="major", major="光模块"),
        _proposal(samples, "minor-migration", scope="minor", major="光端机", minor="综合业务"),
    ]
    for label, target, scope in [
        ("global-merge-a", "global-merge-b", "global"),
        ("persistent-merge-a", "persistent-merge-b", "persistent"),
        ("major-merge-0", "major-merge-1", "major"),
        ("minor-merge-0", "minor-merge-1", "minor"),
    ]:
        items.append(_proposal(samples, label, "merge", scope, target))
    return items


def _scan(factory, proposals):
    with factory() as db:
        job = service.create_scan(db, source_ip="10.0.0.7")
    service.run_scan(job["id"], session_factory=factory,
                     generator=lambda context, **kwargs: {"items": [item for item in proposals if item["source_id"] in
                         {subject["source_id"] for subject in context["scan_subjects"]}]})
    return service.get_scan(job["id"], limit=200)


def test_global_scope_migrations_merges_and_evidence_gaps_never_write_rules(fixture):
    factory, samples, path = fixture
    before = _snapshot(path)
    job = _scan(factory, _proposals(samples))
    assert job["status"] == "completed" and job["total"] == 13
    assert job["progress"]["processed_subjects"] == 13
    pending = [item for item in job["items"] if item["status"] == "pending"]
    assert len(pending) == 7
    assert {item["target_scope"] for item in pending} == {"persistent", "global", "major", "minor"}
    uncertain = {item["source_id"] for item in job["items"] if item["status"] == "needs_evidence"}
    assert "group:" + samples["unknown-category"]["group_id"] in uncertain
    assert "group:" + samples["no-evidence"]["group_id"] in uncertain
    assert _snapshot(path) == before
    with factory() as db:
        preview = service.preview_selection(db, job["id"], expected_version=job["base_version"],
                                            item_ids=[item["id"] for item in pending])
        assert preview["valid"], preview
        assert not preview["feishu_preflight_completed"]
        approved = service.approve_selection(db, job["id"], expected_version=job["base_version"],
                                             item_ids=[item["id"] for item in pending], source_ip="10.0.0.8")
    assert approved["execution_state"] == "approved_pending_execution"
    assert approved["rules_updated"] is approved["feishu_updated"] is False
    assert _snapshot(path) == before
    stored = service.get_scan(job["id"])
    assert stored["approved_count"] == 7
    assert stored["audit"][-1]["source_ip"] == "10.0.0.8"


def test_insufficient_unknown_and_unrelated_evidence_cannot_be_approved(fixture):
    factory, samples, _ = fixture
    invalid = [_proposal(samples, "no-evidence"), _proposal(samples, "unknown-category")]
    proposal = _proposal(samples, "persistent-migration")
    proposal["evidence_refs"].append("evidence:" + samples["global-merge-a"]["evidence_ids"][0])
    invalid.append(proposal)
    job = _scan(factory, invalid)
    assert all(item["status"] == "needs_evidence" for item in job["items"])
    with factory() as db, pytest.raises(ValueError, match="证据不足"):
        service.approve_selection(db, job["id"], expected_version=job["base_version"], item_ids=[job["items"][0]["id"]])


def test_stale_version_blocks_preview_approval_and_retry(fixture):
    factory, samples, _ = fixture
    job = _scan(factory, [_proposal(samples, "persistent-migration")])
    item = next(item for item in job["items"] if item["status"] == "pending")
    with factory() as db:
        db.add(MappingVersion(version=job["base_version"] + 1, action="other", summary_json="{}"))
        db.commit()
    for method in (service.preview_selection, service.approve_selection, service.impact_skus):
        with factory() as db, pytest.raises(MappingVersionConflict):
            method(db, job["id"], expected_version=job["base_version"], item_ids=[item["id"]])


def test_merge_chain_conflict_blocks_combined_selection(fixture):
    factory, samples, _ = fixture
    a = _proposal(samples, "global-merge-a", "merge", "global", "global-merge-b")
    b = _proposal(samples, "global-merge-b", "merge", "global", "global-merge-a")
    job = _scan(factory, [a, b])
    items = [item["id"] for item in job["items"] if item["status"] == "pending"]
    assert len(items) == 2
    with factory() as db, pytest.raises(ValueError, match="整合链或循环"):
        service.approve_selection(db, job["id"], expected_version=job["base_version"], item_ids=items)


def test_failed_batch_retry_resumes_without_duplicates(fixture, monkeypatch):
    factory, samples, _ = fixture
    monkeypatch.setattr(service, "MAX_BATCH_SUBJECTS", 2)
    calls = []
    def flaky(context, **kwargs):
        ids = [subject["source_id"] for subject in context["scan_subjects"]]
        calls.append(ids)
        if len(calls) == 2:
            raise RuntimeError("temporary model failure")
        return {"items": []}
    with factory() as db:
        created = service.create_scan(db)
    service.run_scan(created["id"], session_factory=factory, generator=flaky)
    failed = service.get_scan(created["id"])
    assert failed["status"] == "failed" and failed["progress"]["completed_batches"] == 1
    assert len(failed["items"]) == 2
    with factory() as db:
        service.retry_scan(db, failed["id"], source_ip="10.0.0.9")
    service.run_scan(failed["id"], session_factory=factory, generator=flaky)
    finished = service.get_scan(failed["id"])
    assert finished["status"] == "completed" and len(finished["items"]) == 13
    assert len({item["id"] for item in finished["items"]}) == 13
    assert calls.count(calls[0]) == 1
    assert calls[1] == calls[2]


def test_approval_persistence_failure_can_retry_and_is_idempotent(fixture, monkeypatch):
    factory, samples, path = fixture
    job = _scan(factory, [_proposal(samples, "persistent-migration")])
    item_id = next(item["id"] for item in job["items"] if item["status"] == "pending")
    before = _snapshot(path)
    original = service._write
    monkeypatch.setattr(service, "_write", lambda job: (_ for _ in ()).throw(OSError("disk unavailable")))
    with factory() as db, pytest.raises(OSError):
        service.approve_selection(db, job["id"], expected_version=job["base_version"], item_ids=[item_id])
    assert service.get_scan(job["id"])["approved_count"] == 0
    monkeypatch.setattr(service, "_write", original)
    for _ in range(2):
        with factory() as db:
            service.approve_selection(db, job["id"], expected_version=job["base_version"], item_ids=[item_id])
    assert len([entry for entry in service.get_scan(job["id"])["audit"] if entry["action"] == "approve_pending_execution"]) == 1
    assert _snapshot(path) == before


@pytest.mark.parametrize("mode", ["disabled", "override"])
def test_category_migration_cannot_overwrite_existing_manual_exception(fixture, mode):
    factory, samples, path = fixture
    sample = samples["minor-migration"]
    with factory() as db:
        db.add(CategoryMappingRule(id="manual-exception", major_category="光端机", minor_category="综合业务",
                                   scope_level="minor", source_path=sample["source_path"], source_key=sample["source_path"].casefold(),
                                   mode=mode, action="map", target_path="演练技术参数.其他.人工标准", target_key="演练技术参数.其他.人工标准"))
        db.commit()
    job = _scan(factory, [_proposal(samples, "minor-migration", scope="minor", major="光端机", minor="综合业务")])
    item = next(item for item in job["items"] if item["status"] == "pending")
    before = _snapshot(path)
    with factory() as db:
        preview = service.preview_selection(db, job["id"], expected_version=job["base_version"], item_ids=[item["id"]])
        assert not preview["valid"] and preview["conflicts"]
        with pytest.raises(ValueError):
            service.approve_selection(db, job["id"], expected_version=job["base_version"], item_ids=[item["id"]])
    assert _snapshot(path) == before


def test_separately_approved_merge_cycle_is_blocked(fixture):
    factory, samples, _ = fixture
    job = _scan(factory, [_proposal(samples, "global-merge-a", "merge", "global", "global-merge-b"),
                          _proposal(samples, "global-merge-b", "merge", "global", "global-merge-a")])
    items = [item["id"] for item in job["items"] if item["status"] == "pending"]
    with factory() as db:
        service.approve_selection(db, job["id"], expected_version=job["base_version"], item_ids=items[:1])
    with factory() as db, pytest.raises(ValueError, match="整合链或循环"):
        service.approve_selection(db, job["id"], expected_version=job["base_version"], item_ids=items[1:])
    assert service.get_scan(job["id"])["approved_count"] == 1


def test_restarted_queued_scan_is_retryable_and_keeps_snapshot(fixture):
    factory, _, _ = fixture
    with factory() as db:
        job = service.create_scan(db)
    service._active.clear()
    interrupted = service.get_scan(job["id"])
    assert interrupted["status"] == "failed" and "重启" in interrupted["error"]
    with factory() as db:
        service.retry_scan(db, job["id"])
    service.run_scan(job["id"], session_factory=factory, generator=lambda context, **kwargs: {"items": []})
    assert service.get_scan(job["id"])["status"] == "completed"


def test_global_mcp_has_no_task_context_or_write_tools(monkeypatch):
    from features.field_review.codex_readonly_mcp import ReadonlyMcpServer
    server = ReadonlyMcpServer("", "http://127.0.0.1:8001", global_mode=True)
    assert server.task_id == ""
    names = {tool["name"] for tool in server.tools}
    assert names == {"get_group_history", "search_field_inventory", "get_field_evidence", "get_effective_mapping",
                     "get_evidence_markdown", "get_evidence_image", "get_approved_history", "get_history_coverage"}
    assert all(tool["annotations"]["readOnlyHint"] for tool in server.tools)
    calls = []
    monkeypatch.setattr(server, "_get", lambda path, params: calls.append((path, params)) or {"items": []})
    server.call("get_group_history", {"subject_id": "group:demo", "cursor": "2", "limit": 1})
    assert calls[0][0] == "/api/global-ai-review/query/history"
    assert calls[0][1] == {"subject_id": "group:demo", "cursor": "2", "limit": 1}
    for name in ("get_task_context", "approve_scan", "write_rules", "save_draft"):
        result = server.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": {}}})
        assert "error" in result
    assert len(calls) == 1


def test_http_paging_approval_intent_impact_and_peer_access_control(fixture, monkeypatch):
    factory, samples, path = fixture
    from api.global_ai_review import router
    app = FastAPI()
    app.include_router(router)
    def override_db():
        with factory() as db:
            yield db
    app.dependency_overrides[get_db] = override_db
    job = _scan(factory, _proposals(samples))
    before = _snapshot(path)
    with TestClient(app, client=("127.0.0.1", 12345)) as client:
        first = client.get(f"/api/global-ai-review/scans/{job['id']}", params={"limit": 1})
        assert first.status_code == 200 and len(first.json()["items"]) == 1 and first.json()["next_cursor"]
        scoped = client.get(f"/api/global-ai-review/scans/{job['id']}", params={"scope": "persistent"})
        assert scoped.status_code == 200
        assert all(item["target_scope"] == "persistent" or item["source_scope"] == "persistent" for item in scoped.json()["items"])
        item = next(item for item in job["items"] if item["action"] == "merge" and item["source_scope"] == "global")
        body = {"expected_version": job["base_version"], "item_ids": [item["id"]]}
        preview = client.post(f"/api/global-ai-review/scans/{job['id']}/preview", json=body)
        assert preview.status_code == 200 and preview.json()["valid"]
        impact = client.get(f"/api/global-ai-review/scans/{job['id']}/impact-skus", params={
            "expected_version": job["base_version"], "item_ids": item["id"], "limit": 1})
        assert impact.status_code == 200 and impact.json()["total"] >= 1
        approve = client.post(f"/api/global-ai-review/scans/{job['id']}/approve", json=body)
        assert approve.status_code == 200 and approve.json()["rules_updated"] is False
        assert client.post(f"/api/global-ai-review/scans/{job['id']}/approve", json={**body, "item_ids": [item["id"], item["id"]]}).status_code == 400
        assert client.get("/api/global-ai-review/schedule").json()["timezone"] == "Asia/Shanghai"
    with TestClient(app, client=("8.8.8.8", 12345)) as client:
        denied = client.post(f"/api/global-ai-review/scans/{job['id']}/approve", json=body,
                             headers={"X-Forwarded-For": "127.0.0.1"})
        assert denied.status_code == 403
    assert _snapshot(path) == before


def test_category_evidence_with_same_path_in_other_minor_is_rejected(fixture):
    factory, samples, _ = fixture
    source = samples["minor-merge-0"]
    with factory() as db:
        db.add(DetailSkuCategoryDecision(sku="OTHER-MINOR", major_category="光端机", minor_category="数字视频", origin="manual"))
        db.add(DetailSkuParameter(id="wrong-category-evidence", sku="OTHER-MINOR", position=0,
                                 source_path=source["source_path"], parameter_value="12 V DC",
                                 source_task_id="demo-other", source_completed_at=datetime.now()))
        db.commit()
    proposal = _proposal(samples, "minor-merge-0", "merge", "minor", "minor-merge-1")
    proposal["evidence_refs"].append("evidence:wrong-category-evidence")
    job = _scan(factory, [proposal])
    item = next(item for item in job["items"] if item["source_id"] == proposal["source_id"])
    assert item["status"] == "needs_evidence" and "分类范围" in item["reason"]


def test_merge_target_without_complete_canonical_evidence_is_rejected(fixture):
    factory, samples, _ = fixture
    target = samples["global-merge-b"]
    with factory() as db:
        db.query(DetailSkuParameter).filter_by(source_path=target["target_path"]).delete()
        db.commit()
    proposal = _proposal(samples, "global-merge-a", "merge", "global", "global-merge-b")
    job = _scan(factory, [proposal])
    item = next(item for item in job["items"] if item["source_id"] == proposal["source_id"])
    assert item["status"] == "needs_evidence" and "完整" in item["reason"]


@pytest.mark.parametrize("separate_jobs", [False, True])
def test_distinct_source_ids_writing_same_category_path_cannot_be_approved_together(fixture, separate_jobs):
    factory, samples, _ = fixture
    sample = samples["minor-migration"]
    samples["overlap-rule"] = {"rule_id": "overlap-rule", "source_path": sample["source_path"],
                                "target_path": sample["target_path"], "evidence_ids": sample["evidence_ids"][:1]}
    with factory() as db:
        db.add(CategoryMappingRule(id="overlap-rule", major_category="光端机", minor_category="综合业务",
                                   scope_level="minor", source_path=sample["source_path"], source_key=sample["source_path"].casefold(),
                                   target_path=sample["target_path"], target_key=sample["target_path"].casefold(), mode="override", action="map"))
        db.commit()
    migration = _proposal(samples, "minor-migration", scope="minor", major="光端机", minor="综合业务")
    merge = _proposal(samples, "overlap-rule", "merge", "minor", "minor-merge-1")
    first = _scan(factory, [migration] if separate_jobs else [migration, merge])
    first_item = next(item for item in first["items"] if item["source_id"] == migration["source_id"])
    assert first_item["status"] == "pending"
    with factory() as db:
        service.approve_selection(db, first["id"], expected_version=first["base_version"], item_ids=[first_item["id"]])
    second = _scan(factory, [merge]) if separate_jobs else first
    second_item = next(item for item in second["items"] if item["source_id"] == merge["source_id"])
    assert second_item["status"] == "pending", second_item
    with factory() as db, pytest.raises(ValueError):
        service.approve_selection(db, second["id"], expected_version=second["base_version"], item_ids=[second_item["id"]])
    assert service.get_scan(first["id"])["approved_count"] == 1


@pytest.mark.parametrize("changed", ["value", "category"])
def test_evidence_drift_blocks_approval_without_mapping_version_change(fixture, changed):
    factory, samples, _ = fixture
    job = _scan(factory, [_proposal(samples, "persistent-migration")])
    item = next(item for item in job["items"] if item["status"] == "pending")
    with factory() as db:
        evidence = db.get(DetailSkuParameter, samples["persistent-migration"]["evidence_ids"][0])
        if changed == "value":
            evidence.parameter_value = "数据已变为0～40 ℃"
        else:
            db.get(DetailSkuCategoryDecision, evidence.sku).minor_category = "分类变更"
        db.commit()
    for method in (service.preview_selection, service.approve_selection):
        with factory() as db, pytest.raises(MappingVersionConflict, match="证据或 SKU 分类已变化"):
            method(db, job["id"], expected_version=job["base_version"], item_ids=[item["id"]])


def test_version_change_during_generation_stops_batch_and_blocks_retry(fixture):
    factory, _, _ = fixture
    def change_version(context, **kwargs):
        with factory() as db:
            db.add(MappingVersion(version=context["base_version"] + 1, action="changed", summary_json="{}"))
            db.commit()
        return {"items": []}
    with factory() as db:
        created = service.create_scan(db)
    service.run_scan(created["id"], session_factory=factory, generator=change_version)
    failed = service.get_scan(created["id"])
    assert failed["status"] == "failed" and failed["progress"]["completed_batches"] == 0
    assert not failed["items"]
    with factory() as db, pytest.raises(MappingVersionConflict):
        service.retry_scan(db, created["id"])


@pytest.mark.parametrize("changed", ["value", "category"])
def test_approval_rechecks_evidence_after_preview_releases_writer_lock(fixture, monkeypatch, changed):
    factory, samples, _ = fixture
    job = _scan(factory, [_proposal(samples, "persistent-migration")])
    item = next(item for item in job["items"] if item["status"] == "pending")
    preview = service.preview_selection
    def change_after_preview(*args, **kwargs):
        result = preview(*args, **kwargs)
        assert result["valid"]
        with factory() as writer:
            evidence = writer.get(DetailSkuParameter, samples["persistent-migration"]["evidence_ids"][0])
            if changed == "value":
                evidence.parameter_value = "another reviewer changed value after preview"
            else:
                writer.get(DetailSkuCategoryDecision, evidence.sku).minor_category = "审批窗口分类变更"
            writer.commit()
        return result
    monkeypatch.setattr(service, "preview_selection", change_after_preview)
    with factory() as db, pytest.raises(MappingVersionConflict, match="证据或 SKU 分类已变化"):
        service.approve_selection(db, job["id"], expected_version=job["base_version"], item_ids=[item["id"]])
    assert service.get_scan(job["id"])["approved_count"] == 0


def test_review_filters_run_before_pagination_and_counts_stay_at_scope_total(fixture):
    factory, samples, _ = fixture
    job = _scan(factory, _proposals(samples))
    expected = [item for item in job["items"] if item["status"] == "pending" and item["action"] == "merge"]
    assert len(expected) == 4
    page = service.get_scan(job["id"], view="pending", action="merge", cursor="1", limit=1)
    assert page["total"] == 4
    assert [item["id"] for item in page["items"]] == [expected[1]["id"]]
    assert page["next_cursor"] == "2"
    assert page["counts"] == {"pending": 7, "approved": 0, "insufficient": 6, "migrate": 3, "merge": 4, "split": 0}
    scoped = service.get_scan(job["id"], scope="persistent", view="pending", action="merge", limit=1)
    assert scoped["total"] == 1 and len(scoped["items"]) == 1
    assert scoped["counts"] == {"pending": 1, "approved": 0, "insufficient": 1, "migrate": 0, "merge": 1, "split": 0}


def test_approval_updates_view_counts_and_searches_original_paths_targets_categories(fixture):
    factory, samples, _ = fixture
    job = _scan(factory, _proposals(samples))
    approved = next(item for item in job["items"] if item["source_id"] == "group:" + samples["persistent-migration"]["group_id"])
    with factory() as db:
        service.approve_selection(db, job["id"], expected_version=job["base_version"], item_ids=[approved["id"]])
    pending = service.get_scan(job["id"], view="pending", limit=200)
    assert pending["total"] == 6 and all(item["status"] == "pending" for item in pending["items"])
    assert approved["id"] not in {item["id"] for item in pending["items"]}
    assert pending["counts"]["approved"] == 1 and pending["counts"]["pending"] == 6
    approved_view = service.get_scan(job["id"], view="approved", limit=1)
    assert approved_view["total"] == 1 and approved_view["items"][0]["id"] == approved["id"]
    assert service.get_scan(job["id"], view="insufficient")["total"] == 6
    target_result = service.get_scan(job["id"], view="pending", q=samples["persistent-merge-b"]["target_path"])
    assert target_result["total"] == 1
    assert target_result["items"][0]["source_id"] == "group:" + samples["persistent-merge-a"]["group_id"]
    original_result = service.get_scan(job["id"], view="pending", q=samples["global-merge-a"]["source_path"])
    assert original_result["total"] == 1
    assert original_result["items"][0]["source_id"] == "group:" + samples["global-merge-a"]["group_id"]
    category_result = service.get_scan(job["id"], view="pending", q="综合业务", limit=200)
    assert len(category_result["items"]) >= 2
    assert all(item["minor_category"] == "综合业务" for item in category_result["items"])
    reason_result = service.get_scan(job["id"], view="pending", q="核对原路径", limit=1)
    assert reason_result["total"] == 6 and len(reason_result["items"]) == 1
    assert reason_result["counts"] == pending["counts"]


def test_http_default_all_is_compatible_and_invalid_review_filters_are_rejected(fixture):
    factory, samples, _ = fixture
    from api.global_ai_review import router
    app = FastAPI()
    app.include_router(router)
    job = _scan(factory, _proposals(samples))
    url = f"/api/global-ai-review/scans/{job['id']}"
    with TestClient(app, client=("127.0.0.1", 12345)) as client:
        default = client.get(url, params={"limit": 200})
        explicit_all = client.get(url, params={"limit": 200, "view": "all", "action": "all"})
        assert default.status_code == explicit_all.status_code == 200
        assert default.json() == explicit_all.json()
        assert default.json()["total"] == 13
        filtered = client.get(url, params={"view": "pending", "action": "migrate", "q": "光模块", "limit": 1})
        assert filtered.status_code == 200 and filtered.json()["total"] == 1
        assert filtered.json()["items"][0]["source_id"] == "group:" + samples["major-migration"]["group_id"]
        assert filtered.json()["counts"]["pending"] == 7
        for params in ({"view": "ready"}, {"action": "delete"}, {"scope": "unknown"}):
            assert client.get(url, params=params).status_code == 400
        assert client.get(url, params={"q": "x" * 201}).status_code == 422


def test_beijing_monday_two_am_scheduler_deduplicates_and_catches_up(fixture, monkeypatch):
    factory, _, path = fixture
    before = _snapshot(path)
    started = []
    monkeypatch.setattr(service, "Thread", lambda **kwargs: SimpleNamespace(start=lambda: started.append(kwargs)))
    assert service.scheduler_tick(datetime(2026, 10, 11, 17, 59, tzinfo=timezone.utc), session_factory=factory) is None
    job = service.scheduler_tick(datetime(2026, 10, 11, 18, 0, tzinfo=timezone.utc), session_factory=factory)
    assert job["week_key"] == "2026-10-12" and job["trigger"] == "weekly"
    service._active.clear()
    assert service.scheduler_tick(datetime(2026, 10, 13, 2, tzinfo=service.BEIJING), session_factory=factory) is None
    assert len(started) == 1
    second = service.scheduler_tick(datetime(2026, 10, 20, 8, tzinfo=service.BEIJING), session_factory=factory)
    assert second["week_key"] == "2026-10-19" and len(started) == 2
    assert _snapshot(path) == before
