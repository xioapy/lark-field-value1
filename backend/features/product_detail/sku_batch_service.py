"""跨多维表查找粘贴的 SKU，按来源数据表建立独立审核批次。"""
from __future__ import annotations

import re
from concurrent.futures import ThreadPoolExecutor

from components.lark_client import LarkClient
from features.shared.parameter_matcher import cell_text, normalize_sku
from . import batch_service as batch


def parse_skus(text):
    skus = list(dict.fromkeys(normalize_sku(part) for part in re.split(r"[\s,，、;；]+", text.strip()) if part))
    if not skus:
        raise ValueError("请至少输入一个有效 SKU")
    return skus


def _scan_table(client, base, table, wanted, request, resolved):
    table_id = table.get("id") or table.get("table_id")
    name = table.get("name") or table.get("table_name") or table_id
    sku_field = request.get("sku_field", "商品编号")
    schemas = client.list_fields(base, table_id)
    if sku_field not in {batch._name(field) for field in schemas}:
        return None, {"table_id": table_id, "table_name": name, "reason": f"缺少SKU字段：{sku_field}"}
    # 先只取编号；大表未命中时无需下载所有参数和附件。
    identities = client.list_records(base, table_id, field_names=[sku_field])
    selected_ids = {record["record_id"] for record in identities if normalize_sku(
        cell_text((record.get("fields") or {}).get(sku_field))) in wanted}
    if not selected_ids:
        return None, None
    records = client.list_records(base, table_id)
    current_ids = {record["record_id"] for record in records if normalize_sku(
        cell_text((record.get("fields") or {}).get(sku_field))) in wanted}
    if selected_ids != current_ids:
        raise ValueError(f"{name}的SKU在扫描期间发生变化，请重新校验")
    selected = [record for record in records if record["record_id"] in selected_ids]
    parameters, _, _ = batch._parameter_columns(schemas, request)
    views = [{"id": view.get("id") or view.get("view_id"), "name": view.get("name") or view.get("view_name")}
             for view in client.list_views(base, table_id) if view.get("view_type", view.get("type")) == "grid"]
    view_id = (request.get("table_views") or {}).get(table_id) or (
        resolved.get("view_id") if table_id == resolved.get("table_id") else None)
    if view_id and view_id not in {view["id"] for view in views}:
        raise ValueError(f"{name}的排序/填色参考视图已失效，请重新选择")
    if not view_id and len(views) == 1:
        view_id = views[0]["id"]
    return {"base_token": base, "table_id": table_id, "table_name": name,
            "view_id": None, "color_view_id": view_id, "available_views": views,
            "schemas": schemas, "records": selected, "record_count": len(selected),
            "reference_values": batch.detail._source_reference_parameters(
                client, base, table_id, None, records, parameters)}, None


def inspect(request, client=None):
    """只读匹配；任何数据表读取失败都中止，避免把未扫描误报为未找到。"""
    client = client or LarkClient()
    skus = parse_skus(request.get("sku_text", ""))
    resolved = client.resolve_url(request["lark_url"])
    base = resolved.get("base_token") or resolved.get("app_token")
    if not base:
        raise ValueError("无法解析多维表链接")
    tables = client.list_tables(base)
    if request.get("lookup_scope", "base") == "table":
        table_id = request.get("table_id") or resolved.get("table_id")
        tables = [table for table in tables if (table.get("id") or table.get("table_id")) == table_id]
        if not tables:
            raise ValueError("请选择有效数据表")
    matches = {sku: [] for sku in skus}
    sources = []
    skipped = []
    sku_field = request.get("sku_field", "商品编号")
    with ThreadPoolExecutor(max_workers=4) as pool:
        scans = list(pool.map(lambda table: _scan_table(client, base, table, matches, request, resolved), tables))
    for source, skip in scans:
        if skip:
            skipped.append(skip)
        if source is None:
            continue
        sources.append(source)
        for record in source["records"]:
            sku = normalize_sku(cell_text((record.get("fields") or {}).get(sku_field)))
            matches[sku].append({"table_id": source["table_id"], "table_name": source["table_name"], "record_id": record["record_id"]})
    items = [{"sku": sku, "status": "matched" if len(matches[sku]) == 1 else "missing" if not matches[sku] else "ambiguous",
              "matches": matches[sku]} for sku in skus]
    # 校验到创建之间新增重复记录、换表或参数变化，均要求重新校验。
    signature = batch._digest({"request": {key: request.get(key) for key in
        ("lark_url", "lookup_scope", "table_id", "sku_field", "name_field", "model_field", "image_source_mode", "data_source", "table_views")},
        "skus": skus, "items": items, "sources": [{"table_id": source["table_id"], "color_view_id": source["color_view_id"], "reference_values": source["reference_values"], "records": [
            [record["record_id"], batch.input_signature(record.get("fields") or {}, source["schemas"])]
            for record in source["records"]]} for source in sources]})
    preview = {"skus": skus, "items": items, "signature": signature,
               "can_create": all(item["status"] == "matched" for item in items) and all(
                   source["color_view_id"] or len(source["available_views"]) <= 1 for source in sources),
               "tables": [{"table_id": source["table_id"], "table_name": source["table_name"],
                           "record_count": source["record_count"], "views": source["available_views"],
                           "color_view_id": source["color_view_id"]} for source in sources],
               "skipped_tables": skipped, "scanned_table_count": len(tables)}
    return preview, sources


def create_tasks(db, request):
    preview, sources = inspect(request)
    if not preview["can_create"]:
        raise ValueError("存在未找到、重复命中的 SKU 或未选择的参考视图，请修改后重新校验")
    if not request.get("signature") or request["signature"] != preview["signature"]:
        raise ValueError("校验后输入或飞书数据已变化，请重新校验SKU")
    return create_matched_tasks(db, request, sources)


def create_matched_tasks(db, request, sources):
    prepared = []
    # 在创建任何任务前验证所有表的字段契约。
    for source in sources:
        child = {**request, "table_id": source["table_id"], "view_id": "", "record_scope": "table",
                 "all_records": False, "record_ids": [record["record_id"] for record in source["records"]]}
        parameters, _, invalid = batch._parameter_columns(source["schemas"], child)
        if invalid:
            raise ValueError(f"{source['table_name']}存在非法参数列：{invalid[0]}")
        prepared.append((child, source))
    tasks = []
    for child, source in prepared:
        task = batch.create_task(db, child, source=source, commit=False)
        tasks.append({"id": task.id, "name": task.name, "table_name": source["table_name"],
                      "record_count": source["record_count"]})
    db.commit()
    return tasks
