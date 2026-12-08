import copy

import pytest
from PIL import Image

from features.product_detail import batch_service as service
from features.product_detail.renderer import PageRenderer


def test_caption_edit_order_color_render_and_clear(tmp_path):
    path = str(tmp_path / 'device.png')
    Image.new('RGB', (800, 120), 'white').save(path)
    asset = {'id': 'image', 'origin': 'existing', 'anchor': '技术参数', 'decision': 'keep',
             'path': path, 'captions': [{'text': '备注：旧文字'}], 'caption_image': path + '.old.png'}
    record = {'sku': 'caption-test', 'assets': [asset], 'field_decisions': {}, 'values': {}, 'source_structure': {}}
    notes = ['尺寸：56.74×13.66×8.5mm', '备注：更新后的文字', '说明：仅作示例']
    service._apply_edit(record, {'images': [{'id': 'image', 'captions': notes}]}, ['技术参数'])
    product, template, _ = service._batch_render_input(record, {})
    markup = PageRenderer().html(product, template, embed_builtin_fonts=False).html
    assert markup.index(notes[0]) < markup.index(notes[1]) < markup.index(notes[2])
    assert 'data-caption-type="dimension" style="color:#b92b29;' in markup
    assert 'data-caption-type="note" style="color:#000000;' in markup
    assert '旧文字' not in markup and '.old.png' not in markup
    product.image_captions[path] = [{"text": "-"}, {"text": notes[1]}, {"text": " — "}]
    markup = PageRenderer().html(product, template, embed_builtin_fonts=False).html
    assert markup.count('class="pdg-image-caption"') == 1
    assert notes[1] in markup
    product.image_captions[path] = [{"text": "-"}]
    markup = PageRenderer().html(product, template, embed_builtin_fonts=False).html
    assert 'class="pdg-image-captions"' not in markup
    service._apply_edit(record, {'images': [{'id': 'image'}]}, ['技术参数'])
    assert [line['text'] for line in service._asset_captions(record, asset)] == notes
    service._apply_edit(record, {'images': [{'id': 'image', 'captions': []}]}, ['技术参数'])
    assert service._asset_captions(record, asset) == []


@pytest.mark.parametrize('notes', [[''], [' '], ['a' * 2001], ['a'] * 101])
def test_caption_edit_rejects_blank_or_oversized_lines(notes):
    record = {'field_decisions': {}, 'assets': [{'id': 'image', 'origin': 'existing', 'anchor': '技术参数', 'decision': 'keep'}]}
    with pytest.raises(ValueError, match='图注最多'):
        service._apply_edit(record, {'images': [{'id': 'image', 'captions': notes}]}, ['技术参数'])


def test_caption_override_survives_unique_reextraction():
    old = {'id': 'main-png', 'origin': 'extracted', 'source_kind': 'main_png', 'anchor': '技术参数',
           'field_name': '图片｜技术参数', 'decision': 'keep', 'path': 'old.png',
           'caption_override': [{'text': '备注：人工确认'}]}
    new = {**old, 'path': 'new.png'}
    del new['caption_override']
    record = {'assets': [new], 'manifest': {'crops': []}}
    service._carry_image_decisions(record, [copy.deepcopy(old)], {'crops': []})
    assert record['assets'][0]['path'] == 'new.png'
    assert record['assets'][0]['caption_override'] == old['caption_override']
