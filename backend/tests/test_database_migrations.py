import sqlite3

from sqlalchemy import create_engine, inspect, text

import database
from schemas import task as _task_schema  # noqa: F401


def test_init_db_adds_category_rule_provenance_columns(tmp_path, monkeypatch):
    engine = create_engine(f"sqlite:///{(tmp_path / 'legacy.db').as_posix()}")
    with engine.begin() as connection:
        connection.execute(text("""
            CREATE TABLE category_mapping_rules (
                id VARCHAR(36) PRIMARY KEY,
                major_category VARCHAR(255) NOT NULL,
                minor_category VARCHAR(255) NOT NULL,
                source_path VARCHAR(800) NOT NULL,
                source_key VARCHAR(800) NOT NULL,
                mode VARCHAR(20) NOT NULL DEFAULT 'inherit',
                target_path VARCHAR(800),
                target_key VARCHAR(800),
                action VARCHAR(20) NOT NULL DEFAULT 'map',
                priority INTEGER,
                status VARCHAR(20) NOT NULL DEFAULT 'active',
                source_task_id VARCHAR(36),
                created_at DATETIME,
                updated_at DATETIME
            )
        """))
    monkeypatch.setattr(database, "engine", engine)

    database.init_db()

    columns = {column["name"] for column in inspect(engine).get_columns("category_mapping_rules")}
    assert {"first_sku", "hit_count", "source_file", "first_parameter_value"} <= columns
    database_path = tmp_path / "legacy.db"
    with sqlite3.connect(database_path) as reader, sqlite3.connect(database_path, timeout=1) as writer:
        assert reader.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        reader.execute("BEGIN")
        reader.execute("SELECT * FROM category_mapping_rules").fetchall()
        # 审核页面长时间读取时，后台进度仍应能提交。
        writer.execute("INSERT INTO category_mapping_rules (id, major_category, minor_category, source_path, source_key) VALUES (?, ?, ?, ?, ?)",
                       ("wal-check", "major", "minor", "source", "source"))
        writer.commit()
    engine.dispose()
