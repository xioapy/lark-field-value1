"""审核表批量产物的校验、解包与枚举。"""

from __future__ import annotations

from collections.abc import Iterable
from pathlib import Path, PurePosixPath
import shutil
import uuid
import zipfile

import openpyxl

from features.review_data.review_naming import sanitize_uploaded_review_filename
from features.lark_sync.syncer import is_review_row_retained


REVIEW_HEADERS = ["一级", "二级", "参数名称", "参数值", "是否新增", "人工保留"]
RETAINED_REQUIRED_FIELDS = ["一级", "二级", "参数名称"]
MAX_REVIEW_FILES = 200
MAX_ARCHIVE_UNCOMPRESSED_SIZE = 500 * 1024 * 1024


def _is_blank(value: object) -> bool:
    return value is None or (isinstance(value, str) and not value.strip())


def validate_review_workbook(path: Path) -> int:
    """校验审核表结构和保留行，返回非空数据行数。"""
    try:
        workbook = openpyxl.load_workbook(path, read_only=True, data_only=True)
    except Exception as error:
        raise ValueError(f"无法读取审核表 {path.name}: {error}") from error

    try:
        worksheet = workbook.active
        headers = [cell.value for cell in worksheet[1]]
        missing_headers = [header for header in REVIEW_HEADERS if header not in headers]
        if missing_headers:
            raise ValueError(
                f"审核表 {path.name} 缺少必填列: {', '.join(missing_headers)}"
            )

        row_count = 0
        for row_number, row in enumerate(
            worksheet.iter_rows(min_row=2, values_only=True),
            start=2,
        ):
            if any(value is not None for value in row):
                row_count += 1
            values = dict(zip(headers, row))
            if not is_review_row_retained(values.get("人工保留")):
                continue
            missing = [
                field
                for field in RETAINED_REQUIRED_FIELDS
                if _is_blank(values.get(field))
            ]
            if missing:
                raise ValueError(
                    f"审核表 {path.name} 第 {row_number} 行将创建飞书字段，"
                    f"但缺少必填字段: {', '.join(missing)}"
                )
        return row_count
    finally:
        workbook.close()


def list_review_workbooks(path: Path) -> list[Path]:
    """把单个 Excel 或审核表目录解析为稳定排序的文件列表。"""
    if path.is_file() and path.suffix.lower() == ".xlsx":
        return [path]
    if path.is_dir():
        files = sorted(
            (item for item in path.iterdir() if item.is_file() and item.suffix.lower() == ".xlsx"),
            key=lambda item: item.name.casefold(),
        )
        if not files:
            raise ValueError("审核表目录中没有 .xlsx 文件")
        return files
    if path.suffix.lower() == ".zip":
        raise ValueError("请先上传审核后的 ZIP，再执行同步")
    raise ValueError("审核输入必须是 .xlsx 文件、ZIP 或审核表目录")


def save_review_files(
    sources: Iterable[tuple[str, object]],
    destination_root: Path,
) -> tuple[Path, list[dict[str, object]]]:
    """保存浏览器目录中的多个审核表，并完成统一校验。"""
    entries = list(sources)
    if not entries:
        raise ValueError("请选择至少一个审核表")
    if len(entries) > MAX_REVIEW_FILES:
        raise ValueError(f"审核表数量不能超过 {MAX_REVIEW_FILES} 个")

    safe_names: list[str] = []
    seen: set[str] = set()
    for raw_name, _stream in entries:
        safe_name = sanitize_uploaded_review_filename(raw_name)
        key = safe_name.casefold()
        if key in seen:
            raise ValueError(f"存在重复审核表文件名: {safe_name}")
        seen.add(key)
        safe_names.append(safe_name)

    destination = destination_root / f"review-upload-{uuid.uuid4().hex}"
    destination.mkdir(parents=True, exist_ok=False)
    details: list[dict[str, object]] = []
    try:
        for (raw_name, stream), safe_name in zip(entries, safe_names, strict=True):
            target = destination / safe_name
            with target.open("wb") as output:
                shutil.copyfileobj(stream, output)
            details.append({
                "filename": safe_name,
                "row_count": validate_review_workbook(target),
                "size": target.stat().st_size,
            })
        return destination, details
    except Exception:
        shutil.rmtree(destination, ignore_errors=True)
        raise


def extract_review_zip(zip_path: Path, destination_root: Path) -> tuple[Path, list[dict[str, object]]]:
    """安全解包审核 ZIP；只接受其中的 .xlsx 普通文件。"""
    try:
        archive = zipfile.ZipFile(zip_path)
    except (OSError, zipfile.BadZipFile) as error:
        raise ValueError(f"无法读取审核 ZIP: {error}") from error

    with archive:
        members = [member for member in archive.infolist() if not member.is_dir()]
        if not members:
            raise ValueError("审核 ZIP 中没有文件")
        if len(members) > MAX_REVIEW_FILES:
            raise ValueError(f"审核 ZIP 中的文件数量不能超过 {MAX_REVIEW_FILES} 个")
        if sum(member.file_size for member in members) > MAX_ARCHIVE_UNCOMPRESSED_SIZE:
            raise ValueError("审核 ZIP 解压后的总大小超过 500 MB")

        names_and_streams: list[tuple[str, object]] = []
        opened_streams: list[object] = []
        try:
            for member in members:
                member_path = PurePosixPath(member.filename.replace("\\", "/"))
                if member_path.is_absolute() or ".." in member_path.parts:
                    raise ValueError(f"审核 ZIP 包含不安全路径: {member.filename}")
                if member_path.suffix.lower() != ".xlsx":
                    raise ValueError(f"审核 ZIP 只能包含 .xlsx 文件: {member.filename}")
                stream = archive.open(member)
                opened_streams.append(stream)
                names_and_streams.append((member_path.name, stream))
            try:
                return save_review_files(names_and_streams, destination_root)
            except (OSError, RuntimeError, zipfile.BadZipFile) as error:
                raise ValueError(f"无法解压审核 ZIP: {error}") from error
        finally:
            for stream in opened_streams:
                stream.close()
