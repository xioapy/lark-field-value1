import copy
import json
from pathlib import Path

import pytest
from PIL import Image, ImageDraw

from features.product_detail import batch_service as service
from features.product_detail import image_placement_service as placement
from features.field_review.similarity_group_service import current_mapping_version
from test_product_detail_batch import setup, create


COLUMNS = ['技术参数.基本信息.名称', '接口说明.光接口参数.速率']
MAPPINGS = [{'source_path': '技术参数.产品概述.产品名称', 'target_path': COLUMNS[0], 'source_position': '1'}]


def sample(folder, record_id='r1', *, title='产品规格信息', parent=''):
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    lines = [{'text': title, 'bbox': [250,40,550,90], 'confidence': .99},
             {'text': '产品概述', 'bbox': [40,300,180,330], 'confidence': .99},
             {'text': '技术参数', 'bbox': [250,450,550,500], 'confidence': .99}]
    detections = [{'label': 'doc_title', 'coordinate': [250,40,550,90]},
                  {'label': 'doc_title', 'coordinate': [250,450,550,500]}]
    image = Image.new('RGB', (800,600), 'white')
    draw = ImageDraw.Draw(image)
    draw.rectangle(lines[0]['bbox'], fill='black')
    draw.rectangle(lines[1]['bbox'], fill=(20,120,180))
    if parent:
        lines.insert(0, {'text': parent, 'bbox': [250,0,550,30], 'confidence': .99})
        detections[0]['coordinate'] = [250,0,550,30]
        draw.rectangle([250,0,550,30], fill='black')
        draw.rectangle([250,40,550,90], fill=(20,120,180))
    original = folder/'original.png'
    image.save(original)
    ocr = folder/'ocr.json'
    ocr.write_text(json.dumps(lines,ensure_ascii=False),encoding='utf-8')
    return {'record_id': record_id, 'sku': record_id, 'revision': 1, 'status': 'blocked',
        'category': ['光端机','电话'], 'original': str(original), 'input_attachments': {},
        'assets': [{'id':'crop-1','origin':'extracted','title':title,'anchor':'','decision':'keep',
                    'path':str(original),'source_box':[0,90,800,300]}],
        'manifest': {'ocr_path':str(ocr),'detections':detections,'extraction_version':2,'crops':[]},
        'values': {}, 'journal': {}}


def preview(state, **changes):
    return placement.preview(state,'r1',{'revision':1,'asset_id':'crop-1','anchor':'技术参数','scope':'batch',**changes},
        options=service._record_options,mappings=lambda _:MAPPINGS,mapping_version=1)


def test_recommends_parent_from_child_mapping_and_stops_at_next_primary(tmp_path):
    row = sample(tmp_path, title='旧版规格')
    info = placement.describe(row,row['assets'][0],COLUMNS,MAPPINGS)
    assert info['level']=='一级' and info['recommended_anchor']=='技术参数'
    assert '产品概述' in info['evidence'] and '技术参数.基本信息' in info['evidence']


def test_no_recommendation_if_child_mappings_split_primaries_or_ocr_is_uncertain(tmp_path):
    row = sample(tmp_path, title='旧版规格')
    maps = MAPPINGS + [{'source_path':'技术参数.产品概述.数量','target_path':COLUMNS[1]}]
    info = placement.describe(row,row['assets'][0],COLUMNS,maps)
    assert not info['recommended_anchor'] and '多个标准一级' in info['evidence']
    lines = json.loads(Path(row['manifest']['ocr_path']).read_text('utf-8'))
    lines[0]['confidence'] = .8
    Path(row['manifest']['ocr_path']).write_text(json.dumps(lines),encoding='utf-8')
    assert not placement.describe(row,row['assets'][0],COLUMNS,MAPPINGS)['case_key']


def test_recommends_configured_primary_only_after_sku_mapping(tmp_path):
    row = sample(tmp_path)
    asset = row['assets'][0]
    info = placement.describe(row, asset, COLUMNS, MAPPINGS)
    assert info['recommended_anchor'] == '技术参数'
    assert '使用配置' in info['evidence']
    rules = [{'source_path':'产品规格信息.产品概述.速率','target_path':COLUMNS[1]}]
    assert placement.describe(row, asset, COLUMNS, rules)['recommended_anchor'] == '接口说明'


def test_recommends_same_named_secondary_without_overriding_sku_mapping(tmp_path):
    row = sample(tmp_path, title='接口参数', parent='接口参数')
    asset = row['assets'][0]
    info = placement.describe(row, asset, COLUMNS)
    assert info['level'] == '二级' and info['recommended_anchor'] == '接口说明.接口说明'
    rules = [{'source_path':'接口参数.接口参数.速率','target_path':COLUMNS[1]}]
    assert placement.describe(row, asset, COLUMNS, rules)['recommended_anchor'] == '接口说明.光接口参数'


@pytest.mark.parametrize('field,value', [('status','published'),('status','excluded'),('journal',{'file':'token'}),
    ('text_journal',{'field':'written'}),('attachment_write',{'status':'uploading'}),('category',['其他','电话'])])
def test_batch_preview_skips_other_scopes_and_write_progress(tmp_path,field,value):
    rows = [sample(tmp_path/'a'),sample(tmp_path/'b','r2')]
    rows[1][field] = value
    result = preview({'records':rows,'columns':COLUMNS})
    assert result['record_count']==1 and result['matches'][0]['record_id']=='r1'


@pytest.mark.parametrize('patch', [{'anchor':'技术参数'}, {'manual':True}, {'decision':'exclude'},
                                  {'decision':'pending'}, {'image_error':'无法读取'}, {'origin':'existing'}])
def test_batch_preserves_existing_decisions_and_manual_images(tmp_path,patch):
    rows = [sample(tmp_path/'a'),sample(tmp_path/'b','r2')]
    rows[1]['assets'][0].update(patch)
    assert preview({'records':rows,'columns':COLUMNS})['record_count']==1


def test_current_scope_and_duplicate_titles_with_different_parents_are_separated(tmp_path):
    rows = [sample(tmp_path/'a',title='图片说明',parent='产品规格信息'),
            sample(tmp_path/'b','r2',title='图片说明',parent='接口说明'),
            sample(tmp_path/'c','r3',title='图片说明',parent='产品规格信息')]
    state={'records':rows,'columns':COLUMNS}
    result=preview(state)
    assert {row['record_id'] for row in result['matches']}=={'r1','r3'}
    assert preview(state,scope='current')['record_count']==1
    with pytest.raises(ValueError,match='不能选择参数名称'):
        preview(state,anchor=COLUMNS[0])


def test_preview_signature_changes_for_concurrency_and_source_changes(tmp_path):
    state={'records':[sample(tmp_path/'a'),sample(tmp_path/'b','r2')],'columns':COLUMNS}
    first=preview(state)['signature']
    state['records'][1]['revision']+=1
    assert preview(state)['signature']!=first
    state['records'][1]['revision']-=1
    image=Image.open(state['records'][1]['original']).convert('RGB')
    image.putpixel((799,599),(0,0,0))
    image.save(state['records'][1]['original'])
    assert preview(state)['signature']!=first


def test_explicit_current_pending_image_can_be_confirmed_without_changing_other_pending_images(tmp_path):
    rows=[sample(tmp_path/'a'),sample(tmp_path/'b','r2')]
    for row in rows:
        row['assets'][0]['decision']='pending'
    result=preview({'records':rows,'columns':COLUMNS})
    assert result['record_count']==1 and result['matches'][0]['record_id']=='r1'


def seed_batch(db,monkeypatch):
    task=create(db)
    state=service._load(db,task)
    state['columns']=COLUMNS
    state['request']['image_source_mode']='extract'
    for row in state['records']:
        row.update(sample(service._root(task)/row['record_id'],row['record_id']), prepared=True,extracted=True,
                   historical_values={},field_decisions={},field_differences=[])
    service._save(db,task,state)
    monkeypatch.setattr(service,'_record_mappings',lambda *_:MAPPINGS)
    return task


@pytest.mark.parametrize('scope,count',[('current',1),('batch',2)])
def test_saved_plan_regenerates_only_selected_scope_and_keeps_text_rules(setup,monkeypatch,scope,count):
    from schemas.task import CategoryMappingRule
    db,fake=setup
    task=seed_batch(db,monkeypatch)
    state=service._load(db,task)
    before=copy.deepcopy(state['records'][1])
    version=current_mapping_version(db)
    request={'revision':1,'asset_id':'crop-1','anchor':'技术参数','scope':scope}
    result=service.preview_image_placement(db,task,'r1',request)
    assert result['record_count']==count
    service.edit_record(db,task,'r1',{'revision':1,'images':[{'id':'crop-1','anchor':'技术参数','decision':'keep'}],
        'image_placements':[{**request,'signature':result['signature']}]})
    saved=service._load(db,task)
    assert len(saved['operation_ids'])==count
    for row in saved['records'][:count]:
        assert row['assets'][0]['anchor']=='技术参数' and row['assets'][0]['manual']
        assert row['assets'][0]['placement_decision']['scope']==scope
    if scope=='current': assert saved['records'][1]==before
    service.run_operation(task)
    assert service._load(db,task)['operation'] is None
    assert db.query(CategoryMappingRule).count()==0 and current_mapping_version(db)==version
    assert not fake.text_writes and not fake.uploads and not fake.creates


def test_stale_plan_or_mismatched_current_choice_is_rejected_before_modifying_records(setup,monkeypatch):
    db,_=setup
    task=seed_batch(db,monkeypatch)
    request={'revision':1,'asset_id':'crop-1','anchor':'技术参数','scope':'batch'}
    result=service.preview_image_placement(db,task,'r1',request)
    edits={'revision':1,'images':[{'id':'crop-1','anchor':'技术参数','decision':'keep'}],
        'image_placements':[{**request,'signature':result['signature']}]}
    state=service._load(db,task)
    state['records'][1]['revision']+=1
    service._save(db,task,state)
    before=copy.deepcopy(service._load(db,task))
    with pytest.raises(ValueError,match='匹配范围已变化'):
        service.edit_record(db,task,'r1',edits)
    assert service._load(db,task)==before
    edits['image_placements'][0]['signature']=service.preview_image_placement(db,task,'r1',request)['signature']
    edits['images'][0]['anchor']='接口说明'
    with pytest.raises(ValueError,match='选择与归属方案不一致'):
        service.edit_record(db,task,'r1',edits)
    assert service._load(db,task)==before
