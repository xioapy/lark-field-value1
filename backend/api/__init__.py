"""
API 路由包
"""
# 子模块由调用方显式导入，查询服务不应顺带加载任务、OCR 和同步路由。
__all__ = ["tasks", "files", "config", "sse", "sync", "field_mappings", "field_mapping_groups", "detail_catalog"]
