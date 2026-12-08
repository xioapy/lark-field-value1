"""Global AI review API: query, propose, preview and human approval intent only."""

import ipaddress
import os
from typing import Literal

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, Request
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from database import get_db
from features.field_review import global_ai_review_service as service
from features.field_review.similarity_group_service import MappingVersionConflict


router = APIRouter(prefix="/api/global-ai-review", tags=["global-ai-review"])


class SelectionRequest(BaseModel):
    expected_version: int = Field(ge=0)
    item_ids: list[str] = Field(min_length=1, max_length=500)


class ScanRequest(BaseModel):
    model: str = Field("gpt-6-sol", min_length=1, max_length=100)
    effort: str = "high"
    history_mode: Literal[True] = True


class CategoryDecision(BaseModel):
    difference_id: str = Field(min_length=1, max_length=150)
    choice: str


class CategoryDecisionsRequest(BaseModel):
    expected_revision: str = Field(min_length=1, max_length=100)
    decisions: list[CategoryDecision] = Field(min_length=1, max_length=500)


class GapTaskDecisionsRequest(BaseModel):
    expected_revision: str = Field(min_length=1, max_length=100)
    task_ids: list[str] = Field(min_length=1, max_length=500)


def _call(function, *args, **kwargs):
    try:
        return function(*args, **kwargs)
    except MappingVersionConflict as error:
        raise HTTPException(409, str(error)) from error
    except LookupError as error:
        raise HTTPException(404, str(error)) from error
    except ValueError as error:
        raise HTTPException(400, str(error)) from error


def _ip(request: Request) -> str:
    return request.client.host if request.client else ""


def require_internal(request: Request) -> None:
    """Use the actual peer address; forwarded headers do not establish authorization."""
    configured = os.environ.get("FIELD_AI_REVIEW_ALLOWED_CIDRS", "127.0.0.0/8,10.0.0.0/8,172.16.0.0/12,192.168.0.0/16,::1/128,fc00::/7")
    try:
        address = ipaddress.ip_address(_ip(request))
        allowed = [ipaddress.ip_network(value.strip()) for value in configured.split(",") if value.strip()]
    except ValueError as error:
        raise HTTPException(403, "仅允许内网来源进行巡检和审批") from error
    if not any(address in network for network in allowed):
        raise HTTPException(403, "仅允许内网来源进行巡检和审批")


@router.get("/scans")
def scans(cursor: str = "", limit: int = Query(50, ge=1, le=200)):
    return _call(service.list_scans, cursor=cursor, limit=limit)


@router.post("/scans", dependencies=[Depends(require_internal)])
def create(request: Request, background_tasks: BackgroundTasks, body: ScanRequest | None = None, db: Session = Depends(get_db)):
    job = _call(service.create_scan, db, source_ip=_ip(request), **(body or ScanRequest()).model_dump())
    background_tasks.add_task(service.run_scan, job["id"])
    return job


@router.get("/models")
def models():
    try:
        return service.codex_app_server_client.get_available_models()
    except service.codex_app_server_client.CodexRecommendationError as error:
        raise HTTPException(503, str(error)) from error


@router.get("/history/coverage")
def coverage(section: str = "categories", cursor: str = "", limit: int = Query(50, ge=1, le=200),
             q: str = Query("", max_length=200), source_path: str = Query("", max_length=512),
             major: str = Query("", max_length=512), minor: str = Query("", max_length=512),
             task_id: str = Query("", max_length=128), fresh: bool = False, unresolved_only: bool = False,
             db: Session = Depends(get_db)):
    return _call(service.history_coverage, db, section=section, cursor=cursor, limit=limit, q=q,
                 source_path=source_path, major=major, minor=minor, task_id=task_id, cache=True, fresh=fresh,
                 unresolved_only=unresolved_only)


@router.post("/history/category-decisions", dependencies=[Depends(require_internal)])
def category_decisions(body: CategoryDecisionsRequest, request: Request, db: Session = Depends(get_db)):
    return _call(service.decide_categories, db, **body.model_dump(), source_ip=_ip(request))


@router.post("/history/gap-task-decisions", dependencies=[Depends(require_internal)])
def gap_task_decisions(body: GapTaskDecisionsRequest, request: Request, db: Session = Depends(get_db)):
    return _call(service.decide_gap_tasks, db, **body.model_dump(), source_ip=_ip(request))


@router.get("/history/evidence/{evidence_id}/{kind}")
def historical_artifact(evidence_id: str, kind: str, db: Session = Depends(get_db)):
    path = _call(service.history_artifact, db, evidence_id, kind)
    return FileResponse(path, media_type="text/markdown; charset=utf-8" if kind == "markdown" else None)


@router.get("/query/history")
def history(subject_id: str, cursor: str = "", limit: int = Query(30, ge=1, le=50), db: Session = Depends(get_db)):
    return _call(service.query_history, db, subject_id, cursor=cursor, limit=limit)


@router.get("/schedule")
def schedule():
    return service.get_scheduler_state()


@router.get("/scans/{scan_id}")
def detail(scan_id: str, cursor: str = "", limit: int = Query(50, ge=1, le=200), scope: str = "all",
           view: str = "all", action: str = "all", q: str = Query("", max_length=200)):
    return _call(service.get_scan, scan_id, cursor=cursor, limit=limit, scope=scope, view=view, action=action, q=q)


@router.post("/scans/{scan_id}/retry", dependencies=[Depends(require_internal)])
def retry(scan_id: str, request: Request, background_tasks: BackgroundTasks, db: Session = Depends(get_db)):
    job = _call(service.retry_scan, db, scan_id, source_ip=_ip(request))
    background_tasks.add_task(service.run_scan, scan_id)
    return job


@router.post("/scans/{scan_id}/preview")
def preview(scan_id: str, body: SelectionRequest, db: Session = Depends(get_db)):
    return _call(service.preview_selection, db, scan_id, **body.model_dump())


@router.get("/scans/{scan_id}/impact-skus")
def skus(scan_id: str, expected_version: int = Query(ge=0), item_ids: list[str] = Query(min_length=1, max_length=500),
         cursor: str = "", limit: int = Query(50, ge=1, le=200), db: Session = Depends(get_db)):
    return _call(service.impact_skus, db, scan_id, expected_version=expected_version,
                 item_ids=item_ids, cursor=cursor, limit=limit)


@router.post("/scans/{scan_id}/approve", dependencies=[Depends(require_internal)])
def approve(scan_id: str, body: SelectionRequest, request: Request, db: Session = Depends(get_db)):
    return _call(service.approve_selection, db, scan_id, **body.model_dump(), source_ip=_ip(request))
