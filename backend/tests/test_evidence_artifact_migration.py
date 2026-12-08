"""Historical evidence files must migrate without guessing their owner or overwriting data."""

from datetime import datetime
import json
from pathlib import Path

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from config import settings
from database import Base
from features.field_review.ai_evidence_service import evidence_artifact_path
import features.field_review.evidence_artifact_migration as migration
from features.field_review.evidence_artifact_migration import migrate_artifacts
from schemas.task import DetailSkuParameter, Task


TASK_A = "11111111-1111-4111-8111-111111111111"
TASK_B = "22222222-2222-4222-8222-222222222222"


@pytest.fixture
def archive(tmp_path):
    tasks_root = tmp_path / "tasks"
    source_root = tmp_path / "historical"
    tasks_root.mkdir()
    source_root.mkdir()
    db_path = tmp_path / "tasks.db"
    engine = create_engine(f"sqlite:///{db_path}")
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine)()
    try:
        session.add(Task(id=TASK_A, name="百兆", status="completed"))
        session.commit()
    finally:
        session.close()
        engine.dispose()
    return db_path, tasks_root, source_root


def _row(db_path: Path, *, evidence_id: str, task_id: str, image: Path | str) -> None:
    engine = create_engine(f"sqlite:///{db_path}")
    with sessionmaker(bind=engine)() as db:
        db.add(DetailSkuParameter(
            id=evidence_id, sku=evidence_id, position=0,
            source_path="技术参数.物理特性.产品尺寸", parameter_value="12 mm",
            source_task_id=task_id, source_file=str(image),
            source_completed_at=datetime(2026, 1, 1),
        ))
        db.commit()
    engine.dispose()


def _source_path(db_path: Path, evidence_id: str) -> str:
    engine = create_engine(f"sqlite:///{db_path}")
    with sessionmaker(bind=engine)() as db:
        result = db.get(DetailSkuParameter, evidence_id).source_file
    engine.dispose()
    return result


def _apply(db_path: Path, tasks_root: Path, source_roots: list[Path],
           *, backup_name: str = "before_migration.db") -> dict:
    backup = db_path.with_name(backup_name)
    report = migrate_artifacts(db_path, tasks_root, source_roots, apply=True, backup_path=backup)
    assert backup.is_file()
    return report


def _legacy_manifest(tasks_root: Path, entries: list[tuple[str, str, str]]) -> None:
    legacy = tasks_root / f"{TASK_A}_extraction_markdown"
    legacy.mkdir(exist_ok=True)
    for _, markdown_name, body in entries:
        (legacy / markdown_name).write_text(body, encoding="utf-8")
    (legacy / "manifest.json").write_text(json.dumps({"images": [
        {"image_name": image_name, "markdown_file": markdown_name, "status": "completed"}
        for image_name, markdown_name, _ in entries
    ]}), encoding="utf-8")


def test_preview_then_apply_pairs_each_image_with_its_own_markdown(archive, monkeypatch):
    db_path, tasks_root, source_root = archive
    original = {}
    for number in (1, 2):
        image = source_root / f"sku-{number}_long.jpg"
        image.write_bytes(f"image-{number}".encode())
        _row(db_path, evidence_id=f"evidence-{number}", task_id=TASK_A, image=image)
        original[f"evidence-{number}"] = str(image)
    _legacy_manifest(tasks_root, [
        ("sku-1_long.jpg", "0001_sku-1.md", "# 第一张"),
        ("sku-2_long.jpg", "0002_sku-2.md", "# 第二张"),
    ])

    preview = migrate_artifacts(db_path, tasks_root, [source_root])
    assert preview["mode"] == "preview"
    assert not (tasks_root / f"百兆_{TASK_A}").exists()
    assert {item["evidence_id"] for item in preview["rows"]} == set(original)
    assert all(_source_path(db_path, key) == path for key, path in original.items())

    applied = _apply(db_path, tasks_root, [source_root])
    assert applied["mode"] == "apply"
    assert _source_path(db_path.with_name("before_migration.db"), "evidence-1") == original["evidence-1"]
    monkeypatch.setattr(settings, "TASKS_DIR", tasks_root)
    engine = create_engine(f"sqlite:///{db_path}")
    with sessionmaker(bind=engine)() as db:
        for number in (1, 2):
            row = db.get(DetailSkuParameter, f"evidence-{number}")
            assert row.source_file != original[row.id]
            image = evidence_artifact_path(row, "image")
            markdown = evidence_artifact_path(row, "markdown")
            assert image is not None and image.read_bytes() == f"image-{number}".encode()
            assert markdown is not None and markdown.read_text(encoding="utf-8") == f"# {'第一' if number == 1 else '第二'}张"
    engine.dispose()
    assert all(Path(path).read_bytes() == f"image-{index}".encode()
               for index, path in enumerate(original.values(), start=1))

    before = {key: _source_path(db_path, key) for key in original}
    rerun = _apply(db_path, tasks_root, [source_root], backup_name="before_rerun.db")
    assert rerun["mode"] == "apply"
    assert {key: _source_path(db_path, key) for key in original} == before


def test_existing_target_with_different_content_is_a_conflict(archive):
    db_path, tasks_root, source_root = archive
    image = source_root / "sku_long.jpg"
    image.write_bytes(b"original")
    _row(db_path, evidence_id="conflict", task_id=TASK_A, image=image)
    _legacy_manifest(tasks_root, [(image.name, "0001_sku.md", "# markdown")])
    target_image = tasks_root / f"百兆_{TASK_A}" / "image" / image.name
    target_image.parent.mkdir(parents=True)
    target_image.write_bytes(b"different")

    report = _apply(db_path, tasks_root, [source_root])
    assert any(item["evidence_id"] == "conflict" and item["status"] == "conflict"
               for item in report["rows"])
    assert _source_path(db_path, "conflict") == str(image)
    assert target_image.read_bytes() == b"different"


def test_malformed_target_manifest_is_a_reported_conflict(archive):
    db_path, tasks_root, source_root = archive
    image = source_root / "sku_long.jpg"
    image.write_bytes(b"original")
    _row(db_path, evidence_id="malformed", task_id=TASK_A, image=image)
    _legacy_manifest(tasks_root, [(image.name, "0001_sku.md", "# markdown")])
    manifest = tasks_root / f"百兆_{TASK_A}" / "json" / "manifest.json"
    manifest.parent.mkdir(parents=True)
    original = '{"images":[null,{"image_name":"sku_long.jpg"}]}'
    manifest.write_text(original, encoding="utf-8")

    report = _apply(db_path, tasks_root, [source_root])
    assert report["rows"][0]["status"] == "conflict"
    assert report["rows"][0]["reason"] == "target_manifest_invalid_conflict"
    assert _source_path(db_path, "malformed") == str(image)
    assert manifest.read_text(encoding="utf-8") == original


def test_malformed_context_does_not_abort_other_rows(archive):
    db_path, tasks_root, source_root = archive
    _row(db_path, evidence_id="bad", task_id=TASK_A, image="")
    (tasks_root / f"{TASK_A}_sku_contexts.json").write_text(json.dumps({
        "all_contexts": [{"sku": "bad", "image_result": "invalid", "extraction_result": "invalid"}],
    }), encoding="utf-8")
    image = source_root / "good.jpg"
    image.write_bytes(b"good")
    _row(db_path, evidence_id="good", task_id=TASK_A, image=image)
    _legacy_manifest(tasks_root, [(image.name, "0001_good.md", "# good")])

    report = _apply(db_path, tasks_root, [source_root])
    statuses = {row["evidence_id"]: row["status"] for row in report["rows"]}
    assert statuses["bad"] == "skipped"
    assert statuses["good"] == "migrated"
    assert _source_path(db_path, "bad") == ""
    assert _source_path(db_path, "good") != str(image)


def test_missing_image_is_reported_without_changing_row(archive):
    db_path, tasks_root, source_root = archive
    image = source_root / "gone.jpg"
    _row(db_path, evidence_id="missing", task_id=TASK_A, image=image)
    _legacy_manifest(tasks_root, [(image.name, "0001_gone.md", "# markdown")])

    report = _apply(db_path, tasks_root, [source_root])
    assert any(item["evidence_id"] == "missing" and item["status"] != "migrated"
               for item in report["rows"])
    assert _source_path(db_path, "missing") == str(image)
    assert not (tasks_root / f"百兆_{TASK_A}" / "image" / image.name).exists()


def test_long_image_still_migrates_when_markdown_is_absent(archive):
    db_path, tasks_root, source_root = archive
    image = source_root / "image_without_markdown.jpg"
    image.write_bytes(b"available image")
    _row(db_path, evidence_id="image-only", task_id=TASK_A, image=image)
    legacy = tasks_root / f"{TASK_A}_extraction_markdown"
    legacy.mkdir()
    (legacy / "manifest.json").write_text(json.dumps({"images": [
        {"image_name": image.name, "status": "failed"},
    ]}), encoding="utf-8")

    report = _apply(db_path, tasks_root, [source_root])
    item = next(item for item in report["rows"] if item["evidence_id"] == "image-only")
    assert item["markdown_status"].endswith("unmatched")
    assert _source_path(db_path, "image-only") != str(image)
    assert Path(_source_path(db_path, "image-only")).read_bytes() == b"available image"
    assert image.read_bytes() == b"available image"


def test_recovers_markdown_from_historical_sku_contexts(archive, monkeypatch):
    db_path, tasks_root, source_root = archive
    image = source_root / "context_long.jpg"
    image.write_bytes(b"context image")
    _row(db_path, evidence_id="context", task_id=TASK_A, image=image)
    context = {"extracted_contexts": [{
        "sku": "context", "source_file": str(image),
        "image_result": {"long_image_path": str(image)},
        "extraction_result": {"status": "completed", "markdown": "# 旧版识图 Markdown"},
    }]}
    (tasks_root / f"{TASK_A}_sku_contexts.json").write_text(
        json.dumps(context, ensure_ascii=False), encoding="utf-8",
    )

    report = _apply(db_path, tasks_root, [source_root])
    item = next(item for item in report["rows"] if item["evidence_id"] == "context")
    assert item["status"] == "migrated", item
    monkeypatch.setattr(settings, "TASKS_DIR", tasks_root)
    engine = create_engine(f"sqlite:///{db_path}")
    with sessionmaker(bind=engine)() as db:
        row = db.get(DetailSkuParameter, "context")
        assert evidence_artifact_path(row, "image").read_bytes() == b"context image"
        assert evidence_artifact_path(row, "markdown").read_text(encoding="utf-8") == "# 旧版识图 Markdown"
    engine.dispose()


def test_markdown_catalog_row_recovers_its_image_from_manifest(archive, monkeypatch):
    db_path, tasks_root, source_root = archive
    image = source_root / "markdown_row_long.jpg"
    image.write_bytes(b"markdown row image")
    _legacy_manifest(tasks_root, [(image.name, "0001_markdown_row.md", "# md only row")])
    old_markdown = tasks_root / f"{TASK_A}_extraction_markdown" / "0001_markdown_row.md"
    _row(db_path, evidence_id="markdown-row", task_id=TASK_A, image=old_markdown)

    report = _apply(db_path, tasks_root, [source_root])
    item = next(item for item in report["rows"] if item["evidence_id"] == "markdown-row")
    assert item["status"] == "migrated", item
    monkeypatch.setattr(settings, "TASKS_DIR", tasks_root)
    engine = create_engine(f"sqlite:///{db_path}")
    with sessionmaker(bind=engine)() as db:
        row = db.get(DetailSkuParameter, "markdown-row")
        assert evidence_artifact_path(row, "image").read_bytes() == b"markdown row image"
        assert evidence_artifact_path(row, "markdown").read_text(encoding="utf-8") == "# md only row"
    engine.dispose()


def test_different_images_at_same_rebased_old_path_are_rejected(archive, tmp_path):
    db_path, tasks_root, source_root = archive
    other_root = tmp_path / "other_historical"
    for root, value in ((source_root, b"source A"), (other_root, b"source B")):
        image = root / "temp" / "same.jpg"
        image.parent.mkdir(parents=True)
        image.write_bytes(value)
    obsolete = tmp_path / "retired" / "data" / "tasks" / "temp" / "same.jpg"
    _row(db_path, evidence_id="ambiguous-source", task_id=TASK_A, image=obsolete)
    _legacy_manifest(tasks_root, [("same.jpg", "0001_same.md", "# same")])

    report = _apply(db_path, tasks_root, [source_root, other_root])
    assert any(item["evidence_id"] == "ambiguous-source" and item["status"] == "conflict"
               for item in report["rows"])
    assert _source_path(db_path, "ambiguous-source") == str(obsolete)
    assert not (tasks_root / f"百兆_{TASK_A}" / "image" / "same.jpg").exists()


def test_other_tasks_image_cannot_be_claimed_by_matching_filename(archive):
    db_path, tasks_root, source_root = archive
    foreign_dir = tasks_root / f"另一任务_{TASK_B}" / "image"
    foreign_dir.mkdir(parents=True)
    foreign_image = foreign_dir / "same.jpg"
    foreign_image.write_bytes(b"private")
    _row(db_path, evidence_id="foreign", task_id=TASK_A, image=foreign_image)
    _legacy_manifest(tasks_root, [(foreign_image.name, "0001_same.md", "# markdown")])

    report = _apply(db_path, tasks_root, [source_root, tasks_root])
    assert any(item["evidence_id"] == "foreign" and item["status"] != "migrated"
               for item in report["rows"])
    assert _source_path(db_path, "foreign") == str(foreign_image)
    assert not (tasks_root / f"百兆_{TASK_A}" / "image" / foreign_image.name).exists()


def test_backup_failure_aborts_before_copy_or_database_update(archive, tmp_path):
    db_path, tasks_root, source_root = archive
    image = source_root / "backup.jpg"
    image.write_bytes(b"image")
    _row(db_path, evidence_id="backup", task_id=TASK_A, image=image)
    _legacy_manifest(tasks_root, [(image.name, "0001_backup.md", "# backup")])
    blocked_parent = tmp_path / "not_a_directory"
    blocked_parent.write_text("occupied", encoding="utf-8")

    with pytest.raises((OSError, ValueError)):
        migrate_artifacts(db_path, tasks_root, [source_root], apply=True,
                          backup_path=blocked_parent / "tasks.db")
    assert _source_path(db_path, "backup") == str(image)
    assert not (tasks_root / f"百兆_{TASK_A}").exists()


def test_apply_requires_explicit_backup_path(archive):
    db_path, tasks_root, source_root = archive
    with pytest.raises(ValueError, match="备份"):
        migrate_artifacts(db_path, tasks_root, [source_root], apply=True)


def test_same_normalized_image_with_noncanonical_db_path_updates_all_rows(archive):
    db_path, tasks_root, source_root = archive
    task_dir = tasks_root / f"百兆_{TASK_A}"
    image = task_dir / "image" / "shared.jpg"
    image.parent.mkdir(parents=True)
    image.write_bytes(b"shared")
    markdown = task_dir / "markdown" / "shared.md"
    markdown.parent.mkdir()
    markdown.write_text("# shared", encoding="utf-8")
    manifest = task_dir / "json" / "manifest.json"
    manifest.parent.mkdir()
    manifest.write_text(json.dumps({"images": [
        {"image_name": image.name, "markdown_file": markdown.name},
    ]}), encoding="utf-8")
    old_spelling = image.as_posix()
    assert old_spelling != str(image)
    for number in (1, 2):
        _row(db_path, evidence_id=f"shared-{number}", task_id=TASK_A, image=old_spelling)

    report = _apply(db_path, tasks_root, [source_root])
    assert {item["status"] for item in report["rows"]} == {"already_normalized"}
    assert all(_source_path(db_path, f"shared-{number}") == str(image) for number in (1, 2))


def test_copy_failure_leaves_every_same_source_row_unmodified_then_retry_succeeds(archive, monkeypatch):
    db_path, tasks_root, source_root = archive
    image = source_root / "shared_failure.jpg"
    image.write_bytes(b"shared source")
    _legacy_manifest(tasks_root, [(image.name, "0001_shared.md", "# shared")])
    for number in (1, 2):
        _row(db_path, evidence_id=f"failure-{number}", task_id=TASK_A, image=image)

    copy_verified = migration._copy_verified

    def fail_markdown(source: Path, destination: Path) -> None:
        if destination.suffix == ".md":
            raise OSError("simulated copy failure")
        copy_verified(source, destination)

    with monkeypatch.context() as patcher:
        patcher.setattr(migration, "_copy_verified", fail_markdown)
        failed = _apply(db_path, tasks_root, [source_root], backup_name="before_failure.db")
    assert {item["status"] for item in failed["rows"]} == {"skipped"}
    assert all(_source_path(db_path, f"failure-{number}") == str(image) for number in (1, 2))
    assert image.read_bytes() == b"shared source"

    retried = _apply(db_path, tasks_root, [source_root], backup_name="before_retry.db")
    assert {item["status"] for item in retried["rows"]} == {"migrated"}
    target = tasks_root / f"百兆_{TASK_A}" / "image" / image.name
    assert all(_source_path(db_path, f"failure-{number}") == str(target) for number in (1, 2))


def test_empty_source_file_recovers_unique_task_and_sku_context(archive, monkeypatch):
    db_path, tasks_root, source_root = archive
    image = source_root / "unique_sku_long.jpg"
    image.write_bytes(b"unique context image")
    _row(db_path, evidence_id="unique-sku", task_id=TASK_A, image="")
    contexts = {"all_contexts": [{
        "sku": "unique-sku", "source_file": str(image),
        "image_result": {"long_image_path": str(image)},
        "extraction_result": {"status": "completed", "markdown": "# 唯一 SKU 的识图结果"},
    }]}
    (tasks_root / f"{TASK_A}_sku_contexts.json").write_text(
        json.dumps(contexts, ensure_ascii=False), encoding="utf-8",
    )

    preview = migrate_artifacts(db_path, tasks_root, [source_root])
    assert preview["rows"][0]["status"] == "ready", preview
    assert _source_path(db_path, "unique-sku") == ""
    assert not (tasks_root / f"百兆_{TASK_A}").exists()

    report = _apply(db_path, tasks_root, [source_root])
    assert report["rows"][0]["status"] == "migrated", report
    monkeypatch.setattr(settings, "TASKS_DIR", tasks_root)
    engine = create_engine(f"sqlite:///{db_path}")
    with sessionmaker(bind=engine)() as db:
        row = db.get(DetailSkuParameter, "unique-sku")
        assert evidence_artifact_path(row, "image").read_bytes() == b"unique context image"
        assert evidence_artifact_path(row, "markdown").read_text(encoding="utf-8") == "# 唯一 SKU 的识图结果"
    engine.dispose()


def test_empty_source_file_with_two_images_for_same_sku_is_not_guessed(archive):
    db_path, tasks_root, source_root = archive
    _row(db_path, evidence_id="ambiguous-sku", task_id=TASK_A, image="")
    contexts = {"all_contexts": []}
    for number in (1, 2):
        image = source_root / f"ambiguous_{number}_long.jpg"
        image.write_bytes(f"image-{number}".encode())
        contexts["all_contexts"].append({
            "sku": "ambiguous-sku", "source_file": str(image),
            "image_result": {"long_image_path": str(image)},
            "extraction_result": {"status": "completed", "markdown": f"# {number}"},
        })
    (tasks_root / f"{TASK_A}_sku_contexts.json").write_text(
        json.dumps(contexts, ensure_ascii=False), encoding="utf-8",
    )

    report = _apply(db_path, tasks_root, [source_root])
    assert report["rows"][0]["status"] == "conflict", report
    assert _source_path(db_path, "ambiguous-sku") == ""
    assert not (tasks_root / f"百兆_{TASK_A}").exists()


def test_empty_source_file_recovers_image_and_markdown_from_v5_context(archive, monkeypatch):
    db_path, tasks_root, source_root = archive
    image = source_root / "temp" / "100005547755_long.jpg"
    image.parent.mkdir()
    image.write_bytes(b"v5 context image")
    _row(db_path, evidence_id="100005547755", task_id=TASK_A, image="")
    (tasks_root / f"{TASK_A}_mapping_review_v5.json").write_text(json.dumps({
        "contexts": [{
            "sku": "100005547755",
            "image_result": {"long_image_path": str(image)},
            "extraction_result": {"status": "completed", "markdown": "# V5 原始识图"},
        }],
    }, ensure_ascii=False), encoding="utf-8")

    report = _apply(db_path, tasks_root, [source_root])
    assert report["rows"][0]["status"] == "migrated", report
    monkeypatch.setattr(settings, "TASKS_DIR", tasks_root)
    engine = create_engine(f"sqlite:///{db_path}")
    with sessionmaker(bind=engine)() as db:
        row = db.get(DetailSkuParameter, "100005547755")
        assert evidence_artifact_path(row, "image").read_bytes() == b"v5 context image"
        assert evidence_artifact_path(row, "markdown").read_text(encoding="utf-8") == "# V5 原始识图"
    engine.dispose()


def test_empty_source_file_recovers_resume_markdown_using_upstream_manifest(archive, monkeypatch):
    db_path, tasks_root, source_root = archive
    sku = "100005547755"
    image = source_root / "temp" / f"{sku}_long.jpg"
    image.parent.mkdir()
    image.write_bytes(b"upstream long image")
    _row(db_path, evidence_id=sku, task_id=TASK_A, image="")
    markdown_name = f"0001_{sku}_long.md"
    resume_dir = tasks_root / f"{TASK_A}_resume_markdown"
    resume_dir.mkdir()
    (resume_dir / markdown_name).write_text("# 续跑识图", encoding="utf-8")
    upstream = tasks_root / f"{TASK_B}_extraction_markdown"
    upstream.mkdir()
    (upstream / "manifest.json").write_text(json.dumps({"images": [
        {"image_name": image.name, "markdown_file": markdown_name},
    ]}), encoding="utf-8")
    (tasks_root / f"{TASK_A}_result.json").write_text(json.dumps({
        "fill_summary": {"resume_source_task_id": TASK_B},
    }), encoding="utf-8")
    (tasks_root / f"{TASK_A}_mapping_review_v5.json").write_text(json.dumps({
        "contexts": [{
            "sku": sku,
            "extraction_result": {"resume_markdown_file": markdown_name},
        }],
    }), encoding="utf-8")

    report = _apply(db_path, tasks_root, [source_root])
    assert report["rows"][0]["status"] == "migrated", report
    monkeypatch.setattr(settings, "TASKS_DIR", tasks_root)
    engine = create_engine(f"sqlite:///{db_path}")
    with sessionmaker(bind=engine)() as db:
        row = db.get(DetailSkuParameter, sku)
        assert evidence_artifact_path(row, "image").read_bytes() == b"upstream long image"
        assert evidence_artifact_path(row, "markdown").read_text(encoding="utf-8") == "# 续跑识图"
    engine.dispose()


def test_result_json_recovers_exact_image_and_original_markdown(archive, monkeypatch):
    db_path, tasks_root, source_root = archive
    sku = "100271176399"
    image = source_root / "parameter.jpg"
    image.write_bytes(b"parameter image")
    result = tasks_root / f"{TASK_A}_result.json"
    result.write_text(json.dumps({"images": [{
        "sku": sku, "filename": image.name, "source_path": str(image),
    }]}), encoding="utf-8")
    _row(db_path, evidence_id=sku, task_id=TASK_A, image=result)
    _legacy_manifest(tasks_root, [(image.name, "0001_parameter.md", "# PDH 原文")])

    report = _apply(db_path, tasks_root, [source_root])
    assert report["rows"][0]["status"] == "migrated", report
    monkeypatch.setattr(settings, "TASKS_DIR", tasks_root)
    engine = create_engine(f"sqlite:///{db_path}")
    with sessionmaker(bind=engine)() as db:
        row = db.get(DetailSkuParameter, sku)
        assert evidence_artifact_path(row, "image").read_bytes() == b"parameter image"
        assert evidence_artifact_path(row, "markdown").read_text(encoding="utf-8") == "# PDH 原文"
    engine.dispose()


def test_result_json_rejects_image_owned_by_another_task(archive):
    db_path, tasks_root, source_root = archive
    sku = "100271176399"
    foreign_dir = tasks_root / f"另一任务_{TASK_B}" / "image"
    foreign_dir.mkdir(parents=True)
    image = foreign_dir / "parameter.jpg"
    image.write_bytes(b"another task image")
    result = tasks_root / f"{TASK_A}_result.json"
    result.write_text(json.dumps({"images": [{
        "sku": sku, "filename": image.name, "source_path": str(image),
    }]}), encoding="utf-8")
    _row(db_path, evidence_id=sku, task_id=TASK_A, image=result)
    _legacy_manifest(tasks_root, [(image.name, "0001_parameter.md", "# unrelated")])

    report = _apply(db_path, tasks_root, [source_root])
    assert report["rows"][0]["status"] != "migrated"
    assert report["rows"][0]["reason"] == "other_task_directory"
    assert _source_path(db_path, sku) == str(result)
    assert not (tasks_root / f"百兆_{TASK_A}" / "image" / image.name).exists()
