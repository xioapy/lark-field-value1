"""全局字段排序 API。"""

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from database import get_db
from features.field_review.global_field_order_service import (
    GlobalFieldOrderDraftConflict,
    GlobalFieldOrderVersionConflict,
    generate_global_field_order_draft,
    global_field_order,
    global_field_order_draft,
    replace_global_field_order,
)


router = APIRouter(prefix="/api/field-ordering", tags=["field-ordering"])


class GlobalOrderUpdate(BaseModel):
    expected_version: int = Field(ge=0)
    selected_paths: list[str]
    draft_revision: int | None = Field(default=None, ge=1)


@router.get("/global")
def get_global_field_order(db: Session = Depends(get_db)):
    return global_field_order(db)


@router.get("/global/draft")
def get_global_field_order_draft(db: Session = Depends(get_db)):
    return global_field_order_draft(db)


@router.put("/global")
def update_global_field_order(request: GlobalOrderUpdate, db: Session = Depends(get_db)):
    try:
        return replace_global_field_order(
            db,
            expected_version=request.expected_version,
            selected_paths=request.selected_paths,
            draft_revision=request.draft_revision,
        )
    except (GlobalFieldOrderVersionConflict, GlobalFieldOrderDraftConflict) as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error


@router.post("/global/suggest")
def preview_global_field_order(db: Session = Depends(get_db)):
    return generate_global_field_order_draft(db)
