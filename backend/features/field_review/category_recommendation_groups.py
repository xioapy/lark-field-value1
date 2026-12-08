"""持久保存同一大类的小类推荐分组。"""
import json

from schemas.task import CategoryRecommendationGroup


def serialize(row):
    return {"id": row.id, "major": row.major, "name": row.name,
            "minors": json.loads(row.minors_json)}


def group_scopes(db, group_id, source_scopes):
    row = db.get(CategoryRecommendationGroup, group_id)
    if not row:
        raise ValueError("小类推荐分组不存在，请重新选择")
    minors = json.loads(row.minors_json)
    if not any(major == row.major and minor in minors for major, minor in source_scopes):
        raise ValueError("当前原字段不属于所选小类分组")
    return [(row.major, minor) for minor in minors]
