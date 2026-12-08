"""Create small Stage 3 rule/evidence samples in an explicitly isolated database.

Only prepares samples; suggestions must be generated through the real scan API.
"""

from __future__ import annotations

import argparse
from datetime import datetime
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from config import settings
from database import Base
from schemas.task import (
    CategoryMappingRule, DetailSkuCategoryDecision, DetailSkuParameter,
    SimilarityGroup, SimilarityGroupMember,
)


PREFIX = "stage3-demo"
PRIMARY = "演练技术参数"


def seed_rules(db):
    """Add examples once; caller owns the isolated DB transaction."""
    if db.get(SimilarityGroup, f"{PREFIX}-persistent-migration"):
        raise ValueError("阶段3样例已存在；请使用新的独立数据库，脚本不会覆盖规则")
    samples = {}
    evidence_index = 0

    def evidence(label, path, categories, value):
        nonlocal evidence_index
        ids = []
        for major, minor in categories:
            evidence_index += 1
            sku = f"STAGE3-DEMO-SKU-{evidence_index:02d}"
            evidence_id = f"{PREFIX}-evidence-{evidence_index:02d}"
            if major:
                db.add(DetailSkuCategoryDecision(sku=sku, major_category=major,
                                                 minor_category=minor, origin="manual"))
            db.add(DetailSkuParameter(id=evidence_id, sku=sku, position=0,
                                     source_path=path, parameter_value=value,
                                     source_task_id=f"{PREFIX}-source", source_completed_at=datetime.now()))
            ids.append(evidence_id)
        return ids

    def group(label, name, categories, value, *, persistent=False, secondary="基本规格"):
        group_id = f"{PREFIX}-{label}"
        target = f"{PRIMARY}.{secondary}.{name}"
        source = f"{PRIMARY}.{secondary}.{name}旧称"
        db.add(SimilarityGroup(id=group_id, target_path=target, target_key=target.casefold(),
                               action="map", is_persistent=persistent, status="active"))
        for suffix, path in (("canonical", target), ("source", source)):
            db.add(SimilarityGroupMember(id=f"{group_id}-{suffix}", group_id=group_id,
                                         source_path=path, source_key=path.casefold(),
                                         is_canonical=suffix == "canonical", status="active"))
        ids = evidence(label, source, categories, value)
        ids.extend(evidence(label, target, categories, value))
        samples[label] = {"group_id": group_id, "target_path": target, "source_path": source,
                          "evidence_ids": ids, "categories": categories}

    group("persistent-migration", "工作温度", [("光模块", "百兆"), ("光端机", "综合业务")], "-40～85 ℃")
    group("major-migration", "传输速率", [("光模块", "百兆"), ("光模块", "千兆")], "100 Mbps")
    group("minor-migration", "音频端口", [("光端机", "综合业务")], "2路")
    group("global-merge-a", "外形尺寸", [("光模块", "百兆")], "10×20×30 mm")
    group("global-merge-b", "整机尺寸", [("光模块", "百兆")], "10×20×30 mm")
    group("persistent-merge-a", "制造商", [("光模块", "百兆"), ("光端机", "综合业务")], "博扬", persistent=True)
    group("persistent-merge-b", "生产厂家", [("光模块", "百兆"), ("光端机", "综合业务")], "博扬", persistent=True)
    group("no-evidence", "备注说明", [], "")
    group("unknown-category", "装配方式", [("", "")], "机架式")

    for level, major, minor, names, value in [
        ("major", "光模块", "", ("光口数", "光接口数量"), "2个"),
        ("minor", "光端机", "综合业务", ("工作电压", "输入电压"), "12 V DC"),
    ]:
        for index, name in enumerate(names):
            rule_id = f"{PREFIX}-{level}-merge-{index}"
            path = f"{PRIMARY}.分类规格.{name}"
            db.add(CategoryMappingRule(id=rule_id, major_category=major, minor_category=minor,
                                       scope_level=level, mode="override", action="map", status="active",
                                       source_path=path, source_key=path.casefold(), target_path=path,
                                       target_key=path.casefold()))
            ids = evidence(rule_id, path, [(major, minor or "百兆")], value)
            samples[f"{level}-merge-{index}"] = {"rule_id": rule_id, "source_path": path,
                                                 "target_path": path, "major": major, "minor": minor,
                                                 "evidence_ids": ids}
    db.commit()
    return samples


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, required=True)
    parser.add_argument("--data-dir", type=Path, required=True)
    parser.add_argument("--fixture-scan", action="store_true", help="also create explicitly simulated UI proposals; never calls Codex")
    args = parser.parse_args()
    data_dir = args.data_dir.resolve()
    if data_dir == (settings.BASE_DIR / "data").resolve():
        parser.error("--data-dir 必须是独立演练目录")
    if not args.db.resolve().is_relative_to(data_dir):
        parser.error("--db 必须位于指定的独立演练目录")
    data_dir.mkdir(parents=True, exist_ok=True)
    (data_dir / "tasks").mkdir(exist_ok=True)
    engine = create_engine(f"sqlite:///{args.db.resolve()}")
    Base.metadata.create_all(engine)
    try:
        with sessionmaker(bind=engine)() as db:
            samples = seed_rules(db)
            scan_id = ""
            if args.fixture_scan:
                from features.field_review import global_ai_review_service as service
                settings.DATA_DIR = data_dir
                proposals = []
                for label, target_scope, major, minor, target in [
                    ("persistent-migration", "persistent", "", "", ""),
                    ("major-migration", "major", "光模块", "", ""),
                    ("minor-migration", "minor", "光端机", "综合业务", ""),
                    ("global-merge-a", "global", "", "", "global-merge-b"),
                    ("persistent-merge-a", "persistent", "", "", "persistent-merge-b"),
                    ("major-merge-0", "major", "光模块", "", "major-merge-1"),
                    ("minor-merge-0", "minor", "光端机", "综合业务", "minor-merge-1"),
                ]:
                    row = samples[label]
                    subject_id = "group:" + row["group_id"] if "group_id" in row else "rule:" + row["rule_id"]
                    target_row = samples.get(target, {})
                    target_id = ("group:" + target_row["group_id"] if "group_id" in target_row else
                                 "rule:" + target_row["rule_id"] if "rule_id" in target_row else "")
                    proposals.append({"source_id": subject_id, "action": "merge" if target else "migrate",
                                      "target_scope": target_scope, "major_category": major, "minor_category": minor,
                                      "target_id": target_id, "reason": "模拟建议（未调用 AI）：仅用于页面分支验证，正式语义须人工核对。",
                                      "evidence_refs": [subject_id, *([target_id] if target_id else [])], "confidence": 0.75})
                scan = service.create_scan(db, trigger="fixture_demo")
                scan_id = scan["id"]
                service.run_scan(scan_id, session_factory=sessionmaker(bind=engine), generator=lambda context, **kwargs: {
                    "items": [proposal for proposal in proposals if proposal["source_id"] in
                              {subject["source_id"] for subject in context["scan_subjects"]}]})
                if service.get_scan(scan_id)["status"] != "completed":
                    raise RuntimeError("模拟建议单生成失败")
            print(json.dumps({"fixture": True, "db": str(args.db.resolve()),
                              "data_dir": str(data_dir), "fixture_scan_id": scan_id,
                              "samples": samples}, ensure_ascii=False))
    finally:
        engine.dispose()


if __name__ == "__main__":
    main()
