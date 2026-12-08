"""详情图与参数图预览元数据测试。"""

from pathlib import Path
from types import SimpleNamespace

from PIL import Image

from components.image_locator import ImageCandidate
from components.windows_filename_sort import sort_windows_filenames
from features.parameter_extraction.image_processor import ImageProcessor
from features.workflow.task_executor import TaskExecutor


def _image(path: Path, size: tuple[int, int]) -> None:
    Image.new("RGB", size, "white").save(path)


def test_windows_filename_sort_matches_explorer_order_for_parameter_images(tmp_path):
    filenames = [
        "详情5-1.jpg",
        "详情10.jpg",
        "详情4-1.jpg",
        "详情2.jpg",
        "详情5.jpg",
        "详情4.jpg",
        "DETAIL2.JPG",
        "detail2.png",
    ]
    paths = [tmp_path / filename for filename in filenames]

    sorted_names = [
        path.name
        for path in sort_windows_filenames(paths, key=lambda path: path.name)
    ]

    assert [name for name in sorted_names if name.startswith("详情")] == [
        "详情2.jpg",
        "详情4.jpg",
        "详情4-1.jpg",
        "详情5.jpg",
        "详情5-1.jpg",
        "详情10.jpg",
    ]
    assert sorted_names.index("DETAIL2.JPG") < sorted_names.index("detail2.png")


def test_sku_processing_keeps_all_source_detail_images(monkeypatch, tmp_path):
    detail_dir = tmp_path / "APP"
    detail_dir.mkdir()
    first = detail_dir / "APP详情1.jpg"
    second = detail_dir / "APP详情2.png"
    tenth = detail_dir / "APP详情10.jpg"
    ignored = detail_dir / "说明.txt"
    _image(first, (100, 200))
    _image(second, (120, 220))
    _image(tenth, (130, 230))
    ignored.write_text("not an image", encoding="utf-8")

    processor = ImageProcessor(ocr_engine=SimpleNamespace())
    candidate = ImageCandidate(first, 0.9, ["参数"], "测试候选")
    monkeypatch.setattr(
        processor.locator,
        "locate_from_parent_path",
        lambda *_args, **_kwargs: (detail_dir, [candidate]),
    )
    monkeypatch.setattr(
        processor.stitcher,
        "stitch_candidates",
        lambda *_args, **_kwargs: str(tmp_path / "long.jpg"),
    )

    result = processor.process_image(
        str(tmp_path),
        category="E1倒换设备",
        mode="sku",
        path_is_parent=True,
    )

    assert result["source_detail_images"] == [str(first), str(second), str(tenth)]
    assert result["detail_images"] == [str(first)]


def test_sku_processing_stitches_selected_candidates_in_natural_filename_order(
    monkeypatch, tmp_path
):
    """候选图虽然按置信度选取，但长图必须按 Windows 式自然文件名顺序拼接。"""
    detail_dir = tmp_path / "APP"
    detail_dir.mkdir()
    image_04 = detail_dir / "详情4.jpg"
    image_04_1 = detail_dir / "详情4-1.jpg"
    image_05 = detail_dir / "详情5.jpg"
    image_05_1 = detail_dir / "详情5-1.jpg"
    for image in (image_04, image_04_1, image_05, image_05_1):
        _image(image, (100, 200))

    processor = ImageProcessor(ocr_engine=SimpleNamespace())
    # 模拟定位器按置信度返回的顺序，故意与文件名自然顺序不同。
    candidates = [
        ImageCandidate(image_05_1, 0.95, ["参数"], "最高分"),
        ImageCandidate(image_04, 0.90, ["参数"], "次高分"),
        ImageCandidate(image_05, 0.85, ["参数"], "第三名"),
        ImageCandidate(image_04_1, 0.80, ["参数"], "第四名"),
    ]
    monkeypatch.setattr(
        processor.locator,
        "locate_from_parent_path",
        lambda *_args, **_kwargs: (detail_dir, candidates),
    )
    stitched_paths = []

    def stitch(selected_candidates, *_args, **_kwargs):
        stitched_paths.extend(str(candidate.path) for candidate in selected_candidates)
        return str(tmp_path / "long.jpg")

    monkeypatch.setattr(processor.stitcher, "stitch_candidates", stitch)

    result = processor.process_image(
        str(tmp_path), mode="sku", path_is_parent=True
    )

    expected = [str(image_04), str(image_04_1), str(image_05), str(image_05_1)]
    assert result["detail_images"] == expected
    assert stitched_paths == expected


def test_manual_selection_stitches_paths_in_natural_filename_order(monkeypatch, tmp_path):
    image_04 = tmp_path / "详情4.jpg"
    image_04_1 = tmp_path / "详情4-1.jpg"
    image_05 = tmp_path / "详情5.jpg"
    image_05_1 = tmp_path / "详情5-1.jpg"
    for image in (image_04, image_04_1, image_05, image_05_1):
        _image(image, (100, 200))
    processor = ImageProcessor(ocr_engine=SimpleNamespace())
    stitched_paths = []

    def stitch(paths, *_args, **_kwargs):
        stitched_paths.extend(str(path) for path in paths)
        return str(tmp_path / "manual-long.jpg")

    monkeypatch.setattr(processor.stitcher, "stitch_images", stitch)
    result = processor.process_selected_images(
        str(tmp_path / "source"),
        [image_05_1, image_05, image_04_1, image_04],
        category="设备",
    )

    assert result["processing_mode"] == "manual-selection"
    expected = [str(image_04), str(image_04_1), str(image_05), str(image_05_1)]
    assert result["detail_images"] == expected
    assert stitched_paths == expected


def test_image_metadata_exposes_detail_and_parameter_kinds(tmp_path):
    detail = tmp_path / "APP详情1.jpg"
    candidate = tmp_path / "APP详情2.jpg"
    long_image = tmp_path / "sku_long.jpg"
    _image(detail, (100, 200))
    _image(candidate, (110, 210))
    _image(long_image, (110, 410))

    executor = TaskExecutor.__new__(TaskExecutor)
    images = executor._build_image_metadata([{
        "processing_mode": "sku",
        "category": "E1倒换设备",
        "sku": "1001",
        "original_path": str(tmp_path),
        "source_detail_images": [str(detail), str(candidate)],
        "detail_images": [str(candidate)],
        "long_image_path": str(long_image),
    }])

    assert [image["kind"] for image in images] == [
        "detail",
        "detail",
        "parameter",
        "parameter",
    ]
    assert [image["label"] for image in images] == [
        "原始详情图",
        "原始详情图",
        "定位参数图",
        "拼接参数长图",
    ]
