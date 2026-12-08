"""参数图生成、模板和素材 API。"""

from __future__ import annotations

import json
from pathlib import Path
from subprocess import TimeoutExpired
from typing import Any, Literal
from urllib.parse import quote

from fastapi import APIRouter, BackgroundTasks, Depends, File, Form, HTTPException, Query, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, Response
from pydantic import BaseModel, Field, StrictInt
from sqlalchemy.orm import Session
from sqlalchemy.exc import IntegrityError, OperationalError

from config import settings
from components.lark_client import LarkApiError
from database import get_db
from models.task import TaskStatus
from features.product_detail.asset_store import FONT_LIMIT, IMAGE_LIMIT
from features.product_detail.models import TemplateConfig
from features.product_detail.renderer import builtin_font_file
from features.product_detail.template_package import export_package, import_package, referenced_asset_ids
from schemas.task import (
    ProductDetailDesignBinding, ProductDetailNamedTemplate, ProductDetailPreflightCache,
    ProductDetailSkuDesign, ProductDetailTemplate, Task, TaskConfigSnapshot,
)
from features.product_detail.product_detail_service import (
    asset_store, claim_legacy_editor_draft, create_generation_task, export_preview, load_editor_draft, load_template, preflight, preview_html,
    run_generation_task, save_category_order, save_editor_draft, save_template,
)
from features.product_detail.visual_attachment_service import (
    create_visual_sync_task, run_approve_visual_sync_pilot, run_visual_sync_pilot, visual_review,
)
from features.product_detail import batch_service
from features.product_detail import sku_batch_service
from features.product_detail import order_service
from features.product_detail import caption_replacements
from features.product_detail import design_gallery, design_templates, design_workbench
from features.value_fill.fill_markdown_resume_service import normalize_rerun_skus


router = APIRouter(prefix="/api/product-detail", tags=["product-detail"])


class LarkButtonSetupRequest(BaseModel):
    lark_url: str = Field(min_length=1, max_length=4096)


@router.post("/lark-button-setup")
def configure_lark_image_buttons(request: LarkButtonSetupRequest):
    from features.product_detail.lark_button_setup import configure_base

    try:
        return configure_base(request.lark_url.strip())
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from None
    except (LarkApiError, TimeoutExpired):
        raise HTTPException(status_code=502, detail="无法读取多维表或中转队列配置，请检查飞书授权和访问权限") from None


class SourceRequest(BaseModel):
    lark_url: str = Field(min_length=1)
    table_id: str = Field(min_length=1)
    table_name: str = ""
    view_id: str = Field(min_length=1)
    sku_field: str = Field(min_length=1)
    name_field: str = ""
    model_field: str = ""
    template_mode: Literal["global", "category"] = "global"
    name: str = ""
    task_id: str = ""
    field_decisions: dict[str, str] = Field(default_factory=dict)
    field_signature: str = ""


class PreviewRequest(BaseModel):
    record: dict[str, Any]
    template: dict[str, Any]
    global_order: list[str]


class TemplateSaveRequest(BaseModel):
    template: dict[str, Any]
    expected_version: int | None = None


class DraftSaveRequest(BaseModel):
    payload: dict[str, Any]
    task_id: str = ""


class CategoryOrderSaveRequest(BaseModel):
    ordered_paths: list[str]
    expected_version: int
    expected_global_order_version: int


class OrderRule(BaseModel):
    kind: Literal["primary", "secondary", "field", "image"]
    path: str = Field(min_length=1, max_length=1000)
    target: str = Field(default="", max_length=1000)
    placement: Literal["before", "after", "start", "end"]
    asset_id: str = Field(default="", max_length=100)
    target_asset_id: str = Field(default="", max_length=100)
    enabled: bool = True


class OrderRequest(BaseModel):
    revision: int
    scope: Literal["global", "minor", "sku"]
    versions: dict[str, int]
    rules: list[OrderRule] = Field(default_factory=list, max_length=500)
    image_paths: list[str] = Field(default_factory=list, max_length=100)
    apply_global: bool | None = None
    signature: str = ""


class VisualDecision(BaseModel):
    sku: str
    crop_path: str
    action: Literal["keep", "exclude"]
    field_path: str = ""


class VisualApprovalRequest(BaseModel):
    decisions: list[VisualDecision]


class BatchSourceRequest(BaseModel):
    data_source: Literal["main", "test"] = "main"
    lark_url: str = Field(min_length=1)
    table_id: str = ""
    view_id: str = ""
    record_scope: Literal["table", "view"] = "table"
    image_source_mode: Literal["extract", "existing"] = "extract"
    sku_field: str = "商品编号"
    name_field: str = "商品名称"
    model_field: str = "型号"
    record_ids: list[str] = Field(default_factory=list)
    all_records: bool = True
    name: str = ""


class BatchActionRequest(BaseModel):
    action: Literal["approve", "exclude", "prepare", "reextract", "publish", "sync_views"]
    record_ids: list[str] = Field(default_factory=list)
    revisions: dict[str, int]


class DesignSourceRequest(BaseModel):
    lark_url: str = Field(min_length=1, max_length=4096)
    table_id: str = Field(min_length=1)
    view_id: str = Field(min_length=1)
    sku_field: str = Field(min_length=1)
    name_field: str = ""
    model_field: str = ""
    data_source: Literal["main", "test"] = "main"
    record_scope: Literal["table", "view"] = "view"


class DesignSampleRequest(DesignSourceRequest):
    record_id: str = Field(min_length=1)


class DesignGalleryRequest(BaseModel):
    lark_url: str = Field(min_length=1, max_length=4096)
    scope: Literal["table", "base"] = "table"
    extract_skus: list[str] | None = Field(default=None, min_length=1)


class DesignGallerySkuFilterRequest(BaseModel):
    skus: list[str] = Field(min_length=1)


class DesignGalleryPublishRequest(BaseModel):
    keys: list[str] = Field(min_length=1)


class DesignContentPreviewEdit(BaseModel):
    kind: Literal["value", "name"]
    path: str = Field(min_length=1, max_length=4096)
    value: str = Field(max_length=100000)


class DesignGalleryDraftRequest(BaseModel):
    key: str = Field(min_length=1, max_length=256)
    token: str = Field(min_length=1, max_length=64)
    revision: int = Field(ge=1)
    enabled: bool
    rules: list[dict[str, Any]] | None = Field(default=None, max_length=300)
    edit: DesignContentPreviewEdit | None = None


class DesignGalleryWorkbenchRequest(BaseModel):
    table: str = Field(min_length=1, max_length=64)
    record: str | None = Field(default=None, min_length=1, max_length=128)


class DesignGalleryRenameRequest(BaseModel):
    source: str = Field(min_length=1, max_length=64)
    path: str = Field(min_length=1, max_length=4096)
    name: str = Field(min_length=1, max_length=100)


class DesignGalleryRenamePublishRequest(BaseModel):
    source: str = Field(min_length=1, max_length=64)
    signature: str = Field(min_length=64, max_length=64)


class DesignGalleryFieldCreateRequest(BaseModel):
    source: str = Field(min_length=1, max_length=64)
    path: str = Field(min_length=1, max_length=4096)
    kind: Literal["text", "number", "attachment"]


def _gallery_field_error(error):
    status = 404 if isinstance(error, FileNotFoundError) else 409 if isinstance(error, ValueError) else 502
    return HTTPException(status, str(error))


@router.post("/design/galleries/sku-filter")
def normalize_design_gallery_sku_filter(request: DesignGallerySkuFilterRequest):
    try:
        return {"skus": normalize_rerun_skus(request.skus)}
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from None


@router.post("/design/galleries", status_code=202)
def create_design_gallery(request: DesignGalleryRequest):
    try:
        skus = normalize_rerun_skus(request.extract_skus) if request.extract_skus is not None else None
        return {"task_id": design_gallery.create(request.lark_url.strip(), request.scope, extract_skus=skus)}
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from None


@router.get("/design/galleries/{task_id}")
def design_gallery_status(task_id: str, since: int = Query(0, ge=0)):
    try:
        return design_gallery.status(task_id, since)
    except FileNotFoundError as error:
        raise HTTPException(status_code=404, detail=str(error)) from None


@router.post("/design/galleries/{task_id}/retry", status_code=202)
def retry_design_gallery_record(task_id: str, key: str = Query(min_length=1, max_length=256)):
    try:
        design_gallery.retry(task_id, key)
        return {"queued": True}
    except FileNotFoundError as error:
        raise HTTPException(status_code=404, detail=str(error)) from None
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from None


@router.get("/design/galleries/{task_id}/source")
def design_gallery_record_source(task_id: str, key: str = Query(min_length=1, max_length=256)):
    try:
        return design_gallery.edit_source(task_id, key)
    except FileNotFoundError as error:
        raise HTTPException(status_code=404, detail=str(error)) from None
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from None


@router.post("/design/galleries/{task_id}/workbench")
def open_design_gallery_workbench(task_id: str, request: DesignGalleryWorkbenchRequest, db: Session = Depends(get_db)):
    try:
        return design_gallery.open_workbench(db, task_id, request.table, request.record)
    except FileNotFoundError as error:
        raise HTTPException(404, str(error)) from error
    except (ValueError, OSError) as error:
        raise HTTPException(400, str(error)) from error
    except (LarkApiError, TimeoutExpired) as error:
        raise HTTPException(502, "无法读取当前 SKU 的飞书记录，请检查连接后重试") from error


@router.post("/design/galleries/{task_id}/regenerate", status_code=202)
def regenerate_design_gallery_record(task_id: str, key: str = Query(min_length=1, max_length=256)):
    try:
        design_gallery.regenerate(task_id, key)
        return {"queued": True}
    except FileNotFoundError as error:
        raise HTTPException(status_code=404, detail=str(error)) from None
    except ValueError as error:
        raise HTTPException(status_code=409, detail=str(error)) from None


@router.post("/design/galleries/{task_id}/publish", status_code=202)
def publish_design_gallery(task_id: str, request: DesignGalleryPublishRequest):
    try:
        design_gallery.queue_publish(task_id, request.keys)
        return {"queued": True}
    except FileNotFoundError as error:
        raise HTTPException(status_code=404, detail=str(error)) from None
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from None


@router.put("/design/galleries/{task_id}/draft")
def update_design_gallery_draft(task_id: str, request: DesignGalleryDraftRequest):
    try:
        return {"updated": design_gallery.update_draft(task_id, **request.model_dump())}
    except (FileNotFoundError, ValueError, LarkApiError, TimeoutExpired) as error:
        raise _gallery_field_error(error) from None


@router.get("/design/galleries/{task_id}/fields")
def design_gallery_table_fields(task_id: str, source: str = Query(min_length=1, max_length=64)):
    try:
        return design_gallery.table_fields(task_id, source)
    except (FileNotFoundError, ValueError, LarkApiError, TimeoutExpired) as error:
        raise _gallery_field_error(error) from None


@router.post("/design/galleries/{task_id}/fields/rename-preview")
def preview_design_gallery_table_rename(task_id: str, request: DesignGalleryRenameRequest):
    try:
        return design_gallery.plan_field_rename(task_id, **request.model_dump())
    except (FileNotFoundError, ValueError, LarkApiError, TimeoutExpired) as error:
        raise _gallery_field_error(error) from None


@router.post("/design/galleries/{task_id}/fields/rename")
def rename_design_gallery_table_fields(task_id: str, request: DesignGalleryRenamePublishRequest):
    try:
        design_gallery.publish_field_rename(task_id, **request.model_dump())
        return {"renamed": True}
    except (FileNotFoundError, ValueError, LarkApiError, TimeoutExpired) as error:
        raise _gallery_field_error(error) from None


@router.post("/design/galleries/{task_id}/fields")
def create_design_gallery_table_field(task_id: str, request: DesignGalleryFieldCreateRequest):
    try:
        return {"name": design_gallery.create_field(task_id, **request.model_dump())}
    except (FileNotFoundError, ValueError, LarkApiError, TimeoutExpired) as error:
        raise _gallery_field_error(error) from None


@router.get("/design/galleries/{task_id}/image")
def design_gallery_image(task_id: str, key: str = Query(min_length=1, max_length=256),
                         kind: Literal["thumb", "draft", "jpg"] = "thumb", page: int = Query(1, ge=1),
                         download: bool = False):
    try:
        path, sku = design_gallery.file(task_id, key, kind, page)
        return FileResponse(path, media_type="image/jpeg",
                            filename=f"{sku}_参数图_{page}.jpg" if download else None)
    except FileNotFoundError as error:
        raise HTTPException(status_code=404, detail=str(error)) from None


class DesignRenderRequest(BaseModel):
    token: str = Field(min_length=1, max_length=64)
    scope: Literal["global", "category", "sku"] = "global"
    template_id: str | None = Field(default=None, min_length=1, max_length=36)
    rules: list[dict[str, Any]] | None = Field(default=None, max_length=300)
    edit: DesignContentPreviewEdit | None = None
    use_browser_fonts: bool = False


class DesignContentSaveRequest(BaseModel):
    token: str = Field(min_length=1, max_length=64)
    kind: Literal["value", "name"]
    path: str = Field(default="", max_length=4096)
    value: str = Field(default="", max_length=100000)


class DesignContentPublishRequest(BaseModel):
    token: str = Field(min_length=1, max_length=64)
    scope: Literal["names", "sku"]
    signature: str = Field(min_length=64, max_length=64)


class DesignSaveRequest(DesignRenderRequest):
    rules: list[dict[str, Any]] = Field(max_length=300)
    version: int = Field(ge=0)
    global_version: int | None = Field(default=None, ge=0)


class DesignCopyRequest(DesignSaveRequest):
    name: str = Field(min_length=1, max_length=80)


class DesignActivationTarget(BaseModel):
    scope: Literal["major", "category"]
    major: str = Field(default="", max_length=255)
    minor: str = Field(default="", max_length=255)


class DesignActivationRequest(BaseModel):
    token: str = Field(min_length=1, max_length=64)
    version: int = Field(ge=0)
    targets: list[DesignActivationTarget] = Field(min_length=1, max_length=300)


class DesignPublishRequest(DesignActivationRequest):
    signature: str = Field(min_length=64, max_length=64)


@router.get("/design/templates")
def design_template_catalog(token: str | None = Query(None, max_length=64), db: Session = Depends(get_db)):
    try:
        return design_templates.catalog(db, design_workbench.base_token(token) if token else None)
    except ValueError as error:
        raise HTTPException(400, str(error)) from error


@router.get("/design/templates/categories")
def design_template_categories(token: str = Query(..., max_length=64), db: Session = Depends(get_db)):
    try:
        return {"categories": design_workbench.categories(db, token)}
    except ValueError as error:
        raise HTTPException(400, str(error)) from error
    except (LarkApiError, TimeoutExpired) as error:
        raise HTTPException(502, "无法读取当前多维表的品类，请重试") from error


@router.post("/design/templates")
def design_copy(request: DesignCopyRequest, db: Session = Depends(get_db)):
    try:
        return design_workbench.save(db, request.token, request.scope, request.rules, request.version,
                                     request.global_version, template_id=request.template_id, name=request.name)
    except IntegrityError as error:
        raise HTTPException(409, "模板名称已存在，请换一个名称") from error
    except ValueError as error:
        raise HTTPException(409 if "版本" in str(error) else 400, str(error)) from error


@router.post("/design/templates/{template_id}/activation-preview")
def design_activation_preview(template_id: str, request: DesignActivationRequest, db: Session = Depends(get_db)):
    try:
        return design_workbench.preview_activation(db, request.token, template_id, request.version,
                                                   request.model_dump()["targets"])
    except ValueError as error:
        raise HTTPException(409, str(error)) from error
    except (LarkApiError, TimeoutExpired) as error:
        raise HTTPException(502, "无法读取当前多维表的品类，请重试") from error


@router.put("/design/templates/{template_id}/activation")
def design_activate(template_id: str, request: DesignPublishRequest, db: Session = Depends(get_db)):
    try:
        return design_workbench.activate(db, request.token, template_id, request.version,
                                         request.model_dump()["targets"], request.signature)
    except (LarkApiError, TimeoutExpired) as error:
        raise HTTPException(502, "无法读取当前多维表的品类，请重试") from error
    except (ValueError, IntegrityError, OperationalError) as error:
        message = str(error) if isinstance(error, ValueError) else "生效范围已被更新，请重新核对"
        raise HTTPException(409, message) from error


@router.post("/design/records")
def design_records(request: DesignSourceRequest):
    try:
        return {"records": design_workbench.list_records(request.model_dump())}
    except ValueError as error:
        raise HTTPException(400, str(error)) from error
    except (LarkApiError, TimeoutExpired) as error:
        raise HTTPException(502, "无法读取飞书视图，请检查链接和访问权限") from error


@router.post("/design/sample")
def design_sample(request: DesignSampleRequest, db: Session = Depends(get_db)):
    try:
        return design_workbench.open_sample(db, request.model_dump(exclude={"record_id"}), request.record_id)
    except (ValueError, OSError) as error:
        raise HTTPException(400, str(error)) from error
    except (LarkApiError, TimeoutExpired) as error:
        raise HTTPException(502, "无法读取飞书参数或图片附件，请检查访问权限") from error


@router.post("/design/preview")
def design_preview(request: DesignRenderRequest, db: Session = Depends(get_db)):
    try:
        return design_workbench.render_sample(db, request.token, request.scope, request.rules,
            template_id=request.template_id, edit=request.edit.model_dump() if request.edit else None,
            use_browser_fonts=request.use_browser_fonts)
    except (ValueError, OSError) as error:
        raise HTTPException(400, str(error)) from error


@router.get("/design/fonts/{filename}")
def design_font(filename: str):
    try:
        path = builtin_font_file(filename)
    except FileNotFoundError as error:
        raise HTTPException(404, "内置字体不存在") from error
    return FileResponse(path, media_type="font/otf" if path.suffix == ".otf" else "font/ttf",
        headers={"Cache-Control": "public, max-age=86400", "Access-Control-Allow-Origin": "*"})


@router.get("/design/preview/image-ocr")
def design_preview_image_ocr(token: str = Query(min_length=1, max_length=64)):
    try:
        return {"pending": design_workbench.preview_image_ocr_pending(token)}
    except ValueError as error:
        raise HTTPException(404, str(error)) from error


@router.get("/design/fonts/custom/{sample_token}/{asset_id}")
def design_sample_font(sample_token: str, asset_id: str):
    try:
        design_workbench.base_token(sample_token)
        font = asset_store.get(asset_id)
        if font.kind != "font":
            raise KeyError(asset_id)
        content = asset_store.read(asset_id)
    except (KeyError, FileNotFoundError, ValueError) as error:
        raise HTTPException(404, "预览字体不存在或样品已过期") from error
    return Response(content, media_type=font.mime_type,
        headers={"Cache-Control": "private, max-age=1800", "Access-Control-Allow-Origin": "*"})


@router.put("/design/content")
def save_design_content(request: DesignContentSaveRequest):
    try:
        return design_workbench.save_content(request.token, request.kind, **request.model_dump(exclude={"token", "kind"}))
    except (ValueError, OSError) as error:
        raise HTTPException(400, str(error)) from error


@router.post("/design/content/publish")
def publish_design_content(request: DesignContentPublishRequest):
    try:
        design_workbench.publish_content(request.token, request.scope, request.signature)
        return {"published": True}
    except ValueError as error:
        raise HTTPException(409, str(error)) from error
    except (LarkApiError, TimeoutExpired, OSError) as error:
        raise HTTPException(502, str(error) if isinstance(error, LarkApiError) else "飞书写回中断，草稿可重试") from error


@router.put("/design/content/image")
def save_design_content_image(token: str = Form(min_length=1, max_length=64),
                              field: str = Form(min_length=1, max_length=4096), index: int = Form(ge=0),
                              width: int = Form(ge=1, le=8000), file: UploadFile = File(...)):
    content = file.file.read(IMAGE_LIMIT + 1)
    if len(content) > IMAGE_LIMIT:
        raise HTTPException(413, "图片文件不能超过 10 MB")
    try:
        return design_workbench.save_content(token, "image", field=field, index=index, width=width,
            image_bytes=content, filename=Path(file.filename or "图片").name[:120])
    except (ValueError, OSError) as error:
        raise HTTPException(400, str(error)) from error


@router.post("/design/export")
def design_export(request: DesignRenderRequest, db: Session = Depends(get_db)):
    try:
        content, filename, media_type = design_workbench.render_sample(
            db, request.token, request.scope, request.rules, template_id=request.template_id, export=True
        )
        return Response(content, media_type=media_type, headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(filename)}"})
    except (ValueError, OSError) as error:
        raise HTTPException(400, str(error)) from error


@router.put("/design/template")
def design_save(request: DesignSaveRequest, db: Session = Depends(get_db)):
    try:
        return design_workbench.save(db, request.token, request.scope, request.rules, request.version,
                                     request.global_version, template_id=request.template_id)
    except (ValueError, IntegrityError) as error:
        message = str(error) if isinstance(error, ValueError) else "模板版本已更新，请重新加载后核对草稿"
        raise HTTPException(409 if "版本" in message else 400, message) from error


class BatchSkuRequest(BatchSourceRequest):
    lookup_scope: Literal["base", "table"] = "base"
    sku_text: str = Field(min_length=1, max_length=100000)
    signature: str = ""
    table_views: dict[str, str] = Field(default_factory=dict)


class BatchDataSourceRequest(BaseModel):
    data_source: Literal["main", "test"]


@router.post("/batch/tasks/{task_id}/data-source")
def batch_data_source(task_id: str, request: BatchDataSourceRequest, db: Session = Depends(get_db)):
    try:
        batch_service.change_data_source(db, task_id, request.data_source)
        return {"data_source": request.data_source}
    except (ValueError, OSError) as error:
        raise HTTPException(status_code=400, detail=str(error)) from error


class BatchRerunRequest(BaseModel):
    sku: str = Field(min_length=1, max_length=100)
    image_source_mode: Literal["extract", "existing"] = "extract"
    signature: str = ""


class BatchFillRerunRequest(BaseModel):
    source_task_id: str = Field(min_length=1, max_length=100)
    child_task_id: str = Field(min_length=1, max_length=100)


class BatchImagePathRule(BaseModel):
    kind: Literal["primary", "secondary", "section", "parameter"]
    source: str = Field(min_length=1, max_length=500)
    target: str = Field(min_length=1, max_length=500)


class BatchImagePathRulesRequest(BaseModel):
    version: int = Field(ge=0)
    rules: list[BatchImagePathRule] = Field(max_length=300)
    scope: Literal["global", "minor"] = "minor"


class BatchTechnicalImageRequest(BaseModel):
    scope: Literal["selected", "batch"]
    mode: Literal["auto", "png", "screenshot", "none", "inherit"]
    revisions: dict[str, int] = Field(default_factory=dict)


class BatchImageEdit(BaseModel):
    id: str
    anchor: str = ""
    decision: Literal["keep", "exclude", "pending", "use_existing", "replace"] = "keep"
    captions: list[str] | None = Field(default=None, max_length=100)


class BatchCropEdit(BaseModel):
    box: tuple[StrictInt, StrictInt, StrictInt, StrictInt]
    anchor: str
    asset_id: str = ""
    technical_bounds: bool = False
    fixed_width: bool = True
    device_box: tuple[StrictInt, StrictInt, StrictInt, StrictInt] | None = None


class BatchImagePlacement(BaseModel):
    asset_id: str
    anchor: str
    scope: Literal['current', 'batch'] = 'current'
    signature: str = ''


class BatchImagePlacementPreview(BatchImagePlacement):
    revision: int


class BatchSourceExclusion(BaseModel):
    box: tuple[StrictInt, StrictInt, StrictInt, StrictInt]
    source_paths: list[str] = Field(default_factory=list, max_length=500)


class BatchSourceMapping(BaseModel):
    source_path: str
    target_path: str


class BatchEditRequest(BaseModel):
    revision: int
    crops: list[BatchCropEdit] = Field(default_factory=list)
    images: list[BatchImageEdit] = Field(default_factory=list)
    field_decisions: dict[str, str] = Field(default_factory=dict)
    create_paths: list[str] = Field(default_factory=list)
    mapping_version: int | None = None
    source_mapping: BatchSourceMapping | None = None
    image_placements: list[BatchImagePlacement] = Field(default_factory=list)
    source_exclusions: list[BatchSourceExclusion] | None = Field(default=None, max_length=20)


class BatchCropRequest(BaseModel):
    revision: int
    box: tuple[StrictInt, StrictInt, StrictInt, StrictInt]
    anchor: str
    asset_id: str = ""


class BatchMainPngHeightRequest(BaseModel):
    revision: StrictInt
    height: StrictInt = Field(gt=0)
    crop: tuple[StrictInt, StrictInt] | None = None
    screenshot: bool = False


class BatchMainPngConfirmationRequest(BaseModel):
    reason: Literal["png_height_out_of_range", "png_shape_mismatch"]
    record_ids: list[str] = Field(min_length=1)
    revisions: dict[str, StrictInt]


class BatchTemplateRequest(BaseModel):
    revision: StrictInt
    template: dict[str, Any]


class BatchTemplateSaveRequest(BatchTemplateRequest):
    template_version: StrictInt
    scope: Literal["global", "record"] = "global"


def _batch_error(error):
    return HTTPException(409, str(error))


@router.post("/batch/source-info")
def batch_source_info(request: BatchSourceRequest):
    try:
        return batch_service.source_info(request.model_dump())
    except (ValueError, LarkApiError) as error:
        raise _batch_error(error) from error


@router.post("/batch/inspect")
def batch_inspect(request: BatchSourceRequest):
    try:
        return batch_service.inspect_source(request.model_dump())
    except (ValueError, LarkApiError) as error:
        raise _batch_error(error) from error


@router.post("/batch/tasks")
def batch_create(request: BatchSourceRequest, background_tasks: BackgroundTasks, db: Session = Depends(get_db)):
    try:
        task = batch_service.create_task(db, request.model_dump())
    except (ValueError, LarkApiError) as error:
        db.rollback()
        raise _batch_error(error) from error
    background_tasks.add_task(batch_service.run_operation, task.id)
    return {"id": task.id}


@router.post("/batch/sku-inspect")
def batch_sku_inspect(request: BatchSkuRequest):
    try:
        return sku_batch_service.inspect(request.model_dump())[0]
    except (ValueError, LarkApiError) as error:
        raise _batch_error(error) from error


@router.post("/batch/sku-tasks")
def batch_sku_create(request: BatchSkuRequest, background_tasks: BackgroundTasks, db: Session = Depends(get_db)):
    try:
        tasks = sku_batch_service.create_tasks(db, request.model_dump())
    except (ValueError, LarkApiError) as error:
        db.rollback()
        raise _batch_error(error) from error
    for task in tasks:
        background_tasks.add_task(batch_service.run_operation, task["id"])
    return {"tasks": tasks}


@router.get("/batch/tasks/{task_id}")
def batch_review(task_id: str, page: int = Query(1, ge=1), page_size: int = Query(24, ge=1, le=100),
                 search: str = Query("", max_length=300), status: str = "all", record_id: str = "",
                 selection_only: bool = False, db: Session = Depends(get_db)):
    try:
        return batch_service.public_review(db, task_id, page, page_size, search, status, record_id, selection_only)
    except ValueError as error:
        raise HTTPException(404, str(error)) from error


@router.post("/batch/tasks/{task_id}/rerun/preflight")
def batch_rerun_preflight(task_id: str, request: BatchRerunRequest, db: Session = Depends(get_db)):
    try:
        return batch_service.preflight_rerun(db, task_id, request.sku, request.image_source_mode)
    except (ValueError, LarkApiError) as error:
        raise _batch_error(error) from error


@router.get("/batch/tasks/{task_id}/fill-tasks")
def batch_fill_tasks(task_id: str, db: Session = Depends(get_db)):
    from features.product_detail.fill_rerun_service import source_tasks
    try:
        return {"tasks": source_tasks(db, task_id)}
    except (ValueError, LarkApiError) as error:
        raise _batch_error(error) from error


@router.post("/batch/tasks/{task_id}/fill-reruns")
def batch_link_fill_rerun(task_id: str, request: BatchFillRerunRequest, db: Session = Depends(get_db)):
    from features.product_detail.fill_rerun_service import register
    try:
        return register(db, task_id, request.source_task_id, request.child_task_id)
    except (ValueError, LarkApiError) as error:
        raise _batch_error(error) from error


@router.post("/batch/tasks/{task_id}/rerun")
def batch_rerun(task_id: str, request: BatchRerunRequest, background_tasks: BackgroundTasks,
                db: Session = Depends(get_db)):
    try:
        task = batch_service.create_rerun(db, task_id, request.sku, request.image_source_mode, request.signature)
    except (ValueError, LarkApiError) as error:
        db.rollback()
        raise _batch_error(error) from error
    background_tasks.add_task(batch_service.run_operation, task.id)
    return {"id": task.id}


@router.post("/batch/tasks/{task_id}/actions")
def batch_action(task_id: str, request: BatchActionRequest, background_tasks: BackgroundTasks, db: Session = Depends(get_db)):
    try:
        if request.action in {"approve", "exclude"}:
            if batch_service.review_action(db, task_id, request.record_ids, request.action, request.revisions):
                background_tasks.add_task(batch_service.run_operation, task_id)
        else:
            batch_service.reserve(db, task_id, request.action, request.record_ids, request.revisions)
            background_tasks.add_task(batch_service.run_operation, task_id)
    except ValueError as error:
        raise _batch_error(error) from error
    return {"id": task_id, "accepted": True}


@router.post("/batch/tasks/{task_id}/confirm-main-png-effect")
def batch_confirm_main_png_effect(task_id: str, request: BatchMainPngConfirmationRequest,
                                 db: Session = Depends(get_db)):
    try:
        return batch_service.confirm_main_png_effect(db, task_id, request.record_ids, request.revisions, request.reason)
    except ValueError as error:
        raise _batch_error(error) from error


@router.post("/batch/tasks/{task_id}/technical-image")
def batch_technical_image(task_id: str, request: BatchTechnicalImageRequest,
                          background_tasks: BackgroundTasks, db: Session = Depends(get_db)):
    try:
        if request.scope == "batch" and request.mode == "inherit":
            raise ValueError("请选择具体的批次默认方式")
        result = batch_service.reserve_technical_image(db, task_id, request.scope, request.mode, request.revisions)
    except ValueError as error:
        raise _batch_error(error) from error
    if result["generating"]:
        background_tasks.add_task(batch_service.run_operation, task_id, {"technical_image": True})
    return result


@router.post("/batch/tasks/{task_id}/records/{record_id}")
def batch_edit(task_id: str, record_id: str, request: BatchEditRequest, background_tasks: BackgroundTasks, db: Session = Depends(get_db)):
    try:
        queued = batch_service.edit_record(db, task_id, record_id, request.model_dump())
    except ValueError as error:
        raise _batch_error(error) from error
    if not queued:
        background_tasks.add_task(batch_service.run_operation, task_id)
    return {"id": task_id, "accepted": True, "queued": queued}


class CaptionReplacementRule(BaseModel):
    source: str = Field(min_length=1, max_length=200)
    target: str = Field(max_length=200)
    applies_to: list[Literal["caption", "secondary"]] = Field(default_factory=lambda: ["caption"], min_length=1, max_length=2)


class CaptionReplacementsRequest(BaseModel):
    version: int = Field(ge=0)
    rules: list[CaptionReplacementRule] = Field(max_length=100)


@router.post('/batch/caption-replacements')
def save_caption_replacements(request: CaptionReplacementsRequest, db: Session = Depends(get_db)):
    try:
        return caption_replacements.save(db, request.version, [rule.model_dump() for rule in request.rules])
    except ValueError as error:
        raise HTTPException(400, str(error)) from error


@router.post('/batch/tasks/{task_id}/records/{record_id}/image-path-rules')
def batch_image_path_rules(task_id: str, record_id: str, request: BatchImagePathRulesRequest,
                           db: Session = Depends(get_db)):
    try:
        return batch_service.save_image_path_rules(db, task_id, record_id, request.version,
                                                   [rule.model_dump() for rule in request.rules], scope=request.scope)
    except ValueError as error:
        raise HTTPException(400, str(error)) from error


@router.post('/batch/tasks/{task_id}/records/{record_id}/image-placement-preview')
def batch_image_placement_preview(task_id: str, record_id: str, request: BatchImagePlacementPreview, db: Session = Depends(get_db)):
    try:
        return batch_service.preview_image_placement(db, task_id, record_id, request.model_dump())
    except ValueError as error:
        raise _batch_error(error) from error


@router.get("/batch/tasks/{task_id}/records/{record_id}/main-png-height")
def batch_main_png_height_preview(task_id: str, record_id: str, revision: int, screenshot: bool = False, db: Session = Depends(get_db)):
    try:
        return batch_service.preview_main_png_height(db, task_id, record_id, revision, screenshot)
    except (ValueError, OSError) as error:
        raise _batch_error(error) from error


@router.post("/batch/tasks/{task_id}/records/{record_id}/main-png-height")
def batch_main_png_height_save(task_id: str, record_id: str, request: BatchMainPngHeightRequest,
                              background_tasks: BackgroundTasks, db: Session = Depends(get_db)):
    try:
        queued = batch_service.save_main_png_height(db, task_id, record_id, request.revision, request.height, request.crop, request.screenshot)
        if not queued:
            background_tasks.add_task(batch_service.run_operation, task_id)
        return {"accepted": True, "queued": queued}
    except (ValueError, OSError) as error:
        raise _batch_error(error) from error


@router.get("/batch/tasks/{task_id}/records/{record_id}/template")
def batch_record_template(task_id: str, record_id: str, revision: int, db: Session = Depends(get_db)):
    try:
        return batch_service.preview_record_template(db, task_id, record_id, revision)
    except (ValueError, OSError, TypeError, KeyError) as error:
        raise _batch_error(error) from error


@router.get("/batch/tasks/{task_id}/records/{record_id}/order")
def batch_record_order(task_id: str, record_id: str, revision: int, db: Session = Depends(get_db)):
    try:
        return order_service.preview(db, task_id, record_id, revision)
    except (ValueError, OSError, TypeError, KeyError) as error:
        raise _batch_error(error) from error


@router.post("/batch/tasks/{task_id}/records/{record_id}/order/preview")
def batch_record_order_preview(task_id: str, record_id: str, request: OrderRequest, db: Session = Depends(get_db)):
    try:
        return order_service.preview(db, task_id, record_id, request.revision, request.model_dump())
    except (ValueError, OSError, TypeError, KeyError) as error:
        raise _batch_error(error) from error


@router.post("/batch/tasks/{task_id}/records/{record_id}/order")
def batch_record_order_save(task_id: str, record_id: str, request: OrderRequest,
                            background_tasks: BackgroundTasks, db: Session = Depends(get_db)):
    try:
        result = order_service.reserve(db, task_id, record_id, request.model_dump())
    except (ValueError, OSError, TypeError, KeyError) as error:
        raise _batch_error(error) from error
    background_tasks.add_task(batch_service.run_operation, task_id, {"order_saved": True})
    return result


@router.post("/batch/tasks/{task_id}/records/{record_id}/order/sync-view")
def batch_record_order_sync(task_id: str, record_id: str, request: OrderRequest,
                            background_tasks: BackgroundTasks, db: Session = Depends(get_db)):
    try:
        result = order_service.reserve(db, task_id, record_id, request.model_dump(), sync_view=True)
    except (ValueError, OSError, TypeError, KeyError) as error:
        raise _batch_error(error) from error
    background_tasks.add_task(batch_service.run_operation, task_id, {"order_saved": True})
    return result


@router.post("/batch/tasks/{task_id}/records/{record_id}/template/preview")
def batch_record_template_preview(task_id: str, record_id: str, request: BatchTemplateRequest,
                                  db: Session = Depends(get_db)):
    try:
        return batch_service.preview_record_template(db, task_id, record_id, request.revision, request.template)
    except (ValueError, OSError, TypeError, KeyError) as error:
        raise _batch_error(error) from error


@router.post("/batch/tasks/{task_id}/records/{record_id}/template")
def batch_record_template_save(task_id: str, record_id: str, request: BatchTemplateSaveRequest,
                               background_tasks: BackgroundTasks, db: Session = Depends(get_db)):
    try:
        batch_service.reserve_record_template(db, task_id, record_id, request.revision, request.template,
                                              request.template_version, scope=request.scope)
    except (ValueError, OSError, TypeError, KeyError) as error:
        raise _batch_error(error) from error
    background_tasks.add_task(batch_service.run_operation, task_id, {"template_saved": True})
    return {"accepted": True}


@router.post("/batch/tasks/{task_id}/records/{record_id}/crop")
def batch_crop(task_id: str, record_id: str, request: BatchCropRequest,
               background_tasks: BackgroundTasks, db: Session = Depends(get_db)):
    try:
        batch_service.crop_record(db, task_id, record_id, request.model_dump())
    except (ValueError, OSError) as error:
        raise _batch_error(error) from error
    background_tasks.add_task(batch_service.run_operation, task_id)
    return {"id": task_id, "accepted": True}


@router.post("/batch/tasks/{task_id}/originals")
async def batch_originals(task_id: str, background_tasks: BackgroundTasks, files: list[UploadFile] = File(...),
                          record_id: str = Form(""), db: Session = Depends(get_db)):
    if len(files) > 50:
        raise HTTPException(400, "每次最多补齐50张原图")
    contents = []
    for file in files:
        content = await file.read(IMAGE_LIMIT + 1)
        if len(content) > IMAGE_LIMIT:
            raise HTTPException(400, "原图超过上传大小限制")
        contents.append((file.filename or "", content))
    try:
        changed = batch_service.attach_originals(db, task_id, contents, record_id)
    except (ValueError, OSError) as error:
        raise _batch_error(error) from error
    if changed:
        background_tasks.add_task(batch_service.run_operation, task_id)
    return {"id": task_id, "accepted": changed}


@router.get("/batch/tasks/{task_id}/file")
def batch_file(task_id: str, path: str, db: Session = Depends(get_db)):
    try:
        return FileResponse(batch_service.image_file(db, task_id, path))
    except ValueError as error:
        raise HTTPException(404, str(error)) from error


@router.get("/draft")
def claim_legacy_draft(db: Session = Depends(get_db)):
    try:
        return claim_legacy_editor_draft(db)
    except (ValueError, TypeError, json.JSONDecodeError) as error:
        raise HTTPException(400, str(error)) from error


@router.get("/draft/{task_id}")
def get_draft(task_id: str, db: Session = Depends(get_db)):
    try:
        return load_editor_draft(db, task_id)
    except ValueError as error:
        raise HTTPException(404, str(error)) from error


@router.put("/draft")
def put_draft(request: DraftSaveRequest, db: Session = Depends(get_db)):
    try:
        return save_editor_draft(db, request.payload, request.task_id)
    except (ValueError, TypeError) as error:
        raise HTTPException(400, str(error)) from error


@router.post("/preflight")
def inspect_records(request: SourceRequest, db: Session = Depends(get_db)):
    try:
        return preflight(db, request.model_dump())
    except (ValueError, LarkApiError) as error:
        raise HTTPException(400, str(error)) from error


@router.post("/preview", response_class=HTMLResponse)
def render_preview(request: PreviewRequest):
    try:
        return HTMLResponse(preview_html(request.record, request.template, request.global_order))
    except (ValueError, KeyError, TypeError) as error:
        raise HTTPException(400, str(error)) from error


@router.get("/tasks/{task_id}/source-image")
def get_source_image(task_id: str, path: str, db: Session = Depends(get_db)):
    cache = db.query(ProductDetailPreflightCache).filter(ProductDetailPreflightCache.task_id == task_id).first()
    if cache is None:
        raise HTTPException(404, "图片不属于当前预检任务")
    allowed = {item for diff in json.loads(cache.result_json).get("field_differences", []) for item in diff.get("images", [])}
    candidate = Path(path).resolve()
    root = (settings.TASKS_DIR / "temp" / task_id / "attachments").resolve()
    if path not in allowed or not candidate.is_relative_to(root) or not candidate.is_file() or candidate.suffix.lower() not in {".png", ".jpg", ".jpeg", ".webp"}:
        raise HTTPException(404, "图片不存在或不属于当前预检任务")
    return FileResponse(candidate)


@router.post("/preview/export")
def export_current_preview(request: PreviewRequest):
    try:
        content, filename, media_type = export_preview(request.record, request.template, request.global_order)
        encoded = quote(filename)
        return Response(content, media_type=media_type, headers={"Content-Disposition": f"attachment; filename*=UTF-8''{encoded}"})
    except (ValueError, KeyError, TypeError, OSError) as error:
        raise HTTPException(400, str(error)) from error


@router.get("/templates/{scope}")
def get_template(scope: Literal["global", "category"], major: str = "", minor: str = "", db: Session = Depends(get_db)):
    try:
        return load_template(db, scope, major, minor)
    except ValueError as error:
        raise HTTPException(400, str(error)) from error


@router.put("/templates/{scope}")
def put_template(scope: Literal["global", "category"], request: TemplateSaveRequest, major: str = "", minor: str = "", db: Session = Depends(get_db)):
    try:
        return save_template(db, request.template, scope=scope, major=major, minor=minor, expected_version=request.expected_version)
    except ValueError as error:
        raise HTTPException(409 if "刷新" in str(error) else 400, str(error)) from error


@router.post("/templates/{scope}/reset")
def reset_template(scope: Literal["global", "category"], request: TemplateSaveRequest, major: str = "", minor: str = "", db: Session = Depends(get_db)):
    try:
        return save_template(
            db, request.template, scope=scope, major=major, minor=minor,
            expected_version=request.expected_version, reset_styles=True,
        )
    except (ValueError, TypeError, KeyError) as error:
        raise HTTPException(409 if "刷新" in str(error) else 400, str(error)) from error


@router.put("/category-order")
def put_category_order(request: CategoryOrderSaveRequest, major: str, minor: str, db: Session = Depends(get_db)):
    try:
        return save_category_order(
            db, major, minor, request.ordered_paths,
            expected_version=request.expected_version,
            expected_global_order_version=request.expected_global_order_version,
        )
    except ValueError as error:
        raise HTTPException(409 if "更新" in str(error) else 400, str(error)) from error


@router.post("/templates/{scope}/import")
async def import_template_package(scope: Literal["global", "category"], file: UploadFile = File(...), major: str = "", minor: str = "", db: Session = Depends(get_db)):
    try:
        template = import_package(await file.read(), asset_store)
        return save_template(db, template.to_dict(), scope=scope, major=major, minor=minor)
    except (ValueError, TypeError) as error:
        raise HTTPException(400, str(error)) from error
    finally:
        await file.close()


@router.get("/templates/{scope}/export")
def export_template_package(scope: Literal["global", "category"], major: str = "", minor: str = "", db: Session = Depends(get_db)):
    try:
        template = TemplateConfig.from_dict(load_template(db, scope, major, minor)["template"])
        template.assets = [asset_store.get(item.id, include_data=True) for item in asset_store.list()]
        content = export_package(template, asset_store)
        return Response(content, media_type="application/vnd.product-detail-template+zip", headers={"Content-Disposition": "attachment; filename=parameter-image-template.pdgt"})
    except (ValueError, OSError) as error:
        raise HTTPException(400, str(error)) from error


@router.get("/assets")
def list_assets(kind: str = ""):
    if kind not in {"", "image", "font"}:
        raise HTTPException(400, "不支持的素材类型")
    return {"items": [{"id": item.id, "kind": item.kind, "name": item.name, "mime_type": item.mime_type, "sha256": item.sha256, "metadata": item.metadata} for item in asset_store.list(kind)]}


@router.post("/assets/{kind}")
async def upload_asset(kind: Literal["image", "font"], file: UploadFile = File(...)):
    limit = IMAGE_LIMIT if kind == "image" else FONT_LIMIT
    content = await file.read(limit + 1)
    filename = file.filename or ("图片" if kind == "image" else "字体")
    await file.close()
    try:
        item = asset_store.add_image(filename, content) if kind == "image" else asset_store.add_font(filename, content)
        return {"id": item.id, "kind": item.kind, "name": item.name, "mime_type": item.mime_type, "sha256": item.sha256, "metadata": item.metadata}
    except ValueError as error:
        raise HTTPException(400, str(error)) from error


@router.get("/assets/{asset_id}")
def read_asset(asset_id: str):
    try:
        item = asset_store.get(asset_id)
        return Response(asset_store.read(asset_id), media_type=item.mime_type)
    except (KeyError, ValueError, OSError) as error:
        raise HTTPException(404, "素材不存在或已损坏") from error


@router.patch("/assets/{asset_id}")
def rename_asset(asset_id: str, name: str = Query(..., min_length=1)):
    try:
        item = asset_store.rename(asset_id, name)
        return {"id": item.id, "name": item.name}
    except KeyError as error:
        raise HTTPException(404, "素材不存在") from error
    except ValueError as error:
        raise HTTPException(400, str(error)) from error


@router.delete("/assets/{asset_id}")
def delete_asset(asset_id: str, db: Session = Depends(get_db)):
    try:
        assets = asset_store.list()
        for model in (ProductDetailTemplate, ProductDetailNamedTemplate, ProductDetailDesignBinding):
            for (serialized,) in db.query(model.template_json):
                template = TemplateConfig.from_dict(json.loads(serialized))
                template.assets = assets
                if asset_id in referenced_asset_ids(template):
                    raise HTTPException(409, "素材仍被模板引用，不能删除")
        for (rules_json,) in db.query(ProductDetailSkuDesign.rules_json):
            template = TemplateConfig(design={"sku_rules": json.loads(rules_json)}, assets=assets)
            if asset_id in referenced_asset_ids(template):
                raise HTTPException(409, "素材仍被 SKU 样式引用，不能删除")
        asset_store.delete(asset_id)
        return {"deleted": True}
    except KeyError as error:
        raise HTTPException(404, "素材不存在") from error


@router.post("/tasks")
def create_task(request: SourceRequest, background_tasks: BackgroundTasks, db: Session = Depends(get_db)):
    try:
        task = create_generation_task(db, request.model_dump())
    except (ValueError, LarkApiError) as error:
        details = getattr(error, "details", None)
        raise HTTPException(409 if details else 400, details or str(error)) from error
    background_tasks.add_task(run_generation_task, task.id)
    return {"id": task.id, "name": task.name, "status": task.status}


@router.post("/visual-sync/tasks")
def create_visual_task(request: SourceRequest, background_tasks: BackgroundTasks, db: Session = Depends(get_db)):
    try:
        task = create_visual_sync_task(db, request.model_dump())
    except (ValueError, LarkApiError) as error:
        details = getattr(error, "details", None)
        raise HTTPException(409 if details else 400, details or str(error)) from error
    background_tasks.add_task(run_visual_sync_pilot, task.id)
    return {"id": task.id, "name": task.name, "status": task.status}


@router.get("/visual-sync/tasks/{task_id}/review")
def get_visual_review(task_id: str, db: Session = Depends(get_db)):
    try:
        return visual_review(db, task_id)
    except ValueError as error:
        raise HTTPException(404, str(error)) from error


@router.get("/visual-sync/tasks/{task_id}/file")
def get_visual_file(task_id: str, path: str = Query(..., min_length=1), db: Session = Depends(get_db)):
    snapshot = db.query(TaskConfigSnapshot).filter(TaskConfigSnapshot.task_id == task_id).first()
    if snapshot is None or snapshot.task_type != "product_detail_visual_sync":
        raise HTTPException(404, "任务不存在")
    candidate = Path(path).resolve()
    roots = [(settings.TASKS_DIR / "temp" / task_id).resolve(), (settings.EXPORTS_DIR / task_id).resolve()]
    if not candidate.is_file() or not any(candidate.is_relative_to(root) for root in roots):
        raise HTTPException(404, "图片不存在")
    return FileResponse(candidate)


@router.post("/visual-sync/tasks/{task_id}/approve")
def approve_visual_task(task_id: str, request: VisualApprovalRequest, background_tasks: BackgroundTasks, db: Session = Depends(get_db)):
    try:
        review = visual_review(db, task_id)
        if review.get("phase") != "review_pilot":
            raise ValueError("任务当前不在试跑审核阶段")
        task = db.get(Task, task_id)
        if task is None or task.status != TaskStatus.AWAITING_REVIEW.value:
            raise ValueError("任务已提交审核或当前不可写入")
        task.status = TaskStatus.RUNNING.value
        db.commit()
    except ValueError as error:
        raise HTTPException(409, str(error)) from error
    background_tasks.add_task(
        run_approve_visual_sync_pilot, task_id,
        [item.model_dump() for item in request.decisions],
    )
    return {"id": task_id, "status": "running"}


@router.get("/tasks/{task_id}/archive")
def download_archive(task_id: str, db: Session = Depends(get_db)):
    task = db.get(Task, task_id)
    snapshot = db.query(TaskConfigSnapshot).filter(TaskConfigSnapshot.task_id == task_id).first()
    if not task or snapshot is None or snapshot.task_type != "product_detail_generation" or not task.result_file:
        raise HTTPException(404, "参数图压缩包尚未生成")
    return FileResponse(task.result_file, filename=f"{task.name}.zip", media_type="application/zip")


@router.get("/tasks/{task_id}/images")
def list_task_images(task_id: str, db: Session = Depends(get_db)):
    snapshot = db.query(TaskConfigSnapshot).filter(TaskConfigSnapshot.task_id == task_id).first()
    if not db.get(Task, task_id) or snapshot is None or snapshot.task_type != "product_detail_generation":
        raise HTTPException(404, "任务不存在")
    root = settings.EXPORTS_DIR / task_id
    return {"items": [path.name for path in sorted(root.iterdir()) if path.suffix.lower() in {".png", ".jpg", ".jpeg"}] if root.is_dir() else []}


@router.get("/tasks/{task_id}/images/{filename}")
def download_image(task_id: str, filename: str, db: Session = Depends(get_db)):
    snapshot = db.query(TaskConfigSnapshot).filter(TaskConfigSnapshot.task_id == task_id).first()
    if not db.get(Task, task_id) or snapshot is None or snapshot.task_type != "product_detail_generation" or filename != filename.replace("\\", "/").split("/")[-1]:
        raise HTTPException(404, "图片不存在")
    root = (settings.EXPORTS_DIR / task_id).resolve()
    path = (root / filename).resolve()
    if not path.is_relative_to(root) or not path.is_file() or path.suffix.lower() not in {".png", ".jpg", ".jpeg"}:
        raise HTTPException(404, "图片不存在")
    return FileResponse(path)
