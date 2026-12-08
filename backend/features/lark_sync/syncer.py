"""
飞书同步服务
"""
from __future__ import annotations

import time
from typing import Any, Optional
from pathlib import Path
import openpyxl

from components import (
    LarkClient,
    LarkApiError,
    ColorService,
    ColorAutomationError,
    DEFAULT_COLOR_TOKEN,
)
from features.shared.parameter_path import serialize_parameter_path


class SyncError(RuntimeError):
    """同步错误"""
    pass


FIELD_VISIBILITY_TIMEOUT_SECONDS = 30
FIELD_VISIBILITY_POLL_INTERVAL_SECONDS = 1


def is_review_row_retained(value: Any) -> bool:
    """仅把审核表中明确的肯定值视为保留。"""
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value == 1
    if value is None:
        return False
    return str(value).strip().upper() in {"TRUE", "是", "1", "Y", "YES"}


def is_review_row_marked_new(value: Any) -> bool:
    """仅把审核表中明确的肯定值视为新增字段。"""
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value == 1
    if value is None:
        return False
    return str(value).strip().upper() in {"TRUE", "是", "1", "Y", "YES"}


def build_lark_field_name(row: dict[str, Any]) -> str:
    """按审核表层级生成飞书字段名。"""
    parts = [str(row.get(key) or "").strip() for key in ("一级", "二级", "参数名称")]
    return serialize_parameter_path(parts)


def collect_new_field_values(params: list[dict[str, Any]]) -> dict[str, Any]:
    """预检并聚合需要整列赋值的新增字段，任何远端变更前发现冲突。"""
    values: dict[str, Any] = {}
    for param in params:
        if not is_review_row_marked_new(param.get("是否新增")):
            continue
        field_name = build_lark_field_name(param)
        value = param.get("参数值")
        if field_name in values and values[field_name] != value:
            raise SyncError(
                f"审核表字段 {field_name} 存在冲突参数值: "
                f"{values[field_name]!r} 与 {value!r}"
            )
        values[field_name] = value
    return values


def is_blank_lark_value(value: Any) -> bool:
    """判断飞书文本字段是否为空，兼容字符串和富文本片段结构。"""
    if value is None:
        return True
    if isinstance(value, str):
        return not value.strip()
    if isinstance(value, list):
        return not value or all(is_blank_lark_value(item) for item in value)
    if isinstance(value, dict):
        if not value:
            return True
        content_keys = ("text", "value", "name", "link", "url")
        present_values = [value[key] for key in content_keys if key in value]
        return bool(present_values) and all(
            is_blank_lark_value(item) for item in present_values
        )
    return False


class Syncer:
    """飞书同步器"""
    
    def __init__(
        self, 
        lark_url: str,
        color_token: str = DEFAULT_COLOR_TOKEN,
        wait_for_field_visibility: bool = False,
        overwrite_existing_values: bool = True,
        progress_callback: Optional[callable] = None,
        color_service: ColorService | None = None,
    ):
        """
        初始化同步器
        
        Args:
            lark_url: 飞书多维表格 URL
            color_token: 新增字段颜色标记
            wait_for_field_visibility: 创建字段后是否等待飞书读取接口可见再继续
            overwrite_existing_values: 是否覆盖目标字段中的已有参数值
            progress_callback: 进度回调函数
        """
        self.lark_url = lark_url
        self.color_token = color_token
        self.wait_for_field_visibility = wait_for_field_visibility
        self.overwrite_existing_values = overwrite_existing_values
        self.progress_callback = progress_callback or (lambda x: None)
        
        # 初始化飞书客户端
        self.client = LarkClient()
        self.color_service = color_service or ColorService()
        
        # 解析 URL 获取 base_token
        self._resolve_base_token()
    
    def _resolve_base_token(self):
        """解析飞书 URL 获取 base_token"""
        try:
            result = self.client.resolve_url(self.lark_url)
            self.base_token = result.get("base_token") or result.get("app_token")
            if not self.base_token:
                raise SyncError(f"无法从 URL 解析 base_token: {self.lark_url}")
        except Exception as e:
            raise SyncError(f"解析飞书 URL 失败: {e}")
    
    def _progress(self, message: str):
        """报告进度"""
        self.progress_callback(message)
    
    def get_tables(self) -> list[dict[str, Any]]:
        """
        获取多维表格中的所有数据表
        
        Returns:
            数据表列表
        """
        try:
            tables = self.client.list_tables(self.base_token)
            return [
                {
                    "name": t.get("name", ""),
                    "table_id": t.get("id", t.get("table_id", "")),
                }
                for t in tables
            ]
        except LarkApiError as e:
            raise SyncError(f"获取数据表列表失败: {e}")
    
    def get_table_fields(self, table_id: str) -> list[dict[str, Any]]:
        """
        获取数据表的字段列表
        
        Args:
            table_id: 表 ID
        
        Returns:
            字段列表
        """
        try:
            return self.client.list_fields(self.base_token, table_id)
        except LarkApiError as e:
            raise SyncError(f"获取字段列表失败: {e}")
    
    def get_table_views(self, table_id: str) -> list[dict[str, Any]]:
        """
        获取数据表的视图列表
        
        Args:
            table_id: 表 ID
        
        Returns:
            视图列表
        """
        try:
            views = self.client.list_views(self.base_token, table_id)
            # 过滤表格视图
            result = []
            for v in views:
                view_type = str(v.get("type", v.get("view_type", "")))
                if view_type in {"grid", "1", "table"}:
                    result.append({
                        "view_id": v.get("id", v.get("view_id", "")),
                        "view_name": v.get("name", v.get("view_name", "表格")),
                        "view_type": view_type,
                    })
            return result
        except LarkApiError as e:
            raise SyncError(f"获取视图列表失败: {e}")

    def sync_from_review_excel(self, review_file_path: str) -> dict[str, Any]:
        """
        从审核 Excel 同步到飞书
        
        Args:
            review_file_path: 审核表路径
        
        Returns:
            同步结果
        """
        target_table_name = Path(review_file_path).stem.strip()
        if not target_table_name:
            raise SyncError("审核表文件名必须与目标飞书数据表同名")

        # 1. 读取审核表
        self._progress("读取审核表...")
        params_to_sync = self._read_review_excel(review_file_path)
        
        if not params_to_sync:
            self._progress("没有需要同步的数据")
            return {
                "success": True,
                "message": "没有人工保留为 TRUE 的字段",
                "total": 0,
                "categories": {},
                "errors": [],
            }

        # 必须在读取飞书结构、创建字段和填色之前完成冲突检查。
        new_field_values = collect_new_field_values(params_to_sync)

        self._progress(f"发现 {len(params_to_sync)} 个待创建字段")
        
        # 3. 获取数据表列表
        tables = self.get_tables()
        table_map = {t["name"]: t["table_id"] for t in tables}

        table_id = table_map.get(target_table_name)
        if not table_id:
            raise SyncError(
                f"未找到与审核表文件名同名的数据表: {target_table_name}"
            )

        # 4. 仅同步审核表文件名对应的数据表
        results = {
            "success": True,
            "total": len(params_to_sync),
            "categories": {},
            "errors": [],
        }

        self._progress(f"处理数据表: {target_table_name}")
        try:
            category_result = self._sync_category(
                target_table_name,
                table_id,
                params_to_sync,
                new_field_values,
            )
            category_result["table_id"] = table_id
            category_result["table_created"] = False
            results["categories"][target_table_name] = category_result
            for error in category_result.get("errors", []):
                results["errors"].append({
                    "category": target_table_name,
                    "error": error,
                })
            if category_result.get("errors"):
                results["success"] = False
        except Exception as e:
            results["errors"].append({
                "category": target_table_name,
                "error": str(e),
            })
            results["success"] = False

        return results
    
    def _read_review_excel(self, review_file_path: str) -> list[dict[str, Any]]:
        """
        读取审核表，返回需要同步的数据
        
        Args:
            review_file_path: 审核表路径
        
        Returns:
            需要同步的参数列表
        """
        wb = openpyxl.load_workbook(review_file_path, read_only=True, data_only=True)
        try:
            ws = wb.active
            headers = [cell.value for cell in ws[1]]

            params_to_sync = []
            for row_number, row in enumerate(
                ws.iter_rows(min_row=2, values_only=True),
                start=2,
            ):
                row_dict = dict(zip(headers, row))
                if not is_review_row_retained(row_dict.get("人工保留")):
                    continue
                missing = [
                    key
                    for key in ("一级", "二级", "参数名称")
                    if not str(row_dict.get(key) or "").strip()
                ]
                if missing:
                    raise SyncError(
                        f"审核表第 {row_number} 行将创建飞书字段，"
                        f"但缺少必填字段: {', '.join(missing)}"
                    )
                params_to_sync.append(row_dict)
            return params_to_sync
        finally:
            wb.close()
    
    def _sync_category(
        self, 
        category: str, 
        table_id: str, 
        params: list[dict[str, Any]],
        new_field_values: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """
        同步单个分类的参数到飞书
        
        Args:
            category: 分类名称
            table_id: 表 ID
            params: 参数列表
        
        Returns:
            同步结果
        """
        result = {
            "fields_created": [],
            "fields_skipped": [],
            "colors_applied": [],
            "colors_removed": [],
            "values_filled": [],
            "records_updated": 0,
            "value_errors": [],
        }
        if new_field_values is None:
            new_field_values = collect_new_field_values(params)
        
        # 获取当前字段列表
        existing_fields = self.get_table_fields(table_id)
        existing_field_names = {f.get("field_name", f.get("name", "")) for f in existing_fields}
        existing_field_ids = {
            f.get("field_name", f.get("name", "")): f.get("field_id", f.get("id", ""))
            for f in existing_fields
        }
        # 获取视图列表
        views = self.get_table_views(table_id)
        
        # 人工保留为 TRUE 的行全部建字段；是否新增明确为 TRUE 的新字段才填色。
        field_color_flags: dict[str, bool] = {}
        for param in params:
            field_name = build_lark_field_name(param)
            should_color = is_review_row_marked_new(param.get("是否新增"))
            field_color_flags[field_name] = field_color_flags.get(field_name, False) or should_color
        field_names = list(field_color_flags)
        fields_to_create = [name for name in field_names if name and name not in existing_field_names]
        result["fields_skipped"] = [name for name in field_names if name in existing_field_names]
        
        # 5. 创建新字段
        self._progress(f"  待创建字段 {len(fields_to_create)} 个；已存在字段 {len(field_names)-len(fields_to_create)} 个")

        new_field_ids = {}
        for name in fields_to_create:
            self._throttle_field_create()
            try:
                field_id = self.client.create_text_field(self.base_token, table_id, name)
                if self.wait_for_field_visibility:
                    self._wait_for_field_visible(table_id, field_id, name)
                new_field_ids[name] = field_id
                result["fields_created"].append(name)
                self._progress(f"    ✓ 创建字段: {name}")
            except LarkApiError as e:
                self._progress(f"    ✗ 创建字段失败: {name} - {e}")
                result.setdefault("errors", []).append(f"创建字段失败: {name} - {e}")

        all_field_ids = {**existing_field_ids, **new_field_ids}
        color_targets = [
            (all_field_ids[name], name, should_color)
            for name, should_color in field_color_flags.items()
            if all_field_ids.get(name)
        ]

        # 6. 对账审核范围内的颜色条件：TRUE 应填色，FALSE 应移除错误填色。
        if color_targets and views:
            self._progress("  正在对账审核字段的整列颜色...")
            try:
                color_results = self.color_service.reconcile_table_colors(
                    self.lark_url,
                    table_id,
                    views,
                    color_targets,
                    self.color_token,
                    lambda msg: self._progress(f"    {msg}")
                )
                result["colors_applied"] = [
                    {"field": r["field_name"], "status": r["status"]}
                    for r in color_results
                    if r.get("action") == "apply"
                ]
                result["colors_removed"] = [
                    {"field": r["field_name"], "status": r["status"]}
                    for r in color_results
                    if r.get("action") == "remove"
                ]
            except ColorAutomationError as e:
                self._progress(f"    颜色设置失败: {e}")
                result.setdefault("errors", []).append(str(e))
        elif color_targets:
            result.setdefault("errors", []).append("未找到可设置整列颜色的表格视图")

        # 7. 对满足填色条件的字段执行整列赋值。创建失败的字段没有 field_id，自动排除。
        writable_values = {
            field_name: value
            for field_name, value in new_field_values.items()
            if all_field_ids.get(field_name)
        }
        if writable_values:
            self._fill_entire_columns(table_id, writable_values, result)

        return result

    def _fill_entire_columns(
        self,
        table_id: str,
        field_values: dict[str, Any],
        result: dict[str, Any],
    ) -> None:
        """按覆盖策略更新现有记录并重新读取回验；绝不创建记录。"""
        field_names = list(field_values)
        self._progress(
            f"  正在读取全部记录，为 {len(field_names)} 个新增字段执行整列赋值..."
        )
        try:
            records = self.client.list_records(
                self.base_token,
                table_id,
                field_names=field_names,
            )
            updates: dict[str, dict[str, Any]] = {}
            preserved_values = 0
            for record in records:
                record_id = str(record.get("record_id") or record.get("id") or "").strip()
                if not record_id:
                    raise SyncError("飞书记录缺少 record_id，无法执行整列赋值")
                current_fields = record.get("fields") or {}
                record_updates = {
                    field_name: value
                    for field_name, value in field_values.items()
                    if self.overwrite_existing_values
                    or is_blank_lark_value(current_fields.get(field_name))
                }
                preserved_values += len(field_values) - len(record_updates)
                if record_updates:
                    updates[record_id] = record_updates

            items = list(updates.items())
            for start in range(0, len(items), 200):
                batch = dict(items[start:start + 200])
                self.client.batch_update_records(self.base_token, table_id, batch)
                self._progress(
                    f"    已更新 {min(start + len(batch), len(items))}/{len(items)} 条记录"
                )

            verified_records = self.client.list_records(
                self.base_token,
                table_id,
                field_names=field_names,
            )
            verified_by_id = {
                str(record.get("record_id") or record.get("id") or ""): record.get("fields", {})
                for record in verified_records
            }
            if not set(updates).issubset(verified_by_id):
                raise SyncError(
                    "整列赋值回验缺少已写入记录："
                    f"写入 {len(updates)} 条，回验 {len(verified_by_id)} 条"
                )
            mismatches = [
                f"{record_id}/{field_name}"
                for record_id, expected_fields in updates.items()
                for field_name, expected in expected_fields.items()
                for fields in [verified_by_id[record_id]]
                if fields.get(field_name) != expected
            ]
            if mismatches:
                raise SyncError(
                    "整列赋值回验不一致: " + "、".join(mismatches[:10])
                )

            result["values_filled"] = [
                {"field": field_name, "value": value, "status": "verified"}
                for field_name, value in field_values.items()
            ]
            result["records_updated"] = len(updates)
            self._progress(
                f"    ✓ 已回验 {len(field_values)} 个字段、{len(updates)} 条记录"
            )
            if preserved_values:
                self._progress(f"    已保留 {preserved_values} 个已有参数值")
        except (LarkApiError, SyncError, ValueError) as error:
            message = f"整列赋值失败: {error}"
            result["value_errors"].append(message)
            result.setdefault("errors", []).append(message)
            self._progress(f"    ✗ {message}")

    def _wait_for_field_visible(
        self,
        table_id: str,
        field_id: str,
        field_name: str,
    ) -> None:
        """等待刚创建的字段出现在完整字段列表中，再允许继续创建。

        创建接口返回成功并不代表字段已经在所有读取路径中可见。这里以
        field_id 为准（名称可能重复或被清理），每秒轮询一次，最多等待 30 秒。
        超时后中止同步，避免在飞书状态尚未收敛时连续创建后续字段。
        """
        deadline = time.monotonic() + FIELD_VISIBILITY_TIMEOUT_SECONDS
        while True:
            fields = self.get_table_fields(table_id)
            if any(
                str(field.get("field_id") or field.get("id") or "") == field_id
                for field in fields
            ):
                return

            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise SyncError(
                    f"字段创建成功但 {FIELD_VISIBILITY_TIMEOUT_SECONDS} 秒内未能读取到：{field_name}"
                )
            time.sleep(min(FIELD_VISIBILITY_POLL_INTERVAL_SECONDS, remaining))
    
    def _throttle_field_create(self) -> None:
        """限制字段创建速率（官方上限 10 次/秒）"""
        if not hasattr(self, "_last_field_request"):
            self._last_field_request = 0.0
        
        wait = 0.105 - (time.monotonic() - self._last_field_request)
        if wait > 0:
            time.sleep(wait)
        self._last_field_request = time.monotonic()
    
    def get_tables_from_lark(self, lark_url: str) -> list[dict[str, Any]]:
        """
        从飞书 URL 获取表格列表
        
        Args:
            lark_url: 飞书多维表格 URL
        
        Returns:
            表格列表
        """
        try:
            temp_syncer = Syncer.__new__(Syncer)
            temp_syncer.lark_url = lark_url
            temp_syncer.client = LarkClient()
            temp_syncer._resolve_base_token()
            return temp_syncer.get_tables()
        except Exception as e:
            raise SyncError(f"获取数据表列表失败: {e}")
    
    def check_auth_status(self) -> dict[str, Any]:
        """
        检查飞书认证状态

        Returns:
            认证状态信息
        """
        try:
            status = self.client.auth_status()
            if not self.client.user_auth_ready(status):
                return {
                    "authenticated": False,
                    "status": status,
                    "error": "lark-cli 当前未找到有效的用户授权，请重新执行 auth login",
                }
            return {
                "authenticated": True,
                "status": status,
            }
        except Exception as e:
            return {
                "authenticated": False,
                "error": str(e),
            }
