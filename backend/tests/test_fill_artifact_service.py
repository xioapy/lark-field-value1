import json
import io
import zipfile
from datetime import datetime, timedelta

import pytest
from PIL import Image
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from database import Base
from schemas.task import Task, TaskConfigSnapshot
from features.workflow import fill_artifact_service as artifacts
from features.parameter_extraction import source_originals


@pytest.fixture
def chain(tmp_path, monkeypatch):
    monkeypatch.setattr(artifacts.settings, 'TASKS_DIR', tmp_path / 'tasks')
    monkeypatch.setattr(artifacts.settings, 'DATA_DIR', tmp_path / 'data')
    engine = create_engine('sqlite://')
    Base.metadata.create_all(engine)
    db = sessionmaker(bind=engine)()
    for index, task_id in enumerate(['root', 'sibling', 'other', 'new']):
        config = {'extraction_method': 'markdown', 'fill_config': {'tables': [{'table_id': 'tbl', 'view_id': 'view'}]}}
        if task_id in {'sibling', 'new'}:
            config['rerun_by_skus'] = {'source_task_id': 'root', 'skus': ['A']}
        db.add(Task(id=task_id, name=task_id, status='completed', created_at=datetime(2026, 11, 5) + timedelta(seconds=index)))
        db.add(TaskConfigSnapshot(task_id=task_id, task_type='fill_parameters', config_json=json.dumps(config)))
        folder = artifacts.settings.TASKS_DIR / f'{task_id}_extraction_markdown'
        folder.mkdir(parents=True)
        (folder / 'A.md').write_text('技术参数.基本信息.名称:' + ('新设备' if task_id == 'new' else '旧设备'), encoding='utf-8')
        (folder / 'manifest.json').write_text(json.dumps({'images': [{'index': 1, 'sku': 'A', 'category': '设备',
            'status': 'completed', 'markdown_file': 'A.md', 'image_name': 'A_long.jpg'}]}, ensure_ascii=False), encoding='utf-8')
    db.commit()
    source = tmp_path / 'selected.jpg'
    Image.new('RGB', (80, 100), 'red').save(source)
    context = {'sku': 'A', 'record_id': 'rA', 'table_id': 'tbl', 'table_name': '设备', 'path': r'D:\skuA',
               'image_result': {'long_image_path': str(source)}}
    yield db, context, tmp_path
    db.close()
    engine.dispose()


def test_rerun_publishes_only_its_chain_and_keeps_original_versions(chain):
    db, context, _ = chain
    outcome = artifacts.publish_fill_artifacts(db, 'new', 'base', [context])
    assert outcome['errors'] == {} and len(outcome['updated']) == 1
    assert artifacts.fill_task_root(db, 'sibling') == 'root'
    for task_id in ['root', 'sibling', 'new']:
        folder, _, data = artifacts._manifest(task_id)
        assert (folder / data['images'][0]['markdown_file']).read_text(encoding='utf-8').endswith('新设备')
        assert data['images'][0]['latest_source_task_id'] == 'new'
        assert data['images'][0]['record_id'] == 'rA'
        with zipfile.ZipFile(artifacts.settings.TASKS_DIR / f'{task_id}_extraction_markdown.zip') as archive:
            assert archive.read('A.md').decode().endswith('新设备')
            assert 'image/' in ' '.join(archive.namelist())
    folder, _, _ = artifacts._manifest('other')
    assert (folder / 'A.md').read_text(encoding='utf-8').endswith('旧设备')
    identity = {'base_token': 'base', 'table_id': 'tbl', 'record_id': 'rA', 'sku': 'A',
                'image_path': context['path'], 'fill_source_task_id': 'root'}
    assert source_originals.find_original(identity).read_bytes() == open(context['image_result']['long_image_path'], 'rb').read()
    assert source_originals.find_original_markdown(identity).endswith('新设备')
    assert source_originals.find_original({**identity, 'fill_source_task_id': 'other'}) is None
    history = list((artifacts.settings.TASKS_DIR / 'temp' / 'fill-artifact-history').rglob('*.bak'))
    assert any(path.read_bytes().decode(errors='ignore').endswith('旧设备') for path in history)
    assert artifacts.publish_fill_artifacts(db, 'new', 'base', [context])['errors'] == {}
    assert len(list((artifacts.settings.TASKS_DIR / 'temp' / 'fill-artifact-history').rglob('*.bak'))) == len(history)


def test_file_failure_restores_the_entire_pair_and_can_retry(chain, monkeypatch):
    db, context, _ = chain
    folder, manifest, _ = artifacts._manifest('root')
    old_md, old_manifest = (folder / 'A.md').read_bytes(), manifest.read_bytes()
    write = artifacts._atomic_bytes
    failed = []
    def fail_once(path, content):
        if path == manifest and not failed:
            failed.append(True)
            raise OSError('模拟磁盘错误')
        return write(path, content)
    monkeypatch.setattr(artifacts, '_atomic_bytes', fail_once)
    result = artifacts.publish_fill_artifacts(db, 'new', 'base', [context])
    assert '模拟磁盘错误' in result['errors']['rA']
    assert (folder / 'A.md').read_bytes() == old_md and manifest.read_bytes() == old_manifest
    (folder / 'A.md').write_text('模拟崩溃后的中间态', encoding='utf-8')
    assert artifacts.publish_fill_artifacts(db, 'new', 'base', [context])['errors'] == {}


def test_running_same_sku_is_rejected_but_independent_chain_is_allowed(chain):
    db, _, _ = chain
    db.get(Task, 'sibling').status = 'awaiting_review'
    db.commit()
    with pytest.raises(ValueError, match='正在重跑'):
        artifacts.validate_rerun_slot(db, 'root', ['A'])
    artifacts.validate_rerun_slot(db, 'root', ['B'])
    artifacts.validate_rerun_slot(db, 'other', ['A'])


def test_rerun_slot_uses_record_ids_when_both_tasks_have_them(chain):
    db, _, _ = chain
    sibling=db.get(Task,'sibling')
    sibling.status='pending'
    row=db.query(TaskConfigSnapshot).filter_by(task_id='sibling').one()
    config=json.loads(row.config_json)
    config['rerun_by_skus']['record_ids']=['rA']
    row.config_json=json.dumps(config)
    db.commit()
    artifacts.validate_rerun_slot(db,'root',['A'],record_ids=['rB'])
    with pytest.raises(ValueError,match='正在重跑'):
        artifacts.validate_rerun_slot(db,'root',['A'],record_ids=['rA'])
    with pytest.raises(ValueError,match='正在重跑'):
        artifacts.validate_rerun_slot(db,'root',['A'])


def test_archived_parent_keeps_the_existing_chain_usable(chain):
    db, _, _ = chain
    snapshot = db.query(TaskConfigSnapshot).filter_by(task_id='root').one()
    snapshot.config_json = json.dumps({'resume_from_markdown': {'source_task_id': 'archived'}})
    db.commit()
    assert artifacts.fill_task_root(db, 'new') == 'root'
    assert artifacts.fill_task_root(db, 'root') == 'root'


def test_older_rerun_cannot_replace_newer_published_artifacts(chain):
    db, context, _ = chain
    assert not artifacts.publish_fill_artifacts(db, 'new', 'base', [context])['errors']
    folder, manifest, _ = artifacts._manifest('root')
    previous = manifest.read_bytes()
    result = artifacts.publish_fill_artifacts(db, 'sibling', 'base', [context])
    assert '已有较新重跑产物' in result['errors']['rA']
    assert manifest.read_bytes() == previous
    assert (folder / 'A.md').read_text(encoding='utf-8').endswith('新设备')


def test_invalid_markdown_does_not_replace_old_pair(chain):
    db, context, _ = chain
    folder, _, _ = artifacts._manifest('new')
    (folder / 'A.md').write_text('这不是参数Markdown', encoding='utf-8')
    assert artifacts.publish_fill_artifacts(db, 'new', 'base', [context])['errors']
    folder, _, _ = artifacts._manifest('root')
    assert (folder / 'A.md').read_text(encoding='utf-8').endswith('旧设备')


@pytest.mark.asyncio
@pytest.mark.parametrize('force_new', [False, True])
async def test_fill_uses_latest_chain_markdown_but_selected_rerun_reextracts(chain, force_new):
    from models.task import ExtractionMethod, Parameter
    from features.value_fill.fill_parameter_executor import FillParameterExecutor
    from features.parameter_extraction.parameter_extractor import ExtractionOutput
    db, context, _ = chain
    assert not artifacts.publish_fill_artifacts(db, 'new', 'base', [context])['errors']
    context.update(base_token='base', fill_source_task_id='root', force_new_images=force_new)
    calls = []
    class Extractor:
        async def extract_many(self, targets, **_):
            calls.extend(targets)
            return [ExtractionOutput([Parameter(一级='技术参数', 二级='基本信息', 参数名称='名称', 参数值='重新识别')],
                                     '技术参数.基本信息.名称:重新识别')]
    executor = FillParameterExecutor.__new__(FillParameterExecutor)
    executor.summary = {'records_processed': 0}
    result = await executor._extract_contexts(Extractor(), [context], 1, ExtractionMethod.MARKDOWN, report_progress=False)
    assert len(result) == 1 and executor.summary['records_processed'] == 1
    assert bool(calls) is force_new
    assert context['parameters'][0].参数值 == ('重新识别' if force_new else '新设备')


@pytest.mark.asyncio
async def test_mismatched_latest_pair_is_audited_without_blocking_other_skus(chain):
    from models.task import ExtractionMethod, Parameter
    from features.value_fill.fill_parameter_executor import FillParameterExecutor
    from features.parameter_extraction.parameter_extractor import ExtractionOutput
    db, context, folder = chain
    assert not artifacts.publish_fill_artifacts(db, 'new', 'base', [context])['errors']
    mismatched = folder / 'wrong.jpg'
    Image.new('RGB', (80, 100), 'blue').save(mismatched)
    context.update(base_token='base', fill_source_task_id='root', image_result={'long_image_path': str(mismatched)})
    fresh = {**context, 'record_id': 'rB', 'sku': 'B'}
    fresh.pop('fill_source_task_id')
    class Extractor:
        async def extract_many(self, targets, **_):
            assert len(targets) == 1
            return [ExtractionOutput([Parameter(一级='技术参数', 二级='基本信息', 参数名称='名称', 参数值='B')],
                                     '技术参数.基本信息.名称:B')]
    executor = FillParameterExecutor.__new__(FillParameterExecutor)
    executor.summary = {'records_processed': 0}
    executor.audit_rows = []
    result = await executor._extract_contexts(Extractor(), [context, fresh], 1, ExtractionMethod.MARKDOWN, report_progress=False)
    assert result == [fresh]
    assert executor.audit_rows[0]['error_code'] == 'LATEST_ARTIFACT_INVALID'
