import hashlib
import json
import stat
import zipfile
from datetime import datetime

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session
from sqlalchemy.exc import OperationalError

from config import settings
from database import Base
from schemas.task import CategoryMappingRule, Task, DetailSkuParameter, DetailSkuCategory, SimilarityGroup, SimilarityGroupMember
from features.lark_sync import design_snapshot as snapshots
from features.detail_catalog.detail_catalog_service import original_parameter_sources, sku_detail


@pytest.fixture()
def source(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, 'TASKS_DIR', tmp_path)
    path = tmp_path / 'source.db'
    engine = create_engine(f'sqlite:///{path.as_posix()}')
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        db.add(Task(id='reviewed', name='已审核任务', status='completed', lark_url='SECRET_URL'))
        db.add(Task(id='draft', name='草稿任务不可公开', status='running'))
        db.add(DetailSkuCategory(sku='1001', major_category='设备', minor_category='光端机', source_row=1, import_version=1))
        db.add(SimilarityGroup(id='group', target_path='接口说明.接口.光接口', target_key='接口说明.接口.光接口', is_persistent=True))
        db.add(SimilarityGroupMember(id='member', group_id='group', source_path='接口说明.接口.光纤接口', source_key='接口说明.接口.光纤接口', source_task_id='reviewed', first_sku='1001', note='SECRET_NOTE'))
        for position, path_value in enumerate(['接口说明.接口.光纤接口', '技术参数.电气.电压'], 1):
            db.add(DetailSkuParameter(sku='1001', position=position, source_path=path_value, source_task_id='reviewed', source_completed_at=datetime(2026, 9, 4)))
        db.commit()
    (tmp_path / 'reviewed_sku_contexts.json').write_text(json.dumps({'extracted_contexts': [
        {'sku': '1001', 'path': r'\\files\产品\1001', 'parameters': [{'secret': 'RAW_REVIEW'}]},
        {'sku': 'private-sku', 'path': r'C:\secret'},
    ]}), encoding='utf-8')
    yield path
    engine.dispose()


def package(tmp_path, source, suffix=''):
    path = tmp_path / f'upload{suffix}.zip'
    manifest = snapshots.write_package(snapshots.export_payload(source), path)
    return path, manifest


def test_projection_roundtrip_pinning_and_rollback(source, tmp_path):
    payload = snapshots.export_payload(source)
    for secret in (b'SECRET', b'RAW_REVIEW', b'private-sku', '草稿任务不可公开'.encode()):
        assert secret not in payload
    assert payload == snapshots.export_payload(source)
    legacy = json.loads(snapshots.export_payload(source, snapshots.LEGACY_FORMAT_VERSION))
    assert 'category_mapping_rules' not in legacy['tables']
    store = snapshots.SnapshotStore(tmp_path / 'server')
    assert not store.status()['ready']
    old_package, manifest = package(tmp_path, source)
    store.publish(old_package)
    assert not store.check(manifest['sha256'])['needs_upload']
    checked = store.status()['checked_at']
    assert store.check('f' * 64)['needs_upload']
    assert store.status()['checked_at'] == checked
    assert store.publish(old_package)['version'] == manifest['version']
    with store.session() as old:
        assert old.get(SimilarityGroup, 'group').is_persistent is True
        result = original_parameter_sources(old, standard_path='接口说明.接口.光接口', source_name='光纤接口')
        assert result['items'][0]['is_new_version']
        assert result['items'][0]['directories'] == [r'\\files\产品\1001']
        with pytest.raises(OperationalError):
            old.execute(text('DELETE FROM detail_sku_parameters'))
        # The old request remains pinned even after multiple publications and pruning.
        engine = create_engine(f'sqlite:///{source.as_posix()}')
        for number in range(4):
            with engine.begin() as db:
                db.execute(text('UPDATE detail_sku_parameters SET parameter_value = :v'), {'v': str(number)})
            newer, newer_manifest = package(tmp_path, source, str(number))
            store.publish(newer)
        engine.dispose()
        assert sku_detail(old, '1001')['items'][0]['value'] == ''
        with store.session() as current:
            assert sku_detail(current, '1001')['items'][0]['value'] == '3'
    with pytest.raises(ValueError, match='过期'):
        store.publish(old_package)
    store._prune()
    assert len([p for p in store.root.iterdir() if p.name.isdigit()]) == 3
    retained = sorted((p.name for p in store.root.iterdir() if p.name.isdigit()), key=int)
    store.rollback(retained[0])
    assert store.status()['version'] == int(retained[0])
    with pytest.raises(ValueError, match='过期'):
        store.publish(old_package)


def test_legacy_projection_materializes_category_overrides(source):
    engine = create_engine(f'sqlite:///{source.as_posix()}')
    with Session(engine) as db:
        db.add_all([
            CategoryMappingRule(
                major_category='设备', minor_category='光端机',
                source_path='接口说明.接口.光纤接口', source_key='接口说明.接口.光纤接口',
                mode='override', target_path='接口说明.接口.小类光接口', target_key='接口说明.接口.小类光接口',
            ),
            CategoryMappingRule(
                major_category='设备', minor_category='光端机',
                source_path='技术参数.电气.电压', source_key='技术参数.电气.电压',
                mode='override', action='delete',
            ),
        ])
        db.commit()
    engine.dispose()

    legacy = json.loads(snapshots.export_payload(source, snapshots.LEGACY_FORMAT_VERSION))
    rows = legacy['tables']['detail_sku_parameters']
    assert [(row['source_path'], row['standard_path_override']) for row in rows] == [
        ('接口说明.接口.光纤接口', '接口说明.接口.小类光接口'),
    ]


@pytest.mark.parametrize('corruption', ['extra', 'duplicate', 'symlink', 'hash', 'format', 'truncated', 'size', 'unlisted_column'])
def test_bad_packages_preserve_current(source, tmp_path, corruption, monkeypatch):
    valid, manifest = package(tmp_path, source)
    store = snapshots.SnapshotStore(tmp_path / 'server')
    store.publish(valid)
    with zipfile.ZipFile(valid) as archive:
        contents = {info.filename: archive.read(info) for info in archive.infolist()}
    bad = tmp_path / 'bad.zip'
    metadata = json.loads(contents['manifest.json'])
    metadata['version'] += 100
    if corruption == 'hash':
        metadata['sha256'] = '0' * 64
    if corruption == 'format':
        metadata['format'] = 99
    if corruption == 'unlisted_column':
        body = json.loads(contents['catalog.json'])
        body['tables']['tasks'][0]['lark_url'] = 'not-allowed'
        contents['catalog.json'] = snapshots.json_bytes(body)
        metadata['sha256'] = hashlib.sha256(contents['catalog.json']).hexdigest()
    contents['manifest.json'] = snapshots.json_bytes(metadata)
    with zipfile.ZipFile(bad, 'w') as archive:
        for name, value in contents.items():
            info = zipfile.ZipInfo(name)
            if corruption == 'symlink' and name == 'catalog.json':
                info.external_attr = (stat.S_IFLNK | 0o777) << 16
            archive.writestr(info, value)
        if corruption == 'extra':
            archive.writestr('../escape', b'bad')
        if corruption == 'duplicate':
            archive.writestr('catalog.json', contents['catalog.json'])
    if corruption == 'truncated':
        bad.write_bytes(b'PKbroken')
    if corruption == 'size':
        monkeypatch.setattr(snapshots, 'MAX_EXPANDED', 10)
    with pytest.raises((ValueError, zipfile.BadZipFile)):
        store.publish(bad)
    assert store.status()['version'] == manifest['version']
    assert not (tmp_path / 'escape').exists()


def test_server_http_upload_empty_state_and_check(source, tmp_path, monkeypatch):
    monkeypatch.setenv('DESIGN_SNAPSHOT_DIR', str(tmp_path / 'initial'))
    import design_server
    monkeypatch.setattr(design_server, 'store', snapshots.SnapshotStore(tmp_path / 'server'))
    archive, manifest = package(tmp_path, source)
    with TestClient(design_server.app) as client:
        assert client.get('/api/detail-catalog/sync-status').json()['ready'] is False
        assert client.get('/api/detail-catalog/categories').json()['items'] == []
        assert client.post('/api/tasks').status_code == 404
        assert client.post('/api/design-sync/upload', content=b'x').status_code == 415
        response = client.post('/api/design-sync/upload', content=archive.read_bytes(), headers={'Content-Type': 'application/zip'})
        assert response.status_code == 200, response.text
        assert client.get('/api/detail-catalog/skus/1001').status_code == 200
        check = client.post('/api/design-sync/check', json={'sha256': manifest['sha256']}).json()
        assert not check['needs_upload'] and check['checked_at'] and not check['delayed']
        assert client.post('/api/design-sync/check', json={'sha256': 'bad'}).status_code == 422
        monkeypatch.setattr(design_server, 'MAX_UPLOAD', 2)
        assert client.post('/api/design-sync/upload', content=b'123', headers={'Content-Type': 'application/zip'}).status_code == 413


def test_local_sync_lock_skips_overlapping_runs(tmp_path):
    from design_sync import exclusive_run
    lock = tmp_path / 'sync.lock'
    with exclusive_run(lock) as first:
        assert first
        with exclusive_run(lock) as second:
            assert not second
    with exclusive_run(lock) as following:
        assert following


def test_local_sender_uploads_once_then_only_checks(source, tmp_path, monkeypatch):
    from io import BytesIO
    from urllib.parse import urlsplit
    import design_sync
    monkeypatch.setenv('DESIGN_SNAPSHOT_DIR', str(tmp_path / 'initial'))
    import design_server
    monkeypatch.setattr(design_server, 'store', snapshots.SnapshotStore(tmp_path / 'server'))
    calls = []
    with TestClient(design_server.app) as client:
        class Transport:
            def open(self, request, timeout):
                assert request.full_url.startswith('http://192.168.1.200:3003/')
                calls.append(request.full_url)
                content = request.data.read() if hasattr(request.data, 'read') else request.data
                response = client.post(urlsplit(request.full_url).path, content=content, headers=dict(request.header_items()))
                assert response.status_code == 200, response.text
                return BytesIO(response.content)
        monkeypatch.setattr(design_sync.urllib.request, 'build_opener', lambda *args: Transport())
        assert design_sync.sync('192.168.1.200', source, tmp_path)['changed']
        assert not design_sync.sync('192.168.1.200', source, tmp_path)['changed']
        assert sum(url.endswith('/upload') for url in calls) == 1
        assert sum(url.endswith('/check') for url in calls) == 2


def test_local_sender_falls_back_to_legacy_package(source, tmp_path, monkeypatch):
    from io import BytesIO
    import design_sync

    uploaded = None
    legacy_payload = snapshots.export_payload(source, snapshots.LEGACY_FORMAT_VERSION)
    legacy_digest = hashlib.sha256(legacy_payload).hexdigest()

    class Transport:
        def open(self, request, timeout):
            nonlocal uploaded
            if request.full_url.endswith('/check'):
                digest = json.loads(request.data)['sha256']
                return BytesIO(json.dumps({'needs_upload': digest == legacy_digest and uploaded is None}).encode())
            uploaded = request.data.read()
            with zipfile.ZipFile(BytesIO(uploaded)) as archive:
                manifest = json.loads(archive.read('manifest.json'))
                assert manifest['format'] == snapshots.LEGACY_FORMAT_VERSION
                assert archive.read('catalog.json') == legacy_payload
            return BytesIO(json.dumps({'ready': True, 'sha256': legacy_digest, 'version': manifest['version']}).encode())

    monkeypatch.setattr(design_sync.urllib.request, 'build_opener', lambda *args: Transport())
    result = design_sync.sync('192.168.1.200', source, tmp_path)
    assert result['changed'] and uploaded
