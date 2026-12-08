import json
from pathlib import Path

import pytest
from PIL import Image, ImageDraw

from features.product_detail.visual_attachment_service import _horizontal_rule_y, resolve_visual_anchor


def test_bare_dimension_at_device_edge_preserves_thin_diagonal():
    from features.product_detail.visual_attachment_service import OcrLine, _include_dimension_marks

    image = Image.new('RGB', (400, 275), 'white')
    draw = ImageDraw.Draw(image)
    draw.rectangle((100, 70, 249, 169), fill='#333333')
    draw.line((105, 148, 80, 198), fill='black')
    draw.rectangle((113, 172, 152, 180), fill='#333333')
    draw.rectangle((150, 207, 209, 215), fill='#333333')
    box = (100, 70, 250, 170)
    mark = OcrLine('82mm', (110, 155, 155, 182), .99)
    body = OcrLine('产品尺寸：117×82×27mm', (148, 205, 212, 218), .99)

    assert _include_dimension_marks(image, box, [body], (40, 250)) == box
    assert _include_dimension_marks(image, box, [mark, body], (40, 250)) == (80, 70, 250, 199)


def test_visual_anchor_only_matches_primary_and_secondary_titles():
    paths = ["技术参数.基本信息.名称", "技术参数.物理特性.尺寸", "接口说明.光接口参数.光接口"]
    rules = [
        {"source_path": "产品规格信息.产品概述.产品名称", "target_path": paths[0]},
        {"source_path": "产品规格信息.物理参数.外形尺寸", "target_path": paths[1]},
        {"source_path": "产品规格信息.光接口参数.光接口", "target_path": paths[2]},
    ]
    assert resolve_visual_anchor("接口说明", paths, rules) == "接口说明"
    assert resolve_visual_anchor("技术参数", paths, rules) == "技术参数"
    assert resolve_visual_anchor("产品概述", paths, rules) == "技术参数.基本信息"
    assert resolve_visual_anchor("外形尺寸", paths, rules) == ""
    assert resolve_visual_anchor("尺寸", paths, rules) == ""
    assert resolve_visual_anchor("产品规格信息", paths, rules) == ""
    assert resolve_visual_anchor("产品规格信息", paths, rules, "产品概述") == "技术参数"
    ordered = [{**r, "source_position": str(i)} for i, r in enumerate(rules)]
    assert resolve_visual_anchor("产品规格信息", paths, ordered) == "技术参数"
    conflicts = [
        {"source_path": "原图.尺寸.大小", "target_path": "技术参数.尺寸.长"},
        {"source_path": "原图.尺寸.大小", "target_path": "技术参数.尺寸.宽"},
    ]
    assert resolve_visual_anchor("大小", ["技术参数.尺寸.长", "技术参数.尺寸.宽"], conflicts) == ""


@pytest.mark.parametrize("targets, expected_section", [
    (["技术参数.基本信息.产品规格", "技术参数.结构参数.外护套", "技术参数.光纤特性.纤芯"], "结构参数"),
    (["技术参数.基本信息.产品规格", "技术参数.光纤特性.外护套", "技术参数.光纤特性.纤芯"], "结构参数"),
    (["技术参数.改名二级.产品规格", "技术参数.改名二级.外护套", "技术参数.改名二级.纤芯"], "改名二级"),
    (["其他参数.结构参数.产品规格", "技术参数.结构参数.外护套", "技术参数.光纤特性.纤芯"], "结构参数"),
])
@pytest.mark.parametrize("secondary", [True, False])
def test_automatic_image_maps_nearest_secondary_only_when_its_target_is_unique(
    tmp_path, monkeypatch, targets, expected_section, secondary,
):
    from features.product_detail import visual_attachment_service as visual

    names = ["产品规格", "外护套", "纤芯类型"]
    rules = [{"source_path": f"产品规格信息.结构参数.{name}", "target_path": target,
              "source_position": str(11 + index)} for index, (name, target) in enumerate(zip(names, targets))]
    lines = [OcrLine("产品规格信息", (200, 20, 600, 55))]
    if secondary:
        lines.append(OcrLine("结构参数", (20, 70, 220, 105)))
    # 自动裁图按二级汇总目标，不能调用可能按单个字段排序择优的人工推荐。
    def unexpected_mapping(*args, **kwargs):
        raise AssertionError("automatic image placement must not resolve parameter mappings")
    monkeypatch.setattr(visual, "resolve_visual_anchor", unexpected_mapping)
    crops = build_visual_crops(
        _source(tmp_path), targets,
        [{"label": "image", "score": .95, "coordinate": [80, 120, 720, 240]}],
        lines, tmp_path / "crops", rules,
    )
    assert len(crops) == 1
    assert crops[0].anchor_path == (f"技术参数.{expected_section}" if secondary else "技术参数")
    assert crops[0].start_text == ("结构参数" if secondary else "产品规格信息")
    assert crops[0].source_box[:2] == (0, 105 if secondary else 55)
    assert crops[0].mapping_source == "nearest_heading"


@pytest.mark.parametrize("background, band, inset, has_graphic, expected_top", [
    ("white", "#f7f7f7", 0, False, 112),
    ("#e4f1fa", "#c8d8e6", 30, False, 112),
    ("#e4f1fa", "#e4f1fa", 0, False, 100),
    ("white", "#f7f7f7", 0, True, 100),
])
def test_secondary_image_crop_starts_at_background_after_heading_band(
    tmp_path, background, band, inset, has_graphic, expected_top,
):
    image = Image.new("RGB", (400, 280), background)
    draw = ImageDraw.Draw(image)
    draw.rectangle((inset, 67, 399 - inset, 111), fill=band)
    # 模拟 OCR 漏掉标题笔画下沿，仍应去掉完整色带。
    draw.rectangle((100, 79, 290, 104), fill="#303030")
    if has_graphic:
        draw.rectangle((300, 104, 380, 158), fill="#537598")
    draw.rectangle((55, 140, 345, 195), fill="#8090ae")
    source = tmp_path / "source.png"
    image.save(source)
    path = "技术参数.内部结构.外护套"
    [crop] = build_visual_crops(
        source, [path], [{"label": "image", "coordinate": [55, 140, 346, 196], "score": .98}],
        [OcrLine("技术参数", (100, 12, 300, 36)), OcrLine("内部结构", (99, 77, 290, 100)),
         OcrLine("外护套：聚乙烯", (50, 220, 190, 238))], tmp_path / "crops",
        field_values={path: "聚乙烯"},
    )
    assert crop.anchor_path == "技术参数.内部结构"
    assert crop.source_box == (0, expected_top, 400, 220)
    with Image.open(crop.crop_path) as screenshot:
        assert screenshot.tobytes() == image.crop(crop.source_box).tobytes()


@pytest.mark.parametrize('background, title_edge', [('#eeeeee', 24), ('white', 19), ('#476e92', 24)])
def test_configured_image_paths_split_combined_box_and_keep_exact_target(tmp_path, background, title_edge):
    from types import SimpleNamespace
    from features.product_detail.visual_attachment_service import OcrLine, VisualAttachmentExtractor

    image = Image.new('RGB', (400, 505), 'white')
    draw = ImageDraw.Draw(image)
    headings = [('原一级', 20), ('原二级', 125), ('原参数名称', 230), ('安装方式', 335)]
    lines = []
    for label, top in headings:
        draw.rectangle((30, top, 369, top + 23), fill=background)
        draw.rectangle((40, top + 5, 125, top + 18), fill='#303030')
        draw.rectangle((60, top + 37, 340, top + 89), fill='#689acd')
        lines.append(OcrLine(label, (40, top + 5, 126, top + 19), .99))
    lines.append(OcrLine('安装方式', (80, 65, 120, 78), .99))
    source = tmp_path / 'source.png'
    image.save(source)
    target_parameter = '接口说明.接线.端子'
    rules = [
        {'kind': 'primary', 'source': '原一级', 'target': '应用示意'},
        {'kind': 'section', 'source': '原一级.原二级', 'target': '接口说明.线路图'},
        {'kind': 'parameter', 'source': '原一级.原二级.原参数名称', 'target': target_parameter},
        {'kind': 'secondary', 'source': '安装方式', 'target': '接口说明.安装方式'},
    ]
    detections = [{'label': 'image', 'coordinate': [30, 56, 370, 426]}]
    extractor = VisualAttachmentExtractor.__new__(VisualAttachmentExtractor)
    extractor.layout = SimpleNamespace(predict=lambda *_args, **_kwargs: [SimpleNamespace(json={'boxes': detections})])
    extractor._read_ocr = lambda _: (lines, True)
    manifest = extractor.extract(source, [target_parameter], tmp_path / 'crops', image_rules=rules)
    crops = manifest['crops']
    assert [crop['anchor_path'] for crop in crops] == [rule['target'] for rule in rules]
    assert [crop['source_box'][1] for crop in crops] == [top + title_edge for _, top in headings]
    assert all(crop['mapping_source'] == 'minor_image_rule' for crop in crops)


@pytest.mark.parametrize('figure_top', [193, 270])
@pytest.mark.parametrize('prior_heading, target_has_text', [(False, False), (True, False), (False, True)])
def test_global_image_path_accepts_isolated_heading_without_gray_band(tmp_path, figure_top, prior_heading, target_has_text):
    from features.product_detail.visual_attachment_service import OcrLine, build_visual_crops

    image = Image.new("RGB", (800, 500), "white")
    draw = ImageDraw.Draw(image)
    draw.rectangle((61, 205, 150, 231), fill="#006494")
    draw.rectangle((58, 270, 751, 420), fill="#8090ae")
    source = tmp_path / "source.png"
    image.save(source)
    brand = "技术参数.基本信息.品牌"
    values = {brand: "博扬"}
    if target_has_text:
        values["技术参数.商品图.规格"] = "规格值"
    mappings = [{"source_path": "技术参数.产品尺寸图(mm).品牌", "target_path": brand},
                {"source_path": "技术参数.原基本信息.品牌", "target_path": brand}]
    lines = [OcrLine("技术参数", (260, 45, 536, 118)), OcrLine("产品尺寸图(mm)", (54, 197, 303, 237)),
             OcrLine("基本信息", (45, 460, 152, 488))]
    if prior_heading:
        lines.append(OcrLine("原基本信息", (45, 145, 165, 172)))
    [crop] = build_visual_crops(source, values,
        [{"label": "image", "coordinate": [56, figure_top, 753, 430], "score": .98}],
        lines, tmp_path / "crops", mappings, field_values=values,
        image_rules=[{"kind": "secondary", "source": "产品尺寸图(mm)", "target": "技术参数.商品图", "scope": "global"}])
    assert crop.anchor_path == "技术参数.商品图"
    assert crop.mapping_source == "global_image_rule"
    assert crop.source_box == (0, 237, 800, 460)
    assert crop.source_leading_image == (not prior_heading and not target_has_text)


def test_technical_image_sections_split_device_and_captions(tmp_path):
    from features.product_detail.visual_attachment_service import build_visual_crops, OcrLine

    image = Image.new('RGB', (400, 400), 'white')
    draw = ImageDraw.Draw(image)
    lines = [OcrLine('技术参数', (100, 10, 300, 35)),
             OcrLine('产品图(mm)', (40, 54, 150, 66)),
             OcrLine('线稿图', (40, 204, 150, 216)),
             OcrLine('备注：仅供参考', (100, 318, 300, 332)),
             OcrLine('产品概述', (40, 360, 150, 380))]
    for top in (50, 200):
        draw.rectangle((30, top, 370, top + 20), fill='#eeeeee')
    for left, top, right, bottom in [(40, 90, 360, 160), (40, 235, 360, 300), lines[3].bbox]:
        draw.rectangle((left, top, right - 1, bottom - 1), fill='#303030')
    source = tmp_path / 'source.png'
    image.save(source)
    rules = [{'kind': 'secondary', 'source': title, 'target': '技术参数.' + title}
             for title in ('产品图(mm)', '线稿图')]
    crops = build_visual_crops(source, ['技术参数.基本信息.品牌'], [
        {'label': 'image', 'score': .95, 'coordinate': box}
        for box in [(40, 90, 360, 160), (40, 235, 360, 300)]
    ], lines, tmp_path / 'crops', image_rules=rules, detach_captions=True)
    assert [crop.anchor_path for crop in crops] == [rule['target'] for rule in rules]
    assert crops[0].stop_text == '线稿图' and crops[1].stop_text == '产品概述'
    assert crops[0].source_box[3] <= crops[1].source_box[1]
    for crop in crops:
        assert crop.device_box and crop.caption_split_safe
        assert crop.source_box[1] <= crop.device_box[1] < crop.device_box[3] <= crop.source_box[3]
        with Image.open(crop.device_crop) as device:
            assert device.size == (400, crop.device_box[3] - crop.device_box[1])
    assert not crops[0].captions
    assert [line['text'] for line in crops[1].captions] == ['备注：仅供参考']


@pytest.mark.parametrize('title', ['产品图(mm)', '产品图'])
@pytest.mark.parametrize('missing', ['product', 'line', 'both', 'neither'])
def test_configured_image_titles_retry_only_their_missing_picture(tmp_path, title, missing):
    from types import SimpleNamespace
    from features.product_detail.visual_attachment_service import OcrLine, VisualAttachmentExtractor

    image = Image.new('RGB', (400, 560), 'white')
    draw = ImageDraw.Draw(image)
    for y in (80, 280):
        draw.rectangle((30, y, 370, y + 24), fill='#eeeeee')
    boxes = {'product': [50, 130, 350, 240], 'line': [50, 330, 350, 420]}
    for left, top, right, bottom in boxes.values():
        draw.rectangle((left, top, right - 1, bottom - 1), fill='#3355aa')
    source = tmp_path / 'source.png'
    image.save(source)
    initial = [{'label': 'image', 'score': .95, 'coordinate': box} for name, box in boxes.items()
               if missing == 'neither' or missing not in ('both', name)]
    retry_sizes = []

    class Layout:
        def predict(self, path, **_kwargs):
            if 'retry-region' in str(path):
                with Image.open(path) as crop:
                    retry_sizes.append(crop.size)
                    box = [50, 25, 350, 135 if crop.height == 175 else 115]
                found = [{'label': 'image', 'score': .95, 'coordinate': box}]
            else:
                found = initial
            return [SimpleNamespace(json={'boxes': found})]

    lines = [OcrLine('技术参数', (130, 20, 270, 50)), OcrLine(title, (40, 85, 180, 100)),
             OcrLine('线稿图', (40, 285, 150, 300)), OcrLine('产品概述', (40, 470, 150, 495)),
             OcrLine('品牌：博扬', (40, 520, 150, 540))]
    rules = [{'kind': 'secondary', 'source': title, 'target': '技术参数.产品图(mm)'},
             {'kind': 'secondary', 'source': '线稿图', 'target': '技术参数.线稿图'}]
    extractor = VisualAttachmentExtractor.__new__(VisualAttachmentExtractor)
    extractor.layout = Layout()
    extractor._read_ocr = lambda _: (lines, True)
    result = extractor.extract(source, ['技术参数.基本信息.品牌'], tmp_path / 'crops', image_rules=iter(rules))
    expected = {'product': [(400, 175)], 'line': [(400, 165)],
                'both': [(400, 175), (400, 165)], 'neither': []}[missing]
    assert retry_sizes == expected
    assert [crop['anchor_path'] for crop in result['crops']] == ['技术参数.产品图(mm)', '技术参数.线稿图']
    assert result['crops'][0]['source_box'] == (0, 105, 400, 280)
    assert result['crops'][1]['source_box'] == (0, 305, 400, 470)
    assert result['crops'][1]['stop_text'] == '产品概述'
    assert not result['uncovered_images'] and result['detection_status'] == 'detected'


@pytest.mark.parametrize('confidence', [.99, .8])
def test_configured_last_picture_retries_to_image_end_with_qualified_title(tmp_path, confidence):
    from types import SimpleNamespace
    from features.product_detail.visual_attachment_service import OcrLine, VisualAttachmentExtractor

    image = Image.new('RGB', (400, 260), 'white')
    source = tmp_path / 'source.png'
    image.save(source)
    calls = []

    class Layout:
        def predict(self, path, **_kwargs):
            retry = 'retry-region' in str(path)
            if retry:
                with Image.open(path) as crop:
                    calls.append(crop.size)
            boxes = [{'label': 'image', 'score': .95, 'coordinate': [50, 20, 350, 150]}] if retry else [
                {'label': 'doc_title', 'coordinate': [120, 10, 280, 35]}]
            return [SimpleNamespace(json={'boxes': boxes})]

    extractor = VisualAttachmentExtractor.__new__(VisualAttachmentExtractor)
    extractor.layout = Layout()
    extractor._read_ocr = lambda _: ([OcrLine('技术参数', (120, 10, 280, 35)),
                                    OcrLine('产品图', (40, 55, 150, 70), confidence)], True)
    rules = [{'kind': 'section', 'source': '技术参数.产品图', 'target': '技术参数.产品图(mm)'}]
    result = extractor.extract(source, ['技术参数.基本信息.品牌'], tmp_path / 'crops', image_rules=rules)
    if confidence < .95:
        assert not calls and not result['crops']
    else:
        assert calls == [(400, 190)]
        assert result['crops'][0]['source_box'] == (0, 70, 400, 260)
        assert result['crops'][0]['anchor_path'] == '技术参数.产品图(mm)'


def test_visual_anchor_uses_source_path_to_distinguish_same_named_levels():
    paths = ["接口说明.光接口参数.光接口", "接口说明.USB参数.数量"]
    rules = [{"source_path": "接口说明.接口说明.光接口", "target_path": paths[0]}]
    assert resolve_visual_anchor("接口说明", paths, rules, title_path=("接口说明",)) == "接口说明"
    assert resolve_visual_anchor("接口说明", paths, rules, title_path=("接口说明", "接口说明")) == "接口说明.光接口参数"
    assert resolve_visual_anchor("光接口", paths, rules, title_path=("接口说明", "接口说明", "光接口")) == ""
    assert resolve_visual_anchor("数量", paths, rules, title_path=("接口说明", "USB参数", "数量")) == ""
    # 当前字段也有同名路径时，仍遵循已识别原路径的有效映射。
    assert resolve_visual_anchor("接口说明", [*paths, "接口说明.接口说明.光接口"], rules,
                                 title_path=("接口说明", "接口说明")) == "接口说明.光接口参数"


@pytest.mark.parametrize("has_same_named_source", [False, True])
def test_sku_image_mapping_cannot_borrow_other_products_heading(tmp_path, monkeypatch, has_same_named_source):
    from types import SimpleNamespace
    from features.detail_catalog import detail_path_index_service as catalog
    from features.product_detail.visual_attachment_service import sku_mapping_records
    from features.product_detail.product_detail_service import preview_html

    path = "接口说明.光接口参数.光接口"
    other = "接口说明.以太网接口参数.以太网接口"
    alias = "接口说明.接口说明.光接口"
    mapping = {p.casefold(): (catalog.ACTION_MAP, target) for p, target in [(path, path), (other, other), (alias, path)]}
    monkeypatch.setattr(catalog, "active_mapping_map", lambda *_: mapping)
    rows = [SimpleNamespace(source_path=alias if has_same_named_source else path, standard_path_override=None, position=1),
            SimpleNamespace(source_path=other, standard_path_override=None, position=2)]
    query = SimpleNamespace(all=lambda: rows)
    query.filter = query.order_by = lambda *_: query
    rules = sku_mapping_records(SimpleNamespace(query=lambda *_: query), "sku", ["大类", "小类"])
    assert len(rules) == 2
    assert any(r["source_path"] == alias for r in rules) is has_same_named_source
    crop = build_visual_crops(_source(tmp_path), [path, other],
        [{"label": "image", "coordinate": [80, 120, 720, 240]}],
        [OcrLine("接口说明", (200, 20, 600, 55)), OcrLine("接口说明", (20, 70, 220, 105)),
         OcrLine("光接口参数", (20, 300, 220, 335))], tmp_path / "crops", rules)[0]
    expected = "接口说明.接口说明" if has_same_named_source else "接口说明"
    assert crop.anchor_path == expected
    assert crop.source_box == (0, 105, 800, 300)
    html = preview_html({"sku": "sku", "values": {path: "FC", other: "RJ45"},
                         "attachments": {expected: [crop.crop_path]}}, {}, [path, other])
    if not has_same_named_source:
        assert html.index('data-image-anchor="接口说明"') < html.index('data-layout-key="接口说明.光接口参数"')


def test_sku_mapping_records_adds_only_retained_same_sku_history(tmp_path, monkeypatch):
    import json
    from types import SimpleNamespace
    from features.detail_catalog import detail_path_index_service as catalog
    from features.product_detail.visual_attachment_service import sku_mapping_records
    from features.review_data import field_task_artifacts

    targets = ["技术参数.基本信息.名称", "技术参数.物理特性.整机尺寸"]
    source_basic = "产品规格信息.产品概述.产品名称"
    source_physical = "产品规格信息.物理参数.产品尺寸"
    decisions = [
        {"source_path": source_basic, "target_path": targets[0], "action": "map", "retained": True},
        {"source_path": source_physical, "target_path": targets[1], "action": "map", "retained": True},
        {"source_path": "已删除.标题.字段", "target_path": targets[0], "action": "delete", "retained": False},
    ]
    mapping_file = tmp_path / "mapping_review.json"
    mapping_file.write_text(json.dumps({"contexts": [
        {"sku": "100005446415", "v5_mapping_decisions": decisions},
        {"sku": "other-sku", "v5_mapping_decisions": [
            {"source_path": "其他标题.其他分区.名称", "target_path": targets[0], "action": "map", "retained": True}
        ]},
    ]}), encoding="utf-8")
    monkeypatch.setattr(field_task_artifacts, "task_json_path", lambda *_: mapping_file)
    mapping = {path.casefold(): (catalog.ACTION_MAP, path) for path in targets}
    monkeypatch.setattr(catalog, "active_mapping_map", lambda *_: mapping)
    rows = [SimpleNamespace(source_path=path, standard_path_override=None, position=index,
                            source_task_id="source-task") for index, path in enumerate(targets, 1)]
    query = SimpleNamespace(all=lambda: rows)
    query.filter = query.order_by = lambda *_: query

    rules = sku_mapping_records(SimpleNamespace(query=lambda *_: query), "100005446415", ["大类", "小类"])

    assert {item["source_path"] for item in rules} == {*targets, source_basic, source_physical}
    assert next(item for item in rules if item["source_path"] == source_basic)["target_path"] == targets[0]


def test_original_primary_title_maps_to_common_target_primary_before_secondary(tmp_path):
    source = _source(tmp_path)
    paths = ["技术参数.基本信息.名称", "技术参数.物理特性.整机尺寸"]
    mappings = [
        {"source_path": "产品规格信息.产品概述.产品名称", "target_path": paths[0]},
        {"source_path": "产品规格信息.物理参数.产品尺寸", "target_path": paths[1]},
    ]
    crops = build_visual_crops(
        source, paths,
        [{"label": "image", "score": 0.95, "coordinate": [80, 120, 720, 240]}],
        [OcrLine("产品规格信息", (20, 20, 300, 55)),
         OcrLine("产品概述", (20, 280, 240, 315))],
        tmp_path / "crops", mappings,
    )
    assert len(crops) == 1
    assert crops[0].source_box == (0, 55, 800, 280)
    assert crops[0].mapping_status == "resolved"
    assert crops[0].anchor_path == "技术参数"


def test_split_parameter_mappings_do_not_make_recognized_secondary_ambiguous(tmp_path):
    paths = ["接口说明.光接口参数.光接口", "接口说明.USB参数.数量"]
    rules = [{"source_path": f"接口说明.接口说明.{name}", "target_path": path}
             for name, path in zip(["光接口", "数量"], paths)]
    crops = build_visual_crops(
        _source(tmp_path), paths,
        [{"label": "image", "score": 0.95, "coordinate": [80, 120, 720, 240]}],
        [OcrLine("接口说明", (200, 20, 600, 55)), OcrLine("接口说明", (20, 70, 220, 105))],
        tmp_path / "crops", rules,
    )
    assert len(crops) == 1
    assert crops[0].anchor_path == "接口说明.接口说明"
    assert crops[0].mapping_status == "resolved"


def test_same_named_secondary_crop_renders_below_recognized_heading(tmp_path):
    from features.product_detail.product_detail_service import preview_html
    path = "接口说明.光接口参数.光接口"
    crops = build_visual_crops(
        _source(tmp_path), [path],
        [{"label": "image", "score": 0.95, "coordinate": [80, 120, 720, 240]}],
        [OcrLine("接口说明", (200, 20, 600, 55)), OcrLine("接口说明", (20, 70, 220, 105)),
         OcrLine("光接口参数", (20, 300, 220, 335))],
        tmp_path / "crops", [{"source_path": "接口说明.接口说明.光接口", "target_path": path}],
    )
    crop = crops[0]
    assert crop.source_box == (0, 105, 800, 300)
    assert crop.anchor_path == "接口说明.接口说明"
    html = preview_html({"sku": "USB", "values": {path: "FC/单纤"},
                         "source_structure": {crop.anchor_path: True},
                         "attachments": {crop.anchor_path: [crop.crop_path]}}, {}, [path])
    heading = '<h2 data-layout-kind="section-title" data-layout-key="接口说明.接口说明"'
    assert html.index('data-original-title="接口说明"') < html.index(heading)
    assert html.index(heading) < html.index('data-image-anchor="接口说明.接口说明"') < html.index("FC/单纤")
    assert html.count(heading) == 1


def test_preview_embeds_images_below_titles_and_keeps_parameter_value(tmp_path):
    from features.product_detail.product_detail_service import preview_html
    image = tmp_path / "crop.png"
    Image.new("RGB", (80, 40), "red").save(image)
    path = "技术参数.基本信息.名称"
    record = {"sku": "sample", "values": {path: "保留的参数值"}, "attachments": {
        "技术参数": [str(image)], "技术参数.基本信息": [str(image)], path: [str(image)],
    }}
    html = preview_html(record, {}, [path])
    assert html.count('class="field-image record-field-image"') == 3
    assert html.index('data-original-title="技术参数"') < html.index('data-image-anchor="技术参数"')
    assert html.index('data-image-anchor="技术参数"') < html.index('data-image-anchor="技术参数.基本信息"')
    assert html.index("保留的参数值") < html.index('data-image-anchor="技术参数.基本信息.名称"')


def test_preflight_materializes_attachments_for_preview(monkeypatch):
    from features.product_detail import product_detail_service as service
    record = {"source_attachments": {"技术参数": ["token"]}}
    monkeypatch.setattr(service, "_read_records", lambda *_: {"base_token": "base", "table_id": "table", "records": [record]})
    monkeypatch.setattr(service, "_preflight_source", lambda *_, **__: {"valid": True, "records": [record]})
    def download(records, base, table, task):
        assert (base, table, task) == ("base", "table", "preview")
        records[0]["attachments"] = {"技术参数": ["downloaded.png"]}
    monkeypatch.setattr(service, "_materialize_attachments", download)
    assert service.preflight(None, {})["records"][0]["attachments"] == {"技术参数": ["downloaded.png"]}

from components.pipeline_models import OcrLine
from features.product_detail.visual_attachment_service import (
    VisualAttachmentExtractor, _dedupe_layout_boxes, _layout_windows, _merge_title_fragments, _table_row_evidence, attachment_field_path, build_visual_crops,
)
from features.product_detail.models import FieldConfig, ProductRecord, SectionConfig, TemplateConfig
from features.product_detail.renderer import PageRenderer


def _source(tmp_path: Path, *, line_y: int | None = None) -> Path:
    path = tmp_path / "source.png"
    image = Image.new("RGB", (800, 600), "white")
    draw = ImageDraw.Draw(image)
    draw.rectangle((80, 120, 720, 240), fill="#cbd5e1")
    if line_y is not None:
        draw.line((40, line_y, 760, line_y), fill="black", width=2)
    image.save(path)
    return path


def test_horizontal_rule_requires_one_continuous_segment():
    image = Image.new("RGB", (800, 8), "white")
    draw = ImageDraw.Draw(image)
    draw.line((40, 2, 359, 2), fill="black")
    draw.line((361, 2, 760, 2), fill="black")
    draw.line((160, 4, 799, 4), fill="black")

    assert _horizontal_rule_y(image, 1, 4) is None
    assert _horizontal_rule_y(image, 1, 6) == 4


def test_attachment_field_path_repeats_missing_parameter_name():
    assert attachment_field_path("接口说明", "光接口参数") == "接口说明.光接口参数.光接口参数"
    assert attachment_field_path("接口说明") == "接口说明.接口说明.接口说明"


def test_detected_image_survives_missing_title_mapping(tmp_path):
    source = _source(tmp_path)
    uncovered = []
    crops = build_visual_crops(source, ["技术参数.基本信息.品牌", "技术参数.基本信息.名称", "技术参数.基本信息.型号"],
        [{"label": "image", "score": .9, "coordinate": [80, 120, 720, 240]}], [
            OcrLine("未映射原标题", (240, 20, 560, 65)),
            OcrLine("品牌：测试", (20, 280, 400, 310)),
            OcrLine("名称：设备", (20, 330, 400, 360)),
            OcrLine("型号：A", (20, 380, 400, 410)),
        ], tmp_path / "crops", uncovered_images=uncovered)
    assert len(crops) == 1 and crops[0].mapping_status == "unresolved"
    assert crops[0].source_box == (0, 65, 800, 280)
    assert crops[0].start_text == "未映射原标题" and not crops[0].anchor_path
    assert uncovered == []


@pytest.mark.parametrize('title,mappings', [
    ('技术参数', []),
    ('原始规格', [{'source_path': '原始规格.信息.品牌', 'target_path': '技术参数.基本信息.品牌'}]),
])
def test_unmapped_visual_title_does_not_replace_technical_start(tmp_path, title, mappings):
    crops = build_visual_crops(_source(tmp_path), ['技术参数.基本信息.品牌'], [
        {'label': 'doc_title', 'coordinate': [200, 20, 600, 55]},
        {'label': 'paragraph_title', 'coordinate': [20, 70, 200, 105]},
        {'label': 'image', 'score': .9, 'coordinate': [80, 120, 720, 240]},
    ], [OcrLine(title, (200, 20, 600, 55)), OcrLine('商品尺寸', (20, 70, 200, 105)),
        OcrLine('基本信息', (20, 280, 220, 315))], tmp_path / 'crops', mappings)
    assert len(crops) == 1
    assert crops[0].start_text == title
    assert crops[0].source_box[1] == 55
    assert crops[0].anchor_path == '技术参数'


def test_unheaded_image_is_kept_as_an_unresolved_crop(tmp_path):
    source = _source(tmp_path)
    crops = build_visual_crops(source, [], [{"label": "image", "score": .9, "coordinate": [80, 120, 720, 240]}],
                               [], tmp_path / "crops")
    assert len(crops) == 1 and crops[0].source_box == (0, 112, 800, 256)
    assert not crops[0].field_path and crops[0].mapping_status == 'unresolved'


@pytest.mark.parametrize('primary,mappings', [
    ('技术参数', []),
    ('原始规格', [{'source_path': '原始规格.信息.品牌', 'target_path': '技术参数.基本信息.品牌'}]),
])
@pytest.mark.parametrize('layout', [True, False])
def test_registered_unmapped_title_ends_crop(tmp_path, primary, mappings, layout):
    crops = build_visual_crops(_source(tmp_path), ['技术参数.基本信息.品牌', '技术参数.物理参数.尺寸'], [
        {'label': 'doc_title', 'coordinate': [200, 20, 600, 55]},
        {'label': 'image', 'score': .95, 'coordinate': [80, 120, 720, 240]},
        *([{'label': 'paragraph_title', 'coordinate': [20, 280, 220, 315]}] if layout else []),
    ], [OcrLine(primary, (200, 20, 600, 55)),
        OcrLine('备注：设备及尺寸以实物为准', (180, 250, 650, 268)),
        OcrLine('产品概述', (20, 280, 220, 315), .99),
        OcrLine('物理参数', (20, 500, 220, 535))], tmp_path / 'crops', mappings)
    assert len(crops) == 1
    assert crops[0].anchor_path == '技术参数' and crops[0].start_text == primary
    assert crops[0].source_box == (0, 55, 800, 280)
    assert crops[0].stop_text == '产品概述'


@pytest.mark.parametrize('title,confidence,layout', [
    ('产品概述', .8, True),
    ('其他未映射标题', .99, True),
    ('产品概述：仅供参考', .99, True),
    ('这是产品概述的说明', .99, True),
    ('备注 仅供参考', .99, True),
    ('尺寸 40mm', .99, True),
])
def test_unregistered_titles_and_body_text_do_not_end_crop(tmp_path, title, confidence, layout):
    crops = build_visual_crops(_source(tmp_path), ['技术参数.基本信息.品牌', '技术参数.物理参数.尺寸'], [
        {'label': 'image', 'score': .95, 'coordinate': [80, 120, 720, 240]},
        *([{'label': 'paragraph_title', 'coordinate': [20, 280, 220, 315]}] if layout else []),
    ], [OcrLine('技术参数', (200, 20, 600, 55)),
        OcrLine(title, (20, 280, 220, 315), confidence),
        OcrLine('物理参数', (20, 500, 220, 535))], tmp_path / 'crops')
    assert crops[0].source_box == (0, 55, 800, 500)
    assert crops[0].stop_text == '物理参数'


def test_unmapped_title_between_device_images_does_not_cut_off_second_image(tmp_path):
    crops = build_visual_crops(_source(tmp_path), ['技术参数.基本信息.品牌', '技术参数.物理参数.尺寸'], [
        {'label': 'image', 'score': .95, 'coordinate': [80, 100, 720, 180]},
        {'label': 'paragraph_title', 'coordinate': [20, 190, 220, 215]},
        {'label': 'image', 'score': .95, 'coordinate': [80, 240, 720, 340]},
        {'label': 'paragraph_title', 'coordinate': [20, 420, 220, 455]},
    ], [OcrLine('技术参数', (200, 20, 600, 55)),
        OcrLine('线稿图', (20, 190, 220, 215)),
        OcrLine('产品概述', (20, 420, 220, 455)),
        OcrLine('物理参数', (20, 500, 220, 535))], tmp_path / 'crops')
    assert len(crops) == 1
    assert crops[0].image_box_indexes == (0, 2)
    assert crops[0].source_box == (0, 55, 800, 420)
    assert crops[0].stop_text == '产品概述'


def test_large_centered_ocr_text_without_title_layout_does_not_end_crop(tmp_path):
    crops = build_visual_crops(_source(tmp_path), ['技术参数.基本信息.品牌', '技术参数.物理参数.尺寸'], [
        {'label': 'image', 'score': .95, 'coordinate': [80, 120, 720, 240]},
    ], [OcrLine('技术参数', (200, 20, 600, 55)),
        OcrLine('其他未映射标题', (200, 280, 600, 340)),
        OcrLine('品牌：博扬', (20, 360, 200, 380)),
        OcrLine('物理参数', (20, 500, 220, 535))], tmp_path / 'crops')
    assert crops[0].source_box == (0, 55, 800, 500)


@pytest.mark.parametrize('titles,title,stop', [
    ([], '产品概述', '物理参数'),
    (['其他补充标题'], '其他补充标题', '其他补充标题'),
])
def test_crop_title_registration_is_independent_of_field_mapping(tmp_path, monkeypatch, titles, title, stop):
    from components import parameter_image_rules

    (tmp_path / 'crop-title-include.yaml').write_text(
        'titles: ' + json.dumps(titles, ensure_ascii=False), encoding='utf-8')
    monkeypatch.setattr(parameter_image_rules, 'RULES_DIR', tmp_path)
    crops = build_visual_crops(_source(tmp_path), ['技术参数.基本信息.品牌', '技术参数.物理参数.尺寸'], [
        {'label': 'image', 'score': .95, 'coordinate': [80, 120, 720, 240]},
        {'label': 'paragraph_title', 'coordinate': [20, 280, 220, 315]},
    ], [OcrLine('技术参数', (200, 20, 600, 55)), OcrLine(title, (20, 280, 220, 315)),
        OcrLine('物理参数', (20, 500, 220, 535))], tmp_path / 'crops')
    assert len(crops) == 1
    assert crops[0].anchor_path == '技术参数'
    assert crops[0].stop_text == stop


def test_unmapped_visual_title_can_trigger_local_layout_retry(tmp_path):
    source = _source(tmp_path)
    class Layout:
        def predict(self, path, **_kwargs):
            boxes = ([{'label': 'image', 'score': .9, 'coordinate': [80, 55, 720, 175]}]
                     if 'retry-region' in str(path) else [])
            return [type('Result', (), {'json': {'res': {'boxes': boxes}}})()]
    class Ocr:
        def analyze(self, _path):
            return type('Result', (), {'lines': [OcrLine('未知原标题', (240, 20, 560, 65)),
                                                 OcrLine('品牌：测试', (20, 280, 400, 310))]})()
    extractor = VisualAttachmentExtractor.__new__(VisualAttachmentExtractor)
    extractor.layout, extractor.ocr = Layout(), Ocr()
    result = extractor.extract(source, ['技术参数.基本信息.品牌'], tmp_path / 'crops')
    assert result['retry_regions'] == [{'source_box': (0, 65, 800, 280), 'image_count': 1}]
    assert len(result['crops']) == 1 and result['crops'][0]['mapping_status'] == 'unresolved'
    assert result['crops'][0]['source_box'] == (0, 65, 800, 280)


def test_visual_ocr_cache_reuses_same_bytes_and_refreshes_invalid_results(tmp_path):
    source = _source(tmp_path)
    copy = tmp_path / "same-bytes.png"
    copy.write_bytes(source.read_bytes())
    calls = []
    lines = [OcrLine("技术参数", (20, 20, 220, 55), .99)]

    class Ocr:
        def analyze(self, path):
            calls.append(path)
            return type("Result", (), {"lines": lines})()

    extractor = VisualAttachmentExtractor.__new__(VisualAttachmentExtractor)
    extractor.ocr_cache_dir = tmp_path / "cache"
    extractor.ocr = Ocr()
    assert extractor._read_ocr(source) == (lines, False)
    assert extractor._read_ocr(copy) == (lines, True)
    next(extractor.ocr_cache_dir.glob("*.json")).write_text('[{}]', encoding="utf-8")
    assert extractor._read_ocr(copy) == (lines, False)
    Image.new("RGB", (800, 600), "black").save(copy)
    assert extractor._read_ocr(copy) == (lines, False)
    assert calls == [str(source), str(copy), str(copy)]


@pytest.mark.parametrize("name", ["品牌", "制造商"])
@pytest.mark.parametrize("inline_logo", [False, True])
def test_split_parameter_label_with_logo_value_stops_the_picture(tmp_path, name, inline_logo):
    source = _source(tmp_path)
    crops = build_visual_crops(source, [f"技术参数.基本信息.{name}", "技术参数.基本信息.名称", "技术参数.基本信息.型号"],
        [{"label": "image", "score": .9, "coordinate": [80, 120, 720, 240]}], [
            OcrLine("技术参数", (20, 20, 220, 55)),
            OcrLine(name[:-1], (20, 265, 60, 295)), OcrLine(name[-1]+("：BOYANG" if inline_logo else "："), (140, 265, 400 if inline_logo else 170, 295)),
            OcrLine("BOYANG", (200, 265, 400, 295)),
            OcrLine("名称：设备", (20, 315, 400, 345)), OcrLine("型号：A", (20, 365, 400, 395)),
        ], tmp_path / "crops")
    assert len(crops) == 1 and crops[0].source_box == (0, 55, 800, 265)


def test_split_bracketed_parameter_label_stops_crop_before_parameter_text(tmp_path):
    source = _source(tmp_path)
    crops = build_visual_crops(
        source, ["技术参数.基本信息.品牌", "技术参数.基本信息.名称", "技术参数.基本信息.封装模式"],
        [{"label": "image", "score": 0.95, "coordinate": [80, 120, 720, 240]}],
        [OcrLine("技术参数", (20, 20, 220, 55)),
         OcrLine("牌】：", (159, 281, 234, 310)),
         OcrLine("【品", (76, 280, 119, 313)),
         OcrLine("BOYANG 博扬", (250, 281, 450, 310)),
         OcrLine("【封装模式】：", (76, 380, 234, 413))],
        tmp_path / "crops",
    )
    assert len(crops) == 1
    assert crops[0].source_box == (0, 55, 800, 280)
    assert crops[0].stop_text == "【品牌】"


def test_title_fragment_merge_preserves_values_and_does_not_cross_rows():
    value = OcrLine("品牌设备", (250, 80, 450, 110))
    merged = _merge_title_fragments([
        OcrLine("【品", (75, 80, 119, 110)), OcrLine("牌】：", (159, 79, 234, 110)), value,
    ], {"品牌", "品牌设备"})
    assert value in merged
    assert any(line.text == "【品牌】" for line in merged)
    lines = [OcrLine("【品", (75, 80, 119, 110)), OcrLine("牌】：", (159, 140, 234, 171))]
    assert _merge_title_fragments(lines, {"品牌"}) == lines


def test_inline_value_in_label_fragment_is_not_part_of_crop_boundary(tmp_path):
    source = _source(tmp_path)
    brand = OcrLine("牌】：BCYANG博扬", (159, 281, 474, 311))
    lines = [OcrLine("技术参数", (20, 20, 220, 55)), OcrLine("【品", (76, 280, 119, 313)), brand]
    crops = build_visual_crops(source, ["技术参数.基本信息.品牌"],
        [{"label": "image", "score": 0.95, "coordinate": [80, 120, 720, 240]}], lines, tmp_path / "crops")
    assert crops[0].source_box == (0, 55, 800, 280)
    assert crops[0].stop_text == "【品牌】"
    assert brand.text == "牌】：BCYANG博扬"
    whole = OcrLine("【品牌】：BCYANG博扬", (76, 280, 474, 313))
    candidates = _merge_title_fragments([whole], {"品牌"})
    assert candidates[0].text == "【品牌】"
    assert whole.text == "【品牌】：BCYANG博扬"


def test_unbracketed_note_with_colon_is_kept_before_brand(tmp_path):
    source = _source(tmp_path)
    lines = [OcrLine("技术参数", (20, 20, 220, 55)),
             OcrLine("备注：尺寸为手工测量", (76, 250, 474, 273)),
             OcrLine("【品牌】：BOYANG", (76, 280, 474, 313))]
    crops = build_visual_crops(source, ["技术参数.基本信息.品牌", "技术参数.基本信息.备注"],
        [{"label": "image", "score": 0.95, "coordinate": [80, 120, 720, 240]}], lines, tmp_path / "crops")
    assert crops[0].source_box == (0, 55, 800, 280)
    assert crops[0].stop_text == "【品牌】"
    assert lines[1] in _merge_title_fragments(lines, {"品牌", "备注"})


@pytest.mark.parametrize("body", ["光纤数量：6芯", "光 纤 数 量:6芯", "原芯数：6芯"])
def test_inline_parameter_body_stops_after_figure_note(tmp_path, body):
    source = _source(tmp_path)
    crops = build_visual_crops(
        source, ["技术参数.结构参数.光纤数量", "技术参数.结构参数.备注", "技术参数.结构参数.外护套", "技术参数.结构参数.加强件"],
        [{"label": "image", "score": 0.95, "coordinate": [80, 120, 720, 240]}],
        [OcrLine("结构参数", (20, 70, 220, 105)),
         OcrLine("备注：图片仅供参考", (300, 250, 650, 273)),
         OcrLine(body, (260, 300, 600, 330)),
         OcrLine("外护套：PE", (260, 345, 600, 375)),
         OcrLine("加强件：钢丝", (260, 390, 600, 420))],
        tmp_path / "crops",
        [{"source_path": "产品规格信息.结构参数.原芯数", "target_path": "技术参数.结构参数.光纤数量"}],
    )
    assert crops[0].source_box == (0, 105, 800, 300)
    assert crops[0].stop_text == body


@pytest.mark.parametrize("detach_captions", [False, True])
def test_centered_size_caption_and_note_are_kept_before_body(tmp_path, detach_captions):
    source = _source(tmp_path)
    crops = build_visual_crops(
        source, ["技术参数.基本信息.品牌", "技术参数.基本信息.型号", "技术参数.基本信息.数量", "技术参数.物理特性.尺寸"],
        [{"label": "image", "score": 0.95, "coordinate": [80, 120, 720, 240]}],
        [OcrLine("技术参数", (200, 20, 600, 55)),
         OcrLine("尺寸：173×85×42(mm)", (270, 260, 600, 285)),
         OcrLine("备注：单位为mm，请以实物为主", (100, 300, 700, 325)),
         OcrLine("品牌：BOYANG", (270, 360, 650, 390)),
         OcrLine("型号：OTDR", (270, 405, 650, 435)),
         OcrLine("数量：1台", (270, 450, 650, 480))],
        tmp_path / "crops",
        detach_captions=detach_captions,
    )
    assert crops[0].source_box == (0, 55, 800, 360)
    assert [note["text"] for note in crops[0].captions] == (
        ["尺寸：173×85×42(mm)", "备注：单位为mm，请以实物为主"] if detach_captions else [])


def test_dominant_body_size_rejects_smaller_aligned_caption_group(tmp_path):
    names = ["长度", "宽度", "尺寸", "品牌", "型号", "颜色", "数量"]
    crops = build_visual_crops(
        _source(tmp_path), [f"技术参数.基本信息.{name}" for name in names],
        [{"label": "image", "score": 0.95, "coordinate": [80, 120, 720, 240]}],
        [OcrLine("技术参数", (200, 20, 600, 55))]
        + [OcrLine(f"{name}：图注", (270, 250 + i * 20, 600, 262 + i * 20)) for i, name in enumerate(names[:3])]
        + [OcrLine(f"{name}：正文", (270, 360 + i * 45, 650, 390 + i * 45)) for i, name in enumerate(names[3:])],
        tmp_path / "crops",
    )
    assert crops[0].source_box == (0, 55, 800, 360)


def test_isolated_inline_caption_does_not_become_body_boundary(tmp_path):
    crops = build_visual_crops(
        _source(tmp_path), ["技术参数.基本信息.尺寸"],
        [{"label": "image", "score": 0.95, "coordinate": [80, 120, 720, 240]}],
        [OcrLine("技术参数", (200, 20, 600, 55)),
         OcrLine("尺寸：173×85×42(mm)", (30, 260, 600, 290)),
         OcrLine("基本信息", (30, 360, 200, 390))],
        tmp_path / "crops",
    )
    assert crops[0].source_box == (0, 55, 800, 360)


@pytest.mark.parametrize("case", ["unique", "ambiguous", "different_value"])
def test_body_row_cuts_previous_image_and_can_anchor_following_image(tmp_path, case):
    from features.product_detail.visual_attachment_service import OcrLine, build_visual_crops

    path = "技术参数.基本信息.安装方式"
    other = "技术参数.配件.安装方式"
    values = {path: "螺钉安装+磁吸安装"}
    if case == "ambiguous":
        values[other] = values[path]
    elif case == "different_value":
        values[path] = "螺钉安装"
    detections = [
        {"label": "image", "coordinate": [70, 100, 700, 180], "score": .98},
        {"label": "image", "coordinate": [70, 325, 710, 430], "score": .98},
    ]
    lines = [
        OcrLine("技术参数", (220, 20, 580, 60)),
        OcrLine("品牌：博扬", (30, 230, 255, 253)),
        OcrLine("型号：A100", (30, 258, 240, 281)),
        OcrLine("安装方式：螺钉安装+磁吸安装", (30, 286, 480, 309)),
        OcrLine("电气参数", (30, 520, 220, 550)),
    ]
    first, second = build_visual_crops(
        _source(tmp_path), [*values, "技术参数.基本信息.品牌", "技术参数.基本信息.型号", "技术参数.电气参数.频率"],
        detections, lines, tmp_path / "crops", field_values=values,
    )
    assert first.source_box[3] == 230
    if case == "unique":
        assert second.anchor_path == path and second.source_box[1] == 312
    else:
        assert not second.anchor_path and second.mapping_status == "unresolved"
        assert set(second.mapping_candidates) == ({path, other} if case == "ambiguous" else set())


def test_side_by_side_keeps_only_figure_and_dimension_lines(tmp_path):
    from features.product_detail.visual_attachment_service import OcrLine, build_visual_crops

    image = Image.new("RGB", (800, 550), "white")
    draw = ImageDraw.Draw(image)
    draw.rectangle((442, 179, 755, 396), fill="black")
    draw.line((432, 400, 767, 400), fill="black")
    source = tmp_path / "source.png"
    image.save(source)
    values = {"技术参数.基本信息.型号": "A100", "技术参数.基本信息.数量": "2个"}
    lines = [
        OcrLine("技术参数", (220, 20, 580, 60)),
        OcrLine("型号：A100", (40, 220, 300, 244)),
        OcrLine("数量：2个", (40, 300, 280, 324)),
    ]
    [crop] = build_visual_crops(source, values, [{"label": "image", "coordinate": [438, 175, 759, 397],
                                                 "score": .98}], lines, tmp_path / "crops", field_values=values)
    assert crop.free_width and crop.source_box == (426, 163, 771, 409)
    with Image.open(crop.crop_path) as output:
        assert output.tobytes() == image.crop(crop.source_box).tobytes()


@pytest.mark.parametrize("body_value", ["同一段完整文字", "这次参数值已经变化"])
def test_smaller_caption_is_kept_but_duplicate_body_note_is_boundary(tmp_path, body_value):
    crops = build_visual_crops(
        _source(tmp_path), ["技术参数.基本信息.注", "技术参数.基本信息.品牌", "技术参数.基本信息.名称"],
        [{"label": "image", "score": .95, "coordinate": [80, 120, 720, 240]}],
        [OcrLine("技术参数", (200, 20, 600, 55)),
         OcrLine("备注：同一段完整文字", (180, 250, 650, 268)),
         OcrLine("注：" + body_value, (90, 300, 700, 330)),
         OcrLine("品牌：博扬", (90, 345, 500, 375)),
         OcrLine("名称：光模块", (90, 390, 550, 420))], tmp_path / "crops",
        [{"source_path": "技术参数.技术参数.备注", "target_path": "技术参数.基本信息.注"}],
    )
    assert crops[0].source_box == (0, 55, 800, 300)
    assert crops[0].stop_text == "注：" + body_value


def test_build_visual_crops_uses_title_interval_and_keeps_source_order(tmp_path):
    source = _source(tmp_path)
    detections = [
        {"label": "image", "score": 0.93, "coordinate": [80, 120, 720, 240]},
        {"label": "paragraph_title", "score": 0.9, "coordinate": [20, 70, 220, 105]},
    ]
    lines = [
        OcrLine("接口说明", (20, 20, 220, 55)),
        OcrLine("光接口参数", (20, 70, 220, 105)),
        OcrLine("光接口", (20, 280, 160, 315)),
        OcrLine("电源参数", (20, 360, 220, 395)),
    ]

    crops = build_visual_crops(
        source,
        ["接口说明.光接口参数.光接口", "接口说明.光接口参数.工作波长", "接口说明.电源参数.输入电压"],
        detections,
        lines,
        tmp_path / "crops",
    )

    assert [item.field_path for item in crops] == ["接口说明.光接口参数.光接口参数"]
    assert crops[0].source_box == (0, 105, 800, 360)
    assert crops[0].stop_text == "电源参数"
    assert Path(crops[0].crop_path).is_file()


def test_pure_text_interval_does_not_create_crop(tmp_path):
    source = _source(tmp_path)
    crops = build_visual_crops(
        source,
        ["技术参数.基本信息.品牌"],
        [{"label": "text", "score": 0.99, "coordinate": [10, 100, 500, 160]}],
        [OcrLine("技术参数", (20, 20, 220, 55)), OcrLine("基本信息", (20, 70, 220, 105))],
        tmp_path / "crops",
    )
    assert crops == []


def test_horizontal_rule_truncates_crop_before_separator(tmp_path):
    source = _source(tmp_path, line_y=250)
    crops = build_visual_crops(
        source,
        ["技术参数.物理特性.尺寸"],
        [{"label": "image", "score": 0.9, "coordinate": [80, 120, 720, 240]}],
        [OcrLine("技术参数", (20, 20, 220, 55)), OcrLine("物理特性", (20, 70, 220, 105))],
        tmp_path / "crops",
    )
    assert crops[0].source_box == (0, 105, 800, 250)


def test_horizontal_rule_before_image_is_not_used_as_separator(tmp_path):
    source = _source(tmp_path, line_y=110)
    image = Image.open(source)
    draw = ImageDraw.Draw(image)
    draw.line((40, 250, 760, 250), fill="black", width=2)
    image.save(source)
    crops = build_visual_crops(
        source,
        ["接口说明.接口说明.接口说明"],
        [{"label": "image", "score": 0.9, "coordinate": [80, 120, 720, 240]}],
        [OcrLine("接口说明", (20, 70, 220, 105))],
        tmp_path / "crops",
    )
    assert crops[0].source_box == (0, 105, 800, 250)


def test_parameter_label_inside_image_is_not_used_as_stop(tmp_path):
    source = _source(tmp_path)
    crops = build_visual_crops(
        source,
        ["接口说明.接口说明.以太网接口", "接口说明.光接口参数.工作波长"],
        [{"label": "image", "score": 0.9, "coordinate": [80, 120, 720, 240]}],
        [
            OcrLine("接口说明", (20, 70, 220, 105)),
            OcrLine("以太网接口", (200, 145, 330, 175)),
            OcrLine("光接口参数", (20, 280, 220, 315)),
        ],
        tmp_path / "crops",
    )
    assert crops[0].source_box == (0, 105, 800, 280)


def test_detected_image_without_start_is_reported_even_when_other_crop_exists(tmp_path):
    class Layout:
        def predict(self, *_args, **_kwargs):
            return [type("Result", (), {"json": {"res": {"boxes": [
                {"label": "image", "coordinate": [80, 120, 720, 240]},
                {"label": "image", "coordinate": [80, 400, 720, 500]},
            ]}}})()]
    class Ocr:
        def analyze(self, _path):
            return type("Result", (), {"lines": [OcrLine("技术参数", (20, 20, 220, 55)),
                OcrLine("【品牌】：BOYANG", (20, 280, 220, 310))]})()
    extractor = VisualAttachmentExtractor.__new__(VisualAttachmentExtractor)
    extractor.layout, extractor.ocr = Layout(), Ocr()
    result = extractor.extract(_source(tmp_path), ["技术参数.基本信息.品牌"], tmp_path / "crops")
    assert len(result["crops"]) == 2
    assert result["crops"][0]["image_box_indexes"] == (0,)
    assert result["crops"][1]["image_box_indexes"] == (1,)
    assert result['crops'][1]['mapping_status'] == 'unresolved'
    assert result["uncovered_images"] == []
    assert result["detection_status"] == "needs_review"
    assert "归属待确认" in result["detection_message"]


@pytest.mark.parametrize("level", [0, 1, 2])
@pytest.mark.parametrize("use_original", [False, True])
def test_only_two_title_levels_can_anchor_images_in_either_mapping_path(tmp_path, level, use_original):
    target = "技术参数.接口参数.接口图"
    original = "原图.端口说明.接线图"
    printed = (original if use_original else target).split(".")[level]
    crops = build_visual_crops(_source(tmp_path), [target],
        [{"label": "image", "coordinate": [80, 120, 720, 240]}],
        [OcrLine(printed, (20, 70, 220, 105))], tmp_path / "crops",
        [{"source_path": original, "target_path": target}])
    if level == 2:
        assert len(crops) == 1 and not crops[0].anchor_path
        assert crops[0].mapping_status == 'unresolved'
        assert crops[0].start_text == '图片区域（标题待确认）'
        return
    assert len(crops) == 1
    assert crops[0].source_box[1] == 105
    expected = "技术参数" if level == 0 else "技术参数.接口参数"
    assert crops[0].anchor_path == expected


def test_nonstandard_primary_with_conflicting_mappings_keeps_unassigned_crop(tmp_path):
    columns = ["技术参数.基本信息.品牌", "接口说明.光接口参数.波长"]
    mappings = [
        {"source_path": f"原规格.原参数.{name}", "target_path": target}
        for name, target in zip(("商标", "波长"), columns)
    ]
    crop, = build_visual_crops(
        _source(tmp_path), columns, [{"label": "image", "coordinate": [80, 120, 720, 240]}],
        [OcrLine("原规格", (200, 20, 600, 55))], tmp_path / "crops", mappings,
    )
    assert crop.start_text == "原规格"
    assert crop.source_box[1] == 55
    assert not crop.anchor_path
    assert crop.mapping_status == "unresolved"
    assert set(crop.mapping_candidates) == {"技术参数", "接口说明"}


def test_visual_section_after_body_keeps_separate_image_under_mapped_primary(tmp_path):
    columns = [f"技术参数.基本信息.{name}" for name in ("品牌", "名称", "型号")]
    mappings = [{"source_path": f"技术信息.原参数.{name}", "target_path": column}
                for name, column in zip(("品牌", "名称", "型号"), columns)]
    lines = [OcrLine("技术信息", (200, 20, 600, 55)),
             OcrLine("品牌：博扬", (20, 256, 200, 276)),
             OcrLine("名称：中继电缆", (20, 280, 200, 300)),
             OcrLine("型号：A", (20, 304, 200, 324)),
             OcrLine("32芯线序对应说明", (200, 340, 600, 375))]
    detections = [{"label": "image", "coordinate": [80, 120, 720, 240]},
                  {"label": "paragraph_title", "coordinate": [200, 340, 600, 375]},
                  {"label": "image", "coordinate": [80, 390, 720, 490]}]
    crops = build_visual_crops(_source(tmp_path), columns, detections, lines, tmp_path / "crops", mappings)
    assert [(crop.start_text, crop.anchor_path) for crop in crops] == [
        ("技术信息", "技术参数"), ("32芯线序对应说明", "技术参数.32芯线序对应说明"),
    ]


@pytest.mark.parametrize("parameter", ["接线图", "接口图"])
def test_parameter_alias_cannot_override_parent_image_anchor(tmp_path, parameter):
    path = "技术参数.接口参数.接口图"
    crops = build_visual_crops(_source(tmp_path), [path],
        [{"label": "image", "coordinate": [80, 120, 720, 240]},
         {"label": "paragraph_title", "coordinate": [20, 70, 220, 105]}],
        [OcrLine("接口参数", (20, 20, 220, 55)), OcrLine(parameter, (20, 70, 220, 105))],
        tmp_path / "crops", [{"source_path": "原图.端口说明.接线图", "target_path": path}])
    assert len(crops) == 1
    assert crops[0].start_text == "接口参数"
    assert crops[0].anchor_path == "技术参数.接口参数"


@pytest.mark.parametrize("printed_title", ["技术参数", "接口说明", "USB", "供电", "未知图题"])
@pytest.mark.parametrize("printed_box", [(200, 145, 330, 175), (10, 225, 70, 255)])
def test_image_text_cannot_split_crop_at_any_title_level(tmp_path, printed_title, printed_box):
    source = _source(tmp_path)
    crops = build_visual_crops(
        source, ["技术参数.基本信息.品牌", "接口说明.USB.供电"],
        [{"label": "image", "score": 0.9, "coordinate": [80, 120, 720, 240]},
         {"label": "paragraph_title", "score": 0.9, "coordinate": list(printed_box)}],
        [OcrLine("技术参数", (20, 20, 220, 55)), OcrLine(printed_title, printed_box),
         OcrLine("【品牌】：BOYANG", (20, 280, 350, 310))],
        tmp_path / "crops",
        [{"source_path": "技术参数.USB.供电", "target_path": "接口说明.USB.供电"}],
    )
    assert len(crops) == 1
    assert crops[0].source_box == (0, 55, 800, 280)
    assert crops[0].image_box_indexes == (0,)
    assert crops[0].stop_text == "【品牌】"


def test_unknown_visual_title_uses_current_primary_placeholder(tmp_path):
    source = _source(tmp_path)
    crops = build_visual_crops(
        source,
        ["接口说明.光接口参数.工作波长"],
        [
            {"label": "paragraph_title", "score": 0.8, "coordinate": [20, 70, 240, 105]},
            {"label": "image", "score": 0.9, "coordinate": [80, 120, 720, 240]},
        ],
        [OcrLine("接口说明", (20, 20, 220, 55)), OcrLine("接口示意图", (20, 70, 240, 105))],
        tmp_path / "crops",
    )
    assert crops[0].field_path == "接口说明.接口说明.接口说明"
    assert crops[0].start_text == "接口示意图"


def test_image_uses_nearest_title_above_not_earlier_primary(tmp_path):
    source = _source(tmp_path)
    crops = build_visual_crops(
        source,
        ["技术参数.基本信息.名称", "技术参数.物理特性.尺寸"],
        [{"label": "image", "score": 0.9, "coordinate": [80, 120, 720, 240]}],
        [
            OcrLine("技术参数", (20, 10, 220, 40)),
            OcrLine("基本信息", (20, 70, 220, 105)),
            OcrLine("物理特性", (20, 280, 220, 315)),
        ],
        tmp_path / "crops",
    )

    assert [item.field_path for item in crops] == ["技术参数.基本信息.基本信息"]
    assert crops[0].start_text == "基本信息"


def test_title_below_image_does_not_claim_it(tmp_path):
    source = _source(tmp_path)
    crops = build_visual_crops(
        source,
        ["技术参数.技术参数.名称", "技术参数.物理特性.尺寸"],
        [{"label": "image", "score": 0.9, "coordinate": [80, 120, 720, 240]}],
        [
            OcrLine("技术参数", (20, 20, 220, 55)),
            OcrLine("物理特性", (20, 280, 220, 315)),
        ],
        tmp_path / "crops",
    )

    assert [item.field_path for item in crops] == ["技术参数.技术参数.技术参数"]
    assert crops[0].start_text == "技术参数"


def test_sku_mapping_alias_is_title_without_matching_parameter_name(tmp_path):
    source = _source(tmp_path)
    crops = build_visual_crops(
        source,
        ["技术参数.基本信息.名称"],
        [{"label": "image", "score": 0.9, "coordinate": [80, 120, 720, 240]}],
        [
            OcrLine("技术参数", (20, 20, 220, 55)),
            OcrLine("商品概述", (20, 70, 220, 105)),
        ],
        tmp_path / "crops",
        [{"source_path": "技术参数.商品概述.名称", "target_path": "技术参数.基本信息.名称"}],
    )

    assert crops[0].start_text == "商品概述"
    assert crops[0].anchor_path == "技术参数.基本信息"
    assert crops[0].mapping_status == "resolved"
    assert crops[0].mapping_source == "nearest_heading"


def test_parameter_mapping_conflict_does_not_change_recognized_primary(tmp_path):
    source = _source(tmp_path)
    crops = build_visual_crops(
        source,
        ["技术参数.基本信息.名称", "接口说明.光接口参数.光接口"],
        [{"label": "image", "score": 0.9, "coordinate": [80, 120, 720, 240]},
         {"label": "doc_title", "coordinate": [280, 70, 520, 105]}],
        [OcrLine("产品规格信息", (280, 70, 520, 105))],
        tmp_path / "crops",
        [
            {"source_path": "产品规格信息.产品概述.名称", "target_path": "技术参数.基本信息.名称"},
            {"source_path": "产品规格信息.光接口参数.光接口", "target_path": "接口说明.光接口参数.光接口"},
        ],
    )

    assert len(crops) == 1
    assert crops[0].anchor_path == "技术参数"
    assert crops[0].mapping_status == "resolved"
    assert crops[0].mapping_candidates == ("技术参数",)


@pytest.mark.parametrize("title, expected", [
    ("产品规格信息", "技术参数"),
    ("接口参数", "接口说明"),
])
def test_configured_primary_recognition_is_not_overridden_by_parameter_mapping(tmp_path, title, expected):
    source = _source(tmp_path)
    columns = ["技术参数.基本信息.名称", "接口说明.光接口参数.光接口", "技术参数.接口参数.数量"]
    detections = [{"label": "doc_title", "coordinate": [280, 70, 520, 105]},
                  {"label": "image", "score": .9, "coordinate": [80, 120, 720, 240]}]
    lines = [OcrLine(title, (280, 70, 520, 105))]
    crop, = build_visual_crops(source, columns, detections, lines, tmp_path / "bound")
    assert crop.anchor_path == expected
    assert crop.mapping_source == "primary_title_bind"
    target = next(path for path in columns if not path.startswith(expected))
    rules = [{"source_path": f"{title}.原分组.原字段", "target_path": target}]
    crop, = build_visual_crops(source, columns, detections, lines, tmp_path / "mapped", rules)
    assert crop.anchor_path == expected


def test_device_box_with_primary_heading_can_be_bound_and_measured_after_manual_crop(tmp_path):
    import json
    from features.product_detail.visual_attachment_service import manual_png_crop_metadata

    source = tmp_path / "source.png"
    image = Image.new("RGB", (800, 440), "white")
    ImageDraw.Draw(image).rectangle((150, 177, 649, 392), fill="black")
    image.save(source)
    line = OcrLine("产品规格信息", (222, 83, 575, 141))
    body = OcrLine("型号：测试", (40, 416, 140, 440))
    detections = [{"label": "header_image", "coordinate": [150, 80, 650, 393], "score": .9}]
    crop, = build_visual_crops(source, ["技术参数.基本信息.型号"], detections, [line, body],
                               tmp_path / "crops", detach_captions=True)
    assert crop.anchor_path == "技术参数"
    assert crop.start_text == "产品规格信息"
    assert crop.source_box[1] == 141
    assert crop.figure["boxes"][0]["box"] == (150, 177, 650, 393)

    ocr_path = tmp_path / "ocr.json"
    ocr_path.write_text(json.dumps([{"text": item.text, "bbox": item.bbox, "confidence": item.confidence}
                                    for item in [line, body]]), encoding="utf-8")
    record = {"original": str(source), "manifest": {"ocr_path": str(ocr_path), "detections": detections}}
    manual = manual_png_crop_metadata(record, (0, 150, 800, 404))
    assert manual["figure"]["boxes"] == crop.figure["boxes"]
    assert not manual_png_crop_metadata(record, (0, 200, 800, 404))


def test_tall_layout_windows_translate_and_dedupe_images(tmp_path):
    assert _layout_windows(3200) == [0]
    assert _layout_windows(3526) == [0, 326]
    assert _layout_windows(4000) == [0, 800]
    assert _layout_windows(5264) == [0, 2064]
    source = tmp_path / "tall.png"
    Image.new("RGB", (800, 5264), "white").save(source)

    class FakeLayout:
        def predict(self, path, **_kwargs):
            height = Image.open(path).height
            boxes = ([
                {"label": "image", "score": 0.9, "coordinate": [50, 100, 750, 250]},
                {"label": "image", "score": 0.8, "coordinate": [50, 2500, 750, 2700]},
                {"label": "image", "score": 0.7, "coordinate": [50, 3100, 750, 3200]},
            ] if height == 3200 and path.endswith("window-0.png") else [
                {"label": "image", "score": 0.95, "coordinate": [50, 436, 750, 636]},
                {"label": "image", "score": 0.85, "coordinate": [50, 1036, 750, 1236]},
            ])
            return [type("Result", (), {"json": {"res": {"boxes": boxes}}})()]

    class FakeOcr:
        def analyze(self, _path):
            return type("Result", (), {"lines": [
                OcrLine("技术参数", (20, 20, 220, 55)),
                OcrLine("接口说明", (20, 2300, 220, 2335)),
            ]})()

    extractor = VisualAttachmentExtractor.__new__(VisualAttachmentExtractor)
    extractor.layout = FakeLayout()
    extractor.ocr = FakeOcr()
    manifest = extractor.extract(source, ["技术参数.技术参数.名称", "接口说明.接口说明.接口"], tmp_path / "crops")

    images = [item for item in manifest["detections"] if item["label"] == "image"]
    assert len(images) == 3
    assert [round(item["coordinate"][1]) for item in images] == [100, 2500, 3100]
    assert [crop["start_text"] for crop in manifest["crops"]] == ["技术参数", "接口说明"]
    assert len(manifest["crops"][1]["image_box_indexes"]) == 2


def test_layout_dedup_keeps_distinct_boxes_and_higher_score():
    boxes = [
        {"label": "image", "score": 0.8, "coordinate": [0, 0, 100, 100]},
        {"label": "image", "score": 0.9, "coordinate": [2, 2, 102, 102]},
        {"label": "image", "score": 0.7, "coordinate": [0, 120, 100, 220]},
    ]
    assert [item["score"] for item in _dedupe_layout_boxes(boxes)] == [0.9, 0.7]


@pytest.mark.parametrize("brand_lines", [
    [OcrLine("品牌：BOYANG", (20, 280, 350, 310))],
    [OcrLine("品", (75, 283, 105, 311)), OcrLine("牌：", (148, 280, 193, 313)),
     OcrLine("BOYANG 博扬", (259, 281, 479, 314))],
    [OcrLine("光", (75, 283, 105, 311)), OcrLine("纤", (125, 281, 155, 313)),
     OcrLine("外被：", (175, 280, 245, 313)), OcrLine("LSZH", (300, 281, 400, 314))],
])
def test_missing_technical_image_retries_past_device_text_and_translates_coordinates(tmp_path, brand_lines):
    source = _source(tmp_path)
    calls = []
    class FakeLayout:
        def predict(self, path, **_kwargs):
            calls.append(path)
            boxes = ([{"label": "image", "score": 0.8, "coordinate": [80, 65, 720, 185]}]
                     if "retry-region" in path else [{"label": "content", "score": 0.9, "coordinate": [0, 0, 800, 600]}])
            return [type("Result", (), {"json": {"res": {"boxes": boxes}}})()]
    class FakeOcr:
        def analyze(self, _path):
            return type("Result", (), {"lines": [OcrLine("技术参数", (20, 20, 220, 55)),
                OcrLine("BCYANG", (320, 146, 447, 207)),
                OcrLine("430mm", (415, 173, 490, 231)),
                *brand_lines]})()
    extractor = VisualAttachmentExtractor.__new__(VisualAttachmentExtractor)
    extractor.layout, extractor.ocr = FakeLayout(), FakeOcr()
    result = extractor.extract(source, iter(["技术参数.基本信息.品牌", "技术参数.基本信息.光纤外被"]), tmp_path / "crops")
    assert len(calls) == 2
    assert result["retry_regions"] == [{"source_box": (0, 55, 800, 280), "image_count": 1}]
    assert result["crops"][0]["source_box"] == (0, 55, 800, 280)
    assert result["crops"][0]["field_path"] == "技术参数"
    assert result["detections"][1]["coordinate"] == [80, 120, 720, 240]
    assert result["detection_status"] == "detected"
    raw_ocr = json.loads(Path(result["ocr_path"]).read_text(encoding="utf-8"))
    assert all(any(item["text"] == line.text and tuple(item["bbox"]) == line.bbox for item in raw_ocr)
               for line in brand_lines)


@pytest.mark.parametrize("second_box", [(148, 330, 193, 363), (400, 280, 445, 313)])
def test_retry_does_not_merge_parameter_fragments_across_rows_or_large_gaps(tmp_path, second_box):
    from types import SimpleNamespace

    image = Image.new("RGB", (800, 700), "white")
    lines = [OcrLine("技术参数", (250, 20, 500, 55)),
             OcrLine("品", (75, 280, 105, 311)), OcrLine("牌：", second_box),
             OcrLine("产品名称：模块", (75, 400, 400, 431))]
    extractor = VisualAttachmentExtractor.__new__(VisualAttachmentExtractor)
    extractor.layout = SimpleNamespace(predict=lambda *_args, **_kwargs: [SimpleNamespace(json={"boxes": []})])
    regions = extractor._retry_regions(image, lines, ["技术参数.基本信息.品牌", "技术参数.基本信息.产品名称"], [], tmp_path)
    assert regions[0][0] == (0, 55, 800, 400)


@pytest.mark.parametrize("case,expected", [("title", True), ("graphic", False), ("body", False), ("uncertain", False), ("no_peer", False)])
def test_text_coverage_requires_independent_title_without_other_content(case, expected):
    from features.product_detail.visual_attachment_service import _verify_title_images
    image = Image.new("RGB", (800, 600), "white")
    draw = ImageDraw.Draw(image)
    draw.rectangle((210, 90, 590, 130), fill="black")
    if case == "graphic":
        draw.line((200, 80, 599, 80), fill="black", width=1)
    lines = [OcrLine("技术参数" if case != "body" else "尺寸：800mm", (198, 81, 602, 141), .8 if case == "uncertain" else .99)]
    if case != "no_peer":
        lines.append(OcrLine("接口说明", (230, 500, 570, 560), .99))
    boxes, verified = _verify_title_images(image, [{"label": "header_image", "coordinate": [200, 80, 600, 140]}],
                                          lines, ["技术参数.基本信息.尺寸", "接口说明.光接口参数.光口"], [])
    assert bool(verified) is expected
    assert (boxes[0]["label"] == "paragraph_title") is expected


@pytest.mark.parametrize("covered_percent,expected", [(0, True), (40, True), (79, True), (80, False), (81, False), (100, False)])
def test_image_heading_coverage_threshold(covered_percent, expected):
    from features.product_detail.visual_attachment_service import _heading_above_image
    image = Image.new("RGB", (800, 600), "white")
    title = OcrLine("接口说明", (40, 100, 240, 200), .99)
    peer = OcrLine("光接口参数", (40, 400, 240, 500), .99)
    draw = ImageDraw.Draw(image)
    for line in (title, peer):
        draw.rectangle(line.bbox, fill="#007ece")
    assert _heading_above_image(image, title, [(0, 200 - covered_percent, 800, 350)], [peer]) is expected
    if expected and covered_percent:
        assert not _heading_above_image(image, title, [(0, 200 - covered_percent, 800, 350)], [])


@pytest.mark.parametrize("image_top,has_inline_label,has_secondary", [
    (156, False, True),
    (144, False, True),
    (133, False, True),
    (118, False, False),
    (133, True, False),
])
def test_overlapped_same_name_image_heading_survives_rendering(tmp_path, image_top, has_inline_label, has_secondary):
    from features.product_detail.source_structure_service import recognize_source_structure, mapped_source_structure
    from features.product_detail.product_detail_service import preview_html
    image = Image.new("RGB", (800, 600), "white")
    draw = ImageDraw.Draw(image)
    lines = [OcrLine("接口说明", (260, 70, 540, 115), .99),
             OcrLine("接口说明", (40, 140, 140, 165), .99),
             OcrLine("光接口参数", (40, 420, 240, 445), .99)]
    for line in lines[1:]:
        draw.rectangle(line.bbox, fill="#007ece")
    if has_inline_label:
        lines.append(OcrLine("电源开关", (300, 145, 410, 165), .99))
    draw.rectangle((40, 200, 740, 350), fill="gray")
    source = tmp_path / "source.png"
    image.save(source)
    boxes = [{"label": "paragraph_title", "coordinate": [260, 70, 540, 115]},
             {"label": "image", "coordinate": [40, image_top, 750, 370]}]
    path = "接口说明.光接口参数.光口"
    mappings = [{"source_path": path, "target_path": path, "source_position": "1"}]
    values = {path: "FC"}
    crop = build_visual_crops(source, [path], boxes, lines, tmp_path / "crops", mappings, field_values=values)[0]
    assert crop.anchor_path == ("接口说明.接口说明" if has_secondary else "接口说明")
    assert crop.source_box == (0, 165 if has_secondary else 115, 800, 420)
    structure = mapped_source_structure(recognize_source_structure(image, lines, boxes, mappings, values), mappings)
    assert bool(structure.get("接口说明.接口说明")) is has_secondary
    html = preview_html({"sku": "sku", "values": values, "source_structure": structure,
                         "attachments": {crop.anchor_path: [crop.crop_path]}}, {}, [path])
    heading = 'data-layout-key="接口说明.接口说明"'
    assert (heading in html) is has_secondary
    if has_secondary:
        assert html.index(heading) < html.index('data-image-anchor="接口说明.接口说明"')


def test_verified_false_title_image_allows_missing_photo_region_retry(tmp_path):
    image = Image.new("RGB", (800, 600), "white")
    ImageDraw.Draw(image).rectangle((210, 90, 590, 130), fill="black")
    source = tmp_path / "source.png"
    image.save(source)
    class Layout:
        def predict(self, path, **_):
            boxes = [{"label": "image", "coordinate": [80, 20, 720, 120]}] if "retry-region" in path else [
                {"label": "header_image", "coordinate": [200, 80, 600, 140]}]
            return [type("Result", (), {"json": {"res": {"boxes": boxes}}})()]
    class Ocr:
        def analyze(self, _):
            return type("Result", (), {"lines": [OcrLine("技术参数", (198, 81, 602, 141), .99),
                OcrLine("基本信息", (20, 300, 220, 330)), OcrLine("接口说明", (230, 500, 570, 560), .99)]})()
    extractor = VisualAttachmentExtractor.__new__(VisualAttachmentExtractor)
    extractor.layout, extractor.ocr = Layout(), Ocr()
    result = extractor.extract(source, ["技术参数.基本信息.品牌", "接口说明.接口参数.光口"], tmp_path / "crops")
    assert result["title_verification"][0]["text"] == "技术参数"
    assert result["retry_regions"][0]["source_box"] == (0, 141, 800, 300)
    assert result["crops"][0]["anchor_path"] == "技术参数"
    assert result["uncovered_images"] == []


@pytest.mark.parametrize("label", ["text", "table"])
def test_text_only_retry_does_not_invent_image_and_requires_review(tmp_path, label):
    source = _source(tmp_path)
    class FakeLayout:
        def predict(self, *_args, **_kwargs):
            return [type("Result", (), {"json": {"res": {"boxes": [{"label": label, "score": 0.99, "coordinate": [0, 0, 800, 200]}]}}})()]
    class FakeOcr:
        def analyze(self, _path):
            return type("Result", (), {"lines": [OcrLine("技术参数", (20, 20, 220, 55)),
                OcrLine("产品名称：DAC线缆", (20, 280, 350, 310))]})()
    extractor = VisualAttachmentExtractor.__new__(VisualAttachmentExtractor)
    extractor.layout, extractor.ocr = FakeLayout(), FakeOcr()
    result = extractor.extract(source, ["技术参数.基本信息.名称"], tmp_path / "crops",
        [{"source_path": "技术参数.技术参数.产品名称", "target_path": "技术参数.基本信息.名称"}])
    assert result["crops"] == []
    assert result["retry_regions"][0]["image_count"] == 0
    assert result["detection_status"] == "needs_review"
    assert "纯文字" in result["detection_message"]
    if label == "table":
        assert result["table_verification"][0]["status"] == "unconfirmed"


@pytest.mark.parametrize("mode", ["normalized", "normal", "missing"])
def test_colored_region_retry_uses_model_box_and_original_pixels(tmp_path, mode):
    from types import SimpleNamespace
    image = Image.new("RGB", (800, 800), "#b4e1fc")
    draw = ImageDraw.Draw(image)
    draw.rectangle((100, 80, 700, 180), fill="#444444")
    draw.rectangle((100, 310, 650, 550), fill="#333333")
    source = tmp_path / "source.png"
    image.save(source)
    calls = []

    class Layout:
        def predict(self, path, **_):
            calls.append(Path(path).name)
            if "retry-region" not in path:
                boxes = [{"label": "image", "score": .95, "coordinate": [100, 80, 700, 180]}]
            elif "-background" in path and mode == "normalized":
                boxes = [{"label": "image", "score": .8, "coordinate": [180, 105, 730, 345]}]
            elif "-background" not in path and mode == "normal":
                boxes = [{"label": "image", "score": .8, "coordinate": [100, 25, 650, 265]}]
            else:
                boxes = []
            return [SimpleNamespace(json={"res": {"boxes": boxes}})]

    lines = [OcrLine("技术参数", (250, 20, 550, 55)), OcrLine("结构参数", (20, 260, 220, 285)),
             OcrLine("材料：LSZH", (20, 600, 300, 625)), OcrLine("名称：线缆", (20, 650, 300, 675)),
             OcrLine("品牌：BOYANG", (20, 700, 350, 725))]
    extractor = VisualAttachmentExtractor.__new__(VisualAttachmentExtractor)
    extractor.layout, extractor.ocr = Layout(), SimpleNamespace(analyze=lambda _: SimpleNamespace(lines=lines))
    result = extractor.extract(source, ["技术参数.结构参数.材料", "技术参数.基本信息.名称", "技术参数.基本信息.品牌"],
                               tmp_path / "crops")
    assert any("-background" in call for call in calls) is (mode != "normal")
    if mode == "missing":
        assert result["detection_status"] == "needs_review"
        assert any(item.get("reason") == "layout_retry_missing" for item in result["uncovered_images"])
    else:
        structural = next(crop for crop in result["crops"] if crop["anchor_path"] == "技术参数.结构参数")
        assert structural["source_box"] == (0, 285, 800, 600)
        assert Image.open(structural["crop_path"]).tobytes() == image.crop(structural["source_box"]).tobytes()
        detected = next(box for box in result["detections"] if box.get("detection_source", "").startswith("region_"))
        assert detected["coordinate"] == [100, 310, 650, 550]
        assert detected["detection_source"] == ("region_background_retry" if mode == "normalized" else "region_retry")
        assert not result["uncovered_images"]
    assert Image.open(source).tobytes() == image.tobytes()


def test_background_retry_does_not_turn_colored_text_into_a_picture():
    from features.product_detail.visual_attachment_service import _background_layout_retry
    image = Image.new("RGB", (800, 150), "#b4e1fc")
    ImageDraw.Draw(image).rectangle((50, 60, 700, 90), fill="black")
    assert _background_layout_retry(image, [OcrLine("正文内容", (45, 55, 705, 95))], (0, 0)) is None


def test_table_verification_requires_complete_ordered_data_cells():
    values = {"技术参数.衰减.衰减": '{"type":"table","rows":[["频率","衰减"],["100","1.13dB"],["1","23"]]}'}
    def lines(cells):
        return [OcrLine(text, (20 + i * 150, 100, 130 + i * 150, 125)) for i, text in enumerate(cells)]
    assert _table_row_evidence(lines(["100", "1.13 dB"]), values)[0]["row_index"] == 1
    for cells in (["频率", "衰减"], ["100"], ["1.13dB", "100"], ["100", "1.13DB"], ["100", "-1.13dB"], ["12", "3"]):
        assert _table_row_evidence(lines(cells), values) == []
    low_confidence = lines(["100", "1.13dB"])
    low_confidence[0].confidence = 0.5
    assert _table_row_evidence(low_confidence, values) == []


def test_mixed_table_retries_missing_top_image_even_with_lower_image(tmp_path):
    source = _source(tmp_path)
    class Layout:
        def predict(self, path, **_kwargs):
            boxes = ([{"label": "header_image", "score": .95, "coordinate": [80, 45, 720, 145]}]
                     if "retry-region" in path else [
                         {"label": "table", "score": .9, "coordinate": [20, 100, 780, 400]},
                         {"label": "image", "score": .9, "coordinate": [80, 450, 720, 510]}])
            return [type("Result", (), {"json": {"res": {"boxes": boxes}}})()]
    class Ocr:
        def analyze(self, _path):
            return type("Result", (), {"lines": [OcrLine("技术参数", (20, 20, 220, 55)),
                OcrLine("基本信息", (20, 220, 220, 250)), OcrLine("品牌：博扬", (20, 260, 220, 290)),
                OcrLine("100", (20, 330, 120, 350)), OcrLine("1.13", (200, 330, 300, 350)),
                OcrLine("结构", (20, 410, 220, 440))]})()
    extractor = VisualAttachmentExtractor.__new__(VisualAttachmentExtractor)
    extractor.layout, extractor.ocr = Layout(), Ocr()
    values = {"技术参数.基本信息.品牌": "博扬", "技术参数.结构.结构": "图",
              "技术参数.衰减.衰减": '{"type":"table","rows":[["频率","衰减"],["100","1.13"]]}'}
    result = extractor.extract(source, values, tmp_path / "crops", field_values=values)
    assert len(result["crops"]) == 2
    assert result["crops"][0]["source_box"] == (0, 55, 800, 220)
    assert result["table_verification"][0]["status"] == "mixed"
    assert result["table_verification"][0]["matched_rows"][0]["field_path"] == "技术参数.衰减.衰减"


def test_table_labelled_drawing_needs_model_confirmation_and_is_protected(tmp_path):
    source = _source(tmp_path, line_y=320)
    class Layout:
        def predict(self, path, **_kwargs):
            boxes = ([{"label": "image", "score": .95, "coordinate": [80, 32, 720, 132]}]
                     if "retry-region" in path else [
                         {"label": "image", "score": .9, "coordinate": [80, 120, 720, 240]},
                         {"label": "table", "score": .9, "coordinate": [80, 280, 720, 380]}])
            return [type("Result", (), {"json": {"res": {"boxes": boxes}}})()]
    class Ocr:
        def analyze(self, _path):
            return type("Result", (), {"lines": [OcrLine("技术参数", (20, 20, 220, 55)),
                OcrLine("基本信息", (20, 480, 220, 510))]})()
    extractor = VisualAttachmentExtractor.__new__(VisualAttachmentExtractor)
    extractor.layout, extractor.ocr = Layout(), Ocr()
    result = extractor.extract(source, ["技术参数.基本信息.品牌"], tmp_path / "crops", field_values={})
    assert result["crops"][0]["source_box"] == (0, 55, 800, 480)
    assert result["table_verification"][0]["status"] == "image"


def test_record_attachment_renders_before_text_without_duplicate_label(tmp_path):
    image = tmp_path / "interface.png"
    Image.new("RGB", (320, 120), "#cbd5e1").save(image)
    attachment = "接口说明.光接口参数.光接口参数"
    text = "接口说明.光接口参数.工作波长"
    template = TemplateConfig(sections=[SectionConfig(
        "接口说明.光接口参数", "光接口参数", primary="接口说明",
        fields=[FieldConfig(attachment, "光接口参数"), FieldConfig(text, "工作波长")],
    )])
    record = ProductRecord(0, "SKU", "", "", "", {}, {}, {text: "1310nm"}, {attachment: [str(image)]})

    rendered = PageRenderer().html(record, template).html

    assert rendered.index("record-field-images") < rendered.index("1310nm")
    assert 'alt="光接口参数"' in rendered
    assert rendered.count('class="field-label-title field-label-title-four"') == 1
