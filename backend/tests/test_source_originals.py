import pytest

from features.parameter_extraction import source_originals as originals


@pytest.mark.parametrize('changed', ['none', 'base_token', 'table_id', 'record_id', 'sku', 'image_path', 'content'])
def test_original_survives_task_change_but_checks_record_and_content(tmp_path, monkeypatch, changed):
    monkeypatch.setattr(originals.settings, 'DATA_DIR', tmp_path / 'data')
    monkeypatch.setattr(originals.settings, 'TASKS_DIR', tmp_path / 'old-tasks')
    record = dict(base_token='base', table_id='table', record_id='record', sku='123', image_path='folder')
    source = tmp_path / 'old-image.jpg'
    source.write_bytes(b'original')
    saved = originals.save_original(record, source)
    source.unlink()
    monkeypatch.setattr(originals.settings, 'TASKS_DIR', tmp_path / 'new-tasks')
    # A new task's field values and source-task IDs must not invalidate the original.
    record.update(source_task_id='new-task', values={'P.S.N': 'changed'})
    if changed == 'content':
        saved.write_bytes(b'changed')
    elif changed != 'none':
        record[changed] = 'other'
    assert originals.find_original(record) == (saved if changed == 'none' else None)


def test_new_image_processing_task_uses_original_without_source_directory(tmp_path, monkeypatch):
    from features.parameter_extraction.image_processor import ImageProcessor
    monkeypatch.setattr(originals.settings, 'DATA_DIR', tmp_path / 'data')
    record = dict(base_token='base', table_id='table', record_id='record', sku='123', image_path=r'D:\missing-folder')
    source = tmp_path / 'image.jpg'
    source.write_bytes(b'original')
    originals.save_original(record, source)
    source.unlink()
    processor = ImageProcessor(confidence_threshold=1)
    processor.output_dir = tmp_path / 'new-task' / 'image'
    result = processor.process_sku_list([{**record, '详情图路径': record['image_path'], '_image_source': 'lark'}])[0]
    assert result['image_source'] == 'persistent_record_original'
    from pathlib import Path
    assert Path(result['long_image_path']).read_bytes() == b'original'


def test_original_markdown_uses_the_same_checked_record_identity(tmp_path, monkeypatch):
    monkeypatch.setattr(originals.settings, 'DATA_DIR', tmp_path / 'data')
    record = dict(base_token='base', table_id='table', record_id='record', sku='123', image_path='folder')
    source = tmp_path / 'original.jpg'
    source.write_bytes(b'original')
    markdown = tmp_path / 'original.md'
    markdown.write_text('产品概述.产品概述.产品名称:设备', encoding='utf-8')
    originals.save_original(record, source, markdown=markdown)

    assert originals.find_original_markdown(record) == '产品概述.产品概述.产品名称:设备'
    assert originals.find_original_markdown({**record, 'record_id': 'other'}) is None
