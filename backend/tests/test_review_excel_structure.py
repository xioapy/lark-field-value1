"""审核表导出结构测试。"""

import openpyxl

from models.task import Parameter
from features.workflow.task_executor import TaskExecutor


def test_generated_review_uses_native_booleans_and_parameter_hierarchy(tmp_path):
    review_path = tmp_path / "E1倒换设备.xlsx"
    executor = TaskExecutor.__new__(TaskExecutor)
    executor._generate_review_excel(
        [
            Parameter(
                一级="产品规格信息",
                二级="产品概述",
                参数名称="产品名称",
                参数值="2路E1(2M)切换器",
                是否新增=True,
                人工保留=True,
            )
        ],
        review_path,
    )

    workbook = openpyxl.load_workbook(review_path, data_only=True)
    try:
        worksheet = workbook.active
        assert [cell.value for cell in worksheet[1]] == [
            "一级", "二级", "参数名称", "参数值", "是否新增", "人工保留",
        ]
        assert [cell.value for cell in worksheet[2]] == [
            "产品规格信息", "产品概述", "产品名称", "2路E1(2M)切换器", True, True,
        ]
        assert worksheet["E2"].data_type == "b"
        assert worksheet["F2"].data_type == "b"
    finally:
        workbook.close()
