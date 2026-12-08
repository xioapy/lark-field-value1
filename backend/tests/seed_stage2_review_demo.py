"""Create a deterministic Stage 2 review demo in an explicit isolated data copy.

Run from backend with both --db and --tasks-dir pointing at an isolated copy.
The script never calls Feishu or a live model and never submits a mapping review.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from config import settings
from features.field_review.ai_mapping_recommendation_service import generate_task_recommendations
from features.field_review.mapping_review_v5_service import prepare_mapping_review
from models.task import Parameter
from schemas.task import Task


TASK_ID = "stage2-ai-mapping-demo-v2"
PRIMARY = "技术参数"
SECONDARY = "演练物理属性"
SOURCES = (
    ("产品尺寸", "10 × 20 × 30 mm", "外形尺寸"),
    ("产品重量", "1.2 kg", "整机重量"),
    ("包装尺寸", "40 × 50 × 60 cm", "包装规格"),
)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, required=True, help="isolated tasks.db copy")
    parser.add_argument("--tasks-dir", type=Path, required=True, help="isolated tasks directory")
    parser.add_argument("--list", action="store_true", help="show existing pending V5 task candidates")
    parser.add_argument("--create", action="store_true", help="create the deterministic demo task")
    args = parser.parse_args()
    if not args.db.is_file() or not args.tasks_dir.is_dir():
        parser.error("--db and --tasks-dir must already exist in the isolated copy")
    if args.list == args.create:
        parser.error("choose exactly one of --list and --create")

    settings.TASKS_DIR = args.tasks_dir.resolve()
    engine = create_engine(f"sqlite:///{args.db.resolve()}", connect_args={"check_same_thread": False})
    session_factory = sessionmaker(bind=engine, autoflush=False)
    try:
        with session_factory() as db:
            if args.list:
                tasks = {task.id: task for task in db.query(Task).all()}
                for path in sorted(args.tasks_dir.rglob("*_mapping_review_v5.json")):
                    try:
                        review = json.loads(path.read_text(encoding="utf-8"))
                    except (OSError, ValueError):
                        continue
                    task = tasks.get(review.get("task_id"))
                    if review.get("status") == "pending" and task and task.status == "awaiting_review":
                        print(json.dumps({
                            "task_id": task.id, "name": task.name,
                            "paths": len(review.get("new_paths") or []),
                            "assigned": len((review.get("draft") or {}).get("assignments") or {}),
                            "base_version": review.get("base_version"),
                        }, ensure_ascii=False))
                return

            if db.get(Task, TASK_ID):
                parser.error(f"task {TASK_ID} already exists; this script never overwrites a demo")
            task = Task(id=TASK_ID, name="第2阶段 AI 映射建议演练", status="awaiting_review")
            db.add(task)
            db.commit()
            review, _ = prepare_mapping_review(
                db, task_id=TASK_ID, phase="extract_premerge", contexts=[{
                    "sku": "DEMO-SKU-001", "major_category": "光模块", "minor_category": "百兆",
                    "table_name": "隔离数据演练", "source_type": "demo_fixture",
                    "parameters": [
                        Parameter(一级=PRIMARY, 二级=SECONDARY, 参数名称=name, 参数值=value)
                        for name, value, _ in SOURCES
                    ],
                }],
            )
            if review["status"] != "pending":
                raise RuntimeError("演练任务未产生待审核原路径")
            items = [{
                "assignment_key": f"{PRIMARY}.{SECONDARY}.{name}",
                "scope": "category", "action": "map",
                "target_path": f"{PRIMARY}.{SECONDARY}.{target}", "group_id": "",
                "reason": "演练样例：核对原路径和参数值后再决定是否采用。",
                "evidence_refs": [f"path:{PRIMARY}.{SECONDARY}.{name}"],
                "confidence": 0.78,
            } for name, _, target in SOURCES[:2]]
            with patch("features.field_review.codex_app_server_client.generate_recommendations",
                       return_value={"items": items}):
                sheet = generate_task_recommendations(db, TASK_ID)
            print(json.dumps({
                "task_id": TASK_ID, "task_name": task.name,
                "review_path_count": len(review["new_paths"]),
                "recommendation_id": sheet["recommendation_id"],
                "recommendation_count": len(sheet["items"]),
                "review_paths": [item["source_path"] for item in review["new_paths"]],
                "recommendations": [{"source_path": item["source_path"],
                                     "target_path": item["target_path"]} for item in sheet["items"]],
                "manual_exception": f"{PRIMARY}.{SECONDARY}.包装尺寸",
            }, ensure_ascii=False))
    finally:
        engine.dispose()


if __name__ == "__main__":
    main()
