import copy

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from config import settings
from database import Base
from models.task import Parameter
from schemas.task import CategoryMappingRule, Task
from features.field_review import mapping_review_v5_service as review
from features.field_review.similarity_group_service import current_mapping_version

SOURCE='原说明.开关量接口参数.类型'
TARGET='接口说明.开关量接口参数.信号类型'


@pytest.fixture
def db(tmp_path,monkeypatch):
    monkeypatch.setattr(settings,'TASKS_DIR',tmp_path)
    engine=create_engine('sqlite://',connect_args={'check_same_thread':False},poolclass=StaticPool)
    Base.metadata.create_all(engine)
    with sessionmaker(bind=engine)() as session:
        yield session
    engine.dispose()


def prepare(db):
    db.add(Task(id='test',name='字段确认',status='awaiting_review'))
    db.commit()
    payload,_=review.prepare_mapping_review(db,task_id='test',phase='fill_prewrite',contexts=[{
        'sku':'SKU','record_id':'record','table_id':'tbl','table_name':'电话光端机 完成2',
        'major_category':'光端机','minor_category':'电话', 'target_fields':[],'field_metadata':[],
        'parameters':[Parameter(一级='原说明',二级='开关量接口参数',参数名称='类型',参数值='干节点输出')],
    }])
    draft=copy.deepcopy(payload['draft'])
    key=payload['new_paths'][0]['assignment_key']
    draft['assignments'][key]={'action':'map','new_target_path':TARGET,'target_path':TARGET,
        'mapping_scope':'category','category_scope':{'major':'光端机','minor':'电话'}}
    return review.save_mapping_review_draft('test',draft,db=db),key


@pytest.mark.parametrize('action',['create_field','disabled'])
def test_category_target_requires_explicit_action_before_mapping_commit(db,action):
    payload,_=prepare(db)
    field=payload['field_plan'][0]
    assert field['target_path']==TARGET and field['default_action']=='pending'
    assert payload['draft']['field_actions']=={}
    version=current_mapping_version(db)
    with pytest.raises(ValueError,match='缺失字段未确认处理方式'):
        review.complete_mapping_review(db,task_id='test',expected_version=version)
    assert db.query(CategoryMappingRule).count()==0
    assert current_mapping_version(db)==version
    draft=copy.deepcopy(payload['draft'])
    draft['field_actions'][field['key']]=action
    review.save_mapping_review_draft('test',draft,db=db)
    review.complete_mapping_review(db,task_id='test',expected_version=version)
    completed=review.load_mapping_review('test')
    assert completed['draft']['field_actions']=={field['key']:action}
    assert completed['field_plan'][0]['target_path']==TARGET
    reopened=review.reopen_mapping_review(db,'test')
    assert reopened['draft']['field_actions']=={field['key']:action}


def test_switching_mapping_removes_old_field_and_does_not_reuse_its_action(db):
    payload,key=prepare(db)
    old_field=payload['field_plan'][0]
    draft=copy.deepcopy(payload['draft'])
    draft['field_actions'][old_field['key']]='disabled'
    review.save_mapping_review_draft('test',draft,db=db)
    new='接口说明.开关量接口参数.工作方式'
    draft['assignments'][key].update(target_path=new,new_target_path=new)
    refreshed=review.save_mapping_review_draft('test',draft,db=db)
    assert [entry['target_path'] for entry in refreshed['field_plan']]==[new]
    assert refreshed['draft']['field_actions']=={}
    preview=review.preview_mapping_collisions(db,task_id='test',draft=refreshed['draft'])
    assert preview['field_plan']==refreshed['field_plan']
    draft['assignments'][key]={'action':'discard'}
    discarded=review.save_mapping_review_draft('test',draft,db=db)
    assert discarded['field_plan']==[] and discarded['draft']['field_actions']=={}


def test_same_source_in_different_categories_uses_each_tables_actual_targets(db):
    for minor,target in [('电话',TARGET),('视频','接口说明.视频接口参数.信号类型')]:
        db.add(CategoryMappingRule(major_category='光端机',minor_category=minor,source_path=SOURCE,
            source_key=SOURCE.casefold(),target_path=target,target_key=target.casefold(),action='map',mode='override'))
    db.commit()
    video='接口说明.视频接口参数.信号类型'
    payload,_=review.prepare_mapping_review(db,task_id='scoped',phase='fill_prewrite',contexts=[{
        'sku':minor,'table_id':minor,'table_name':minor,'major_category':'光端机','minor_category':minor,
        'target_fields':[video] if minor=='视频' else [],
        'field_metadata':[{'field_name':video,'type':1}] if minor=='视频' else [],
        'parameters':[Parameter(一级='原说明',二级='开关量接口参数',参数名称='类型',参数值='信号')],
    } for minor in ('电话','视频')])
    preview=review.preview_mapping_collisions(db,task_id='scoped',draft=payload['draft'])
    assert [(entry['table_id'],entry['target_path']) for entry in preview['field_plan']]==[('电话',TARGET)]
    assert payload['draft']['field_actions']=={}


def test_unconfirmed_field_is_rejected_by_http_without_starting_task(db):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from database import get_db
    from api.tasks import router
    payload,_=prepare(db)
    app=FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_db]=lambda:db
    response=TestClient(app).post('/api/tasks/test/mapping-review/complete',json={'expected_version':payload['base_version']})
    assert response.status_code==400,response.text
    assert '缺失字段未确认处理方式' in response.json()['detail']
    assert db.get(Task,'test').status=='awaiting_review'
    assert db.query(CategoryMappingRule).count()==0


def test_mapping_to_existing_field_clears_obsolete_missing_requirement(db):
    payload,key=prepare(db)
    existing='技术参数.基本信息.型号'
    payload['contexts'][0]['target_fields']=[existing]
    payload['contexts'][0]['field_metadata']=[{'field_name':existing,'type':1}]
    review._write(review.mapping_review_v5_path('test'),payload)
    draft=copy.deepcopy(payload['draft'])
    draft['field_actions'][payload['field_plan'][0]['key']]='create_field'
    draft['assignments'][key].update(target_path=existing,new_target_path=existing)
    refreshed=review.save_mapping_review_draft('test',draft,db=db)
    assert refreshed['field_plan']==[] and refreshed['draft']['field_actions']=={}
