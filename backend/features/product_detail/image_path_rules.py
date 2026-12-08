"""全局与小类的图片识别路径和目标归属。"""

import json
import re

from sqlalchemy.dialects.sqlite import insert

from features.shared.parameter_path import parse_parameter_path, serialize_parameter_path
from schemas.task import ProductDetailImageRules

GLOBAL_CATEGORY = ("", "")


def normalize_heading(value):
    return re.sub(r"[\s:：·•\-—_（）()【】［］\[\]]+", "", str(value or "")).casefold()


def load(db, category):
    row = db.get(ProductDetailImageRules, tuple(category)) if len(category or ()) == 2 else None
    return {"version": row.version, "rules": json.loads(row.rules_json)} if row else {"version": 0, "rules": []}


def effective_rules(db, category, columns):
    local = load(db, category)["rules"] if category and all(category) else []
    overridden = {normalize_heading(rule["source"]) for rule in local}
    shared = [dict(rule, scope="global") for rule in load(db, GLOBAL_CATEGORY)["rules"]
              if normalize_heading(rule["source"]) not in overridden
              and (len(parse_parameter_path(rule["target"])) < 3 or rule["target"] in columns)]
    return [*local, *shared]


def save(db, category, version, rules, columns, *, scope="minor"):
    if scope == "global":
        category = GLOBAL_CATEGORY
    elif len(category or ()) != 2 or not all(category):
        raise ValueError("请先为当前 SKU 指定小类")
    validated = []
    used = set()
    for rule in rules:
        source = parse_parameter_path(rule["source"])
        target = parse_parameter_path(rule["target"])
        kind = rule["kind"]
        expected = {"primary": 1, "secondary": 1, "section": 2, "parameter": 3}[kind]
        if len(source) != expected or not 1 <= len(target) <= 3:
            raise ValueError("原标题层级或目标路径层级不正确")
        if kind == "secondary" and len(target) < 2:
            raise ValueError("仅按二级标题识别时，请指定目标一级与二级")
        key = tuple(map(normalize_heading, source))
        if not all(key) or key in used or any(re.search(r"[:：]", part) for part in source):
            raise ValueError(f"原标题重复或无效：{rule['source']}")
        used.add(key)
        target_path = serialize_parameter_path(target)
        if len(target) == 3 and target_path not in columns and rule not in load(db, category)["rules"]:
            raise ValueError(f"三级目标必须选用参数表中的参数：{target_path}")
        validated.append({"kind": kind, "source": serialize_parameter_path(source), "target": target_path})
    major, minor = category
    payload = json.dumps(validated, ensure_ascii=False)
    if version == 0:
        statement = insert(ProductDetailImageRules).values(major_category=major, minor_category=minor,
            version=1, rules_json=payload).on_conflict_do_nothing()
        changed = db.execute(statement).rowcount
    else:
        changed = db.query(ProductDetailImageRules).filter_by(major_category=major, minor_category=minor,
            version=version).update({"version": version + 1, "rules_json": payload})
    if not changed:
        db.rollback()
        label = "全局" if scope == "global" else "小类"
        raise ValueError(f"{label}图片路径已更新，请重新打开后再编辑")
    db.commit()
    return {"version": version + 1, "rules": validated}
