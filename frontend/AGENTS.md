# 前端导航

- 页面地址在 `app/`，页面实现与专属组件在 `features/`：`field-review/` 审核、`value-fill/` 填值、`product-detail/` 详情图、`detail-catalog/` 查询、`lark-sync/` 同步、`workflow/` 任务、`parameter-extraction/` 参数图展示。
- 通用组件在 `components/`，HTTP 接口与类型目前在 `lib/api.ts`。修改接口时同步检查后端 `backend/api/` 和相关功能的 `README.md`。
- 新增页面说明优先补在对应后端功能 `README.md`，避免前后端各维护一份重复流程。
