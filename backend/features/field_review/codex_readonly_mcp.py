"""Task-bound, read-only MCP tools for Codex mapping recommendations.

Run as ``python -m features.field_review.codex_readonly_mcp --task-id ID`` from
the backend directory. The process only performs GET requests to the local
backend's existing AI query endpoints. It deliberately has no rule, draft,
file, or Feishu write tool.
"""

from __future__ import annotations

import argparse
import base64
import json
import sys
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit, quote
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener


MAX_RESPONSE_BYTES = 2 * 1024 * 1024
MAX_PAGE_SIZE = 50
PROTOCOL_VERSIONS = {"2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25"}


class _NoRedirects(HTTPRedirectHandler):
    def redirect_request(self, request: Request, fp: Any, code: int, msg: str,
                         headers: Any, newurl: str) -> None:
        raise ValueError("后端查询发生重定向")


def _validate_base_url(value: str) -> str:
    parsed = urlsplit(value.rstrip("/"))
    if parsed.scheme != "http" or parsed.hostname not in {"127.0.0.1", "localhost", "::1"}:
        raise ValueError("AI 查询后端必须使用本机 HTTP 地址")
    if parsed.username or parsed.password or parsed.query or parsed.fragment or parsed.path not in {"", "/"}:
        raise ValueError("AI 查询后端地址无效")
    return value.rstrip("/")


def _validate_task_id(value: str) -> str:
    if not value or len(value) > 128 or any(char in value for char in "/\\?#\x00"):
        raise ValueError("任务 ID 无效")
    return value


def _string(arguments: dict[str, Any], name: str, *, required: bool = False,
            max_length: int = 512) -> str:
    value = arguments.get(name, "")
    if not isinstance(value, str) or len(value) > max_length or (required and not value.strip()):
        raise ValueError(f"参数 {name} 无效")
    return value


def _limit(arguments: dict[str, Any]) -> int:
    value = arguments.get("limit", 30)
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= MAX_PAGE_SIZE:
        raise ValueError(f"limit 必须在 1 到 {MAX_PAGE_SIZE} 之间")
    return value


def _validate_arguments(name: str, arguments: Any, *, global_mode: bool = False, meeting_mode: bool = False) -> dict[str, Any]:
    if not isinstance(arguments, dict):
        raise ValueError("工具参数必须是对象")
    allowed = {
        "get_task_context": set(),
        "search_field_inventory": {"scope", "major", "minor", "query", "cursor", "limit"},
        "get_field_evidence": {"source_path", "major", "minor", "cursor", "limit"},
        "get_effective_mapping": {"source_path", "major", "minor"},
        "get_evidence_markdown": {"evidence_id"},
        "get_evidence_image": {"evidence_id"},
    }
    if meeting_mode and not global_mode:
        allowed["get_meeting_evidence"] = {"evidence_id"}
    if global_mode:
        del allowed["get_task_context"]
        allowed["get_group_history"] = {"subject_id", "cursor", "limit"}
        allowed["get_approved_history"] = {"source_path", "major", "minor", "task_id", "cursor", "limit"}
        allowed["get_history_coverage"] = {"section", "cursor", "limit"}
    if name not in allowed:
        raise KeyError("未知的只读查询工具")
    if set(arguments) - allowed[name]:
        raise ValueError("工具参数包含不支持的字段")
    if name == "get_task_context":
        return {}
    if name in {"get_approved_history", "get_history_coverage"}:
        values = {"cursor": _string(arguments, "cursor", max_length=10), "limit": _limit(arguments)}
        if name == "get_history_coverage":
            section = _string(arguments, "section", max_length=20) or "categories"
            if section not in {"categories", "tasks", "differences", "gaps"}:
                raise ValueError("历史覆盖范围无效")
            return {**values, "section": section}
        return {**values, "section": "rows", "source_path": _string(arguments, "source_path", required=True),
                "major": _string(arguments, "major"), "minor": _string(arguments, "minor"),
                "task_id": _string(arguments, "task_id", max_length=128)}
    if name == "get_group_history":
        subject_id = _string(arguments, "subject_id", required=True, max_length=256)
        prefix, separator, identifier = subject_id.partition(":")
        if (not separator or prefix not in {"group", "rule"} or not identifier
                or any(char not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_" for char in identifier)):
            raise ValueError("字段稳定 ID 无效")
        return {"subject_id": subject_id, "cursor": _string(arguments, "cursor", max_length=10),
                "limit": _limit(arguments)}
    if name in {"get_evidence_markdown", "get_evidence_image", "get_meeting_evidence"}:
        evidence_id = _string(arguments, "evidence_id", required=True, max_length=128)
        identifier = evidence_id.removeprefix("history:") if global_mode else evidence_id
        if not identifier or any(char not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_" for char in identifier):
            raise ValueError("证据 ID 无效")
        return {"evidence_id": evidence_id}
    if name == "search_field_inventory":
        scope = _string(arguments, "scope", max_length=20) or "all"
        if scope not in {"all", "global", "persistent", "major", "minor", "observed"}:
            raise ValueError("字段范围无效")
        return {
            "scope": scope, "major": _string(arguments, "major"),
            "minor": _string(arguments, "minor"), "query": _string(arguments, "query"),
            "cursor": _string(arguments, "cursor", max_length=10), "limit": _limit(arguments),
        }
    if name == "get_field_evidence":
        return {
            "source_path": _string(arguments, "source_path", required=True),
            "major": _string(arguments, "major"), "minor": _string(arguments, "minor"),
            "cursor": _string(arguments, "cursor", max_length=10), "limit": _limit(arguments),
        }
    return {
        "source_path": _string(arguments, "source_path", required=True),
        "major": _string(arguments, "major", required=True),
        "minor": _string(arguments, "minor", required=True),
    }


TOOLS: list[dict[str, Any]] = [
    {
        "name": "get_task_context",
        "description": "读取本次小类审核任务的路径、分类、草稿哈希和映射版本；任务 ID 已在启动时绑定。",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
        "annotations": {"readOnlyHint": True},
    },
    {
        "name": "search_field_inventory",
        "description": "分页检索现有全局、持久、大类、小类规则和未映射原路径，返回稳定组/规则 ID 与映射版本。",
        "inputSchema": {
            "type": "object", "properties": {
                "scope": {"type": "string", "enum": ["all", "global", "persistent", "major", "minor", "observed"]},
                "major": {"type": "string"}, "minor": {"type": "string"},
                "query": {"type": "string"}, "cursor": {"type": "string"},
                "limit": {"type": "integer", "minimum": 1, "maximum": MAX_PAGE_SIZE},
            }, "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": True},
    },
    {
        "name": "get_field_evidence",
        "description": "按原三级路径分页读取 SKU 示例值、来源、逐图 MD/图片可用性和证据 ID。",
        "inputSchema": {
            "type": "object", "properties": {
                "source_path": {"type": "string"}, "major": {"type": "string"},
                "minor": {"type": "string"}, "cursor": {"type": "string"},
                "limit": {"type": "integer", "minimum": 1, "maximum": MAX_PAGE_SIZE},
            }, "required": ["source_path"], "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": True},
    },
    {
        "name": "get_effective_mapping",
        "description": "读取指定原路径在大类/小类中的当前生效链、各层规则 ID 和最终映射预览。",
        "inputSchema": {
            "type": "object", "properties": {
                "source_path": {"type": "string"}, "major": {"type": "string"},
                "minor": {"type": "string"},
            }, "required": ["source_path", "major", "minor"], "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": True},
    },
]
for kind in ("markdown", "image"):
    TOOLS.append({
        "name": f"get_evidence_{kind}",
        "description": "按证据 ID 读取原始逐图 MD，先于看图片使用。" if kind == "markdown" else "按证据 ID 查看当时提取参数的原图/长图，MD 不足时使用。",
        "inputSchema": {"type": "object", "properties": {"evidence_id": {"type": "string"}},
                        "required": ["evidence_id"], "additionalProperties": False},
        "annotations": {"readOnlyHint": True},
    })

MEETING_TOOLS = TOOLS + [{"name": "get_meeting_evidence", "description": "读取当前任务会议清单中给定证据 ID 的同 SKU 参数原图。",
    "inputSchema": {"type": "object", "properties": {"evidence_id": {"type": "string"}},
                    "required": ["evidence_id"], "additionalProperties": False},
    "annotations": {"readOnlyHint": True}}]

GLOBAL_TOOLS = [tool for tool in TOOLS if tool["name"] not in {"get_task_context", "get_meeting_evidence"}] + [{
    "name": "get_group_history",
    "description": "根据 group:ID 或 rule:ID 稳定字段 ID 分页读取变更历史；按 next_cursor 继续查询，结果仅供巡检建议取证。",
    "inputSchema": {"type": "object", "properties": {
        "subject_id": {"type": "string"}, "cursor": {"type": "string", "maxLength": 10},
        "limit": {"type": "integer", "minimum": 1, "maximum": MAX_PAGE_SIZE}},
                    "required": ["subject_id"], "additionalProperties": False},
    "annotations": {"readOnlyHint": True},
}]
for name, properties, required, description in (
    ("get_approved_history", {"source_path": {"type": "string"}, "major": {"type": "string"},
      "minor": {"type": "string"}, "task_id": {"type": "string"}}, ["source_path"],
     "按原路径分页读取全部已批准映射历史，包含旧SKU值、历史与当前分类、执行归属、任务出处和history:证据ID；不得以最新目录替代历史。"),
    ("get_history_coverage", {"section": {"type": "string", "enum": ["categories", "tasks", "differences", "gaps"]}}, [],
     "分页核对已批准任务、品类覆盖、尚待人工决定的分类差异与产物缺口；有缺口不得宣称完成或归档旧全局组。"),
):
    GLOBAL_TOOLS.append({"name": name, "description": description,
        "inputSchema": {"type": "object", "properties": {**properties, "cursor": {"type": "string", "maxLength": 10},
            "limit": {"type": "integer", "minimum": 1, "maximum": MAX_PAGE_SIZE}},
            "required": required, "additionalProperties": False}, "annotations": {"readOnlyHint": True}})


class ReadonlyMcpServer:
    def __init__(self, task_id: str, api_base_url: str, *, global_mode: bool = False, meeting_mode: bool = False) -> None:
        self.global_mode = global_mode
        self.meeting_mode = meeting_mode
        self.task_id = "" if global_mode else _validate_task_id(task_id)
        self.tools = GLOBAL_TOOLS if global_mode else MEETING_TOOLS if meeting_mode else TOOLS
        self.api_base_url = _validate_base_url(api_base_url)
        # Never inherit a machine-wide proxy for the loopback-only query bridge.
        self.opener = build_opener(ProxyHandler({}), _NoRedirects())

    def _read(self, path: str, params: dict[str, Any] | None = None,
              *, max_bytes: int = MAX_RESPONSE_BYTES) -> tuple[bytes, str]:
        url = self.api_base_url + path
        if params:
            url += "?" + urlencode(params)
        request = Request(url, headers={"Accept": "application/json"}, method="GET")
        try:
            with self.opener.open(request, timeout=20) as response:
                raw = response.read(max_bytes + 1)
                media_type = response.headers.get_content_type()
        except HTTPError as error:
            raise ValueError(f"查询接口返回 HTTP {error.code}") from error
        except URLError as error:
            raise ValueError("本机查询接口不可用") from error
        except OSError as error:
            raise ValueError("本机查询接口读取失败") from error
        if len(raw) > max_bytes:
            raise ValueError("查询结果超过大小限制")
        return raw, media_type

    def _get(self, path: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        raw, _ = self._read(path, params)
        result = json.loads(raw)
        if not isinstance(result, dict):
            raise ValueError("查询接口响应不是对象")
        return result

    def call(self, name: str, arguments: Any) -> dict[str, Any]:
        values = _validate_arguments(name, arguments, global_mode=self.global_mode, meeting_mode=self.meeting_mode)
        if name == "get_meeting_evidence":
            raw, media_type = self._read(f"/api/tasks/{quote(self.task_id, safe='')}/meeting-review/evidence/{quote(values['evidence_id'], safe='')}", max_bytes=20 * 1024 * 1024)
            if media_type not in {"image/png", "image/jpeg", "image/webp", "image/gif", "image/bmp"}:
                raise ValueError("会议证据不是支持的图片")
            return {"evidence_id": values["evidence_id"], "data": base64.b64encode(raw).decode("ascii"), "mime_type": media_type}
        if name == "get_task_context":
            return self._get(f"/api/tasks/{quote(self.task_id, safe='')}/mapping-review/ai-context")
        if name == "get_group_history":
            return self._get("/api/global-ai-review/query/history", values)
        if name in {"get_approved_history", "get_history_coverage"}:
            return self._get("/api/global-ai-review/history/coverage", values)
        if name in {"get_evidence_markdown", "get_evidence_image"}:
            kind = "markdown" if name.endswith("markdown") else "image"
            raw, media_type = self._read(
                (f"/api/global-ai-review/history/evidence/{quote(values['evidence_id'], safe='')}/{kind}" if values["evidence_id"].startswith("history:") else
                 f"/api/field-mapping-groups/evidence/{quote(values['evidence_id'], safe='')}/{kind}"),
                max_bytes=1024 * 1024 if kind == "markdown" else 25 * 1024 * 1024,
            )
            if kind == "markdown":
                return {"evidence_id": values["evidence_id"], "text": raw.decode("utf-8-sig")}
            if media_type not in {"image/jpeg", "image/png", "image/webp", "image/gif", "image/bmp"}:
                raise ValueError("证据图片类型无效")
            return {"evidence_id": values["evidence_id"], "data": base64.b64encode(raw).decode("ascii"),
                    "mime_type": media_type}
        path = {
            "search_field_inventory": "/api/field-mapping-groups/ai/inventory",
            "get_field_evidence": "/api/field-mapping-groups/ai/evidence",
            "get_effective_mapping": "/api/field-mapping-groups/ai/effective",
        }[name]
        result = self._get(path, values)
        if name == "search_field_inventory":
            for item in result.get("items") or []:
                item["evidence_ref"] = (f"rule:{item['rule_id']}" if item.get("rule_id") else
                                        f"group:{item['group_id']}" if item.get("group_id") else "")
        return result

    def handle(self, request: dict[str, Any]) -> dict[str, Any] | None:
        request_id = request.get("id")
        method = request.get("method")
        if method == "notifications/initialized":
            return None
        if request_id is None:
            return None
        try:
            if method == "initialize":
                params = request.get("params") or {}
                version = params.get("protocolVersion")
                if version not in PROTOCOL_VERSIONS:
                    version = "2025-06-18"
                result = {
                    "protocolVersion": version, "capabilities": {"tools": {}},
                    "serverInfo": {"name": "field-review-readonly", "version": "1.0.0"},
                    "instructions": ("仅可查询全局字段规则、历史和证据；本服务没有写入工具。" if self.global_mode else
                                     "仅可查询启动时绑定的字段审核任务和只读映射证据；本服务没有写入工具。"),
                }
            elif method == "ping":
                result = {}
            elif method == "tools/list":
                result = {"tools": self.tools}
            elif method == "tools/call":
                params = request.get("params") or {}
                name = params.get("name")
                if not isinstance(name, str) or name not in {tool["name"] for tool in self.tools}:
                    return {"jsonrpc": "2.0", "id": request_id,
                            "error": {"code": -32602, "message": "未知的只读查询工具"}}
                try:
                    payload = self.call(name, params.get("arguments", {}))
                    result = {
                        "content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False)}],
                        "structuredContent": payload, "isError": False,
                    }
                    if name in {"get_evidence_image", "get_meeting_evidence"}:
                        result = {"content": [
                            {"type": "text", "text": f"evidence:{payload['evidence_id']}"},
                            {"type": "image", "data": payload["data"], "mimeType": payload["mime_type"]},
                        ], "isError": False}
                except (ValueError, TypeError, json.JSONDecodeError) as error:
                    result = {"content": [{"type": "text", "text": str(error)}], "isError": True}
            else:
                return {"jsonrpc": "2.0", "id": request_id,
                        "error": {"code": -32601, "message": "不支持的 MCP 方法"}}
            return {"jsonrpc": "2.0", "id": request_id, "result": result}
        except (ValueError, TypeError, AttributeError) as error:
            return {"jsonrpc": "2.0", "id": request_id,
                    "error": {"code": -32602, "message": str(error)}}


def main() -> int:
    parser = argparse.ArgumentParser(description="字段映射只读 MCP 服务")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--task-id")
    mode.add_argument("--global", dest="global_mode", action="store_true")
    parser.add_argument("--api-base-url", default="http://127.0.0.1:8000")
    parser.add_argument("--meeting", action="store_true")
    args = parser.parse_args()
    server = ReadonlyMcpServer(args.task_id or "", args.api_base_url, global_mode=args.global_mode, meeting_mode=args.meeting)
    for line in sys.stdin:
        try:
            request = json.loads(line)
            if not isinstance(request, dict) or request.get("jsonrpc") != "2.0":
                response = {"jsonrpc": "2.0", "id": request.get("id") if isinstance(request, dict) else None,
                            "error": {"code": -32600, "message": "无效的 JSON-RPC 请求"}}
            else:
                response = server.handle(request)
        except json.JSONDecodeError:
            response = {"jsonrpc": "2.0", "id": None,
                        "error": {"code": -32700, "message": "JSON 解析失败"}}
        if response is not None:
            sys.stdout.write(json.dumps(response, ensure_ascii=False, separators=(",", ":")) + "\n")
            sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
