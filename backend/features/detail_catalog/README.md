# 详情页查询目录

负责建立和查询 SKU 的详情字段目录，提供路径索引与历史数据迁移。

导入 SKU 分类时只更新分类与路径索引，不再根据小类的一致结果生成大类映射规则；响应中的 `major_rule_changes` 保留为兼容字段，固定返回 0。

主要代码：`detail_catalog_service.py` 管目录，`detail_path_index_service.py` 管参数路径索引，`legacy_detail_catalog_migration_service.py` 管历史目录迁移。HTTP 入口在 `backend/api/detail_catalog.py`；设计部只读入口在 `backend/design_app.py` 和 `design_server.py`。

重点测试：`backend/tests/test_detail_catalog.py`、`test_detail_catalog_api.py`、`test_design_viewer.py`。迁移与回填须兼顾已存在的历史任务。
