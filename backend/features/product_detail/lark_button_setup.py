"""在一个飞书 Base 的商品数据表中配置参数图重跑入口。"""

import json
import re
from subprocess import TimeoutExpired
from threading import Lock
from urllib.parse import urlsplit
from uuid import uuid4

from components.lark_client import LarkApiError, LarkClient
from config import settings

from .batch_service import (
    LATEST_GENERATION_TIME_FIELD,
    REGENERATE_BUTTON_FIELD,
    REQUEST_STATUS_FIELD,
    position_generation_fields,
)

SKU_FIELD = "商品编号"
_QUEUE_REQUEST_FIELDS = {
    "task_type", "status", "source_app_token", "source_table_id", "source_record_id", "source_record_url", "sku",
}
_setup_lock = Lock()
_FEISHU_DOMAINS = ("feishu.cn", "larksuite.com", "larkoffice.com", "doubao.com")


def _base_origin(url):
    parsed = urlsplit(url)
    host = parsed.hostname or ""
    if (parsed.scheme != "https" or parsed.username or parsed.password or parsed.port not in {None, 443}
            or not any(host == domain or host.endswith("." + domain) for domain in _FEISHU_DOMAINS)):
        raise ValueError("请输入有效的飞书多维表链接")
    return f"https://{host}"


def _matching_steps(workflow):
    steps = workflow.get("steps") or []
    if steps and steps[0].get("type") == "ButtonTrigger" and steps[0].get("data", {}).get("button_type") == "buttonField":
        trigger = steps[0]
        by_id = {step["id"]: step for step in steps[1:]}
        following = by_id.get(trigger.get("next"), {})
        if len(steps) == 2 and following.get("type") == "HTTPClientAction" and not following.get("next"):
            return trigger, following
        if len(steps) == 6 and following.get("id") == "image_sending":
            relay = by_id.get(following.get("next"), {})
            required = {"image_sending": "SetRecordAction", "image_response": "IfElseBranch",
                        "image_timestamp": "SetRecordAction", "image_failed": "SetRecordAction"}
            if (relay.get("type") == "HTTPClientAction" and relay.get("next") == "image_response"
                    and all(by_id.get(step, {}).get("type") == kind for step, kind in required.items())):
                return trigger, relay
    raise ValueError("按钮已有其他工作流，请检查绑定")


def _literal(parts):
    if not parts or any(part.get("value_type") != "text" for part in parts):
        raise ValueError("中转工作流需要固定的 Webhook 地址和请求头")
    return "".join(part["value"] for part in parts)


def _endpoint(action):
    if action.get("method") != "POST" or action.get("body_type") != "raw" or action.get("queries"):
        raise ValueError("中转工作流须使用 POST JSON 请求")
    url = _literal(action.get("url"))
    headers = {item["key"].lower(): _literal(item.get("value")) for item in action.get("headers", [])}
    if (urlsplit(url).scheme != "https" or not urlsplit(url).hostname
            or not headers.get("authorization") or headers.get("content-type", "").split(";")[0] != "application/json"):
        raise ValueError("中转工作流缺少 HTTPS Webhook 或请求凭证")
    return url, headers


def _workflow_matches(workflow, origin, base, table_id, table_name, sku_field_id, endpoint):
    try:
        trigger, request = _matching_steps(workflow)
        if trigger["data"]["table_name"] != table_name or _endpoint(request["data"]) != endpoint:
            return False
        prefix = f'$.{trigger["id"]}.'
        refs = {prefix + "recordId": "recTest", prefix + sku_field_id: "skuTest"}
        chunks = []
        for part in request["data"]["raw_body"]:
            value = part["value"]
            if part["value_type"] == "text":
                chunks.append(value)
            elif value.startswith(prefix + "recordLink."):
                chunks.append(f"{origin}/base/{base}?table={table_id}&record=recTest")
            else:
                chunks.append(refs[value])
        body = json.loads("".join(chunks))
        return all(body.get(key) == value for key, value in {
            "task_type": "image_process", "status": "待执行", "source_app_token": base,
            "source_table_id": table_id, "source_record_id": "recTest", "sku": "skuTest",
        }.items())
    except (KeyError, TypeError, ValueError):
        return False


def _queue_endpoint(client):
    base, table_id = settings.LARK_IMAGE_QUEUE_BASE, settings.LARK_IMAGE_QUEUE_TABLE
    if not (base and table_id and settings.LARK_IMAGE_QUEUE_REPORT_SOURCE_STATUS):
        raise ValueError("当前服务尚未配置飞书图片中转队列和请求状态回填")
    table_name = (client.get_table(base, table_id).get("table") or {}).get("name")
    if not table_name:
        raise ValueError("未找到当前服务配置的飞书图片中转队列表")

    endpoints = set()
    for item in client.list_workflows(base):
        workflow = client.get_workflow(base, item["workflow_id"])
        steps = workflow.get("steps") or []
        if workflow.get("status") != "enabled" or not steps or steps[0].get("type") != "WebhookTrigger":
            continue
        trigger = steps[0]
        insert = next((step for step in steps[1:] if step["id"] == trigger.get("next")), {})
        insert_data = insert.get("data") or {}
        if insert.get("type") != "AddRecordAction" or insert_data.get("table_name") != table_name:
            continue
        fields = {item["field_name"]: item.get("value") for item in insert_data.get("field_values") or []}
        if any(fields.get(name) != [{"value_type": "ref", "value": f'$.{trigger["id"]}.body.{name}'}]
               for name in _QUEUE_REQUEST_FIELDS):
            continue
        data = trigger.get("data") or {}
        url, token = data.get("webhook_url"), data.get("bearer_token")
        if not (data.get("enable_bearer_check") and url and token):
            continue
        parsed = urlsplit(url)
        if parsed.scheme == "https" and parsed.hostname and not (parsed.username or parsed.password):
            endpoints.add((url, token))
    if len(endpoints) != 1:
        raise ValueError("飞书图片中转队列表需要且只能有一个已启用、带凭证校验的接收工作流")
    url, token = endpoints.pop()
    return url, {"authorization": f"Bearer {token}", "content-type": "application/json"}


def _workflow_body(origin, base, table_id, table_name, sku_field_id, title, endpoint, workflow=None):
    def text(value):
        return {"value_type": "text", "value": value}

    def ref(field):
        return {"value_type": "ref", "value": f"$.{trigger_id}.{field}"}

    def write_field(step_id, step_title, field, value, next_id=None):
        return {
            "id": step_id, "type": "SetRecordAction", "title": step_title, "next": next_id,
            "data": {"table_name": table_name, "ref_info": {"step_id": trigger_id}, "max_set_record_num": 1,
                     "field_values": [{"field_name": field, "value": [value]}]},
        }

    def check_response(field, operator, value):
        return {"left_value": {"value_type": "ref", "value": f"$.{relay_id}.{field}"},
                "operator": operator, "right_value": [{"value_type": "number", "value": value}]}

    url, headers = endpoint
    link = f"{origin}/base/{base}?table={table_id}&record="
    if workflow:
        existing_trigger, existing_relay = _matching_steps(workflow)
        trigger_id, relay_id = existing_trigger["id"], existing_relay["id"]
    else:
        trigger_id, relay_id = "image_button", "image_relay"
    return {
        "title": title,
        **({} if workflow else {"client_token": uuid4().hex}),
        "steps": [
            {"id": trigger_id, "type": "ButtonTrigger", "title": "点击生成", "next": "image_sending",
             "data": {"button_type": "buttonField", "table_name": table_name}},
            write_field("image_sending", "标记发送请求中", REQUEST_STATUS_FIELD, text("发送请求中"), relay_id),
            {"id": relay_id, "type": "HTTPClientAction", "title": "提交参数图重跑请求", "next": "image_response",
             "data": {"method": "POST", "url": [text(url)],
                      "headers": [{"key": key, "value": [text(value)]} for key, value in headers.items()],
                      "body_type": "raw", "response_type": "json", "response_value": '{"code":0,"msg":"success"}',
                      "raw_body": [
                          text(json.dumps({"task_type": "image_process", "status": "待执行",
                                           "source_app_token": base, "source_table_id": table_id},
                                          ensure_ascii=False)[:-1] + ',"source_record_id":"'),
                          ref("recordId"), text(f'","source_record_url":"{link}'),
                          ref("recordId"), text('","sku":"'), ref(sku_field_id), text('"}'),
                      ]}},
            {"id": "image_response", "type": "IfElseBranch", "title": "检查请求是否成功", "next": None,
             "children": {"links": [{"kind": "if_true", "to": "image_timestamp"},
                                    {"kind": "if_false", "to": "image_failed"}]},
             "data": {"condition": {"conjunction": "or", "conditions": [{"conjunction": "and", "conditions": [
                 check_response("status_code", "isGreaterEqual", 200),
                 check_response("status_code", "isLess", 300),
                 check_response("body.code", "is", 0),
             ]}]}}},
            write_field("image_timestamp", "记录最新生成时间", LATEST_GENERATION_TIME_FIELD,
                        {"value_type": "date", "value": "now"}),
            write_field("image_failed", "标记请求发送失败", REQUEST_STATUS_FIELD, text("请求发送失败")),
        ],
    }


def _position_table_views(client, base, table_id, fields):
    changed = False
    for view in client.list_views(base, table_id):
        kind = str(view.get("type") or view.get("view_type")).lower()
        if kind not in {"grid", "1", "kanban", "gallery", "calendar", "gantt"}:
            continue
        view_id = view.get("id") or view["view_id"]
        current = client.view_visible_fields(base, table_id, view_id)
        reordered = position_generation_fields(current, fields)
        if current != reordered:
            client.set_view_visible_fields(base, table_id, view_id, reordered)
            changed = True
    return changed


def _configure_table(client, origin, base, table_id, table_name, fields, workflows, endpoint):
    button = fields.get(REGENERATE_BUTTON_FIELD)
    status = fields.get(REQUEST_STATUS_FIELD)
    timestamp = fields.get(LATEST_GENERATION_TIME_FIELD)
    sku_id = fields[SKU_FIELD]["id"]
    if not re.fullmatch(r"fld[A-Za-z0-9]+", sku_id):
        raise ValueError("商品编号字段缺少有效的字段 ID")
    if button and str(button.get("type")) not in {"3001", "button"}:
        raise ValueError("已存在同名「重新生成参数图」字段，请检查字段类型")
    if status and (status.get("type") != "text" or status.get("ui_type") not in {None, "", "Text"}):
        raise ValueError("已存在同名「请求状态」字段，请检查字段类型")
    if timestamp and timestamp.get("type") != "datetime":
        raise ValueError("已存在同名「最新生成时间」字段，请检查字段类型")

    def binding(field):
        return client.get_button_binding(base, table_id, field["id"]).get("target") or {}

    target = binding(button) if button else {}
    title = f"重新生成参数图 · {table_id}"
    candidates = [flow["workflow_id"] for flow in workflows if flow.get("title") == title]
    if len(candidates) > 1 and not target:
        raise ValueError("存在多个同名工作流，请核对飞书配置")
    if target.get("type") not in {None, "workflow"}:
        raise ValueError("生成按钮已绑定其他类型的流程")
    workflow_id = target.get("id") or next(iter(candidates), None)
    workflow = client.get_workflow(base, workflow_id) if workflow_id else None
    if workflow and not _workflow_matches(workflow, origin, base, table_id, table_name, sku_id, endpoint):
        raise ValueError("已有工作流的触发数据表或中转请求与当前配置冲突")

    missing = []
    if not button:
        missing.append({"name": REGENERATE_BUTTON_FIELD, "type": "button", "button_config": {"title": "生成"}})
    if not status:
        missing.append({"name": REQUEST_STATUS_FIELD, "type": "text"})
    if not timestamp:
        missing.append({"name": LATEST_GENERATION_TIME_FIELD, "type": "datetime",
                        "style": {"format": "yyyy-MM-dd HH:mm"}})
    if missing:
        client.create_fields(base, table_id, missing)
        current = {field["name"]: field for field in client.list_fields(base, table_id)}
        if not all(field["name"] in current for field in missing):
            raise ValueError("飞书字段尚未同步，请稍后重试")
        fields = current
        button = current[REGENERATE_BUTTON_FIELD]
    needs_upgrade = bool(workflow and len(workflow["steps"]) == 2)
    changed = bool(missing) or not target or not workflow or workflow.get("status") != "enabled" or needs_upgrade
    if not workflow:
        workflow_id = client.create_workflow(base, _workflow_body(origin, base, table_id, table_name, sku_id, title, endpoint))
    elif needs_upgrade:
        client.update_workflow(base, workflow_id, _workflow_body(
            origin, base, table_id, table_name, sku_id, workflow["title"], endpoint, workflow=workflow))
    if not target:
        client.bind_button(base, table_id, button["id"], workflow_id)
        if binding(button) != {"id": workflow_id, "type": "workflow"}:
            raise ValueError("暂未读到生成按钮的工作流绑定，请稍后重试")
    if not workflow or workflow.get("status") != "enabled":
        client.enable_workflow(base, workflow_id)
        if client.get_workflow(base, workflow_id).get("status") != "enabled":
            raise ValueError("工作流状态尚未同步，请稍后重试")
    changed = _position_table_views(client, base, table_id, fields) or changed
    return {"status": "configured" if changed else "existing", "workflow_id": workflow_id}


def configure_base(url):
    origin = _base_origin(url)
    client = LarkClient()
    resolved = client.resolve_url(url)
    base = resolved.get("base_token")
    if not base or not re.fullmatch(r"[A-Za-z0-9]+", base):
        raise ValueError("链接需要指向飞书多维表格")
    with _setup_lock:
        endpoint = _queue_endpoint(client)
        tables = client.list_tables(base)
        workflows = client.list_workflows(base)
        results = []
        for table in tables:
            table_id = table.get("id") or table["table_id"]
            table_name = table.get("name") or table.get("table_name") or table_id
            row = {"table_id": table_id, "table_name": table_name, "url": f"{origin}/base/{base}?table={table_id}"}
            try:
                fields = {field["name"]: field for field in client.list_fields(base, table_id)}
                if SKU_FIELD not in fields:
                    outcome = {"status": "skipped", "message": "缺少「商品编号」字段"}
                else:
                    outcome = _configure_table(client, origin, base, table_id, table_name, fields, workflows, endpoint)
            except ValueError as error:
                outcome = {"status": "failed", "message": str(error)}
            except (LarkApiError, TimeoutExpired) as error:
                # Workflow errors may contain the relayed request body or its credentials.
                code = getattr(error, "code", None)
                outcome = {"status": "failed",
                           "message": f"飞书操作失败，请核对表格权限后重试{f'（{code}）' if isinstance(code, int) else ''}"}
            results.append({**row, **outcome})
    return {"base_token": base, "tables": results}
