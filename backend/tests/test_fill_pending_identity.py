from models.task import Parameter
from features.value_fill.fill_pending_service import save_pending_fill, load_pending_fill
from config import settings


def test_pending_fill_keeps_record_identity_and_category_after_sku_refresh(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, 'TASKS_DIR', tmp_path)
    contexts = [{'record_id':record, 'sku':'100005001583', 'value_override_key':'record:'+record,
                 'major_category':'综合光端机', 'minor_category':'电话光端机',
                 'parameters':[Parameter(一级='技术参数',二级='基本信息',参数名称='型号',参数值=model)]}
                for record, model in [('one','BY-A'),('two','BY-B')]]
    save_pending_fill('test', contexts=contexts, audit_rows=[], summary={}, markdown_artifact_available=True)
    restored=load_pending_fill('test')['contexts']
    assert [row['value_override_key'] for row in restored] == ['record:one','record:two']
    assert all(row['minor_category']=='电话光端机' for row in restored)
    assert [row['parameters'][0].参数值 for row in restored] == ['BY-A','BY-B']
