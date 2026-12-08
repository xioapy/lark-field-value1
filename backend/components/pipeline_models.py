"""OCR 管道模型定义"""

from dataclasses import dataclass, field
from concurrent.futures import ThreadPoolExecutor
import os
from typing import Any, Optional, Protocol

from config import settings


@dataclass
class OcrLine:
    """OCR 识别的一行文本"""
    text: str
    bbox: tuple[int, int, int, int]  # x1, y1, x2, y2
    confidence: float = 1.0


@dataclass
class OcrDocument:
    """OCR 识别的完整文档"""
    lines: list[OcrLine] = field(default_factory=list)
    full_text: str = ""

    @classmethod
    def from_text(cls, text: str) -> "OcrDocument":
        """从纯文本创建文档"""
        lines = [OcrLine(text=text, bbox=(0, 0, 0, 0))]
        return cls(lines=lines, full_text=text)


class OcrEngine(Protocol):
    """OCR 引擎协议"""

    def analyze(self, image_path: str) -> OcrDocument:
        """分析图片并返回 OCR 结果"""
        ...

    def analyze_many(self, image_paths: list[str]) -> list[OcrDocument]:
        """批量分析图片，返回顺序与输入顺序一致。"""
        ...


def configure_paddle_device(device: str, paddle_module: Any = None) -> str:
    """校验并激活 Paddle 计算设备，不做隐式 CPU 回退。"""
    normalized = str(device or "").strip().lower()
    if normalized == "gpu":
        normalized = "gpu:0"
    if normalized == "cpu":
        if paddle_module is not None:
            paddle_module.set_device("cpu")
        return normalized
    if not normalized.startswith("gpu:"):
        raise ValueError(f"不支持的 OCR_DEVICE: {device}，请使用 gpu:N 或 cpu")

    try:
        gpu_index = int(normalized.split(":", 1)[1])
    except ValueError as error:
        raise ValueError(f"无效的 GPU 设备编号: {device}") from error
    if gpu_index < 0:
        raise ValueError(f"无效的 GPU 设备编号: {device}")

    if paddle_module is None:
        import paddle as paddle_module
    if not paddle_module.is_compiled_with_cuda():
        raise RuntimeError(
            "OCR 已配置为 GPU，但当前 PaddlePaddle 不包含 CUDA；"
            "请运行 uv sync 安装 paddlepaddle-gpu"
        )
    gpu_count = paddle_module.device.cuda.device_count()
    if gpu_index >= gpu_count:
        raise RuntimeError(
            f"OCR 已配置为 {normalized}，但仅检测到 {gpu_count} 张可用 GPU"
        )
    paddle_module.set_device(normalized)
    return normalized


# 简单 OCR 实现（基于 PaddleOCR）
class PaddleOcrEngine:
    """PaddleOCR 引擎"""

    def __init__(
        self,
        use_angle_cls: bool = False,
        lang: str = "ch",
        device: Optional[str] = None,
    ):
        """
        初始化 PaddleOCR

        Args:
            use_angle_cls: 是否使用方向分类器
            lang: 语言，ch/en/ch_tra/japan/korean
            device: Paddle 设备，默认读取 OCR_DEVICE（gpu:0）
        """
        try:
            os.environ.setdefault("PADDLE_PDX_DISABLE_MODEL_SOURCE_CHECK", "True")
            selected_device = str(device or settings.OCR_DEVICE).strip().lower()
            if selected_device == "cpu":
                # CPU 模式保留 Windows oneDNN 稳定性兼容开关；GPU 不使用。
                os.environ.setdefault("FLAGS_enable_pir_api", "0")
                os.environ.setdefault("FLAGS_use_mkldnn", "0")

            import paddle
            from paddleocr import PaddleOCR
            self.device = configure_paddle_device(selected_device, paddle)
            engine_options = dict(
                lang=lang,
                device=self.device,
                use_doc_orientation_classify=False,
                use_doc_unwarping=False,
                use_textline_orientation=use_angle_cls,
            )
            if self.device == "cpu":
                engine_options["enable_mkldnn"] = False
            self._engine = PaddleOCR(**engine_options)
        except ImportError:
            raise ImportError("请运行 uv sync 安装 paddleocr 与 paddlepaddle-gpu")

    def analyze(self, image_path: str) -> OcrDocument:
        """分析图片并返回 OCR 结果"""
        lines = []
        for result in self._engine.predict(image_path):
            payload = self._result_payload(result)
            lines.extend(self._lines_from_payload(payload))

        full_text = " ".join(line.text for line in lines)
        return OcrDocument(lines=lines, full_text=full_text)

    def analyze_many(self, image_paths: list[str]) -> list[OcrDocument]:
        """使用 PaddleOCR 列表输入批量推理，结果顺序与输入顺序一致。"""
        if not image_paths:
            return []

        documents = []
        for result in self._engine.predict(image_paths):
            payload = self._result_payload(result)
            lines = self._lines_from_payload(payload)
            documents.append(OcrDocument(
                lines=lines,
                full_text=" ".join(line.text for line in lines),
            ))
        if len(documents) != len(image_paths):
            raise RuntimeError(
                f"PaddleOCR 批量结果数量异常：输入 {len(image_paths)}，输出 {len(documents)}"
            )
        return documents

    @classmethod
    def _lines_from_payload(cls, payload: dict) -> list[OcrLine]:
        lines = []
        texts = cls._first_value(payload, "rec_texts", "texts")
        scores = cls._first_value(payload, "rec_scores", "scores")
        polygons = cls._first_value(payload, "rec_polys", "dt_polys")
        for text, confidence, polygon in zip(texts, scores, polygons, strict=False):
            cleaned = str(text).strip()
            if not cleaned or polygon is None:
                continue
            xs = [int(point[0]) for point in polygon]
            ys = [int(point[1]) for point in polygon]
            lines.append(OcrLine(
                text=cleaned,
                bbox=(min(xs), min(ys), max(xs), max(ys)),
                confidence=float(confidence),
            ))
        return lines

    @staticmethod
    def _first_value(payload: dict, *keys: str):
        for key in keys:
            value = payload.get(key)
            if value is not None:
                return value
        return []

    @staticmethod
    def _result_payload(result) -> dict:
        """兼容 PaddleOCR 3.x OCRResult 的 json/res 包装。"""
        if isinstance(result, dict):
            payload = result
        else:
            payload = getattr(result, "json", None)
            if callable(payload):
                payload = payload()
            if not isinstance(payload, dict):
                payload = getattr(result, "res", None)
            if not isinstance(payload, dict):
                try:
                    payload = dict(result)
                except (TypeError, ValueError):
                    payload = {}
        nested = payload.get("res")
        return nested if isinstance(nested, dict) else payload


class PaddleOcrEnginePool:
    """每个并发槽使用独立 PaddleOCR 实例，避免共享实例的线程安全问题。"""

    def __init__(
        self,
        size: int,
        use_angle_cls: bool = False,
        lang: str = "ch",
        device: Optional[str] = None,
    ) -> None:
        self.size = max(1, int(size))
        self._engines = [
            PaddleOcrEngine(
                use_angle_cls=use_angle_cls,
                lang=lang,
                device=device,
            )
            for _ in range(self.size)
        ]

    def analyze(self, image_path: str) -> OcrDocument:
        return self._engines[0].analyze(image_path)

    def analyze_many(self, image_paths: list[str]) -> list[OcrDocument]:
        if not image_paths:
            return []
        with ThreadPoolExecutor(
            max_workers=min(self.size, len(image_paths)),
            thread_name_prefix="locator-ocr",
        ) as executor:
            futures = [
                executor.submit(
                    self._engines[index % self.size].analyze,
                    image_path,
                )
                for index, image_path in enumerate(image_paths)
            ]
            return [future.result() for future in futures]
