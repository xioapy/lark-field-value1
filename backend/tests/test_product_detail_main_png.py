from PIL import Image, ImageDraw
import pytest

from components.pipeline_models import OcrLine
from features.product_detail.main_png_service import prepare_main_png
from features.product_detail.visual_attachment_service import _include_dimension_marks, _refine_figure_height, build_visual_crops


def test_chooses_first_transparent_png_in_main_folder_order(tmp_path):
    main = tmp_path / "01主图"
    later = tmp_path / "02主图"
    detail = tmp_path / "详情"
    for folder in (main, later, detail):
        folder.mkdir()
    Image.new("RGB", (16, 16), "white").save(main / "00.png")
    Image.new("RGBA", (16, 16)).save(main / "0.png")
    (main / "0-1.png").write_bytes(b"corrupt")
    image = Image.new("RGBA", (16, 16))
    ImageDraw.Draw(image).rectangle((3, 4, 11, 10), fill="#007ece")
    image.putpixel((5, 0), (0, 126, 206, 1))
    image.putpixel((5, 3), (0, 126, 206, 1))
    image.putpixel((4, 14), (0, 126, 206, 16))
    image.putpixel((1, 15), (0, 126, 206, 21))
    for path in (main / "1.png", main / "1-1.png", main / "10.png", later / "0.png", detail / "0.png"):
        image.save(path)
    selected = prepare_main_png(str(tmp_path), tmp_path / "result.png")
    assert selected == main / "1.png"
    with Image.open(tmp_path / "result.png") as rendered:
        assert rendered.size == (16, 11)
        assert rendered.getchannel("A").getbbox() == (3, 1, 12, 9)
        assert rendered.getpixel((5, 1)) == (0, 126, 206, 1)
        assert rendered.getpixel((3, 2)) == (0, 126, 206, 255)


def test_keeps_full_technical_crop_and_records_caption_and_figure(tmp_path):
    source = tmp_path / "source.png"
    image = Image.new("RGB", (800, 600), "white")
    draw = ImageDraw.Draw(image)
    draw.rectangle((80, 88, 719, 204), fill="gray")
    draw.rectangle((80, 400, 720, 520), fill="gray")
    image.save(source)
    boxes = [{"label": "image", "coordinate": [80, 100, 720, 205]},
             {"label": "image", "coordinate": [80, 400, 720, 520]}]
    lines = [OcrLine("技术参数", (290, 20, 510, 60)),
             OcrLine("尺寸：20mm", (280, 222, 520, 250)),
             OcrLine("接口说明", (290, 330, 510, 370))]
    paths = ["技术参数.基本信息.尺寸", "接口说明.接口参数.接口"]

    uncovered = []
    selected = build_visual_crops(source, paths, boxes, lines, tmp_path / "selected", detach_captions=True,
                                  uncovered_images=uncovered)

    assert [crop.anchor_path for crop in selected] == ["技术参数", "接口说明"]
    technical = selected[0]
    assert technical.source_box == (0, 60, 800, 330)
    assert [line["text"] for line in technical.captions] == ["尺寸：20mm"]
    assert technical.caption_box == (0, 218, 800, 254)
    assert technical.caption_split_safe
    assert technical.figure == {"source_width": 800, "vertical_limits": (60, 218),
                                "boxes": [{"box": (80, 100, 720, 205), "score": 0}]}
    assert technical.device_box == (80, 88, 720, 205)
    with Image.open(technical.device_crop) as device:
        assert device.size == (800, 117)
        assert device.tobytes() == image.crop((0, 88, 800, 205)).tobytes()
    assert selected[1].device_crop == ""
    assert uncovered == []

    duplicate = {"label": "header_image", "coordinate": [80, 105, 720, 208], "score": -1}
    device_crops = build_visual_crops(source, paths, [*boxes, duplicate], lines, tmp_path / "device",
                                     detach_captions=True, uncovered_images=uncovered)
    assert device_crops[0].device_box == technical.device_box
    assert device_crops[0].source_box == technical.source_box
    assert device_crops[0].captions == technical.captions
    assert device_crops[1].source_box == selected[1].source_box
    assert uncovered == []


def test_height_refinement_expands_light_cover_and_stops_before_caption():
    image = Image.new("RGB", (800, 440), "#f5f8fa")
    draw = ImageDraw.Draw(image)
    draw.polygon([(250, 160), (550, 160), (590, 199), (210, 199)], fill="#e8edf1")
    draw.rectangle((210, 200, 589, 320), fill="#848484")
    draw.rectangle((250, 321, 550, 329), fill="#d9dfe2")
    draw.rectangle((270, 330, 540, 347), fill="#333333")
    draw.line((30, 150, 770, 150), fill="black")
    caption = OcrLine("整机尺寸：123mm", (270, 330, 541, 348), .99)
    assert _refine_figure_height(image, (210, 200, 590, 320), (145, 400), [caption]) == (210, 160, 590, 330)


@pytest.mark.parametrize("left,right", [(0, 590), (2, 590), (210, 800), (210, 798)])
def test_height_refinement_uses_available_background_side(left, right):
    image = Image.new("RGB", (800, 440), "#f5f8fa")
    draw = ImageDraw.Draw(image)
    draw.rectangle((left, 160, right - 1, 329), fill="#848484")
    caption = OcrLine("尺寸：123mm", (left, 330, right, 348), .99)
    draw.rectangle(caption.bbox, fill="black")

    assert _refine_figure_height(image, (left, 200, right, 320), (145, 400), [caption]) == (left, 160, right, 330)


def test_height_refinement_keeps_box_when_neither_side_has_background():
    image = Image.new("RGB", (800, 440), "#848484")
    box = (2, 200, 798, 320)
    assert _refine_figure_height(image, box, (145, 400), []) == box


def test_technical_blue_box_stops_at_first_verified_two_column_parameter(tmp_path):
    source = tmp_path / "technical_table.png"
    image = Image.new("RGB", (750, 900), "white")
    draw = ImageDraw.Draw(image)
    draw.rectangle((131, 169, 619, 364), fill="gray")
    draw.rectangle((193, 399, 558, 420), fill="black")
    draw.rectangle((48, 462, 102, 495), fill="black")
    draw.rectangle((266, 466, 443, 491), fill="black")
    image.save(source)
    boxes = [{"label": "image", "coordinate": [131, 169, 620, 365]},
             {"label": "table", "coordinate": [38, 464, 712, 880]}]
    lines = [OcrLine("技术参数", (252, 41, 497, 105)),
             OcrLine("温馨提示：此业务卡仅支持O波段功率放大", (193, 399, 559, 421)),
             OcrLine("品牌", (48, 462, 103, 496)),
             OcrLine("BCYANG博扬", (266, 466, 444, 492))]
    brand = "技术参数.基本信息.品牌"

    def extract(value, folder):
        crop, = build_visual_crops(source, [brand], boxes, lines, tmp_path / folder,
                                   field_values={brand: value}, detach_captions=True)
        return crop

    confirmed = extract("BCYANG 博扬", "confirmed")
    assert confirmed.device_box == (131, 169, 620, 365)
    assert confirmed.source_box == (0, 105, 750, 462)
    assert confirmed.stop_text == "品牌"
    assert [line["text"] for line in confirmed.captions] == [lines[1].text]
    assert extract("其他品牌", "unconfirmed").source_box[3] == 900


def test_height_refinement_does_not_cross_blank_rows_to_dimension_line():
    image = Image.new("RGB", (800, 440), "white")
    draw = ImageDraw.Draw(image)
    draw.rectangle((200, 160, 600, 319), fill="#888888")
    draw.rectangle((210, 150, 590, 152), fill="#b92b29")
    draw.line((195, 323, 605, 323), fill="#b92b29")
    box = (200, 160, 601, 320)
    assert _refine_figure_height(image, box, (130, 360), []) == box


def test_device_crop_includes_dimension_labels_crossing_its_edges():
    box = (108, 202, 553, 347)
    lines = [OcrLine("产品尺寸图(mm)", (60, 147, 242, 174), .99),
             OcrLine("120mm(宽)", (548, 191, 648, 217), .99),
             OcrLine("50mm(高)", (106, 262, 198, 287), .99),
             OcrLine("133mm(长)", (333, 345, 434, 369), .99),
             OcrLine("备注：请以实际尺寸为主", (215, 393, 535, 407), .99)]
    assert _include_dimension_marks(Image.new('RGB', (750, 500)), box, lines, (98, 466)) == (106, 191, 648, 369)


@pytest.mark.parametrize("connected", [True, False])
def test_technical_crop_combines_model_boxes_only_when_the_device_connects_them(tmp_path, connected):
    source = tmp_path / "split_device.png"
    image = Image.new("RGB", (750, 570), "white")
    draw = ImageDraw.Draw(image)
    if connected:
        draw.rectangle((140, 165, 610, 519), fill="gray")
    else:
        draw.rectangle((140, 165, 610, 258), fill="gray")
        draw.rectangle((140, 295, 610, 519), fill="gray")
    image.save(source)
    boxes = [{"label": "image", "coordinate": [243, 180, 524, 249]},
             {"label": "image", "coordinate": [118, 313, 649, 390]}]
    lines = [OcrLine("技术参数", (252, 56, 492, 120))]
    crop, = build_visual_crops(source, ["技术参数.基本信息.品牌"], boxes, lines, tmp_path / "crops", detach_captions=True)
    assert crop.source_box == (0, 120, 750, 570)
    if connected:
        assert crop.device_box == (118, 165, 649, 520)
        with Image.open(crop.device_crop) as device:
            assert device.size == (750, 355)
    else:
        assert crop.device_box is None and not crop.device_crop


def test_technical_crop_recovers_connected_device_below_logo_at_model_edge(tmp_path):
    source = tmp_path / "partial_device.png"
    image = Image.new("RGB", (750, 430), "white")
    draw = ImageDraw.Draw(image)
    draw.polygon([(279, 99), (485, 99), (538, 179), (538, 331), (310, 364), (200, 300), (200, 205)], fill="gray")
    draw.rectangle((337, 151, 399, 202), fill="black")
    draw.rectangle((200, 382, 549, 400), fill="black")
    image.save(source)
    boxes = [{"label": "image", "coordinate": [279, 99, 486, 151]}]
    lines = [OcrLine("技术参数", (292, 26, 458, 73)), OcrLine("BCYANG", (337, 151, 400, 203)),
             OcrLine("备注：尺寸仅供参考", (200, 382, 550, 401))]

    crop, = build_visual_crops(source, ["技术参数.基本信息.品牌"], boxes, lines, tmp_path / "crops", detach_captions=True)

    assert crop.device_box == (200, 99, 539, 365)
    assert [line["text"] for line in crop.captions] == [lines[-1].text]
    with Image.open(crop.device_crop) as device:
        assert device.size == (750, 266)


def test_height_refinement_can_follow_the_second_span_through_an_isolated_background_row():
    image = Image.new("RGB", (800, 420), "#fffafa")
    draw = ImageDraw.Draw(image)
    draw.rectangle((220, 200, 325, 319), fill="#777777")
    draw.rectangle((370, 175, 580, 319), fill="#eee9e9")
    draw.line((370, 190, 580, 190), fill="#fdf8f8")
    draw.rectangle((350, 160, 600, 166), fill="#888888")
    assert _refine_figure_height(image, (210, 200, 590, 320), (145, 400), []) == (210, 175, 590, 320)


def test_png_in_detail_folder_cannot_replace_technical_crop(tmp_path):
    main = tmp_path / "主图"
    detail = tmp_path / "详情"
    main.mkdir()
    detail.mkdir()
    Image.new("RGB", (16, 16), "white").save(main / "1.png")
    transparent = Image.new("RGBA", (16, 16))
    ImageDraw.Draw(transparent).rectangle((2, 2, 9, 9), fill="black")
    transparent.save(detail / "1.png")

    destination = tmp_path / "result.png"
    assert prepare_main_png(str(tmp_path), destination) is None
    assert not destination.exists()


def test_main_png_spacing_defaults_and_custom_values_round_trip(tmp_path):
    from features.product_detail.models import ProductRecord, SectionConfig, TemplateConfig
    from features.product_detail.renderer import PageRenderer

    image = tmp_path / "main.png"
    Image.new("RGBA", (80, 60), "#007ece").save(image)
    record = ProductRecord(0, "sku", "", "", "", {}, {}, {}, {"技术参数": [str(image)]}, {}, {})
    record.main_png_paths = {str(image)}
    record.main_png_height = 50
    template = TemplateConfig(sections=[SectionConfig(key="技术参数.基本信息", title="基本信息", primary="技术参数")])
    renderer = PageRenderer()
    assert ".pdg-main-png,.pdg-device-crop{padding:32px 0 38px}" in renderer.html(record, template, embed_builtin_fonts=False).html
    payload = template.to_dict()
    payload["main_png_spacing"] = {"before": 0, "after": 54}
    edited = TemplateConfig.from_dict(payload)
    assert edited.to_dict()["main_png_spacing"] == payload["main_png_spacing"]
    html = renderer.html(record, edited, embed_builtin_fonts=False).html
    assert ".pdg-main-png,.pdg-device-crop{padding:0px 0 54px}" in html
    assert "--pdg-main-png-height:50px" in html
    record.main_png_paths.clear()
    record.device_crop_paths = {str(image)}
    record.image_captions = {str(image): [{"text": "尺寸：20mm"}, {"text": "备注：包含设备"}]}
    html = renderer.html(record, edited, embed_builtin_fonts=False).html
    assert 'record-field-image pdg-device-crop' in html
    assert '--pdg-main-png-height:50px' not in html
    assert html.index('record-field-image pdg-device-crop') < html.index('尺寸：20mm') < html.index('备注：包含设备')
