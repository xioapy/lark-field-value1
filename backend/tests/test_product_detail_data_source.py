import sqlite3
import json
from types import SimpleNamespace

import pytest
from features.product_detail import data_source as source


def test_source_defaults_and_read_only_isolation(tmp_path, monkeypatch):
    monkeypatch.setattr(source, "MAIN_DATA", tmp_path)
    with sqlite3.connect(tmp_path / "tasks.db") as db:
        db.execute("create table marker(value text)")
        db.execute("insert into marker values ('main')")
    local = SimpleNamespace(info={})
    assert source.source_name({"request": {}}) == "test"
    with source.read_session(local, "test") as selected:
        assert selected is local
    with source.read_session(local, "main") as selected:
        assert source.tasks_dir() == tmp_path / "tasks"
        assert selected.connection().exec_driver_sql("select value from marker").scalar() == "main"
        with pytest.raises(Exception, match="readonly"):
            selected.connection().exec_driver_sql("delete from marker")
    assert source.tasks_dir() == source.settings.TASKS_DIR


def test_invalid_source_rejected():
    with pytest.raises(ValueError, match="无效数据来源"):
        with source.read_session(None, "other"):
            pass


def test_task_context_original_checks_directory_and_catalog_file(tmp_path, monkeypatch):
    from features.product_detail import batch_service as batch
    monkeypatch.setattr(source.settings, "TASKS_DIR", tmp_path)
    monkeypatch.setattr(source.settings, "DATA_DIR", tmp_path / "data")
    task = tmp_path / "review_task1"
    (task / "json").mkdir(parents=True)
    image = task / "image" / "sku_long.jpg"
    image.parent.mkdir()
    image.write_bytes(b"image")
    directory = r"\\192.168.1.240\images\sku"
    context = {"sku": "sku", "path": directory, "image_result": {"long_image_path": str(image)}}
    (task / "json" / "task1_sku_contexts.json").write_text(json.dumps({"all_contexts": [context]}))
    row = SimpleNamespace(source_file=str(image), source_task_id="task1")
    query = SimpleNamespace(filter=lambda *_: query, all=lambda: [row])
    db = SimpleNamespace(info={}, query=lambda *_: query)
    record = {"sku": "sku", "image_path": r"\\[192.168.1.240](http://192.168.1.240)\images\sku"}
    assert batch._cached_original(db, record) == image
    assert batch._cached_original(db, {**record, "image_path": directory + "-other"}) is None
    row.source_file = str(task / "other.jpg")
    # 目录迁移后目录索引可能仍是旧路径，已核对来源任务的上下文图片仍可复用。
    assert batch._cached_original(db, record) == image


@pytest.fixture
def named_source(tmp_path, monkeypatch):
    monkeypatch.setattr(source, "MAIN_DATA", tmp_path)
    monkeypatch.setattr(source.settings, "TASKS_DIR", tmp_path / "tasks")
    monkeypatch.setattr(source.settings, "DATA_DIR", tmp_path)
    root = tmp_path / "tasks" / "review_task1"
    (root / "json").mkdir(parents=True)
    (root / "image").mkdir()
    initial = root / "image" / "123_0001_long.jpg"
    manual = root / "image" / "123_0001_manual_long.jpg"
    from PIL import Image
    Image.new("RGB", (20, 40), "white").save(initial)
    Image.new("RGB", (20, 60), "blue").save(manual)
    record = {"sku": "123", "record_id": "rec1", "base_token": "base", "table_id": "table", "image_path": "folder"}
    context = {**record, "path": "folder", "image_stem": "123_0001", "image_result": {"long_image_path": str(initial)}}
    checkpoint = root / "json" / "task1_sku_contexts.json"
    checkpoint.write_text(json.dumps({"all_contexts": [context]}), encoding="utf-8")
    row = SimpleNamespace(source_file=str(initial), source_task_id="task1")
    query = SimpleNamespace(filter=lambda *_: query, all=lambda: [row])
    db = SimpleNamespace(info={"parameter_chart_source": "main"}, query=lambda *_: query)
    return db, record, context, root, initial, manual, row


@pytest.mark.parametrize("selected_source", ["main", "test"])
@pytest.mark.parametrize("rerun", [True, False])
def test_named_original_prefers_rerun_in_selected_source(named_source, monkeypatch, selected_source, rerun):
    from features.product_detail import batch_service as batch
    from features.parameter_extraction import source_originals
    db, record, _, _, initial, manual, _ = named_source
    monkeypatch.setattr(source_originals, "find_original", lambda *_: initial)
    if not rerun:
        manual.unlink()
    assert batch._cached_original(db, {**record, "data_source": selected_source}) == (manual if rerun else initial)


@pytest.mark.parametrize("changed", ["record_id", "sku", "table_id", "image_path"])
def test_latest_named_original_does_not_cross_record_or_directory(named_source, changed):
    from features.product_detail.original_cache_service import find_latest_task_original
    _, record, _, _, _, _, row = named_source
    assert find_latest_task_original({**record, changed: "other"}, [row]) is None


def test_scan_stem_wins_over_old_extraction_checkpoint(named_source):
    from features.product_detail.original_cache_service import find_latest_task_original
    _, record, context, root, _, _, row = named_source
    latest = root / "image" / "123_0042_manual_long.jpg"
    latest.write_bytes(b"new scan")
    (root / "json" / "image_scan.json").write_text(json.dumps({"contexts": [{**context, "image_stem": "123_0042"}]}))
    assert find_latest_task_original(record, [row]) == latest


def test_fill_chain_does_not_fall_back_to_unbound_source_task(named_source):
    from features.product_detail import batch_service as batch
    db, record, _, _, _, _, _ = named_source
    assert batch._cached_original(db, {**record, "data_source": "main", "fill_source_task_id": "other-chain"}) is None


def test_existing_batch_refreshes_overwritten_rerun_and_keeps_old_snapshot(named_source, tmp_path):
    from features.product_detail import batch_service as batch
    from PIL import Image
    db, record, _, _, initial, manual, _ = named_source
    old_copy = tmp_path / "old-copy.jpg"
    with Image.open(initial) as image:
        image.convert("RGB").save(old_copy, quality=95)
    record.update(original=str(old_copy), assets=[], warnings=[], extracted=True, manifest={"crops": []}, approved_revision=1)
    state = {"request": {"data_source": "main"}, "base_token": "base", "table_id": "table"}
    folder = batch._refresh_main_original(db, state, record, tmp_path / "batch")
    first = record["original"]
    assert Image.open(first).height == 60 and old_copy.is_file()
    assert record["original_source"]["path"] == str(manual)
    assert record["approved_revision"] is None and not record["extracted"]
    Image.new("RGB", (20, 80), "green").save(manual)
    batch._refresh_main_original(db, state, record, folder)
    assert Image.open(record["original"]).height == 80 and Image.open(first).height == 60


def test_same_source_only_records_provenance_without_discarding_crops(named_source, tmp_path):
    from features.product_detail import batch_service as batch
    from PIL import Image
    db, record, _, _, _, manual, _ = named_source
    old_copy = tmp_path / "old-copy.jpg"
    with Image.open(manual) as image:
        image.convert("RGB").save(old_copy, quality=95)
    record.update(original=str(old_copy), assets=[], warnings=[], extracted=True, approved_revision=1)
    state = {"request": {"data_source": "main"}, "base_token": "base", "table_id": "table"}
    batch._refresh_main_original(db, state, record, tmp_path)
    assert record["original"] == str(old_copy) and record["extracted"] and record["approved_revision"] == 1


def test_new_original_cannot_reuse_manual_decisions_on_old_coordinates(named_source, tmp_path):
    from features.product_detail import batch_service as batch
    db, record, _, _, initial, _, _ = named_source
    record.update(original=str(initial), assets=[{"origin": "extracted", "path": "old-crop", "manual": True}], warnings=[])
    state = {"request": {"data_source": "main"}, "base_token": "base", "table_id": "table"}
    with pytest.raises(ValueError, match="人工图片决定"):
        batch._refresh_main_original(db, state, record, tmp_path)
    assert record["original"] == str(initial) and record["assets"][0]["manual"]


def test_main_source_does_not_keep_test_snapshot_when_no_main_match(named_source, tmp_path):
    from features.product_detail import batch_service as batch
    db, record, _, _, initial, _, _ = named_source
    record.update(record_id="other", original=str(initial), original_source={"data_source": "test"})
    state = {"request": {"data_source": "main"}, "base_token": "base", "table_id": "table"}
    with pytest.raises(ValueError, match="不能沿用测试分支原图"):
        batch._refresh_main_original(db, state, record, tmp_path)


def test_main_original_lookup_never_searches_test_tasks(named_source, tmp_path, monkeypatch):
    import shutil
    from features.product_detail import batch_service as batch
    db, record, _, root, initial, _, _ = named_source
    main = tmp_path / "main"
    shutil.copytree(root, main / "tasks" / root.name)
    monkeypatch.setattr(source, "MAIN_DATA", main)
    expected = main / "tasks" / root.name / "image" / "123_0001_manual_long.jpg"
    assert batch._cached_original(db, {**record, "data_source": "main"}) == expected
    expected.unlink()
    assert batch._cached_original(db, {**record, "data_source": "main"}) == expected.with_name(initial.name)
