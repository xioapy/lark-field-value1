import io
import json
import zipfile
from datetime import datetime
from pathlib import Path

import pytest
from playwright.sync_api import sync_playwright
from PIL import Image, ImageChops
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from database import Base
from models.task import TaskStatus
from features.product_detail.models import DividerOverride, FieldConfig, ProductRecord, ScopeOverride, SectionConfig, TemplateConfig, TextOverride
from features.product_detail.renderer import BrowserRenderSession, PageRenderer, parse_table_value
from schemas.task import DetailSkuParameter, ProductDetailDraft, Task, TaskConfigSnapshot
from features.product_detail.product_detail_service import (
    _generation_order, _ordered_paths, _parameter_columns, _preflight_source, _read_records, _resolve_records,
    claim_legacy_editor_draft, create_generation_task, export_preview, load_editor_draft, reconcile_template,
    default_template, load_category_order, load_template, preflight, save_category_order, save_editor_draft, save_template,
)


@pytest.mark.parametrize("variant,expected", [
    ("same_name", ["接口说明.接口说明.说明", "接口说明.光口.波长", "接口说明.电源.电压"]),
    ("image_only", ["接口说明.接线图", "接口说明.光口.波长", "接口说明.电源.电压"]),
    ("image_with_text", ["接口说明.光口.波长", "接口说明.电源.电压", "接口说明.接线图.说明"]),
    ("parameter_image", ["接口说明.光口.波长", "接口说明.电源.电压"]),
    ("excluded", ["接口说明.光口.波长", "接口说明.电源.电压", "接口说明.接口说明.说明"]),
])
def test_image_groups_lead_their_primary_only_when_same_named_or_image_only(variant, expected):
    from features.product_detail.product_detail_service import _insert_attachment_paths
    paths = ["技术参数.基本信息.名称", "接口说明.光口.波长", "接口说明.电源.电压", "其他.基本.型号"]
    anchor = {"same_name": "接口说明.接口说明", "image_only": "接口说明.接线图",
              "image_with_text": "接口说明.接线图", "parameter_image": "接口说明.电源.电压",
              "excluded": "接口说明.接口说明"}[variant]
    if variant in {"same_name", "image_with_text", "excluded"}:
        paths.insert(-1, anchor + ".说明")
    result = _insert_attachment_paths(paths, set() if variant == "excluded" else {anchor})
    assert result == [paths[0], *expected, paths[-1]]


def test_multiple_image_only_groups_keep_order_and_stay_under_their_primary():
    from features.product_detail.product_detail_service import _insert_attachment_paths
    paths = ["技术参数.基本信息.名称", "接口说明.光口.波长", "接口说明.电源.电压", "其他.基本.型号"]
    images = {"接口说明.前视图", "接口说明.后视图", "其他.接线图"}
    titles = ["接口说明.光口", "接口说明.前视图", "接口说明.电源", "接口说明.后视图", "其他.接线图"]
    assert _insert_attachment_paths(paths, images, heading_order=titles) == [
        paths[0], "接口说明.前视图", "接口说明.后视图", paths[1], paths[2], "其他.接线图", paths[3]]


def test_configured_image_sections_follow_parameters_under_their_primary():
    from features.product_detail.product_detail_service import _preview_render_input

    values = {path: '有值' for path in ('技术参数.基本信息.型号', '接口说明.光接口参数.光口',
                                      '接口说明.电源接口参数.电压', '其他.规格.重量')}
    configured = ['接口说明.点对点应用场景', '接口说明.安装方式', '接口说明.线路图']
    record = {'sku': '100094902573', 'values': values, 'configured_image_headings': configured,
              'attachments': {anchor: ['crop.png'] for anchor in [*reversed(configured), '其他.接线图']}}
    _, template = _preview_render_input(record, default_template().to_dict(), list(values))
    assert [(section.primary, section.title) for section in template.sections] == [
        ('技术参数', '基本信息'), ('接口说明', '光接口参数'), ('接口说明', '电源接口参数'),
        ('接口说明', '点对点应用场景'), ('接口说明', '安装方式'), ('接口说明', '线路图'),
        ('其他', '接线图'), ('其他', '规格'),
    ]


@pytest.mark.parametrize('has_text', [False, True])
def test_primary_image_without_parameter_fields_is_rendered(tmp_path, has_text):
    from features.product_detail.product_detail_service import _preview_render_input
    from features.product_detail.renderer import displayed_attachments
    image = tmp_path / 'interface.png'
    Image.new('RGB', (800, 200), 'gray').save(image)
    values = {'技术参数.基本信息.名称': '设备'} if has_text else {}
    product, template = _preview_render_input({'sku': 'sku', 'values': values,
        'attachments': {'接口说明': [str(image)]}}, default_template().to_dict(), list(values))
    document = PageRenderer().html(product, template)
    assert displayed_attachments(product, template) == {'接口说明': [str(image)]}
    assert document.html.count('data-original-title="接口说明"') == 1
    assert '<span>接口说明</span></h2>' not in document.html
    assert product.values == values


def test_parameter_columns_keep_raw_field_name_for_lark_lookup():
    parameters, ignored, invalid = _parameter_columns(
        ["SKU", "接口说明．音频参数。接口", "备注"], {"SKU"}
    )

    assert parameters == [("接口说明．音频参数。接口", "接口说明.音频参数.接口")]
    assert ignored == ["备注"]
    assert invalid == []


@pytest.mark.parametrize("secondary,anchor,hide_secondary,expected_title_gap,expected_section_gap", [
    ("基本信息", "技术参数", False, 0, 4),
    ("基本信息", "技术参数.基本信息", False, 60, 0),
    ("基本信息", "技术参数.基本信息", True, 60, 0),
    ("技术参数", "技术参数.技术参数", True, 0, None),
    ("基本信息", "", False, 60, 4),
])
def test_only_image_adjacent_titles_have_no_added_gap(
        tmp_path, monkeypatch, secondary, anchor, hide_secondary, expected_title_gap, expected_section_gap):
    from html.parser import HTMLParser
    from features.product_detail import renderer
    from features.product_detail.product_detail_service import preview_html
    monkeypatch.setattr(renderer, "match_image_fields", lambda *_: {})
    image = tmp_path / "image.png"
    Image.new("RGB", (800, 150), "white").save(image)
    template = default_template().to_dict()
    before = json.dumps(template, sort_keys=True)
    section = f"技术参数.{secondary}"
    record = {"sku": "S", "values": {f"{section}.名称": "设备"},
              "attachments": {anchor: [str(image)]} if anchor else {},
              "source_structure": {section: False} if hide_secondary else {}}

    class Headings(HTMLParser):
        def __init__(self):super().__init__();self.styles = {}
        def handle_starttag(self, tag, attrs):
            if tag in ("h1", "h2"):self.styles[tag] = dict(attrs)["style"]

    parsed = Headings()
    parsed.feed(preview_html(record, template, list(record["values"])))
    assert f"margin-bottom:{expected_title_gap}px;" in parsed.styles["h1"]
    if expected_section_gap is None:assert "h2" not in parsed.styles
    else:assert f"margin-bottom:{expected_section_gap}px;" in parsed.styles["h2"]
    assert json.dumps(template, sort_keys=True) == before


@pytest.mark.parametrize('legacy_css', [False, True])
def test_technical_image_headings_use_psd_style_and_leave_text_headings_blue(tmp_path, legacy_css):
    from html.parser import HTMLParser
    from features.product_detail.product_detail_service import preview_html

    image = tmp_path / 'image.png'
    Image.new('RGB', (800, 150), 'white').save(image)
    values = {'技术参数.基本信息.名称': '设备', '接口说明.线路图.说明': '接线'}
    first_image = '技术参数.产品图(mm)'
    record = {'sku': 'S', 'values': values,
              'view_ordered': True, 'view_fields': [f'图片｜{first_image}', *values],
              'attachments': {first_image: [str(image)], '接口说明.线路图': [str(image)]},
              'image_captions': {str(image): ['备注：参考']}}

    class Headings(HTMLParser):
        def __init__(self): super().__init__(); self.styles = {}; self.classes = {}
        def handle_starttag(self, tag, attrs):
            data = dict(attrs)
            if tag == 'h2': self.styles[data['data-layout-key']] = data['style']
            if 'data-section-key' in data: self.classes[data['data-section-key']] = data['class']

    template = default_template().to_dict()
    if legacy_css:
        template['custom_css'] = ('[data-layout-kind="section-title"]{font:700 26px/26px sans-serif!important;color:#007ece!important}'
                                  '.pdg-image-captions{font-size:22px!important;font-weight:700!important;padding-bottom:52px!important}'
                                  '.pdg-image-caption[data-caption-type="note"]{font-size:22px;line-height:36px}')
    parsed = Headings()
    markup = preview_html(record, template, list(values))
    parsed.feed(markup)
    style = parsed.styles['技术参数.产品图(mm)'].replace(' !important', '')
    for expected in ('font-family:Source Han Sans CN', 'font-size:21.2px;', 'font-weight:700;',
                     'letter-spacing:2.1px;', 'color:#000000;', 'background:#F7F7F7;',
                     'width:672px;', 'min-height:36px;', 'padding-inline:22px;', 'margin-bottom:17px;'):
        assert expected in style
    assert 'pdg-technical-image-only' in parsed.classes['技术参数.产品图(mm)']
    assert 'background:#F7F7F7' not in parsed.styles['技术参数.基本信息']
    assert 'color:#007ECE;' in parsed.styles['技术参数.基本信息']
    assert 'background:#F7F7F7' not in parsed.styles['接口说明.线路图']
    assert '.pdg-technical-image-section .pdg-device-crop{padding:0}' in markup
    if legacy_css:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch()
            page = browser.new_page()
            page.set_content(markup)
            actual = page.evaluate('''() => {
                const group = document.querySelector('.pdg-technical-image-section');
                const heading = getComputedStyle(group.querySelector('h2'));
                const caption = getComputedStyle(group.querySelector('.pdg-image-caption'));
                const other = document.querySelector('[data-section-key="接口说明.线路图"]');
                const otherCaption = getComputedStyle(other.querySelector('.pdg-image-caption'));
                return {color:heading.color, size:heading.fontSize, background:heading.backgroundColor,
                        captionSize:caption.fontSize, captionWeight:caption.fontWeight,
                        captionGap:getComputedStyle(group.querySelector('.pdg-image-captions')).paddingBottom,
                        otherCaptionSize:otherCaption.fontSize, otherCaptionWeight:otherCaption.fontWeight,
                        otherCaptionGap:getComputedStyle(other.querySelector('.pdg-image-captions')).paddingBottom};
            }''')
            browser.close()
        assert actual == {'color': 'rgb(0, 0, 0)', 'size': '21.2px', 'background': 'rgb(247, 247, 247)',
                          'captionSize': '22px', 'captionWeight': '700', 'captionGap': '52px',
                          'otherCaptionSize': '22px', 'otherCaptionWeight': '700', 'otherCaptionGap': '52px'}
    template['technical_image_heading'].update(background='#eeeeee', height=40, image_gap=30, section_gap=12)
    normalized = TemplateConfig.from_dict(template).to_dict()
    assert normalized['technical_image_heading'] == template['technical_image_heading']
    changed = Headings()
    changed.feed(preview_html(record, normalized, list(values)))
    assert 'background:#eeeeee;' in changed.styles['技术参数.产品图(mm)']
    assert 'min-height:40px;' in changed.styles['技术参数.产品图(mm)']
    assert 'margin-bottom:30px;' in changed.styles['技术参数.产品图(mm)']


@pytest.mark.parametrize('value,covered', [('', False), ('镀银铜 外径：1/0.94mm', False),
                                         ('镀银铜 外径：1/0.94mm', True)])
def test_technical_image_with_text_uses_normal_secondary_style(tmp_path, monkeypatch, value, covered):
    from html.parser import HTMLParser
    from features.product_detail import renderer
    from features.product_detail.product_detail_service import preview_html

    image = tmp_path / 'structure.png'
    Image.new('RGB', (800, 150), 'white').save(image)
    anchor = '技术参数.141半柔高频线缆内部结构'
    field = anchor + '.①内部导体'
    monkeypatch.setattr(renderer, 'match_image_fields', lambda *_: {field: {'source': 'image'}} if covered else {})
    record = {'sku': 'S', 'values': {field: value}, 'attachments': {anchor: [str(image)]}}
    template = default_template().to_dict()
    template['divider_defaults']['around_images'] = True
    markup = preview_html(record, template, [field])

    class Heading(HTMLParser):
        def handle_starttag(self, tag, attrs):
            if tag == 'h2': self.style = dict(attrs)['style']

    heading = Heading()
    heading.feed(markup)
    if value:
        assert 'color:#007ECE;' in heading.style
        assert 'background:#F7F7F7' not in heading.style
        assert 'class="pdg-section-group"' in markup
        assert 'data-layout-kind="image-divider-top"' not in markup
        assert 'data-layout-kind="image-divider-bottom"' not in markup
        assert 'data-layout-kind="divider"' in markup
    else:
        assert 'background:#F7F7F7;' in heading.style
        assert 'pdg-technical-image-section' in markup
        assert 'data-layout-kind="image-divider-top"' in markup
        assert 'data-layout-kind="image-divider-bottom"' in markup
    if value and not covered:
        assert value in markup
    assert f'data-image-anchor="{anchor}"' in markup


@pytest.mark.parametrize('enabled,visible', [(True, True), (False, True), (True, False)])
def test_technical_image_dividers_reuse_existing_style_and_surround_captions(tmp_path, enabled, visible):
    from features.product_detail.product_detail_service import preview_html

    image = tmp_path / 'image.png'
    Image.new('RGB', (800, 150), 'white').save(image)
    anchor = '技术参数.线稿图'
    values = {'技术参数.基本信息.名称': '设备'}
    record = {'sku': 'S', 'values': values, 'attachments': {anchor: [str(image)]},
              'view_ordered': True, 'view_fields': [f'图片｜{anchor}', *values],
              'image_captions': {str(image): ['备注：参考']}}
    template = default_template().to_dict()
    template['divider_defaults'].update(around_images=True, color='#abcdef', width=3, style='dashed')
    template['scope_overrides'] = {anchor: {
        'divider': {'around_images': enabled, 'visible': visible, 'space_before': 0, 'space_after': 22},
        'caption': {'box': {'space_before': 18, 'space_after': 9}}}}
    template['custom_css'] = ('.divider{border-top-color:#000!important}'
                              '.pdg-image-captions{font-weight:500!important;padding-bottom:52px!important}'
                              '.pdg-image-caption[data-caption-type="note"]{font-size:22px;line-height:36px}')
    normalized = TemplateConfig.from_dict(template).to_dict()
    assert normalized['scope_overrides'][anchor]['divider']['around_images'] is enabled
    markup = preview_html(record, normalized, list(values))
    if not enabled or not visible:
        assert 'data-layout-kind="image-divider-top"' not in markup
        assert 'data-layout-kind="image-divider-bottom"' not in markup
        return
    assert markup.count('data-layout-kind="image-divider-top"') == 1
    assert markup.count('data-layout-kind="image-divider-bottom"') == 1
    assert markup.index('data-layout-kind="image-divider-top"') < markup.index('备注：参考') < markup.index('data-layout-kind="image-divider-bottom"')
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page()
        page.set_content(markup)
        result = page.evaluate('''() => {
            const group = document.querySelector('.pdg-technical-image-section');
            const lines = [...group.querySelectorAll('.divider')].map(e=>{
                const s=getComputedStyle(e); return {color:s.borderTopColor,width:s.borderTopWidth,
                    style:s.borderTopStyle,left:s.marginLeft,span:s.width,above:s.marginTop,below:s.marginBottom};
            });
            const caption = getComputedStyle(group.querySelector('.pdg-image-captions'));
            const text = getComputedStyle(group.querySelector('.pdg-image-caption'));
            return {lines,before:caption.paddingTop,after:caption.paddingBottom,size:text.fontSize,weight:text.fontWeight};
        }''')
        browser.close()
    for line in result['lines']:
        assert {key:line[key] for key in ('color','width','style','left','span')} == {
            'color':'rgb(171, 205, 239)','width':'3px','style':'dashed',
            'left':f"{64 - template['canvas']['margin_left']}px",'span':'672px'}
    assert result['lines'][0]['above']=='0px' and result['lines'][0]['below']=='22px'
    assert result['lines'][1]['above']=='0px' and result['lines'][1]['below']=='0px'
    assert (result['before'],result['after'],result['size'],result['weight']) == ('18px','9px','22px','500')


def test_withdrawn_default_value_does_not_break_saved_template():
    template = TemplateConfig.from_dict({"sections": [{"key": "A.B", "title": "B", "fields": [
        {"key": "A.B.C", "label": "C", "default_value": "已撤销"},
    ]}]})
    record = ProductRecord(0, "SKU", "", "", "", {}, {})
    assert "已撤销" not in PageRenderer().html(record, template).html
    assert "default_value" not in template.to_dict()["sections"][0]["fields"][0]


def test_batch_layout_reports_a_current_parameter_hidden_by_template():
    path = "技术参数.基本信息.名称"
    template = reconcile_template(default_template(), [path])
    template.sections[0].fields[0].visible = False
    record = ProductRecord(0, "SKU", "", "", "", {}, {}, {path: "设备"}, require_complete_parameters=True)
    with pytest.raises(ValueError, match="技术参数.基本信息.名称"):
        PageRenderer().html(record, template)


def test_parameter_columns_reject_normalized_name_collision():
    parameters, _ignored, invalid = _parameter_columns(["A.B.C", "A．B。C"], set())

    assert parameters == [("A.B.C", "A.B.C")]
    assert invalid == ["A．B。C"]


def test_generation_order_uses_current_fields_without_historical_reordering(monkeypatch):
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    db = sessionmaker(bind=engine)()
    db.add_all([
        DetailSkuParameter(
            id="row-1", sku="SKU-1", position=1, source_path="原始.接口.速率", parameter_value="1G",
            source_task_id="task", source_completed_at=datetime.now(),
        ),
        DetailSkuParameter(
            id="row-2", sku="SKU-1", position=2, source_path="原始.接口.类型", parameter_value="RJ45",
            source_task_id="task", source_completed_at=datetime.now(),
        ),
    ])
    db.commit()
    monkeypatch.setattr("features.product_detail.product_detail_service.active_mapping_map", lambda _db, _category: {
        "原始.接口.速率": ("map", "接口说明.网口.速率"),
        "原始.接口.类型": ("map", "接口说明.网口.类型"),
    })
    record = {
        "sku": "SKU-1", "category": ["综合光端机", "综合业务光端机"],
        "values": {
            "接口说明.网口.类型": "RJ45",
            "接口说明.网口.速率": "1G",
            "接口说明.网口.新增字段": "新增",
        },
    }

    differences = _generation_order(db, [record], list(record["values"]), {}, [
        "接口说明.网口.类型", "接口说明.网口.速率", "接口说明.网口.新增字段",
    ])

    assert differences == []
    assert record["ordered_paths"] == [
        "接口说明.网口.类型", "接口说明.网口.速率", "接口说明.网口.新增字段",
    ]


def test_discarded_source_field_is_not_requested_from_catalog_or_markdown():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    source = "商品参数.商品参数.功耗"
    target = "技术参数.基本信息.整机功耗"
    record = {"sku": "SKU-1", "record_id": "r1", "values": {target: "<5W"}}
    markdown = {"r1": f"{source}:<5W"}
    with sessionmaker(bind=engine)() as db:
        db.add(DetailSkuParameter(id="row-1", sku="SKU-1", position=1, source_path=source,
                                  parameter_value="<5W", source_task_id="task", source_completed_at=datetime.now()))
        db.commit()
        differences = _generation_order(db, [record], [target], {}, [], markdown)
        assert [(entry["source_path"], entry["status"]) for entry in differences] == [(source, "pending")]
        record["source_exclusions"] = [{"box": [0, 10, 80, 100], "source_paths": [source]}]
        assert _generation_order(db, [record], [target], {}, [], markdown) == []
        assert record["ordered_paths"] == [target] and record["values"] == {target: "<5W"}
    engine.dispose()


def test_view_field_order_is_baseline_instead_of_old_explicit_order():
    engine = create_engine('sqlite:///:memory:')
    Base.metadata.create_all(engine)
    paths = ['技术参数.NTP.协议', '技术参数.NTP.精度', '技术参数.PTP.协议', '技术参数.10MHz.电平']
    view_order = ['商品编号', *paths]
    record = {'sku': 'SKU-1', 'category': ['大类', '小类'], 'values': dict.fromkeys(reversed(paths), '有值')}
    with sessionmaker(bind=engine)() as db:
        _generation_order(db, [record], list(record['values']), {}, [], view_order=view_order)
        assert record['ordered_paths'] == paths
        _generation_order(db, [record], list(record['values']), {}, [paths[2], paths[0]], view_order=view_order)
        assert record['ordered_paths'] == paths
    engine.dispose()


def test_original_markdown_mapping_does_not_reorder_current_fields(monkeypatch):
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    db = sessionmaker(bind=engine)()
    db.add_all([
        DetailSkuParameter(
            id="physical", sku="SKU-1", position=1, source_path="技术参数.物理特性.尺寸",
            parameter_value="485mm", source_task_id="task", source_completed_at=datetime.now(),
        ),
        DetailSkuParameter(
            id="interface", sku="SKU-1", position=2, source_path="产品规格信息.E1接口.速率",
            parameter_value="2M", source_task_id="task", source_completed_at=datetime.now(),
        ),
    ])
    db.commit()
    monkeypatch.setattr("features.product_detail.product_detail_service.active_mapping_map", lambda _db, _category: {
        "产品概述.产品概述.产品名称": ("map", "技术参数.基本信息.名称"),
        "产品规格信息.E1接口.速率": ("map", "接口说明.E1接口.速率"),
    })
    record = {
        "sku": "SKU-1", "record_id": "record-1", "category": ["综合光端机", "PCM复用设备"],
        "values": {
            "技术参数.物理特性.尺寸": "485mm",
            "技术参数.基本信息.名称": "设备",
            "技术参数.基本信息.型号": "M1",
            "技术参数.基本信息.数量": "1台",
            "接口说明.E1接口.速率": "2M",
        },
    }
    markdown = "\n".join([
        "产品概述.产品概述.产品名称:设备",
        "技术参数.物理特性.尺寸:485mm",
        "产品规格信息.E1接口.速率:2M",
    ])

    _generation_order(db, [record], list(record["values"]), {}, [
        "技术参数.物理特性.尺寸", "技术参数.基本信息.名称", "接口说明.E1接口.速率",
        "技术参数.基本信息.型号", "技术参数.基本信息.数量",
    ], {"record-1": markdown})

    assert record["ordered_paths"] == [
        "技术参数.物理特性.尺寸",
        "技术参数.基本信息.名称", "技术参数.基本信息.型号", "技术参数.基本信息.数量",
        "接口说明.E1接口.速率",
    ]
    db.close()


def test_read_records_does_not_project_more_than_fifty_fields(monkeypatch):
    parameter_names = [f"一级.二级.参数{i}" for i in range(60)]

    class FakeLarkClient:
        def resolve_url(self, _url):
            return {"base_token": "base", "table_id": "table", "view_id": "view"}

        def list_tables(self, _base):
            return [{"table_id": "table", "name": "测试表"}]

        def list_fields(self, _base, _table):
            return [{"field_name": name} for name in ["商品编号", *parameter_names]]

        def list_colored_field_ids(self, _url, _base, _table, _view):
            return set()

        def view_visible_fields(self, _base, _table, _view):
            return ['商品编号', *parameter_names]

        def list_records(self, _base, _table, *, view_id=None, field_names=None):
            assert view_id == "view"
            assert field_names is None
            return [{"record_id": "rec1", "fields": {"商品编号": "SKU-1", parameter_names[0]: "值"}}]

    monkeypatch.setattr("features.product_detail.product_detail_service.LarkClient", FakeLarkClient)
    monkeypatch.setattr("features.product_detail.product_detail_service.effective_category_map", lambda _db: {})

    source = _read_records(object(), {
        "lark_url": "https://example.test/base/token", "table_id": "table", "view_id": "view", "sku_field": "商品编号",
    })

    assert len(source["parameter_columns"]) == 60
    assert source["records"][0]["source_values"][parameter_names[0]] == "值"


def test_preflight_accepts_unique_output_filename(monkeypatch):
    record = {
        "record_id": "rec1", "sku": "SKU-1", "product_name": "产品", "product_model": "型号",
        "category": [], "source_values": {}, "values": {},
    }
    source = {
        "records": [record], "empty_skus": [], "duplicate_skus": [], "invalid_fields": [], "ignored_fields": [],
    }
    monkeypatch.setattr("features.product_detail.product_detail_service._resolve_records", lambda _db, _source: ([record], [], []))
    monkeypatch.setattr("features.product_detail.product_detail_service.global_field_order", lambda _db: {"version": 1, "selected_paths": []})
    monkeypatch.setattr("features.product_detail.product_detail_service.current_mapping_version", lambda _db: 1)

    checked = _preflight_source(object(), source, "12345678-1234-1234-1234-123456789abc")

    assert checked["valid"] is True


def test_preflight_mapping_link_returns_to_editor_task(monkeypatch):
    record = {
        "record_id": "rec1", "sku": "SKU-1", "product_name": "", "product_model": "",
        "category": [], "source_values": {}, "values": {},
    }
    source = {
        "records": [record], "empty_skus": [], "duplicate_skus": [], "invalid_fields": [], "ignored_fields": [],
    }
    monkeypatch.setattr("features.product_detail.product_detail_service._resolve_records", lambda _db, _source: ([record], ["源.组.参数"], []))
    monkeypatch.setattr("features.product_detail.product_detail_service.global_field_order", lambda _db: {"version": 1, "selected_paths": []})
    monkeypatch.setattr("features.product_detail.product_detail_service.current_mapping_version", lambda _db: 1)

    checked = _preflight_source(object(), source, "12345678-1234-1234-1234-123456789abc")

    assert "returnTo=%2Fproduct-detail-generator%3FtaskId%3D12345678-1234-1234-1234-123456789abc" in checked["unmapped_fields"][0]["workbench_url"]


def test_current_feishu_fields_survive_old_mapping_rules_and_validate_tables(monkeypatch):
    rules = {
        "源.组.a": ("map", "目标.参数.名称"),
        "源.组.b": ("delete", ""),
        "源.组.c": ("map", "目标.参数.名称"),
        "源.组.table": ("map", "目标.参数.表格"),
    }
    monkeypatch.setattr("features.product_detail.product_detail_service.active_mapping_map", lambda _db, _category: rules)
    source = {"records": [{
        "record_id": "rec1", "sku": "SKU-1", "product_name": "", "product_model": "", "category": ["大类", "小类"],
        "source_values": {
            "源.组.A": "值1", "源.组.B": "删除值", "源.组.C": "值2",
            "源.组.Table": '{"type":"table","rows":[]}', "源.组.D": "未映射",
        },
    }]}

    records, missing, errors = _resolve_records(object(), source)

    assert records[0]["values"] == {"源.组.A": "值1", "源.组.B": "删除值", "源.组.C": "值2", "源.组.D": "未映射"}
    assert missing == []
    assert {item["field"] for item in errors} == {"源.组.Table"}


@pytest.mark.parametrize("placeholder", ["", " ", "-", "—", "–"])
def test_record_mapping_omits_empty_placeholders(monkeypatch, placeholder):
    monkeypatch.setattr(
        "features.product_detail.product_detail_service.active_mapping_map",
        lambda _db, _category: {},
    )
    source = {"records": [{
        "record_id": "rec1", "sku": "SKU-1", "product_name": "", "product_model": "", "category": [],
        "source_values": {"源.组.参数": placeholder},
    }]}

    records, missing, errors = _resolve_records(object(), source)

    assert records[0]["values"] == {}
    assert missing == []
    assert errors == []


@pytest.mark.parametrize(
    "value, message",
    [
        ('{"type":"table","rows":[]}', "非空二维数组"),
        ('{"type":"table","rows":[["A"],["B","C"]]}', "矩形"),
        ('{"type":"table","rows":[["A",1]]}', "字符串"),
        ('{"type":"table",', "合法 JSON"),
    ],
)
def test_table_value_rejects_invalid_structures(value, message):
    with pytest.raises(ValueError, match=message):
        parse_table_value(value)


def test_table_uses_header_row_and_escapes_cells_and_multiple_primary_titles():
    table = json.dumps({"type": "table", "rows": [["<型号>", "说明"], ["A", "<script>alert(1)</script>"]]}, ensure_ascii=False)
    template = TemplateConfig(sections=[
        SectionConfig("A.S1", "S1", primary="一级A", fields=[FieldConfig("A.S1.F1", "表格")]),
        SectionConfig("B.S2", "S2", primary="一级B", fields=[FieldConfig("B.S2.F2", "普通")]),
    ])
    record = ProductRecord(0, "SKU-1", "", "", "", {}, {}, {"A.S1.F1": table, "B.S2.F2": "<img src=x>"})

    rendered = PageRenderer().html(record, template).html

    assert rendered.count('<h1 class="product-detail-title"') == 2
    assert '<thead><tr><th scope="col">&lt;型号&gt;</th><th scope="col">说明</th></tr></thead>' in rendered
    assert '.pdg-value-table th{font-weight:normal}' in rendered
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in rendered
    assert "&lt;img src=x&gt;" in rendered
    assert "pdg-full-row-field" in rendered
    assert "pdg-table-field" in rendered


def test_table_renders_combined_spans_and_independent_cells():
    table = json.dumps({"type": "table", "rows": [
        ["行:时间|列:速度", "(?<g1>)规格", "(?<g1>)"],
        ["", "(?<g1>)", "(?<g1>)"],
        ["5W", "5W", "绿色"],
        ["(?<g2>)后面板接口：", "(?<g2>)", "(?<g2>)"],
    ]}, ensure_ascii=False)
    template = TemplateConfig(sections=[
        SectionConfig("A.S", "S", primary="A", fields=[FieldConfig("A.S.F", "表格")]),
    ])
    record = ProductRecord(0, "SKU-1", "", "", "", {}, {}, {"A.S.F": table})

    rendered = PageRenderer().html(record, template).html

    assert '<colgroup><col><col><col></colgroup>' in rendered
    assert '<tbody><tr><th scope="col">行：时间｜列：速度</th><th rowspan="2" colspan="2">规格</th></tr>' in rendered
    assert '<tr><td></td></tr><tr><td>5W</td><td>5W</td><td>绿色</td></tr>' in rendered
    assert '<tr><td colspan="3" class="pdg-table-group-heading">后面板接口：</td></tr>' in rendered
    assert '.pdg-value-table .pdg-table-group-heading{text-align:left}' in rendered
    assert "(?<g" not in rendered


def test_table_reserves_short_values_before_distributing_width_to_descriptions():
    key = "A.S.F"
    rows = [
        ["(?<g1>)" + "很长的分组标题" * 20, "(?<g1>)", "(?<g1>)"],
        ["LED", "颜色", "定义"],
        ["电源1,电源2", "绿色", "供电正常"],
        ["网口1", "绿色", "长说明需要在本列内自然换行" * 8],
        ["被复线8", "接线柱", "状态正常"],
    ]
    template = TemplateConfig(sections=[SectionConfig("A.S", "S", primary="A", fields=[FieldConfig(key, "表格")])])
    record = ProductRecord(0, "SKU-1", "", "", "", {}, {}, {key: json.dumps({"type": "table", "rows": rows})})
    with BrowserRenderSession() as session:
        session.render_pages(record, template)
        layout = session.page.locator(".pdg-value-table").evaluate("""table => {
            const widths = [...table.rows[1].cells].map(cell => cell.getBoundingClientRect().width);
            const lines = cell => {
                const range = document.createRange();
                range.selectNodeContents(cell);
                return new Set(Array.from(range.getClientRects(), rect => rect.top)).size;
            };
            return {widths, powerLines: lines(table.rows[2].cells[0]), colorLines: lines(table.rows[2].cells[1]),
                terminalLines: lines(table.rows[4].cells[1]), descriptionLines: lines(table.rows[3].cells[2]),
                fits: table.scrollWidth <= table.clientWidth};
        }""")
    assert layout["powerLines"] == layout["colorLines"] == layout["terminalLines"] == 1, layout
    assert layout["descriptionLines"] > 1
    assert layout["widths"][2] > max(layout["widths"][:2])
    assert layout["fits"]


@pytest.mark.parametrize(("rows", "reason", "coords"), [
    ([["(?<g1>)A", ""]], "只有一个位置", "R1C1"),
    ([["(?<g1>)A", ""], ["", "(?<g1>)"]], "未完整覆盖矩形", "R1C1、R2C2"),
    ([["(?<g1>)A", "(?<g1>)B"]], "覆盖位置带有正文", "R1C1、R1C2"),
])
def test_invalid_table_group_reports_field_coordinates_and_preserves_source(rows, reason, coords):
    raw = json.dumps({"type": "table", "rows": rows}, ensure_ascii=False)
    source = {"records": [{"sku": "SKU-1", "source_values": {"A.S.F": raw}}]}
    records, _, errors = _resolve_records(object(), source)

    assert records[0]["source_values"]["A.S.F"] == raw
    assert errors == [{"sku": "SKU-1", "field": "A.S.F",
                       "reason": f"表格「A.S.F」合并组 g1 {reason}（{coords}）", "value": raw}]


@pytest.mark.parametrize("value", ["完整参数值", '{"type":"table","rows":[["频率","功率"],["100","8.62"]]}'])
def test_same_named_parameter_displays_value_below_secondary_without_label(value):
    from html.parser import HTMLParser

    class Fields(HTMLParser):
        def __init__(self):
            super().__init__()
            self.labels = []
            self.rows = []

        def handle_starttag(self, tag, attrs):
            attrs = dict(attrs)
            if attrs.get("data-layout-kind") == "label":
                self.labels.append(attrs["data-layout-key"])
            if attrs.get("data-layout-kind") == "field":
                self.rows.append(attrs)

    values = {"技术参数.性能参数.性能参数": value, "技术参数.性能参数.尺寸": "10mm"}
    original_values = dict(values)
    template = reconcile_template(default_template(), list(values))
    record = ProductRecord(0, "SKU", "", "", "", {}, {}, values,
                           source_structure={"技术参数.性能参数.性能参数": False})
    document = PageRenderer().html(record, template)
    parsed = Fields()
    parsed.feed(document.html)

    assert parsed.labels == ["技术参数.性能参数.尺寸"]
    assert "pdg-section-value" in parsed.rows[0]["class"]
    assert "pdg-full-row-field" in parsed.rows[0]["class"]
    assert document.visible_fields == list(values)
    assert values == original_values
    expected_content = "完整参数值" if value == "完整参数值" else "<td>8.62</td>"
    assert expected_content in document.html


def test_default_template_uses_reference_style_full_width_rows():
    template = TemplateConfig(sections=[
        SectionConfig("技术参数.基本信息", "基本信息", primary="技术参数", fields=[
            FieldConfig("技术参数.基本信息.品牌", "品牌"),
            FieldConfig("技术参数.基本信息.名称", "名称"),
        ]),
    ])
    record = ProductRecord(0, "SKU-1", "", "", "", {}, {}, {
        "技术参数.基本信息.品牌": "博扬", "技术参数.基本信息.名称": "全高清光端机",
    })

    rendered = PageRenderer().html(record, template).html

    assert rendered.count("pdg-inline-field pdg-full-row-field") == 2
    assert 'data-compact="false"' in rendered


def test_factory_defaults_match_psd_typography_and_fit_long_labels_in_two_columns():
    template = default_template()
    template = TemplateConfig.from_dict(template.to_dict())
    assert (template.canvas.width, template.canvas.export_scale) == (800, 1)
    assert template.canvas.page_height == 1300
    assert (template.canvas.margin_left, template.canvas.margin_right) == (70, 60)
    assert template.text_base.style.font_family == "Source Han Sans CN"
    assert template.text_base.style.font_size == 20.6
    assert template.text_base.style.font_weight == 700
    assert template.text_base.style.line_height * 20.6 == pytest.approx(45)
    assert template.text_defaults.title.style["font_size"] == 46
    assert template.text_defaults.section.style["font_size"] == 24.4
    assert template.text_defaults.section.style["color"] == "#007ECE"
    assert template.text_defaults.label.prefix.mode == "none"
    entries = [("SMA公外壳材质", "不锈钢钝化"), ("内导体材质", "铍铜镀金"), ("主要功能", "很长的内容" * 25)]
    section = SectionConfig("技术参数.连接器", "连接器", primary="技术参数")
    section.fields = [FieldConfig(f"{section.key}.{name}", name, order=i) for i, (name, _) in enumerate(entries)]
    template.sections = [section]
    record = ProductRecord(0, "PSD", "", "", "", {}, {}, {
        item.key: value for item, (_, value) in zip(section.fields, entries)
    })
    with BrowserRenderSession() as session:
        rendered = session.render_pages(record, template)[0]
        assert session.page.evaluate("[...document.fonts].some(font => font.family === 'Source Han Sans CN' && font.weight === '700' && font.status === 'loaded')")
    rows = [box for box in rendered.result.boxes if box.kind == "field"]
    assert rows[0].y == rows[1].y
    assert (rows[0].x, rows[1].x) == (70, 405)
    assert rows[2].y > rows[0].y and rows[2].width == 670
    assert "text-prefix" not in rendered.html
    assert "data:font/otf;base64," in rendered.html
    assert "format('opentype');font-weight:700" in rendered.html


def test_preferred_order_wins_and_v1_field_style_survives_v3_reconcile():
    legacy = TemplateConfig.from_dict({
        "schema_version": 1,
        "title": "技术参数",
        "sections": [{
            "key": "接口参数", "title": "接口参数", "order": 0,
            "fields": [{"key": "接口", "label": "接口", "order": 0, "visible": False}],
        }],
    })
    paths = {"规格.接口参数.接口", "规格.接口参数.速率"}
    ordered = _ordered_paths(paths, ["规格.接口参数.速率", "规格.接口参数.接口"])
    converted = reconcile_template(legacy, ["规格.接口参数.速率", "规格.接口参数.接口"])

    assert ordered == ["规格.接口参数.速率", "规格.接口参数.接口"]
    assert converted.schema_version == 3
    assert converted.sections[0].fields[1].visible is False


def test_category_order_is_versioned_and_keeps_unseen_group_fields(monkeypatch):
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    db = sessionmaker(bind=engine)()
    global_paths = ["参数.A.a1", "参数.A.a2", "参数.B.b1", "参数.B.b2", "参数.C.c1"]
    monkeypatch.setattr(
        "features.product_detail.product_detail_service.global_field_order",
        lambda _db: {"version": 8, "selected_paths": global_paths},
    )

    saved = save_category_order(
        db, "视频", "HDMI", ["参数.B.b1", "参数.A.a2", "参数.A.a1"],
        expected_version=0, expected_global_order_version=8,
    )

    assert saved["version"] == 1
    assert saved["paths"] == ["参数.B.b1", "参数.B.b2", "参数.A.a2", "参数.A.a1", "参数.C.c1"]
    saved_again = save_category_order(
        db, "视频", "HDMI", ["参数.C.c1"], expected_version=1, expected_global_order_version=8,
    )
    assert saved_again["paths"] == saved["paths"]
    assert load_category_order(db, "视频", "HDMI", ["参数.B.b1", "参数.A.a2"])["paths"] == ["参数.B.b1", "参数.A.a2"]
    with pytest.raises(ValueError, match="已被更新"):
        save_category_order(db, "视频", "HDMI", ["参数.A.a1"], expected_version=1, expected_global_order_version=8)

    assert load_category_order(db, "视频", "其他", global_paths)["paths"] == global_paths


def test_global_and_category_templates_version_independently():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    db = sessionmaker(bind=engine)()
    template = TemplateConfig().to_dict()

    global_saved = save_template(db, template, expected_version=0)
    category_saved = save_template(db, template, scope="category", major="交换机", minor="工业", expected_version=0)
    global_updated = save_template(db, template, expected_version=global_saved["version"])

    assert (global_saved["version"], category_saved["version"], global_updated["version"]) == (1, 1, 2)
    with pytest.raises(ValueError, match="刷新"):
        save_template(db, template, expected_version=1)


def test_template_save_preserves_fields_missing_from_current_category_view():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    db = sessionmaker(bind=engine)()
    full = TemplateConfig(sections=[SectionConfig(
        "规格.接口", "接口", primary="规格",
        fields=[FieldConfig("规格.接口.A", "A"), FieldConfig("规格.接口.B", "B")],
    )]).to_dict()
    save_template(db, full, expected_version=0)
    category_initial = load_template(db, "category", "视频", "HDMI")
    assert len(category_initial["template"]["sections"][0]["fields"]) == 2

    partial = TemplateConfig.from_dict(category_initial["template"])
    partial.sections[0].fields = partial.sections[0].fields[:1]
    saved = save_template(db, partial.to_dict(), scope="category", major="视频", minor="HDMI", expected_version=0)

    assert [field["key"] for field in saved["template"]["sections"][0]["fields"]] == ["规格.接口.A", "规格.接口.B"]


def test_template_reset_restores_defaults_preserves_content_and_is_scope_isolated():
    from features.product_detail.models import ContentConfig

    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    db = sessionmaker(bind=engine)()
    template = TemplateConfig(sections=[SectionConfig(
        "规格.接口", "接口", primary="规格", fields=[
            FieldConfig("规格.接口.A", "A", order=1, label_override=TextOverride(style={"color": "#ff0000"})),
            FieldConfig("规格.接口.B", "B", order=0, visible=False, content=ContentConfig(mode="image", asset_id="kept-image")),
        ],
    )])
    template.canvas.width = 800
    template.custom_css = "h1 {color:red}"
    save_template(db, template.to_dict(), expected_version=0)
    save_template(db, template.to_dict(), scope="category", major="视频", minor="HDMI", expected_version=0)
    partial = TemplateConfig.from_dict(template.to_dict())
    partial.sections[0].fields = partial.sections[0].fields[:1]
    reset = save_template(db, partial.to_dict(), scope="category", major="视频", minor="HDMI", expected_version=1, reset_styles=True)
    restored = TemplateConfig.from_dict(reset["template"])

    assert reset["version"] == 2
    assert restored.canvas == default_template().canvas and restored.custom_css == default_template().custom_css
    assert [item.key for item in restored.sections[0].fields] == ["规格.接口.A", "规格.接口.B"]
    assert [item.order for item in restored.sections[0].fields] == [1, 0]
    assert restored.sections[0].fields[0].label_override.style == {}
    assert restored.sections[0].fields[1].content.asset_id == "kept-image"
    assert restored.sections[0].fields[1].visible is False
    assert load_template(db)["template"]["canvas"]["width"] == 800
    with pytest.raises(ValueError, match="刷新"):
        save_template(db, partial.to_dict(), scope="category", major="视频", minor="HDMI", expected_version=1, reset_styles=True)


def test_product_detail_editor_draft_is_durable_and_normalized():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    db = sessionmaker(bind=engine)()
    template = TemplateConfig(sections=[
        SectionConfig("技术参数.基本信息", "基本信息", primary="技术参数", fields=[
            FieldConfig("技术参数.基本信息.品牌", "品牌")
        ]),
    ]).to_dict()

    first = save_editor_draft(db, {
        "source": {
            "lark_url": " https://example.test/base/token ", "table_id": "table", "view_id": "view",
            "sku_field": "SKU", "template_mode": "category",
        },
        "selected_sku": " SKU-1 ", "selected_field": "技术参数.基本信息.品牌",
        "template": template, "template_scope": "category", "template_version": 3,
    })
    second = save_editor_draft(db, {**first["payload"], "selected_sku": "SKU-2"}, first["task_id"])
    loaded = load_editor_draft(db, first["task_id"])

    assert first["revision"] == 1
    assert second["revision"] == 2
    assert loaded["payload"]["source"]["lark_url"] == "https://example.test/base/token"
    assert loaded["payload"]["source"]["template_mode"] == "category"
    assert loaded["payload"]["selected_sku"] == "SKU-2"
    assert loaded["payload"]["template"]["schema_version"] == 3
    task = db.get(Task, first["task_id"])
    snapshot = db.query(TaskConfigSnapshot).filter(TaskConfigSnapshot.task_id == task.id).one()
    assert task.status == TaskStatus.AWAITING_REVIEW.value
    assert snapshot.task_type == "product_detail_generation"


def test_product_detail_editor_draft_requires_lark_url():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    db = sessionmaker(bind=engine)()

    with pytest.raises(ValueError, match="飞书链接"):
        save_editor_draft(db, {"source": {}})


def test_legacy_editor_draft_becomes_addressable_task():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    db = sessionmaker(bind=engine)()
    payload = {
        "source": {
            "lark_url": "https://example.test/base/token", "table_id": "table", "view_id": "view",
            "sku_field": "SKU", "template_mode": "global",
        },
        "selected_sku": "7272312", "selected_field": "", "template": None,
        "template_scope": "global", "template_version": 0,
    }
    db.add(ProductDetailDraft(workspace_key="default", payload_json=json.dumps(payload, ensure_ascii=False)))
    db.commit()

    claimed = claim_legacy_editor_draft(db)

    assert claimed["task_id"]
    assert claimed["payload"]["selected_sku"] == "7272312"
    assert db.query(ProductDetailDraft).filter(ProductDetailDraft.workspace_key == "default").count() == 0


def test_generation_reuses_editor_task(monkeypatch, tmp_path):
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    db = sessionmaker(bind=engine)()
    draft = save_editor_draft(db, {
        "source": {
            "lark_url": "https://example.test/base/token", "table_id": "table", "view_id": "view",
            "sku_field": "SKU", "template_mode": "global",
        },
    })
    record = {
        "record_id": "rec1", "sku": "SKU-1", "product_name": "", "product_model": "",
        "category": [], "source_values": {}, "values": {},
    }
    monkeypatch.setattr("features.product_detail.product_detail_service._read_records", lambda _db, _request: {})
    monkeypatch.setattr("features.product_detail.product_detail_service._preflight_source", lambda _db, _source, **_kwargs: {
        "valid": True, "records": [record], "mapping_version": 4,
        "global_order_version": 8, "global_order": [], "field_signature": "signature",
    })
    monkeypatch.setattr("features.product_detail.product_detail_service.load_template", lambda *_args, **_kwargs: {
        "version": 2, "template": TemplateConfig().to_dict(),
    })
    monkeypatch.setattr("features.product_detail.product_detail_service.snapshot_path", lambda task_id: tmp_path / f"{task_id}.json")
    record["ordered_paths"] = []

    task = create_generation_task(db, {"task_id": draft["task_id"], "lark_url": "https://example.test/base/token"})

    assert task.id == draft["task_id"]
    assert task.status == TaskStatus.PENDING.value
    assert db.query(Task).count() == 1
    assert len(task.steps) == 4


def test_schema_v3_scopes_override_global_and_divider_spacing():
    template = TemplateConfig(
        sections=[SectionConfig("技术参数.基本信息", "基本信息", primary="技术参数", fields=[
            FieldConfig("技术参数.基本信息.品牌", "品牌", label_override=TextOverride(style={"font_size": 13})),
        ])],
        scope_overrides={
            "技术参数": ScopeOverride(label=TextOverride(style={"color": "#112233"})),
            "技术参数.基本信息": ScopeOverride(
                label=TextOverride(style={"font_weight": 500}),
                divider=DividerOverride(space_before=9, space_after=15),
            ),
        },
    )
    record = ProductRecord(0, "SKU-1", "", "", "", {}, {}, {"技术参数.基本信息.品牌": "博扬"})

    rendered = PageRenderer().html(record, template).html

    assert "font-size:13px;color:#112233;font-weight:500" in rendered
    assert "margin-top:9px;margin-bottom:15px;height:1px" in rendered
    assert 'data-layout-kind="divider"' in rendered


def test_v2_template_migrates_safe_offsets_and_reference_divider_defaults():
    converted = TemplateConfig.from_dict({
        "schema_version": 2,
        "canvas": {"divider_color": "#999999", "divider_width": 2, "divider_style": "dashed"},
        "sections": [{
            "key": "技术参数.基本信息", "title": "基本信息", "primary": "技术参数",
            "fields": [{"key": "技术参数.基本信息.品牌", "label": "品牌", "x_offset": -5, "y_offset": -9, "space_before": 3}],
        }],
    })

    field = converted.sections[0].fields[0]
    assert converted.schema_version == 3
    assert converted.divider_defaults.color == "#999999"
    assert converted.divider_defaults.style == "dashed"
    assert field.x_offset == 0 and field.y_offset == 0
    assert field.row_override.box.get("space_before", 0) == 0


def test_preflight_cache_is_returned_with_task_status(monkeypatch):
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    db = sessionmaker(bind=engine)()
    draft = save_editor_draft(db, {"source": {
        "lark_url": "https://example.test/base/token", "table_id": "table", "view_id": "view",
        "sku_field": "SKU", "template_mode": "global",
    }})
    result = {
        "valid": True, "records": [], "record_count": 0, "ignored_fields": [], "invalid_fields": [],
        "unmapped_fields": [], "errors": [], "mapping_version": 2, "global_order_version": 3, "global_order": [], "field_signature": "signature",
    }
    monkeypatch.setattr("features.product_detail.product_detail_service._read_records", lambda _db, _request: {"records": []})
    monkeypatch.setattr("features.product_detail.product_detail_service._preflight_source", lambda _db, _source, _task_id, **_kwargs: result)

    preflight(db, {**draft["payload"]["source"], "task_id": draft["task_id"]})
    loaded = load_editor_draft(db, draft["task_id"])

    assert loaded["task_status"] == TaskStatus.AWAITING_REVIEW.value
    assert loaded["preflight_cache"]["result"]["mapping_version"] == 2


def test_reference_flow_keeps_divider_and_next_primary_apart():
    template = TemplateConfig(sections=[
        SectionConfig("技术参数.基本信息", "基本信息", primary="技术参数", fields=[
            FieldConfig("技术参数.基本信息.名称", "名称"),
        ]),
        SectionConfig("接口说明.光接口参数", "光接口参数", primary="接口说明", fields=[
            FieldConfig("接口说明.光接口参数.接口", "接口"),
        ]),
    ])
    record = ProductRecord(0, "SKU-1", "", "", "", {}, {}, {
        "技术参数.基本信息.名称": "DVI全高清光端机",
        "接口说明.光接口参数.接口": "FC（圆口）/单纤",
    })

    page = PageRenderer().render(record, template, scale=1)
    boxes = page.result.boxes
    first_divider = next(item for item in boxes if item.kind == "primary-divider" and item.key == "接口说明")
    next_title = next(item for item in boxes if item.kind == "title" and item.key == "接口说明")

    assert next_title.y >= first_divider.y + first_divider.height


def test_primary_divider_moves_with_title_when_page_breaks():
    template = TemplateConfig(sections=[
        SectionConfig("技术参数.基本信息", "基本信息", primary="技术参数", fields=[
            FieldConfig("技术参数.基本信息.名称", "名称")]),
        SectionConfig("接口说明.接口参数", "接口参数", primary="接口说明", order=1, fields=[
            FieldConfig("接口说明.接口参数.接口", "接口")]),
    ])
    template.canvas.page_height = 140
    record = ProductRecord(0, "sku", "", "", "", {}, {}, {
        "技术参数.基本信息.名称": "设备",
        "接口说明.接口参数.接口": "网口",
    })
    pages = PageRenderer().render_pages(record, template)
    page = next(page for page in pages if any(box.kind == "title" and box.key == "接口说明" and box.height
                                               for box in page.result.boxes))
    rule = next(box for box in page.result.boxes if box.kind == "primary-divider" and box.key == "接口说明")
    title = next(box for box in page.result.boxes if box.kind == "title" and box.key == "接口说明" and box.height)
    assert rule.y + rule.height <= title.y


def test_reconcile_template_places_basic_information_first_within_its_primary():
    template = reconcile_template(TemplateConfig(), [
        "接口说明.光接口参数.速率",
        "技术参数.技术参数",
        "技术参数.物理特性.尺寸",
        "技术参数.基本信息.型号",
        "技术参数.基本信息.名称",
        "技术参数.环境适应性.温度",
    ])

    assert [section.key for section in template.sections] == [
        "接口说明.光接口参数", "技术参数.基本信息", "技术参数.技术参数",
        "技术参数.物理特性", "技术参数.环境适应性",
    ]
    assert [field.label for field in template.sections[1].fields] == ["型号", "名称"]


def test_product_name_field_defaults_to_a_full_row():
    template = TemplateConfig()
    reconciled = reconcile_template(template, [
        "技术参数.基本信息.商品名称",
        "技术参数.基本信息.商品型号",
    ])
    fields = {field.label: field for field in reconciled.sections[0].fields}

    assert fields["商品名称"].row_override.content_layout == {"compact": False}
    assert fields["商品型号"].row_override.content_layout == {}


def test_row_min_height_and_compact_alignment_are_rendered():
    template = TemplateConfig.from_dict({
        "schema_version": 3,
        "text_defaults": {
            "row": {
                "box": {"min_height": 36},
                "content_layout": {"compact": True, "justify": "space-between", "align": "bottom"},
            },
        },
        "sections": [{
            "key": "技术参数.基本信息", "title": "基本信息", "primary": "技术参数",
            "fields": [{"key": "技术参数.基本信息.品牌", "label": "品牌"}],
        }],
    })
    record = ProductRecord(0, "SKU-1", "", "", "", {}, {}, {"技术参数.基本信息.品牌": "博扬"})

    rendered = PageRenderer().render(record, template, scale=1)
    field = next(item for item in rendered.result.boxes if item.kind == "field")

    assert field.height >= 36
    assert "--items-justify:space-between;--items-align:flex-end" in rendered.html
    assert "--content-align:flex-end" in rendered.html


def test_compact_grid_limits_fields_per_row_and_snaps_within_columns():
    fields = [FieldConfig(f"技术参数.传输特性.字段{index}", f"字段{index}") for index in range(1, 6)]
    values = {field.key: str(index) for index, field in enumerate(fields, 1)}
    positions = {}
    for snap in ("start", "center", "end"):
        template = TemplateConfig.from_dict({
            "schema_version": 3,
            "text_defaults": {"row": {"content_layout": {
                "compact": True, "max_per_row": 2, "snap": snap,
            }}},
            "sections": [{
                "key": "技术参数.传输特性", "title": "传输特性", "primary": "技术参数",
                "fields": [{"key": field.key, "label": field.label} for field in fields],
            }],
        })
        page = PageRenderer().render(ProductRecord(0, "SKU-1", "", "", "", {}, {}, values), template, scale=1)
        boxes = [box for box in page.result.boxes if box.kind == "field"]
        positions[snap] = boxes[0].x
        assert boxes[0].x == boxes[2].x == boxes[4].x
        assert boxes[1].x == boxes[3].x
        assert len({box.y for box in boxes}) == 3

    assert positions["start"] < positions["center"] < positions["end"]


def test_compact_alignment_does_not_squeeze_long_field_content():
    fields = [FieldConfig(f"接口说明.电源接口参数.{name}", name) for name in ("供电", "AC", "DC", "整机功耗")]
    template = TemplateConfig(sections=[
        SectionConfig("接口说明.电源接口参数", "电源接口参数", primary="接口说明", fields=fields),
    ])
    record = ProductRecord(0, "SKU-1", "", "", "", {}, {}, dict(zip(
        [field.key for field in fields],
        ["采用双电源供电,互为热备份,也可只用单一电源", "220V", "-48V", "<30W"],
    )))
    ordinary = PageRenderer().render(record, template, scale=1)
    ordinary_supply = next(box for box in ordinary.result.boxes if box.kind == "content" and box.key == fields[0].key)
    for snap in ("start", "center", "end"):
        template.text_defaults.row.content_layout.update({"compact": True, "max_per_row": 2, "snap": snap})
        compact = PageRenderer().render(record, template, scale=1)
        supply = next(box for box in compact.result.boxes if box.kind == "content" and box.key == fields[0].key)
        short_fields = [box for box in compact.result.boxes if box.kind == "field" and box.key in {fields[1].key, fields[2].key}]
        assert supply.width == ordinary_supply.width
        assert supply.height == ordinary_supply.height
        assert short_fields[0].y == short_fields[1].y


def test_pagination_keeps_each_secondary_group_atomic_and_crops_last_page():
    sections = [
        SectionConfig(f"技术参数.分组{index}", f"分组{index}", primary="技术参数", fields=[
            FieldConfig(f"技术参数.分组{index}.参数", "参数"),
        ]) for index in range(1, 4)
    ]
    template = TemplateConfig(sections=sections)
    template.canvas.page_height = 150
    template.canvas.margin_top = template.canvas.margin_bottom = 8
    record = ProductRecord(0, "SKU-1", "", "", "", {}, {}, {
        f"技术参数.分组{index}.参数": f"第{index}组参数值" for index in range(1, 4)
    })

    pages = PageRenderer().render_pages(record, template, scale=1)

    assert len(pages) >= 2
    for index in range(1, 4):
        key = f"技术参数.分组{index}"
        containing = [page for page in pages if any(box.kind == "section" and box.key == key for box in page.result.boxes)]
        assert len(containing) == 1
        assert any(box.kind == "divider" and box.key == key for box in containing[0].result.boxes)
    titles = [box for page in pages for box in page.result.boxes if box.kind == "title" and box.height > 0]
    assert len(titles) == 1
    assert all(page.result.height <= template.canvas.page_height for page in pages if not page.result.oversize)
    assert pages[-1].result.height < template.canvas.page_height
    assert ".pdg-page-break" in pages[0].html
    assert "dashed #c4b5fd" in pages[0].html


def test_pagination_is_idempotent_and_preview_guides_are_outside_exported_pages():
    template = TemplateConfig(sections=[
        SectionConfig(f"技术参数.分组{index}", f"分组{index}", primary="技术参数", fields=[
            FieldConfig(f"技术参数.分组{index}.参数", "参数"),
        ]) for index in range(1, 4)
    ])
    template.canvas.page_height = 150
    record = ProductRecord(0, "SKU-1", "", "", "", {}, {}, {
        f"技术参数.分组{index}.参数": f"第{index}组参数值" for index in range(1, 4)
    })
    document = PageRenderer().html(record, template)

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page()
        page.set_content(document.html)
        first_count = page.evaluate("window.__pdgPaginate()")
        first_heights = page.locator("[data-page-index]").evaluate_all(
            "nodes => nodes.map(node => Math.ceil(node.getBoundingClientRect().height))"
        )
        second_count = page.evaluate("window.__pdgPaginate()")
        second_heights = page.locator("[data-page-index]").evaluate_all(
            "nodes => nodes.map(node => Math.ceil(node.getBoundingClientRect().height))"
        )

        assert first_count == second_count
        assert first_heights == second_heights
        assert page.locator(".pdg-page-break").count() == second_count - 1
        assert page.locator(".pdg-page-break").first.evaluate("node => node.getBoundingClientRect().height") == 0
        assert page.locator("[data-page-index] .pdg-page-break").count() == 0
        page.evaluate("document.documentElement.dataset.pdgRenderMode = 'export'")
        assert page.locator(".pdg-page-break").first.evaluate("node => getComputedStyle(node).display") == "none"
        browser.close()


def test_default_canvas_has_no_bottom_whitespace():
    assert TemplateConfig().canvas.margin_bottom == 0


def test_preview_height_uses_rendered_document_instead_of_iframe_viewport():
    source = Path(__file__).parents[2] / "frontend" / "features" / "product-detail" / "generator-page.tsx"

    assert "querySelector('#pdg-document')?.getBoundingClientRect().height" in source.read_text(encoding="utf-8")


def test_pure_english_labels_use_natural_width_while_chinese_labels_keep_four_character_width():
    template = TemplateConfig(sections=[
        SectionConfig("电源参数.电源接口参数", "电源接口参数", primary="电源参数", fields=[
            FieldConfig("电源参数.电源接口参数.AC", "AC"),
            FieldConfig("电源参数.电源接口参数.DC", "DC"),
            FieldConfig("电源参数.电源接口参数.供电", "供电"),
        ]),
    ])
    record = ProductRecord(0, "SKU-1", "", "", "", {}, {}, {
        "电源参数.电源接口参数.AC": "220V",
        "电源参数.电源接口参数.DC": "-48V",
        "电源参数.电源接口参数.供电": "双电源",
    })

    page = PageRenderer().render(record, template, scale=1)
    rendered = page.html

    assert '<span class="field-label-title">AC</span>' in rendered
    assert '<span class="field-label-title">DC</span>' in rendered
    assert '<span class="field-label-title field-label-title-four"><span>供</span><span>电</span></span>' in rendered
    widths = {box.key: box.width for box in page.result.boxes if box.kind == "label"}
    assert widths["电源参数.电源接口参数.AC"] < widths["电源参数.电源接口参数.供电"]
    assert widths["电源参数.电源接口参数.DC"] < widths["电源参数.电源接口参数.供电"]
    assert ".field-label-title-four{display:inline-flex;width:4em;justify-content:space-between}" in rendered
    assert 'class="field-content"' in rendered and "font-weight:700" in rendered


def test_saved_template_without_content_weight_adopts_new_default():
    template = TemplateConfig.from_dict({
        "schema_version": 3,
        "text_defaults": {"content": {"style": {}}},
    })

    assert template.text_defaults.content.style["font_weight"] == 700


@pytest.mark.parametrize("source_width", [400, 800, 1200])
@pytest.mark.parametrize("anchor", ["技术参数", "技术参数.基本信息", "技术参数.基本信息.图", "技术参数.基本信息.空值图"])
def test_record_images_fill_canvas_keep_aspect_and_text_margins(tmp_path, monkeypatch, source_width, anchor):
    from PIL import ImageDraw
    from features.product_detail import renderer, product_detail_service as service
    monkeypatch.setattr(renderer, "match_image_fields", lambda *_: {})
    source = tmp_path / "source.png"
    image = Image.new("RGB", (source_width, 100), "red")
    ImageDraw.Draw(image).rectangle((source_width // 2, 0, source_width - 1, 99), fill="blue")
    image.save(source)
    values = {"技术参数.基本信息.名称": "测试内容", "技术参数.基本信息.图": "保留文字"}
    if anchor.endswith("空值图"):
        values[anchor] = ""
    template = default_template()
    template.canvas.page_height = 0
    template = reconcile_template(template, list(values))
    template.sections[0].x_offset = 12
    template.sections[0].title_box.space_after = 8
    product, effective = service._preview_render_input({"sku": "S", "values": values,
        "attachments": {anchor: [str(source)]}}, template.to_dict(), list(values))
    page = PageRenderer().render(product, effective)
    boxes = [box for box in page.result.boxes if box.key == anchor and box.kind in {"record-image", "field"}]
    box = boxes[-1] if not anchor.endswith("空值图") else boxes[0]
    assert page.image.width == 800
    assert box.x == pytest.approx(0, abs=.1)
    assert box.width == pytest.approx(800, abs=.1)
    assert box.height == pytest.approx(80000 / source_width, abs=.6)
    middle = round(box.y + box.height / 2)
    assert page.image.getpixel((0, middle))[:3] == (255, 0, 0)
    assert page.image.getpixel((799, middle))[:3] == (0, 0, 255)
    name = next(box for box in page.result.boxes if box.kind == "field" and box.key.endswith("名称"))
    assert name.x == pytest.approx(82, abs=.1)
    assert "测试内容" in page.html and "保留文字" in page.html
    assert set(values).issubset(page.result.visible_fields)


def test_parameter_canvas_normalizes_old_width_and_export_scale_without_mutating_template():
    from features.product_detail.product_detail_service import _preview_render_input
    template = default_template().to_dict()
    template["canvas"].update(width=379, export_scale=2)
    _product, effective = _preview_render_input({"sku": "S", "values": {"技术参数.基本信息.名称": "值"}}, template, [])
    assert effective.canvas.width == 800 and effective.canvas.export_scale == 1
    assert effective.canvas.margin_left == 70 and effective.canvas.margin_right == 60
    assert template["canvas"]["width"] == 379 and template["canvas"]["export_scale"] == 2


def test_full_width_images_survive_pagination_without_clipping(tmp_path, monkeypatch):
    from features.product_detail import renderer, product_detail_service as service
    monkeypatch.setattr(renderer, "match_image_fields", lambda *_: {})
    attachments = {}
    for index, width in enumerate((400, 1200)):
        source = tmp_path / f"source-{index}.png"
        Image.new("RGB", (width, width // 4), "red" if index == 0 else "blue").save(source)
        attachments[f"技术参数.分组{index}"] = [str(source)]
    values = {f"技术参数.分组{i}.名称": f"测试{i}" for i in range(2)}
    product, template = service._preview_render_input({"sku": "S", "values": values,
        "attachments": attachments}, default_template().to_dict(), list(values))
    template.canvas.page_height = 0
    with BrowserRenderSession() as session:
        flat = session.render_pages(product, template)[0]
        template.canvas.page_height = 400
        pages = session.render_pages(product, template)
    assert len(pages) > 1 and all(page.image.width == 800 for page in pages)
    joined = Image.new("RGBA", (800, sum(page.image.height for page in pages)))
    y = 0
    for page in pages:
        joined.paste(page.image, (0, y)); y += page.image.height
    assert joined.size == flat.image.size
    assert ImageChops.difference(joined, flat.image).getbbox() is None


def test_paginated_pages_are_lossless_vertical_slices_of_unpaginated_image():
    sections = [
        SectionConfig(f"技术参数.分组{index}", f"分组{index}", primary="技术参数", fields=[
            FieldConfig(f"技术参数.分组{index}.参数", "参数"),
        ]) for index in range(1, 5)
    ]
    record = ProductRecord(0, "SKU-1", "", "", "", {}, {}, {
        f"技术参数.分组{index}.参数": f"第{index}组参数值" for index in range(1, 5)
    })
    long_template = TemplateConfig(sections=sections)
    long_template.canvas.page_height = 0
    long_template.canvas.margin_top = 13
    long_template.canvas.margin_bottom = 17
    paged_template = TemplateConfig.from_dict(long_template.to_dict())
    paged_template.canvas.page_height = 150

    long_page = PageRenderer().render_pages(record, long_template, scale=1)[0]
    pages = PageRenderer().render_pages(record, paged_template, scale=1)
    stitched = Image.new("RGBA", (long_page.image.width, sum(page.image.height for page in pages)))
    offset = 0
    for rendered in pages:
        stitched.paste(rendered.image, (0, offset))
        offset += rendered.image.height

    assert len(pages) > 1
    assert stitched.size == long_page.image.size
    assert ImageChops.difference(stitched, long_page.image).getbbox() is None
    assert "（续）" not in pages[0].html


def test_oversized_secondary_group_expands_its_own_page_and_current_export_uses_preview_template():
    template = TemplateConfig(sections=[
        SectionConfig("技术参数.长内容", "长内容", primary="技术参数", fields=[
            FieldConfig("技术参数.长内容.说明", "说明"),
        ]),
    ])
    template.canvas.page_height = 90
    template.canvas.export_format = "png"
    record_dict = {
        "sku": "SKU-1", "product_model": "MODEL", "product_name": "",
        "values": {"技术参数.长内容.说明": "很长的内容" * 80},
    }
    product = ProductRecord(0, "SKU-1", "", "MODEL", "", {}, {}, record_dict["values"])

    pages = PageRenderer().render_pages(product, template, scale=1)
    content, filename, media_type = export_preview(record_dict, template.to_dict(), [])

    assert len(pages) == 1 and pages[0].result.height > template.canvas.page_height
    assert filename == "SKU-1_MODEL.png"
    assert media_type == "image/png"
    assert content.startswith(b"\x89PNG\r\n\x1a\n")


def test_current_sku_paginated_export_returns_only_that_sku_zip():
    template = TemplateConfig(sections=[
        SectionConfig(f"技术参数.分组{index}", f"分组{index}", primary="技术参数", fields=[
            FieldConfig(f"技术参数.分组{index}.参数", "参数"),
        ]) for index in range(1, 4)
    ])
    template.canvas.page_height = 150
    template.canvas.export_format = "png"
    record = {
        "sku": "SKU-2", "product_model": "BY-2", "product_name": "",
        "values": {f"技术参数.分组{index}.参数": f"值{index}" for index in range(1, 4)},
    }

    content, filename, media_type = export_preview(record, template.to_dict(), [])

    assert filename == "SKU-2_BY-2.zip" and media_type == "application/zip"
    with zipfile.ZipFile(io.BytesIO(content)) as archive:
        names = archive.namelist()
        assert len(names) >= 2
        assert names == [f"SKU-2_BY-2_{index:02d}.png" for index in range(1, len(names) + 1)]
        assert all(archive.read(name).startswith(b"\x89PNG\r\n\x1a\n") for name in names)


def test_interface_heading_rule_only_between_adjacent_visible_levels():
    path = "接口说明.接口说明"
    field = path + ".接口"
    next_field = "接口说明.光接口参数.光口"
    template = TemplateConfig(sections=[
        SectionConfig(path, "接口说明", primary="接口说明", fields=[FieldConfig(field, "接口")]),
        SectionConfig("接口说明.光接口参数", "光接口参数", primary="接口说明", order=1,
                      fields=[FieldConfig(next_field, "光口")]),
    ])
    record = ProductRecord(0, "sku", "", "", "", {}, {}, {field: "网口", next_field: "FC"})
    renderer = PageRenderer()
    boxes = renderer.render(record, template).result.boxes
    rules = [box for box in boxes if box.kind == "heading-divider"]
    assert len(rules) == 1 and rules[0].key == path
    title = next(box for box in boxes if box.kind == "title" and box.height > 0)
    secondary = next(box for box in boxes if box.kind == "section-title" and box.key == path)
    assert rules[0].y - title.y - title.height == pytest.approx(29, abs=1)
    assert secondary.y - rules[0].y - rules[0].height == pytest.approx(30, abs=1)
    template.divider_defaults.color = "#113355"
    template.divider_defaults.width = 2
    template.divider_defaults.style = "dashed"
    template.divider_defaults.space_before = 17
    template.divider_defaults.space_after = 21
    markup = renderer.html(record, template, embed_builtin_fonts=False).html
    assert markup.count("margin-top:17px;margin-bottom:21px;height:2px;border-top:2px dashed #113355") == 4
    template.divider_defaults.visible = False
    assert 'class="divider"' not in renderer.html(record, template, embed_builtin_fonts=False).html
    template.divider_defaults.visible = True
    record.source_structure[path] = False
    assert "heading-divider" not in renderer.html(record, template, embed_builtin_fonts=False).html


@pytest.mark.parametrize("from_attachment", [False, True])
def test_tinted_image_band_rules_align_with_regular_dividers(tmp_path, from_attachment):
    from features.product_detail.models import ImageBand
    from features.product_detail.product_detail_service import _preview_render_input

    image = tmp_path / "interface.png"
    Image.new("RGB", (800, 120), "#f4f8fb" if from_attachment else "white").save(image)
    anchor = "接口说明.接口图"
    values = {"接口说明.光接口参数.光口": "FC"}
    record, template = _preview_render_input({"sku": "sku", "values": values,
        "attachments": {anchor: [str(image)]}}, default_template().to_dict(), list(values))
    if not from_attachment:
        record.image_bands[anchor] = ImageBand("#f4f8fb", (.1, .8, "#888888"),
                                              (.1, .8, "#888888"), .02, .02, False)
    template.canvas.margin_left = 35
    template.canvas.margin_right = 55
    template.divider_defaults.color = "#123456"
    template.divider_defaults.width = 2
    template.divider_defaults.style = "dashed"
    template.divider_defaults.space_after = 37
    template.custom_css = '.divider[data-layout-kind="heading-divider"] { margin-bottom: 30px !important; }'
    result = PageRenderer().render(record, template).result
    lower_kind = "divider" if from_attachment else "band-divider"
    bands = [box for box in result.boxes if box.kind == lower_kind and box.key == anchor]
    regular = [box for box in result.boxes if box.kind == "divider" and box.key != anchor]
    upper_rules = [box for box in result.boxes if box.kind == "heading-divider"]
    assert len(upper_rules) == len(bands) == 1 and regular
    upper, lower = upper_rules[0], bands[0]
    for line in (upper, lower):
        assert line.x == pytest.approx(regular[0].x, abs=1)
        assert line.width == pytest.approx(regular[0].width, abs=1)
    next_section = next(box for box in result.boxes if box.kind == "section-title"
                        and box.key == "接口说明.光接口参数")
    band_title = next(box for box in result.boxes if box.kind == "section-title" and box.key == anchor)
    assert band_title.y - upper.y - upper.height == pytest.approx(30, abs=1)
    assert band_title.y + band_title.height < lower.y
    assert next_section.y - lower.y - lower.height >= 37
    markup = PageRenderer().html(record, template, embed_builtin_fonts=False).html
    assert ("data-interface-background=\"#f4f8fb\"" if from_attachment else "background:#f4f8fb") in markup
    assert markup.count("border-top:2px dashed #123456") >= 3


def test_interface_screenshot_background_extends_from_primary_rule_to_last_page(tmp_path, monkeypatch):
    from features.product_detail import renderer, product_detail_service as service

    monkeypatch.setattr(renderer, "match_image_fields", lambda *_: {})
    image = tmp_path / "interface.png"
    Image.new("RGB", (800, 100), "#f4f5f5").save(image)
    values = {"技术参数.基本信息.名称": "设备", "接口说明.光口.参数": "FC",
              "接口说明.电口.参数": "RJ45"}
    record, template = service._preview_render_input({"sku": "S", "values": values,
        "attachments": {"接口说明.接口说明": [str(image)]}}, default_template().to_dict(), list(values))
    template.canvas.page_height = 500
    pages = PageRenderer().render_pages(record, template)
    assert len(pages) > 1
    rule_page = next(page for page in pages if any(box.kind == "primary-divider" and box.key == "接口说明"
                                                  for box in page.result.boxes))
    rule = next(box for box in rule_page.result.boxes if box.kind == "primary-divider" and box.key == "接口说明")
    assert rule_page.image.getpixel((0, int(rule.y - 2)))[:3] == (255, 255, 255)
    assert rule_page.image.getpixel((0, int(rule.y + 2)))[:3] == (244, 245, 245)
    assert pages[-1].image.getpixel((0, pages[-1].image.height - 1))[:3] == (244, 245, 245)


@pytest.mark.parametrize("has_field,colors,expected", [
    (False, ("#f4f5f5", "#f5f5f5"), True),
    (True, ("#f4f5f5", "#f5f5f5"), False),
    (False, ("#f4f5f5", "#e4e5e5"), False),
    (False, ("white", "white"), False),
])
def test_image_only_primary_background(tmp_path, monkeypatch, has_field, colors, expected):
    from features.product_detail import renderer, product_detail_service as service

    monkeypatch.setattr(renderer, "match_image_fields", lambda *_: {})
    paths = []
    for i, color in enumerate(colors):
        path = tmp_path / f"{i}.png"
        Image.new("RGB", (800, 100), color).save(path)
        paths.append(str(path))
    values = {"连接示意图.参数.名称": "测试"} if has_field else {}
    record, template = service._preview_render_input(
        {"sku": "S", "values": values, "attachments": {"连接示意图": paths}},
        default_template().to_dict(), list(values))
    markup = PageRenderer().html(record, template, embed_builtin_fonts=False).html
    assert ('data-image-only-background=' in markup) is expected
    if expected:
        page = PageRenderer().render(record, template)
        title = next(box for box in page.result.boxes if box.kind == "title" and box.key == "连接示意图")
        assert page.image.getpixel((0, int(title.y + title.height / 2)))[:3] == (244, 245, 245)
        divider = next(box for box in page.result.boxes if box.kind == "primary-divider" and box.key == "连接示意图")
        assert page.image.getpixel((0, int(divider.y - 3)))[:3] == (255, 255, 255)
        assert page.image.getpixel((0, int(divider.y + 2)))[:3] == (244, 245, 245)


@pytest.mark.parametrize("background,main_png,expected", [
    ("#f8f9fb", False, (248, 249, 251)),
    ("#b4e1fc", False, (180, 225, 252)),
    ("#164266", False, (22, 66, 102)),
    ("white", False, (255, 255, 255)),
    ("#f8f9fb", True, (255, 255, 255)),
])
def test_technical_screenshot_background_fills_all_pages(tmp_path, monkeypatch, background, main_png, expected):
    from features.product_detail import renderer, product_detail_service as service

    monkeypatch.setattr(renderer, "match_image_fields", lambda *_: {})
    screenshot = tmp_path / "technical.png"
    Image.new("RGB", (750, 123), background).save(screenshot)
    values = {"技术参数.基本信息.名称": "型号名称", "技术参数.物理特性.尺寸": "80mm",
              "接口说明.接口参数.名称": "光口"}
    path = str(screenshot)
    record, template = service._preview_render_input({
        "sku": "S", "values": values, "attachments": {"技术参数": [path]},
    }, default_template().to_dict(), list(values))
    record.device_crop_paths = {path}
    record.image_captions = {path: ["备注：以实物为准"]}
    if main_png:
        record.main_png_paths = {path}
    template.canvas.page_height = 160
    pages = PageRenderer().render_pages(record, template)
    assert len(pages) > 1
    assert any(box.kind == "section-title" and box.key == "技术参数.基本信息"
               for box in pages[0].result.boxes)
    assert any(box.kind == "title" and box.key == "接口说明" for box in pages[-1].result.boxes)
    for page in pages:
        for x in (0, page.image.width - 1):
            for y in (0, page.image.height - 1):
                assert page.image.getpixel((x, y))[:3] == expected
