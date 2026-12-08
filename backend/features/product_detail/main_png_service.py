"""从 SKU 主图目录选取真实透底的 PNG。"""

import re
from pathlib import Path

from PIL import Image, ImageChops, ImageFilter

from features.parameter_extraction.image_location_parser import ImageLocationParser
from .asset_store import PIXEL_LIMIT


TECHNICAL_TITLE = "技术参数"
MAIN_PNG_KIND = "main_png"
SUBJECT_ALPHA_THRESHOLD = 16
STRONG_ALPHA_THRESHOLD = 32
SUBJECT_EDGE_PADDING = 2


def _natural_name(name):
    # 数字段单独比较，让 2 在 10 前，1 在 1-1 前。
    return tuple((1, int(part)) if part.isdecimal() else (0, part.casefold())
                 for part in re.split(r"(\d+)", name))


def _is_main_folder(path):
    return bool(re.fullmatch(r"(?:\d+[ ._-]*)?主图(?:类)?(?:[\s_.（(\-]*\d+[）)]?)?", path.name))


def _png_files(root):
    for folder, dirs, files in root.walk(on_error=lambda _: None):
        dirs[:] = sorted((name for name in dirs if not (folder / name).is_junction()),
                         key=lambda name: (_natural_name(name), name))
        for name in sorted(files, key=lambda name: (_natural_name(Path(name).stem), name)):
            path = folder / name
            if path.suffix.casefold() == ".png":
                yield path


def main_png_crop_bounds(alpha: Image.Image) -> tuple[int, int]:
    bounds = alpha.getbbox()
    if bounds is None:
        return 0, alpha.height
    soft = alpha.point(lambda value: 255 if value > SUBJECT_ALPHA_THRESHOLD else 0)
    strong = alpha.point(lambda value: 255 if value > STRONG_ALPHA_THRESHOLD else 0)
    # 较淡的像素须成片才用于定位。较实的细线及分离部件也需保留。
    subject = ImageChops.lighter(strong, soft.filter(ImageFilter.MinFilter(3))).getbbox() or soft.getbbox()
    if subject is None:
        return bounds[1], bounds[3]
    return max(bounds[1], subject[1] - SUBJECT_EDGE_PADDING), min(bounds[3], subject[3] + SUBJECT_EDGE_PADDING)


def trim_attachment_png(source_path: str, destination: Path) -> bool:
    """只去掉透明 PNG 的上下留白，保留源文件宽度。"""
    with Image.open(source_path) as source:
        if source.format != "PNG":
            return False
        if source.width * source.height > PIXEL_LIMIT:
            raise ValueError("图片超过像素限制")
        image = source.convert("RGBA")
    alpha = image.getchannel("A")
    top, bottom = main_png_crop_bounds(alpha)
    if (top, bottom) == (0, image.height):
        return False
    image.crop((0, top, image.width, bottom)).save(destination)
    return True


def prepare_main_png(image_path: str, destination: Path, *, source_copy: Path | None = None) -> Path | None:
    parsed = ImageLocationParser().parse(image_path)
    if not parsed.is_windows_path:
        return None
    root = Path(parsed.location)
    try:
        folders = [root] if _is_main_folder(root) else sorted(
            (path for path in root.iterdir() if _is_main_folder(path) and path.is_dir() and not path.is_junction()),
            key=lambda path: (_natural_name(path.name), path.name),
        )
    except OSError:
        return None
    for folder in folders:
        for candidate in _png_files(folder):
            try:
                with Image.open(candidate) as source:
                    if source.format != "PNG" or source.width * source.height > PIXEL_LIMIT:
                        continue
                    image = source.convert("RGBA")
            except (OSError, ValueError, Image.DecompressionBombError):
                continue
            alpha = image.getchannel("A")
            minimum, maximum = alpha.getextrema()
            if minimum == 255 or maximum == 0:
                continue
            top, bottom = main_png_crop_bounds(alpha)
            image.crop((0, top, image.width, bottom)).save(destination)
            if source_copy is not None:
                image.save(source_copy)
            return candidate
    return None
