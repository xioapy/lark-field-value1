"""审核表保留行必填字段测试。"""

import pytest
from fastapi import HTTPException

from api.tasks import validate_retained_review_rows


HEADERS = ["一级", "二级", "参数名称", "参数值", "是否新增", "人工保留"]


def test_retained_row_does_not_require_parameter_value_when_only_creating_fields():
    validate_retained_review_rows(
        HEADERS,
        [("产品规格信息", "接口参数", "E1接口", " ", True, True)],
    )


def test_retained_row_requires_parameter_hierarchy():
    with pytest.raises(HTTPException) as error:
        validate_retained_review_rows(
            HEADERS,
            [("产品规格信息", " ", "E1接口", "值", True, True)],
        )

    assert error.value.status_code == 400
    assert error.value.detail == "审核表第 2 行将创建飞书字段，但缺少必填字段: 二级"


def test_excluded_row_may_leave_business_fields_blank():
    validate_retained_review_rows(
        HEADERS,
        [(None, None, None, None, None, False)],
    )


def test_non_new_retained_row_is_also_validated():
    with pytest.raises(HTTPException):
        validate_retained_review_rows(
            HEADERS,
            [(None, None, None, None, False, "TRUE")],
        )


@pytest.mark.parametrize("missing_index", range(3))
def test_each_field_name_part_is_required_for_retained_row(missing_index):
    row = ["产品规格信息", "接口参数", "E1接口", None, True, True]
    row[missing_index] = None

    with pytest.raises(HTTPException):
        validate_retained_review_rows(HEADERS, [tuple(row)])
