from pathlib import Path
from types import SimpleNamespace

import pytest
from PIL import Image

from config import settings
from features.workflow import manual_preview_cache as cache
from models.task import ManualSkuRerunRequest, SkuRerunPreflightItem, SkuRerunPreflightResponse


def test_bulk_preview_reads_once_and_caches_small_images_without_touching_originals(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, 'TASKS_DIR', tmp_path / 'tasks')
    paths = []
    for index in range(2):
        directory = tmp_path / str(index) / '详情'
        directory.mkdir(parents=True)
        path = directory / '详情1.png'
        Image.new('RGBA', (1200, 4800), (255, 0, 0, 120)).save(path)
        paths.append(path)
    originals = [path.read_bytes() for path in paths]
    calls = []

    def preflight(*args, **kwargs):
        calls.append(kwargs['record_ids'])
        return SkuRerunPreflightResponse(normalized_skus=['A'], can_create=False, warnings=[], items=[
            SkuRerunPreflightItem(sku='A', record_id=f'r{i}', status='valid', can_create=True,
                table_name='表', view_name='视图', image_path=str(path.parent.parent))
            for i, path in enumerate(paths)
        ] + [SkuRerunPreflightItem(sku='B', record_id='missing', status='not_found', reason='记录不存在')])

    monkeypatch.setattr(cache, 'preflight_fill_sku_rerun', preflight)
    rows = [ManualSkuRerunRequest(sku='A', record_id=f'r{i}') for i in range(2)]
    rows.append(ManualSkuRerunRequest(sku='B', record_id='missing'))
    results = cache.prepare_previews(SimpleNamespace(id='task'), None, rows, db=None)
    assert calls == [['r0', 'r1', 'missing']]
    assert results['missing']['error'] == '记录不存在'
    assert results['r0']['preview']['images'][0]['id'] != results['r1']['preview']['images'][0]['id']
    preview = results['r0']['preview']
    token, image_id = preview['preview_token'], preview['images'][0]['id']
    thumbnail = cache.cached_image('task', token, image_id)
    assert Image.open(thumbnail).size == (400, 1600)
    assert Image.open(thumbnail).mode == 'RGB'
    unchanged = thumbnail.stat().st_mtime_ns
    assert cache.cached_image('task', token, image_id).stat().st_mtime_ns == unchanged
    assert cache.cached_image('task', token, image_id, original=True) == paths[0]
    assert [path.read_bytes() for path in paths] == originals
    assert len(calls) == 1
    with pytest.raises(ValueError):
        cache.cached_image('another-task', token, image_id)
    with pytest.raises(ValueError):
        cache.cached_image('task', '../' + token, image_id)
    other_id = results['r1']['preview']['images'][0]['id']
    with pytest.raises(ValueError):
        cache.cached_image('task', token, other_id)
    Image.new('RGB', (300, 400), 'black').save(paths[0])
    with pytest.raises(ValueError, match='已变化'):
        cache.cached_image('task', token, image_id)


def test_unavailable_directory_does_not_stop_other_records(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, 'TASKS_DIR', tmp_path / 'tasks')
    monkeypatch.setattr(cache, 'preflight_fill_sku_rerun', lambda *a, **k:
        SkuRerunPreflightResponse(normalized_skus=['A'], can_create=True, warnings=[], items=[
            SkuRerunPreflightItem(sku='A', record_id='r', status='valid', can_create=True,
                                 image_path=str(tmp_path / 'missing'))]))
    rows = [ManualSkuRerunRequest(sku='A', record_id='r')]
    result = cache.prepare_previews(SimpleNamespace(id='task'), None, rows, db=None)
    assert '详情图目录' in result['r']['error']
