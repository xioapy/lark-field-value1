"""
数据库配置和会话管理
"""
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.orm import sessionmaker, declarative_base
from config import settings


# 创建数据库引擎
engine = create_engine(
    settings.DATABASE_URL,
    connect_args={"check_same_thread": False, "timeout": 30}  # SQLite 特定
)

# 创建会话工厂
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)

# 创建基类
Base = declarative_base()


def get_db():
    """获取数据库会话的依赖项"""
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def init_db():
    """初始化数据库"""
    if engine.dialect.name == "sqlite" and engine.url.database not in (None, ":memory:"):
        # 后台任务和审核请求会并发读写同一个数据库。WAL 让读取不再
        # 阻塞写入，30 秒等待则覆盖短时间的写事务竞争。
        with engine.connect() as connection:
            journal_mode = connection.exec_driver_sql("PRAGMA journal_mode=WAL").scalar()
            if str(journal_mode).lower() != "wal":
                raise RuntimeError(f"SQLite WAL 模式未启用：{journal_mode}")
    Base.metadata.create_all(bind=engine)
    # create_all 不会为既有 SQLite 表补列；存量审核映射按人工来源处理。
    inspector = inspect(engine)
    if "field_mappings" in inspector.get_table_names():
        columns = {column["name"] for column in inspector.get_columns("field_mappings")}
        if "mapping_origin" not in columns:
            with engine.begin() as connection:
                connection.execute(text(
                    "ALTER TABLE field_mappings ADD COLUMN mapping_origin VARCHAR(20) NOT NULL DEFAULT 'manual'"
                ))
    if "similarity_groups" in inspector.get_table_names():
        columns = {column["name"] for column in inspector.get_columns("similarity_groups")}
        with engine.begin() as connection:
            if "action" not in columns:
                connection.execute(text(
                    "ALTER TABLE similarity_groups ADD COLUMN action VARCHAR(20) NOT NULL DEFAULT 'map'"
                ))
            if "delete_reason" not in columns:
                connection.execute(text(
                    "ALTER TABLE similarity_groups ADD COLUMN delete_reason TEXT"
                ))
            if "is_persistent" not in columns:
                connection.execute(text(
                    "ALTER TABLE similarity_groups ADD COLUMN is_persistent BOOLEAN NOT NULL DEFAULT 0"
                ))
            if "is_locked" not in columns:
                connection.execute(text(
                    "ALTER TABLE similarity_groups ADD COLUMN is_locked BOOLEAN NOT NULL DEFAULT 0"
                ))
    if "similarity_group_members" in inspector.get_table_names():
        columns = {
            column["name"]
            for column in inspector.get_columns("similarity_group_members")
        }
        if "first_parameter_value" not in columns:
            with engine.begin() as connection:
                connection.execute(text(
                    "ALTER TABLE similarity_group_members "
                    "ADD COLUMN first_parameter_value TEXT"
                ))
        if "first_category" not in columns:
            with engine.begin() as connection:
                connection.execute(text(
                    "ALTER TABLE similarity_group_members "
                    "ADD COLUMN first_category VARCHAR(255)"
                ))
    if "category_mapping_rules" in inspector.get_table_names():
        columns = {
            column["name"]
            for column in inspector.get_columns("category_mapping_rules")
        }
        additions = {
            "scope_level": "VARCHAR(20) NOT NULL DEFAULT 'minor'",
            "origin": "VARCHAR(20) NOT NULL DEFAULT 'manual'",
            "first_sku": "VARCHAR(255)",
            "hit_count": "INTEGER NOT NULL DEFAULT 0",
            "source_file": "VARCHAR(500)",
            "first_parameter_value": "TEXT",
        }
        with engine.begin() as connection:
            for name, sql_type in additions.items():
                if name not in columns:
                    connection.execute(text(
                        f"ALTER TABLE category_mapping_rules ADD COLUMN {name} {sql_type}"
                    ))
    if "detail_sku_parameters" in inspector.get_table_names():
        columns = {
            column["name"]
            for column in inspector.get_columns("detail_sku_parameters")
        }
        if "standard_path_override" not in columns:
            with engine.begin() as connection:
                connection.execute(text(
                    "ALTER TABLE detail_sku_parameters "
                    "ADD COLUMN standard_path_override VARCHAR(800)"
                ))
