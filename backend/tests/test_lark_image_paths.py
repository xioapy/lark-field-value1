from pathlib import Path
from types import SimpleNamespace

from components.lark_client import LarkClient
from components.pipeline_models import OcrDocument, PaddleOcrEngine, PaddleOcrEnginePool
from features.parameter_extraction.image_processor import ImageProcessor
from features.workflow.task_executor import TaskExecutor


def test_read_image_path_field_cleans_markdown_and_separators(monkeypatch):
    client = LarkClient(binary=Path("lark-cli"))
    monkeypatch.setattr(
        client,
        "search_records",
        lambda *_args: [{
            "record_id": "rec1",
            "fields": {
                "商品编号": "1001",
                "主图详情图片路径": "[\\\\server\\sku-a](http://example);\\\\server\\sku-b",
            },
        }],
    )

    assert client.read_image_path_field("base", "table", "1001") == [
        "\\\\server\\sku-a",
        "\\\\server\\sku-b",
    ]


def test_resolve_lark_image_paths_only_fills_missing_rows(monkeypatch):
    executor = TaskExecutor.__new__(TaskExecutor)
    executor.task = SimpleNamespace(lark_url="https://example/base", lark_image_mode="sku")
    executor._emit = lambda *_args: None

    class FakeLarkClient:
        def resolve_url(self, _url):
            return {"base_token": "base", "table_id": "tbl1", "block_name": "E1倒换设备"}

        def list_tables(self, _base_token):
            return [{"name": "E1倒换设备", "table_id": "tbl1"}]

        def read_image_path_field(self, _base_token, _table_id, sku):
            return [f"\\\\server\\{sku}\\a", f"\\\\server\\{sku}\\b"]

    monkeypatch.setattr("features.workflow.task_executor.LarkClient", FakeLarkClient)
    rows = executor._resolve_lark_image_paths([
        {"分类": "E1倒换设备", "sku": "1001", "详情图路径": None},
        {"分类": "E1倒换设备", "sku": "1002", "详情图路径": "C:/ready.jpg"},
    ])

    assert rows[0]["详情图路径"] == "\\\\server\\1001\\a"
    assert rows[0]["_image_source"] == "lark"
    assert rows[1]["详情图路径"] == "\\\\server\\1001\\b"
    assert rows[1]["_image_source"] == "lark"
    assert rows[2]["详情图路径"] == "C:/ready.jpg"
    assert rows[2]["_image_source"] == "excel"


def test_lark_sku_mode_uses_path_as_parent(monkeypatch, tmp_path):
    processor = ImageProcessor(ocr_engine=SimpleNamespace())
    captured = {}

    def locate(parent, **kwargs):
        captured["parent"] = parent
        captured["ocr_concurrency"] = kwargs["ocr_concurrency"]
        return None, []

    monkeypatch.setattr(processor.locator, "locate_from_parent_path", locate)
    processor.process_sku_list([{
        "分类": "E1倒换设备",
        "sku": "1001",
        "详情图路径": str(tmp_path),
        "_image_source": "lark",
    }])

    assert captured["parent"] == tmp_path
    assert captured["ocr_concurrency"] == 3


def test_lark_long_image_mode_reads_path_without_locator(monkeypatch, tmp_path):
    image_path = tmp_path / "parameter-long.jpg"
    image_path.write_bytes(b"image")
    processor = ImageProcessor(lark_mode="long-image", ocr_engine=SimpleNamespace())

    def unexpected_locator(*_args, **_kwargs):
        raise AssertionError("参数图路径模式不应定位详情图目录")

    monkeypatch.setattr(processor.locator, "locate_from_parent_path", unexpected_locator)
    result = processor.process_sku_list([{
        "分类": "E1倒换设备",
        "sku": "1001",
        "详情图路径": str(image_path),
        "_image_source": "lark",
    }])

    assert result[0]["processing_mode"] == "long-image"
    assert result[0]["long_image_path"] == str(image_path)


def test_paddle_v3_result_payload_unwraps_res():
    result = SimpleNamespace(json={"res": {"rec_texts": ["技术参数"]}})

    assert PaddleOcrEngine._result_payload(result) == {"rec_texts": ["技术参数"]}


def test_paddle_ocr_analyze_many_uses_list_input_and_preserves_order():
    class FakePipeline:
        def predict(self, inputs):
            assert inputs == ["01.jpg", "02.jpg", "03.jpg"]
            for index in range(1, 4):
                yield {
                    "rec_texts": [f"参数{index}"],
                    "rec_scores": [0.9],
                    "rec_polys": [[[0, 0], [10, 0], [10, 10], [0, 10]]],
                }

    engine = PaddleOcrEngine.__new__(PaddleOcrEngine)
    engine._engine = FakePipeline()

    documents = engine.analyze_many(["01.jpg", "02.jpg", "03.jpg"])

    assert [document.full_text for document in documents] == ["参数1", "参数2", "参数3"]


def test_paddle_ocr_pool_preserves_input_order():
    class FakeEngine:
        def __init__(self, index: int) -> None:
            self.index = index

        def analyze(self, image_path: str) -> OcrDocument:
            return OcrDocument.from_text(f"{self.index}:{Path(image_path).name}")

    pool = PaddleOcrEnginePool.__new__(PaddleOcrEnginePool)
    pool.size = 3
    pool._engines = [FakeEngine(index) for index in range(3)]

    documents = pool.analyze_many(["01.jpg", "02.jpg", "03.jpg"])

    assert [document.full_text for document in documents] == [
        "0:01.jpg",
        "1:02.jpg",
        "2:03.jpg",
    ]
