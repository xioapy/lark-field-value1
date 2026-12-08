from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from database import Base
from schemas.task import Task, TaskStep
from features.workflow import task_executor as executor_module
from features.workflow.task_executor import TaskExecutor


def test_running_step_emits_step_start(monkeypatch):
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    db = sessionmaker(bind=engine)()
    task = Task(name="SSE测试", status="running")
    db.add(task)
    db.flush()
    db.add(TaskStep(task_id=task.id, step="extract", status="pending"))
    db.commit()

    events = []
    monkeypatch.setattr(
        executor_module,
        "publish_event",
        lambda task_id, event: events.append((task_id, event)),
    )

    TaskExecutor(db, task.id)._update_step("extract", "running", 0, "开始提取参数...")

    assert events[0][1]["event"] == "step_start"
    assert events[0][1]["data"]["step"] == "大模型提取参数"
    assert events[0][1]["data"]["status"] == "running"
    db.close()


def test_running_step_progress_is_persisted_and_emitted(monkeypatch):
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    db = sessionmaker(bind=engine)()
    task = Task(name="SSE进度测试", status="running")
    db.add(task)
    db.flush()
    step = TaskStep(task_id=task.id, step="image_process", status="running")
    db.add(step)
    db.commit()

    events = []
    monkeypatch.setattr(
        executor_module,
        "publish_event",
        lambda task_id, event: events.append((task_id, event)),
    )

    TaskExecutor(db, task.id)._update_step_progress("image_process", 42.5, "处理中")

    db.refresh(step)
    assert step.status == "running"
    assert step.progress == 42.5
    assert step.message == "处理中"
    assert events[0][1]["event"] == "step_progress"
    assert events[0][1]["data"]["progress"] == 42.5
    db.close()
