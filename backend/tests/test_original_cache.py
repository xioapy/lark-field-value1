import hashlib
import json
from types import SimpleNamespace

import pytest

from features.product_detail import original_cache_service as cache
from features.product_detail.source_structure_service import _signature


@pytest.mark.parametrize("change", ["none", "sku", "path", "catalog", "file", "table", "record", "outside"])
def test_backfilled_original_is_bound_to_scope_record_catalog_and_content(tmp_path, monkeypatch, change):
    monkeypatch.setattr(cache.settings, "TASKS_DIR", tmp_path / "tasks")
    source = cache.settings.TASKS_DIR / "source-task/image/100.jpg"
    source.parent.mkdir(parents=True); source.write_bytes(b"source-image")
    record = {"base_token": "base", "table_id": "table", "record_id": "r1", "sku": "100", "image_path": "current-directory"}
    rows = [SimpleNamespace(source_task_id="task1", source_path="P.S.N", parameter_value="v", position=1)]
    item = {"sku": "100", "image_path": "current-directory", "catalog_signature": _signature(rows),
            "source_path": str(source), "source_sha256": hashlib.sha256(source.read_bytes()).hexdigest()}
    if change == "outside":
        other = tmp_path / "outside.jpg"; other.write_bytes(source.read_bytes()); item["source_path"] = str(other)
    path = cache.original_index_path("base", "table"); path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"base_token": "base", "table_id": "table", "records": {"r1": item}}), encoding="utf-8")
    if change == "sku": record["sku"] = "200"
    if change == "path": record["image_path"] = "changed-directory"
    if change == "catalog": rows[0].source_task_id = "task2"
    if change == "file": source.write_bytes(b"changed")
    if change == "table": record["table_id"] = "other"
    if change == "record": record["record_id"] = "r2"
    assert cache.find_backfilled_original(record, rows) == (source.resolve() if change == "none" else None)


def test_backfilled_original_accepts_context_only_sku_but_rejects_new_catalog(tmp_path, monkeypatch):
    monkeypatch.setattr(cache.settings, "TASKS_DIR", tmp_path / "tasks")
    source = cache.settings.TASKS_DIR / "source.jpg"; source.parent.mkdir(); source.write_bytes(b"image")
    record = {"base_token": "base", "table_id": "table", "record_id": "r1", "sku": "100", "image_path": ""}
    path = cache.original_index_path("base", "table"); path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"base_token": "base", "table_id": "table", "records": {"r1": {
        "sku": "100", "image_path": "", "catalog_signature": _signature([]), "source_path": str(source),
        "source_sha256": hashlib.sha256(source.read_bytes()).hexdigest()}}}), encoding="utf-8")
    assert cache.find_backfilled_original(record, []) == source.resolve()
    rows = [SimpleNamespace(source_task_id="new", source_path="P.S.N", parameter_value="v", position=1)]
    assert cache.find_backfilled_original(record, rows) is None
