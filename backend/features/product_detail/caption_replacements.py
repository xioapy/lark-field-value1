"""管理图注和二级标题共用的敏感词规则。"""

import json
import re

from sqlalchemy.dialects.sqlite import insert

from schemas.task import ProductDetailCaptionReplacements

SCOPES = {"caption": "图注", "secondary": "二级标题"}
DEFAULT_RULES = [{"source": "产品", "target": "商品", "applies_to": list(SCOPES)}]


def load(db):
    row = db.get(ProductDetailCaptionReplacements, "global")
    rules = json.loads(row.rules_json) if row else DEFAULT_RULES
    return {"version": row.version if row else 0, "rules": [
        {**rule, "applies_to": list(rule.get("applies_to", ("caption",)))} for rule in rules
    ]}


def save(db, version, rules):
    if len(rules) > 100 or any(not isinstance(rule.get("source"), str) or not rule["source"].strip()
                              or len(rule["source"]) > 200 or not isinstance(rule.get("target"), str)
                              or len(rule["target"]) > 200 for rule in rules):
        raise ValueError("最多100条替换规则，原词须为1至200字，替换词最多200字并可为空")
    validated = []
    used = set()
    for rule in rules:
        scopes = rule.get("applies_to", ["caption"])
        if not isinstance(scopes, list) or not scopes or any(not isinstance(scope, str) or scope not in SCOPES for scope in scopes):
            raise ValueError("每条替换规则须选择图注或二级标题")
        source = rule["source"].strip()
        selected = [scope for scope in SCOPES if scope in scopes]
        for scope in selected:
            key = (source, scope)
            if key in used:
                raise ValueError(f"原词「{source}」在「{SCOPES[scope]}」中重复，请调整应用范围")
            used.add(key)
        validated.append({"source": source, "target": rule["target"].strip(), "applies_to": selected})
    payload = json.dumps(validated, ensure_ascii=False)
    if version == 0:
        changed = db.execute(insert(ProductDetailCaptionReplacements).values(
            scope="global", version=1, rules_json=payload).on_conflict_do_nothing()).rowcount
    else:
        changed = db.query(ProductDetailCaptionReplacements).filter_by(scope="global", version=version).update(
            {"version": version + 1, "rules_json": payload})
    if not changed:
        db.rollback()
        raise ValueError("敏感词替换规则已更新，请重新打开后再编辑")
    db.commit()
    return {"version": version + 1, "rules": validated}


def replacer(rules, scope):
    replacements = {rule["source"]: rule["target"] for rule in rules
                    if scope in rule.get("applies_to", ("caption",))}
    if not replacements:
        return lambda text: text
    # 长词优先，替换结果不再次参与匹配，避免连锁替换。
    pattern = re.compile("|".join(re.escape(word) for word in sorted(replacements, key=len, reverse=True)))
    return lambda text: pattern.sub(lambda match: replacements[match.group()], text)


def apply(lines, rules):
    replace = replacer(rules, "caption")
    return [{**line, "text": text} for line in lines if (text := replace(line["text"])).strip()]
