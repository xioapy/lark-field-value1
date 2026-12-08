"""设计部固定版本查询服务：只读已审核目录，不运行任务、迁移或回填。"""
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from api import detail_catalog
from config import settings
from database import SessionLocal, get_db


def readonly_db():
    with SessionLocal() as db:
        db.connection().exec_driver_sql("PRAGMA query_only = ON")
        db.info["detail_catalog_read_only"] = True
        yield db


app = FastAPI(title="设计部字段查询", docs_url=None, redoc_url=None, openapi_url=None)
app.dependency_overrides[get_db] = readonly_db
app.add_middleware(
    CORSMiddleware, allow_origin_regex=settings.CORS_ALLOW_ORIGIN_REGEX,
    allow_methods=["GET"], allow_headers=["*"],
)
for path, endpoint in (
    ("categories", detail_catalog.get_categories),
    ("paths", detail_catalog.get_paths),
    ("skus", detail_catalog.get_skus),
    ("skus/{sku}", detail_catalog.get_sku_detail),
    ("original-parameter-sources", detail_catalog.get_original_parameter_sources),
):
    app.add_api_route(f"/api/detail-catalog/{path}", endpoint, methods=["GET"])


@app.get("/health")
def health():
    return {"status": "healthy", "mode": "design"}
