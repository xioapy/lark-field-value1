"""会议审核独立入口，避免误用全局映射 Excel 导入。"""
import json
from typing import Literal

from fastapi import APIRouter, BackgroundTasks, Depends, File, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field, StrictInt, StrictStr
from sqlalchemy.orm import Session

from database import get_db
from features.field_review import meeting_review_service as service
from features.review_data.meeting_workbook import MAX_UPLOAD_BYTES

router = APIRouter(prefix="/api/tasks/{task_id}/meeting-review", tags=["meeting-review"])


class RevisionRequest(BaseModel):
    revision: StrictInt = Field(ge=0)


class ApplyRequest(RevisionRequest):
    preview_id: str


class ExportRequest(RevisionRequest):
    selected_ids: list[StrictInt] | None = None


class MergeConfig(BaseModel):
    mode: Literal["priority", "concat"]
    order: list[StrictInt]
    labels: dict[str, str] = Field(default_factory=dict)


class Correction(BaseModel):
    key: str
    value: StrictStr


class SettingsRequest(RevisionRequest):
    merge_settings: dict[str, MergeConfig]
    corrections: list[Correction] = Field(default_factory=list)
    orders: dict[str, list[StrictInt]] | None = None


def _call(function, *args, **kwargs):
    try:
        return function(*args, **kwargs)
    except service.MeetingConflict as error:
        raise HTTPException(409, detail=str(error)) from error
    except ValueError as error:
        raise HTTPException(400, detail=str(error)) from error


@router.get("")
def state(task_id: str, db: Session = Depends(get_db)):
    return _call(service.get_state, db, task_id)


def _start(task_id, kind, request, background_tasks, db):
    state = _call(service.start_operation, db, task_id, kind, request.revision,
                  request.selected_ids if kind == "export" else None)
    background_tasks.add_task(service.run_operation, task_id, state["operation"]["id"])
    return state


@router.post("/export")
def export(task_id: str, request: ExportRequest, background_tasks: BackgroundTasks, db: Session = Depends(get_db)):
    return _start(task_id, "export", request, background_tasks, db)


@router.put("/questions/{field_id}")
async def question(task_id: str, field_id: int, revision: int = Form(...), text: str = Form(""),
                   keep_images: str = Form("[]"), files: list[UploadFile] = File(default=[]),
                   db: Session = Depends(get_db)):
    try:
        kept = json.loads(keep_images)
        uploads = [await file.read(5 * 1024 * 1024 + 1) for file in files]
    except (TypeError, ValueError) as error:
        raise HTTPException(400, detail="疑问图片清单无效") from error
    finally:
        for file in files:
            await file.close()
    return _call(service.save_question, db, task_id, field_id, revision, text, kept, uploads)


@router.get("/questions/{field_id}/images/{image_id}")
def question_image(task_id: str, field_id: int, image_id: str, db: Session = Depends(get_db)):
    return FileResponse(_call(service.question_image_path, db, task_id, field_id, image_id), media_type="image/png")


@router.get("/download/{export_id}")
def download(task_id: str, export_id: str, db: Session = Depends(get_db)):
    state = _call(service.get_state, db, task_id)
    export = state.get("export") or {}
    path_value = (state.get("batch_artifacts") or {}).get(export_id)
    if not path_value and export.get("export_id") == export_id:
        path_value = export.get("artifact")
    if not path_value:
        raise HTTPException(404, detail="会议表尚未生成或批次不匹配")
    from pathlib import Path
    path = Path(path_value)
    if not path.is_file():
        raise HTTPException(404, detail="会议表文件不存在，请重新生成")
    return FileResponse(path, filename=f"会议字段审核_{export_id}.xlsx",
                        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")


@router.post("/import-preview")
async def preview(task_id: str, file: UploadFile = File(...), db: Session = Depends(get_db)):
    try:
        content = await file.read(MAX_UPLOAD_BYTES + 1)
    finally:
        await file.close()
    return _call(service.preview_import, db, task_id, content)


@router.post("/apply")
def apply(task_id: str, request: ApplyRequest, db: Session = Depends(get_db)):
    return _call(service.apply_preview, db, task_id, request.preview_id, request.revision)


@router.put("/merge-settings")
def settings(task_id: str, request: SettingsRequest, db: Session = Depends(get_db)):
    return _call(service.save_settings, db, task_id, request.revision,
                 {key: config.model_dump() for key, config in request.merge_settings.items()},
                 [item.model_dump() for item in request.corrections], request.orders)


@router.post("/prepare")
def prepare(task_id: str, request: RevisionRequest, background_tasks: BackgroundTasks, db: Session = Depends(get_db)):
    return _start(task_id, "prepare", request, background_tasks, db)


@router.post("/cancel")
def cancel(task_id: str, request: RevisionRequest, db: Session = Depends(get_db)):
    return _call(service.cancel_operation, db, task_id, request.revision)


@router.get("/evidence/{evidence_id}")
def evidence(task_id: str, evidence_id: str, db: Session = Depends(get_db)):
    return FileResponse(_call(service.evidence_path, db, task_id, evidence_id))


@router.post("/complete")
def complete(task_id: str, request: RevisionRequest, background_tasks: BackgroundTasks, db: Session = Depends(get_db)):
    state = _call(service.complete, db, task_id, request.revision)
    from schemas.task import Task
    if db.get(Task, task_id).status == "running":
        from api.tasks import execute_task_background
        background_tasks.add_task(execute_task_background, task_id)
    return state
