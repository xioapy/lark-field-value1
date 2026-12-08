"""设计详情页字段查询与 SKU 分类导入 API。"""

from pathlib import Path

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, UploadFile
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from database import get_db
from features.detail_catalog.detail_catalog_service import (
    MAX_IMPORT_SIZE,
    category_import_status,
    inspect_category_workbook,
    list_category_reviews,
    list_categories,
    list_category_paths,
    preview_category_import,
    replace_category_import,
    resolve_category_reviews,
    search_skus,
    sku_detail,
    original_parameter_sources,
)
from features.detail_catalog.legacy_detail_catalog_migration_service import (
    list_legacy_migration_conflicts,
    resolve_legacy_migration_conflict,
)


router = APIRouter(prefix="/api/detail-catalog", tags=["detail-catalog"])


class CategoryReviewResolveRequest(BaseModel):
    skus: list[str] = Field(..., min_length=1)
    major: str = Field(..., min_length=1)
    minor: str = Field(..., min_length=1)


class LegacyMigrationConflictResolveRequest(BaseModel):
    decision: str = Field(..., pattern="^(current|legacy|skip)$")


async def _read_xlsx(file: UploadFile) -> tuple[str, bytes]:
    filename = str(file.filename or "")
    if Path(filename).suffix.lower() != ".xlsx":
        raise HTTPException(status_code=400, detail="只支持 .xlsx 分类文件")
    content = await file.read(MAX_IMPORT_SIZE + 1)
    await file.close()
    if len(content) > MAX_IMPORT_SIZE:
        raise HTTPException(status_code=413, detail="分类文件不能超过 20 MB")
    if not content:
        raise HTTPException(status_code=400, detail="上传文件为空")
    return filename, content


@router.get("/category-import/status")
def get_category_import_status(db: Session = Depends(get_db)):
    return category_import_status(db)


@router.post("/category-import/inspect")
async def inspect_category_import(file: UploadFile = File(...)):
    _filename, content = await _read_xlsx(file)
    try:
        return inspect_category_workbook(content)
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error


@router.post("/category-import/preview")
async def preview_import(
    file: UploadFile = File(...),
    sheet_name: str = Form(...),
    major_column: str = Form(...),
    minor_column: str = Form(...),
    sku_column: str = Form(...),
    db: Session = Depends(get_db),
):
    _filename, content = await _read_xlsx(file)
    try:
        return preview_category_import(
            db,
            content,
            sheet_name=sheet_name,
            major_column=major_column,
            minor_column=minor_column,
            sku_column=sku_column,
        )
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error


@router.post("/category-import/replace")
async def replace_import(
    file: UploadFile = File(...),
    sheet_name: str = Form(...),
    major_column: str = Form(...),
    minor_column: str = Form(...),
    sku_column: str = Form(...),
    expected_hash: str = Form(...),
    expected_version: int = Form(...),
    overwrite_manual: bool = Form(False),
    db: Session = Depends(get_db),
):
    filename, content = await _read_xlsx(file)
    try:
        return replace_category_import(
            db,
            content,
            filename=filename,
            sheet_name=sheet_name,
            major_column=major_column,
            minor_column=minor_column,
            sku_column=sku_column,
            expected_hash=expected_hash,
            expected_version=expected_version,
            overwrite_manual=overwrite_manual,
        )
    except ValueError as error:
        message = str(error)
        status = 409 if "重新预览" in message else 400
        raise HTTPException(status_code=status, detail=message) from error


@router.get("/category-reviews")
def get_category_reviews(db: Session = Depends(get_db)):
    return list_category_reviews(db)


@router.post("/category-reviews/resolve")
def resolve_reviews(request: CategoryReviewResolveRequest, db: Session = Depends(get_db)):
    try:
        return resolve_category_reviews(
            db,
            skus=request.skus,
            major=request.major,
            minor=request.minor,
        )
    except ValueError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error


@router.get("/legacy-migration/conflicts")
def get_legacy_migration_conflicts(db: Session = Depends(get_db)):
    return list_legacy_migration_conflicts(db)


@router.post("/legacy-migration/conflicts/{conflict_id}/resolve")
def resolve_legacy_conflict(
    conflict_id: str,
    request: LegacyMigrationConflictResolveRequest,
    db: Session = Depends(get_db),
):
    try:
        return resolve_legacy_migration_conflict(
            db, conflict_id=conflict_id, decision=request.decision,
        )
    except ValueError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error


@router.get("/categories")
def get_categories(db: Session = Depends(get_db)):
    return list_categories(db)


@router.get("/paths")
def get_paths(
    major: str,
    minor: str,
    level: str = Query(..., pattern="^(primary|secondary|name)$"),
    primary: str = "",
    secondary: str = "",
    query: str = "",
    db: Session = Depends(get_db),
):
    try:
        return list_category_paths(
            db,
            major=major,
            minor=minor,
            level=level,
            primary=primary,
            secondary=secondary,
            query=query,
        )
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error


@router.get("/skus")
def get_skus(
    query: str = "",
    limit: int = Query(20, ge=1, le=100),
    db: Session = Depends(get_db),
):
    return search_skus(db, query=query, limit=limit)


@router.get("/original-parameter-sources")
def get_original_parameter_sources(
    standard_path: str = Query(..., min_length=1, max_length=800),
    source_name: str = Query(..., min_length=1, max_length=800),
    db: Session = Depends(get_db),
):
    try:
        return original_parameter_sources(db, standard_path=standard_path, source_name=source_name)
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error


@router.get("/skus/{sku}")
def get_sku_detail(sku: str, db: Session = Depends(get_db)):
    try:
        return sku_detail(db, sku)
    except ValueError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
