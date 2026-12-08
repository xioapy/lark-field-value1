import json

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from database import Base
from config import settings
from models.task import Parameter, MappingReviewPreReplace
from schemas.task import Task, TaskConfigSnapshot, SimilarityGroup
from features.field_review.mapping_review_v5_service import prepare_mapping_review, preview_pre_replace


@pytest.fixture
def db():
    engine=create_engine('sqlite://',connect_args={'check_same_thread':False},poolclass=StaticPool)
    Base.metadata.create_all(engine)
    with sessionmaker(bind=engine)() as session:
        yield session
    engine.dispose()


def prepare(db, tmp_path, monkeypatch, fields, *, rerun=True, secondary='物理特性'):
    monkeypatch.setattr(settings,'TASKS_DIR',tmp_path)
    db.add(Task(id='test',name='测试',status='awaiting_review'))
    db.add(TaskConfigSnapshot(task_id='test',task_type='fill_parameters',
        config_json=json.dumps({'rerun_by_skus':{'source_task_id':'source'}} if rerun else {})))
    db.commit()
    return prepare_mapping_review(db,task_id='test',phase='fill_prewrite',contexts=[{
        'sku':'SKU','record_id':'r','table_id':'tbl','table_name':'设备',
        'field_metadata':[{'field_name':field,'type':1} for field in fields],
        'target_fields':fields,
        'parameters':[Parameter(一级='原产品规格',二级=secondary,参数名称='产品尺寸',参数值='180mm')],
    }])[0]


def preview(db, **extra):
    rule=MappingReviewPreReplace(mode='level3',standard_scope='feishu',processing_scope='all',
                                target_parameter_name='尺寸',**extra)
    return preview_pre_replace(db,task_id='test',draft={'pre_replace':rule.model_dump()})['rows'][0]


def test_name_match_uses_complete_feishu_path_and_prefers_same_secondary(db,tmp_path,monkeypatch):
    prepare(db,tmp_path,monkeypatch,['技术参数.物理特性.尺寸','接口说明.安装.尺寸'])
    row=preview(db)
    assert row['matched'] and row['target_path']=='技术参数.物理特性.尺寸'
    assert row['preview_path']==row['target_path']
    assert row['group_source']=='feishu' and row['action']=='map'
    assert row['candidates']==['技术参数.物理特性.尺寸']


def test_same_secondary_ambiguous_requires_explicit_complete_path(db,tmp_path,monkeypatch):
    prepare(db,tmp_path,monkeypatch,['技术参数.物理特性.尺寸','接口说明.物理特性.尺寸'])
    row=preview(db)
    assert not row['matched'] and row['requires_choice'] and not row['selected_by_default']
    assert len(row['candidates'])==2
    chosen=preview(db,target_choices={row['assignment_key']:'接口说明.物理特性.尺寸'})
    assert chosen['matched'] and chosen['target_path']=='接口说明.物理特性.尺寸'
    with pytest.raises(ValueError,match='已不在当前候选范围'):
        preview(db,target_choices={row['assignment_key']:'其他.安装.尺寸'})


def test_without_same_secondary_unique_complete_target_is_used(db,tmp_path,monkeypatch):
    prepare(db,tmp_path,monkeypatch,['技术参数.安装.尺寸'])
    assert preview(db)['target_path']=='技术参数.安装.尺寸'


def test_feishu_scope_rejects_non_rerun_and_no_match_does_not_fabricate_target(db,tmp_path,monkeypatch):
    prepare(db,tmp_path,monkeypatch,['技术参数.物理特性.体积'])
    assert not preview(db)['matched']
    snapshot=db.query(TaskConfigSnapshot).filter_by(task_id='test').one()
    snapshot.config_json='{}'
    db.commit()
    with pytest.raises(ValueError,match='只有填写参数重跑'):
        preview(db)


def test_level1_replacement_also_matches_only_feishu_fields(db,tmp_path,monkeypatch):
    prepare(db,tmp_path,monkeypatch,['技术参数.物理特性.产品尺寸'])
    rows=preview_pre_replace(db,task_id='test',draft={'pre_replace':{
        'mode':'level1','source_level1':'原产品规格','target_level1':'技术参数',
        'standard_scope':'feishu','processing_scope':'all'}})['rows']
    assert rows[0]['matched'] and rows[0]['target_path']=='技术参数.物理特性.产品尺寸'


def test_name_only_mode_can_use_existing_global_range_for_ordinary_task(db,tmp_path,monkeypatch):
    prepare(db,tmp_path,monkeypatch,[],rerun=False)
    target='技术参数.物理特性.尺寸'
    db.add(SimilarityGroup(target_path=target,target_key=target.casefold(),status='active'))
    db.commit()
    rows=preview_pre_replace(db,task_id='test',draft={'pre_replace':{
        'mode':'level3','standard_scope':'global','target_parameter_name':'尺寸','processing_scope':'all'}})['rows']
    assert rows[0]['matched'] and rows[0]['target_path']==target


def test_http_response_keeps_level3_feishu_and_manual_candidates(db,tmp_path,monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from database import get_db
    from api.tasks import router
    prepare(db,tmp_path,monkeypatch,['技术参数.物理特性.尺寸','接口说明.物理特性.尺寸'])
    app=FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_db]=lambda:db
    client=TestClient(app)
    body={'draft':{'pre_replace':{'mode':'level3','standard_scope':'feishu','processing_scope':'all',
                                 'target_parameter_name':'尺寸'}}}
    response=client.post('/api/tasks/test/mapping-review/pre-replace-preview',json=body)
    assert response.status_code==200,response.text
    row=response.json()['rows'][0]
    assert response.json()['mode']=='level3'
    assert row['requires_choice'] and len(row['candidates'])==2
    body['draft']['pre_replace']['target_choices']={row['assignment_key']:row['candidates'][0]}
    response=client.post('/api/tasks/test/mapping-review/pre-replace-preview',json=body)
    assert response.status_code==200,response.text
    assert response.json()['rows'][0]['group_source']=='feishu'
