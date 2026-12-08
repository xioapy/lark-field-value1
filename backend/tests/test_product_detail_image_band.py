import numpy as np
import pytest
from PIL import Image, ImageDraw

from features.product_detail.image_band_service import _image_band


@pytest.mark.parametrize("background", ["#b4e1fc", "#164266", "#ff7000", "#000000", "#ffffff"])
def test_technical_background_takes_edge_color_without_brightness_gate(tmp_path, background):
    from features.product_detail.image_band_service import rendered_technical_background
    path = tmp_path / "technical.png"
    image = Image.new("RGB", (200, 100), background)
    ImageDraw.Draw(image).rectangle((50, 10, 150, 90), fill="red")
    image.save(path)
    assert rendered_technical_background([str(path)], set()) == background
    assert rendered_technical_background([str(path)], {str(path)}) is None


def test_technical_background_uses_representative_of_both_edges(tmp_path):
    from features.product_detail.image_band_service import rendered_technical_background
    path = tmp_path / "two-edges.png"
    image = Image.new("RGB", (200, 100), "red")
    draw = ImageDraw.Draw(image)
    draw.rectangle((0, 0, 19, 99), fill="#204060")
    draw.rectangle((180, 0, 199, 99), fill="#6080a0")
    image.save(path)
    assert rendered_technical_background([str(path)], set()) == "#406080"
    assert rendered_technical_background([str(path), str(tmp_path / "missing.png")], set()) is None


@pytest.mark.parametrize("background,bottom_rule,expected", [
    ("#f4f8fb", True, "#f4f8fb"),
    ("white", True, None),
    ("#f4f8fb", False, None),
])
def test_image_band_uses_two_nearest_rules_and_verified_tint(background, bottom_rule, expected):
    image = Image.new("RGB", (800, 240), "white")
    draw = ImageDraw.Draw(image)
    draw.rectangle((0, 60, 799, 199), fill=background)
    for y in (30, 60, 200) if bottom_rule else (30, 60):
        draw.line((40, y, 759, y), fill="#333333")
    draw.rectangle((150, 130, 650, 185), fill="gray")
    lines = [{"text": "接口说明", "bbox": [40, 80, 145, 111], "confidence": .99}]

    band = _image_band(image, np.asarray(image), (0, 111, 800, 200), "接口说明", lines)

    if expected is None:
        assert band is None
    else:
        assert band.background == expected
        assert band.include_heading
        assert band.space_before == 19 / 800
        assert band.upper == band.lower == (.05, .9, "#333333")
