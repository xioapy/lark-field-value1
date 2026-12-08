"""飞书同步后台执行的数据库会话隔离测试。"""

import inspect
from types import SimpleNamespace

from api import sync


def test_sync_background_executor_is_sync_callable():
    """同步 callable 由 Starlette 放入线程池，不占用 ASGI 事件循环。"""
    assert not inspect.iscoroutinefunction(sync.execute_sync_background)


def test_sync_background_executor_owns_and_closes_session(monkeypatch):
    events: list[object] = []

    class FakeSession:
        def close(self):
            events.append("closed")

    def fake_run_sync(task_id, review_file, color_token, db, wait_for_field_visibility, overwrite_existing_values):
        events.append((task_id, review_file, color_token, db, wait_for_field_visibility, overwrite_existing_values))

    monkeypatch.setattr(sync, "SessionLocal", FakeSession)
    monkeypatch.setattr(sync, "_run_sync", fake_run_sync)

    sync.execute_sync_background(
        "task-1",
        "review.xlsx",
        "basetoken-table-bg-purple-02",
        True,
        False,
    )

    assert events[0][:3] == (
        "task-1",
        "review.xlsx",
        "basetoken-table-bg-purple-02",
    )
    assert isinstance(events[0][3], FakeSession)
    assert events[0][4] is True
    assert events[0][5] is False
    assert events[1] == "closed"


def test_sync_background_executor_closes_session_after_failure(monkeypatch):
    events: list[str] = []

    class FakeSession:
        def close(self):
            events.append("closed")

    def fake_run_sync(*_args):
        events.append("ran")
        raise RuntimeError("sync failed")

    monkeypatch.setattr(sync, "SessionLocal", FakeSession)
    monkeypatch.setattr(sync, "_run_sync", fake_run_sync)

    try:
        sync.execute_sync_background("task-1", "review.xlsx", "purple", False, True)
    except RuntimeError as error:
        assert str(error) == "sync failed"
    else:
        raise AssertionError("expected sync failure")

    assert events == ["ran", "closed"]


def test_run_sync_processes_every_review_workbook(monkeypatch, tmp_path):
    for name in ["分类A.xlsx", "分类B.xlsx"]:
        (tmp_path / name).write_bytes(b"placeholder")

    task = SimpleNamespace(
        id="task-1",
        lark_url="https://example.feishu.cn/base/test",
        status="completed",
        updated_at=None,
    )

    class Query:
        def filter(self, *_args):
            return self

        def first(self):
            return task

    class Database:
        def query(self, *_args):
            return Query()

        def commit(self):
            pass

    calls = []
    syncer_options = []

    class FakeSyncer:
        def __init__(self, **kwargs):
            syncer_options.append(kwargs)

        def check_auth_status(self):
            return {"authenticated": True}

        def sync_from_review_excel(self, path):
            calls.append(path)
            category = __import__("pathlib").Path(path).stem
            return {
                "success": True,
                "total": 1,
                "categories": {category: {"fields_created": [category]}},
                "errors": [],
            }

    events = []
    monkeypatch.setattr(sync, "Syncer", FakeSyncer)
    monkeypatch.setattr(sync, "_update_sync_step", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(sync, "_update_sync_progress", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(sync, "_emit_log", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(sync, "publish_event", lambda _task_id, event: events.append(event))

    sync._run_sync(
        "task-1",
        str(tmp_path),
        "purple",
        Database(),
        wait_for_field_visibility=True,
        overwrite_existing_values=False,
    )

    assert [__import__("pathlib").Path(path).name for path in calls] == [
        "分类A.xlsx",
        "分类B.xlsx",
    ]
    assert task.status == "completed"
    assert syncer_options[0]["wait_for_field_visibility"] is True
    assert syncer_options[0]["overwrite_existing_values"] is False
    assert events[-1]["data"]["review_count"] == 2
    assert events[-1]["data"]["total"] == 2
