import inspect

from api import tasks


def test_background_executor_is_sync_callable():
    """同步 callable 会由 Starlette 放入线程池，而不是占用事件循环。"""
    assert not inspect.iscoroutinefunction(tasks.execute_task_background)


def test_background_executor_owns_and_closes_session(monkeypatch):
    events = []

    class FakeSession:
        def close(self):
            events.append("closed")

    class FakeExecutor:
        def __init__(self, db, task_id):
            assert isinstance(db, FakeSession)
            assert task_id == "task-1"

        async def run(self):
            events.append("ran")

    monkeypatch.setattr(tasks, "SessionLocal", FakeSession)
    monkeypatch.setattr("features.workflow.task_executor.TaskExecutor", FakeExecutor)

    tasks.execute_task_background("task-1")

    assert events == ["ran", "closed"]
