import pytest
from PIL import Image, ImageDraw
from components.pipeline_models import OcrLine
from features.product_detail.image_caption_service import split_figure_captions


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


