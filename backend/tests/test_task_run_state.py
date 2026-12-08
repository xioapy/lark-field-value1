"""任务启动状态机测试。"""

from datetime import datetime

import pytest
from fastapi import BackgroundTasks, HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from api import tasks as tasks_api
from database import Base
from schemas.task import Task, TaskConfigSnapshot, TaskStep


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


def _task(db, status: str) -> Task:
    task = Task(
        name="启动状态测试",
        status=status,
        sku_file="data/uploads/e1.xlsx",
        result_file="data/tasks/result.json" if status == "completed" else None,
        review_file="data/exports/review.xlsx" if status == "completed" else None,
        completed_at=datetime.now() if status == "completed" else None,
    )
    db.add(task)
    db.flush()
    db.add(TaskStep(task_id=task.id, step="image_process", status="pending"))
    db.commit()
    db.refresh(task)
    return task


def test_task_response_ignores_binary_result_file(tmp_path):
    archive = tmp_path / "product-details.zip"
    archive.write_bytes(b"PK\x03\x04\x8e\xff")
    task = Task(name="参数图", status="completed", result_file=str(archive))

    assert tasks_api._result_payload_for_response(task) == {}


@pytest.mark.parametrize("status", ["running", "completed", "failed", "cancelled"])
def test_only_pending_task_can_start(db, status):
    task = _task(db, status)
    original = (task.result_file, task.review_file, task.completed_at)

    with pytest.raises(HTTPException) as error:
        tasks_api.run_task(task.id, BackgroundTasks(), db)

    db.refresh(task)
    assert error.value.status_code == 409
    assert f"当前状态: {status}" in error.value.detail
    assert task.status == status
    assert (task.result_file, task.review_file, task.completed_at) == original


def test_pending_task_starts_and_registers_background_job(db):
    task = _task(db, "pending")
    background = BackgroundTasks()

    result = tasks_api.run_task(task.id, background, db)

    db.refresh(task)
    assert result == {"message": "任务已启动", "task_id": task.id}
    assert task.status == "running"
    assert len(background.tasks) == 1


@pytest.mark.parametrize(
    ("mapping", "order", "value", "expected"),
    [
        ({"status": "pending"}, {"status": "pending"}, None, "mapping_review"),
        ({"status": "completed"}, {"status": "pending"}, None, "order_review"),
        ({"status": "completed"}, None, {"status": "pending"}, "value_review"),
        ({"status": "completed"}, None, None, "mapping_review"),
        (None, None, None, "awaiting_review"),
    ],
)
def test_next_action_uses_only_the_real_pending_review(mapping, order, value, expected):
    assert tasks_api._task_next_action(
        "awaiting_review",
        mapping_review=mapping,
        order_review=order,
        value_review=value,
    ) == expected


def test_rebase_that_finishes_review_resumes_task(db, monkeypatch):
    task = _task(db, "awaiting_review")
    background = BackgroundTasks()
    monkeypatch.setattr(
        tasks_api,
        "rebase_mapping_review",
        lambda _db, _task_id, **_kwargs: {
            "task_id": _task_id,
            "status": "completed",
            "base_version": 7,
            "draft": {"assignments": {}, "priorities": {}, "field_actions": {}},
        },
    )

    result = tasks_api.rebase_mapping_review_v5(
        task.id,
        background_tasks=background,
        db=db,
    )

    db.refresh(task)
    assert result["task_resumed"] is True
    assert task.status == "running"
    assert len(background.tasks) == 1


def test_completed_mapping_review_can_resume_without_committing_again(db, monkeypatch):
    task = _task(db, "awaiting_review")
    db.add(TaskStep(task_id=task.id, step="review_mappings", status="awaiting_review"))
    db.commit()
    background = BackgroundTasks()
    monkeypatch.setattr(
        tasks_api,
        "load_mapping_review",
        lambda _task_id: {
            "task_id": _task_id,
            "status": "completed",
            "phase": "extract_premerge",
            "base_version": 7,
            "committed_version": 7,
        },
    )
    monkeypatch.setattr(
        tasks_api,
        "complete_mapping_review",
        lambda *_args, **_kwargs: pytest.fail("已完成审核不应重复提交全局映射"),
    )

    result = tasks_api.complete_mapping_review_v5(
        task.id,
        background_tasks=background,
        payload={"expected_version": 7},
        db=db,
    )

    db.refresh(task)
    assert result["already_completed"] is True
    assert result["version"] == 7
    assert task.status == "running"
    assert db.query(TaskStep).filter(
        TaskStep.task_id == task.id,
        TaskStep.step == "review_mappings",
    ).one().status == "running"
    assert len(background.tasks) == 1


def test_failed_task_can_retry_without_resetting_completed_steps(db):
    task = _task(db, "failed")
    step = db.query(TaskStep).filter(TaskStep.task_id == task.id).first()
    step.status = "failed"
    step.progress = 50
    step.error = "模型请求失败"
    db.commit()
    background = BackgroundTasks()

    result = tasks_api.retry_task(task.id, background, db)

    db.refresh(task)
    db.refresh(step)
    assert result["task_id"] == task.id
    assert "跳过已成功" in result["message"]
    assert task.status == "running"
    assert step.status == "pending"
    assert step.error is None
    assert len(background.tasks) == 1


def test_only_failed_task_can_retry(db):
    task = _task(db, "pending")

    with pytest.raises(HTTPException) as error:
        tasks_api.retry_task(task.id, BackgroundTasks(), db)

    assert error.value.status_code == 409
    assert "只有失败任务" in error.value.detail


def test_retry_legacy_fill_task_adds_empty_fallback_step_in_response_order(db):
    task = _task(db, "failed")
    db.add(
        TaskConfigSnapshot(
            task_id=task.id,
            task_type="fill_parameters",
            config_json="{}",
        )
    )
    legacy_steps = ["read_records", "extract", "fill_values", "generate_fill_log"]
    db.query(TaskStep).filter(TaskStep.task_id == task.id).delete()
    for step_name in legacy_steps:
        db.add(
            TaskStep(
                task_id=task.id,
                step=step_name,
                status="failed" if step_name == "fill_values" else "completed",
            )
        )
    db.commit()

    tasks_api.retry_task(task.id, BackgroundTasks(), db)

    step_names = [
        step.step
        for step in db.query(TaskStep).filter(TaskStep.task_id == task.id).all()
    ]
    assert step_names.count("fill_empty_values") == 1
    response = tasks_api.task_to_response(task, db)
    assert [step.step for step in response.steps] == [
        "read_records",
            "extract",
            "review_mappings",
            "prepare_fields",
            "fill_values",
        "fill_empty_values",
        "generate_fill_log",
    ]
