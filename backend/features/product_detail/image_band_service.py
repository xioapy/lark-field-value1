"""确认生成布局中图片区域的浅色背景。"""

import json
from pathlib import Path

import cv2
import numpy as np
from PIL import Image

from features.shared.parameter_path import parse_parameter_path
from .models import ImageBand
from .visual_attachment_service import _horizontal_rule_span, _horizontal_rule_y, _normalized


def _hex(rgb) -> str:
    return "#" + "".join(f"{int(channel):02x}" for channel in rgb)


def _line_style(row, width: int) -> tuple[float, float, str]:
    gray = cv2.cvtColor(row[None, :, :], cv2.COLOR_RGB2GRAY)[0]
    start, end = _horizontal_rule_span(gray < 100, max(1, round(width * .8)))
    return start / width, (end - start) / width, _hex(np.median(row[start:end], axis=0))


def _image_band(image, pixels, box, title, lines) -> ImageBand | None:
    _, top, _, bottom = box
    width, height = image.size
    if not 0 <= top < bottom <= height:
        return None
    reach = max(12, width // 8)
    upper = _horizontal_rule_y(image, max(0, top - reach), top, reverse=True)
    lower = _horizontal_rule_y(image, bottom, min(height, bottom + reach))
    if upper is None or lower is None or lower - upper < 6:
        return None

    # 两条线内侧和整段的左右边缘应当都是同一底色。
    margin = max(1, width // 50)
    interior = pixels[upper + 1:lower]
    samples = [interior[1:5], interior[-5:-1], interior[:, :margin], interior[:, -margin:]]
    color = np.rint(np.median(samples[0].reshape(-1, 3), axis=0)).astype(int)
    if color.min() < 200 or color.min() >= 250 or any(
        np.mean(np.max(np.abs(sample - color), axis=2) <= 5) < .9 for sample in samples
    ):
        return None

    title_norm = _normalized(title)
    heading_top = max((line["bbox"][1] for line in lines
                       if title_norm and _normalized(line["text"]) == title_norm and line["confidence"] >= .95
                       and upper < line["bbox"][1] < line["bbox"][3] <= top
                       and top - line["bbox"][3] <= 8), default=None)
    content_top = top if heading_top is None else heading_top
    return ImageBand(_hex(color), _line_style(pixels[upper], width), _line_style(pixels[lower], width),
                     (content_top - upper - 1) / width, (lower - bottom) / width, heading_top is not None)


def _rendered_image_edges(path: str):
    try:
        with Image.open(path) as image:
            image.thumbnail((400, 400))
            pixels = np.asarray(image.convert("RGBA"), dtype=np.int16)
    except (OSError, ValueError):
        return None
    height, width = pixels.shape[:2]
    if min(height, width) < 20:
        return None
    inset, strip = max(1, width // 100), max(3, width // 25)
    body = pixels[height // 20:height - height // 20]
    edges = np.concatenate((body[:, inset:inset + strip], body[:, -inset - strip:-inset]), axis=1)
    return edges, strip


def _rendered_image_color(path: str) -> str | None:
    sampled = _rendered_image_edges(path)
    if sampled is None:
        return None
    edges, strip = sampled
    color = np.rint(np.median(edges[:, :, :3], axis=(0, 1))).astype(int)
    if not 200 <= color.min() < 252:
        return None
    matches = (edges[:, :, 3] >= 250) & (np.max(np.abs(edges[:, :, :3] - color), axis=2) <= 4)
    if min(matches[:, :strip].mean(), matches[:, strip:].mean()) < .85:
        return None
    return _hex(color)


def rendered_technical_background(paths: list[str], main_png_paths: set[str]) -> str | None:
    """直接取实际技术参数截图左右边缘的代表色，不限制通道、亮度或色差。"""
    if not paths or main_png_paths.intersection(paths):
        return None
    sampled = [_rendered_image_edges(path) for path in paths]
    if any(item is None or np.any((item[0][:, :, 3] >= 250).mean(axis=0) < .85) for item in sampled):
        return None
    pixels = np.concatenate([edges[:, :, :3].reshape(-1, 3) for edges, _strip in sampled])
    return _hex(np.rint(np.median(pixels, axis=0)))


def rendered_image_only_background(paths: list[str], main_png_paths: set[str]) -> str | None:
    """仅在所有实际截图的浅色底一致时，填充纯图片一级。"""
    if not paths or main_png_paths.intersection(paths):
        return None
    colors = [_rendered_image_color(path) for path in paths]
    if any(color is None for color in colors):
        return None
    rgb = np.array([[int(color[i:i + 2], 16) for i in (1, 3, 5)] for color in colors])
    if np.max(np.ptp(rgb, axis=0)) > 4:
        return None
    return _hex(np.rint(np.median(rgb, axis=0)))


def rendered_interface_bands(attachments) -> dict[str, ImageBand]:
    """只从生成布局实际展示的接口说明附件取色。"""
    bands = {}
    for anchor, paths in attachments.items():
        parts = parse_parameter_path(anchor)
        if not parts or parts[0] != "接口说明" or len(parts) > 2 or not paths:
            continue
        colors = {_rendered_image_color(path) for path in paths}
        if None not in colors and len(colors) == 1:
            bands[anchor] = ImageBand(colors.pop(), None, None, 0, 0, len(parts) == 2)
    return bands


def record_image_bands(record, attachments) -> dict[str, ImageBand]:
    """保留其他一级区域原有的拼接图背景规则。"""
    assets = [asset for asset in record["assets"] if asset.get("origin") == "extracted" and asset.get("source_box")
              and asset["decision"] == "keep" and attachments.get(asset["anchor"]) == [asset["path"]]
              and len(parse_parameter_path(asset["anchor"])) in {1, 2}
              and parse_parameter_path(asset["anchor"])[0] != "接口说明"]
    if not assets or not record.get("original"):
        return {}
    ocr_path = record.get("manifest", {}).get("ocr_path")
    try:
        lines = json.loads(Path(ocr_path).read_text(encoding="utf-8")) if ocr_path else []
    except (OSError, ValueError):
        lines = []
    try:
        with Image.open(record["original"]) as source:
            image = source.convert("RGB")
    except OSError:
        return {}
    pixels = np.asarray(image)
    return {asset["anchor"]: band for asset in assets
            if (band := _image_band(image, pixels, asset["source_box"], asset.get("title", ""), lines)) is not None}
