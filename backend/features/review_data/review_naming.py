"""审核表文件命名。"""

import re
from collections.abc import Iterable


INVALID_FILENAME_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


def build_review_filename(
    categories: Iterable[object],
    fallback: str = "参数",
) -> str:
    """按首个有效产品分类生成与飞书数据表同名的审核表文件名。"""
    category = ""
    for value in categories:
        category = str(value or "").strip()
        if category:
            break

    base_name = category or str(fallback or "参数").strip() or "参数"
    base_name = INVALID_FILENAME_CHARS.sub("_", base_name).strip(" .") or "参数"
    return f"{base_name[:120]}.xlsx"


def sanitize_uploaded_review_filename(filename: object) -> str:
    """清理上传文件名，同时保留用于定位飞书数据表的业务名称。"""
    raw_name = str(filename or "").strip()
    if not raw_name or raw_name in {".", ".."}:
        raise ValueError("审核表文件名不能为空")
    if INVALID_FILENAME_CHARS.search(raw_name):
        raise ValueError("审核表文件名不能包含路径或 Windows 非法字符")

    if not raw_name.lower().endswith(".xlsx"):
        raise ValueError("审核表仅支持 .xlsx 文件")

    stem = raw_name[:-5].strip(" .")
    if not stem:
        raise ValueError("审核表文件名必须包含飞书数据表名称")
    return f"{stem[:120]}.xlsx"


def sanitize_uploaded_review_archive_filename(filename: object) -> str:
    """校验审核表 ZIP 文件名并阻止路径注入。"""
    raw_name = str(filename or "").strip()
    if not raw_name or raw_name in {".", ".."}:
        raise ValueError("审核 ZIP 文件名不能为空")
    if INVALID_FILENAME_CHARS.search(raw_name):
        raise ValueError("审核 ZIP 文件名不能包含路径或 Windows 非法字符")
    if not raw_name.lower().endswith(".zip"):
        raise ValueError("批量审核产物仅支持 .zip 文件")
    stem = raw_name[:-4].strip(" .")
    if not stem:
        raise ValueError("审核 ZIP 文件名不能为空")
    return f"{stem[:120]}.zip"
