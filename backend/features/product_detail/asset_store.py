from __future__ import annotations

import base64
import hashlib
import io
import json
import os
import shutil
import tempfile
from pathlib import Path
from typing import Any

from PIL import Image, ImageFont, UnidentifiedImageError

from .models import AssetManifest

IMAGE_LIMIT = 10 * 1024 * 1024
FONT_LIMIT = 30 * 1024 * 1024
PIXEL_LIMIT = 40_000_000


def default_asset_root() -> Path:
    local = os.environ.get("LOCALAPPDATA")
    if local:
        return Path(local) / "ProductDetailGenerator" / "assets"
    return Path.home() / ".product-detail-generator" / "assets"


class AssetStore:
    def __init__(self, root: str | Path | None = None) -> None:
        self.root = Path(root) if root else default_asset_root()
        self.index_path = self.root / "index.json"

    def _load_index(self) -> dict[str, dict[str, Any]]:
        if not self.index_path.exists():
            return {}
        try:
            data = json.loads(self.index_path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except (OSError, json.JSONDecodeError):
            return {}

    def _save_index(self, index: dict[str, dict[str, Any]]) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        temporary = self.index_path.with_suffix(".tmp")
        temporary.write_text(json.dumps(index, ensure_ascii=False, indent=2), encoding="utf-8")
        temporary.replace(self.index_path)

    @staticmethod
    def _id(content: bytes) -> tuple[str, str]:
        digest = hashlib.sha256(content).hexdigest()
        return digest[:24], digest

    def add_image(self, name: str, content: bytes) -> AssetManifest:
        if not content or len(content) > IMAGE_LIMIT:
            raise ValueError("图片必须小于 10 MB")
        try:
            with Image.open(io.BytesIO(content)) as source:
                source.verify()
            with Image.open(io.BytesIO(content)) as source:
                width, height = source.size
                if width <= 0 or height <= 0 or width * height > PIXEL_LIMIT:
                    raise ValueError("图片像素总量不能超过 4000 万")
                converted = source.convert("RGBA") if "A" in source.getbands() else source.convert("RGB")
                output = io.BytesIO()
                converted.save(output, "PNG", optimize=True)
        except (UnidentifiedImageError, OSError) as exc:
            raise ValueError("不是有效的 PNG、JPEG 或 WebP 图片") from exc
        normalized = output.getvalue()
        asset_id, digest = self._id(normalized)
        manifest = AssetManifest(
            id=asset_id,
            kind="image",
            name=Path(name).stem[:120] or "未命名图片",
            mime_type="image/png",
            sha256=digest,
            metadata={"width": width, "height": height, "extension": ".png"},
        )
        self._write(manifest, normalized)
        return manifest

    def add_font(self, name: str, content: bytes) -> AssetManifest:
        suffix = Path(name).suffix.lower()
        if suffix not in {".ttf", ".otf"}:
            raise ValueError("字体仅支持 TTF 或 OTF")
        if not content or len(content) > FONT_LIMIT:
            raise ValueError("字体必须小于 30 MB")
        try:
            font = ImageFont.truetype(io.BytesIO(content), size=16)
            family, face = font.getname()
            # Keep separately uploaded Medium faces selectable alongside the built-in family.
            medium = face.casefold() == "medium"
            if medium:
                family = f"{family} Medium"
            glyphs = 1
        except (OSError, ValueError) as exc:
            raise ValueError("不是有效的 TTF/OTF 字体") from exc
        if not family or glyphs < 1:
            raise ValueError("字体缺少字体族名称或字形")
        asset_id, digest = self._id(content)
        manifest = AssetManifest(
            id=asset_id,
            kind="font",
            name=family[:120],
            mime_type="font/ttf" if suffix == ".ttf" else "font/otf",
            sha256=digest,
            metadata={"family": family, "glyphs": glyphs, "extension": suffix,
                      **({"weight": 500} if medium else {})},
        )
        self._write(manifest, content)
        return manifest

    def _write(self, manifest: AssetManifest, content: bytes) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        extension = str(manifest.metadata.get("extension", ""))
        (self.root / f"{manifest.id}{extension}").write_bytes(content)
        index = self._load_index()
        index[manifest.id] = {
            "id": manifest.id,
            "kind": manifest.kind,
            "name": manifest.name,
            "mime_type": manifest.mime_type,
            "sha256": manifest.sha256,
            "metadata": manifest.metadata,
        }
        self._save_index(index)

    def list(self, kind: str = "") -> list[AssetManifest]:
        values = [AssetManifest(**item) for item in self._load_index().values()]
        if kind:
            values = [item for item in values if item.kind == kind]
        return sorted(values, key=lambda item: item.name.casefold())

    def get(self, asset_id: str, *, include_data: bool = False) -> AssetManifest:
        raw = self._load_index().get(asset_id)
        if not raw:
            raise KeyError(asset_id)
        manifest = AssetManifest(**raw)
        if include_data:
            manifest.data = base64.b64encode(self.read(asset_id)).decode("ascii")
        return manifest

    def read(self, asset_id: str) -> bytes:
        manifest = self.get(asset_id)
        path = self.root / f"{asset_id}{manifest.metadata.get('extension', '')}"
        content = path.read_bytes()
        if hashlib.sha256(content).hexdigest() != manifest.sha256:
            raise ValueError("素材文件校验失败")
        return content

    def delete(self, asset_id: str) -> None:
        index = self._load_index()
        raw = index.pop(asset_id, None)
        if not raw:
            raise KeyError(asset_id)
        path = self.root / f"{asset_id}{raw.get('metadata', {}).get('extension', '')}"
        path.unlink(missing_ok=True)
        self._save_index(index)

    def rename(self, asset_id: str, name: str) -> AssetManifest:
        index = self._load_index()
        raw = index.get(asset_id)
        if not raw:
            raise KeyError(asset_id)
        cleaned = name.strip()[:120]
        if not cleaned:
            raise ValueError("素材名称不能为空")
        raw["name"] = cleaned
        self._save_index(index)
        return AssetManifest(**raw)

    def register_embedded(self, manifest: AssetManifest) -> AssetManifest:
        if not manifest.data:
            return manifest
        try:
            content = base64.b64decode(manifest.data, validate=True)
        except ValueError as exc:
            raise ValueError(f"素材 {manifest.name} 的数据无效") from exc
        if hashlib.sha256(content).hexdigest() != manifest.sha256:
            raise ValueError(f"素材 {manifest.name} 的 SHA-256 不匹配")
        if manifest.kind == "image":
            return self.add_image(manifest.name, content)
        if manifest.kind == "font":
            extension = manifest.metadata.get("extension", ".ttf")
            return self.add_font(f"{manifest.name}{extension}", content)
        raise ValueError("不支持的素材类型")

    def import_verified(self, assets: list[tuple[AssetManifest, bytes]]) -> list[AssetManifest]:
        """Atomically register already-normalized package assets after full validation."""
        validated: list[tuple[AssetManifest, bytes, str]] = []
        for manifest, content in assets:
            digest = hashlib.sha256(content).hexdigest()
            if digest != manifest.sha256 or manifest.id != digest[:24]:
                raise ValueError(f"素材 {manifest.name} 的 SHA-256 不匹配")
            extension = str(manifest.metadata.get("extension", ""))
            if manifest.kind == "image":
                if extension != ".png" or manifest.mime_type != "image/png" or len(content) > IMAGE_LIMIT:
                    raise ValueError(f"图片素材 {manifest.name} 的格式或大小无效")
                try:
                    with Image.open(io.BytesIO(content)) as source:
                        source.verify()
                    with Image.open(io.BytesIO(content)) as source:
                        width, height = source.size
                except (UnidentifiedImageError, OSError) as exc:
                    raise ValueError(f"图片素材 {manifest.name} 无效") from exc
                if width <= 0 or height <= 0 or width * height > PIXEL_LIMIT:
                    raise ValueError(f"图片素材 {manifest.name} 的像素总量无效")
            elif manifest.kind == "font":
                if extension not in {".ttf", ".otf"} or len(content) > FONT_LIMIT:
                    raise ValueError(f"字体素材 {manifest.name} 的格式或大小无效")
                try:
                    font = ImageFont.truetype(io.BytesIO(content), size=16)
                    if not font.getname()[0]:
                        raise ValueError(f"字体素材 {manifest.name} 缺少字体族名称")
                except (OSError, ValueError) as exc:
                    raise ValueError(f"字体素材 {manifest.name} 无效") from exc
            else:
                raise ValueError("不支持的素材类型")
            validated.append((manifest, content, extension))

        self.root.mkdir(parents=True, exist_ok=True)
        staging = Path(tempfile.mkdtemp(prefix="pdg-assets-", dir=self.root))
        try:
            index = self._load_index()
            for manifest, content, extension in validated:
                (staging / f"{manifest.id}{extension}").write_bytes(content)
                index[manifest.id] = {
                    "id": manifest.id,
                    "kind": manifest.kind,
                    "name": manifest.name,
                    "mime_type": manifest.mime_type,
                    "sha256": manifest.sha256,
                    "metadata": manifest.metadata,
                }
            for manifest, _, extension in validated:
                os.replace(staging / f"{manifest.id}{extension}", self.root / f"{manifest.id}{extension}")
            self._save_index(index)
        finally:
            shutil.rmtree(staging, ignore_errors=True)
        return [AssetManifest(**self._load_index()[manifest.id]) for manifest, _, _ in validated]
