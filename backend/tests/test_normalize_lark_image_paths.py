from normalize_lark_image_paths import PATH_FIELD, normalize_base_paths


def test_normalizer_writes_only_changed_windows_paths(monkeypatch, tmp_path):
    class FakeClient:
        def __init__(self):
            self.updated = {}

        def resolve_url(self, _url):
            return {"base_token": "base"}

        def list_tables(self, _base_token):
            return [{"id": "tbl-1", "name": "参数表"}]

        def list_fields(self, _base_token, _table_id):
            return [{"name": PATH_FIELD}]

        def list_records(self, _base_token, _table_id, **_kwargs):
            return [
                {"record_id": "rec-1", "fields": {PATH_FIELD: self.updated.get("rec-1", {}).get(PATH_FIELD, r"\\[server](http://server)\share\SKU")}},
                {"record_id": "rec-2", "fields": {PATH_FIELD: r"\\server\share\SKU"}},
                {"record_id": "rec-3", "fields": {PATH_FIELD: r"[\\server\share\SKU](http://\\server\share\SKU)"}},
            ]

        def batch_update_records(self, _base_token, _table_id, updates):
            self.updated.update(updates)

    fake_client = FakeClient()
    monkeypatch.setattr("normalize_lark_image_paths.LarkClient", lambda: fake_client)
    monkeypatch.setattr("normalize_lark_image_paths.EXPORTS_DIR", tmp_path)

    report, _audit_path = normalize_base_paths("https://base.example", apply=True)

    assert fake_client.updated == {"rec-1": {PATH_FIELD: r"\\server\share\SKU"}}
    assert report["summary"]["updated"] == 1
    assert report["tables"][0]["updated"][0]["readback_verified"] is True
