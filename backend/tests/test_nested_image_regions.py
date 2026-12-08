from PIL import Image, ImageDraw
import pytest

from components.pipeline_models import OcrLine
from features.product_detail.visual_attachment_service import _verify_nested_images, build_visual_crops


@pytest.mark.parametrize("evidence", ["heading", "body"])
def test_nested_image_restores_boundary_without_cutting_figure(tmp_path, evidence):
    image = Image.new("RGB", (800, 1000), "white")
    draw = ImageDraw.Draw(image)
    draw.rectangle((30, 110, 770, 290), fill="gray")
    paths = ["接口说明.E1接口参数.阻抗"]
    lines = [OcrLine("接口说明", (20, 40, 200, 60), .99)]
    if evidence == "heading":
        draw.rectangle((20, 350, 180, 365), fill="#007ece")
        lines.append(OcrLine("E1接口参数", (20, 350, 200, 370), .99))
    else:
        lines.extend(OcrLine("阻抗：75Ω", (20, y, 200, y + 20), .99) for y in (350, 390, 430))
    detections = [{"label": "image", "coordinate": [20, 90, 780, 900], "score": .53},
                  {"label": "image", "coordinate": [10, 100, 790, 300], "score": .57}]
    checked = _verify_nested_images(image, detections, lines, paths, [])
    assert checked[0]["label"] == "text_region"
    assert checked[1]["label"] == "image"
    assert detections[0]["label"] == "image"  # 原始检测证据不被原地改写。
    source = tmp_path / "source.png"
    image.save(source)
    crops = build_visual_crops(source, paths, detections, lines, tmp_path / "crops")
    assert len(crops) == 1
    assert crops[0].source_box == (0, 60, 800, 350)
    assert crops[0].stop_text


@pytest.mark.parametrize("case", ["graphic", "upper_graphic", "no_evidence", "internal_label", "partial_overlap"])
def test_nested_image_preserves_composite_and_uncertain_regions(case):
    image = Image.new("RGB", (800, 1000), "white")
    draw = ImageDraw.Draw(image)
    draw.rectangle((20, 350, 180, 365), fill="#007ece")
    lines = [OcrLine("E1接口参数", (20, 350, 200, 370), .99)]
    child = [10, 100, 790, 300]
    if case == "graphic":
        draw.rectangle((100, 500, 400, 650), fill="black")
    elif case == "upper_graphic":
        child[1] = 120
        draw.rectangle((100, 91, 400, 115), fill="black")
    elif case == "no_evidence":
        lines = []
    elif case == "internal_label":
        child[3] = 450
    else:
        child[0] = 400
    boxes = [{"label": "image", "coordinate": [20, 90, 780, 900]},
             {"label": "image", "coordinate": child}]
    assert _verify_nested_images(image, boxes, lines, ["接口说明.E1接口参数.阻抗"], [])[0]["label"] == "image"
