"""全局字段映射查询、导出与完整快照覆盖。"""

from __future__ import annotations

from pathlib import Path

from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse
from sqlalchemy.orm import Session

from config import settings
from database import get_db
from features.field_review.similarity_group_service import current_mapping_version, list_groups
from features.review_data.mapping_excel_v5 import export_v5_workbook, preview_catalog, replace_catalog


router = APIRouter(prefix="/api/field-mappings", tags=["field-mappings"])
MAX_MAPPING_FILE_SIZE = 20 * 1024 * 1024


async def _read_excel(file: UploadFile) -> bytes:
    filename = str(file.filename or "")
    if Path(filename).suffix.lower() != ".xlsx":
        raise HTTPException(status_code=400, detail="只支持 .xlsx 映射文件")
    content = await file.read(MAX_MAPPING_FILE_SIZE + 1)
    await file.close()
    if not content:
        raise HTTPException(status_code=400, detail="上传文件为空")
    if len(content) > MAX_MAPPING_FILE_SIZE:
        raise HTTPException(status_code=413, detail="映射文件不能超过 20 MB")
    return content


@router.get("/summary")
def get_global_mapping_summary(db: Session = Depends(get_db)):
    groups = list_groups(db, page=1, page_size=1)
    return {
        "enabled": groups["total"],
        "disabled": 0,
        "conflict": 0,
        "version": current_mapping_version(db),
        "format_version": 5,
    }


@router.get("/export")
def download_global_mappings(db: Session = Depends(get_db)):
    output = settings.EXPORTS_DIR / "全局字段映射.xlsx"
    export_v5_workbook(db, output)
    return FileResponse(
        str(output),
        filename="全局字段映射.xlsx",
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )


@router.post("/replace-preview")
async def preview_replace(file: UploadFile = File(...), db: Session = Depends(get_db)):
    content = await _read_excel(file)
    try:
        return preview_catalog(db, content)
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error


@router.post("/replace")
async def replace_mappings(
    file: UploadFile = File(...),
    expected_hash: str = Form(...),
    expected_version: int = Form(...),
    db: Session = Depends(get_db),
):
    filename = str(file.filename or "全局字段映射.xlsx")
    content = await _read_excel(file)
    try:
        return replace_catalog(
            db,
            content,
            expected_hash=expected_hash,
            expected_version=expected_version,
            source_file=filename,
        )
    except ValueError as error:
        raise HTTPException(status_code=409 if "重新预检" in str(error) else 400, detail=str(error)) from error
