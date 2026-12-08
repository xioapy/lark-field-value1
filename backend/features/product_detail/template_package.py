from __future__ import annotations

import base64
import hashlib
import io
import json
import zipfile
from dataclasses import asdict
from pathlib import PurePosixPath

from .asset_store import AssetStore
from .models import AssetManifest, TemplateConfig

PACKAGE_FORMAT = "product-detail-template"
PACKAGE_VERSION = 1
PACKAGE_LIMIT = 250 * 1024 * 1024
UNCOMPRESSED_LIMIT = 500 * 1024 * 1024
ENTRY_LIMIT = 512
FIXED_ZIP_TIME = (1980, 1, 1, 0, 0, 0)


def referenced_asset_ids(template: TemplateConfig) -> set[str]:
    referenced = {
        field.content.asset_id
        for section in template.sections
        for field in section.fields
        if field.content.asset_id
    }
    families = {
        template.title_style.font_family,
        template.section_style.font_family,
        template.label_style.font_family,
        template.content_style.font_family,
        template.text_base.style.font_family,
    }
    for default in (
        template.text_defaults.title,
        template.text_defaults.section,
        template.text_defaults.label,
        template.text_defaults.content,
        template.text_defaults.caption,
        template.text_defaults.row,
        template.title_override,
    ):
        families.add(str(default.style.get("font_family", "")))
    for section in template.sections:
        families.add(str(section.title_style.get("font_family", "")))
        families.add(str(section.title_override.style.get("font_family", "")))
        for field in section.fields:
            families.add(str(field.label_style.get("font_family", "")))
            families.add(str(field.content_style.get("font_family", "")))
            families.add(str(field.label_override.style.get("font_family", "")))
            families.add(str(field.content_override.style.get("font_family", "")))
    for scope in template.scope_overrides.values():
        for override in (scope.title, scope.section, scope.label, scope.content, scope.row, scope.caption):
            families.add(str(override.style.get("font_family", "")))
    for rule in (*template.design.get("rules", []), *template.design.get("sku_rules", [])):
        values = rule["values"]
        if asset_id := values.get("asset_id"):
            referenced.add(asset_id)
        if family := values.get("font_family"):
            families.add(family)
    referenced.update(
        item.id for item in template.assets
        if item.kind == "font" and item.metadata.get("family") in families
    )
    return referenced


def _canonical_json(value: object) -> bytes:
    return (json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n").encode("utf-8")


def _zip_info(name: str) -> zipfile.ZipInfo:
    info = zipfile.ZipInfo(name, FIXED_ZIP_TIME)
    info.compress_type = zipfile.ZIP_DEFLATED
    info.create_system = 0
    info.external_attr = 0
    return info


def _asset_content(template: TemplateConfig, store: AssetStore, asset_id: str) -> tuple[AssetManifest, bytes]:
    embedded = next((item for item in template.assets if item.id == asset_id), None)
    if embedded and embedded.data:
        try:
            content = base64.b64decode(embedded.data, validate=True)
        except ValueError as exc:
            raise ValueError(f"素材 {embedded.name} 的数据无效") from exc
        manifest = AssetManifest(**{**asdict(embedded), "data": ""})
    else:
        try:
            manifest = store.get(asset_id)
            content = store.read(asset_id)
        except (KeyError, OSError, ValueError) as exc:
            raise ValueError(f"引用的素材不存在或已损坏：{asset_id}") from exc
    if hashlib.sha256(content).hexdigest() != manifest.sha256:
        raise ValueError(f"素材 {manifest.name} 的 SHA-256 不匹配")
    return manifest, content


def export_package(template: TemplateConfig, store: AssetStore) -> bytes:
    assets: list[tuple[AssetManifest, bytes, str]] = []
    for asset_id in sorted(referenced_asset_ids(template)):
        manifest, content = _asset_content(template, store, asset_id)
        path = f"assets/{manifest.id}{manifest.metadata.get('extension', '')}"
        assets.append((manifest, content, path))

    template_payload = template.to_dict()
    template_payload["assets"] = [asdict(manifest) for manifest, _, _ in assets]
    template_bytes = _canonical_json(template_payload)
    manifest_payload = {
        "format": PACKAGE_FORMAT,
        "package_version": PACKAGE_VERSION,
        "template": {"path": "template.json", "sha256": hashlib.sha256(template_bytes).hexdigest()},
        "assets": [
            {
                "id": manifest.id,
                "path": path,
                "kind": manifest.kind,
                "mime_type": manifest.mime_type,
                "sha256": manifest.sha256,
                "name": manifest.name,
                "metadata": manifest.metadata,
            }
            for manifest, _, path in assets
        ],
    }
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as archive:
        archive.writestr(_zip_info("manifest.json"), _canonical_json(manifest_payload), compresslevel=6)
        archive.writestr(_zip_info("template.json"), template_bytes, compresslevel=6)
        for _, content, path in assets:
            archive.writestr(_zip_info(path), content, compresslevel=6)
    return output.getvalue()


def import_package(content: bytes, store: AssetStore) -> TemplateConfig:
    if not content or len(content) > PACKAGE_LIMIT:
        raise ValueError("模板包为空或超过 250 MB")
    try:
        archive = zipfile.ZipFile(io.BytesIO(content))
    except zipfile.BadZipFile as exc:
        raise ValueError("不是有效的 PDGT 模板包") from exc
    with archive:
        infos = archive.infolist()
        names = [item.filename for item in infos]
        if len(infos) > ENTRY_LIMIT or len(names) != len(set(names)):
            raise ValueError("模板包条目过多或包含重复路径")
        if sum(item.file_size for item in infos) > UNCOMPRESSED_LIMIT:
            raise ValueError("模板包解压后超过 500 MB")
        for name in names:
            path = PurePosixPath(name)
            if path.is_absolute() or ".." in path.parts or "\\" in name:
                raise ValueError("模板包包含不安全路径")
        if "manifest.json" not in names or "template.json" not in names:
            raise ValueError("模板包缺少 manifest.json 或 template.json")
        try:
            manifest_payload = json.loads(archive.read("manifest.json").decode("utf-8"))
            template_bytes = archive.read("template.json")
            template_payload = json.loads(template_bytes.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError, KeyError) as exc:
            raise ValueError("模板包清单或模板 JSON 无效") from exc
        if manifest_payload.get("format") != PACKAGE_FORMAT or manifest_payload.get("package_version") != PACKAGE_VERSION:
            raise ValueError("不支持的模板包版本")
        if manifest_payload.get("template", {}).get("sha256") != hashlib.sha256(template_bytes).hexdigest():
            raise ValueError("template.json 校验失败")
        template = TemplateConfig.from_dict(template_payload)
        package_assets = manifest_payload.get("assets", [])
        if not isinstance(package_assets, list):
            raise ValueError("模板包素材清单无效")
        expected_paths = {"manifest.json", "template.json"}
        imported: list[tuple[AssetManifest, bytes]] = []
        template_assets = {item.id: item for item in template.assets}
        for raw in package_assets:
            asset_id, path = str(raw.get("id", "")), str(raw.get("path", ""))
            expected_paths.add(path)
            if path not in names or asset_id not in template_assets:
                raise ValueError(f"模板包缺少素材：{asset_id}")
            content_bytes = archive.read(path)
            manifest = template_assets[asset_id]
            if raw.get("sha256") != manifest.sha256 or hashlib.sha256(content_bytes).hexdigest() != manifest.sha256:
                raise ValueError(f"素材 {manifest.name} 校验失败")
            imported.append((manifest, content_bytes))
        if set(names) != expected_paths:
            raise ValueError("模板包包含未声明文件")
        if referenced_asset_ids(template) != {item.id for item, _ in imported}:
            raise ValueError("模板包素材与模板引用不一致")
        registered = store.import_verified(imported)
        template.assets = [store.get(item.id, include_data=True) for item in registered]
        return template
