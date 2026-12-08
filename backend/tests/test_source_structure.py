from types import SimpleNamespace

import pytest
from PIL import Image, ImageDraw

from components.pipeline_models import OcrLine
from features.product_detail import source_structure_service as structure
from features.product_detail.product_detail_service import preview_html
from features.product_detail.visual_attachment_service import build_visual_crops


@pytest.mark.parametrize("title", ["接口说明", "接口示意图"])
@pytest.mark.parametrize("mapped_primary", ["接口说明", "接口信息"])
@pytest.mark.parametrize("image_top", [110, 145])
def test_image_only_secondary_survives_crop_mapping_and_render(tmp_path, title, mapped_primary, image_top):
    image = Image.new("RGB", (800, 600), "white")
    draw = ImageDraw.Draw(image)
    draw.rectangle((20, 100, 220, 124), fill="#007ece")
    draw.rectangle((20, 350, 220, 374), fill="#007ece")
    source = tmp_path / "source.png"
    image.save(source)
    path = f"{mapped_primary}.光接口参数.波长"
    rules = [{"source_path": "接口说明.光接口参数.波长", "target_path": path, "source_position": "1"}]
    lines = [OcrLine("接口说明", (200, 20, 600, 55)), OcrLine(title, (20, 100, 220, 125)),
             OcrLine("光接口参数", (20, 350, 220, 375)), OcrLine("波长：1310nm", (20, 400, 300, 425))]
    figures = [{"label": "image", "score": .99, "coordinate": [50, image_top, 740, 300]}]
    values = {path: "1310nm"}
    evidence = structure.recognize_source_structure(image, lines, figures, rules, values)
    assert evidence[f"接口说明.{title}"] is True
    mapped = structure.mapped_source_structure(evidence, rules)
    assert mapped[f"{mapped_primary}.{title}"] is True
    anchor = f"{mapped_primary}.{title}"
    crops = build_visual_crops(source, list(values), figures, lines, tmp_path / "crops", rules, field_values=values)
    assert len(crops) == 1 and crops[0].anchor_path == anchor
    assert crops[0].source_box == (0, 125, 800, 350)
    mapped[anchor] = True
    html = preview_html({"sku": "s", "values": values, "source_structure": mapped,
                         "attachments": {anchor: [crops[0].crop_path]}}, {}, list(values))
    assert html.index(f'data-original-title="{mapped_primary}"') < html.index(f'data-layout-key="{anchor}"')
    assert html.index(f'data-layout-key="{anchor}"') < html.index(f'data-image-anchor="{anchor}"')
    assert "1310nm" in html
    assert values == {path: "1310nm"}
    assert f'data-layout-key="{anchor}.{title}"' not in html


def test_image_only_secondary_is_recognized_when_parameters_move_to_different_primaries(tmp_path):
    image = Image.new("RGB", (800, 600), "white")
    draw = ImageDraw.Draw(image)
    for top in (100, 350):
        draw.rectangle((20, top, 220, top + 24), fill="#007ece")
    source = tmp_path / "source.png"
    image.save(source)
    paths = ["技术参数.基本信息.品牌", "接口说明.光接口参数.波长"]
    mappings = [
        {"source_path": "技术参数.基本信息.品牌", "target_path": paths[0], "source_position": "1"},
        {"source_path": "技术参数.光接口参数.波长", "target_path": paths[1], "source_position": "2"},
    ]
    lines = [OcrLine("技术参数", (200, 20, 600, 55)), OcrLine("设备示意图", (20, 100, 220, 125)),
             OcrLine("基本信息", (20, 350, 220, 375))]
    figures = [{"label": "image", "score": .99, "coordinate": [50, 145, 740, 300]}]
    crop, = build_visual_crops(source, paths, figures, lines, tmp_path / "crops", mappings)
    assert crop.anchor_path == "技术参数.设备示意图"
    assert crop.mapping_source == "nearest_heading"
    assert crop.source_box == (0, 125, 800, 350)


@pytest.mark.parametrize("primary, secondary, expected", [
    ("接口参数", "接口示意图", "接口说明.接口示意图"),
    ("接口参数", "接口参数", "接口说明.接口说明"),
    ("接口说明", "接口参数", "接口说明.接口参数"),
    ("产品规格信息", "产品规格信息", "技术参数.技术参数"),
])
def test_configured_primary_keeps_image_only_secondary(tmp_path, primary, secondary, expected):
    image = Image.new("RGB", (800, 600), "white")
    draw = ImageDraw.Draw(image)
    for top in (100, 350):
        draw.rectangle((20, top, 220, top + 24), fill="#007ece")
    source = tmp_path / "source.png"
    image.save(source)
    lines = [OcrLine(primary, (280, 20, 520, 55)), OcrLine(secondary, (20, 100, 220, 125)),
             OcrLine("光接口参数", (20, 350, 220, 375))]
    detections = [{"label": "doc_title", "coordinate": [280, 20, 520, 55]},
                  {"label": "image", "score": .99, "coordinate": [50, 145, 740, 300]}]
    columns = [f"{expected.split('.')[0]}.光接口参数.波长"]
    evidence = structure.recognize_source_structure(image, lines, detections, [], {}, columns)
    assert evidence == {f"{primary}.{secondary}": True}
    assert structure.mapped_source_structure(evidence, [], columns) == {expected: True}
    crop, = build_visual_crops(source, columns, detections, lines, tmp_path / "crops")
    assert crop.anchor_path == expected


@pytest.mark.parametrize("at_end", [False, True])
def test_image_only_secondary_follows_the_preceding_source_heading(tmp_path, at_end):
    image = Image.new("RGB", (800, 600), "white")
    top = 420 if at_end else 180
    draw = ImageDraw.Draw(image)
    for y in (70, 350, top):
        draw.rectangle((20, y, 220, y + 24), fill="#007ece")
    source = tmp_path / "source.png"
    image.save(source)
    values = {"技术参数.基本信息.品牌": "品牌值", "技术参数.性能.速率": "速率值"}
    rules = [{"source_path": path, "target_path": path, "source_position": str(i)} for i, path in enumerate(values)]
    lines = [OcrLine("技术参数", (200, 20, 600, 55)), OcrLine("基本信息", (20, 70, 220, 95)),
             OcrLine("性能", (20, 350, 220, 375)), OcrLine("接线图", (20, top, 220, top + 25))]
    figures = [{"label": "image", "score": .99, "coordinate": [30, top + 40, 740, top + 100]}]
    evidence = structure.recognize_source_structure(image, lines, figures, rules, values)
    mapped = structure.mapped_source_structure(evidence, rules)
    crops = build_visual_crops(source, list(values), figures, lines, tmp_path / "crops", rules, field_values=values)
    assert crops[0].anchor_path == "技术参数.接线图"
    html = preview_html({"sku": "s", "values": values, "source_structure": mapped,
                         "attachments": {crops[0].anchor_path: [crops[0].crop_path]}}, {}, list(values))
    picture = html.index('data-image-anchor="技术参数.接线图"')
    assert html.index("品牌值") < picture
    assert (html.index("速率值") < picture) is at_end


@pytest.mark.parametrize("source_title,target_title,earlier,visible,first", [
    ("接口说明", "接口说明", False, True, True),
    ("接口说明", "接口说明", True, True, False),
    ("接口示意图", "接口说明", False, True, False),
    ("接口说明", "接口示意图", False, True, False),
    ("接口说明", "接口说明", False, False, False),
    ("接口说明", "接口说明", False, None, False),
])
@pytest.mark.parametrize("missing_neighbors", [False, True])
def test_only_confirmed_consecutive_same_named_heading_leads_its_primary(
        tmp_path, monkeypatch, source_title, target_title, earlier, visible, first, missing_neighbors):
    from features.product_detail import renderer
    monkeypatch.setattr(renderer, "match_image_fields", lambda *_: {})
    crop = tmp_path / "crop.png"
    Image.new("RGB", (800, 100), "red").save(crop)
    values = {"技术参数.基本信息.名称": "原名称", "接口说明.光口.波长": "1310nm", "接口说明.电源.电压": "220V"}
    rules = [{"source_path": "产品规格.产品概述.名称", "target_path": "技术参数.基本信息.名称"},
             {"source_path": "技术参数.光口.波长", "target_path": "接口说明.光口.波长"},
             {"source_path": "技术参数.电源.电压", "target_path": "接口说明.电源.电压"}]
    evidence = {"产品规格.产品概述": True, "技术参数.光口": True, "技术参数.电源": True}
    if missing_neighbors:
        evidence = {"产品规格.产品概述": True}
    if earlier:
        evidence["接口说明.前一个二级"] = True
    if visible is not None:
        evidence[f"接口说明.{source_title}"] = visible
    anchor = f"接口说明.{target_title}"
    if source_title != target_title:
        rules.append({"source_path": f"接口说明.{source_title}.说明", "target_path": anchor + ".说明"})
    leading = ["过期.过期"]
    mapped = structure.mapped_source_structure(evidence, rules, values, leading)
    assert (anchor in leading) is first
    assert "过期.过期" not in leading
    html = preview_html({"sku": "s", "values": values, "source_structure": mapped,
                         "leading_image_headings": leading,
                         "attachments": {anchor: [str(crop)]}}, {}, list(values))
    image_index = html.index(f'data-image-anchor="{anchor}"')
    optical_index, power_index = html.index("1310nm"), html.index("220V")
    if visible is True and not first and not missing_neighbors:
        assert optical_index < power_index < image_index
    else:
        assert image_index < optical_index < power_index
    assert html.index("原名称") < html.index('data-original-title="接口说明"') < image_index


@pytest.mark.parametrize("variant", ["no_peer", "no_image", "low_confidence", "internal_label", "parameter_name", "ambiguous_primary"])
def test_image_only_heading_requires_independent_visual_evidence(variant):
    image = Image.new("RGB", (800, 600), "white")
    draw = ImageDraw.Draw(image)
    title = "备注" if variant == "parameter_name" else "接口说明"
    draw.rectangle((20, 100, 220, 124), fill="#007ece")
    if variant != "no_peer":
        draw.rectangle((20, 350, 220, 374), fill="#007ece")
    path = "接口说明.光接口参数.备注"
    values = {path: "正文"}
    rules = [{"source_path": path, "target_path": path, "source_position": "1"}]
    if variant == "ambiguous_primary":
        values["其他一级.电源.电压"] = "220V"
        rules.append({"source_path": "接口说明.电源.电压", "target_path": "其他一级.电源.电压", "source_position": "2"})
    lines = [OcrLine("接口说明", (200, 20, 600, 55)),
             OcrLine(title, (20, 100, 220, 125), .7 if variant == "low_confidence" else .99),
             OcrLine("光接口参数", (20, 350, 220, 375))]
    figures = [] if variant == "no_image" else [{"label": "image", "coordinate": [20, 70 if variant == "internal_label" else 145, 740, 300]}]
    headings = structure.image_only_headings(image, lines, figures, rules, values)
    if variant == "ambiguous_primary":
        # 原图一级已确认，三级参数被分到多个一级不再改变图片标题身份。
        assert len(headings) == 1 and headings[0][2] == "接口说明.接口说明"
    else:
        assert headings == []


@pytest.mark.parametrize("color,top,confidence,expected", [
    # 完全被图片框覆盖的标题按新80%规则保护，只有少量重叠才恢复。
    ("#007ece", 120, .99, 95), ("black", 120, .99, 95),
    ("#007ece", 110, .99, 135),
    ("#007ece", 165, .99, 95), ("#007ece", 120, .7, 95),
])
def test_only_independent_blue_heading_at_image_top_can_split(tmp_path, color, top, confidence, expected):
    image = Image.new("RGB", (800, 600), "white")
    ImageDraw.Draw(image).rectangle((20, top, 220, top + 24), fill=color)
    ImageDraw.Draw(image).rectangle((20, 70, 220, 94), fill="#007ece")
    source = tmp_path / "source.png"
    image.save(source)
    paths = ["技术参数.接口匹配说明.安装方式", "技术参数.基本信息.品牌"]
    uncovered = []
    crops = build_visual_crops(source, paths,
        [{"label": "image", "score": .99, "coordinate": [20, 120, 720, 280]}],
        [OcrLine("技术参数", (200, 20, 600, 55)),
         OcrLine("基本信息", (20, 70, 220, 95)),
         OcrLine("接口匹配说明", (20, top, 220, top + 25), confidence)], tmp_path / "crops",
        uncovered_images=uncovered)
    assert len(crops) == 1
    assert uncovered == []
    assert crops[0].source_box[1] == expected
    assert crops[0].anchor_path == ("技术参数.接口匹配说明" if expected in (135, 145) else "技术参数.基本信息")


@pytest.mark.parametrize("oversized", [False, True])
def test_verified_table_separates_images_under_same_heading(tmp_path, oversized):
    source = tmp_path / "source.png"
    Image.new("RGB", (800, 600), "white").save(source)
    path = "技术参数.性能.表格"
    values = {path: '{"type":"table","rows":[["频率","功率"],["100","8.62"]]}'}
    figures = [{"label": "image", "coordinate": [50, 80, 700, 440]}] if oversized else [
        {"label": "image", "coordinate": [50, 80, 700, 150]},
        {"label": "image", "coordinate": [50, 380, 700, 440]},
    ]
    uncovered = []
    crops = build_visual_crops(source, [path], [*figures,
        {"label": "table", "coordinate": [50, 210, 700, 300]},
    ], [OcrLine("技术参数", (200, 20, 600, 55)),
        OcrLine("100", (60, 250, 150, 275)), OcrLine("8.62", (350, 250, 450, 275))],
        tmp_path / "crops", field_values=values, uncovered_images=uncovered)
    assert [crop.source_box for crop in crops] == [(0, 55, 800, 210), (0, 300, 800, 600)]
    assert all(not (crop.source_box[1] < 300 and crop.source_box[3] > 210) for crop in crops)
    assert uncovered == []


@pytest.mark.parametrize("same_primary,extra_name,expected_secondary", [(False, False, True), (False, True, True), (True, False, False), (True, True, True)])
def test_visible_original_structure_decides_duplicate_levels(same_primary, extra_name, expected_secondary):
    image = Image.new("RGB", (800, 600), "white")
    secondary = "技术参数" if same_primary else "性能参数"
    path = f"技术参数.{secondary}.{secondary}"
    lines = [OcrLine("技术参数", (200, 20, 600, 55))]
    if not same_primary or extra_name:
        lines.append(OcrLine(secondary, (20, 80, 220, 110)))
    lines.append(OcrLine((secondary + "：" if extra_name else "") + "完整值", (20, 140, 400, 170)))
    rules = [{"source_path": path, "target_path": path}]
    result = structure.recognize_source_structure(image, lines, [], rules, {path: "完整值"})
    assert result[path] is extra_name
    if same_primary:
        assert result["技术参数.技术参数"] is expected_secondary
    record = {"sku": "sample", "values": {path: "完整值"}, "source_structure": result}
    html = preview_html(record, {}, [path])
    assert ('data-layout-kind="label"' in html) is extra_name
    assert ('data-layout-kind="section-title"' in html) is expected_secondary


def test_missing_or_conflicting_evidence_keeps_both_names():
    path = "技术参数.性能参数.性能参数"
    assert 'data-layout-kind="label"' in preview_html({"sku": "s", "values": {path: "值"}}, {}, [path])
    assert structure.mapped_source_structure({"原图.甲.甲": False, "原图.乙.乙": True}, [
        {"source_path": "原图.甲.甲", "target_path": path},
        {"source_path": "原图.乙.乙", "target_path": path},
    ]) == {}


def test_image_only_secondary_keeps_case_and_ignores_other_sku_rules():
    evidence = {"接口说明.USB示意图": True}
    assert structure.mapped_source_structure(evidence, []) == evidence
    rules = [{"source_path": "接口说明.光口.参数", "target_path": "接口信息.光口.参数", "source_position": "1"},
             {"source_path": "接口说明.USB示意图.参数", "target_path": "其他一级.其他二级.参数"}]
    assert structure.mapped_source_structure(evidence, rules) == {"接口信息.USB示意图": True}


def test_current_primary_image_heading_survives_unrelated_source_primary(tmp_path):
    image = Image.new("RGB", (800, 600), "white")
    draw = ImageDraw.Draw(image)
    for y in (100, 350):
        draw.rectangle((20, y, 220, y + 24), fill="#007ece")
    source = tmp_path / "source.png"
    image.save(source)
    path = "接口说明.光接口参数.波长"
    values = {path: "1310nm"}
    rules = [{"source_path": "技术参数.光接口参数.波长", "target_path": path, "source_position": "1"}]
    lines = [OcrLine("接口说明", (200, 20, 600, 55)), OcrLine("接口说明", (20, 100, 220, 125)),
             OcrLine("光接口参数", (20, 350, 220, 375)), OcrLine("波长：1310nm", (20, 400, 300, 425))]
    figures = [{"label": "image", "score": .99, "coordinate": [50, 145, 740, 300]}]
    evidence = structure.recognize_source_structure(image, lines, figures, rules, values)
    mapped = structure.mapped_source_structure(evidence, rules, values)
    anchor = "接口说明.接口说明"
    assert mapped[anchor] is True
    crops = build_visual_crops(source, list(values), figures, lines, tmp_path / "crops", rules, field_values=values)
    assert crops[0].anchor_path == anchor
    html = preview_html({"sku": "s", "values": values, "source_structure": mapped,
                         "attachments": {anchor: [crops[0].crop_path]}}, {}, list(values))
    assert html.index('data-original-title="接口说明"') < html.index(f'data-layout-key="{anchor}"')
    assert html.index(f'data-layout-key="{anchor}"') < html.index(f'data-image-anchor="{anchor}"')


def test_current_primary_does_not_override_ambiguous_or_explicit_primary_mapping():
    evidence = {"接口说明.接口说明": True}
    path = "接口说明.光接口参数.波长"
    rules = [{"source_path": "接口说明.光口.波长", "target_path": "其他一级.光口.波长", "source_position": "1"}]
    assert structure.mapped_source_structure(evidence, rules, [path]) == {"其他一级.接口说明": True}
    rules.append({"source_path": "接口说明.电源.电压", "target_path": "第三一级.电源.电压", "source_position": "2"})
    assert structure.mapped_source_structure(evidence, rules, [path]) == {}
    assert structure.mapped_source_structure(evidence, [{"source_path": "技术参数.光口.波长", "target_path": path}],
                                              ["其他一级.光口.波长"]) == {}


@pytest.mark.parametrize("primary", ["接口说明", "连接信息"])
def test_empty_parameter_primary_still_owns_its_image_secondary(tmp_path, monkeypatch, primary):
    from features.product_detail import renderer
    monkeypatch.setattr(renderer, "match_image_fields", lambda *_: {})
    image = Image.new("RGB", (800, 700), "white")
    draw = ImageDraw.Draw(image)
    for top in (100, 430):
        draw.rectangle((20, top, 220, top + 24), fill="#007ece")
    draw.rectangle((50, 480, 740, 620), fill="red")
    source = tmp_path / 'source.png'
    image.save(source)
    name = "技术参数.基本信息.名称"
    empty = f"{primary}.光接口参数.波长"
    values = {name: "测试设备"}
    fields = [name, empty]
    rules = [{"source_path": name, "target_path": name, "source_position": "1"}]
    lines = [OcrLine("技术参数", (200, 20, 600, 60)), OcrLine("基本信息", (20, 100, 220, 125)),
             OcrLine("名称：测试设备", (20, 150, 400, 175)), OcrLine(primary, (200, 350, 600, 390)),
             OcrLine(primary, (20, 430, 220, 455))]
    figures = [{"label": "image", "score": .99, "coordinate": [50, 480, 740, 620]}]
    evidence = structure.recognize_source_structure(image, lines, figures, rules, values, fields)
    anchor = f"{primary}.{primary}"
    assert evidence[anchor] is True and f"技术参数.{primary}" not in evidence
    mapped = structure.mapped_source_structure(evidence, rules, fields)
    crops = build_visual_crops(source, fields, figures, lines, tmp_path / 'crops', rules, field_values=values)
    assert len(crops) == 1 and crops[0].anchor_path == anchor
    html = preview_html({"sku": "test", "values": values, "source_structure": mapped,
                         "attachments": {anchor: [crops[0].crop_path]}}, {}, fields)
    assert f'data-image-anchor="{anchor}"' in html
    assert f'data-layout-key="技术参数.{primary}"' not in html


@pytest.mark.parametrize("has_secondary", [False, True])
@pytest.mark.parametrize("target_secondary", ["技术参数", "基本信息"])
def test_mapped_names_keep_original_visible_level_count(has_secondary, target_secondary):
    source, target = "产品规格.产品规格.名称", f"技术参数.{target_secondary}.名称"
    rules = [{"source_path": source, "target_path": target, "source_position": "1"}]
    lines = [OcrLine("产品规格", (200, 20, 600, 55))]
    if has_secondary:
        lines.append(OcrLine("产品规格", (20, 80, 220, 110)))
    lines.append(OcrLine("名称：光端机", (20, 140, 400, 170)))
    values = {target: "光端机"}
    evidence = structure.recognize_source_structure(Image.new("RGB", (800, 600), "white"), lines, [], rules, values)
    mapped = structure.mapped_source_structure(evidence, rules, values)
    assert mapped[f"技术参数.{target_secondary}"] is has_secondary
    html = preview_html({"sku": "s", "values": values, "source_structure": mapped}, {}, [target])
    assert 'data-original-title="技术参数"' in html
    assert ('data-layout-kind="section-title"' in html) is (has_secondary or target_secondary != "技术参数")
    assert 'data-layout-kind="label"' in html and "光端机" in html
    assert values == {target: "光端机"}


def test_uncertain_same_named_title_or_label_cannot_be_omitted():
    image = Image.new("RGB", (800, 600), "white")
    path = "技术参数.技术参数.技术参数"
    rules = [{"source_path": path, "target_path": path}]
    for uncertain in ("技术参数", "技术参数：完整值"):
        result = structure.recognize_source_structure(image, [
            OcrLine("技术参数", (200, 20, 600, 55)),
            OcrLine(uncertain, (20, 80, 400, 110), .7),
            OcrLine("完整值", (20, 140, 400, 170)),
        ], [], rules, {path: "完整值"})
        assert path not in result
        if uncertain == "技术参数":
            assert "技术参数.技术参数" not in result


def test_general_category_mapping_cannot_add_layout_decisions_for_other_sku_fields():
    path = "技术参数.性能参数.性能参数"
    other = "技术参数.其他标题.参数"
    rules = [{"source_path": path, "target_path": path, "source_position": "1"},
             {"source_path": "技术参数.技术参数.参数", "target_path": other}]
    lines = [OcrLine("技术参数", (200, 20, 600, 55)),
             OcrLine("性能参数", (20, 80, 220, 110)), OcrLine("完整值", (20, 140, 400, 170))]
    result = structure.recognize_source_structure(Image.new("RGB", (800, 600), "white"), lines, [], rules, {path: "完整值", other: "值"})
    mapped = structure.mapped_source_structure(result, rules)
    assert mapped[path] is False
    assert mapped["技术参数.性能参数"] is True
    assert "技术参数.其他标题" not in mapped


def test_blue_text_at_image_top_without_peer_heading_stays_inside_image(tmp_path):
    source = tmp_path / "source.png"
    image = Image.new("RGB", (800, 600), "white")
    ImageDraw.Draw(image).rectangle((20, 120, 220, 144), fill="#007ece")
    image.save(source)
    crops = build_visual_crops(source, ["技术参数.USB.数量"],
        [{"label": "image", "coordinate": [20, 120, 720, 280]}],
        [OcrLine("技术参数", (200, 20, 600, 55)), OcrLine("USB", (20, 120, 220, 145))], tmp_path / "crops")
    assert crops[0].source_box[1] == 55


def test_structure_cache_rejects_changed_original_or_catalog(tmp_path, monkeypatch):
    monkeypatch.setattr(structure.settings, "TASKS_DIR", tmp_path / "tasks")
    source = tmp_path / "source.png"
    source.write_bytes(b"source-version-1")
    rows = [SimpleNamespace(source_task_id="task1", source_path="P.S.S", parameter_value="值", position=1)]
    manifest = {"source_path": str(source), "source_structure": {"P.S.S": False}}
    structure.save_source_structure("SKU", rows, manifest)
    assert structure.load_source_structure("SKU", rows) == manifest["source_structure"]
    structure.save_source_structure("SKU", rows, {"crops": [{"anchor_path": "P"}], "annotated_path": "manual.png"})
    assert structure.load_source_structure("SKU", rows) == manifest["source_structure"]
    rows[0].source_task_id = "task2"
    assert structure.load_source_structure("SKU", rows) == {}
    rows[0].source_task_id = "task1"
    source.write_bytes(b"source-version-2")
    assert structure.load_source_structure("SKU", rows) == {}


def test_hidden_covered_fields_do_not_create_empty_heading(tmp_path, monkeypatch):
    from features.product_detail import renderer
    crop = tmp_path / "crop.png"
    Image.new("RGB", (80, 40), "red").save(crop)
    path = "技术参数.空分组.安装方式"
    monkeypatch.setattr(renderer, "match_image_fields", lambda *_: {path: {"value": "螺纹"}})
    record = {"sku": "s", "values": {path: "螺纹", "技术参数.图片组.品牌": "B"},
              "attachments": {"技术参数.图片组": [str(crop)]}}
    html = preview_html(record, {}, list(record["values"]))
    assert f'data-image-covered-field="{path}"' in html
    assert 'data-layout-key="技术参数.空分组"' not in html
    assert 'data-image-anchor="技术参数.图片组"' in html


def test_batch_original_cache_rejects_changed_feishu_image_directory(tmp_path, monkeypatch):
    from features.product_detail.batch_service import _cached_original
    monkeypatch.setattr(structure.settings, 'TASKS_DIR', tmp_path / 'tasks')
    source = tmp_path / 'source.png'
    source.write_bytes(b'original')
    rows = [SimpleNamespace(source_task_id='task1', source_file='', source_path='P.S.N', parameter_value='v', position=1)]
    query = SimpleNamespace(all=lambda: rows)
    query.filter = lambda *_: query
    db = SimpleNamespace(query=lambda *_: query)
    structure.save_source_structure('SKU', rows, {'source_path':str(source), 'source_structure':{}}, image_path='current-directory')
    assert _cached_original(db, {'sku':'SKU','image_path':'current-directory'}) == source
    assert _cached_original(db, {'sku':'SKU','image_path':'changed-directory'}) is None
