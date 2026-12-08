from pathlib import Path
from types import SimpleNamespace

import pytest
from PIL import Image

from features.workflow import sku_rerun_service


class FakeLarkClient:
    def __init__(self, source_path: Path):
        self.source_path = source_path

    def resolve_url(self, _url):
        return {"base_token": "base"}

    def list_tables(self, _base):
        return [{"table_id": "tbl", "name": "设备"}]

    def list_views(self, _base, _table):
        return [{"view_id": "vew", "view_name": "待处理"}]

    def list_fields(self, _base, _table):
        return [{"field_name": "SKU"}, {"field_name": "路径"}]

    def list_records(self, _base, _table, *, view_id):
        return [{"record_id": "r1", "fields": {"SKU": "A", "路径": str(self.source_path)}}]


def _write_image(path: Path):
    Image.new("RGB", (80, 120), "white").save(path)


def test_manual_rerun_preflight_lists_all_images_and_rejects_outside_selection(tmp_path, monkeypatch):
    detail_dir = tmp_path / "详情"
    detail_dir.mkdir()
    image_04 = detail_dir / "详情4.jpg"
    image_04_1 = detail_dir / "详情4-1.jpg"
    image_05 = detail_dir / "详情5.jpg"
    image_05_1 = detail_dir / "详情5-1.jpg"
    for image in (image_04, image_04_1, image_05, image_05_1):
        _write_image(image)
    (detail_dir / "notes.txt").write_text("ignored", encoding="utf-8")
    monkeypatch.setattr(sku_rerun_service, "resolve_inherited_fill_config", lambda *_args: {
        "tables": [{"table_id": "tbl", "view_id": "vew"}], "sku_field": "SKU", "path_field": "路径",
    })
    task = SimpleNamespace(status="completed", lark_url="https://example/base")
    snapshot = SimpleNamespace(task_type="fill_parameters")
    client = FakeLarkClient(tmp_path)

    preview = sku_rerun_service.preflight_fill_manual_sku_rerun(
        task, snapshot, "A", db=None, client=client,
    )

    assert [image.filename for image in preview.images] == [
        "详情4.jpg",
        "详情4-1.jpg",
        "详情5.jpg",
        "详情5-1.jpg",
    ]
    with pytest.raises(ValueError, match="至少选择"):
        sku_rerun_service.resolve_manual_sku_rerun_images(
            task, snapshot, "A", [], db=None, client=client,
        )
    with pytest.raises(ValueError, match="不属于"):
        sku_rerun_service.resolve_manual_sku_rerun_images(
            task, snapshot, "A", ["not-a-candidate"], db=None, client=client,
        )
    _, selected = sku_rerun_service.resolve_manual_sku_rerun_images(
        task,
        snapshot,
        "A",
        [image.id for image in reversed(preview.images)],
        db=None,
        client=client,
    )
    assert selected == [image_04, image_04_1, image_05, image_05_1]


def test_batch_manual_selection_keeps_duplicate_skus_separate_and_validates_every_image(tmp_path, monkeypatch):
    from models.task import ManualSkuRerunRequest
    paths = []
    for name in ('one', 'two'):
        folder = tmp_path / name / '详情'
        folder.mkdir(parents=True)
        _write_image(folder / '详情4.jpg')
        paths.append(folder.parent)
    class Client(FakeLarkClient):
        def list_records(self, *_args, **_kwargs):
            return [{'record_id':f'r{i}', 'fields':{'SKU':'A','路径':str(path)}} for i,path in enumerate(paths,1)]
    client = Client(tmp_path)
    monkeypatch.setattr(sku_rerun_service, 'resolve_inherited_fill_config', lambda *_: {
        'tables':[{'table_id':'tbl','view_id':'vew'}], 'sku_field':'SKU', 'path_field':'路径'})
    task, snapshot = SimpleNamespace(status='completed',lark_url='url'), SimpleNamespace(task_type='fill_parameters')
    choices=[]
    for rid in ('r1','r2'):
        preview=sku_rerun_service.preflight_fill_manual_sku_rerun(task,snapshot,'A',db=None,client=client,record_id=rid)
        choices.append(ManualSkuRerunRequest(sku='A',record_id=rid,image_ids=[preview.images[0].id]))
    preview, resolved=sku_rerun_service.resolve_manual_batch_images(task,snapshot,choices,db=None,client=client)
    assert preview.normalized_skus==['A'] and set(resolved)=={'r1','r2'}
    assert resolved['r1']['image_paths']!=resolved['r2']['image_paths']
    choices[1].image_ids=choices[0].image_ids
    with pytest.raises(ValueError,match='不属于'):
        sku_rerun_service.resolve_manual_batch_images(task,snapshot,choices,db=None,client=client)
    with pytest.raises(ValueError,match='记录不能重复'):
        sku_rerun_service.resolve_manual_batch_images(task,snapshot,[choices[0],choices[0]],db=None,client=client)
