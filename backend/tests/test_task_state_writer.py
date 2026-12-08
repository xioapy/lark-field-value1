"""后台任务状态写入和进程重启恢复。"""

from concurrent.futures import ThreadPoolExecutor

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from features.workflow.task_state_writer import mark_failed, write_step
from schemas.task import Task, TaskStep, TaskConfigSnapshot


def test_concurrent_step_updates_are_queued(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'tasks.db'}", connect_args={"check_same_thread": False})
    Task.__table__.create(engine)
    TaskStep.__table__.create(engine)
    sessions = sessionmaker(bind=engine)
    with sessions() as db:
        for index in range(12):
            db.add(Task(id=f"task-{index}", name=str(index), status="running"))
            db.add(TaskStep(task_id=f"task-{index}", step="extract", status="running"))
        db.commit()

    with ThreadPoolExecutor(max_workers=6) as callers:
        list(callers.map(
            lambda index: write_step(sessions, f"task-{index}", "extract", "completed", 100, "完成", None),
            range(12),
        ))
    mark_failed(sessions, "task-0", "模拟异常")

    with sessions() as db:
        steps = db.query(TaskStep).all()
        assert all(step.progress == 100 for step in steps)
        assert all(step.status == "completed" for step in steps)
        assert db.get(Task, "task-0").status == "failed"


def test_restart_marks_only_interrupted_tasks_failed(tmp_path, monkeypatch):
    import database
    from main import _fail_interrupted_tasks

    engine = create_engine(f"sqlite:///{tmp_path / 'tasks.db'}", connect_args={"check_same_thread": False})
    Task.__table__.create(engine)
    TaskStep.__table__.create(engine)
    TaskConfigSnapshot.__table__.create(engine)
    sessions = sessionmaker(bind=engine)
    with sessions() as db:
        db.add_all([Task(id="old", name="旧任务", status="running"), Task(id="done", name="已完成", status="completed")])
        db.add_all([TaskStep(task_id="old", step="extract", status="running"), TaskStep(task_id="done", step="extract", status="completed")])
        db.commit()

    monkeypatch.setattr(database, "SessionLocal", sessions)
    _fail_interrupted_tasks()

    with sessions() as db:
        assert db.get(Task, "old").status == "failed"
        assert db.get(Task, "done").status == "completed"
        assert db.query(TaskStep).filter_by(task_id="old").one().error == "服务重启，任务已中断，请重试"
