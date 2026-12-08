"""
文件上传 API
"""
from fastapi import APIRouter, UploadFile, File, HTTPException, Query
from pathlib import Path
import re
import shutil
import uuid
from datetime import datetime

from config import settings

router = APIRouter(prefix="/api/files", tags=["files"])

CATEGORY_PATTERN = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
UPLOAD_FILENAME_PATTERN = re.compile(r"^\d{14}_[0-9a-f]{8}\.(xlsx|xls)$")
ADD_FIELD_FILENAME_PATTERN = re.compile(r"^(.+)-新增参数\.xlsx$")
MAX_DIRECTORY_FILES = 200
MAX_DIRECTORY_TOTAL_SIZE = 500 * 1024 * 1024


def resolve_upload_dir(category: str) -> Path:
    """解析受控上传目录，拒绝路径穿越和非常规分类名。"""
    if not CATEGORY_PATTERN.fullmatch(category or ""):
        raise HTTPException(status_code=400, detail="无效的上传分类")
    upload_root = (settings.DATA_DIR / "uploads").resolve()
    upload_dir = (upload_root / category).resolve()
    if not upload_dir.is_relative_to(upload_root):
        raise HTTPException(status_code=400, detail="无效的上传分类")
    return upload_dir


@router.post("/upload")
async def upload_file(
    file: UploadFile = File(...),
    category: str = "general"
):
    """上传文件"""
    # 验证文件类型
    allowed_extensions = {".xlsx", ".xls"}
    file_ext = Path(file.filename or "").suffix.lower()
    
    if file_ext not in allowed_extensions:
        raise HTTPException(
            status_code=400, 
            detail=f"不支持的文件类型，仅支持: {', '.join(allowed_extensions)}"
        )
    
    # 生成唯一文件名
    unique_id = str(uuid.uuid4())[:8]
    timestamp = datetime.now().strftime("%Y%m%d%H%M%S")
    new_filename = f"{timestamp}_{unique_id}{file_ext}"
    
    # 创建上传目录
    upload_dir = resolve_upload_dir(category)
    upload_dir.mkdir(parents=True, exist_ok=True)
    
    # 保存文件
    file_path = upload_dir / new_filename
    with open(file_path, "wb") as buffer:
        shutil.copyfileobj(file.file, buffer)
    
    return {
        "filename": file.filename,
        "saved_as": new_filename,
        "path": str(file_path),
        "size": file_path.stat().st_size,
        "kind": "file",
    }


@router.post("/upload-directory")
async def upload_directory(
    files: list[UploadFile] = File(...),
    category: str = "add-fields",
    directory_name: str = Query(default="新增参数目录", max_length=120),
):
    """上传新增参数目录，保留业务文件名用于后续分类匹配。"""
    if not files:
        raise HTTPException(status_code=400, detail="目录中没有可上传的文件")
    if len(files) > MAX_DIRECTORY_FILES:
        raise HTTPException(
            status_code=400,
            detail=f"目录中的文件数量不能超过 {MAX_DIRECTORY_FILES} 个",
        )

    safe_names: list[str] = []
    seen_names: set[str] = set()
    for upload in files:
        raw_name = str(upload.filename or "").strip()
        if Path(raw_name).name != raw_name or not ADD_FIELD_FILENAME_PATTERN.fullmatch(raw_name):
            raise HTTPException(
                status_code=400,
                detail=f"新增参数目录文件名必须为“分类-新增参数.xlsx”: {raw_name or '空文件名'}",
            )
        key = raw_name.casefold()
        if key in seen_names:
            raise HTTPException(status_code=400, detail=f"目录中存在重复文件名: {raw_name}")
        seen_names.add(key)
        safe_names.append(raw_name)

    upload_root = resolve_upload_dir(category)
    timestamp = datetime.now().strftime("%Y%m%d%H%M%S")
    unique_id = uuid.uuid4().hex[:8]
    target_dir = (upload_root / f"{timestamp}_{unique_id}").resolve()
    if not target_dir.is_relative_to(upload_root):
        raise HTTPException(status_code=400, detail="无效的上传目录")

    target_dir.mkdir(parents=True, exist_ok=False)
    total_size = 0
    try:
        for upload, safe_name in zip(files, safe_names, strict=True):
            target = target_dir / safe_name
            with target.open("wb") as output:
                shutil.copyfileobj(upload.file, output)
            total_size += target.stat().st_size
            if total_size > MAX_DIRECTORY_TOTAL_SIZE:
                raise HTTPException(
                    status_code=400,
                    detail="新增参数目录总大小不能超过 500 MB",
                )
    except Exception:
        shutil.rmtree(target_dir, ignore_errors=True)
        raise
    finally:
        for upload in files:
            upload.file.close()

    display_name = Path(directory_name.strip() or "新增参数目录").name
    return {
        "filename": display_name,
        "saved_as": target_dir.name,
        "path": str(target_dir),
        "size": total_size,
        "kind": "directory",
        "file_count": len(safe_names),
        "files": safe_names,
    }


@router.get("/uploads/{category}/{filename}")
async def get_uploaded_file(category: str, filename: str):
    """获取上传的文件"""
    from fastapi.responses import FileResponse
    
    upload_dir = resolve_upload_dir(category)
    if not UPLOAD_FILENAME_PATTERN.fullmatch(filename or ""):
        raise HTTPException(status_code=400, detail="无效的上传文件名")
    file_path = (upload_dir / filename).resolve()
    if not file_path.is_relative_to(upload_dir):
        raise HTTPException(status_code=400, detail="无效的上传文件名")
    
    if not file_path.exists():
        raise HTTPException(status_code=404, detail="文件不存在")
    
    return FileResponse(
        path=str(file_path),
        filename=filename,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    )
