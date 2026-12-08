"""MinerU + PaddleOCR 的确定性参数 Markdown 提取服务。"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import statistics
import subprocess
import threading
import time
import unicodedata
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import cv2
import numpy as np
from PIL import Image

from config import settings
from features.parameter_extraction.markdown_merge_service import parse_markdown, serialize_markdown
from features.parameter_extraction.ocr_markdown_converter import convert_ocr_items
from features.parameter_extraction.parameter_extractor import ExtractionOutput


ImageProgressCallback = Callable[[int, int, str, str], Awaitable[None] | None]
_OCR_GPU_LOCK = threading.Lock()


class OcrExtractionError(RuntimeError):
    """包含处理阶段与诊断目录的 OCR 提取错误。"""

    def __init__(self, image_path: str, stage: str, message: str, diagnostic_dir: Path):
        self.image_path = image_path
        self.stage = stage
        self.diagnostic_dir = diagnostic_dir
        super().__init__(
            f"图片 {Path(image_path).name} OCR {stage}失败：{message}；"
            f"诊断目录：{diagnostic_dir}"
        )


def _safe_stem(path: str) -> str:
    stem = re.sub(r"[^\w.-]+", "_", Path(path).stem, flags=re.UNICODE).strip("._") or "image"
    digest = hashlib.sha256(str(Path(path).resolve()).encode("utf-8")).hexdigest()[:10]
    return f"{stem[:60]}_{digest}"


def _as_mapping(result: Any) -> dict[str, Any]:
    if isinstance(result, dict):
        return result
    if hasattr(result, "to_dict"):
        return result.to_dict()
    if hasattr(result, "json"):
        wrapped = result.json
        if isinstance(wrapped, dict):
            return wrapped.get("res", wrapped)
    return dict(result)


def _longest_true_run(values: np.ndarray) -> int:
    indexes = np.flatnonzero(values)
    if not indexes.size:
        return 0
    groups = np.split(indexes, np.where(np.diff(indexes) != 1)[0] + 1)
    return max((len(group) for group in groups), default=0)


def _split_image(image_path: Path, output_dir: Path) -> dict[str, Any]:
    output_dir.mkdir(parents=True, exist_ok=True)
    image = Image.open(image_path).convert("RGB")
    gray = np.asarray(image.convert("L"))
    required_run = round(gray.shape[1] * settings.OCR_SPLIT_WIDTH_RATIO)
    candidate_rows = [
        y for y, row in enumerate(gray <= settings.OCR_SPLIT_DARK_THRESHOLD)
        if _longest_true_run(row) >= required_run
    ]
    line_groups: list[list[int]] = []
    for y in candidate_rows:
        if not line_groups or y > line_groups[-1][1] + 1:
            line_groups.append([y, y])
        else:
            line_groups[-1][1] = y
    cuts: list[int] = []
    last_cut = 0
    for start, end in line_groups:
        center = (start + end) // 2
        if center - last_cut < settings.OCR_MIN_SLICE_HEIGHT:
            continue
        if image.height - center < settings.OCR_MIN_SLICE_HEIGHT:
            continue
        cuts.append(center)
        last_cut = center
    boundaries = [0, *[cut + 1 for cut in cuts], image.height]
    slices: list[dict[str, Any]] = []
    for index, (top, bottom) in enumerate(zip(boundaries, boundaries[1:]), start=1):
        target = output_dir / f"part_{index:03d}.jpg"
        image.crop((0, top, image.width, bottom)).save(target, quality=95)
        slices.append({
            "index": index,
            "path": str(target),
            "top": top,
            "bottom": bottom,
            "height": bottom - top,
        })
    return {
        "input": str(image_path),
        "image_width": image.width,
        "image_height": image.height,
        "detected_line_groups": line_groups,
        "selected_cut_lines": cuts,
        "slices": slices,
    }


def _find_slice_content_list(results_root: Path, slice_name: str) -> Path:
    matches = sorted(results_root.rglob(f"{slice_name}_content_list.json"))
    if len(matches) != 1:
        raise ValueError(f"切片 {slice_name} 预期有 1 个 content_list.json，实际找到 {len(matches)} 个")
    return matches[0]


def _merge_content_lists(results_root: Path, manifest: dict[str, Any]) -> list[dict[str, Any]]:
    merged: list[dict[str, Any]] = []
    image_height = int(manifest["image_height"])
    for slice_info in sorted(manifest["slices"], key=lambda item: item["index"]):
        slice_name = f"part_{int(slice_info['index']):03d}"
        items = json.loads(_find_slice_content_list(results_root, slice_name).read_text(encoding="utf-8"))
        if not isinstance(items, list):
            raise ValueError(f"切片 {slice_name} 的 content_list 不是数组")
        for source in items:
            item = dict(source)
            item["slice_index"] = int(slice_info["index"])
            item["source_y_offset"] = int(slice_info["top"])
            bbox = item.get("bbox")
            if isinstance(bbox, list) and len(bbox) == 4:
                slice_bbox = [float(value) for value in bbox]
                original_y0 = (
                    int(slice_info["top"]) + slice_bbox[1] / 1000 * int(slice_info["height"])
                ) / image_height * 1000
                original_y1 = (
                    int(slice_info["top"]) + slice_bbox[3] / 1000 * int(slice_info["height"])
                ) / image_height * 1000
                item["slice_bbox"] = slice_bbox
                item["bbox"] = [slice_bbox[0], original_y0, slice_bbox[2], original_y1]
                item["bbox_coordinate_space"] = "normalized_0_1000_original_image"
            merged.append(item)
    return merged


def _normalize_title(text: str) -> str:
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", text)).rstrip(":：")


def _blue_ratio(image_bgr: np.ndarray, bbox: list[float]) -> float:
    height, width = image_bgr.shape[:2]
    x0, y0, x1, y1 = [int(round(value)) for value in bbox]
    pad_x = max(2, int((x1 - x0) * 0.04))
    pad_y = max(2, int((y1 - y0) * 0.12))
    crop = image_bgr[
        max(0, y0 - pad_y):min(height, y1 + pad_y),
        max(0, x0 - pad_x):min(width, x1 + pad_x),
    ]
    if crop.size == 0:
        return 0.0
    hsv = cv2.cvtColor(crop, cv2.COLOR_BGR2HSV)
    gray = cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY)
    hue, saturation, value = cv2.split(hsv)
    foreground = (gray < 230) | ((saturation >= 45) & (value < 250))
    blue = (hue >= 80) & (hue <= 130) & (saturation >= 55) & (value >= 40) & foreground
    return float(np.count_nonzero(blue) / max(int(np.count_nonzero(foreground)), 1))


def _item_text(item: dict[str, Any]) -> str | None:
    text = item.get("text")
    if isinstance(text, str) and text.strip():
        return text.strip()
    captions = item.get("image_caption")
    if isinstance(captions, list) and len(captions) == 1 and isinstance(captions[0], str):
        return captions[0].strip()
    return None


class OcrMarkdownExtractor:
    """按单 GPU 串行执行 OCR，并返回与 AI 相同的 ExtractionOutput。"""

    def __init__(self, task_id: str):
        self.task_id = task_id
        self.root = settings.TASKS_DIR / f"{task_id}_ocr"
        self.artifact_directory = None
        self.thresholds = json.loads(settings.OCR_TITLE_THRESHOLDS_FILE.read_text(encoding="utf-8"))
        self._paddle = None

    @staticmethod
    def validate_environment() -> Path:
        raw = str(settings.MINERU_EXECUTABLE or "").strip()
        if not raw:
            raise ValueError("OCR 未配置 MINERU_EXECUTABLE")
        executable = Path(raw)
        if not executable.is_file():
            raise ValueError(f"MinerU 可执行文件不存在：{executable}")
        if not settings.OCR_TITLE_THRESHOLDS_FILE.is_file():
            raise ValueError(f"OCR 标题阈值配置不存在：{settings.OCR_TITLE_THRESHOLDS_FILE}")
        return executable

    async def _notify(
        self,
        callback: ImageProgressCallback | None,
        index: int,
        total: int,
        event: str,
        detail: str,
    ) -> None:
        if callback is None:
            return
        result = callback(index, total, event, detail)
        if asyncio.iscoroutine(result):
            await result

    async def extract_many(
        self,
        targets: list[tuple[str, str]],
        *,
        max_concurrency: int = 1,
        return_exceptions: bool = False,
        on_progress: ImageProgressCallback | None = None,
        include_raw: bool = True,
        stop_on_error: bool = False,
    ) -> list[ExtractionOutput | BaseException]:
        del max_concurrency, include_raw
        results: list[ExtractionOutput | BaseException] = []
        for index, (image_path, category) in enumerate(targets):
            await self._notify(
                on_progress,
                index,
                len(targets),
                "ocr_started",
                "开始 OCR 确定性提取",
            )
            try:
                output = await asyncio.to_thread(self._extract_with_gpu_lock, image_path, category)
            except BaseException as error:
                if not return_exceptions:
                    raise
                output = error
            results.append(output)
            await self._notify(
                on_progress,
                index,
                len(targets),
                "ocr_failed" if isinstance(output, BaseException) else "ocr_completed",
                str(output) if isinstance(output, BaseException) else "OCR 提取完成",
            )
            if stop_on_error and isinstance(output, BaseException):
                results.extend(
                    RuntimeError(
                        f"图片 {Path(path).name} 因前一张图片 OCR 严格失败而未执行"
                    )
                    for path, _category in targets[index + 1:]
                )
                break
        return results

    def _extract_with_gpu_lock(self, image_path: str, category: str) -> ExtractionOutput:
        """跨任务串行占用 MinerU/PaddleOCR GPU。"""
        with _OCR_GPU_LOCK:
            return self._extract_sync(image_path, category)

    def _paddle_engine(self):
        if self._paddle is None:
            from paddleocr import PaddleOCR

            self._paddle = PaddleOCR(
                lang="ch",
                device=settings.OCR_DEVICE,
                use_doc_orientation_classify=False,
                use_doc_unwarping=False,
                use_textline_orientation=False,
            )
        return self._paddle

    def _collect_metrics(self, image_path: Path) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        image = cv2.imdecode(np.fromfile(str(image_path), dtype=np.uint8), cv2.IMREAD_COLOR)
        if image is None:
            raise ValueError(f"无法读取图片：{image_path}")
        height, width = image.shape[:2]
        results = [_as_mapping(item) for item in self._paddle_engine().predict(str(image_path))]
        if not results:
            raise ValueError("PaddleOCR 未返回文字行")
        texts = list(results[0].get("rec_texts", []))
        boxes = list(results[0].get("rec_boxes", []))
        raw: list[tuple[str, list[float]]] = []
        for index, text in enumerate(texts):
            if not isinstance(text, str) or not text.strip() or index >= len(boxes):
                continue
            source = boxes[index]
            bbox = source.tolist() if hasattr(source, "tolist") else list(source)
            if len(bbox) == 4:
                raw.append((text.strip(), [float(value) for value in bbox]))
        heights = [box[3] - box[1] for text, box in raw if len(_normalize_title(text)) >= 8 and box[3] > box[1]]
        body_height = float(statistics.median(heights or [box[3] - box[1] for _, box in raw] or [1]))
        metrics = []
        for text, bbox in raw:
            x0, y0, x1, y1 = bbox
            metrics.append({
                "text": text,
                "normalized_text": _normalize_title(text),
                "bbox": bbox,
                "center_offset_ratio": abs((x0 + x1) / 2 - width / 2) / width,
                "height_ratio": (y1 - y0) / max(body_height, 1),
                "left_margin_ratio": x0 / width,
                "blue_ratio": _blue_ratio(image, bbox),
            })
        return {"width": width, "height": height, "body_height": body_height}, metrics

    def _optimize_titles(
        self,
        items: list[dict[str, Any]],
        image_info: dict[str, Any],
        metrics: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        optimized: list[dict[str, Any]] = []
        level_one = self.thresholds["level_1"]
        level_two = self.thresholds["level_2"]
        explicit = {_normalize_title(item) for item in level_one["explicit_titles"]}
        for source in items:
            item = dict(source)
            text = _item_text(item)
            matches = []
            if text:
                matches = [m for m in metrics if m["normalized_text"] == _normalize_title(text)]
            metric = None
            if matches:
                bbox = item.get("bbox")
                y = float(bbox[1]) / 1000 * image_info["height"] if isinstance(bbox, list) and len(bbox) >= 2 else 0
                metric = min(matches, key=lambda candidate: abs(candidate["bbox"][1] - y))
            level = None
            rule = None
            if metric and _normalize_title(text or "") in explicit:
                if (
                    metric["center_offset_ratio"] <= level_one["center_offset_ratio_max"]
                    and metric["height_ratio"] >= level_one["height_ratio_min"]
                ):
                    level, rule = 1, "explicit_title_centered_large"
            if metric and level is None:
                if (
                    metric["left_margin_ratio"] <= level_two["left_margin_ratio_max"]
                    and metric["blue_ratio"] >= level_two["blue_ratio_min"]
                ):
                    level, rule = 2, "left_aligned_blue"
            if level and metric:
                optimized.append({
                    "type": "title",
                    "text": text,
                    "text_level": level,
                    "bbox": source.get("bbox"),
                    "slice_index": source.get("slice_index"),
                    "source_y_offset": source.get("source_y_offset"),
                    "title_optimization": {"rule": rule, **metric},
                })
                if source.get("type") == "image":
                    item["image_caption"] = []
                    optimized.append(item)
            else:
                optimized.append(item)
        return optimized

    def _write_json(self, path: Path, value: Any) -> None:
        path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    def _extract_sync(self, image_path: str, category: str) -> ExtractionOutput:
        del category
        diagnostic_dir = self.root / _safe_stem(image_path)
        diagnostic_dir.mkdir(parents=True, exist_ok=True)
        stage = "初始化"
        started = time.monotonic()
        try:
            executable = self.validate_environment()
            source = Path(image_path)
            if not source.is_file():
                raise ValueError(f"输入图片不存在：{source}")
            stage = "切图"
            slices_dir = (self.artifact_directory / "image" / "ocr" / _safe_stem(image_path)
                          if self.artifact_directory is not None else diagnostic_dir / "slices")
            manifest = _split_image(source, slices_dir)
            manifest_path = diagnostic_dir / "split_manifest.json"
            self._write_json(manifest_path, manifest)

            stage = "MinerU"
            results_dir = (self.artifact_directory / "temp" / "ocr" / _safe_stem(image_path)
                           if self.artifact_directory is not None else diagnostic_dir / "mineru")
            command = [
                str(executable), "-p", str(slices_dir), "-o", str(results_dir),
                "-b", "pipeline", "-m", "ocr", "-l", "ch", "-f", "false", "-t", "false",
            ]
            completed = subprocess.run(
                command,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=settings.MINERU_TIMEOUT_SECONDS,
                check=False,
            )
            log_dir = (self.artifact_directory / "log" / "ocr" / _safe_stem(image_path)
                       if self.artifact_directory is not None else diagnostic_dir)
            log_dir.mkdir(parents=True, exist_ok=True)
            (log_dir / "mineru_stdout.log").write_text(completed.stdout or "", encoding="utf-8")
            (log_dir / "mineru_stderr.log").write_text(completed.stderr or "", encoding="utf-8")
            if completed.returncode != 0:
                raise ValueError(f"退出码 {completed.returncode}：{(completed.stderr or completed.stdout)[-500:]}")

            stage = "合并 content_list"
            content_items = _merge_content_lists(results_dir, manifest)
            content_path = diagnostic_dir / "content_list.json"
            self._write_json(content_path, content_items)

            stage = "标题层级优化"
            image_info, metrics = self._collect_metrics(source)
            optimized = self._optimize_titles(content_items, image_info, metrics)
            title_path = diagnostic_dir / "标题优化.json"
            self._write_json(title_path, optimized)

            stage = "严格 Markdown 转换"
            markdown, conversion = convert_ocr_items(optimized)
            parameters = parse_markdown(markdown, source_label=f"OCR {source.name}")
            markdown = serialize_markdown(parameters)
            markdown_path = diagnostic_dir / "参数Markdown.md"
            if self.artifact_directory is not None:
                markdown_path = self.artifact_directory / "markdown" / "ocr" / f"{_safe_stem(image_path)}.md"
                markdown_path.parent.mkdir(parents=True, exist_ok=True)
            markdown_path.write_text(markdown + "\n", encoding="utf-8")
            conversion.update({
                "image_name": source.name,
                "elapsed_seconds": round(time.monotonic() - started, 3),
                "title_threshold_version": self.thresholds.get("version"),
            })
            conversion_path = diagnostic_dir / "转换诊断.json"
            self._write_json(conversion_path, conversion)
            return ExtractionOutput(
                parameters=parameters,
                markdown=markdown,
                requested_engine="ocr",
                actual_engine="ocr",
                diagnostics=conversion,
                diagnostic_files={
                    "split_manifest": str(manifest_path),
                    "content_list": str(content_path),
                    "optimized_titles": str(title_path),
                    "conversion": str(conversion_path),
                },
            )
        except subprocess.TimeoutExpired as error:
            raise OcrExtractionError(image_path, stage, f"超过 {settings.MINERU_TIMEOUT_SECONDS} 秒", diagnostic_dir) from error
        except OcrExtractionError:
            raise
        except Exception as error:
            failure = {
                "stage": stage,
                "error": str(error),
                "image_name": Path(image_path).name,
                "elapsed_seconds": round(time.monotonic() - started, 3),
            }
            self._write_json(diagnostic_dir / "失败诊断.json", failure)
            raise OcrExtractionError(image_path, stage, str(error), diagnostic_dir) from error
