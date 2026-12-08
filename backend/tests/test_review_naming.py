"""审核表命名测试。"""

import pytest

from features.review_data.review_naming import (
    build_review_filename,
    sanitize_uploaded_review_filename,
)


def test_review_filename_uses_first_category():
    categories = ["E1倒换设备", "E1切换器"]

    assert build_review_filename(categories) == "E1倒换设备.xlsx"


def test_review_filename_replaces_unsafe_characters():
    assert build_review_filename(['E1/倒换:*?"设备']) == "E1_倒换____设备.xlsx"


def test_review_filename_uses_safe_fallback():
    assert build_review_filename([], "任务/一") == "任务_一.xlsx"


def test_uploaded_review_filename_preserves_table_name_and_blocks_empty_stem():
    assert sanitize_uploaded_review_filename("E1倒换设备.xlsx") == "E1倒换设备.xlsx"
    with pytest.raises(ValueError, match="不能包含路径"):
        sanitize_uploaded_review_filename("../E1倒换设备.xlsx")

    with pytest.raises(ValueError, match="必须包含飞书数据表名称"):
        sanitize_uploaded_review_filename(".xlsx")
