"""
飞书同步 API
"""
from fastapi import APIRouter, BackgroundTasks, Depends, File, Form, HTTPException, UploadFile
from sqlalchemy.orm import Session
from pydantic import BaseModel, ConfigDict
from datetime import datetime, timedelta, timezone
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated
import shutil
import threading
import uuid

from database import SessionLocal, get_db
from schemas.task import Task, TaskStep
from features.lark_sync.syncer import Syncer, SyncError
from features.review_data.review_artifacts import extract_review_zip, list_review_workbooks, validate_review_workbook
from features.review_data.review_naming import (
    sanitize_uploaded_review_archive_filename,
    sanitize_uploaded_review_filename,
)
from api.sse import publish_event
from components import ColorService, DEFAULT_COLOR_TOKEN, LarkApiError, LarkClient, VERIFIED_COLORS
from config import settings

router = APIRouter(prefix="/api/tasks", tags=["sync"])
color_service = ColorService()
VALID_COLOR_TOKENS = {item["token"] for item in VERIFIED_COLORS}


def _iso_time(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _auth_user_summary(status: dict) -> dict:
    """将 CLI 原始授权响应收敛为可安全展示给界面的当前用户摘要。"""
    data = status.get("data", status)
    if not isinstance(data, dict):
        data = {}
    identities = data.get("identities")
    identities = identities if isinstance(identities, dict) else {}
    user = identities.get("user")
    user = user if isinstance(user, dict) else {}
    scope = user.get("scope", data.get("scope", []))
    if isinstance(scope, str):
        scope = [item for item in scope.replace(",", " ").split() if item]
    if not isinstance(scope, list):
        scope = []
    return {
        "identity": data.get("identity", data.get("defaultAs", "user")),
        "verified": user.get("verified", data.get("verified")) is not False,
        "status": user.get("status"),
        "token_status": user.get("tokenStatus"),
        "name": user.get("userName") or user.get("name"),
        "open_id": user.get("openId") or user.get("open_id"),
        "scopes": [item for item in scope if isinstance(item, str)],
    }


@dataclass
class DeviceLoginSession:
    login_id: str
    device_code: str
    verification_url: str
    qr_code_data_url: str
    expires_at: datetime
    phase: str = "pending"
    error: str | None = None

    def public_payload(self) -> dict:
        payload = {
            "login_id": self.login_id,
            "status": self.phase,
            "expires_at": _iso_time(self.expires_at),
        }
        if self.phase == "pending":
            payload.update({
                "qr_code_data_url": self.qr_code_data_url,
                "verification_url": self.verification_url,
            })
        if self.error:
            payload["error"] = self.error
        return payload


class DeviceLoginManager:
    """进程内唯一的 lark-cli 设备码登录会话，device code 永不离开后端。"""

    def __init__(self):
        self._lock = threading.Lock()
        self._session: DeviceLoginSession | None = None

    def start(self) -> dict:
        with self._lock:
            if self._session and self._session.phase == "pending":
                return self._session.public_payload()

            client = LarkClient()
            login = client.start_device_login(domain="base")
            expires_at = datetime.now(timezone.utc) + timedelta(seconds=login["expires_in"])
            session = DeviceLoginSession(
                login_id=uuid.uuid4().hex,
                device_code=login["device_code"],
                verification_url=login["verification_url"],
                qr_code_data_url=client.auth_qrcode_data_url(login["verification_url"]),
                expires_at=expires_at,
            )
            self._session = session
            threading.Thread(
                target=self._wait_for_completion,
                args=(session.login_id, session.device_code),
                name="lark-cli-device-login",
                daemon=True,
            ).start()
            return session.public_payload()

    def get(self, login_id: str) -> dict | None:
        with self._lock:
            if not self._session or self._session.login_id != login_id:
                return None
            return self._session.public_payload()

    def _wait_for_completion(self, login_id: str, device_code: str) -> None:
        try:
            client = LarkClient()
            client.complete_device_login(device_code)
            status = client.auth_status()
            if not client.user_auth_ready(status):
                raise LarkApiError("扫码已完成，但飞书 CLI 令牌校验未通过")
        except LarkApiError as error:
            message = str(error)
            phase = "expired" if "过期" in message or "expired" in message.lower() else "failed"
            self._finish(login_id, phase, message)
            return
        except Exception as error:
            self._finish(login_id, "failed", f"扫码授权失败：{error}")
            return
        self._finish(login_id, "authenticated", None)

    def _finish(self, login_id: str, phase: str, error: str | None) -> None:
        with self._lock:
            if not self._session or self._session.login_id != login_id:
                return
            self._session.phase = phase
            self._session.error = error


device_login_manager = DeviceLoginManager()


def execute_sync_background(
    task_id: str,
    review_file: str,
    color_token: str,
    wait_for_field_visibility: bool = False,
    overwrite_existing_values: bool = True,
) -> None:
    """在线程池中同步飞书，并独立管理后台数据库会话。"""
    db = SessionLocal()
    try:
        _run_sync(
            task_id,
            review_file,
            color_token,
            db,
            wait_for_field_visibility,
            overwrite_existing_values,
        )
    finally:
        db.close()


class SyncRequest(BaseModel):
    """同步请求"""
    model_config = ConfigDict(extra="forbid")

    color_token: str = DEFAULT_COLOR_TOKEN
    wait_for_field_visibility: bool = False
    overwrite_existing_values: bool = True


class SyncResponse(BaseModel):
    """同步响应"""
    success: bool
    message: str
    total: int = 0
    categories: dict = {}
    errors: list = []


class ReviewSyncBrowserLoginRequest(BaseModel):
    """独立审核同步页面初始化填色登录态的请求。"""

    model_config = ConfigDict(extra="forbid")

    lark_url: str


def _save_standalone_review_upload(task_id: str, file: UploadFile) -> Path:
    """保存并校验独立审核同步上传的单个 Excel 或审核 ZIP。"""
    suffix = Path(str(file.filename or "")).suffix.lower()
    try:
        safe_filename = (
            sanitize_uploaded_review_archive_filename(file.filename)
            if suffix == ".zip"
            else sanitize_uploaded_review_filename(file.filename)
        )
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error

    task_review_dir = (settings.EXPORTS_DIR / task_id).resolve()
    exports_root = settings.EXPORTS_DIR.resolve()
    if not task_review_dir.is_relative_to(exports_root):
        raise HTTPException(status_code=400, detail="无效的审核表存储目录")
    task_review_dir.mkdir(parents=True, exist_ok=False)

    temporary_path = task_review_dir / f".upload-{uuid.uuid4().hex}{suffix}"
    try:
        with temporary_path.open("wb") as output:
            shutil.copyfileobj(file.file, output)

        if suffix == ".zip":
            try:
                review_path, _ = extract_review_zip(temporary_path, task_review_dir)
            except ValueError as error:
                raise HTTPException(status_code=400, detail=str(error)) from error
            return review_path

        review_path = task_review_dir / safe_filename
        try:
            validate_review_workbook(temporary_path)
        except ValueError as error:
            raise HTTPException(status_code=400, detail=str(error)) from error
        temporary_path.replace(review_path)
        return review_path
    except Exception:
        shutil.rmtree(task_review_dir, ignore_errors=True)
        raise
    finally:
        if temporary_path.exists():
            temporary_path.unlink()


@router.post("/review-sync/browser-login", status_code=202)
def start_review_sync_browser_login(request: ReviewSyncBrowserLoginRequest):
    """为独立审核同步页面打开持久 Chromium 登录飞书。"""
    lark_url = request.lark_url.strip()
    if not lark_url:
        raise HTTPException(status_code=400, detail="请填写飞书多维表格 URL")
    if len(lark_url) > 500:
        raise HTTPException(status_code=400, detail="飞书多维表格 URL 过长")
    if not color_service.start_login(lark_url):
        raise HTTPException(status_code=409, detail="填色浏览器正在登录或执行填色任务")
    return {
        "started": True,
        "message": "已打开填色浏览器登录窗口；完成登录后可关闭该窗口",
    }


@router.post("/review-sync", status_code=202)
def start_review_sync_from_upload(
    background_tasks: BackgroundTasks,
    file: Annotated[UploadFile, File(...)],
    lark_url: Annotated[str, Form(...)],
    color_token: Annotated[str, Form()] = DEFAULT_COLOR_TOKEN,
    wait_for_field_visibility: Annotated[bool, Form()] = False,
    overwrite_existing_values: Annotated[bool, Form()] = True,
    name: Annotated[str, Form()] = "",
    db: Session = Depends(get_db),
):
    """上传审核表后直接创建同步任务，复用标准字段创建与填色流程。"""
    normalized_url = lark_url.strip()
    if not normalized_url:
        raise HTTPException(status_code=400, detail="请填写飞书多维表格 URL")
    if len(normalized_url) > 500:
        raise HTTPException(status_code=400, detail="飞书多维表格 URL 过长")
    if color_token not in VALID_COLOR_TOKENS:
        raise HTTPException(status_code=400, detail="不支持的字段填色")

    task_name = name.strip()[:255] or f"审核表同步_{datetime.now():%Y%m%d%H%M%S}"
    task = Task(
        name=task_name,
        status="running",
        lark_url=normalized_url,
        model="qwen3.8-max",
    )
    db.add(task)
    db.flush()

    try:
        review_path = _save_standalone_review_upload(task.id, file)
        task.review_file = str(review_path)
        task.updated_at = datetime.now()
        db.add(TaskStep(
            task_id=task.id,
            step="sync",
            status="pending",
            progress=0,
            message="审核表已校验，等待同步",
        ))
        db.commit()
    except Exception:
        db.rollback()
        task_review_dir = (settings.EXPORTS_DIR / task.id).resolve()
        if task_review_dir.is_relative_to(settings.EXPORTS_DIR.resolve()):
            shutil.rmtree(task_review_dir, ignore_errors=True)
        raise
    finally:
        file.file.close()

    background_tasks.add_task(
        execute_sync_background,
        task.id,
        str(review_path),
        color_token,
        wait_for_field_visibility,
        overwrite_existing_values,
    )
    return {
        "task_id": task.id,
        "message": "审核表已上传并校验，正在同步到飞书",
    }


@router.get("/sync/colors")
def get_sync_colors():
    """返回经真实飞书填色界面验证的完整色板。"""
    return {"items": VERIFIED_COLORS, "default": DEFAULT_COLOR_TOKEN}


def _update_sync_step(db: Session, task_id: str, status: str, progress: float = 0, message: str = "", error: str = None):
    """更新同步步骤状态"""
    step = db.query(TaskStep).filter(
        TaskStep.task_id == task_id,
        TaskStep.step == "sync"
    ).first()
    
    if step:
        step.status = status
        step.progress = progress
        if message:
            step.message = message
        step.error = error
    
    db.commit()
    
    # 发布 SSE 事件
    event_by_status = {
        "running": "step_start",
        "completed": "step_complete",
        "failed": "step_error",
    }
    publish_event(task_id, {
        "event": event_by_status.get(status, "step_progress"),
        "data": {
            "step": "同步到飞书",
            "status": status,
            "progress": progress,
            "message": message,
            "error": error
        }
    })


def _update_sync_progress(
    db: Session,
    task_id: str,
    progress: float,
    message: str,
) -> None:
    """持久化同步阶段的中间进度并发送 step_progress。"""
    normalized_progress = max(0.0, min(float(progress), 99.0))
    step = db.query(TaskStep).filter(
        TaskStep.task_id == task_id,
        TaskStep.step == "sync",
    ).first()
    if step:
        step.status = "running"
        step.progress = normalized_progress
        step.message = message
        step.error = None
    db.commit()
    publish_event(task_id, {
        "event": "step_progress",
        "data": {
            "step": "同步到飞书",
            "status": "running",
            "progress": normalized_progress,
            "message": message,
            "error": None,
        },
    })


def _emit_log(task_id: str, message: str):
    """发送日志消息"""
    publish_event(task_id, {
        "event": "log",
        "data": {"step": "同步到飞书", "message": message}
    })


@router.post("/{task_id}/sync")
def start_sync(
    task_id: str,
    request: SyncRequest,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db)
):
    """
    启动飞书同步
    
    从审核表读取数据，同步到飞书多维表格
    """
    task = db.query(Task).filter(Task.id == task_id).first()
    if not task:
        raise HTTPException(status_code=404, detail="任务不存在")
    
    # 检查任务状态
    if task.status not in ["completed", "failed"]:
        raise HTTPException(status_code=400, detail="任务未完成，无法同步")
    
    # 检查飞书 URL
    if not task.lark_url:
        raise HTTPException(status_code=400, detail="任务未配置飞书 URL")
    
    # 确定审核表路径
    review_file = task.review_file
    if not review_file:
        raise HTTPException(status_code=400, detail="审核表不存在")
    
    review_path = __import__("pathlib").Path(review_file)
    if not review_path.exists():
        raise HTTPException(status_code=400, detail="审核表文件不存在")
    try:
        list_review_workbooks(review_path)
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error
    
    # 确保同步步骤存在
    sync_step = db.query(TaskStep).filter(
        TaskStep.task_id == task_id,
        TaskStep.step == "sync"
    ).first()
    
    if not sync_step:
        sync_step = TaskStep(
            task_id=task_id,
            step="sync",
            status="pending",
            progress=0
        )
        db.add(sync_step)
        db.commit()
    elif sync_step.status == "running":
        raise HTTPException(status_code=409, detail="同步任务正在执行，请勿重复启动")
    
    # 后台执行同步
    background_tasks.add_task(
        execute_sync_background,
        task_id,
        str(review_path),
        request.color_token,
        request.wait_for_field_visibility,
        request.overwrite_existing_values,
    )
    
    return {"message": "同步已启动", "task_id": task_id}


def _run_sync(
    task_id: str,
    review_file: str,
    color_token: str,
    db: Session,
    wait_for_field_visibility: bool = False,
    overwrite_existing_values: bool = True,
):
    """后台执行同步"""
    task = db.query(Task).filter(Task.id == task_id).first()
    if not task:
        return
    
    try:
        _update_sync_step(db, task_id, "running", 0, "开始同步到飞书...")
        _emit_log(task_id, "开始同步到飞书...")
        
        # 创建同步器
        syncer = Syncer(
            lark_url=task.lark_url,
            color_token=color_token,
            wait_for_field_visibility=wait_for_field_visibility,
            overwrite_existing_values=overwrite_existing_values,
            progress_callback=lambda msg: _emit_log(task_id, msg),
            color_service=color_service,
        )
        
        # 检查认证
        auth_status = syncer.check_auth_status()
        if not auth_status.get("authenticated"):
            raise SyncError(f"飞书认证失败: {auth_status.get('error', '未知错误')}")
        
        _emit_log(task_id, "飞书认证成功")
        _update_sync_progress(db, task_id, 15, "飞书认证成功")
        
        review_files = list_review_workbooks(Path(review_file))
        result = {
            "success": True,
            "message": "",
            "total": 0,
            "categories": {},
            "errors": [],
            "review_count": len(review_files),
        }
        for index, review_path in enumerate(review_files, start=1):
            _emit_log(
                task_id,
                f"正在同步审核表 {index}/{len(review_files)}: {review_path.name}",
            )
            try:
                item_result = syncer.sync_from_review_excel(str(review_path))
                result["total"] += int(item_result.get("total", 0))
                result["categories"].update(item_result.get("categories", {}))
                result["errors"].extend(item_result.get("errors", []))
                if not item_result.get("success"):
                    result["success"] = False
            except Exception as error:
                result["success"] = False
                result["errors"].append({
                    "category": review_path.stem,
                    "error": str(error),
                })
                _emit_log(task_id, f"✗ {review_path.name} 同步失败: {error}")
            _update_sync_progress(
                db,
                task_id,
                15 + 70 * index / len(review_files),
                f"已处理 {index}/{len(review_files)} 份审核表",
            )

        _update_sync_progress(db, task_id, 90, "已确认字段同步结果")
        
        # 更新步骤状态
        if result.get("success"):
            result["message"] = (
                f"同步完成，共处理 {len(review_files)} 份审核表、"
                f"{result.get('total', 0)} 个字段"
            )
            _update_sync_step(
                db, 
                task_id, 
                "completed", 
                100, 
                result["message"],
            )
            _emit_log(task_id, f"✓ {result['message']}")
        else:
            errors = result.get("errors", [])
            error_msg = "; ".join([e.get("error", str(e)) for e in errors])
            result["message"] = error_msg or "同步失败"
            _update_sync_step(
                db, 
                task_id, 
                "failed", 
                error=error_msg
            )
            _emit_log(task_id, f"✗ 同步失败: {error_msg}")
        
        # 更新任务状态
        task.status = "completed" if result.get("success") else "failed"
        task.updated_at = datetime.now()
        db.commit()
        
        publish_event(task_id, {
            "event": "sync_complete" if result.get("success") else "sync_error",
            "data": result,
        })
        
    except SyncError as e:
        _update_sync_step(db, task_id, "failed", error=str(e))
        _emit_log(task_id, f"✗ 同步失败: {e}")
        task.status = "failed"
        task.updated_at = datetime.now()
        db.commit()
        
        publish_event(task_id, {
            "event": "sync_error",
            "data": {"success": False, "message": str(e), "error": str(e), "total": 0, "categories": {}, "errors": []}
        })
    except Exception as e:
        _update_sync_step(db, task_id, "failed", error=str(e))
        _emit_log(task_id, f"✗ 同步失败: {e}")
        task.status = "failed"
        task.updated_at = datetime.now()
        db.commit()
        publish_event(task_id, {
            "event": "sync_error",
            "data": {"success": False, "message": str(e), "error": str(e), "total": 0, "categories": {}, "errors": []},
        })


@router.post("/{task_id}/upload-review")
def upload_review_excel(
    task_id: str,
    db: Session = Depends(get_db)
):
    """
    上传审核后的 Excel 文件
    
    返回上传表单，适合前端直接使用
    """
    from fastapi.responses import RedirectResponse
    
    task = db.query(Task).filter(Task.id == task_id).first()
    if not task:
        raise HTTPException(status_code=404, detail="任务不存在")
    
    if not task.review_file:
        raise HTTPException(status_code=404, detail="原始审核表不存在")
    
    # 返回上传 URL，前端可以上传修改后的审核表
    return {
        "upload_url": f"/api/tasks/{task_id}/review-file",
        "message": "请上传审核后的 Excel 文件"
    }


@router.get("/{task_id}/lark-tables")
def get_lark_tables(task_id: str, db: Session = Depends(get_db)):
    """
    获取任务关联的飞书表格列表
    """
    task = db.query(Task).filter(Task.id == task_id).first()
    if not task:
        raise HTTPException(status_code=404, detail="任务不存在")
    
    if not task.lark_url:
        raise HTTPException(status_code=400, detail="任务未配置飞书 URL")
    
    try:
        syncer = Syncer(lark_url=task.lark_url)
        tables = syncer.get_tables()
        return {"tables": tables}
    except SyncError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.get("/{task_id}/lark-tables/{table_id}/fields")
def get_lark_table_fields(
    task_id: str,
    table_id: str,
    db: Session = Depends(get_db)
):
    """
    获取飞书表格的字段列表
    """
    task = db.query(Task).filter(Task.id == task_id).first()
    if not task:
        raise HTTPException(status_code=404, detail="任务不存在")
    
    if not task.lark_url:
        raise HTTPException(status_code=400, detail="任务未配置飞书 URL")
    
    try:
        syncer = Syncer(lark_url=task.lark_url)
        fields = syncer.get_table_fields(table_id)
        return {"fields": fields}
    except SyncError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.get("/sync/auth-status")
def check_sync_auth():
    """
    检查飞书同步认证状态
    """
    try:
        client = LarkClient()
        status = client.auth_status()
        authenticated = client.user_auth_ready(status)
        user = _auth_user_summary(status)
        response = {
            "authenticated": authenticated,
            "cli_available": True,
            "status": status,
            "user": user,
            "browser_login_state": color_service.login_state_present,
        }
        if not authenticated:
            response["error"] = "lark-cli 用户令牌无效或已过期，请扫码重新授权"
        return response
    except LarkApiError as e:
        return {
            "authenticated": False,
            "cli_available": "未找到 lark-cli" not in str(e),
            "error": str(e),
            "user": None,
            "browser_login_state": color_service.login_state_present,
        }
    except Exception as e:
        return {
            "authenticated": False,
            "cli_available": False,
            "error": f"未安装 lark-cli 或登录已失效: {e}",
            "user": None,
            "browser_login_state": color_service.login_state_present,
        }


@router.post("/sync/auth-login", status_code=202)
def start_sync_auth_login():
    """发起仅限多维表格权限的 lark-cli 扫码授权。"""
    try:
        return device_login_manager.start()
    except LarkApiError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error
    except Exception as error:
        raise HTTPException(status_code=500, detail=f"无法发起扫码授权：{error}") from error


@router.get("/sync/auth-login/{login_id}")
def get_sync_auth_login(login_id: str):
    """获取扫码授权流程状态；敏感 device code 不会返回。"""
    session = device_login_manager.get(login_id)
    if not session:
        raise HTTPException(status_code=404, detail="扫码授权会话不存在或服务已重启，请重新发起")
    return session


@router.post("/{task_id}/sync/browser-login", status_code=202)
def start_color_browser_login(task_id: str, db: Session = Depends(get_db)):
    """打开独立持久 Chromium，供用户初始化或刷新网页填色登录态。"""
    task = db.query(Task).filter(Task.id == task_id).first()
    if not task:
        raise HTTPException(status_code=404, detail="任务不存在")
    if not task.lark_url:
        raise HTTPException(status_code=400, detail="任务未配置飞书 URL")
    if not color_service.start_login(task.lark_url):
        raise HTTPException(status_code=409, detail="填色浏览器正在登录或执行填色任务")
    return {
        "started": True,
        "message": "已打开填色浏览器登录窗口；完成登录后可关闭该窗口",
    }
