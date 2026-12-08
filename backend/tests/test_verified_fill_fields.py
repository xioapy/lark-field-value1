import asyncio
import json
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from config import settings
from database import Base
from schemas.task import CategoryMappingRule, SimilarityGroup, SimilarityGroupMember
from features.field_review import verified_fill_fields as service
from features.field_review.similarity_group_service import current_mapping_version
from features.value_fill.fill_parameter_executor import FillParameterExecutor

TARGET = '技术参数.基本信息.名称'


@pytest.fixture
def db(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, 'TASKS_DIR', tmp_path)
    monkeypatch.setattr(settings, 'EXPORTS_DIR', tmp_path)
    engine = create_engine('sqlite://', connect_args={'check_same_thread': False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    with sessionmaker(bind=engine)() as session:
        yield session
    engine.dispose()


def context(record='rec', minor='电话'):
    return {'record_id': record, 'sku': 'SAME-SKU', 'table_id': 'tbl', 'table_name': '电话 完成2',
            'major_category': '光端机', 'minor_category': minor,
            'field_metadata': [{'field_name': TARGET, 'type': 1}],
            'image_result': {'long_image_path': 'original.jpg'}}


def audit(record='rec', **changes):
    return {'record_id': record, 'table_id': 'tbl', 'table_name': '电话 完成2', 'status': 'verified',
            'target_field': TARGET, 'parameter_value': '光端机', 'final_readback_value': '光端机', **changes}


def test_registers_verified_fields_once_with_evidence_and_dry_run(db):
    contexts = [context(), context('second')]
    rows = [audit(), audit('second'), audit()]
    version = current_mapping_version(db)
    preview = service.register_verified_fill_fields(db, 'task', contexts, rows, dry_run=True)
    assert preview['eligible_fields'] == 1 and len(preview['added']) == 1
    assert db.query(CategoryMappingRule).count() == 0
    assert current_mapping_version(db) == version
    result = service.register_verified_fill_fields(db, 'task', contexts, rows)
    assert result['added'] == [{'major': '光端机', 'minor': '电话', 'target_path': TARGET}]
    rule = db.query(CategoryMappingRule).one()
    assert rule.source_path == rule.target_path == TARGET
    assert rule.first_sku == 'SAME-SKU' and rule.source_file == 'original.jpg'
    assert rule.first_parameter_value == '光端机' and rule.hit_count == 2
    assert rule.source_task_id == 'task'
    repeated = service.register_verified_fill_fields(db, 'task', contexts, rows)
    assert repeated['added'] == [] and repeated['preserved_fields'] == 1
    assert current_mapping_version(db) == result['version']


@pytest.mark.parametrize('changes', [
    {'status': 'unchanged'}, {'status': 'skipped'}, {'status': 'error'},
    {'kind': 'empty_fallback'}, {'parameter_value': '-', 'final_readback_value': '-'},
    {'parameter_value': '', 'final_readback_value': ''}, {'error_code': 'WRITE_FAILED'},
    {'final_readback_value': '其他值'}, {'record_id': 'unknown'}, {'table_id': 'other'},
    {'table_name': 'other'}, {'target_field': '技术参数.名称'},
])
def test_ignores_unwritten_or_unverified_or_unmatched_fields(db, changes):
    result = service.register_verified_fill_fields(db, 'task', [context()], [audit(**changes)])
    assert result['eligible_fields'] == 0 and result['ignored_rows'] == 1
    assert db.query(CategoryMappingRule).count() == 0


@pytest.mark.parametrize('field_changes', [
    {'type': 17}, {'is_primary': True}, {'is_read_only': True}, {'field_name': '不存在'},
])
def test_requires_writable_text_field_in_current_table(db, field_changes):
    ctx = context()
    ctx['field_metadata'][0].update(field_changes)
    assert service.register_verified_fill_fields(db, 'task', [ctx], [audit()])['eligible_fields'] == 0


def test_approved_value_is_used_and_categories_are_separated_by_record_not_sku(db):
    result = service.register_verified_fill_fields(db, 'task', [context(), context('second', '视频')],
        [audit(approved_value='审核值', final_readback_value='审核值'), audit('second')])
    assert result['eligible_fields'] == 2
    assert {row['minor'] for row in result['added']} == {'电话', '视频'}


def test_ambiguous_record_or_unknown_category_is_not_learned(db):
    assert service.register_verified_fill_fields(db, 'task', [context(), context()], [audit()])['eligible_fields'] == 0
    ctx = context()
    ctx.pop('major_category')
    ctx.pop('minor_category')
    assert service.register_verified_fill_fields(db, 'task', [ctx], [audit()])['eligible_fields'] == 0


@pytest.mark.parametrize('mode,action,status', [
    ('override', 'map', 'active'), ('disabled', 'map', 'active'),
    ('override', 'delete', 'active'), ('inherit', 'map', 'archived'),
])
def test_existing_rules_are_never_overwritten_or_reactivated(db, mode, action, status):
    existing = CategoryMappingRule(major_category='光端机', minor_category='电话',
        source_path=TARGET, source_key=TARGET.casefold(), target_path='其他.标题.名称',
        target_key='其他.标题.名称', mode=mode, action=action, status=status)
    db.add(existing)
    db.commit()
    result = service.register_verified_fill_fields(db, 'task', [context()], [audit()])
    assert result['preserved_fields'] == 1 and not result['added']
    assert (existing.mode, existing.action, existing.status, existing.target_path) == (mode, action, status, '其他.标题.名称')


def test_locked_global_rule_is_protected(db):
    group = SimilarityGroup(target_path=TARGET, target_key=TARGET.casefold(), is_locked=True)
    db.add(group)
    db.flush()
    db.add(SimilarityGroupMember(group_id=group.id, source_path=TARGET, source_key=TARGET.casefold()))
    db.commit()
    result = service.register_verified_fill_fields(db, 'task', [context()], [audit()])
    assert result['protected_fields'] == 1 and not result['added']


def test_version_conflict_rechecks_rules_before_retry(db, monkeypatch):
    original = service.commit_changes
    calls = []
    def racing_commit(db, **kwargs):
        calls.append(kwargs)
        if len(calls) == 1:
            original(db, expected_version=kwargs['expected_version'], changes=[{
                'operation': 'set_category_rule', 'major': '光端机', 'minor': '电话',
                'source_path': TARGET, 'target_path': '其他.标题.名称', 'mode': 'override'}])
            raise service.MappingVersionConflict('another reviewer committed')
        return original(db, **kwargs)
    monkeypatch.setattr(service, 'commit_changes', racing_commit)
    result = service.register_verified_fill_fields(db, 'task', [context()], [audit()])
    assert result['preserved_fields'] == 1 and result['added'] == []
    assert db.query(CategoryMappingRule).one().target_path == '其他.标题.名称'


@pytest.mark.parametrize('fail', [False, True])
def test_completion_registers_after_fill_and_reports_failure_without_losing_results(db, monkeypatch, tmp_path, fail):
    executor = FillParameterExecutor.__new__(FillParameterExecutor)
    executor.db = db
    executor.task_id = 'task'
    executor.task = SimpleNamespace(name='填写', status='running')
    executor.snapshot = SimpleNamespace(config_json='{}')
    executor.summary = {'exact_writes': 1, 'llm_writes': 0, 'empty_fallback_writes': 0, 'empty_fallback_skus': 0}
    executor.audit_rows = [audit()]
    events = []
    executor._step = lambda name, *args: events.append(name)
    executor._finalize_summary = lambda: None
    executor._build_log = lambda *args: events.append('log')
    monkeypatch.setattr('features.value_fill.fill_parameter_executor.publish_event', lambda *args: None)
    def register(*args):
        assert events[-1] == 'fill_empty_values'
        assert args == (db, 'task', contexts, executor.audit_rows)
        events.append('register')
        if fail:
            raise RuntimeError('登记暂时失败')
        return {'status': 'completed', 'added': [], 'eligible_fields': 1}
    monkeypatch.setattr(service, 'register_verified_fill_fields', register)
    contexts = [context()]
    asyncio.run(executor._finish_fill(None, 'base', contexts, 0.8, {}, markdown_artifact_available=True, run_empty_fallback=False))
    assert events.index('register') < events.index('log')
    assert executor.task.status == 'completed'
    result = json.loads((tmp_path / 'task_result.json').read_text('utf-8'))
    assert result['fill_summary']['category_fields']['status'] == ('failed' if fail else 'completed')
    assert json.loads(executor.snapshot.summary_json) == executor.summary
    if fail:
        assert executor.summary['has_warnings'] is True
