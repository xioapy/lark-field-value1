"""参数图按任务选择只读审核来源，任务与生成产物仍保存在本地。"""
from contextlib import contextmanager
from contextvars import ContextVar
from functools import wraps
from pathlib import Path
import sqlite3

from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from config import settings

MAIN_DATA = Path(r"D:\project\BOYANG\yunying\lark-field-value\data")
_source = ContextVar("parameter_chart_source", default="test")


def source_name(payload):
    return payload.get("request", payload).get("data_source", "test")


def mapping_version(db, payload):
    from features.field_review.similarity_group_service import current_mapping_version
    with read_session(db, source_name(payload)) as selected:
        return current_mapping_version(selected)


def tasks_dir():
    return MAIN_DATA / "tasks" if _source.get() == "main" else settings.TASKS_DIR


def data_dir():
    return MAIN_DATA if _source.get() == "main" else settings.DATA_DIR


@contextmanager
def read_session(db, source):
    if source not in {"main", "test"}:
        raise ValueError("无效数据来源")
    token = _source.set(source)
    try:
        if source == "test" or db.info.get("parameter_chart_source") == source:
            yield db
        else:
            path = MAIN_DATA / "tasks.db"
            engine = create_engine("sqlite://", creator=lambda: sqlite3.connect(
                path.as_uri() + "?mode=ro", uri=True, timeout=30))
            try:
                with Session(engine) as selected:
                    selected.info["parameter_chart_source"] = source
                    selected.info["detail_catalog_read_only"] = True
                    yield selected
            finally:
                engine.dispose()
    finally:
        _source.reset(token)


def from_source(function):
    @wraps(function)
    def wrapped(db, payload, *args, **kwargs):
        source = payload.get("data_source", payload.get("request", {}).get("data_source",
                     getattr(db, "info", {}).get("parameter_chart_source", "test")))
        with read_session(db, source) as selected:
            return function(selected, payload, *args, **kwargs)
    return wrapped
