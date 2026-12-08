# 飞书参数字段管理系统

读取飞书指定数据表和视图中的全部 SKU → 审核字段映射与排序 → 审核新增字段 → 批量填写参数值。

## 快速开始

### 1. 安装依赖

```bat
scripts\install.bat
```

### 2. 配置环境变量

复制 `backend/.env.example` 为 `backend/.env`，填入你的 API Key：

```env
# DashScope API Key（必填）
DASHSCOPE_API_KEY=your_api_key_here

# 飞书应用配置（可选，用于飞书同步）
LARK_APP_ID=your_lark_app_id
LARK_APP_SECRET=your_lark_app_secret
```

### 3. 启动服务

```bat
scripts\start.bat
```

服务启动后访问：
- 前端：http://localhost:3000
- 后端：http://localhost:8000
- API 文档：http://localhost:8000/docs

若后端启动在 `PRAGMA journal_mode=WAL` 处出现 `disk I/O error`，先保全 `data/tasks.db` 和仍存在的同名 `-wal`、`-shm` 文件，再检查占用及数据库一致性。WAL/SHM 不纳入 Git，不能用仓库中的旧日志覆盖当前数据库，也不要直接删除可能尚未回写的 WAL。详见 `docs/数据清理规则.md`。

## 使用流程

系统提供三个可以独立运行、也可以前后衔接的任务：

1. **SKU 字段审核**：填写飞书链接，处理链接指定数据表和视图中的全部 SKU；链接未指定数据表或视图时，在页面中选择。完成字段映射和字段排序审核后，导出 SKU 字段审核表与参数填写导入表。
2. **新增参数字段审核**：上传新增字段表和参数填写导入表，或从 SKU 字段审核任务直接继续。映射后的新增字段按一级、二级插入末尾，禁止创建全新一级；导出完整审核表与更新后的参数填写导入表。
3. **填写参数值**：上传参数填写导入表，或从新增参数字段审核任务直接继续。创建缺失字段后，按 SKU 覆盖写入已有值，并回读校验写入结果。

字段映射审核前，AI 会先排列待审核原字段，让品牌、型号等通用字段靠前、相似字段尽量相邻；只改变审核列表次序。后续字段排序仍依据当前飞书数据表中全部 SKU 的原始字段次序统计，不复用其他数据表的排序。排序审核页展示覆盖 SKU 数、中位位置、排序置信度和冲突证据，并支持人工拖拽调整。

## 项目结构

```
lark-field-value/
├── frontend/           # Next.js 前端；app/ 管页面地址，features/ 管页面实现
├── backend/            # FastAPI 后端；features/ 按业务功能组织代码
│   └── features/       # 字段审核、参数提取、填写、详情图等
├── docs/架构总览.md     # 功能关系与代码入口
├── experiments/        # 历史实验、样本与评测产物
├── data/               # 数据存储
│   ├── tasks/          # 任务 JSON
│   └── exports/        # 导出的 Excel
└── scripts/            # 启动脚本
```

## 技术栈

- **前端**：Next.js + React + shadcn/ui + TailwindCSS
- **后端**：FastAPI + SQLAlchemy + SQLite
- **大模型**：LangChain + DashScope (通义千问)
- **浏览器自动化**：Playwright

## 开发

### 后端开发

```bash
cd backend
uv sync
uv run uvicorn main:app --reload --port 8000
```

### 前端开发

```bash
cd frontend
npm install
npm run dev
```

## Excel 产物说明

### SKU 字段审核表

| 列名 | 类型 | 说明 |
|------|------|------|
| 一级 | 文本 | 一级分类 |
| 二级 | 文本 | 二级分类 |
| 参数名称 | 文本 | 参数字段名称 |
| 参数值 | 文本 | 全部 SKU 中的首个非空示例值 |

### 新增参数字段审核表

| 列名 | 类型 | 说明 | 默认值 |
|------|------|------|--------|
| 一级 | 文本 | 一级分类 | - |
| 二级 | 文本 | 二级分类 | - |
| 参数名称 | 文本 | 参数名称 | - |
| 参数值 | 文本 | 参数值（可编辑修改） | - |
| 是否新增 | 布尔 | 新增字段标记 | 自动 |
| 人工保留 | 布尔 | 审核标记 | TRUE |

`是否新增` 标识实际新增到当前表结构的字段；`人工保留` 默认为 `TRUE`。

### 参数填写导入表

- 每个飞书数据表对应一个可见工作表，每行一个 SKU，每个参数字段一列。
- `record_id` 列隐藏保存，用于写回时准确定位飞书记录。
- `_字段定义` 与 `_系统信息` 工作表隐藏保存字段顺序、层级、飞书链接、数据表和视图等契约信息。
- 新增字段若能映射到已有 SKU 参数，使用各 SKU 的实际参数值；只有未被映射的新增字段才使用 `参考:<新增参数值>`。
