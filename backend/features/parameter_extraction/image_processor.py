"""
图片处理服务
"""
from pathlib import Path
from typing import Literal, Optional

from components import (
    DetailImageLocator,
    ImageStitcher,
    OcrEngine,
    PaddleOcrEngine,
    PaddleOcrEnginePool,
)
from components.windows_filename_sort import sort_windows_filenames
from config import settings


class ImageProcessor:
    """图片处理器"""

    def __init__(
        self,
        mode: Literal["sku", "long-image"] = "long-image",
        lark_mode: Literal["sku", "long-image"] = "sku",
        max_candidates: int = 6,
        confidence_threshold: float = 0.65,
        locator_ocr_concurrency: int = 3,
        ocr_engine: Optional[OcrEngine] = None,
    ):
        self.mode = mode
        self.lark_mode = lark_mode
        self.max_candidates = max_candidates
        self.confidence_threshold = confidence_threshold
        self.locator_ocr_concurrency = max(1, min(
            int(locator_ocr_concurrency),
            settings.LOCATOR_OCR_MAX_CONCURRENCY,
        ))

        # 初始化 OCR 引擎
        if ocr_engine:
            self.ocr_engine = ocr_engine
        elif self.confidence_threshold < 1.0:
            try:
                self.ocr_engine = (
                    PaddleOcrEnginePool(self.locator_ocr_concurrency)
                    if self.locator_ocr_concurrency > 1
                    else PaddleOcrEngine()
                )
            except ImportError:
                print("警告: PaddleOCR 未安装，将使用无 OCR 模式")
                self.ocr_engine = None
        else:
            self.ocr_engine = None

        # 初始化图片定位器
        self.locator = DetailImageLocator(ocr_engine=self.ocr_engine)

        # 初始化图片拼接器
        self.stitcher = ImageStitcher()
        self.output_dir = settings.TASKS_DIR / "temp"
        self.output_stem = None

    def process_sku_list(
        self,
        sku_data: list[dict],
        progress_callback=None,
        activity_callback=None,
    ) -> list[dict]:
        """
        处理 SKU 列表，返回处理结果

        Args:
            sku_data: SKU 表数据，list[dict]

        Returns:
            处理结果列表，每项包含：category, long_image_path, detail_images, candidates
        """
        results = []

        total = len(sku_data)
        for index, row in enumerate(sku_data):
            # 获取分类
            category = row.get("分类") or row.get("一级") or "未分类"

            # 获取图片路径
            image_path = row.get("详情图路径") or row.get("参数图路径")
            image_source = row.get("_image_source") or "excel"
            mode = self.lark_mode if image_source == "lark" else self.mode

            if image_source == "lark" and not row.get("_force_new_images"):
                from .source_originals import copy_original_result
                original = copy_original_result({**row, "image_path": image_path or ""}, self.output_dir)
                if not original and row.get("_fill_scope_fallback"):
                    from .source_originals import _record_path
                    identity = {**row, "image_path": image_path or ""}
                    if not _record_path(identity).is_file():
                        original = copy_original_result({key: value for key, value in identity.items()
                                                         if key != "fill_source_task_id"}, self.output_dir)
                if original:
                    results.append(original)
                    if progress_callback:
                        progress_callback((index + 1) / total, f"已读取记录原图 {index + 1}/{total}")
                    continue

            if not image_path:
                results.append({
                    "category": category,
                    "sku": row.get("sku"),
                    "long_image_path": None,
                    "detail_images": [],
                    "candidates": [],
                    "error": "未找到图片路径"
                })
                if progress_callback:
                    progress_callback(
                        (index + 1) / total,
                        f"处理图片 {index + 1}/{total}",
                    )
                continue

            # 处理图片
            result = self.process_image(
                image_path,
                category=category,
                mode=mode,
                path_is_parent=image_source == "lark" and mode == "sku",
                activity_callback=(
                    lambda event, row=row, index=index, category=category: activity_callback({
                        **event,
                        "category": category,
                        "sku": row.get("sku"),
                        "sku_current": index + 1,
                        "sku_total": total,
                    })
                    if activity_callback else None
                ),
            )
            result["sku"] = row.get("sku")
            result["image_source"] = image_source
            results.append(result)

            if progress_callback:
                progress_callback(
                    (index + 1) / total,
                    f"处理图片 {index + 1}/{total}",
                )

        return results

    def process_image(
        self,
        image_path: str,
        category: Optional[str] = None,
        mode: Optional[Literal["sku", "long-image"]] = None,
        path_is_parent: bool = False,
        activity_callback=None,
    ) -> dict:
        """
        处理单个图片

        Args:
            image_path: 图片路径
            category: 分类名称

        Returns:
            处理结果
        """
        result = {
            "category": category,
            "original_path": image_path,
            "long_image_path": None,
            "source_detail_images": [],
            "detail_images": [],
            "candidates": [],
            "error": None,
        }

        path = Path(image_path)

        # 判断使用哪种模式
        selected_mode = mode or self.mode
        result["processing_mode"] = selected_mode

        if selected_mode == "long-image":
            # 参数图路径模式：直接使用
            if path.exists():
                result["long_image_path"] = str(path)
            else:
                result["error"] = f"文件不存在: {image_path}"

        else:
            # SKU 路径模式：需要定位+拼接
            try:
                result = self._process_sku_mode(
                    path,
                    result,
                    path_is_parent=path_is_parent,
                    activity_callback=activity_callback,
                )
            except Exception as e:
                result["error"] = str(e)

        return result

    def process_selected_images(
        self,
        image_path: str,
        selected_paths: list[str | Path],
        *,
        category: Optional[str] = None,
    ) -> dict:
        """按人工选择的详情图生成参数长图，不再执行自动候选筛选。"""
        selected = sort_windows_filenames(
            [Path(path) for path in selected_paths],
            key=lambda path: path.name,
        )
        result = {
            "category": category,
            "original_path": image_path,
            "long_image_path": None,
            "source_detail_images": [str(path) for path in selected],
            "detail_images": [str(path) for path in selected],
            "candidates": [
                {"path": str(path), "confidence": None, "reason": "人工选择"}
                for path in selected
            ],
            "processing_mode": "manual-selection",
            "error": None,
        }
        if not selected:
            result["error"] = "未选择参数图"
            return result
        missing = [str(path) for path in selected if not path.is_file()]
        if missing:
            result["error"] = f"人工选择的图片不存在: {missing[0]}"
            return result
        try:
            output_path = self.output_dir / f"{self.output_stem or Path(image_path).stem}_manual_long.jpg"
            output_path.parent.mkdir(parents=True, exist_ok=True)
            result["long_image_path"] = self.stitcher.stitch_images(selected, output_path)
        except Exception as error:
            result["error"] = f"拼接失败: {error}"
        return result

    def process_candidate_images(
        self,
        image_path: str,
        candidate_paths: list[Path],
        *,
        category: Optional[str] = None,
    ) -> dict:
        """没有详情目录时，仍按标准定位规则自动选图并拼接。"""
        candidates = self.locator.find_tech_spec_images_in_paths(
            candidate_paths,
            max_candidates=self.max_candidates,
            confidence_threshold=self.confidence_threshold,
            ocr_concurrency=self.locator_ocr_concurrency,
        )
        candidates = sort_windows_filenames(candidates, key=lambda item: item.path.name)
        result = {
            "category": category,
            "original_path": image_path,
            "long_image_path": None,
            "source_detail_images": [str(path) for path in candidate_paths],
            "detail_images": [str(item.path) for item in candidates],
            "candidates": [
                {"path": str(item.path), "confidence": item.confidence, "reason": item.reason}
                for item in candidates
            ],
            "processing_mode": "fallback-auto",
            "error": None,
        }
        if candidates:
            try:
                output_path = self.output_dir / f"{self.output_stem or Path(image_path).stem}_long.jpg"
                output_path.parent.mkdir(parents=True, exist_ok=True)
                result["long_image_path"] = self.stitcher.stitch_candidates(candidates, output_path)
            except Exception as error:
                result["error"] = f"拼接失败: {error}"
        return result

    def _process_sku_mode(
        self,
        detail_path: Path,
        result: dict,
        *,
        path_is_parent: bool = False,
        activity_callback=None,
    ) -> dict:
        """SKU 路径模式处理"""
        # 从详情图路径解析出父目录
        parent = detail_path if path_is_parent else detail_path.parent

        # 查找详情目录和技术参数图
        detail_dir, candidates = self.locator.locate_from_parent_path(
            parent,
            max_candidates=self.max_candidates,
            confidence_threshold=self.confidence_threshold,
            ocr_concurrency=self.locator_ocr_concurrency,
            progress_callback=activity_callback,
        )

        result["detail_dir"] = str(detail_dir) if detail_dir else None
        if detail_dir:
            supported_suffixes = {".jpg", ".jpeg", ".png", ".webp"}
            result["source_detail_images"] = [
                str(path)
                for path in sort_windows_filenames(
                    (
                        path
                        for path in detail_dir.iterdir()
                        if path.is_file() and path.suffix.lower() in supported_suffixes
                    ),
                    key=lambda path: path.name,
                )
            ]
        result["candidates"] = [
            {
                "path": str(c.path),
                "confidence": c.confidence,
                "reason": c.reason,
                "keywords": c.ocr_keywords,
                "decision": c.decision,
                "score_detail": c.score_detail,
                "matched_titles": list(c.matched_titles),
            }
            for c in candidates
        ]

        # 定位器按置信度返回候选图，用于决定选取哪些图片；拼接顺序则必须
        # 按文件名自然排序，以保持和 Windows 资源管理器一致的浏览顺序。
        candidates = sort_windows_filenames(
            candidates,
            key=lambda candidate: candidate.path.name,
        )
        result["detail_images"] = [str(c.path) for c in candidates]

        # 拼接为长图
        if candidates:
            try:
                output_path = self.output_dir / f"{self.output_stem or detail_path.stem}_long.jpg"
                output_path.parent.mkdir(parents=True, exist_ok=True)

                long_path = self.stitcher.stitch_candidates(candidates, output_path)
                result["long_image_path"] = long_path
            except Exception as e:
                result["error"] = f"拼接失败: {e}"

        return result

    def process_batch(
        self,
        sku_data: list[dict],
        progress_callback=None,
        activity_callback=None,
    ) -> list[dict]:
        """
        批量处理图片

        Args:
            sku_data: SKU 数据列表
            progress_callback: 进度回调函数

        Returns:
            处理结果列表
        """
        return self.process_sku_list(
            sku_data,
            progress_callback=progress_callback,
            activity_callback=activity_callback,
        )

    def get_long_images(self, results: list[dict]) -> list[str]:
        """从处理结果中提取所有长图路径"""
        return [
            r["long_image_path"]
            for r in results
            if r.get("long_image_path")
        ]


def create_image_processor(
    *,
    sku_image_mode: Literal["sku", "long-image"] = "long-image",
    lark_image_mode: Literal["sku", "long-image"] = "sku",
    locator_ocr_concurrency: int = 3,
) -> ImageProcessor:
    """按服务端统一配置创建图片处理器，供所有任务类型复用。"""
    return ImageProcessor(
        mode=sku_image_mode,
        lark_mode=lark_image_mode,
        max_candidates=settings.MAX_CANDIDATES,
        confidence_threshold=settings.CONFIDENCE_THRESHOLD,
        locator_ocr_concurrency=locator_ocr_concurrency,
    )
