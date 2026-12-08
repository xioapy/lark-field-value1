"""参数图任务的飞书数据表名称。"""
from datetime import datetime
import json
from urllib.parse import parse_qs, urlparse

from schemas.task import ProductDetailBatchState, Task, TaskConfigSnapshot


def table_name(client, base_token: str, table_id: str) -> str:
    for table in client.list_tables(base_token):
        if (table.get("table_id") or table.get("id")) == table_id:
            name = str(table.get("name") or table.get("table_name") or "").strip()
            if name:
                return name
    raise ValueError("无法获取所选飞书数据表名称，请检查数据表是否仍存在")


def task_name(name: str, created_at: datetime) -> str:
    return f"{name} {created_at:%Y-%m-%d %H:%M}"


def rename_history(db, client, *, apply: bool = False) -> dict:
    """按真实 Base 与数据表 ID 匹配；不能查证的记录保留原名。"""
    rows = (db.query(Task, TaskConfigSnapshot, ProductDetailBatchState)
            .join(TaskConfigSnapshot, TaskConfigSnapshot.task_id == Task.id)
            .outerjoin(ProductDetailBatchState, ProductDetailBatchState.task_id == Task.id)
            .filter(TaskConfigSnapshot.task_type.in_(("product_detail_batch", "product_detail_generation"))).all())
    cache = {}
    changes, unresolved = [], []
    for task, config, batch in rows:
        try:
            settings = json.loads(config.config_json or "{}")
            state = json.loads(batch.payload_json) if batch else {}
            request = state.get("request") or settings
            url = request.get("lark_url") or task.lark_url or ""
            parsed = urlparse(url)
            if not (parsed.hostname and (parsed.hostname.endswith(".feishu.cn") or parsed.hostname.endswith(".larksuite.com") or parsed.hostname.endswith(".doubao.com"))):
                raise ValueError("非飞书数据源")
            base = state.get("base_token")
            table_id = state.get("table_id") or settings.get("table_id")
            path = parsed.path.strip("/").split("/")
            if not base and len(path) >= 2 and path[0] == "base":
                base = path[1]
            table_id = table_id or (parse_qs(parsed.query).get("table") or [None])[0]
            if not base or not table_id:
                resolved = client.resolve_url(url)
                base = base or resolved.get("base_token") or resolved.get("app_token")
                table_id = table_id or resolved.get("table_id")
            if not base or not table_id:
                raise ValueError("缺少数据表标识")
            if base not in cache:
                try:
                    cache[base] = {str(t.get("table_id") or t.get("id")): str(t.get("name") or t.get("table_name") or "").strip()
                                   for t in client.list_tables(base)}
                except Exception as error:
                    cache[base] = error
            if isinstance(cache[base], Exception):
                raise ValueError("无法读取多维表中的数据表") from cache[base]
            name = cache[base].get(table_id)
            if not name:
                raise ValueError("数据表不存在或不可见")
            new_name = task_name(name, task.created_at)
            if task.name != new_name:
                changes.append({"id": task.id, "old": task.name, "new": new_name})
                if apply:
                    db.query(Task).filter(Task.id == task.id).update(
                        {Task.name: new_name, Task.updated_at: task.updated_at}, synchronize_session="fetch")
        except Exception as error:
            unresolved.append({"id": task.id, "name": task.name, "reason": str(error)})
    if apply:
        db.commit()
    return {"changed": changes, "unresolved": unresolved}
