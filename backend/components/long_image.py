"""长图编码为 base64"""

from __future__ import annotations

import base64
import hashlib
from io import BytesIO
from math import sqrt
from pathlib import Path
from dataclasses import dataclass

from PIL import Image


@dataclass
class LongImage:
    """长图数据"""
    image_id: str
    image_path: str
    width: int
    height: int
    data_url: str


class LongImageEncoder:
    """长图编码器：将图片编码为 base64"""

    # 最大 base64 编码大小（约 6MB）
    MAX_DATA_URL_BYTES = 6 * 1024 * 1024

    def encode(self, image_path: str) -> LongImage:
        """
        将图片编码为 base64

        Args:
            image_path: 图片路径

        Returns:
            LongImage 对象
        """
        path = Path(image_path)

        try:
            with Image.open(path) as source:
                source.load()
                width, height = source.size

                if width <= 10 or height <= 10:
                    raise ValueError("图片宽高必须均大于 10px")

                # 检查宽高比
                aspect = max(width / height, height / width)
                if aspect > 10:
                    raise ValueError(f"图片宽高比 {aspect:.1f}:1 超过上限 10:1")

                image = source.convert("RGB")
        except Exception as e:
            raise ValueError(f"无法读取图片：{e}") from e

        # 编码
        encoded = self._encode_with_limit(image)

        # 生成 ID
        key = hashlib.sha1(str(path).encode("utf-8")).hexdigest()[:10]

        return LongImage(
            image_id=f"long-{key}",
            image_path=str(path),
            width=width,
            height=height,
            data_url=f"data:image/jpeg;base64,{base64.b64encode(encoded).decode('ascii')}",
        )

    def _encode_with_limit(self, image: Image.Image) -> bytes:
        """编码并确保不超过大小限制"""
        limit = self.MAX_DATA_URL_BYTES
        working = image

        for _resize_round in range(8):
            for quality in (92, 85, 75, 65, 55, 45):
                buffer = BytesIO()
                working.save(buffer, format="JPEG", quality=quality, optimize=True)
                payload = buffer.getvalue()
                encoded_size = len(base64.b64encode(payload)) + len("data:image/jpeg;base64,")

                if encoded_size <= limit:
                    return payload

            # 需要缩放
            ratio = sqrt(limit / max(encoded_size, 1)) * 0.92
            if ratio >= 1:
                ratio = 0.85

            next_size = (
                max(int(working.width * ratio), 11),
                max(int(working.height * ratio), 11),
            )

            if next_size == working.size:
                break

            working = working.resize(next_size, Image.Resampling.LANCZOS)

        raise ValueError(f"图片无法在保留完整画面的前提下压缩到 {limit / 1024 / 1024:.0f}MB 以内")
