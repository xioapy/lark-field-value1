from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from database import Base
from schemas.task import MappingVersion
from features.field_review.mapping_review_v5_service import prepare_mapping_review


def test_prepare_mapping_review_accepts_serialized_parameters(tmp_path, monkeypatch):
    """续跑检查点保存的是 JSON dict，重新进入审核时也必须可以读取。"""
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    db = sessionmaker(bind=engine, autoflush=False)()
    monkeypatch.setattr("features.field_review.mapping_review_v5_service.settings.TASKS_DIR", tmp_path)
    try:
        db.add(MappingVersion(version=1, action="baseline", summary_json="{}"))
        db.commit()

        review, _ = prepare_mapping_review(
            db,
            task_id="serialized-parameters",
            phase="fill_prewrite",
            contexts=[{
                "category": "交换机",
                "sku": "SKU-1",
                "parameters": [{
                    "一级": "接口参数",
                    "二级": "音频接口",
                    "参数名称": "回波损耗",
                    "参数值": "10 dB",
                }],
            }],
        )

        assert review["new_paths"][0]["source_path"] == "接口参数.音频接口.回波损耗"
    finally:
        db.close()
        Base.metadata.drop_all(engine)
