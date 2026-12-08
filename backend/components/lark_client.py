"""
飞书 API 客户端
使用 lark-cli 进行飞书多维表格操作
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import time
import base64
import tempfile
from pathlib import Path
from typing import Any, Optional
from urllib.parse import urlsplit, urlunsplit

import shutil


class LarkApiError(RuntimeError):
    """飞书 API 错误"""
    def __init__(self, message: str, code: int | None = None, payload: dict[str, Any] | None = None):
        super().__init__(message)
        self.code = code
        self.payload = payload or {}


def find_lark_cli() -> Path:
    """查找 lark-cli 可执行文件

    优先顺序：
      1. `LARKSUITE_CLI_PATH` 环境变量（用户显式指定的 node run.js 路径或 lark-cli 二进制）
      2. `lark-cli` / `larksuite-cli` 在 PATH 上（返回二进制或 shim）
      3. Windows 常见安装路径下的 `lark-cli.exe`
      4. 都找不到时抛错

    在 Windows 上 npm 安装的 `lark-cli.cmd` shim 存在一个 bug：当参数包含
    URL（含 `&`/`|` 等 cmd 元字符）时，shim 内部会把残余参数错误地传给
    Vim，导致子进程 rc=1 但 stdout 仍是合法 JSON。这里我们让 shim 路径
    透传二进制位置，并在 _run 里优先用 `node + run.js` 形式调用以绕开
    shim bug（通过 `LARKSUITE_NODE_BIN` + `LARKSUITE_CLI_RUN_JS` 环境变量）。
    """
    cli_path = os.environ.get("LARKSUITE_CLI_PATH")
    if cli_path and Path(cli_path).exists():
        return Path(cli_path)

    # 尝试 PATH
    cli = shutil.which("lark-cli") or shutil.which("larksuite-cli")
    if cli:
        return Path(cli)

    # Windows 常见路径
    common_paths = [
        Path(os.environ.get("LOCALAPPDATA", "")) / "larksuite-cli" / "lark-cli.exe",
        Path(os.environ.get("PROGRAMFILES", "")) / "larksuite-cli" / "lark-cli.exe",
        Path.home() / ".local" / "bin" / "lark-cli.exe",
    ]
    for path in common_paths:
        if path.exists():
            return path

    raise LarkApiError("未找到 lark-cli，请先安装并登录 lark-cli")


class LarkClient:
    """飞书 API 客户端"""

    def __init__(self, binary: Path | None = None):
        self.binary = binary or find_lark_cli()

    def _command(self, args: list[str]) -> list[str]:
        """根据 self.binary 类型构造最终命令行。

        Windows 上 .cmd / .bat shim 在 URL 含 cmd 元字符时会出现
        shim 自身 bug（stdout 正常但 stderr 走 Vim、rc=1）。这里优先
        把 shim 还原成 `node run.js` 调用：
          - 当 LARKSUITE_CLI_RUN_JS 显式给出 run.js 路径时，直接用 node 调它
          - 否则尝试从 shim 同目录推断：`<shim_dir>/node_modules/@larksuite/cli/scripts/run.js`
        """
        binary = Path(self.binary)
        if os.name == "nt" and binary.suffix.lower() in (".cmd", ".bat"):
            run_js = os.environ.get("LARKSUITE_CLI_RUN_JS")
            if not run_js:
                # 推断：npm shim 在 <prefix>/npm/lark-cli.cmd，run.js 在 <prefix>/npm/node_modules/@larksuite/cli/scripts/run.js
                candidate = binary.parent / "node_modules" / "@larksuite" / "cli" / "scripts" / "run.js"
                if candidate.exists():
                    run_js = str(candidate)
            if run_js and Path(run_js).exists():
                return ["node", run_js, *args]
            # 兜底：仍然调 shim，但用 cmd.exe /c 包装（_run 里处理）
        return [str(self.binary), *args]

    def _run(self, args: list[str], stdin: dict[str, Any] | None = None,
             cwd: str | None = None) -> dict[str, Any]:
        """执行 lark-cli 命令"""
        command = self._command(args)
        env = os.environ.copy()
        env["LARKSUITE_CLI_NO_UPDATE_NOTIFIER"] = "1"
        env["LARKSUITE_CLI_NO_SKILLS_NOTIFIER"] = "1"

        # Windows 隐藏窗口
        flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
        
        # 不要用 text=True：Windows 上 locale=cp936 会让 lark-cli 输出
        # 含中文的 UTF-8 字节被 GBK 解码抛 UnicodeDecodeError，关闭 stdout 管道，
        # 进而 completed.stdout 为空、returncode=1；改为 bytes + 手动 utf-8 解码。
        stdin_bytes = (
            json.dumps(stdin, ensure_ascii=False).encode("utf-8")
            if stdin is not None else None
        )
        completed = subprocess.run(
            command,
            input=stdin_bytes,
            capture_output=True,
            env=env,
            creationflags=flags,
            cwd=cwd,
            timeout=120,
            check=False,
        )

        output = (
            (completed.stdout or b"").decode("utf-8", errors="replace").strip()
            or (completed.stderr or b"").decode("utf-8", errors="replace").strip()
        )
        try:
            payload = json.loads(output) if output else {}
        except json.JSONDecodeError as exc:
            raise LarkApiError(f"lark-cli 返回了非 JSON 数据：{output[:300]}") from exc
        
        if completed.returncode != 0 or payload.get("ok") is False:
            # 诊断：把 stdout/stderr 都打出来，方便排查编码或子进程问题
            err_text = (completed.stderr or b"").decode("utf-8", errors="replace")[:600]
            out_text = (completed.stdout or b"").decode("utf-8", errors="replace")[:600]
            if not payload:
                raise LarkApiError(
                    f"lark-cli 调用失败，退出码 {completed.returncode}；"
                    f"stderr={err_text!r} stdout={out_text!r}",
                )
            error = payload.get("error", payload)
            raise LarkApiError(
                error.get("message", f"lark-cli 调用失败，退出码 {completed.returncode}"),
                error.get("code"),
                payload,
            )
        
        return payload
    
    @staticmethod
    def _data(payload: dict[str, Any]) -> dict[str, Any]:
        """提取 data 字段"""
        data = payload.get("data", payload)
        if isinstance(data, dict) and data.get("code") not in (None, 0):
            raise LarkApiError(data.get("msg", "飞书 API 调用失败"), data.get("code"), data)
        if isinstance(data, dict) and isinstance(data.get("data"), dict) and "code" in data:
            return data["data"]
        return data if isinstance(data, dict) else {}
    
    def auth_status(self) -> dict[str, Any]:
        """检查认证状态"""
        return self._run(["auth", "status", "--json", "--verify"])

    @staticmethod
    def user_auth_ready(status: dict[str, Any]) -> bool:
        """仅当 lark-cli 找到有效的用户 token 时才视为已认证。

        lark-cli 即使只有 bot 身份可用也会以成功状态返回 auth status；
        多维表格相关调用明确使用 ``--as user``，因此不能把 bot ready
        误判为网页已完成用户授权。
        """
        user = status.get("identities", {}).get("user", {})
        return (
            status.get("identity") == "user"
            and user.get("status") == "ready"
            and user.get("available") is True
            and user.get("verified") is True
            and user.get("tokenStatus") == "valid"
        )

    def start_device_login(self, domain: str = "base") -> dict[str, Any]:
        """发起不阻塞的用户设备码授权，并返回设备码和验证链接。"""
        payload = self._run([
            "auth", "login", "--domain", domain, "--no-wait", "--json",
        ])
        data = self._data(payload)
        device_code = data.get("device_code") or payload.get("device_code")
        verification_url = data.get("verification_url") or payload.get("verification_url")
        if not isinstance(device_code, str) or not device_code:
            raise LarkApiError("lark-cli 未返回设备码，无法发起扫码授权")
        if not isinstance(verification_url, str) or not verification_url:
            raise LarkApiError("lark-cli 未返回授权链接，无法生成二维码")

        expires_in = data.get("expires_in", payload.get("expires_in", 600))
        try:
            expires_in = max(1, int(expires_in))
        except (TypeError, ValueError):
            expires_in = 600
        return {
            "device_code": device_code,
            "verification_url": verification_url,
            "expires_in": expires_in,
        }

    def complete_device_login(self, device_code: str) -> dict[str, Any]:
        """等待指定设备码完成授权。该调用会阻塞至成功或授权超时。"""
        return self._run(["auth", "login", "--device-code", device_code, "--json"])

    def auth_qrcode_data_url(self, verification_url: str) -> str:
        """使用 lark-cli 生成授权二维码，并返回内存 data URL。"""
        with tempfile.TemporaryDirectory(prefix="lark-auth-") as directory:
            output_name = "auth-qrcode.png"
            command = self._command([
                "auth", "qrcode", verification_url,
                "--output", output_name,
                "--size", "256",
            ])
            env = os.environ.copy()
            env["LARKSUITE_CLI_NO_UPDATE_NOTIFIER"] = "1"
            env["LARKSUITE_CLI_NO_SKILLS_NOTIFIER"] = "1"
            flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
            completed = subprocess.run(
                command,
                capture_output=True,
                env=env,
                creationflags=flags,
                cwd=directory,
                timeout=30,
                check=False,
            )
            image_path = Path(directory) / output_name
            if completed.returncode != 0 or not image_path.is_file():
                error = (completed.stderr or completed.stdout or b"").decode("utf-8", errors="replace").strip()
                raise LarkApiError(f"lark-cli 二维码生成失败：{error[:300] or '未生成图片'}")
            encoded = base64.b64encode(image_path.read_bytes()).decode("ascii")
        return f"data:image/png;base64,{encoded}"
    
    def resolve_url(self, url: str) -> dict[str, Any]:
        """解析飞书 URL"""
        return self._data(
            self._run(["base", "+url-resolve", "--url", url, "--as", "user", "--format", "json"])
        )
    
    def list_tables(self, base_token: str) -> list[dict[str, Any]]:
        """列出数据表"""
        tables = {}
        offset = 0
        while True:
            data = self._data(self._run([
                "base", "+table-list", "--base-token", base_token, "--as", "user", "--format", "json",
                "--limit", "100", "--offset", str(offset),
            ]))
            page = data.get("tables", data.get("items", []))
            for table in page:
                table_id = table.get("id") or table.get("table_id")
                if not table_id or table_id in tables:
                    raise LarkApiError("数据表列表发生变化，请重新读取")
                tables[table_id] = table
            offset += len(page)
            total = data.get("total", offset)
            if offset == total:
                return list(tables.values())
            if not page or offset > total:
                raise LarkApiError("数据表列表分页不完整，请重新读取")

    def list_workflows(self, base_token: str) -> list[dict[str, Any]]:
        return self._workflow_command("workflow-list", base_token).get("items") or []

    def get_workflow(self, base_token: str, workflow_id: str) -> dict[str, Any]:
        return self._workflow_command("workflow-get", base_token, "--workflow-id", workflow_id)

    def create_workflow(self, base_token: str, definition: dict[str, Any]) -> str:
        data = self._write_workflow("workflow-create", base_token, definition)
        workflow_id = data.get("workflow_id")
        if not workflow_id:
            raise LarkApiError("创建工作流后未返回工作流 ID，请重试")
        return str(workflow_id)

    def update_workflow(self, base_token: str, workflow_id: str, definition: dict[str, Any]) -> None:
        self._write_workflow("workflow-update", base_token, definition, "--workflow-id", workflow_id)

    def _write_workflow(self, command: str, base_token: str, definition: dict[str, Any], *args: str) -> dict[str, Any]:
        # Keep the relay credential out of process arguments.
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "workflow.json"
            path.write_text(json.dumps(definition, ensure_ascii=False), encoding="utf-8")
            return self._workflow_command(command, base_token, *args, "--json", f"@{path.name}", cwd=directory)

    def enable_workflow(self, base_token: str, workflow_id: str) -> None:
        self._workflow_command("workflow-enable", base_token, "--workflow-id", workflow_id)

    def get_button_binding(self, base_token: str, table_id: str, field_id: str) -> dict[str, Any]:
        return self._workflow_command("button-rule-get", base_token, "--table-id", table_id, "--field-id", field_id)

    def bind_button(self, base_token: str, table_id: str, field_id: str, workflow_id: str) -> None:
        self._workflow_command("button-rule-bind", base_token, "--table-id", table_id, "--field-id", field_id,
                               "--workflow-id", workflow_id)

    def _workflow_command(self, command: str, base_token: str, *args: str,
                          cwd: str | None = None) -> dict[str, Any]:
        return self._data(self._run(["base", f"+{command}", "--base-token", base_token,
                                    *args, "--as", "user", "--format", "json"], cwd=cwd))

    def create_table(
        self,
        base_token: str,
        name: str,
        fields: list[dict[str, Any]] | None = None,
    ) -> str:
        """创建数据表，返回 table_id

        Args:
            base_token: 多维表格 base_token
            name: 表名
            fields: 可选初始字段（首字段会作为 primary 字段）

        Returns:
            新表的 table_id
        """
        # lark-cli 提示：fields 第一个会成为 primary 字段；没传就放一个默认文本字段
        if not fields:
            fields = [{"name": "名称", "type": "text"}]
        args = [
            "base", "+table-create",
            "--base-token", base_token,
            "--name", name,
            "--fields", json.dumps(fields, ensure_ascii=False, separators=(",", ":")),
            "--as", "user",
            "--format", "json",
        ]
        payload = self._run(args)
        data = self._data(payload)
        table_id = (
            data.get("table_id")
            or data.get("tableId")
            or (data.get("table") or {}).get("id")
            or (data.get("table") or {}).get("table_id")
        )
        if not table_id:
            raise LarkApiError(
                f"创建表 {name} 成功但响应中没有 table_id", payload=payload
            )
        return str(table_id)
    
    def get_table(self, base_token: str, table_id: str) -> dict[str, Any]:
        """获取数据表详情"""
        data = self._data(
            self._run(
                ["base", "+table-get", "--base-token", base_token, "--table-id", table_id, "--as", "user", "--format", "json"]
            )
        )
        return data
    
    def list_fields(self, base_token: str, table_id: str) -> list[dict[str, Any]]:
        """使用飞书字段列表游标读取完整 schema，保持现有调用方的类型格式。"""
        # Base v3 的 offset 列表顺序可能变化；bitable v1 返回连续的 page_token。
        url = f"/open-apis/bitable/v1/apps/{base_token}/tables/{table_id}/fields"
        legacy_types = {
            1: "text", 2: "number", 3: "select", 4: "select", 5: "datetime",
            7: "checkbox", 11: "user", 13: "text", 15: "text", 17: "attachment",
            18: "link", 19: "lookup", 20: "formula", 21: "link", 22: "location",
            23: "group_chat", 1001: "created_at", 1002: "updated_at",
            1003: "created_by", 1004: "updated_by", 1005: "auto_number",
        }
        fields: dict[str, dict[str, Any]] = {}
        expected_total: int | None = None
        token: str | None = None
        seen_tokens: set[str] = set()
        while True:
            params: dict[str, Any] = {"page_size": 100}
            if token:
                params["page_token"] = token
            data = self._data(self._run([
                "api", "GET", url, "--params", json.dumps(params, ensure_ascii=False),
                "--as", "user", "--format", "json",
            ]))
            page = data.get("items")
            total = data.get("total")
            if not isinstance(page, list) or not isinstance(data.get("has_more"), bool) or not isinstance(total, int) or isinstance(total, bool) or total < 0:
                raise LarkApiError("字段列表响应不完整，无法确认字段是否完整")
            if expected_total is None:
                expected_total = total
            elif total != expected_total:
                raise LarkApiError("字段列表读取期间总数发生变化，请重试")
            for item in page:
                if not isinstance(item, dict) or not item.get("field_id"):
                    raise LarkApiError("字段列表存在缺少 field_id 的字段，无法确认字段是否完整")
                field_id = str(item["field_id"])
                if field_id in fields:
                    raise LarkApiError("字段列表游标分页出现重复字段，无法确认字段是否完整")
                field = dict(item)
                field["id"] = field_id
                field["name"] = item.get("field_name", "")
                field["type"] = legacy_types.get(item.get("type"), item.get("type"))
                fields[field_id] = field
            if not data["has_more"]:
                if len(fields) != expected_total:
                    raise LarkApiError(
                        f"字段列表分页不完整：期望 {expected_total} 个字段，实际获得 {len(fields)} 个唯一字段"
                    )
                return list(fields.values())
            next_token = data.get("page_token")
            if not page or not isinstance(next_token, str) or not next_token or next_token in seen_tokens:
                raise LarkApiError("字段列表分页游标无效，无法确认字段是否完整")
            seen_tokens.add(next_token)
            token = next_token

    def create_fields(
        self,
        base_token: str,
        table_id: str,
        fields: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        """一次创建一组字段；调用方负责先按字段名去重。"""
        if not fields:
            return []
        data = self._data(self._run([
            "base", "+field-create", "--base-token", base_token,
            "--table-id", table_id,
            "--json", json.dumps(fields, ensure_ascii=False, separators=(",", ":")),
            "--as", "user", "--format", "json",
        ]))
        for key in ("fields", "items", "created"):
            created = data.get(key)
            if isinstance(created, list):
                return created
        # Some CLI responses only acknowledge creation. Callers verify the schema by reading it back.
        return []

    def rename_bitable_field(self, base_token: str, table_id: str, field_id: str, old_name: str, new_name: str) -> None:
        target = ["--base-token", base_token, "--table-id", table_id, "--field-id", field_id,
                  "--as", "user", "--format", "json"]
        definition = self._data(self._run(["base", "+field-get", *target])).get("field") or {}
        if definition.get("name") != old_name or not definition.get("type"):
            raise LarkApiError(f"字段已变化，请重新核对：{old_name}")
        payload = {key: value for key, value in definition.items()
                   if key not in {"id", "field_id", "primary", "is_primary"}}
        payload["name"] = new_name
        self._data(self._run(["base", "+field-update", *target, "--yes",
                            "--json", json.dumps(payload, ensure_ascii=False, separators=(",", ":"))]))

    def upload_record_attachments(
        self,
        base_token: str,
        table_id: str,
        record_id: str,
        field_id: str,
        files: list[str | Path],
    ) -> dict[str, Any]:
        """按传入顺序把本地文件追加到一个附件单元格。"""
        if not files:
            return {}
        args = [
            "base", "+record-upload-attachment", "--base-token", base_token,
            "--table-id", table_id, "--record-id", record_id,
            "--field-id", field_id,
        ]
        paths = [Path(file).resolve() for file in files]
        for path in paths:
            if not path.is_file():
                raise ValueError(f"附件不存在：{path}")
        args.extend(["--as", "user", "--format", "json"])
        # CLI只接收工作目录内相对路径；分目录暂存以保留同名附件及原文件名。
        with tempfile.TemporaryDirectory(prefix="lark-attachments-") as directory:
            for index, path in enumerate(paths):
                target = Path(directory) / str(index) / path.name
                target.parent.mkdir()
                shutil.copyfile(path, target)
                args.extend(["--file", f"./{index}/{path.name}"])
            return self._data(self._run(args, cwd=directory))

    def download_record_attachments(
        self,
        base_token: str,
        table_id: str,
        record_id: str,
        file_tokens: list[str],
        output_dir: str | Path,
    ) -> list[str]:
        """下载指定附件 token，并返回 lark-cli 实际保存的文件路径。"""
        if not file_tokens:
            return []
        target = Path(output_dir).resolve()
        target.mkdir(parents=True, exist_ok=True)
        args = [
            "base", "+record-download-attachment", "--base-token", base_token,
            "--table-id", table_id, "--record-id", record_id,
        ]
        for token in file_tokens:
            args.extend(["--file-token", token])
        args.extend(["--output", "./", "--overwrite", "--as", "user", "--format", "json"])
        data = self._data(self._run(args, cwd=target))
        paths = data.get("paths") or data.get("files") or data.get("items") or []
        result: list[str] = []
        for item in paths:
            value = item.get("path") if isinstance(item, dict) else item
            if value:
                path = Path(value)
                path = (path if path.is_absolute() else target / path).resolve()
                if not path.is_relative_to(target) or not path.is_file():
                    raise LarkApiError("附件下载返回的路径无效或超出目标目录")
                result.append(str(path))
        if not result:
            result = [str(path) for path in sorted(target.iterdir()) if path.is_file()]
        return result

    def upload_attachment_image(self, base_token: str, path: str | Path) -> str:
        """上传图片素材并返回token；此步骤不修改附件单元格。"""
        source = Path(path).resolve()
        if not source.is_file() or not 0 < source.stat().st_size <= 20 * 1024 * 1024:
            raise ValueError("独立图片上传要求文件存在且大小不超过20MB")
        with tempfile.TemporaryDirectory(prefix="lark-media-") as directory:
            shutil.copyfile(source, Path(directory) / source.name)
            data = self._data(self._run(["api", "POST", "/open-apis/drive/v1/medias/upload_all",
                "--file", f"file=./{source.name}", "--data", "-", "--as", "user", "--format", "json"],
                stdin={"file_name": source.name, "parent_type": "bitable_image",
                       "parent_node": base_token, "size": source.stat().st_size}, cwd=directory))
        token = data.get("file_token")
        if not isinstance(token, str) or not token:
            raise LarkApiError("素材上传响应缺少file_token，上传结果待核对")
        return token

    def update_attachment_fields(self, base_token: str, table_id: str, record_id: str,
                                 fields: dict[str, list[dict[str, str]] | str]) -> dict[str, Any]:
        data = self._data(self._run(["api", "PUT",
            f"/open-apis/bitable/v1/apps/{base_token}/tables/{table_id}/records/{record_id}",
            "--data", "-", "--as", "user", "--format", "json"], stdin={"fields": fields}))
        record = data.get("record") or {}
        return record if isinstance(record, dict) and record.get("record_id") == record_id else {}

    def get_attachment_records(self, base_token: str, table_id: str, record_ids: list[str]) -> list[dict[str, Any]]:
        """用于附件和图注更新确认；按原生接口每组100条读取。"""
        result = []
        for start in range(0, len(record_ids), 100):
            data = self._data(self._run(["api", "POST",
                f"/open-apis/bitable/v1/apps/{base_token}/tables/{table_id}/records/batch_get",
                "--data", "-", "--as", "user", "--format", "json"],
                stdin={"record_ids": record_ids[start:start + 100]}))
            result.extend(self._normalize_record_page(data))
        if {r["record_id"] for r in result} != set(record_ids):
            raise LarkApiError("附件核验未读齐所选记录")
        return result

    def remove_record_attachments(self, base_token: str, table_id: str, record_id: str,
                                  field_id: str, tokens: list[str]) -> dict[str, Any]:
        if not tokens:
            return {}
        result = {}
        for start in range(0, len(tokens), 50):
            args = ["base", "+record-remove-attachment", "--base-token", base_token,
                    "--table-id", table_id, "--record-id", record_id, "--field-id", field_id]
            for token in tokens[start:start + 50]:
                args.extend(["--file-token", token])
            result = self._data(self._run([*args, "--yes", "--as", "user", "--format", "json"]))
        return result

    def view_visible_fields(self, base_token: str, table_id: str, view_id: str) -> list[str]:
        data = self._data(self._run(["base", "+view-get-visible-fields", "--base-token", base_token,
            "--table-id", table_id, "--view-id", view_id, "--as", "user", "--format", "json"]))
        if not isinstance(data.get("visible_fields"), list):
            raise LarkApiError("无法读取视图可见字段，拒绝修改顺序")
        return list(data["visible_fields"])

    def set_view_visible_fields(self, base_token: str, table_id: str, view_id: str, names: list[str]) -> None:
        self._run(["base", "+view-set-visible-fields", "--base-token", base_token,
            "--table-id", table_id, "--view-id", view_id,
            "--json", json.dumps({"visible_fields": names}, ensure_ascii=False),
            "--as", "user", "--format", "json"])
    
    def list_views(self, base_token: str, table_id: str) -> list[dict[str, Any]]:
        """列出视图"""
        views = {}
        while True:
            data = self._data(self._run([
                "base", "+view-list", "--base-token", base_token, "--table-id", table_id,
                "--limit", "200", "--offset", str(len(views)), "--as", "user", "--format", "json",
            ]))
            page = data.get("views", data.get("items")) or []
            for view in page:
                view_id = view.get("id") or view.get("view_id")
                if not view_id or view_id in views:
                    raise LarkApiError("视图列表发生变化，请重新读取")
                views[view_id] = view
            total = data.get("total", len(views))
            if len(views) == total:
                return list(views.values())
            if not page or len(views) > total:
                raise LarkApiError("视图列表分页不完整，请重新读取")

    def list_colored_field_ids(self, lark_url: str, base_token: str, table_id: str, view_id: str) -> set[str]:
        """Return fields with an explicit whole-column fill in this view."""
        from components.color_service import ColorAutomationError, ColorService

        url = urlsplit(lark_url)
        base_url = urlunsplit((url.scheme, url.netloc, f"/base/{base_token}", "", ""))
        try:
            return set(ColorService().read_column_colors(base_url, table_id, view_id))
        except ColorAutomationError as exc:
            raise LarkApiError(str(exc)) from exc

    def search_records(
        self,
        base_token: str,
        table_id: str,
        sku: str,
    ) -> list[dict[str, Any]]:
        """按商品编号精确查找记录，并返回字段名到单元格值的映射。"""
        filter_json = json.dumps(
            {"logic": "and", "conditions": [["商品编号", "==", str(sku)]]},
            ensure_ascii=False,
            separators=(",", ":"),
        )
        data = self._data(
            self._run(
                [
                    "base", "+record-list",
                    "--base-token", base_token,
                    "--table-id", table_id,
                    "--field-id", "商品编号",
                    "--field-id", "主图详情图片路径",
                    "--filter-json", filter_json,
                    "--limit", "200",
                    "--as", "user",
                    "--format", "json",
                ]
            )
        )
        field_names = list(data.get("fields", []))
        record_ids = list(data.get("record_id_list", []))
        rows = list(data.get("data", []))
        records: list[dict[str, Any]] = []
        for record_id, values in zip(record_ids, rows, strict=False):
            fields = dict(zip(field_names, values, strict=False))
            if str(fields.get("商品编号") or "").strip() == str(sku).strip():
                records.append({"record_id": record_id, "fields": fields})
        return records

    def read_image_path_field(
        self,
        base_token: str,
        table_id: str,
        sku: str,
        field_name: str = "主图详情图片路径",
    ) -> list[str]:
        """读取 SKU 图片路径字段，兼容多路径和飞书 Markdown 链接格式。"""
        records = self.search_records(base_token, table_id, sku)
        if not records:
            return []

        raw_value = records[0]["fields"].get(field_name)
        if not raw_value:
            return []

        if isinstance(raw_value, list):
            raw_paths = [str(value).strip() for value in raw_value if str(value).strip()]
        else:
            raw_paths = [
                value.strip()
                for value in re.split(r"[\n;；]", str(raw_value))
                if value.strip()
            ]

        paths: list[str] = []
        for raw_path in raw_paths:
            markdown_match = re.fullmatch(r"\[(.+?)\]\((.+)\)", raw_path)
            paths.append(markdown_match.group(1) if markdown_match else raw_path)
        return paths

    def list_records(
        self,
        base_token: str,
        table_id: str,
        *,
        view_id: str | None = None,
        field_names: list[str] | None = None,
        page_size: int = 200,
        filter_spec: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        """分页读取数据表记录，可限定视图和返回字段。"""
        page_size = max(1, min(page_size, 200))
        offset = 0
        records: list[dict[str, Any]] = []
        while True:
            args = [
                "base", "+record-list",
                "--base-token", base_token,
                "--table-id", table_id,
                "--offset", str(offset),
                "--limit", str(page_size),
                "--as", "user",
                "--format", "json",
            ]
            if view_id:
                args.extend(["--view-id", view_id])
            if filter_spec:
                args.extend(["--filter-json", json.dumps(filter_spec, ensure_ascii=False)])
            for field_name in field_names or []:
                args.extend(["--field-id", field_name])
            data = self._data(self._run(args))
            page = self._normalize_record_page(data)
            records.extend(page)
            total = data.get("total")
            has_more = data.get("has_more")
            offset += len(page)
            if not page or len(page) < page_size:
                break
            if total is not None and offset >= int(total):
                break
            if has_more is False:
                break
        return records

    def get_record(self, base_token: str, table_id: str, record_id: str,
                   field_names: list[str] | None = None) -> dict[str, Any]:
        args = ["base", "+record-get", "--base-token", base_token, "--table-id", table_id,
                "--record-id", record_id, "--as", "user", "--format", "json"]
        for name in field_names or []:
            args.extend(["--field-id", name])
        rows = self._normalize_record_page(self._data(self._run(args)))
        match = next((row for row in rows if row["record_id"] == record_id), None)
        if match is None:
            raise LarkApiError("飞书记录不存在或已删除")
        return match

    @staticmethod
    def _normalize_record_page(data: dict[str, Any]) -> list[dict[str, Any]]:
        """将 ``+record-list`` 的不同输出格式统一为记录对象数组。

        lark-cli 当前默认返回列式矩阵：``fields`` 给出列名，
        ``record_id_list`` 给出记录 ID，``data`` 给出对应的二维单元格值。
        旧版本或测试替身也可能直接返回 ``records`` / ``items`` 对象数组。
        未知格式必须报错，不能静默解释成空表。
        """
        for key in ("records", "items"):
            if key in data:
                raw_records = data[key]
                if not isinstance(raw_records, list) or not all(
                    isinstance(record, dict) for record in raw_records
                ):
                    raise LarkApiError(f"lark-cli 返回的 {key} 不是记录对象数组")
                return list(raw_records)

        matrix_keys = {"fields", "record_id_list", "data"}
        if matrix_keys.issubset(data):
            field_names = data["fields"]
            record_ids = data["record_id_list"]
            rows = data["data"]
            if not all(
                isinstance(value, list)
                for value in (field_names, record_ids, rows)
            ):
                raise LarkApiError("lark-cli 返回的记录矩阵字段类型无效")
            if len(record_ids) != len(rows):
                raise LarkApiError(
                    "lark-cli 返回的 record_id_list 与 data 行数不一致"
                )

            records: list[dict[str, Any]] = []
            for record_id, row in zip(record_ids, rows, strict=True):
                if not isinstance(row, list) or len(row) != len(field_names):
                    raise LarkApiError("lark-cli 返回的记录行与 fields 列数不一致")
                records.append(
                    {
                        "record_id": str(record_id),
                        "fields": dict(zip(field_names, row, strict=True)),
                    }
                )
            return records

        raise LarkApiError(
            "无法识别 lark-cli 的记录列表响应，缺少 records/items 或记录矩阵字段"
        )

    def batch_update_records(
        self,
        base_token: str,
        table_id: str,
        update_records: dict[str, dict[str, Any]],
    ) -> dict[str, Any]:
        """批量更新已有记录；单次最多 200 条。"""
        if not update_records:
            return {}
        if len(update_records) > 200:
            raise ValueError("飞书单次批量更新最多支持 200 条记录")

        import tempfile

        backend_dir = Path(__file__).resolve().parent.parent
        with tempfile.NamedTemporaryFile(
            mode="w",
            suffix=".json",
            dir=str(backend_dir),
            prefix="_lark_bru_",
            delete=False,
            encoding="utf-8",
        ) as file:
            json.dump({"update_records": update_records}, file, ensure_ascii=False)
            tmp_path = file.name
        try:
            delays = (1, 2, 4)
            for attempt in range(len(delays) + 1):
                try:
                    payload = self._run(
                        [
                            "base", "+record-batch-update",
                            "--base-token", base_token,
                            "--table-id", table_id,
                            "--json", f"@{Path(tmp_path).name}",
                            "--as", "user",
                            "--format", "json",
                        ],
                        cwd=str(backend_dir),
                    )
                    return self._data(payload)
                except LarkApiError as exc:
                    if exc.code not in {1254290, 1254291} or attempt == len(delays):
                        raise
                    time.sleep(delays[attempt])
        finally:
            try:
                Path(tmp_path).unlink()
            except OSError:
                pass
        raise AssertionError("unreachable")
    
    def create_text_field(self, base_token: str, table_id: str, name: str) -> str:
        """创建文本字段"""
        payload = self._run(
            [
                "base", "+field-create", "--base-token", base_token, "--table-id", table_id,
                "--json", json.dumps({"name": name, "type": "text"}, ensure_ascii=False),
                "--as", "user", "--format", "json",
            ]
        )
        data = self._data(payload)
        field = data.get("field", data)
        field_id = field.get("id") or field.get("field_id")
        if not field_id:
            raise LarkApiError(f"创建字段 {name} 成功但响应中没有 field_id", payload=payload)
        return str(field_id)
    
    def batch_create_records(
        self,
        base_token: str,
        table_id: str,
        records: list[dict[str, Any]]
    ) -> dict[str, Any]:
        """批量创建记录

        shortcut 使用 `{"fields": [...], "rows": [[...]]}`，每行按 fields
        顺序提供 CellValue。调用方仍可传 OpenAPI 风格的
        `[{"fields": {field_id: value}}]`，本方法负责转换。
        """
        import tempfile
        backend_dir = Path(__file__).resolve().parent.parent
        field_keys: list[str] = []
        for record in records:
            for key in (record.get("fields") or {}).keys():
                if key not in field_keys:
                    field_keys.append(key)
        rows = [
            [(record.get("fields") or {}).get(key) for key in field_keys]
            for record in records
        ]

        with tempfile.NamedTemporaryFile(
            mode="w",
            suffix=".json",
            dir=str(backend_dir),
            prefix="_lark_bcr_",
            delete=False,
            encoding="utf-8",
        ) as f:
            json.dump({"fields": field_keys, "rows": rows}, f, ensure_ascii=False)
            tmp_path = f.name
        try:
            payload = self._run(
                [
                    "base", "+record-batch-create",
                    "--base-token", base_token,
                    "--table-id", table_id,
                    "--json", f"@{Path(tmp_path).name}",
                    "--as", "user", "--format", "json",
                ],
                cwd=str(backend_dir),
            )
            return self._data(payload)
        finally:
            try:
                Path(tmp_path).unlink()
            except OSError:
                pass
    
    def raw_post(self, path: str, body: dict[str, Any], params: dict[str, Any] | None = None) -> dict[str, Any]:
        """原始 POST 请求"""
        args = ["api", "POST", path, "--data", "-", "--as", "user", "--format", "json"]
        if params:
            args.extend(["--params", json.dumps(params, ensure_ascii=False, separators=(",", ":"))])
        return self._data(self._run(args, stdin=body))
    
    def post_with_write_retry(
        self, 
        path: str, 
        body: dict[str, Any], 
        params: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        """带重试的写入请求"""
        delays = (1, 2, 4)
        for attempt in range(len(delays) + 1):
            try:
                return self.raw_post(path, body, params)
            except LarkApiError as exc:
                if exc.code not in {1254290, 1254291} or attempt == len(delays):
                    raise
                time.sleep(delays[attempt])
        raise AssertionError("unreachable")


def _chunks(items: list[Any], size: int = 100) -> list[list[Any]]:
    """分块"""
    return [items[index : index + size] for index in range(0, len(items), size)]
