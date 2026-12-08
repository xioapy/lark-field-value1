"""创建任务请求校验测试。"""

import pytest
from pydantic import ValidationError

from models.task import TaskCreate


@pytest.mark.parametrize("payload", [{}, {"sku_file": None}, {"sku_file": ""}, {"sku_file": "   "}])
def test_task_create_requires_non_empty_sku_file(payload):
    with pytest.raises(ValidationError):
        TaskCreate(name="校验测试", **payload)


def test_task_create_strips_sku_file_whitespace():
    task = TaskCreate(name="校验测试", sku_file="  data/uploads/e1.xlsx  ")

    assert task.sku_file == "data/uploads/e1.xlsx"
