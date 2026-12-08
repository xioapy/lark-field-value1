"""串行保存后台任务的高频进度，避免多个任务争用 SQLite 写锁。"""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

from schemas.task import Task, TaskStep


_writer = ThreadPoolExecutor(max_workers=1, thread_name_prefix="task-state-writer")


def write_step(session_factory, task_id: str, step: str, status: str,
               progress: float, message: str, error: str | None) -> None:
    def save() -> None:
        with session_factory() as db:
            row = db.query(TaskStep).filter(TaskStep.task_id == task_id, TaskStep.step == step).first()
            if row:
                row.status = status
                row.progress = progress
                row.message = message
                row.error = error
                db.commit()

    _writer.submit(save).result()


def mark_failed(session_factory, task_id: str, error: str) -> None:
    def save() -> None:
        with session_factory() as db:
            task = db.query(Task).filter(Task.id == task_id).first()
            if task:
                step = db.query(TaskStep).filter(
                    TaskStep.task_id == task_id,
                    TaskStep.status.in_(("running", "awaiting_review")),
                ).first()
                if step:
                    step.status = "failed"
                    step.message = error
                    step.error = error
                task.status = "failed"
                task.updated_at = datetime.now()
                db.commit()

    _writer.submit(save).result()
