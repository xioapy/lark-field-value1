"""五步任务与同步进度测试。"""

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from api import sync
from api.tasks import create_task
from database import Base
from models.task import TaskCreate
from schemas.task import Task, TaskStep


def make_db():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine)()


def test_new_task_contains_all_five_prd_steps():
    db = make_db()

    response = create_task(
        TaskCreate(name="五步任务", sku_file="data/uploads/e1.xlsx"),
        db,
    )

    assert [step.step for step in response.steps] == [
        "image_process",
        "extract",
        "merge_parameters",
        "generate_review",
        "sync",
    ]
    assert all(step.status == "pending" for step in response.steps)
    db.close()


def test_sync_progress_is_persisted_and_emitted(monkeypatch):
    db = make_db()
    task = Task(name="同步进度测试", status="completed")
    db.add(task)
    db.flush()
    step = TaskStep(task_id=task.id, step="sync", status="pending")
    db.add(step)
    db.commit()

    events = []
    monkeypatch.setattr(sync, "publish_event", lambda task_id, event: events.append(event))

    sync._update_sync_progress(db, task.id, 70, "字段创建完成")

    db.refresh(step)
    assert step.status == "running"
    assert step.progress == 70
    assert step.message == "字段创建完成"
    assert events[0]["event"] == "step_progress"
    assert events[0]["data"]["step"] == "同步到飞书"
    db.close()
