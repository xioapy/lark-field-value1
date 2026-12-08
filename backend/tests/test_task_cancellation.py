from datetime import datetime

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from api import tasks as tasks_api
from database import Base
from schemas.task import Task, TaskStep
from features.workflow.task_executor import TaskCancelled, TaskExecutor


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


def _task(db, status: str = "running") -> Task:
    task = Task(name="取消测试", status=status, updated_at=datetime.now())
    db.add(task)
    db.flush()
    db.add(TaskStep(task_id=task.id, step="extract", status="running", progress=25))
    db.commit()
    db.refresh(task)
    return task


def test_cancel_running_task_updates_task_and_step(db, monkeypatch):
    task = _task(db)
    events = []
    monkeypatch.setattr(tasks_api, "publish_event", lambda task_id, event: events.append((task_id, event)))

    result = tasks_api.cancel_task(task.id, db)

    db.refresh(task)
    step = db.query(TaskStep).filter(TaskStep.task_id == task.id).one()
    assert result["message"] == "已提交取消请求"
    assert task.status == "cancelled"
    assert step.status == "cancelled"
    assert step.message == "任务已取消"
    assert events == [(task.id, {"event": "task_cancelled", "data": {"message": "任务已取消"}})]


def test_cancel_finished_task_is_rejected(db):
    task = _task(db, status="completed")

    with pytest.raises(HTTPException) as exc_info:
        tasks_api.cancel_task(task.id, db)

    assert exc_info.value.status_code == 409


def test_executor_observes_cancelled_status(db):
    task = _task(db, status="cancelled")
    executor = TaskExecutor(db, task.id)
    executor.task = task

    with pytest.raises(TaskCancelled):
        executor._raise_if_cancelled()
