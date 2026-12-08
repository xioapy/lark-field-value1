# 字段审核数据

`meeting_workbook.py` 管会议审核 Excel 契约。每小类一个审核工作表，附来源明细及隐藏系统信息；只包含本批所选原字段，原图和图文疑问嵌入对应行，备注列保持可填写。旧版八列会议表仍可导入。原序号在拆分行中重复。导入只解析会议决定及文字备注，来源身份与实际 SKU 值由服务端清单校验和提供。审核列禁止公式，超大文件与压缩包展开体积受限。具体流程见字段审核功能说明。

负责把审核结果保存为 Excel、JSON 等产物，并读取参数填写导入表。它保存结果，不决定字段映射规则。

主要代码：`mapping_excel.py`、`mapping_excel_v5.py` 管映射表；`review_artifacts.py`、`review_naming.py` 管审核文件；`field_import_workbook.py` 管导入表；`field_task_artifacts.py` 管任务文件；`traceability.py` 管参数来源追溯。

重点测试：`backend/tests/test_review_artifacts.py`、`test_review_excel_structure.py`、`test_review_required_fields.py`。修改列名、隐藏工作表或目录结构时，要检查旧产物是否还能打开。
