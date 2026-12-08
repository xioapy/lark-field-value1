from copy import deepcopy

from components.lark_client import LarkApiError, LarkClient
from features.product_detail import lark_button_setup as setup


def test_cli_reads_all_tables_and_accepts_empty_workflow_directory(monkeypatch):
    def run(args, **kwargs):
        if args[1] == "+workflow-list":
            return {"data": {"items": None}}
        offset = int(args[args.index("--offset") + 1])
        return {"data": {"tables": [{"id": f"tbl{offset}"}], "total": 2}}

    client = LarkClient(binary="lark-cli")
    monkeypatch.setattr(client, "_run", run)
    assert client.list_tables("base") == [{"id": "tbl0"}, {"id": "tbl1"}]
    assert client.list_workflows("base") == []


def test_configure_entire_base_and_retries_partial_configuration(monkeypatch):
    sku = {"id": "fldSku", "name": setup.SKU_FIELD, "type": "text"}

    class Base:
        def __init__(self):
            self.fields = {"tblA": [sku], "tblB": [sku], "tblNotes": [],
                           "tblConflict": [sku, {"name": setup.REQUEST_STATUS_FIELD, "type": "select"}]}
            self.workflows = {}
            self.bindings = {}
            self.fail_bind = True
            self.views = {table: ["商品编号", "测试文本参数", "测试图片参数"] for table in self.fields}

        def get_table(self, base, table):
            assert (base, table) == ("queue", "tblQueue")
            return {"table": {"name": "中转队列"}}

        def resolve_url(self, _url):
            return {"base_token": "test", "table_id": "tblA"}

        def list_tables(self, _base):
            return [{"id": table, "name": table} for table in self.fields]

        def list_fields(self, _base, table):
            return self.fields[table]

        def create_fields(self, _base, table, fields):
            self.fields[table].extend({**field, "id": f"fldCreated{i}"} for i, field in enumerate(fields))

        def list_workflows(self, base):
            if base == "queue":
                return [{"workflow_id": "wkfOther"}, {"workflow_id": "wkfQueue"}]
            return list(self.workflows.values())

        def get_workflow(self, base, workflow):
            if base == "queue":
                return {"status": "enabled", "steps": [
                    {"id": "webhook", "next": "insert", "type": "WebhookTrigger", "data": {
                        "webhook_url": "https://example.feishu.cn/relay", "bearer_token": "example",
                        "enable_bearer_check": True,
                    }},
                    {"id": "insert", "type": "AddRecordAction", "data": {
                        "table_name": "中转队列" if workflow == "wkfQueue" else "其他表",
                        "field_values": [{"field_name": name, "value": [
                            {"value_type": "ref", "value": f"$.webhook.body.{name}"},
                        ]} for name in ("task_type", "status", "source_app_token", "source_table_id",
                                        "source_record_id", "source_record_url", "sku")],
                    }},
                ]}
            return self.workflows[workflow]

        def create_workflow(self, _base, definition):
            workflow = f"wkf{len(self.workflows)}"
            self.workflows[workflow] = {**deepcopy(definition), "workflow_id": workflow, "status": "disabled"}
            return workflow

        def get_button_binding(self, _base, table, _field):
            return {"target": self.bindings.get(table)}

        def bind_button(self, _base, table, _field, workflow):
            if self.fail_bind and table == "tblA":
                self.fail_bind = False
                raise LarkApiError("internal request header must never be returned")
            self.bindings[table] = {"type": "workflow", "id": workflow}

        def enable_workflow(self, _base, workflow):
            self.workflows[workflow]["status"] = "enabled"

        def list_views(self, _base, table):
            return [{"id": "grid", "type": "grid"}]

        def view_visible_fields(self, _base, table, _view):
            return self.views[table]

        def set_view_visible_fields(self, _base, table, _view, names):
            self.views[table] = names

    client = Base()
    monkeypatch.setattr(setup, "LarkClient", lambda: client)
    monkeypatch.setattr(setup.settings, "LARK_IMAGE_QUEUE_BASE", "queue")
    monkeypatch.setattr(setup.settings, "LARK_IMAGE_QUEUE_TABLE", "tblQueue")
    monkeypatch.setattr(setup.settings, "LARK_IMAGE_QUEUE_REPORT_SOURCE_STATUS", True)
    monkeypatch.setattr(setup.settings, "LARK_IMAGE_QUEUE_SOURCE_TASK", "")
    url = "https://example.feishu.cn/base/test?table=tblA"
    first = setup.configure_base(url)["tables"]
    assert [row["status"] for row in first] == ["failed", "configured", "skipped", "failed"]
    assert "internal request" not in first[0]["message"]
    assert client.workflows["wkf0"]["status"] == "disabled"

    second = setup.configure_base(url)["tables"]
    assert [row["status"] for row in second] == ["configured", "existing", "skipped", "failed"]
    assert [row["workflow_id"] for row in second[:2]] == ["wkf0", "wkf1"]
    assert len(client.workflows) == 2
    assert {workflow["status"] for workflow in client.workflows.values()} == {"enabled"}
    assert [len(fields) for fields in client.fields.values()] == [4, 4, 0, 2]
    assert client.views["tblA"] == ["商品编号", "重新生成参数图", "请求状态", "最新生成时间", "测试文本参数", "测试图片参数"]
    _, relay = setup._matching_steps(client.workflows["wkf0"])
    assert setup._endpoint(relay["data"]) == (
        "https://example.feishu.cn/relay", {"authorization": "Bearer example", "content-type": "application/json"},
    )

    old_token = client.workflows.pop("wkf1")["client_token"]
    del client.bindings["tblB"]
    third = setup.configure_base(url)["tables"]
    assert third[1]["status"] == "configured"
    assert client.workflows[third[1]["workflow_id"]]["client_token"] != old_token
    assert len(client.fields["tblB"]) == 4


def test_existing_workflow_upgrade_keeps_trigger_and_only_stamps_on_success():
    def endpoint():
        return ("https://example.feishu.cn/relay", {"authorization": "example", "content-type": "application/json"})

    args = ("https://example.feishu.cn", "test", "tblA", "商品表", "fldSku", "生成", endpoint())
    original = setup._workflow_body(*args)
    trigger, relay = setup._matching_steps(original)
    old_workflow = {"title": "生成", "steps": [{**trigger, "next": relay["id"]}, {**relay, "next": None}]}
    upgraded = setup._workflow_body(*args, workflow=old_workflow)
    assert "client_token" not in upgraded
    assert setup._workflow_matches(upgraded, *args[:5], args[-1])
    step = {item["id"]: item for item in upgraded["steps"]}
    assert step[trigger["id"]]["next"] == "image_sending"
    assert step["image_sending"]["next"] == relay["id"]
    assert step["image_sending"]["data"]["field_values"][0]["value"] == [{"value_type": "text", "value": "发送请求中"}]
    links = step["image_response"]["children"]["links"]
    assert links == [{"kind": "if_true", "to": "image_timestamp"}, {"kind": "if_false", "to": "image_failed"}]
    assert step["image_timestamp"]["data"]["field_values"] == [
        {"field_name": setup.LATEST_GENERATION_TIME_FIELD, "value": [{"value_type": "date", "value": "now"}]},
    ]
