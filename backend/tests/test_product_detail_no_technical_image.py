import copy

import pytest
from PIL import Image

from features.product_detail import batch_service as service
from features.product_detail.renderer import PageRenderer
from test_product_detail_batch import setup, create, png


def test_no_technical_image_removes_all_technical_assets_and_captions_only(tmp_path):
    path = str(tmp_path / 'device.png')
    Image.new('RGB', (800, 100), 'white').save(path)
    assets = [
        {'id': 'png', 'origin': 'extracted', 'source_kind': 'main_png', 'anchor': '技术参数'},
        {'id': 'crop', 'origin': 'extracted', 'anchor': '技术参数'},
        {'id': 'existing', 'origin': 'existing', 'anchor': '技术参数.基本信息'},
        {'id': 'interface', 'origin': 'extracted', 'anchor': '接口说明'},
    ]
    for asset in assets:
        asset.update(path=path, decision='keep', captions=[{'text': '备注：' + asset['id']}])
    record = {'sku': 'none-test', 'technical_image_mode': 'none', 'assets': assets,
              'values': {'技术参数.基本信息.型号': 'TEST'}, 'source_structure': {}}
    before = copy.deepcopy(assets)
    assert [a['id'] for a in service._included_assets(record)] == ['interface']
    product, template, _ = service._batch_render_input(record, {})
    markup = PageRenderer().html(product, template, embed_builtin_fonts=False).html
    assert '备注：interface' in markup and 'TEST' in markup
    assert all('备注：' + name not in markup for name in ('png', 'crop', 'existing'))
    assert service._technical_asset(record) is None and service._main_png_sizing(record) is None
    assert assets == before
    record['technical_image_mode'] = 'auto'
    assert {a['id'] for a in service._included_assets(record)} == {'crop', 'existing', 'interface'}


def test_no_technical_image_skips_hidden_conflicts_but_not_other_images(tmp_path):
    path = str(tmp_path / 'original.png')
    Image.new('RGB', (800, 100), 'white').save(path)
    asset = {'id': 'crop', 'origin': 'extracted', 'anchor': '技术参数', 'decision': 'pending',
             'reextract_conflict': True, 'image_error': 'bad input'}
    record = {'sku': 'test', 'original': path, 'generated': path, 'technical_image_mode': 'none', 'assets': [asset]}
    assert service._issues(record) == []
    asset['anchor'] = '接口说明'
    assert '图片归属或已有附件冲突未确认' in service._issues(record)
    asset['anchor'] = ''
    assert not service._technical_image_excluded(record, asset)


def test_no_image_selected_batch_default_inherit_and_restore(setup, tmp_path):
    db, fake = setup
    task = create(db)
    path = tmp_path / 'device.png'
    path.write_bytes(png())
    state = service._load(db, task)
    for record in state['records']:
        record.update(image_source_mode='extract', extracted=True, template={'canvas': {}}, technical_image_mode='screenshot',
                      assets=[{'id': 'device', 'origin': 'extracted', 'field_name': '图片｜技术参数',
                               'anchor': '技术参数', 'decision': 'keep', 'path': str(path),
                               'caption_override': [{'text': '备注：人工图注'}]}])
    service._save(db, task, state)
    revision = state['records'][0]['revision']
    assert service.reserve_technical_image(db, task, 'selected', 'none', {'r1': revision})['generating'] == 1
    service.run_operation(task, {'technical_image': True})
    state = service._load(db, task)
    first, second = state['records']
    assert list(service._included_assets(first)) == [] and not service.attachments_available(first)
    assert len(list(service._included_assets(second))) == 1
    assert service.public_review(db, task, record_id='r1')['records'][0]['image_count'] == 0
    assert service.public_review(db, task, record_id='r1')['records'][0]['assets'][0]['technical_image_excluded']
    with pytest.raises(ValueError, match='版本或状态已变化'):
        service.reserve_technical_image(db, task, 'selected', 'screenshot', {'r1': revision})
    assert service.reserve_technical_image(db, task, 'batch', 'none', {})['generating'] == 1
    service.run_operation(task, {'technical_image': True})
    first = service._load(db, task)['records'][0]
    service.reserve_technical_image(db, task, 'selected', 'auto', {'r1': first['revision']})
    service.run_operation(task, {'technical_image': True})
    first = service._load(db, task)['records'][0]
    assert len(list(service._included_assets(first))) == 1
    assert first['assets'][0]['caption_override'] == [{'text': '备注：人工图注'}]
    service.reserve_technical_image(db, task, 'selected', 'inherit', {'r1': first['revision']})
    service.run_operation(task, {'technical_image': True})
    first = service._load(db, task)['records'][0]
    assert first['technical_image_mode'] == 'none' and not first.get('technical_image_override')
    assert not list(service._included_assets(first))
    assert not fake.uploads and not fake.text_writes
