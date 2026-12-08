import hashlib

import pytest
from PIL import Image

from components.pipeline_models import OcrLine, OcrDocument
from features.product_detail import image_note_service as fields
from features.product_detail.product_detail_service import preview_html, _preview_render_input
from features.product_detail.renderer import HtmlTemplateRenderer

VALUE = "松套管和填充绳的数量根据实际芯数变化,图片仅供结构参考,以实物为准!"


def lines_for(name="备注", value=VALUE, confidence=.99):
    return (OcrLine(name + "：" + value, (20, 20, 500, 40), confidence),)


def test_blocks_require_whole_confident_value():
    lines = [OcrLine("备注：松套管和填充绳的数量根据实际芯数变化", (20, 20, 400, 40), .99),
             OcrLine("图片仅供结构参考，以实物为准！", (40, 50, 360, 70), .99),
             OcrLine("光纤数量：6芯", (20, 100, 200, 120), .99)]
    blocks = fields.field_blocks(lines, {"备注", "光纤数量"})
    assert len(blocks) == 2
    assert blocks[0]["text"] == "松套管和填充绳的数量根据实际芯数变化\n图片仅供结构参考，以实物为准！"
    lines[1] = OcrLine(lines[1].text, lines[1].bbox, .7)
    assert len(fields.field_blocks(lines, {"备注", "光纤数量"})) == 1


def test_label_on_its_own_line():
    lines = [OcrLine("注：", (20, 20, 80, 40), .99), OcrLine("尺寸1.5mm仅供参考", (20, 50, 300, 70), .99)]
    assert fields.field_blocks(lines, {"注"})[0]["text"].strip() == "尺寸1.5mm仅供参考"


@pytest.mark.parametrize("name", ["备注", "注", "型号", "尺寸"])
def test_mapped_field_is_displayed_by_image_without_changing_value(tmp_path, monkeypatch, name):
    image = tmp_path / "field.png"
    Image.new("RGB", (600, 80), "white").save(image)
    monkeypatch.setattr(fields, "_image_lines", lambda path, digest: lines_for("原字段"))
    key = "技术参数.基本信息." + name
    record = {"sku": "SKU", "values": {key: VALUE}, "attachments": {"技术参数": [str(image)]},
              "image_field_aliases": {key: ["原字段"]}}
    result = preview_html(record, {}, [key])
    assert f'data-image-covered-field="{key}"' in result
    assert 'data-layout-kind="field"' not in result
    assert result.count('class="field-image record-field-image"') == 1
    assert hashlib.sha256(image.read_bytes()).hexdigest() in result
    assert record["values"][key] == VALUE


@pytest.mark.parametrize("value,anchor,recognized,confidence", [
    (VALUE + "新版本", "技术参数", VALUE, .99),
    ("尺寸仅供参考：1.5mm", "技术参数", "尺寸仅供参考：15mm", .99),
    ("测试数值12,3", "技术参数", "测试数值1,23", .99),
    ("测试数值1 23", "技术参数", "测试数值12 3", .99),
    (VALUE.split(",")[0], "技术参数", VALUE, .99),
    (VALUE, "技术参数", VALUE, .7),
])
def test_different_partial_wrong_group_or_uncertain_field_keeps_text(tmp_path, monkeypatch, value, anchor, recognized, confidence):
    image = tmp_path / "field.png"
    Image.new("RGB", (600, 80), "white").save(image)
    monkeypatch.setattr(fields, "_image_lines", lambda path, digest: lines_for("备注", recognized, confidence))
    key = "技术参数.结构参数.备注"
    result = preview_html({"sku": "SKU", "values": {key: value}, "attachments": {anchor: [str(image)]}}, {}, [key])
    assert 'data-image-covered-field=' not in result
    assert f'data-layout-key="{key}"' in result


def test_ambiguous_target_or_only_value_match_keeps_text(tmp_path, monkeypatch):
    image = tmp_path / "field.png"
    Image.new("RGB", (600, 80), "white").save(image)
    monkeypatch.setattr(fields, "_image_lines", lambda path, digest: lines_for("备注"))
    values = {"技术参数.A.注": VALUE, "技术参数.B.注": VALUE}
    assert fields.match_image_fields(values, {"技术参数": [str(image)]}, {k: ["备注"] for k in values}) == {}
    assert fields.match_image_fields(values, {"技术参数": [str(image)]}, {}) == {}
    scoped = fields.match_image_fields(values, {"技术参数.A": [str(image)]}, {k: ["备注"] for k in values})
    assert set(scoped) == {"技术参数.A.注"}


def test_unique_mapped_field_can_cross_image_anchor(tmp_path, monkeypatch):
    image = tmp_path / "field.png"
    Image.new("RGB", (600, 80), "white").save(image)
    monkeypatch.setattr(fields, "_image_lines", lambda path, digest: lines_for("原字段"))
    key = "接口说明.其他参数.注"
    matches = fields.match_image_fields({key: VALUE}, {"技术参数.图片": [str(image)]}, {key: ["原字段"]})
    assert set(matches) == {key}


def test_short_complete_field_and_own_image_are_preserved(tmp_path, monkeypatch):
    image = tmp_path / "field.png"
    Image.new("RGB", (600, 80), "white").save(image)
    monkeypatch.setattr(fields, "_image_lines", lambda path, digest: lines_for("供电", "DC5V"))
    key = "接口说明.电源接口参数.供电"
    result = preview_html({"sku": "SKU", "values": {key: "DC5V"}, "attachments": {key: [str(image)]}}, {}, [key])
    assert f'data-image-covered-field="{key}"' in result
    assert result.count('class="field-image record-field-image"') == 1


def test_hidden_image_cannot_replace_visible_field(tmp_path, monkeypatch):
    image = tmp_path / "field.png"
    Image.new("RGB", (600, 80), "white").save(image)
    monkeypatch.setattr(fields, "_image_lines", lambda path, digest: lines_for())
    key = "技术参数.结构参数.备注"
    record = {"sku": "SKU", "values": {key: VALUE, "技术参数.图片区.名称": "设备"},
              "attachments": {"技术参数.图片区": [str(image)]}}
    product, template = _preview_render_input(record, {}, [key])
    next(section for section in template.sections if section.title == "图片区").visible = False
    result = HtmlTemplateRenderer().build(product, template).html
    assert 'data-image-covered-field=' not in result
    assert f'data-layout-key="{key}"' in result


def test_ocr_failure_keeps_field(tmp_path, monkeypatch):
    class BrokenOcr:
        def analyze(self, path):
            raise RuntimeError("OCR不可用")
    image = tmp_path / "field.png"
    Image.new("RGB", (600, 80), "white").save(image)
    monkeypatch.setattr(fields, "_ocr_engine", BrokenOcr())
    fields._image_lines.cache_clear()
    assert fields.match_image_fields({"技术参数.A.备注": VALUE}, {"技术参数": [str(image)]}, {}) == {}
    fields._image_lines.cache_clear()


@pytest.mark.parametrize("name,value", [
    ("备注", "单位为mm，手工测量尺寸仅供参考，请以实物参数为准"),
    ("含挂耳尺寸", "宽485×深235×高90(mm)"),
    ("接线方式", "螺纹紧固"), ("输出电平", "-3dBm"),
])
def test_historical_parameter_in_image_needs_no_text_mapping(tmp_path, monkeypatch, name, value):
    image = tmp_path / "image.png"
    Image.new("RGB", (600, 80), "white").save(image)
    monkeypatch.setattr(fields, "_image_lines", lambda *_: lines_for(name, value))
    source = "技术参数.技术参数." + name
    difference = {"kind": "field", "source_path": source, "previous_target": "", "status": "pending",
                  "target_path": None, "samples": [{"sku": "SKU", "value": value}]}
    record = {"sku": "SKU", "values": {"技术参数.基本信息.品牌": "BOYANG"}, "field_differences": [difference]}
    fields.cover_historical_fields(record, {"技术参数": [str(image)]})
    assert difference["status"] == "image_covered" and difference["target_path"] is None
    assert difference["image_evidence"]["value"] == value
    assert difference["image_evidence"]["image_sha256"] == hashlib.sha256(image.read_bytes()).hexdigest()
    assert record["values"] == {"技术参数.基本信息.品牌": "BOYANG"}
    fields.cover_historical_fields(record, {})
    assert difference["status"] == "pending" and "image_evidence" not in difference


@pytest.mark.parametrize("variant", ["partial", "sign", "uncertain", "ambiguous", "current_ambiguous", "multiple_values", "other_sku", "table"])
def test_uncertain_historical_image_parameter_still_requires_mapping(tmp_path, monkeypatch, variant):
    image = tmp_path / "image.png"
    Image.new("RGB", (600, 80), "white").save(image)
    value, recognized = "-3dBm", "-3dBm"
    if variant == "partial":value = "-3dBm，支持调节"
    if variant == "sign":recognized = "3dBm"
    if variant == "table":value = '{"type":"table","rows":[["A"],["1"]]}'
    monkeypatch.setattr(fields, "_image_lines", lambda *_: lines_for("电平", recognized, .7 if variant == "uncertain" else .99))
    samples = [{"sku": "OTHER" if variant == "other_sku" else "SKU", "value": value}]
    if variant == "multiple_values":samples.append({"sku": "SKU", "value": "-5dBm"})
    diffs = [{"kind": "field", "source_path": "技术参数.A.电平", "previous_target": "", "status": "pending", "samples": samples}]
    if variant == "ambiguous":diffs.append({**diffs[0], "source_path": "技术参数.B.电平"})
    current = {"技术参数.B.电平": value} if variant == "current_ambiguous" else {}
    fields.cover_historical_fields({"sku": "SKU", "values": current, "field_differences": diffs}, {"技术参数": [str(image)]})
    assert all(item["status"] == "pending" for item in diffs)


def test_historical_parameter_can_use_its_mapping_alias(tmp_path, monkeypatch):
    image = tmp_path / "image.png"
    Image.new("RGB", (600, 80), "white").save(image)
    monkeypatch.setattr(fields, "_image_lines", lambda *_: lines_for("注", VALUE))
    difference = {"kind": "field", "source_path": "旧.基本信息.原备注", "previous_target": "技术参数.基本信息.注",
                  "status": "pending", "samples": [{"sku": "SKU", "value": VALUE}]}
    fields.cover_historical_fields({"sku": "SKU", "values": {}, "field_differences": [difference]}, {"技术参数": [str(image)]})
    assert difference["status"] == "image_covered"
    assert difference["image_evidence"]["recognized_name"] == "注"


def test_cache_invalidates_when_image_changes(tmp_path, monkeypatch):
    class Ocr:
        calls = 0
        def analyze(self, path):
            self.calls += 1
            return OcrDocument(list(lines_for()), VALUE)
    engine = Ocr()
    monkeypatch.setattr(fields, "_ocr_engine", engine)
    fields._image_lines.cache_clear()
    image = tmp_path / "field.png"
    Image.new("RGB", (600, 80), "white").save(image)
    key = "技术参数.结构参数.备注"
    args = ({key: VALUE}, {"技术参数": [str(image)]}, {})
    first = fields.match_image_fields(*args)
    assert fields.match_image_fields(*args) == first and engine.calls == 1
    Image.new("RGB", (601, 80), "white").save(image)
    second = fields.match_image_fields(*args)
    assert second[key]["image_sha256"] != first[key]["image_sha256"] and engine.calls == 2
    fields._image_lines.cache_clear()


def test_workbench_can_render_without_waiting_for_cold_image_ocr(tmp_path, monkeypatch):
    from threading import Event

    release = Event()
    image = tmp_path / "preview.png"
    Image.new("RGB", (260, 80), "white").save(image)
    key = "技术参数.结构参数.备注"
    values = {key: VALUE}
    images = {"技术参数": [str(image)]}

    def analyze(path):
        assert release.wait(5)
        return OcrDocument(list(lines_for()), VALUE)

    from types import SimpleNamespace
    monkeypatch.setattr(fields, "_ocr_engine", SimpleNamespace(analyze=analyze))
    jobs = fields.warm_preview_ocr(values, images)
    try:
        assert jobs and not jobs[0].done()
        assert fields.match_image_fields(values, images, {}, cached_only=True) == {}
    finally:
        release.set()
        jobs[0].result(timeout=5)
    assert key in fields.match_image_fields(values, images, {}, cached_only=True)
