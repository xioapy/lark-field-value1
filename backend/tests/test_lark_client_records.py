from pathlib import Path

import pytest

from components.lark_client import LarkApiError, LarkClient


@pytest.mark.parametrize(
    "status, expected",
    [
        (
            {
                "identity": "user",
                "identities": {
                    "user": {
                        "status": "ready",
                        "available": True,
                        "verified": True,
                        "tokenStatus": "valid",
                    }
                },
            },
            True,
        ),
        (
            {
                "identity": "bot",
                "identities": {
                    "bot": {"status": "ready"},
                    "user": {"status": "missing", "available": False},
                },
            },
            False,
        ),
        (
            {
                "identity": "user",
                "identities": {
                    "user": {
                        "status": "ready",
                        "available": True,
                        "verified": True,
                        "tokenStatus": "expired",
                    }
                },
            },
            False,
        ),
    ],
)
def test_user_auth_ready_only_accepts_valid_user_identity(status, expected):
    assert LarkClient.user_auth_ready(status) is expected


def test_list_fields_paginates_all_fields(monkeypatch):
    client = LarkClient(binary=Path("lark-cli"))
    calls = []

    def fake_run(args, **_kwargs):
        calls.append(args)
        import json
        params = json.loads(args[args.index("--params") + 1])
        offset = int(params.get("page_token", "0"))
        page = [
            {"field_id": f"fld-{index}", "field_name": f"字段{index}", "type": 1}
            for index in range(offset, min(offset + 100, 251))
        ]
        end = offset + len(page)
        return {"data": {"items": page, "total": 251, "has_more": end < 251, "page_token": str(end)}}

    monkeypatch.setattr(client, "_run", fake_run)

    fields = client.list_fields("app-token", "tbl-test")

    assert len(fields) == 251
    assert len(calls) == 3
    assert all(args[:2] == ["api", "GET"] for args in calls)
    assert fields[0]["name"] == "字段0"
    assert fields[0]["id"] == "fld-0"
    assert fields[0]["type"] == "text"


@pytest.mark.parametrize(("response", "expected"), [
    ({"created": True}, []),
    ({"fields": True, "items": [{"name": "参数图"}]}, [{"name": "参数图"}]),
    ({"created": [{"name": "参数图"}]}, [{"name": "参数图"}]),
])
def test_create_fields_accepts_boolean_acknowledgement(monkeypatch, response, expected):
    client = LarkClient(binary=Path("lark-cli"))
    monkeypatch.setattr(client, "_run", lambda *_: {"data": response})

    assert client.create_fields("app", "tbl", [{"name": "参数图", "type": "attachment"}]) == expected


def test_attachment_commands_preserve_file_order(monkeypatch, tmp_path):
    client = LarkClient(binary=Path("lark-cli"))
    files = [tmp_path / "first.png", tmp_path / "second.png"]
    for file in files:
        file.write_bytes(b"image")
    calls = []
    def run(args, *, cwd):
        relative = [args[i + 1] for i, value in enumerate(args) if value == "--file"]
        assert all(not Path(name).is_absolute() for name in relative)
        assert [(Path(cwd) / name).read_bytes() for name in relative] == [b"image", b"image"]
        calls.append((relative, cwd))
        return {"data": {}}
    monkeypatch.setattr(client, "_run", run)

    client.upload_record_attachments("app", "tbl", "rec", "fld", files)

    assert [Path(name).name for name in calls[0][0]] == [file.name for file in files]
    assert not Path(calls[0][1]).exists()


def test_attachment_staging_keeps_same_named_files_distinct(monkeypatch, tmp_path):
    files = [tmp_path / name / "参数图.jpg" for name in ("a", "b")]
    for index, path in enumerate(files):
        path.parent.mkdir()
        path.write_bytes(bytes([index]))
    client = LarkClient(binary=Path("lark-cli"))
    def run(args, *, cwd):
        relative = [args[i + 1] for i, value in enumerate(args) if value == "--file"]
        assert len(set(relative)) == 2
        assert [(Path(cwd) / name).read_bytes() for name in relative] == [b"\x00", b"\x01"]
        return {"data": {}}
    monkeypatch.setattr(client, "_run", run)
    client.upload_record_attachments("app", "tbl", "rec", "fld", files)


def test_list_fields_rejects_incomplete_schema(monkeypatch):
    client = LarkClient(binary=Path("lark-cli"))
    monkeypatch.setattr(client, "_run", lambda *_a, **_k: {"data": {"items": [{"field_id": "1"}], "total": 2, "has_more": False}})
    with pytest.raises(LarkApiError, match="分页不完整"):
        client.list_fields("app", "tbl")


def test_list_fields_rejects_overlapping_cursor_pages(monkeypatch):
    client = LarkClient(binary=Path("lark-cli"))
    monkeypatch.setattr(client, "_run", lambda *_a, **_k: {"data": {"items": [{"field_id": "1"}], "total": 2, "has_more": True, "page_token": "next"}})
    with pytest.raises(LarkApiError, match="重复字段"):
        client.list_fields("app", "tbl")


@pytest.mark.parametrize("response", [
    {"items": [{"field_id": "1"}], "total": 2, "has_more": True},
    {"items": [{}], "total": 1, "has_more": False},
    {"items": [], "total": 1, "has_more": True, "page_token": "next"},
    {"items": [], "has_more": False},
])
def test_list_fields_rejects_invalid_cursor_response(monkeypatch, response):
    client = LarkClient(binary=Path("lark-cli"))
    monkeypatch.setattr(client, "_run", lambda *_a, **_k: {"data": response})
    with pytest.raises(LarkApiError):
        client.list_fields("app", "tbl")


def test_list_records_paginates_and_projects_fields(monkeypatch):
    client = LarkClient(binary=Path("lark-cli"))
    calls = []

    def fake_run(args, **_kwargs):
        calls.append(args)
        offset = int(args[args.index("--offset") + 1])
        records = [{"record_id": f"rec-{offset + index}", "fields": {}} for index in range(200 if offset == 0 else 3)]
        return {"data": {"records": records, "total": 203, "has_more": offset == 0}}

    monkeypatch.setattr(client, "_run", fake_run)
    records = client.list_records(
        "app-token", "tbl-test", view_id="vew-test", field_names=["商品编号", "路径"]
    )
    assert len(records) == 203
    assert len(calls) == 2
    assert calls[0].count("--field-id") == 2
    assert "vew-test" in calls[0]


def test_list_records_normalizes_cli_matrix_response(monkeypatch):
    client = LarkClient(binary=Path("lark-cli"))

    def fake_run(_args, **_kwargs):
        return {
            "data": {
                "fields": ["商品编号", "主图详情图片路径", "参数.功耗"],
                "record_id_list": ["rec-1", "rec-2"],
                "data": [
                    ["SKU-1", r"D:\images\SKU-1", None],
                    ["SKU-2", r"D:\images\SKU-2", "5W"],
                ],
                "has_more": False,
            }
        }

    monkeypatch.setattr(client, "_run", fake_run)

    records = client.list_records(
        "app-token",
        "tbl-test",
        view_id="vew-test",
        field_names=["商品编号", "主图详情图片路径", "参数.功耗"],
    )

    assert records == [
        {
            "record_id": "rec-1",
            "fields": {
                "商品编号": "SKU-1",
                "主图详情图片路径": r"D:\images\SKU-1",
                "参数.功耗": None,
            },
        },
        {
            "record_id": "rec-2",
            "fields": {
                "商品编号": "SKU-2",
                "主图详情图片路径": r"D:\images\SKU-2",
                "参数.功耗": "5W",
            },
        },
    ]


@pytest.mark.parametrize(
    "response, message",
    [
        ({"data": {"has_more": False}}, "无法识别"),
        (
            {
                "data": {
                    "fields": ["商品编号"],
                    "record_id_list": ["rec-1"],
                    "data": [],
                }
            },
            "行数不一致",
        ),
    ],
)
def test_list_records_rejects_unknown_or_malformed_response(
    monkeypatch, response, message
):
    client = LarkClient(binary=Path("lark-cli"))
    monkeypatch.setattr(client, "_run", lambda *_args, **_kwargs: response)

    with pytest.raises(LarkApiError, match=message):
        client.list_records("app-token", "tbl-test")


def test_batch_update_rejects_more_than_200_records():
    client = LarkClient(binary=Path("lark-cli"))
    payload = {f"rec-{index}": {"字段": "值"} for index in range(201)}
    with pytest.raises(ValueError, match="200"):
        client.batch_update_records("app-token", "tbl-test", payload)


def test_attachment_download_uses_relative_output_in_target_directory(tmp_path, monkeypatch):
    client = LarkClient(binary=Path('lark-cli'))
    def run(args, **kwargs):
        assert args[args.index('--output') + 1] == './'
        target = Path(kwargs['cwd'])
        assert target.is_absolute()
        (target / '图片.png').write_bytes(b'image')
        return {'data': {'paths': ['./图片.png']}}
    monkeypatch.setattr(client, '_run', run)
    target = tmp_path / 'download'
    assert client.download_record_attachments('app', 'tbl', 'rec', ['token'], target) == [str(target / '图片.png')]


def test_attachment_download_rejects_paths_outside_target(tmp_path, monkeypatch):
    client = LarkClient(binary=Path('lark-cli'))
    monkeypatch.setattr(client, '_run', lambda *_a, **_k: {'data': {'paths': ['../private.png']}})
    with pytest.raises(LarkApiError, match='超出目标目录'):
        client.download_record_attachments('app', 'tbl', 'rec', ['token'], tmp_path / 'download')


def test_upload_image_returns_token_without_binding_record(tmp_path, monkeypatch):
    client = LarkClient(binary=Path('lark-cli'))
    source = tmp_path / '参数图.png'
    source.write_bytes(b'image')
    def run(args, stdin=None, cwd=None):
        assert args[:3] == ['api', 'POST', '/open-apis/drive/v1/medias/upload_all']
        assert args[args.index('--file') + 1] == 'file=./参数图.png'
        assert (Path(cwd) / source.name).read_bytes() == b'image'
        assert stdin == {'file_name': source.name, 'parent_type': 'bitable_image', 'parent_node': 'base', 'size': 5}
        return {'ok': True, 'data': {'code': 0, 'data': {'file_token': 'token'}}}
    monkeypatch.setattr(client, '_run', run)
    assert client.upload_attachment_image('base', source) == 'token'


def test_attachment_fields_update_uses_single_native_request(monkeypatch):
    client = LarkClient(binary=Path('lark-cli'))
    fields = {'参数图': [{'file_token': 'new'}], '参数图_第2页': []}
    def run(args, stdin=None):
        assert args[:3] == ['api', 'PUT', '/open-apis/bitable/v1/apps/base/tables/table/records/r1']
        assert stdin == {'fields': fields}
        return {'data': {'record': {'record_id': 'r1', 'fields': fields}}}
    monkeypatch.setattr(client, '_run', run)
    assert client.update_attachment_fields('base', 'table', 'r1', fields)['fields'] == fields


def test_attachment_batch_read_chunks_at_100(monkeypatch):
    client = LarkClient(binary=Path('lark-cli'))
    batches = []
    def run(args, stdin=None):
        assert args[2].endswith('/records/batch_get')
        batches.append(stdin['record_ids'])
        return {'data': {'records': [{'record_id': rid, 'fields': {}} for rid in stdin['record_ids']]}}
    monkeypatch.setattr(client, '_run', run)
    assert len(client.get_attachment_records('base', 'table', [f'r{i}' for i in range(205)])) == 205
    assert list(map(len, batches)) == [100, 100, 5]
