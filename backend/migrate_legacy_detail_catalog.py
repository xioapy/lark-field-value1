"""执行指定四个品类的历史详情目录迁移。"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from database import SessionLocal, init_db
from features.detail_catalog.legacy_detail_catalog_migration_service import migrate_requested_legacy_catalogs


def main() -> None:
    parser = argparse.ArgumentParser(description="迁移历史详情目录")
    parser.add_argument("--pdh-result", required=True, type=Path, help="PDH 已完成任务的 result.json")
    args = parser.parse_args()
    init_db()
    with SessionLocal() as db:
        report = migrate_requested_legacy_catalogs(db, pdh_result_path=args.pdh_result)
    print(json.dumps(report, ensure_ascii=False))


if __name__ == "__main__":
    main()
