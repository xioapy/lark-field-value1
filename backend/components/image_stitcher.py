"""图片拼接为长图"""

from __future__ import annotations

from pathlib import Path
from PIL import Image
from typing import Optional


class ImageStitcher:
    """图片拼接器：将多张图片拼接为长图"""

    def __init__(self, max_width: int = 2000):
        """
        初始化拼接器

        Args:
            max_width: 最大宽度，超过则缩放
        """
        self.max_width = max_width

    def stitch_images(
        self,
        image_paths: list[str | Path],
        output_path: Optional[str | Path] = None,
        quality: int = 95,
        *,
        subsampling: int | None = None,
    ) -> str:
        """
        将多张图片垂直拼接为长图

        Args:
            image_paths: 图片路径列表
            output_path: 输出路径，默认在同目录生成 *_long.jpg
            quality: JPEG 质量 (1-100)
            subsampling: JPEG 色度抽样，0 为完整色彩采样，None 沿用默认值

        Returns:
            输出文件路径
        """
        if not image_paths:
            raise ValueError("图片列表为空")

        images = []
        max_img_width = 0
        total_height = 0

        # 读取所有图片
        for path in image_paths:
            path = Path(path)
            if not path.exists():
                continue

            try:
                img = Image.open(path)
                img.load()  # 强制加载，避免后续操作时文件被关闭
                
                # 缩放宽度
                if img.width > self.max_width:
                    ratio = self.max_width / img.width
                    new_height = int(img.height * ratio)
                    img = img.resize((self.max_width, new_height), Image.Resampling.LANCZOS)

                images.append(img)
                max_img_width = max(max_img_width, img.width)
                total_height += img.height
            except Exception as e:
                print(f"警告：无法读取图片 {path}: {e}")
                continue

        if not images:
            raise ValueError("没有有效的图片")

        # 创建长图
        long_image = Image.new("RGB", (max_img_width, total_height), "white")

        # 拼接图片
        y_offset = 0
        for img in images:
            # 居中粘贴
            x_offset = (max_img_width - img.width) // 2
            long_image.paste(img, (x_offset, y_offset))
            y_offset += img.height

        # 确定输出路径
        if output_path is None:
            first_path = Path(image_paths[0])
            output_path = first_path.parent / f"{first_path.stem}_long.jpg"

        # 保存
        output_path = Path(output_path)
        options = {"subsampling": subsampling} if subsampling is not None else {}
        long_image.save(output_path, "JPEG", quality=quality, optimize=True, **options)

        return str(output_path)

    def stitch_candidates(
        self,
        candidates: list,
        output_path: Optional[str | Path] = None,
    ) -> str:
        """
        将 ImageCandidate 列表拼接为长图

        Args:
            candidates: ImageCandidate 列表
            output_path: 输出路径

        Returns:
            输出文件路径
        """
        image_paths = [str(c.path) for c in candidates]
        return self.stitch_images(image_paths, output_path)
