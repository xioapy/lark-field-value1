import copy

import pytest

from features.product_detail import order_service as order
from features.product_detail import product_detail_service as detail
from features.product_detail.models import TemplateConfig
from features.product_detail.renderer import PageRenderer
from test_product_detail_batch import setup, create, png


BRAND = "技术参数.基本信息.品牌"
MODEL = "技术参数.基本信息.型号"
STRUCTURE = "技术参数.线缆内部结构.导体"
POWER = "技术参数.电气参数.功率"


def layers():
    return {scope: {"rules": [], "image_paths": [], "apply_global": None, "version": 0}
            for scope in ("global", "minor", "sku")}


def move(kind, path, target="", placement="before", **extra):
    return {"kind": kind, "path": path, "target": target, "placement": placement, "enabled": True, "asset_id": "", **extra}


def test_view_wins_over_old_order_and_basic_information_is_not_forced_first():
    columns = [BRAND, MODEL, STRUCTURE, POWER]
    record = {"values": dict.fromkeys(columns, "值"), "view_fields": [STRUCTURE, MODEL, BRAND, POWER], "assets": []}
    paths, _, warnings = order.resolve(record, columns, layers())
    assert paths == [STRUCTURE, MODEL, BRAND, POWER]
    product, template = detail._preview_render_input({**record, "view_ordered": True, "ordered_paths": paths,
        "order_columns": columns, "sku": "SKU", "order_settings": layers()}, {}, [])
    assert [section.title for section in template.sections] == ["线缆内部结构", "基本信息", "电气参数"]
    assert not warnings


@pytest.mark.parametrize("view,expected", [
    (["图片｜技术参数", BRAND, MODEL], ["技术参数", BRAND, MODEL]),
    ([BRAND, "图片｜技术参数", MODEL], [BRAND, "技术参数", MODEL]),
    ([BRAND, MODEL, "图片｜技术参数"], [BRAND, MODEL, "技术参数"]),
])
def test_primary_attachment_moves_to_its_view_column(tmp_path, view, expected):
    picture = tmp_path / "source.png"
    picture.write_bytes(png())
    image = str(picture)
    record = {"sku": "SKU", "values": {BRAND: "博扬", MODEL: "1"}, "view_ordered": True,
              "image_order_from_view": True, "view_fields": view, "order_columns": [BRAND, MODEL],
              "attachments": {"技术参数": [image]}, "assets": [
                  {"id": "picture", "anchor": "技术参数", "field_name": "图片｜技术参数", "path": image, "decision": "keep"}
              ]}
    product, template = detail._preview_render_input(record, {}, [])
    actual = PageRenderer().html(product, template, embed_builtin_fonts=False).html
    offsets = [actual.index(f'data-image-anchor="{key}"' if key == "技术参数" else f'data-layout-key="{key}"')
               for key in expected]
    assert offsets == sorted(offsets)
    assert not record["order_issues"]
    if expected[0] == "技术参数":
        assert [section.key for section in template.sections] == ["技术参数.基本信息"]
        assert actual.index('data-section-key="技术参数.基本信息"') < offsets[0]


def test_moved_image_keeps_its_band(tmp_path):
    picture = tmp_path / "source.png"
    picture.write_bytes(png())
    image = str(picture)
    anchor = "连接示意图"
    name = "图片｜" + anchor
    record = {"sku": "SKU", "values": {BRAND: "博扬", MODEL: "1"}, "view_ordered": True,
              "image_order_from_view": True, "view_fields": [BRAND, name, MODEL], "order_columns": [BRAND, MODEL],
              "attachments": {anchor: [image]}, "assets": [
                  {"id": "picture", "anchor": anchor, "field_name": name, "path": image, "decision": "keep"}
              ]}
    product, template = detail._preview_render_input(record, {}, [])
    from features.product_detail.models import ImageBand
    product.image_bands[anchor] = ImageBand("#e3e4e5", None, None, .02, .03, False)
    actual = PageRenderer().html(product, template, embed_builtin_fonts=False).html
    band = actual.index(f'data-band-anchor="{anchor}"')
    image_offset = actual.index(f'data-image-anchor="{anchor}"')
    title = actual.index(f'data-original-title="{anchor}"')
    assert actual.index(f'data-layout-key="{BRAND}"') < title < band < image_offset < actual.index(f'data-layout-key="{MODEL}"')
    assert "background:#e3e4e5" in actual[band:image_offset]


def test_empty_primary_attachment_column_does_not_pull_same_named_picture_forward():
    anchor = "接口说明.接口说明"
    field = "接口说明.光口.接口"
    name = "图片｜" + anchor
    record = {"assets": [{"anchor": anchor, "field_name": name, "decision": "keep"}],
              "values": {BRAND: "博扬", field: "FC"}, "image_order_from_view": True,
              "view_fields": [BRAND, "图片｜接口说明", field, name]}
    assert order.resolve(record, [BRAND, field], layers()) == ([BRAND, field, anchor], [], [])


def test_parameter_bound_attachment_follows_its_own_column(tmp_path):
    picture = tmp_path / "source.png"
    picture.write_bytes(png())
    name = "图片｜" + BRAND
    record = {"sku": "SKU", "assets": [{"anchor": BRAND, "field_name": name, "decision": "keep"}],
              "attachments": {BRAND: [str(picture)]}, "values": {BRAND: "博扬", MODEL: "1"},
              "image_order_from_view": True, "view_ordered": True, "order_columns": [BRAND, MODEL],
              "view_fields": [BRAND, MODEL, name]}
    product, template = detail._preview_render_input(record, {}, [])
    markup = PageRenderer().html(product, template, embed_builtin_fonts=False).html
    assert markup.index(f'data-layout-key="{BRAND}"') < markup.index(f'data-layout-key="{MODEL}"') < markup.index(f'data-image-anchor="{BRAND}"')
    assert markup.count(f'data-image-anchor="{BRAND}"') == 1


def test_written_picture_columns_follow_the_reviewed_layout_and_keep_other_columns():
    picture = "图片｜技术参数"
    caption = "图注｜技术参数"
    names = ["商品编号", BRAND, MODEL, "新参数图", picture, caption]
    approved = [[("parameter", BRAND), ("image", picture), ("parameter", MODEL)]]
    assert order.place_written_picture_columns(names, approved, {picture}, {picture: caption}) == [
        "商品编号", BRAND, picture, caption, MODEL, "新参数图",
    ]
    approved.append([("image", picture), ("parameter", BRAND), ("parameter", MODEL)])
    assert order.place_written_picture_columns(names, approved, {picture}, {picture: caption}) == names


def test_partial_overrides_and_global_switch_preserve_picture_definitions():
    columns = [BRAND, MODEL, STRUCTURE, POWER]
    record = {"values": dict.fromkeys(columns, "值"), "view_fields": columns,
              "assets": [{"anchor": "技术参数.线缆内部结构", "decision": "keep"}]}
    settings = layers()
    settings["global"]["rules"] = [move("secondary", "技术参数.线缆内部结构", "技术参数.基本信息")]
    settings["global"]["image_paths"] = ["技术参数.线缆内部结构"]
    settings["minor"]["rules"] = [move("field", MODEL, BRAND)]
    settings["sku"]["rules"] = [move("secondary", "技术参数.线缆内部结构", "技术参数.电气参数", "after")]
    assert order.resolve(record, columns, settings)[0] == [MODEL, BRAND, POWER, STRUCTURE]
    settings["sku"]["rules"] = []
    assert order.resolve(record, columns, settings)[0] == [STRUCTURE, MODEL, BRAND, POWER]
    settings["sku"]["apply_global"] = False
    assert order.resolve(record, columns, settings)[0] == [MODEL, BRAND, STRUCTURE, POWER]
    assert order.image_paths(settings) == ["技术参数.线缆内部结构"]


def test_unknown_image_section_needs_position_instead_of_silent_last():
    record = {"values": {BRAND: "BOYANG"}, "view_fields": [BRAND],
              "assets": [{"anchor": "技术参数.线稿图", "decision": "keep"}]}
    assert "图片排序位置待确认" in order.resolve(record, [BRAND], layers())[2][0]
    settings = layers()
    settings["minor"]["rules"] = [move("secondary", "技术参数.线稿图", "技术参数.基本信息")]
    assert order.resolve(record, [BRAND], settings) == (["技术参数.线稿图", BRAND], [], [])


@pytest.mark.parametrize("source_title", ["包装信息", "包装规格"])
def test_picture_sections_follow_the_mapped_source_anchor(tmp_path, monkeypatch, source_title):
    from PIL import Image, ImageDraw
    from components.pipeline_models import OcrLine
    from features.product_detail import renderer
    from features.product_detail.source_structure_service import mapped_source_structure, recognize_source_structure

    monkeypatch.setattr(renderer, "match_image_fields", lambda *_: {})
    packaging = "技术参数.包装规格.包装信息"
    image_sections = ["技术参数.商品图", "技术参数.店铺关联产品", "技术参数.装箱示意图"]
    image = Image.new("RGB", (800, 600), "white")
    draw = ImageDraw.Draw(image)
    titles = ["商品图", source_title, "店铺关联产品", "装箱示意图", "基本信息"]
    lines = [OcrLine("技术参数", (200, 20, 600, 55))]
    for title, top in zip(titles, [75, 180, 260, 370, 490]):
        draw.rectangle((20, top, 220, top + 24), fill="#007ece")
        lines.append(OcrLine(title, (20, top, 220, top + 25)))
    figures = [{"label": "image", "coordinate": [50, top, 740, top + 45]} for top in (110, 300, 410)]
    values = {BRAND: "博扬", packaging: "纸箱", POWER: "1W"}
    columns = [packaging, POWER, BRAND]
    mappings = [{"source_path": "技术参数.包装信息.包装信息", "target_path": packaging}]
    evidence = recognize_source_structure(image, lines, figures, mappings, values, columns)
    structure = mapped_source_structure(evidence, mappings, columns)
    crop = tmp_path / "crop.png"
    image.save(crop)
    record = {"sku": "SKU", "values": values, "view_fields": columns, "source_structure": structure,
              "view_ordered": True, "order_columns": columns,
              "attachments": {anchor: [str(crop)] for anchor in image_sections},
              "assets": [{"anchor": anchor, "decision": "keep", "source_leading_image": i == 0}
                         for i, anchor in enumerate(image_sections)]}
    settings = layers()
    assert order.resolve(record, columns, settings) == ([image_sections[0], packaging, *image_sections[1:], POWER, BRAND], [], [])
    product, template = detail._preview_render_input(record, {}, [])
    markup = PageRenderer().html(product, template).html
    for i, anchor in enumerate(image_sections):
        group = markup.split(f'data-section-key="{anchor}"', 1)[0].rsplit('<div class="pdg-section-group', 1)[1]
        assert ("pdg-technical-image-section" in group) is (i == 0)

    settings["minor"]["rules"] = [move("secondary", "技术参数.包装规格", "技术参数.电气参数", "after")]
    assert order.resolve(record, columns, settings)[0] == [image_sections[0], POWER, packaging, *image_sections[1:], BRAND]
    settings["sku"]["rules"] = [move("secondary", image_sections[2], "技术参数.基本信息", "after")]
    assert order.resolve(record, columns, settings)[0] == [image_sections[0], POWER, packaging, image_sections[1], BRAND, image_sections[2]]


def test_same_named_image_section_defaults_to_the_start_of_its_primary(tmp_path):
    anchor = "接口说明.接口说明"
    optical = "接口说明.光接口参数.波长"
    columns = [BRAND, optical]
    image = tmp_path / "接口说明.png"
    image.write_bytes(png())
    record = {"sku": "SKU", "values": {BRAND: "博扬", optical: "1310nm"}, "view_fields": columns,
              "view_ordered": True, "order_columns": columns, "source_structure": {anchor: True},
              "attachments": {anchor: [str(image)]},
              "assets": [{"anchor": anchor, "path": str(image), "decision": "keep"}]}
    settings = layers()
    assert order.resolve(record, columns, settings) == ([BRAND, anchor, optical], [], [])
    product, template = detail._preview_render_input(record, {}, [])
    html = PageRenderer().html(product, template).html
    assert (html.index('data-original-title="接口说明"') < html.index(f'data-layout-key="{anchor}"')
            < html.index(f'data-image-anchor="{anchor}"') < html.index('>光接口参数<'))

    view_record = {**record, "view_fields": [*columns, f"图片｜{anchor}"]}
    assert order.resolve(view_record, columns, settings)[0] == [BRAND, optical, anchor]
    settings["sku"]["rules"] = [move("secondary", anchor, "接口说明.光接口参数", "after")]
    assert order.resolve(record, columns, settings) == ([BRAND, optical, anchor], [], [])


def test_picture_can_choose_after_its_own_primary_heading(tmp_path):
    anchor = "技术参数.参数图"
    image = tmp_path / "参数图.png"
    image.write_bytes(png())
    record = {"sku": "SKU", "values": {BRAND: "博扬"}, "view_fields": [BRAND],
              "view_ordered": True, "order_columns": [BRAND], "source_structure": {},
              "attachments": {anchor: [str(image)]},
              "assets": [{"id": "picture", "anchor": anchor, "path": str(image), "decision": "keep"}]}
    rule = move("image", anchor, "技术参数", "after")
    settings = layers()
    settings["sku"].update(order.validate({"rules": [rule]}, "sku", record, [BRAND]))
    product, template = detail._preview_render_input({**record, "order_settings": settings}, {}, [])
    html = PageRenderer().html(product, template).html
    body = html[html.index("<body"):]
    assert body.index('>技术参数<') < body.index('data-image-anchor="' + anchor + '"') < body.index('>基本信息<')
    assert '>参数图<' not in body
    with pytest.raises(ValueError):
        order.validate({"rules": [{**rule, "target": "接口说明"}]}, "sku", record, [BRAND, "接口说明.接线.端子"])


def test_missing_rule_target_is_reported_and_empty_value_keeps_anchor():
    record = {"view_fields": [MODEL, BRAND], "values": {BRAND: "B"}, "assets": []}
    settings = layers()
    settings["sku"]["rules"] = [move("field", BRAND, MODEL)]
    assert order.resolve(record, [MODEL, BRAND], settings)[0] == [BRAND, MODEL]
    _, _, warnings = order.resolve(record, [BRAND], settings)
    assert "不存在" in warnings[0]


def test_positioned_image_keeps_caption_body_and_writeback_anchor(tmp_path):
    image = tmp_path / "结构.png"
    image.write_bytes(png())
    anchor = "技术参数.线缆内部结构"
    settings = layers()
    settings["sku"]["rules"] = [move("image", anchor, STRUCTURE, "after")]
    record = {"sku": "SKU", "values": {BRAND: "博扬", STRUCTURE: "铜导体"},
              "view_fields": [BRAND, STRUCTURE], "order_columns": [BRAND, STRUCTURE],
              "view_ordered": True, "order_settings": settings, "source_structure": {},
              "attachments": {anchor: [str(image)]}, "image_captions": {str(image): ["备注：结构图"]},
              "assets": [{"id": "pic", "anchor": anchor, "path": str(image), "decision": "keep"}]}
    before = copy.deepcopy(record)
    product, template = detail._preview_render_input(record, {}, [])
    html = PageRenderer().html(product, template).html
    body = html[html.index('<body'):]
    assert body.index("铜导体") < body.index('data-image-anchor="技术参数.线缆内部结构"') < body.index("备注：结构图")
    assert "@image-order:" not in product.values
    assert record["attachments"] == before["attachments"]
    assert product.positioned_image_anchors == {"@image-order:0": anchor}


def test_scope_versions_and_minor_reuse(setup):
    db, _ = setup
    state = {"base_token": "base", "table_id": "table"}
    record = {"record_id": "r1", "category": ["线缆", "高频线缆"]}
    key = order.scope_key("minor", state, record)
    order.save(db, key, 0, {"rules": [move("field", MODEL, BRAND)], "image_paths": [], "apply_global": None})
    db.commit()
    assert order.layers(db, state, {**record, "record_id": "r2"})["minor"]["version"] == 1
    assert order.layers(db, {**state, "table_id": "another"}, record)["sku"]["version"] == 0
    with pytest.raises(ValueError, match="已被更新"):
        order.save(db, key, 0, {})


def test_order_save_invalidates_approval_but_does_not_modify_feishu(setup):
    from features.product_detail import batch_service as batch
    db, fake = setup
    task = create(db)
    state = batch._load(db, task)
    record = state["records"][0]
    record["template"] = {"schema_version": 3}
    batch._save(db, task, state, record)
    versions = {scope: 0 for scope in ("global", "minor", "sku")}
    draft = {"revision": record["revision"], "scope": "sku", "versions": versions,
             "rules": [], "image_paths": ["技术参数.结构图"], "apply_global": False}
    original = copy.deepcopy(fake.views)
    checked = order.preview(db, task, record["record_id"], record["revision"], draft)
    saved = order.reserve(db, task, record["record_id"], {**draft, "signature": checked["signature"]})
    updated = batch._load(db, task)["records"][0]
    assert saved["revision"] == record["revision"] + 1
    assert updated["status"] == "preparing" and updated["approved_revision"] is None
    assert "技术参数.结构图" in updated["order_image_paths"]
    assert fake.views == original and not fake.creates and not fake.uploads


def test_view_sync_preserves_unrelated_fields_and_requires_fresh_preview(setup):
    from features.product_detail import batch_service as batch
    db, fake = setup
    task = create(db)
    state = batch._load(db, task)
    record = state["records"][0]
    draft = {"revision": record["revision"], "scope": "sku", "versions": {scope: 0 for scope in layers()},
             "rules": [], "image_paths": [], "apply_global": None}
    checked = order.preview(db, task, record["record_id"], record["revision"], draft)
    fake.views["v1"].append("新列")
    with pytest.raises(ValueError, match="预览后"):
        order.reserve(db, task, record["record_id"], {**draft, "signature": checked["signature"]}, sync_view=True)
    assert order.load(db, order.scope_key("sku", state, record))["version"] == 0


def test_view_sync_projection_does_not_move_metadata_or_show_hidden_fields():
    view = ["商品编号", BRAND, "审核状态", POWER, "主图详情图片路径"]
    assert order._view_order(view, [POWER, BRAND, MODEL], [], {"assets": []}) == [
        "商品编号", POWER, "审核状态", BRAND, "主图详情图片路径"]


def test_unused_picture_columns_keep_their_view_position():
    picture = "图片｜技术参数.线稿图"
    field_picture = "图片｜" + MODEL
    view = ["商品编号", BRAND, field_picture, MODEL, picture, POWER]
    record = {"assets": [], "values": {BRAND: "B"}, "view_fields": view}
    paths, positions, warnings = order.resolve(record, [BRAND, MODEL, POWER], layers())
    assert not warnings
    assert order._view_order(view, paths, positions, record) == view


def test_cross_parent_move_and_global_text_rule_are_rejected():
    record = {"assets": []}
    with pytest.raises(ValueError, match="同层级"):
        order.validate({"rules": [move("field", BRAND, POWER)]}, "sku", record, [BRAND, POWER])
    with pytest.raises(ValueError, match="全局范围"):
        order.validate({"rules": [move("field", BRAND, MODEL)]}, "global", record, [BRAND, MODEL])


def test_conflicting_sibling_rules_are_rejected():
    with pytest.raises(ValueError, match="循环"):
        order.validate({"rules": [move("field", BRAND, MODEL), move("field", MODEL, BRAND)]},
                       "sku", {"assets": []}, [BRAND, MODEL])


def test_primary_title_image_position_precedes_secondary_title(tmp_path):
    image = tmp_path / "结构.png"
    image.write_bytes(png())
    anchor = "技术参数.线缆内部结构"
    settings = layers()
    settings["sku"]["rules"] = [move("image", anchor, "技术参数", "start")]
    record = {"sku": "SKU", "values": {BRAND: "博扬", STRUCTURE: "铜"}, "view_ordered": True,
              "order_columns": [BRAND, STRUCTURE], "view_fields": [BRAND, STRUCTURE], "order_settings": settings,
              "attachments": {anchor: [str(image)]}, "assets": [{"id": "a", "anchor": anchor, "path": str(image)}]}
    product, template = detail._preview_render_input(record, {}, [])
    html = PageRenderer().html(product, template).html
    body = html[html.index('<body'):]
    assert body.index('<h1') < body.index('data-image-anchor="技术参数.线缆内部结构"') < body.index('<h2')
    assert body.count('<h2') == 2


def test_individual_images_can_swap_without_changing_shared_field(tmp_path):
    paths = [tmp_path / f"{name}.png" for name in ("a", "b")]
    for path in paths:
        path.write_bytes(png())
    anchor = "技术参数.线缆内部结构"
    settings = layers()
    settings["sku"]["rules"] = [move("image", anchor, anchor, asset_id="b", target_asset_id="a")]
    record = {"sku": "SKU", "values": {STRUCTURE: "铜"}, "view_ordered": True, "order_settings": settings,
              "view_fields": [STRUCTURE], "order_columns": [STRUCTURE],
              "attachments": {anchor: [str(path) for path in paths]},
              "assets": [{"id": path.stem, "anchor": anchor, "path": str(path)} for path in paths]}
    product, template = detail._preview_render_input(record, {}, [])
    pictures = [path for section in template.sections for field in section.fields
                for path in product.attachments.get(field.key, [])]
    assert pictures == [str(paths[1]), str(paths[0])]
    assert [a["anchor"] for a in record["assets"]] == [anchor, anchor]


def test_existing_global_rule_can_be_disabled_from_unrelated_sku():
    rule = move("secondary", "接口说明.接线图", "接口说明.接口参数", target_asset_id="")
    validated = order.validate({"rules": [{**rule, "enabled": False}]}, "global", {"assets": []}, [BRAND],
                               {"rules": [rule]})
    assert validated["rules"][0]["enabled"] is False


def test_explicit_sync_changes_only_existing_visible_parameter_slots(setup):
    from features.product_detail import batch_service as batch
    db, fake = setup
    fake.schemas.append({"name": MODEL, "id": "model", "type": "text"})
    fake.views["v1"] = ["商品编号", BRAND, "审核状态", MODEL]
    for row in fake.records:
        row["fields"][MODEL] = "M1"
    task = create(db)
    state = batch._load(db, task)
    record = state["records"][0]
    record["template"] = {"schema_version": 3}
    batch._save(db, task, state, record)
    draft = {"revision": record["revision"], "scope": "sku", "versions": {scope: 0 for scope in layers()},
             "rules": [move("field", MODEL, BRAND)], "image_paths": [], "apply_global": None}
    checked = order.preview(db, task, record["record_id"], record["revision"], draft)
    assert checked["view_after"] == ["商品编号", MODEL, "审核状态", BRAND]
    old_other_view = copy.deepcopy(fake.views["v2"])
    order.reserve(db, task, record["record_id"], {**draft, "signature": checked["signature"]}, sync_view=True)
    assert fake.views["v1"] == checked["view_after"]
    assert fake.views["v2"] == old_other_view
    assert "隐藏列" not in fake.views["v1"]
    assert not fake.creates and not fake.uploads and not fake.text_writes


def test_concurrent_parent_update_rolls_back_current_scope(setup, monkeypatch):
    from features.product_detail import batch_service as batch
    db, _ = setup
    task = create(db)
    state = batch._load(db, task)
    record = state["records"][0]
    record["template"] = {"schema_version": 3}
    batch._save(db, task, state, record)
    draft = {"revision": record["revision"], "scope": "sku", "versions": {scope: 0 for scope in layers()},
             "rules": [], "image_paths": [], "apply_global": None}
    checked = order.preview(db, task, record["record_id"], record["revision"], draft)
    original_save = order.save

    def racing_save(db, key, version, payload):
        original_save(db, order.scope_key("global", state, record), 0,
                      {"rules": [], "image_paths": [], "apply_global": None})
        db.commit()
        original_save(db, key, version, payload)

    monkeypatch.setattr(order, "save", racing_save)
    with pytest.raises(ValueError, match="排序已变化"):
        order.reserve(db, task, record["record_id"], {**draft, "signature": checked["signature"]})
    assert order.load(db, order.scope_key("sku", state, record))["version"] == 0
    assert batch._load(db, task)["records"][0]["revision"] == record["revision"]
