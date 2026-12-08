# 每修复一个问题后先交付用户验收，用户明确验收通过后，再使用中文提交说明提交并推送当前工作树分支；不主动同步或合并到主分支。

## 验收与人工确认

- 每次需要验收的改动，都要在运行中的项目 Web 页面按真实用户路径完成端到端验证，从入口操作到结果展示；单元测试、接口测试或截图不能替代网页验收。
- 不单独生成验收网页或静态演示页。使用项目现有网页，将流程推进到用户可见的待验收进度，并保留当前页面供人工核对。
- 向用户说明页面地址、已完成的操作及可见结果；必须等待用户明确确认，才能标记验收通过或进入下一阶段。无法完成端到端验证时，说明阻碍及未验收范围。

## 项目导航

- 先读 `README.md` 了解如何启动，读 `docs/架构总览.md` 了解业务流程。详细业务说明只维护在对应功能的 `README.md`。
- SKU 字段映射、相似组、字段排序与人工审核：`backend/features/field_review/AGENTS.md`。
- 审核表、导入表、草稿产物与追溯：`backend/features/review_data/AGENTS.md`。
- 参数图定位、OCR/AI 提取与参数合并：`backend/features/parameter_extraction/AGENTS.md`。
- 参数值审核与填写：`backend/features/value_fill/AGENTS.md`。
- 详情图模板、素材、预览与生成：`backend/features/product_detail/AGENTS.md`。
- 详情页 SKU 查询与目录索引：`backend/features/detail_catalog/AGENTS.md`。
- 飞书同步与设计部数据同步：`backend/features/lark_sync/AGENTS.md`。
- 跨功能任务编排、重跑与取消：`backend/features/workflow/AGENTS.md`。
- 前端页面和组件：`frontend/AGENTS.md`。
- 多功能共用的参数路径与匹配工具：`backend/features/shared/AGENTS.md`。
- `backend/api/` 负责 HTTP 接口，`backend/features/` 负责业务逻辑；跨功能调用时先检查接口和数据格式。
- `experiments/` 是历史实验，不属于当前生产流程；`data/` 的保留与清理规则见 `docs/数据清理规则.md`。

## 工作树开发约定

- 此工作树测试前端使用 `http://localhost:3003`，后端使用 `http://localhost:8003`；`3000/8000` 和 `3001/8001` 可能由主工作区或其他测试实例使用，禁止停止、占用或清理这些端口。
- 使用 `scripts/start_test.bat`（或 `pwsh.exe -NoProfile -ExecutionPolicy Bypass -File scripts/start_test.ps1`）启动并行实例；不要用会回收 `3000/8000` 的 `scripts/start.bat`。
- 此工作树审核任务固定使用 `data/test-runtime/sku-mapping-realtest-20261031` 中的数据库、tasks 和 exports；启动时不得切换到上级 `data/test-runtime` 的另一份数据库。`-SkipFrontend` 只重启8003，保留3003。
- 每次只推进一个问题，完成修复和验证后停在待用户验收状态；用户明确验收通过后才提交并推送，再推进下一项。任务文档同步记录状态、审核产物、验收结论和提交号。
- 参数图图片提取修复按 `docs/tasks/参数图图片提取修复-task.md` 顺序执行。
