import io
import json

import pytest
from PIL import Image, ImageDraw

from components.pipeline_models import OcrLine
from features.product_detail.image_caption_service import caption_color, caption_kind, leading_dimension_captions, match_caption_fields, split_figure_captions


@pytest.mark.parametrize("gap,expected", [(70, True), (71, False)])
def test_leading_dimension_caption_accepts_at_most_seventy_pixel_gap(gap, expected):
    image = Image.new("RGB", (800, 500), "white")
    line = OcrLine("含挂耳尺寸：480×45×180mm", (70, 250, 450, 270), .99)
    notes = leading_dimension_captions(image, [line], 200, 270 + gap)
    assert bool(notes) is expected


@pytest.mark.parametrize("extra_artwork,expected", [(False, 2), (True, 0)])
def test_detach_only_independent_key_value_lines_after_figure(extra_artwork, expected):
    image = Image.new("RGB", (800, 480), "white")
    lines = [
        OcrLine("485", (373, 301, 424, 332), .99),
        OcrLine("含挂耳尺寸：宽485×深135×高45(mm)", (187, 353, 622, 382), .99),
        OcrLine("备注：尺寸仅供参考", (72, 410, 729, 435), .99),
    ]
    if extra_artwork:
        ImageDraw.Draw(image).line((100, 450, 340, 450), fill="black")
    _, notes, _ = split_figure_captions(image, lines, 330, 478)
    assert [note["text"] for note in notes] == [line.text for line in lines[1:1 + expected]]


@pytest.mark.parametrize("confidence", [.85, .99])
def test_captions_below_device_with_wide_gap_and_clipped_dimension_label(confidence):
    image = Image.new("RGB", (800, 560), "white")
    draw = ImageDraw.Draw(image)
    draw.rectangle((373, 349, 424, 371), fill="black")
    draw.rectangle((186, 419, 615, 438), fill="black")
    draw.rectangle((94, 473, 706, 492), fill="black")
    lines = [
        OcrLine("485", (373, 348, 425, 376), .99),
        OcrLine("含挂耳尺寸：宽485mm", (185, 417, 616, 441), confidence),
        OcrLine("备注：尺寸仅供参考", (93, 471, 707, 494), .99),
    ]
    box, notes, safe = split_figure_captions(image, lines, 362, 540)
    assert box == (0, 413, 800, 498) and safe
    assert [line["text"] for line in notes] == ([line.text for line in lines[1:]] if confidence >= .95 else [])


def test_device_box_containing_caption_leaves_it_in_device_crop():
    image = Image.new("RGB", (800, 400), "white")
    line = OcrLine("尺寸：宽100mm", (200, 250, 600, 275), .99)
    assert split_figure_captions(image, [line], 290, 380, figure_top=100) == (None, [], True)


@pytest.mark.parametrize("inside_text", ["S/N:1910210002", "尺寸：宽100mm"])
def test_inside_caption_does_not_block_independent_caption_below_device(inside_text):
    image = Image.new("RGB", (750, 600), "white")
    lines = [
        OcrLine(inside_text, (300, 270, 460, 290), .99),
        OcrLine("备注：手工测量模块尺寸仅供参考，请以实物参数为准", (170, 459, 580, 479), .9999),
    ]
    draw = ImageDraw.Draw(image)
    for line in lines:
        left, top, right, bottom = line.bbox
        draw.rectangle((left, top, right - 1, bottom - 1), fill="black")
    box, captions, safe = split_figure_captions(image, lines, 396, 571, figure_top=233)
    assert safe and box == (0, 455, 750, 483)
    assert [item["text"] for item in captions] == [lines[1].text]


def test_caption_before_parameter_rows_in_same_blue_box():
    image = Image.new("RGB", (750, 560), "white")
    draw = ImageDraw.Draw(image)
    lines = [
        OcrLine("225mm", (193, 339, 267, 368), .999),
        OcrLine("温馨提示：此业务卡仅支持O波段功率放大", (193, 399, 559, 421), .988),
        OcrLine("品牌", (48, 462, 103, 496), .999),
        OcrLine("BOYANG博扬", (266, 466, 444, 492), .998),
        OcrLine("设备尺寸：177mm×20mm×225mm", (51, 502, 484, 530), .999),
    ]
    for line in lines:
        left, top, right, bottom = line.bbox
        draw.rectangle((left, top, right - 1, bottom - 1), fill="black")
    box, captions, safe = split_figure_captions(image, lines, 365, 560, figure_top=169)
    assert safe and box == (0, 395, 750, 425)
    assert [item["text"] for item in captions] == [lines[1].text]
    assert caption_kind(captions[0]) == "other"


def test_caption_replaces_only_an_exact_unambiguous_displayed_parameter():
    path = "技术参数.物理特性.整机尺寸"
    other = "技术参数.外观.整机尺寸"
    values = {path: "长10mm", other: "长11mm"}
    captions = {"image": ["含挂耳尺寸：长10mm"]}
    aliases = {path: ["含挂耳尺寸"], other: ["含挂耳尺寸"]}
    attachments = {"技术参数": ["image"]}

    assert set(match_caption_fields(values, attachments, captions, aliases)) == {path}
    assert not match_caption_fields({**values, other: "长10mm"}, attachments, captions, aliases)
    assert not match_caption_fields(values, {}, captions, aliases)


def test_reassigned_technical_screenshot_renders_dimensions_from_above_and_note_from_below(tmp_path):
    from features.product_detail.batch_service import _prepare_reassigned_technical_crops, _technical_asset

    source = tmp_path / "original.png"
    image = Image.new("RGB", (800, 650), "white")
    draw = ImageDraw.Draw(image)
    draw.rectangle((37, 311, 744, 541), fill="gray")
    lines = [
        {"text": "含挂耳尺寸(宽*深*高)：481*199*44mm", "bbox": [35, 222, 440, 246], "confidence": .99},
        {"text": "不含挂耳尺寸(宽*深*高)：438*199*44mm", "bbox": [35, 270, 462, 294], "confidence": .99},
        {"text": "备注：商品尺寸仅供参考", "bbox": [203, 558, 597, 575], "confidence": .99},
    ]
    for line in lines:
        left, top, right, bottom = line["bbox"]
        draw.rectangle((left, top, right - 1, bottom - 1), fill="black")
    image.save(source)
    ocr_path = tmp_path / "ocr.json"
    ocr_path.write_text(json.dumps(lines), encoding="utf-8")
    box = [0, 201, 800, 599]
    original_crop = str(tmp_path / "interval.png")
    image.crop(box).save(original_crop)
    asset = {"id": "crop", "origin": "extracted", "anchor": "技术参数", "decision": "keep",
             "reviewed_decision": True, "source_box": box, "path": original_crop, "captions": []}
    crop = {"crop_path": original_crop, "anchor_path": "技术参数", "source_box": box, "figure": None}
    record = {"original": str(source), "technical_image_mode": "screenshot", "assets": [asset],
              "manifest": {"ocr_path": str(ocr_path), "crops": [crop], "detections": [
                  {"label": "image", "coordinate": [37, 311, 745, 542], "score": .98}]}}

    _prepare_reassigned_technical_crops(record, tmp_path)
    selected = _technical_asset(record)
    assert selected["path"] == asset["device_crop"] and asset["original_crop"] == original_crop
    with Image.open(selected["path"]) as device:
        assert device.size == (800, 231)
    assert [line["text"] for line in selected["captions"]] == [line["text"] for line in lines]
    assert [caption_kind(line) for line in selected["captions"]] == ["dimension", "dimension", "note"]


@pytest.mark.parametrize("line,kind,color", [
    ({"text": "含挂耳尺寸：长10mm", "color": "#000000"}, "dimension", "#b92b29"),
    ({"text": "备注：尺寸仅供参考", "color": "#b92b29"}, "note", "#000000"),
    ("注:尺寸仅供参考", "note", "#000000"),
    ("检测结果：尺寸与标注一致", "other", "#000000"),
    ("尺寸:注释见第二页", "dimension", "#b92b29"),
    ("实际尺寸 长10mm", "dimension", "#b92b29"),
    ("注 尺寸仅供参考", "note", "#000000"),
    ("长140×宽110×高30(mm)", "dimension", "#b92b29"),
    ("备注：长宽高以实物为准", "note", "#000000"),
    ("重量约1kg", "other", "#000000"),
])
def test_caption_classifies_by_label_or_colonless_line(line, kind, color):
    assert caption_kind(line) == kind
    assert caption_color(line) == color


def test_centered_captions_can_be_recovered_when_ocr_omits_colon():
    image = Image.new("RGB", (800, 400), "white")
    lines = [
        OcrLine("外形尺寸 宽100mm", (260, 260, 540, 285), .99),
        OcrLine("注 尺寸仅供参考", (220, 310, 580, 335), .99),
    ]
    box, captions, safe = split_figure_captions(image, lines, 240, 370)
    assert box == (0, 256, 800, 339) and safe
    assert [caption_kind(line) for line in captions] == ["dimension", "note"]


@pytest.mark.parametrize("interruption", [False, True])
def test_centered_dimension_and_note_are_recognized_across_an_interruption(interruption):
    image = Image.new("RGB", (800, 580), "white")
    dimension = OcrLine("长140×宽110×高30(mm)", (255, 491, 544, 515), .999)
    note = OcrLine("备注：单位为mm，请以实物参数为准", (73, 537, 728, 557), .999)
    lines = [OcrLine("30", (271, 448, 308, 478), .999), dimension, note]
    if interruption:
        lines.insert(2, OcrLine("单模双纤", (340, 519, 460, 532), .999))
    lines.extend([
        OcrLine("品牌：博扬", (23, 561, 150, 575), .999),
        OcrLine("备注：蓝框外的参数", (275, 578, 525, 598), .999),
    ])
    for line in lines:
        ImageDraw.Draw(image).rectangle(line.bbox, fill="black")

    box, captions, safe = split_figure_captions(image, lines, 473, 576)

    assert safe is not interruption
    assert box == (None if interruption else (0, 487, 800, 557))
    assert [caption["text"] for caption in captions] == [dimension.text, note.text]


def test_note_is_still_recognized_when_the_first_line_is_not_a_caption():
    image = Image.new("RGB", (800, 400), "white")
    lines = [OcrLine("单模双纤", (340, 260, 460, 282), .99),
             OcrLine("备注：以实物为准", (260, 310, 540, 330), .99)]

    box, captions, safe = split_figure_captions(image, lines, 240, 380)

    assert not safe and box is None
    assert [caption["text"] for caption in captions] == [lines[1].text]


def test_parameter_chart_jpegs_keep_full_color_sampling_through_stitching(tmp_path):
    from PIL.JpegImagePlugin import get_sampling
    from components.image_stitcher import ImageStitcher
    from features.product_detail.renderer import image_bytes

    image = Image.new("RGB", (100, 50), "white")
    ImageDraw.Draw(image).line((10, 10, 80, 10), fill="#b92b29", width=2)
    encoded = image_bytes(image, "jpg")
    with Image.open(io.BytesIO(encoded)) as page:
        assert get_sampling(page) == 0
    source = tmp_path / "page.jpg"
    source.write_bytes(encoded)
    target = ImageStitcher().stitch_images([source, source], tmp_path / "full.jpg", subsampling=0)
    with Image.open(target) as full:
        assert get_sampling(full) == 0


def test_renderer_places_captions_after_their_image_and_counts_confirmed_field(tmp_path, monkeypatch):
    from features.product_detail import renderer
    from features.product_detail.product_detail_service import _preview_render_input

    monkeypatch.setattr(renderer, "match_image_fields", lambda *_: {})
    path = "技术参数.物理特性.整机尺寸"
    image_path = str(tmp_path / "figure.png")
    Image.new("RGB", (800, 240), "white").save(image_path)
    record, template = _preview_render_input({
        "sku": "test",
        "values": {path: "长10mm"},
        "attachments": {"技术参数": [image_path]},
        "image_field_aliases": {path: ["含挂耳尺寸"]},
        "image_captions": {image_path: [{"text": "含挂耳尺寸：长10mm", "color": "#007ece"}, "备注：仅供参考"]},
    }, {
        "text_defaults": {"caption": {"style": {"font_family": "Microsoft YaHei UI", "font_size": 25}}},
        "scope_overrides": {"技术参数": {"caption": {
            "style": {"font_weight": 400, "color": "#123456"},
            "box": {"space_before": 10, "space_after": 16},
            "content_layout": {"vertical_gap": 12},
        }}},
    }, [path])
    record.require_complete_parameters = True

    markup = renderer.PageRenderer().html(record, template, embed_builtin_fonts=False).html

    image = markup.index('class="field-image record-field-image"')
    first = markup.index('data-caption-type="dimension" style="color:#b92b29">含挂耳尺寸：长10mm')
    second = markup.index('data-caption-type="note" style="color:#000000">备注：仅供参考')
    assert image < first < second
    assert markup.count('class="pdg-image-caption"') == 2
    assert f'data-image-covered-field="{path}"' in markup
    assert "font-family:Microsoft YaHei UI," in markup
    assert "font-size:25px;color:#123456;font-weight:400" in markup
    assert "padding-top:10px;padding-bottom:16px;row-gap:12px;" in markup
    assert template.to_dict()["text_defaults"]["caption"]["box"]["space_after"] == 50
