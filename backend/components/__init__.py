"""
组件包 - 可复用组件
"""

from .image_locator import DetailImageLocator, TechSpecScorer, ImageCandidate
from .image_stitcher import ImageStitcher
from .long_image import LongImageEncoder, LongImage
from .pipeline_models import (
    OcrEngine,
    OcrDocument,
    OcrLine,
    PaddleOcrEngine,
    PaddleOcrEnginePool,
)
from .lark_client import LarkClient, LarkApiError, find_lark_cli
from .color_service import (
    ColorService,
    ColorAutomationError,
    DEFAULT_COLOR_TOKEN,
    VERIFIED_COLORS,
    get_browser_profile_dir,
    normalize_color_token,
    plan_color_reconciliation,
)

__all__ = [
    # 图片处理
    "DetailImageLocator",
    "TechSpecScorer",
    "ImageCandidate",
    "ImageStitcher",
    "LongImageEncoder",
    "LongImage",
    "OcrEngine",
    "OcrDocument",
    "OcrLine",
    "PaddleOcrEngine",
    "PaddleOcrEnginePool",
    # 飞书
    "LarkClient",
    "LarkApiError",
    "find_lark_cli",
    "ColorService",
    "ColorAutomationError",
    "DEFAULT_COLOR_TOKEN",
    "VERIFIED_COLORS",
    "get_browser_profile_dir",
    "normalize_color_token",
    "plan_color_reconciliation",
]
