"""规范化飞书 Base 中“主图详情图片路径”字段的 Windows 共享盘地址。"""

from __future__ import annotations

import argparse
import json
from collections import Counter
from datetime import datetime
from pathlib import Path
from typing import Any

from components.lark_client import LarkClient
from features.parameter_extraction.image_location_parser import ImageLocationParser


PATH_FIELD = "主图详情图片路径"
BASE_URL = "https://ycn7ux3gnsdc.feishu.cn/base/O4rlbHQaDaNR8SsFoWwcUAvJnvc?table=tbl71rtT2zuScVUn&view=vewDrt0uEI"
EXPORTS_DIR = Path(__file__).resolve().parent.parent / "data" / "exports"
PERSISTENT_NORMALIZATIONS = {
    "repair_wrapped_unc_host",
    "decode_markdown_file_uri",
    "decode_file_uri",
}


def _field_name(field: dict[str, Any]) -> str:
    return str(field.get("field_name") or field.get("name") or "").strip()


def _write_audit(report: dict[str, Any]) -> Path:
    EXPORTS_DIR.mkdir(parents=True, exist_ok=True)
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    audit_path = EXPORTS_DIR / f"image_path_normalization_{timestamp}.json"
    audit_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    return audit_path


def normalize_base_paths(base_url: str, *, apply: bool) -> tuple[dict[str, Any], Path]:
    """读取全 Base，并仅写回无歧义且发生转换的 Windows 路径。"""
    client = LarkClient()
    resolved = client.resolve_url(base_url)
    base_token = str(resolved.get("base_token") or resolved.get("app_token") or "")
    if not base_token:
        raise RuntimeError("无法从 Base URL 解析 base_token")

    parser = ImageLocationParser()
    report: dict[str, Any] = {
        "base_url": base_url,
        "base_token": base_token,
        "apply": apply,
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "tables": [],
        "summary": Counter(),
    }
    for table in client.list_tables(base_token):
        table_id = str(table.get("table_id") or table.get("id") or "")
        table_name = str(table.get("table_name") or table.get("name") or table_id)
        fields = client.list_fields(base_token, table_id)
        if PATH_FIELD not in {_field_name(field) for field in fields}:
            report["tables"].append({
                "table_id": table_id,
                "table_name": table_name,
                "status": "skipped",
                "reason": "PATH_FIELD_MISSING",
            })
            report["summary"]["tables_without_path_field"] += 1
            continue

        records = client.list_records(
            base_token,
            table_id,
            field_names=[PATH_FIELD],
            page_size=200,
        )
        updates: dict[str, dict[str, Any]] = {}
        table_report: dict[str, Any] = {
            "table_id": table_id,
            "table_name": table_name,
            "status": "processed",
            "records_total": len(records),
            "updated": [],
            "unchanged": 0,
            "errors": [],
        }
        for record in records:
            record_id = str(record.get("record_id") or record.get("id") or "")
            raw_value = (record.get("fields") or {}).get(PATH_FIELD)
            result = parser.parse(raw_value)
            if result.is_windows_path:
                # 飞书会把普通 UNC 文本展示为标准 Markdown 链接；这类链接的
                # 显示文本已可被解析，不应反复写回。仅持久化修复真正损坏的
                # 混合格式或 file URI。
                if set(result.transformations) & PERSISTENT_NORMALIZATIONS:
                    updates[record_id] = {PATH_FIELD: result.location}
                    table_report["updated"].append({
                        "record_id": record_id,
                        "old_value": result.raw_value,
                        "new_value": result.location,
                        "transformations": list(result.transformations),
                    })
                else:
                    table_report["unchanged"] += 1
            elif result.error_code != "EMPTY_PATH":
                table_report["errors"].append({
                    "record_id": record_id,
                    "raw_value": result.raw_value,
                    "error_code": result.error_code,
                    "transformations": list(result.transformations),
                })

        if apply:
            for batch_start in range(0, len(updates), 200):
                batch = dict(list(updates.items())[batch_start:batch_start + 200])
                client.batch_update_records(base_token, table_id, batch)
            # 写后回读：仅核验本轮更新过的单元格。
            if updates:
                refreshed = {
                    str(item.get("record_id") or item.get("id")): (item.get("fields") or {}).get(PATH_FIELD)
                    for item in client.list_records(
                        base_token,
                        table_id,
                        field_names=[PATH_FIELD],
                        page_size=200,
                    )
                }
                for item in table_report["updated"]:
                    actual = refreshed.get(item["record_id"])
                    item["readback_value"] = actual
                    item["readback_verified"] = actual == item["new_value"]

        report["tables"].append(table_report)
        report["summary"]["tables_processed"] += 1
        report["summary"]["records_total"] += len(records)
        report["summary"]["updated"] += len(table_report["updated"])
        report["summary"]["unchanged"] += table_report["unchanged"]
        report["summary"]["errors"] += len(table_report["errors"])

    report["summary"] = dict(report["summary"])
    audit_path = _write_audit(report)
    return report, audit_path


def main() -> None:
    argument_parser = argparse.ArgumentParser(description=__doc__)
    argument_parser.add_argument("--base-url", default=BASE_URL)
    argument_parser.add_argument("--apply", action="store_true", help="实际写回可无歧义规范化的路径")
    args = argument_parser.parse_args()
    report, audit_path = normalize_base_paths(args.base_url, apply=args.apply)
    print(json.dumps({"summary": report["summary"], "audit_path": str(audit_path)}, ensure_ascii=False))


if __name__ == "__main__":
    main()
