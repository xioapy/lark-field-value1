import base64
import io
from types import SimpleNamespace

import pytest
from PIL import Image
from playwright.sync_api import sync_playwright
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from database import Base
from features.product_detail import design_style, design_templates, design_workbench, product_detail_service as detail
from features.product_detail.models import AssetManifest, FieldConfig, ProductRecord, SectionConfig, TemplateConfig
from features.product_detail.renderer import PageRenderer
from schemas.task import ProductDetailDesignBinding, ProductDetailTemplate


def rule(role, values, path="", content="all", position="any"):
    return {"role": role, "values": values, "path": path, "content": content, "position": position}


def test_category_inherits_new_values_and_keeps_local_values():
    engine = create_engine("sqlite://")
    ProductDetailTemplate.__table__.create(engine)
    ProductDetailDesignBinding.__table__.create(engine)
    with Session(engine) as db:
        global_rule = rule("section", {"font_size": 24, "color": "#333333"})
        local_rule = rule("section", {"font_size": 30})
        detail.save_design_template(db, "global", "", "", [global_rule], 0, None)
        detail.save_design_template(db, "category", "设备", "样品", [local_rule], 0, 1)
        global_rule["values"]["color"] = "#666666"
        detail.save_design_template(db, "global", "", "", [global_rule], 1, None)
        record = {"category": ["设备", "样品"]}
        template = detail.generation_design_template(db, record)
        assert template["design"]["rules"][0]["values"] == {"font_size": 30, "color": "#666666"}
        assert detail.generation_design_template(db, {**record, "template_override": {"canvas": {}}}) == {"canvas": {}}
        with pytest.raises(ValueError, match="版本已更新"):
            detail.save_design_template(db, "category", "设备", "样品", [], 1, 1)
        detail.save_design_template(db, "category", "设备", "样品", [], 1, 2)
        template = detail.generation_design_template(db, record)
        assert template["design"]["rules"] == [global_rule]


def test_named_template_binding_precedence_and_frozen_revisions():
    categories = {("大类", "专用"), ("大类", "通用"), ("大类", "原小类")}
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)

    def create(db, name, size):
        source = design_templates.context(db, design_templates.PRESET_ID)
        return design_templates.save(db, source, [rule("title", {"font_size": size})],
                                     source["version"], source["global_version"], name=name)

    def activate(db, draft, targets, base="base-a"):
        review = design_templates.preview_activation(db, base, categories, draft["template_id"], draft["version"], targets)
        design_templates.activate(db, base, categories, draft["template_id"], draft["version"], targets, review["signature"])

    def size(db, *category, base="base-a"):
        template = detail.generation_design_template(db, {"category": category}, base_token=base)
        return template["design"]["rules"][0]["values"]["font_size"]

    with Session(engine) as db:
        assert design_templates.catalog(db)["templates"][0]["name"] == "预设最新模板"
        detail.save_design_template(db, "global", "", "", [rule("title", {"font_size": 18})], 0, None)
        detail.save_design_template(db, "category", "大类", "原小类", [rule("title", {"font_size": 15})], 0, 1)
        group_template = create(db, "按大类", 24)
        sku_template = create(db, "专用样式", 33)
        major_target = {"scope": "major", "major": "大类", "minor": ""}
        category_target = {"scope": "category", "major": "大类", "minor": "专用"}
        assert size(db, "大类", "原小类") == 15
        activate(db, group_template, [major_target])
        assert size(db, "大类", "原小类") == 24
        activate(db, sku_template, [category_target])
        assert size(db, "大类", "专用") == 33
        assert size(db, "大类", "通用") == 24
        assert size(db, "大类", "原小类") == 24
        assert size(db, "大类", "专用", base="base-b") == 18
        assert size(db) == 18
        assert design_templates.catalog(db, "base-b")["bindings"] == []

        selected = design_templates.context(db, group_template["template_id"])
        reviewed = design_templates.preview_activation(db, "base-a", categories, selected["template_id"], 1, [major_target])
        current = {change["minor"]: change["current"]["name"] for change in reviewed["changes"]}
        assert current["专用"] == "专用样式"
        with pytest.raises(ValueError, match="重新核对"):
            design_templates.activate(db, "base-b", categories, selected["template_id"], 1, [major_target], reviewed["signature"])
        db.rollback()
        saved = design_templates.save(db, selected, [rule("title", {"font_size": 46})], 1, None,
                                      template_id=selected["template_id"])
        assert saved["version"] == 2
        assert size(db, "大类", "通用") == 24
        with pytest.raises(ValueError, match="模板版本已更新"):
            design_templates.activate(db, "base-a", categories, selected["template_id"], 1, [major_target], reviewed["signature"])
        db.rollback()
        activate(db, saved, [major_target])
        assert size(db, "大类", "通用") == 46
        assert size(db, "大类", "专用") == 46


def test_sku_style_overrides_template_and_is_isolated_by_feishu_record():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        detail.save_design_template(db, "global", "", "", [rule("title", {"font_size": 28, "color": "#777777"}, "技术参数")], 0, None)
        rules = [rule("title", {"font_size": 42})]
        design_templates.save_sku(db, "base-a", "table-a", "record-a", 0, rules)

        def font(base, table, record):
            template = detail.generation_design_template(db, {"record_id": record}, base_token=base, table_id=table)
            return design_style.style_for(TemplateConfig.from_dict(template), "title", "技术参数")

        assert font("base-a", "table-a", "record-a") == {"font_size": 42, "color": "#777777"}
        assert font("base-b", "table-a", "record-a")["font_size"] == 28
        assert font("base-a", "table-b", "record-a")["font_size"] == 28
        assert font("base-a", "table-a", "record-b")["font_size"] == 28
        with pytest.raises(ValueError, match="版本已更新"):
            design_templates.save_sku(db, "base-a", "table-a", "record-a", 2, rules)
        db.rollback()
        design_templates.save_sku(db, "base-a", "table-a", "record-a", 1, [])
        assert font("base-a", "table-a", "record-a")["font_size"] == 28


def test_activation_categories_are_discovered_from_current_base_only(monkeypatch):
    sample = SimpleNamespace(record={"base_token": "base-a", "category": ["大类", "已选"]},
                             request={"data_source": "test", "sku_field": "商品编号"}, categories=None)
    calls = []

    class Client:
        def list_tables(self, base):
            calls.append(base)
            assert base == "base-a"
            return [{"table_id": "table-a"}, {"table_id": "not-a-product-table"}]

        def list_fields(self, base, table):
            assert base == "base-a"
            return [{"name": "商品编号"}] if table == "table-a" else [{"name": "标题"}]

        def list_records(self, base, table, *, field_names):
            assert (base, table, field_names) == ("base-a", "table-a", ["商品编号"])
            return [{"fields": {"商品编号": "sku-a"}}, {"fields": {"商品编号": "sku-c"}}]

    monkeypatch.setattr(design_workbench, "_sample", lambda token: sample)
    monkeypatch.setattr(design_workbench, "LarkClient", Client)
    monkeypatch.setattr(design_workbench.batch, "effective_category_map",
                        lambda db: {"sku-a": ("大类", "同表"), "sku-b": ("另一多维表", "无关"),
                                    "sku-c": ("同一多维表的其他大类", "无关")})
    expected = [{"major": "大类", "minors": ["同表", "已选"]}]
    assert design_workbench.categories(None, "token") == expected
    assert design_workbench.categories(None, "token") == expected
    assert calls == ["base-a"]


def test_image_section_rules_compose_without_changing_legacy_layout(tmp_path):
    picture = tmp_path / "device.png"
    Image.new("RGB", (320, 100), "white").save(picture)
    primary = "技术参数"
    paths = [f"{primary}.{name}" for name in ("前图", "正文", "后图", "图文")]
    template = detail.default_template()
    template.sections = [SectionConfig(path, path.split(".")[1], primary=primary, order=index,
        fields=[FieldConfig(path + ".值", "值")] if index in (1, 3) else []) for index, path in enumerate(paths)]
    template.custom_css += " h2 {font-size: 18px !important;}"
    record = ProductRecord(0, "S", "", "", "", {}, {}, {paths[1] + ".值": "正文值", paths[3] + ".值": "混排值"},
                           {path: [str(picture)] for path in (paths[0], paths[2], paths[3])})
    renderer = PageRenderer()
    legacy = renderer.render_pages(record, template)
    unchanged = TemplateConfig.from_dict({**template.to_dict(), "design": {"rules": []}})
    assert [page.image.tobytes() for page in renderer.render_pages(record, unchanged)] == [
        page.image.tobytes() for page in legacy]
    designed = TemplateConfig.from_dict({**template.to_dict(), "design": {"rules": [
        rule("section", {"font_size": 35, "background": "#deecff"}, primary, "image", "before"),
        rule("image", {"space_before": 12}, primary, "image", "before"),
        rule("divider", {"placement": "around", "width": 2}, primary, "image", "before"),
        rule("section", {"font_size": 27}, primary, "mixed"),
    ]}})
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page()
        page.set_content(renderer.html(record, designed).html)
        headings = page.locator("h2").evaluate_all(
            "headings => headings.map(h => [getComputedStyle(h).fontSize, getComputedStyle(h).backgroundColor])")
        assert headings == [["35px", "rgb(222, 236, 255)"], ["18px", "rgba(0, 0, 0, 0)"],
                            ["18px", "rgba(0, 0, 0, 0)"], ["27px", "rgba(0, 0, 0, 0)"]]
        assert page.locator('[data-layout-kind="image-divider-top"]').count() == 1
        assert page.locator("[data-image-anchor]").first.evaluate("image => getComputedStyle(image).marginTop") == "12px"


def test_character_value_and_parameter_layout_changes_reach_the_rendered_html():
    primary, secondary = "技术参数", "基本信息"
    path = f"{primary}.{secondary}"
    brand, name = f"{path}.品牌", f"{path}.名称"
    template = detail.default_template()
    template.sections = [SectionConfig(path, secondary, primary=primary,
                                      fields=[FieldConfig(brand, "品牌"), FieldConfig(name, "名称")])]
    template.custom_css += ".pdg-fields-grid { column-gap: 80px !important; }"
    logo = io.BytesIO()
    Image.new("RGB", (150, 30), "navy").save(logo, format="PNG")
    template.assets = [AssetManifest("logo", "image", "品牌图", "image/png", "",
                                     data=base64.b64encode(logo.getvalue()).decode())]
    template = TemplateConfig.from_dict({**template.to_dict(), "design": {"rules": [
        rule("content", {"value_mode": "image", "asset_id": "logo", "image_width": 90}, brand),
        rule("content", {"font_family": "Arial", "line_height": 32, "wrap": "auto"}, name),
        rule("row", {"flow": "compact", "horizontal_gap": 36, "vertical_gap": 18, "gap": 21}, path),
        rule("row", {"box_width": 210}, name),
    ]}})
    record = ProductRecord(0, "S", "", "", "", {}, {}, {brand: "旧品牌名称", name: "网线设备" * 18}, {})
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page()
        page.set_content(PageRenderer().html(record, template).html)
        logo = page.locator("img[data-asset-id=logo]")
        assert logo.evaluate("image => [image.naturalWidth, getComputedStyle(image).width]") == [150, "90px"]
        assert page.get_by_text("旧品牌名称").count() == 0
        content = page.locator('[data-layout-kind="content"]').last
        assert content.evaluate("field => [getComputedStyle(field).fontFamily, getComputedStyle(field).lineHeight]") == [
            'Arial, "Microsoft YaHei UI", sans-serif', "32px"]
        assert content.locator("span").evaluate("text => text.offsetHeight") > 32
        rows = page.locator('[data-layout-kind="field"]')
        assert rows.first.evaluate("row => [getComputedStyle(row).columnGap, getComputedStyle(row).marginBottom]") == ["21px", "18px"]
        assert page.locator(".pdg-fields-grid").evaluate("section => getComputedStyle(section).columnGap") == "36px"


def test_prefix_and_device_spacing_replace_legacy_values_without_moving_later_titles(tmp_path):
    device = tmp_path / "device.png"
    picture = tmp_path / "picture.png"
    Image.new("RGB", (10, 10), "white").save(device)
    Image.new("RGB", (10, 10), "navy").save(picture)
    description = "技术参数.商品图"
    later = "技术参数.线稿图"
    brand = "技术参数.基本信息.品牌"
    template = detail.default_template()
    template.sections = [
        SectionConfig(description, "商品图", primary="技术参数", order=0),
        SectionConfig(later, "线稿图", primary="技术参数", order=1),
        SectionConfig("技术参数.基本信息", "基本信息", primary="技术参数", order=2, fields=[FieldConfig(brand, "品牌")]),
        SectionConfig("应用.应用", "应用", primary="应用", order=3),
    ]
    template.custom_css += ".text-prefix { display:none !important; margin-right:44px !important; }"
    template.custom_css += ".pdg-main-png { padding:4px 0 !important; }"
    template.custom_css += ".product-detail-title { margin-bottom:30px !important; }"
    template = TemplateConfig.from_dict({**template.to_dict(), "design": {"rules": [
        rule("section", {"first_image_gap": 76}, "技术参数", "image", "before"),
        rule("image", {"device_space_before": 24, "device_space_after": 42}),
        rule("title", {"prefix_mode": "dot", "prefix_gap": 12}, "技术参数"),
        rule("label", {"prefix_mode": "text", "prefix_text": "<例>", "prefix_gap": 0}, brand),
    ]}})
    record = ProductRecord(0, "S", "", "", "", {}, {}, {brand: "例"},
                           {description: [str(picture)], later: [str(picture)], "应用": [str(device)]})
    record.main_png_paths.add(str(device))
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page()
        page.set_content(PageRenderer().html(record, template).html)
        assert page.locator('[data-layout-kind="title"]').first.evaluate("node => getComputedStyle(node).marginBottom") == "76px"
        assert page.locator('[data-design-first-image-heading]').count() == 1
        assert page.locator('[data-layout-kind="title"]').first.locator(".text-prefix").inner_text() == "•"
        prefix = page.get_by_text("<例>", exact=True)
        assert prefix.is_visible()
        assert prefix.evaluate("node => getComputedStyle(node).marginRight") == "0px"
        assert page.locator(".pdg-main-png").evaluate(
            "node => [getComputedStyle(node).paddingTop, getComputedStyle(node).paddingBottom]") == ["24px", "42px"]
        assert page.locator(".record-field-image").first.evaluate("node => getComputedStyle(node).paddingTop") == "0px"
