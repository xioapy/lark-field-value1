"""迁移当前数据库中的参数图任务名称；默认只输出预览。"""
import argparse
import json
from pathlib import Path

from components.lark_client import LarkClient
from database import SessionLocal
from .task_naming import rename_history


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--report", required=True)
    args = parser.parse_args()
    with SessionLocal() as db:
        result = rename_history(db, LarkClient(), apply=args.apply)
    Path(args.report).write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"{'更新' if args.apply else '拟更新'} {len(result['changed'])} 条；无法查证 {len(result['unresolved'])} 条")


if __name__ == "__main__":
    main()
