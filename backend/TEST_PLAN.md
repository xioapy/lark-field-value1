# 后端 + 端到端 Pipeline 测试手册

> ⚠️ 临时文档，测试完成后删除。

## 测试目标

1. 启动 FastAPI 后端并验证所有 HTTP 接口
2. 验证端到端 Pipeline：图片处理 → 参数提取 → 合并 → 审核表生成
3. 验证飞书同步模块可以正常加载（不实际执行，需要 lark-cli 登录态）

## 环境前置

- Python 3.12 venv: `backend/.venv/`
- 后端 `.env` 已配置 DashScope API Key
- 数据库文件: `data/tasks.db`（SQLite，自动建表）

## 测试步骤

### Step 1 - 后端启动验证

```powershell
cd d:\project\BOYANG\yunying\lark-field-value\backend
.venv\Scripts\python.exe -m uvicorn main:app --host 127.0.0.1 --port 8000
```

预期：
- 服务监听 8000 端口
- 数据库自动初始化
- `/health` 返回 `{"status": "healthy"}`
- `/docs` 显示 Swagger UI

### Step 2 - HTTP 接口验证

| 方法 | 路径 | 预期 |
|------|------|------|
| GET | `/` | 返回服务信息 |
| GET | `/health` | `{"status": "healthy"}` |
| GET | `/api/config` | 返回当前配置 |
| PUT | `/api/config` | 更新配置 |
| POST | `/api/files/upload` | 上传 xlsx |
| POST | `/api/tasks` | 创建任务 |
| GET | `/api/tasks` | 任务列表 |
| GET | `/api/tasks/{id}` | 任务详情 |
| POST | `/api/tasks/{id}/run` | 启动执行 |
| GET | `/api/tasks/{id}/result` | 获取结果 |
| GET | `/api/tasks/{id}/review-excel` | 下载审核表 |
| GET | `/api/tasks/{id}/stream` | SSE 进度流 |
| POST | `/api/tasks/{id}/sync` | 飞书同步 |
| GET | `/api/tasks/sync/auth-status` | 飞书认证状态 |
| GET | `/api/tasks/{id}/lark-tables` | 飞书表格列表 |

### Step 3 - 端到端 Pipeline 验证

不依赖飞书，只跑核心数据流程：

1. 创建测试 SKU 表（参数图路径模式，路径指向已存在的样本图）
2. 创建测试新增字段表
3. 通过 `/api/tasks` 创建任务（mode=`long-image`）
4. 调用 `/api/tasks/{id}/run` 触发后台执行
5. 轮询 `/api/tasks/{id}` 直到 status=`completed`
6. 验证：
   - `result_file` 指向 `{task_id}_result.json`，含 `parameters` 列表
   - `review_file` 指向 `data/exports/{name}_审核表.xlsx`，列头符合预期
7. 删除任务清理

### Step 4 - 飞书同步模块加载验证

不需要真正同步，只验证：

- `LarkClient` 可实例化
- `check_auth_status()` 返回结构正确（auth=false 是预期，因为可能未登录）

## 测试产物

- `data/tasks/<task_id>_result.json`
- `data/exports/<task_name>_审核表.xlsx`
- 临时上传文件: `data/uploads/`

## 清理

- 删除数据库任务行
- 删除测试 Excel
- 删除本测试文档