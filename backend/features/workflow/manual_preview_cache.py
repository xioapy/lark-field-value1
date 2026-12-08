"""手动选图的一次校验清单与本地缩略图，不改变原图或重跑产物。"""

import hashlib
import json
import re
from pathlib import Path
from uuid import uuid4

from PIL import Image, ImageOps

from config import settings
from features.shared.parameter_matcher import normalize_sku
from features.workflow.sku_rerun_service import (
    _detail_images, _manual_image_id, _manual_preview, preflight_fill_sku_rerun,
)


def _folder(task_id):
    return settings.TASKS_DIR / 'temp' / 'manual-preview' / hashlib.sha256(task_id.encode()).hexdigest()


def prepare_previews(task, snapshot, selections, *, db, client=None):
    """同一组只读一次当前飞书范围；单条失败保留供重试，不阻塞其他记录。"""
    results = {}
    for by_id in (True, False):
        group = [item for item in selections if bool(item.record_id) == by_id]
        if not group:
            continue
        preview = preflight_fill_sku_rerun(task, snapshot, [item.sku for item in group], db=db,
            client=client, record_ids=[item.record_id for item in group] if by_id else None)
        for choice in group:
            # 预检可能去重；只按稳定身份查找，不依赖输入位置。
            item = next((row for row in preview.items if
                (row.record_id == choice.record_id if by_id else row.sku == normalize_sku(choice.sku))), None)
            key = choice.record_id or 'sku:' + choice.sku
            try:
                if not item or not item.can_create:
                    raise ValueError(item.reason if item else '未找到所选记录')
                if by_id and item.sku != normalize_sku(choice.sku):
                    raise ValueError('记录SKU已变化，请重新选择记录')
                # 缩略图下载时才解码原图，不为目录清单再次读取每个原图的头部。
                value = _manual_preview(item, include_dimensions=False).model_dump(mode='json')
                from components.image_locator import DetailImageLocator
                directory = DetailImageLocator().find_detail_directory(Path(value['image_path']))
                entries = {}
                for path in _detail_images(directory):
                    stat = path.stat()
                    entries[_manual_image_id(path)] = {
                        'path': str(path), 'resolved': str(path.resolve()),
                        'size': stat.st_size, 'mtime': stat.st_mtime_ns,
                    }
                token = uuid4().hex
                folder = _folder(task.id)
                folder.mkdir(parents=True, exist_ok=True)
                (folder / f'{token}.json').write_text(json.dumps(entries, ensure_ascii=False), encoding='utf-8')
                value['preview_token'] = token
                results[key] = {'preview': value}
            except (ValueError, OSError) as error:
                results[key] = {'error': str(error)}
    return results


def cached_image(task_id, token, image_id, *, original=False):
    """仅允许已校验清单内且未变化的文件；图片请求不再逐张读取飞书。"""
    if not re.fullmatch(r'[a-f0-9]{32}', token) or not re.fullmatch(r'[a-f0-9]{64}', image_id):
        raise ValueError('预览标识无效')
    folder = _folder(task_id)
    try:
        entry = json.loads((folder / f'{token}.json').read_text(encoding='utf-8'))[image_id]
        path = Path(entry['path'])
        stat = path.stat()
        if str(path.resolve()) != entry['resolved'] or stat.st_size != entry['size'] or stat.st_mtime_ns != entry['mtime']:
            raise ValueError('原图片已变化，请重新准备缩略图')
        if original:
            return path
        version = hashlib.sha256(json.dumps(entry, sort_keys=True).encode()).hexdigest()
        target = folder / f'{version}.jpg'
        if not target.is_file():
            with Image.open(path) as source:
                image = ImageOps.exif_transpose(source)
                image.thumbnail((400, 1600), Image.Resampling.LANCZOS)
                canvas = Image.new('RGB', image.size, 'white')
                if image.mode == 'RGBA':
                    canvas.paste(image, mask=image.getchannel('A'))
                else:
                    canvas.paste(image.convert('RGB'))
                temporary = folder / f'{version}.{uuid4().hex}.tmp'
                try:
                    canvas.save(temporary, format='JPEG', quality=82)
                    temporary.replace(target)
                finally:
                    temporary.unlink(missing_ok=True)
        return target
    except (OSError, KeyError, json.JSONDecodeError) as error:
        raise ValueError('预览失效或图片不可读取，请重新准备缩略图') from error
