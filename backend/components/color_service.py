"""
飞书字段颜色自动化服务
使用 Playwright 浏览器自动化设置字段颜色
"""
from __future__ import annotations

import os
import re
import threading
import time
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from playwright.sync_api import BrowserContext, Error, Page, Playwright, TimeoutError, sync_playwright

from config import settings


class ColorAutomationError(RuntimeError):
    """颜色自动化错误"""
    pass


# 新链接实测中未完成三轮独立冷启动验证，因此固定使用已验证的 UI 后端。
DIRECT_BACKEND_VERIFIED = False
DEFAULT_COLOR_TOKEN = "basetoken-table-bg-purple-02"
_PALETTE = {
    "red": ("红", ["#fef0f0", "#fee3e2", "#fdd1d0", "#fabbb9"]),
    "orange": ("橙", ["#fff3e5", "#fee7cd", "#fed6ae", "#ffc494"]),
    "yellow": ("黄", ["#fbf4df", "#faedc2", "#fde9a5", "#fce088"]),
    "lime": ("青柠", ["#f2f8d3", "#ebf5bf", "#e1eca7", "#d0e085"]),
    "green": ("绿", ["#e4fae1", "#d5f6d3", "#bfefc2", "#9de3a4"]),
    "turquoise": ("青绿", ["#e2f8f5", "#caf3ee", "#b7f3eb", "#77ded1"]),
    "wathet": ("天蓝", ["#e7f8fe", "#caeffc", "#b6e6fd", "#81d2f2"]),
    "blue": ("蓝", ["#f0f4ff", "#e0e9ff", "#c8d8ff", "#a9c3ff"]),
    "carmine": ("玫红", ["#fef0f8", "#fee2f2", "#f9d0e7", "#f8b7db"]),
    "purple": ("紫", ["#f5f0fe", "#efe6fe", "#e3d4fd", "#cfbaf3"]),
    "neutral": ("灰", ["#f2f3f5", "#eff0f1", "#e5e6e9", "#d5d7da"]),
}
VERIFIED_COLORS = [
    {
        "token": f"basetoken-table-bg-{slug}-0{level}",
        "name": f"{name} {level}",
        "hex": values[level - 1],
    }
    for level in range(1, 5)
    for slug, (name, values) in _PALETTE.items()
]
_VERIFIED_COLOR_TOKENS = {item["token"] for item in VERIFIED_COLORS}


def normalize_color_token(color_token: str) -> str:
    """把 PRD 中的颜色简称转换为飞书网页实际使用的色板 token。"""
    value = color_token.strip()
    if value in _VERIFIED_COLOR_TOKENS:
        return value
    alias = f"basetoken-table-bg-{value}-02"
    if re.fullmatch(r"[a-z]+", value) and alias in _VERIFIED_COLOR_TOKENS:
        return alias
    raise ColorAutomationError(f"不支持的飞书颜色 token: {color_token}")


def plan_color_reconciliation(
    conditions: list[dict[str, Any]],
    fields: list[tuple[str, str, bool]],
    color_token: str,
) -> tuple[list[str], list[tuple[str, str]]]:
    """计算审核字段颜色对账计划，同时保留审核范围外的颜色条件。"""
    normalized_color = normalize_color_token(color_token)
    targets = {field_id: (field_name, should_color) for field_id, field_name, should_color in fields}
    current_by_field: dict[str, list[dict[str, Any]]] = {}
    for condition in conditions:
        field_id = str(condition.get("fieldId") or "")
        if field_id in targets and condition.get("conditionType") == "column":
            current_by_field.setdefault(field_id, []).append(condition)

    remove_names: list[str] = []
    add_fields: list[tuple[str, str]] = []
    for field_id, (field_name, should_color) in targets.items():
        current = current_by_field.get(field_id, [])
        has_target_color = any(item.get("color") == normalized_color for item in current)
        has_other_color = any(item.get("color") != normalized_color for item in current)
        if current and (not should_color or has_other_color):
            remove_names.append(field_name)
        if should_color and (not has_target_color or has_other_color):
            add_fields.append((field_id, field_name))
    return remove_names, add_fields


def _target_url(base_url: str, table_id: str, view_id: str) -> str:
    """构建带 table 和 view 参数的目标 URL"""
    parts = urlsplit(base_url)
    query = dict(parse_qsl(parts.query, keep_blank_values=True))
    query["table"] = table_id
    query["view"] = view_id
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), parts.fragment))


CLIENTVARS_SCRIPT = r"""
async ({tableId}) => {
  const url = `/space/api/v1/bitable/${location.pathname.split('/').filter(Boolean).pop()}/clientvars?` +
    new URLSearchParams({tableID: tableId, recordLimit: '200', ondemandLimit: '200', needBase: 'true',
      viewLazyLoad: 'true', ondemandVer: '2', openType: '0', noMissCS: 'true',
      optimizationFlag: '1', removeFmlExtra: 'true'});
  const response = await fetch(url, {credentials: 'include', signal: AbortSignal.timeout(15000)});
  if (!response.ok) throw new Error(`clientvars HTTP ${response.status}`);
  const body = await response.json();
  const encoded = body?.data?.table;
  if (!encoded) throw new Error('clientvars 缺少 data.table');
  const binary = atob(encoded);
  const bytes = Uint8Array.from(binary, c => c.charCodeAt(0));
  const stream = new Blob([bytes]).stream().pipeThrough(new DecompressionStream('gzip'));
  return JSON.parse(await new Response(stream).text());
}
"""

FIND_COLOR_INFO_SCRIPT = r"""
({root, viewId, strict}) => {
  const seen = new Set();
  let viewFound = false;
  const walk = (value) => {
    if (!value || typeof value !== 'object' || seen.has(value)) return null;
    seen.add(value);
    const id = value.id || value.viewId || value.view_id;
    if (String(id || '') === String(viewId)) {
      viewFound = true;
      if (value.colorInfo) return value.colorInfo;
      if (value.property?.colorInfo) return value.property.colorInfo;
    }
    for (const child of Object.values(value)) {
      const hit = walk(child);
      if (hit) return hit;
    }
    return null;
  };
  return walk(root) || (strict && !viewFound ? null : {conditions: []});
}
"""


DIRECT_COMMAND_SCRIPT = r"""
({command}) => {
  const seen = new Set();
  const candidates = [];
  const methodNames = ['executeCommand', 'execCommand', 'dispatchCommand'];
  const walk = (value, path, depth) => {
    if (!value || (typeof value !== 'object' && typeof value !== 'function') || seen.has(value) || depth > 3) return;
    seen.add(value);
    for (const name of methodNames) {
      if (typeof value[name] === 'function' && /bitable|table|view|command|base/i.test(path)) {
        candidates.push([value, name]);
      }
    }
    if (depth === 3) return;
    for (const key of Object.keys(value).slice(0, 250)) {
      if (/cookie|storage|password|token/i.test(key)) continue;
      let child;
      try { child = value[key]; } catch (_) { continue; }
      walk(child, `${path}.${key}`, depth + 1);
    }
  };
  walk(window, 'window', 0);
  for (const [owner, name] of candidates) {
    try {
      const result = owner[name](command);
      if (result !== false) return {ok: true, method: name};
    } catch (_) {}
  }
  return {ok: false, candidates: candidates.length};
}
"""


def get_browser_profile_dir() -> Path:
    """获取浏览器配置目录"""
    configured = settings.LARK_BROWSER_PROFILE_DIR.strip()
    if configured:
        target = Path(configured).expanduser().resolve()
        target.mkdir(parents=True, exist_ok=True)
        return target
    base = Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local"))
    target = base / "lark-field-value" / "browser-profile"
    target.mkdir(parents=True, exist_ok=True)
    return target


def get_chromium_executable() -> Path | None:
    """获取 Chromium 可执行文件路径"""
    # 尝试从 Playwright 安装目录查找
    import shutil as sh
    
    # 常见路径
    playwright_paths = [
        Path(os.environ.get("LOCALAPPDATA", "")) / "ms-playwright",
        Path.home() / ".cache" / "ms-playwright",
    ]
    
    for root in playwright_paths:
        if root.exists():
            candidates = sorted(
                root.rglob("chrome.exe"),
                key=lambda path: max(
                    (int(value) for value in re.findall(r"\d+", str(path.parent.parent))),
                    default=0,
                ),
                reverse=True,
            )
            if candidates:
                return candidates[0]
    
    return None


class ColorService:
    """字段颜色自动化服务"""

    _lock = threading.Lock()

    def __init__(self) -> None:
        self._login_thread: threading.Thread | None = None
    
    @property
    def login_state_present(self) -> bool:
        """检查登录状态是否存在"""
        profile = get_browser_profile_dir()
        return any(profile.iterdir())
    
    def start_login(self, base_url: str) -> bool:
        """启动登录流程"""
        # 持久 Chromium 不允许多个实例共用同一 user_data_dir。登录窗口和
        # 自动填色必须在启动浏览器前竞争同一把锁，避免浏览器启动后立即退出。
        if not self._lock.acquire(blocking=False):
            return False
        try:
            self._login_thread = threading.Thread(
                target=self._login_worker,
                args=(base_url,),
                daemon=True,
                name="lark-field-value-browser-login",
            )
            self._login_thread.start()
        except Exception:
            self._lock.release()
            raise
        return True
    
    def _login_worker(self, base_url: str) -> None:
        """登录工作线程"""
        context: BrowserContext | None = None
        try:
            with sync_playwright() as playwright:
                context = self._launch(playwright, headless=False)
                page = context.pages[0] if context.pages else context.new_page()
                page.goto(base_url, wait_until="domcontentloaded", timeout=120_000)
                page.wait_for_timeout(10 * 60 * 1000)  # 等待 10 分钟
        except Exception:
            return
        finally:
            try:
                if context is not None and not context.is_closed():
                    context.close()
            finally:
                self._lock.release()
    
    def _launch(self, playwright: Playwright, headless: bool) -> BrowserContext:
        """启动浏览器"""
        executable = get_chromium_executable()
        kwargs: dict[str, Any] = {
            "user_data_dir": get_browser_profile_dir(),
            "headless": headless,
            "locale": "zh-CN",
            "viewport": {"width": 1600, "height": 1000},
        }
        if executable:
            kwargs["executable_path"] = executable
        return playwright.chromium.launch_persistent_context(**kwargs)
    
    def apply_table_colors(
        self,
        base_url: str,
        table_id: str,
        views: list[dict[str, str]],
        fields: list[tuple[str, str]],
        color_token: str,
        progress: Callable[[str], None] | None = None,
    ) -> list[dict[str, Any]]:
        """
        为表中的字段应用颜色
        
        Args:
            base_url: 飞书 Base URL
            table_id: 表 ID
            views: 视图列表 [{"view_id": "xxx", "view_name": "xxx"}]
            fields: 字段列表 [(field_id, field_name), ...]
            color_token: 颜色 token，如 "yellow", "blue", "red"
            progress: 进度回调
        
        Returns:
            颜色应用结果列表
        """
        if not fields or not views:
            return []
        color_token = normalize_color_token(color_token)
        if not self._lock.acquire(blocking=False):
            raise ColorAutomationError("浏览器正在执行其他任务")
        
        results: list[dict[str, Any]] = []
        try:
            with sync_playwright() as playwright:
                context = self._launch(playwright, headless=True)
                try:
                    page = context.pages[0] if context.pages else context.new_page()
                    for view in views:
                        view_id = view["view_id"]
                        page.goto(_target_url(base_url, table_id, view_id), wait_until="domcontentloaded", timeout=120_000)
                        self._assert_logged_in(page)
                        page.wait_for_timeout(2500)
                        for field_id, field_name in fields:
                            if progress:
                                progress(f"{view['view_name']}：{field_name}")
                            result = self._apply_one(
                                page, table_id, view_id, field_id, field_name, color_token
                            )
                            results.append(
                                {"view_id": view_id, "field_id": field_id, "field_name": field_name, **result}
                            )
                finally:
                    context.close()
        finally:
            self._lock.release()
        return results

    def reconcile_table_colors(
        self,
        base_url: str,
        table_id: str,
        views: list[dict[str, str]],
        fields: list[tuple[str, str, bool]],
        color_token: str,
        progress: Callable[[str], None] | None = None,
    ) -> list[dict[str, Any]]:
        """把审核表涉及字段的整列颜色对账为：仅标记新增的字段使用所选颜色。"""
        if not fields or not views:
            return []
        color_token = normalize_color_token(color_token)
        if not self._lock.acquire(blocking=False):
            raise ColorAutomationError("浏览器正在执行其他任务")

        results: list[dict[str, Any]] = []
        try:
            with sync_playwright() as playwright:
                context = self._launch(playwright, headless=True)
                try:
                    page = context.pages[0] if context.pages else context.new_page()
                    for view in views:
                        view_id = view["view_id"]
                        page.goto(_target_url(base_url, table_id, view_id), wait_until="domcontentloaded", timeout=120_000)
                        self._assert_logged_in(page)
                        page.wait_for_timeout(2500)
                        info = self._read_color_info(page, table_id, view_id)
                        remove_names, add_fields = plan_color_reconciliation(
                            list(info.get("conditions") or []), fields, color_token
                        )
                        if remove_names:
                            if progress:
                                progress(f"{view['view_name']}：移除 {len(remove_names)} 个错误填色条件")
                            self._remove_fields_with_ui(page, remove_names)
                            results.extend(
                                {
                                    "view_id": view_id,
                                    "field_name": field_name,
                                    "status": "removed",
                                    "action": "remove",
                                }
                                for field_name in remove_names
                            )
                        for field_id, field_name in add_fields:
                            if progress:
                                progress(f"{view['view_name']}：{field_name}")
                            result = self._apply_one(
                                page, table_id, view_id, field_id, field_name, color_token
                            )
                            results.append(
                                {
                                    "view_id": view_id,
                                    "field_id": field_id,
                                    "field_name": field_name,
                                    "action": "apply",
                                    **result,
                                }
                            )
                finally:
                    context.close()
        finally:
            self._lock.release()
        return results
    
    @staticmethod
    def _assert_logged_in(page: Page) -> None:
        """检查是否已登录"""
        if "passport.feishu.cn" in page.url or "accounts.feishu.cn" in page.url:
            raise ColorAutomationError("浏览器登录已失效，请先在界面中重新登录飞书")
    
    def read_column_colors(self, base_url: str, table_id: str, view_id: str) -> dict[str, str]:
        if not self._lock.acquire(blocking=False):
            raise ColorAutomationError("飞书浏览器正在执行其他任务，请稍后重新读取列颜色")
        try:
            with sync_playwright() as playwright:
                context = self._launch(playwright, headless=True)
                try:
                    page = context.pages[0] if context.pages else context.new_page()
                    page.goto(_target_url(base_url, table_id, view_id), wait_until="domcontentloaded", timeout=20_000)
                    self._assert_logged_in(page)
                    info = self._read_color_info(page, table_id, view_id, strict=True)
                finally:
                    context.close()
        except Error as exc:
            raise ColorAutomationError("无法读取飞书视图的整列颜色，请检查参数系统的飞书网页登录后重试") from exc
        finally:
            self._lock.release()
        return {item["fieldId"]: item["color"] for item in info.get("conditions") or []
                if item.get("conditionType") == "column" and item.get("fieldId") and item.get("color")}

    def _read_color_info(self, page: Page, table_id: str, view_id: str, *, strict=False) -> dict[str, Any]:
        """读取颜色配置信息"""
        table_state = page.evaluate(CLIENTVARS_SCRIPT, {"tableId": table_id})
        info = page.evaluate(FIND_COLOR_INFO_SCRIPT, {"root": table_state, "viewId": view_id, "strict": strict})
        if strict and not isinstance(info, dict):
            raise ColorAutomationError("飞书没有返回所选视图的颜色配置")
        return info if isinstance(info, dict) else {"conditions": []}
    
    def _apply_one(
        self,
        page: Page,
        table_id: str,
        view_id: str,
        field_id: str,
        field_name: str,
        color_token: str,
    ) -> dict[str, Any]:
        """应用单个字段颜色"""
        info = self._read_color_info(page, table_id, view_id)
        conditions = list(info.get("conditions") or [])
        
        # 检查是否已存在相同配置
        if any(
            str(item.get("fieldId")) == field_id
            and item.get("conditionType") == "column"
            and item.get("color") == color_token
            for item in conditions
        ):
            return {"status": "skipped", "backend": "existing"}
        
        condition = {
            "conditionId": f"con{uuid.uuid4().hex[:9]}",
            "conditionType": "column",
            "fieldId": field_id,
            "fieldType": 1,
            "color": color_token,
        }
        merged = {**info, "conditions": [*conditions, condition]}
        command = {
            "tableId": table_id,
            "viewId": view_id,
            "action": "view.setColor",
            "type": 5,
            "data": merged,
        }
        
        if DIRECT_BACKEND_VERIFIED:
            direct = page.evaluate(DIRECT_COMMAND_SCRIPT, {"command": command})
            if direct.get("ok"):
                if self._verify(page, table_id, view_id, field_id, color_token):
                    return {"status": "applied", "backend": "direct"}
        
        self._apply_with_ui(page, field_name, color_token)
        if not self._verify(page, table_id, view_id, field_id, color_token):
            raise ColorAutomationError(f"字段 {field_name} 的颜色保存后未通过验证")
        return {"status": "applied", "backend": "ui"}
    
    def _verify(self, page: Page, table_id: str, view_id: str, field_id: str, color_token: str) -> bool:
        """验证颜色是否已应用"""
        for delay in (1, 2, 3):
            time.sleep(delay)
            try:
                info = self._read_color_info(page, table_id, view_id)
            except Exception:
                continue
            if any(
                str(item.get("fieldId")) == field_id
                and item.get("conditionType") == "column"
                and item.get("color") == color_token
                for item in info.get("conditions") or []
            ):
                return True
        return False
    
    @staticmethod
    def _apply_with_ui(page: Page, field_name: str, color_token: str) -> None:
        """通过 UI 操作应用颜色"""
        step = "打开填色面板"
        try:
            trigger = page.get_by_text(re.compile(r"^填色$|条件颜色|字段颜色"), exact=False).first
            trigger.wait_for(state="visible", timeout=10_000)
            trigger.click()
            step = "添加条件"
            page.get_by_role("button", name="添加条件").click(timeout=10_000)

            rows = page.locator(".base-color-condition")
            row = rows.last
            step = "打开字段选择"
            row.locator(".base-color-condition_field").click(timeout=10_000)
            step = "搜索字段"
            page.get_by_placeholder("搜索字段").fill(field_name, timeout=10_000)
            step = "选择字段"
            page.get_by_text(field_name, exact=True).last.click(timeout=10_000)

            row = rows.last
            step = "选择整列填色"
            row.locator(".base-color-condition_type .ud__select__selector").click(
                timeout=10_000
            )
            page.get_by_text("整列", exact=True).last.click(timeout=10_000)

            row = rows.last
            step = "选择颜色"
            row.locator(".base-color-condition_color").click(timeout=10_000)
            page.locator(
                f'.base-color-condition-color-content_tag[style*="{color_token}"]'
            ).last.click(timeout=10_000)

            # 飞书先把修改保存在本地草稿；关闭填色面板后才出现"保存"。
            step = "保存填色"
            trigger.click(timeout=10_000)
            page.get_by_role("button", name="保存", exact=True).click(timeout=10_000)
        except TimeoutError as exc:
            raise ColorAutomationError(
                f"无法通过飞书条件颜色界面{step}：{field_name}；网页结构可能已更新"
            ) from exc

    @staticmethod
    def _remove_fields_with_ui(page: Page, field_names: list[str]) -> None:
        """通过填色面板移除指定字段已有的整列颜色条件并保存。"""
        step = "打开填色面板"
        try:
            trigger = page.get_by_text(re.compile(r"^填色$|条件颜色|字段颜色"), exact=False).first
            trigger.wait_for(state="visible", timeout=10_000)
            trigger.click()
            for field_name in field_names:
                step = f"移除字段 {field_name} 的错误填色"
                while True:
                    rows = page.locator(".base-color-condition").filter(has_text=field_name)
                    before = rows.count()
                    if before == 0:
                        break
                    rows.first.locator(".base-color-condition_close").click(timeout=10_000)
                    page.wait_for_timeout(100)
                    if page.locator(".base-color-condition").filter(has_text=field_name).count() >= before:
                        raise ColorAutomationError(f"移除字段 {field_name} 的错误填色后界面未更新")
            step = "保存填色"
            trigger.click(timeout=10_000)
            page.get_by_role("button", name="保存", exact=True).click(timeout=10_000)
            page.wait_for_timeout(800)
        except TimeoutError as exc:
            raise ColorAutomationError(f"无法通过飞书条件颜色界面{step}") from exc
