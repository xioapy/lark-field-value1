from copy import deepcopy

import pytest
from PIL import Image

from features.product_detail.crop_policy import device_image_sections
from features.product_detail.batch_service import _included_assets, _needs_main_png
from features.product_detail.visual_attachment_service import build_visual_crops, OcrLine


def record():
    paths = ["技术参数.产品图", "技术参数.线稿图", "技术参数.基本信息.名称", "技术参数.结构参数", "接口说明.接线图"]
    return {"ordered_paths": paths, "view_fields": paths, "order_columns": paths,
            "values": {paths[2]: "设备"}, "assets": [
                {"id": p, "anchor": p, "origin": "extracted", "path": "full.png", "decision": "keep"} for p in paths if p.count(".") == 1]}


def test_only_image_sections_before_first_effective_text_use_device():
    row = record()
    assert device_image_sections(row) == {"技术参数.产品图", "技术参数.线稿图"}
    row["order_settings"] = {scope: {"rules": []} for scope in ("global", "minor", "sku")}
    row["order_settings"]["sku"]["rules"] = [{"kind": "secondary", "path": "技术参数.结构参数",
                                               "target": "技术参数.基本信息", "placement": "before"}]
    assert device_image_sections(row) == {"技术参数.产品图", "技术参数.线稿图", "技术参数.结构参数"}


@pytest.mark.parametrize("value", ["", " ", "-", "—", "–", None])
def test_placeholder_values_do_not_stop_device_sections(value):
    row = record()
    row["values"]["技术参数.基本信息.名称"] = value
    assert "技术参数.结构参数" in device_image_sections(row)


def test_zero_is_a_valid_value_and_mixed_section_ends_device_prefix():
    row = record()
    row["values"] = {"技术参数.线稿图.长度": "0"}
    assert device_image_sections(row) == {"技术参数.产品图"}


def test_main_png_requires_retained_image_before_text_unless_explicitly_selected(tmp_path):
    row = record()
    path = tmp_path / "retained.png"
    Image.new("RGB", (20, 20)).save(path)
    assert _needs_main_png(row)
    later = next(asset for asset in row["assets"] if asset["anchor"] == "技术参数.结构参数")
    later["path"] = str(path)
    assert _needs_main_png(row)
    early = row["assets"][0]
    early["path"] = str(path)
    assert not _needs_main_png(row)
    early["decision"] = "exclude"
    assert _needs_main_png(row)
    early.update(anchor="技术参数", decision="keep")
    assert not _needs_main_png(row)
    row["technical_image_mode"] = "png"
    assert _needs_main_png(row)


def test_generated_assets_follow_order_and_preserve_manual_full_crop(tmp_path):
    row = record()
    full, device = tmp_path / "full.png", tmp_path / "device.png"
    Image.new("RGB", (20, 40)).save(full)
    Image.new("RGB", (20, 20)).save(device)
    for asset in row["assets"]:
        asset.update(path=str(full), original_crop=str(full), device_crop=str(device), manual_technical_bounds=True,
                     captions=[{"text": "自动图注"}], caption_warning="拆分警告")
    before = deepcopy(row)
    included = {a["anchor"]: a for a in _included_assets(row)}
    assert included["技术参数.产品图"]["path"] == str(device)
    assert included["技术参数.结构参数"]["path"] == str(full)
    assert included["技术参数.结构参数"]["captions"] == []
    assert "caption_warning" not in included["技术参数.结构参数"]
    assert row == before


def test_unmapped_figure_caption_stays_in_interval_before_parameter_body(tmp_path):
    source = tmp_path / "source.png"
    Image.new("RGB", (800, 700), "white").save(source)
    lines = [OcrLine("技术参数", (200, 10, 500, 45), .99), OcrLine("结构参数", (40, 80, 180, 110), .99),
             OcrLine("图片仅供参考", (290, 380, 510, 405), .99)]
    lines += [OcrLine(f"{name}：{value}", (40, top, 350, top + 25), .99)
              for name, value, top in [("材质", "铜", 440), ("绝缘", "PE", 485), ("护套", "PVC", 530)]]
    detections = [{"label": "image", "score": .9, "coordinate": [100, 140, 700, 360]},
                  {"label": "figure_title", "score": .9, "coordinate": [285, 375, 515, 410]}]
    paths = [f"技术参数.结构参数.{name}" for name in ("材质", "绝缘", "护套")]
    crop, = build_visual_crops(source, paths, detections, lines, tmp_path / "crops")
    assert crop.source_box == (0, 110, 800, 440)
    assert crop.stop_text == "材质：铜"
