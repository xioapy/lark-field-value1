"""命名模板草稿与正式生成的生效版本。"""

from __future__ import annotations

import hashlib
import json

from sqlalchemy import text, tuple_

from schemas.task import ProductDetailDesignBinding, ProductDetailNamedTemplate, ProductDetailSkuDesign

from . import product_detail_service as detail

PRESET_ID = "preset"
PRESET_NAME = "预设最新模板"


def _template(db, template_id):
    row = db.get(ProductDetailNamedTemplate, template_id)
    if row:
        return row.name, row.version, json.loads(row.template_json)
    if template_id != PRESET_ID:
        raise ValueError("模板不存在，请重新选择")
    legacy = detail.load_template(db)
    return PRESET_NAME, legacy["version"], legacy["template"]


def _option(template_id, name, version):
    return {"id": template_id, "name": name, "version": version}


def _binding(item):
    return {
        "scope": item.scope, "major": item.major_category, "minor": item.minor_category,
        "template_id": item.template_id, "name": item.template_name, "version": item.template_version,
    }


def catalog(db, base_token=None):
    rows = db.query(ProductDetailNamedTemplate).order_by(ProductDetailNamedTemplate.name).all()
    options = [_option(row.id, row.name, row.version) for row in rows if row.id != PRESET_ID]
    name, version, _ = _template(db, PRESET_ID)
    bindings = [_binding(row) for row in db.query(ProductDetailDesignBinding).filter_by(base_token=base_token)] if base_token else []
    return {"templates": [_option(PRESET_ID, name, version), *options], "bindings": bindings}


def context(db, template_id):
    _, version, base = _template(db, template_id)
    return {
        "version": version, "global_version": None, "inherits": False,
        "rules": base.get("design", {}).get("rules", []), "global_rules": [], "base": base,
        "template_id": template_id,
    }


def save(db, source, rules, version, global_version, *, template_id=None, name=None):
    if (source["version"], source["global_version"]) != (version, global_version):
        raise ValueError("模板版本已更新，请重新加载后核对草稿")
    rules = detail.validated_design_rules(rules)
    payload = detail.design_template_draft(source, rules)
    payload["design"]["inherit_global"] = False
    payload["assets"] = []
    serialized = json.dumps(payload, ensure_ascii=False)
    if name is not None:
        name = name.strip()
        if not name or name.casefold() == PRESET_NAME.casefold():
            raise ValueError("请输入与预设不同的模板名称")
        row = ProductDetailNamedTemplate(name=name, name_key=name.casefold(), version=1, template_json=serialized)
        db.add(row)
        db.flush()
        template_id = row.id
    else:
        if not template_id:
            raise ValueError("请先将当前小类模板另存为命名模板")
        row = db.get(ProductDetailNamedTemplate, template_id)
        if row:
            changed = db.query(ProductDetailNamedTemplate).filter_by(id=template_id, version=version).update(
                {"version": version + 1, "template_json": serialized}
            )
            if changed != 1:
                raise ValueError("模板版本已更新，请重新加载后核对草稿")
        else:
            db.add(ProductDetailNamedTemplate(
                id=PRESET_ID, name=PRESET_NAME, name_key=PRESET_NAME.casefold(),
                version=version + 1, template_json=serialized,
            ))
    db.commit()
    return context(db, template_id)


def sku_context(db, base_token, table_id, record_id):
    if not (base_token and table_id and record_id):
        return 0, []
    row = db.get(ProductDetailSkuDesign, (base_token, table_id, record_id))
    return (row.version, json.loads(row.rules_json)) if row else (0, [])


def save_sku(db, base_token, table_id, record_id, version, rules):
    rules = detail.validated_design_rules(rules)
    payload = json.dumps(rules, ensure_ascii=False)
    keys = {"base_token": base_token, "table_id": table_id, "record_id": record_id}
    if version:
        updated = db.query(ProductDetailSkuDesign).filter_by(**keys, version=version).update(
            {"version": version + 1, "rules_json": payload}
        )
        if updated != 1:
            raise ValueError("SKU 样式版本已更新，请重新载入")
    else:
        db.add(ProductDetailSkuDesign(**keys, version=1, rules_json=payload))
    db.commit()


def with_sku_rules(template, rules):
    if not rules:
        return template
    return {**template, "design": {**template.get("design", {}), "sku_rules": rules}}


def _bindings(db, base_token, keys):
    columns = (ProductDetailDesignBinding.scope, ProductDetailDesignBinding.major_category,
               ProductDetailDesignBinding.minor_category)
    return {(item.scope, item.major_category, item.minor_category): item
            for item in db.query(ProductDetailDesignBinding).filter_by(base_token=base_token)
            .filter(tuple_(*columns).in_(keys)).all()}


def published_candidates(db, base_token, major, minor):
    if not base_token or not major:
        return {}
    keys = [("category", major, minor), ("major", major, "")]
    active = _bindings(db, base_token, keys)
    return {
        scope: {"key": f"named:{item.template_id}:{item.template_version}", "version": item.template_version,
                "template": json.loads(item.template_json), "name": item.template_name, "scope": scope}
        for (scope, _, _), item in active.items()
    }


def _activation(db, base_token, categories, template_id, version, targets):
    name, saved_version, payload = _template(db, template_id)
    if version != saved_version:
        raise ValueError("模板版本已更新，请重新选择生效版本")
    majors = {major for major, _ in categories}
    requested = {(target["scope"], target["major"], target["minor"]) for target in targets}
    for scope, major, minor in requested:
        if not (scope == "major" and major in majors and not minor
                or scope == "category" and (major, minor) in categories):
            raise ValueError("只能选择当前产品所属大类和该大类下的小类")
    full_majors = {major for scope, major, _ in requested if scope == "major"}
    keys = sorted(requested | {("category", major, minor) for major, minor in categories if major in full_majors})
    current = _bindings(db, base_token, keys)
    changes = []
    for key in keys:
        scope, major, minor = key
        owner = _binding(current[key]) if key in current else None
        if owner is None and scope == "category":
            old = detail._template_row(db, scope, major, minor)
            if old is not None and json.loads(old.template_json).get("design"):
                owner = {"scope": scope, "major": major, "minor": minor, "template_id": None,
                         "name": "现有小类模板", "version": old.version}
        changes.append({"scope": scope, "major": major, "minor": minor, "current": owner})
    fingerprint = hashlib.sha256(json.dumps(
        [base_token, template_id, version, changes], ensure_ascii=False, sort_keys=True
    ).encode("utf-8")).hexdigest()
    return {"signature": fingerprint, "changes": changes}, keys, current, name, payload


def preview_activation(db, base_token, categories, template_id, version, targets):
    preview, *_ = _activation(db, base_token, categories, template_id, version, targets)
    return preview


def activate(db, base_token, categories, template_id, version, targets, signature):
    db.execute(text("BEGIN IMMEDIATE"))
    preview, keys, current, name, payload = _activation(db, base_token, categories, template_id, version, targets)
    if preview["signature"] != signature:
        raise ValueError("生效范围的模板版本已更新，请重新核对")
    serialized = json.dumps(payload, ensure_ascii=False)
    for scope, major, minor in keys:
        item = current.get((scope, major, minor))
        if item is None:
            item = ProductDetailDesignBinding(base_token=base_token, scope=scope, major_category=major, minor_category=minor)
            db.add(item)
        item.template_id = template_id
        item.template_name = name
        item.template_version = version
        item.template_json = serialized
    db.commit()
    return catalog(db, base_token)
