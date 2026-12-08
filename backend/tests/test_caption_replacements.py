import copy

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from database import Base
from features.product_detail import caption_replacements as rules
from features.product_detail import renderer
from features.product_detail.batch_service import _asset_captions, _batch_render_input
from features.product_detail.product_detail_service import default_template
from schemas.task import ProductDetailCaptionReplacements


def test_persistent_rules_defaults_conflicts_and_explicit_disable(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'rules.db'}")
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        assert rules.load(db) == {"version": 0, "rules": rules.DEFAULT_RULES}
        saved = rules.save(db, 0, rules.DEFAULT_RULES)
        with pytest.raises(ValueError, match="已更新"):
            rules.save(db, 0, [])
    with Session(engine) as db:
        assert rules.load(db) == saved
        rules.save(db, saved["version"], [])
    with Session(engine) as db:
        assert rules.load(db) == {"version": 2, "rules": []}
    engine.dispose()


@pytest.mark.parametrize("invalid", [
    [{"source": " ", "target": "商品"}],
    [{"source": "产品", "target": None}],
    [{"source": "产品", "target": "字" * 201}],
    [{"source": "产品", "target": "商品"}, {"source": " 产品 ", "target": "物品"}],
    [{"source": "产品", "target": "商品", "applies_to": []}],
    [{"source": "产品", "target": "商品", "applies_to": ["primary"]}],
])
def test_invalid_rules_do_not_write(invalid):
    with pytest.raises(ValueError):
        rules.save(None, 0, invalid)


def test_literal_longest_match_no_cascade_and_original_evidence_preserved():
    lines = [{"text": "备注：产品图 产品 商品 A+B", "bbox": [1, 2, 3, 4]}]
    original = copy.deepcopy(lines)
    replacements = [{"source": "产品", "target": "商品"}, {"source": "商品", "target": "物品"},
                    {"source": "产品图", "target": "示意图"}, {"source": "A+B", "target": "A.B"}]
    assert rules.apply(lines, replacements) == [{**lines[0], "text": "备注：示意图 商品 物品 A.B"}]
    assert lines == original
    record = {"caption_replacements": {"rules": rules.DEFAULT_RULES},
              "source_exclusions": [{"box": [10, 10, 20, 20]}]}
    asset = {"captions": [*lines, {"text": "产品", "bbox": [11, 11, 15, 15]}]}
    assert _asset_captions(record, asset) == [{**lines[0], "text": "备注：商品图 商品 商品 A+B"}]
    asset["caption_override"] = [{"text": "备注：产品手动图注"}]
    assert _asset_captions(record, asset) == [{"text": "备注：商品手动图注"}]
    assert asset["caption_override"][0]["text"] == "备注：产品手动图注"


def test_old_rules_keep_caption_scope_until_updated(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'rules.db'}")
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        db.add(ProductDetailCaptionReplacements(scope="global", version=5, rules_json='[{"source":"产品","target":"商品"}]'))
        db.commit()
        saved = rules.load(db)
        assert saved == {"version": 5, "rules": [{"source": "产品", "target": "商品", "applies_to": ["caption"]}]}
        assert rules.replacer(saved["rules"], "secondary")("关联产品") == "关联产品"
        assert rules.save(db, 5, rules.DEFAULT_RULES) == {"version": 6, "rules": rules.DEFAULT_RULES}
    engine.dispose()


def test_empty_replacement_persists_and_removes_matching_text(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'rules.db'}")
    Base.metadata.create_all(engine)
    remove = {"source": "产品图", "target": "", "applies_to": ["caption", "secondary"]}
    with Session(engine) as db:
        saved = rules.save(db, 0, [*rules.DEFAULT_RULES, remove])
        assert rules.load(db) == saved
    lines = [{"text": "产品图", "bbox": [1, 2, 3, 4]}, {"text": "产品图备注与产品", "bbox": [5, 6, 7, 8]}]
    assert rules.apply(lines, saved["rules"]) == [{**lines[1], "text": "备注与商品"}]
    assert rules.replacer(saved["rules"], "secondary")("产品图") == ""
    assert lines[0]["text"] == "产品图"
    engine.dispose()


def test_same_source_accepts_separate_scopes_and_rejects_overlap(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'rules.db'}")
    Base.metadata.create_all(engine)
    heading = {"source": "产品", "target": "商品", "applies_to": ["secondary"]}
    caption = {"source": "产品", "target": "", "applies_to": ["caption"]}
    with Session(engine) as db:
        saved = rules.save(db, 0, [heading, caption])
        assert saved["rules"] == [heading, caption]
        assert rules.load(db) == saved
        with pytest.raises(ValueError, match="原词「产品」在「二级标题」中重复"):
            rules.save(db, saved["version"], [heading, {**caption, "source": " 产品 ", "applies_to": ["caption", "secondary"]}])
        assert rules.load(db) == saved
    assert rules.apply([{"text": "请以产品实际尺寸为主"}], saved["rules"]) == [{"text": "请以实际尺寸为主"}]
    assert rules.replacer(saved["rules"], "secondary")("店铺关联产品") == "店铺关联商品"
    engine.dispose()


@pytest.mark.parametrize("remove_heading", [False, True])
def test_scoped_rules_change_generated_text_without_changing_layout_paths(tmp_path, monkeypatch, remove_heading):
    from PIL import Image

    monkeypatch.setattr(renderer, "match_image_fields", lambda *_: {})
    crop = tmp_path / "crop.png"
    Image.new("RGB", (8, 8), "white").save(crop)
    parameter = "产品参数.产品尺寸.产品宽度"
    picture = "产品参数.关联产品"
    record = {"sku": "SKU", "values": {parameter: "产品宽度 10mm"},
              "view_ordered": True, "view_fields": [parameter],
              "source_structure": {"产品参数.产品尺寸": True, picture: True},
              "assets": [{"id": "crop", "origin": "extracted", "path": str(crop), "anchor": picture, "decision": "keep",
                          "captions": [{"text": "备注：产品尺寸"}]}],
              "caption_replacements": {"rules": [*rules.DEFAULT_RULES,
                  {"source": "尺寸", "target": "规格", "applies_to": ["secondary"]},
                  {"source": "备注", "target": "说明", "applies_to": ["caption"]}]}}
    if remove_heading:
        record["caption_replacements"]["rules"].extend([
            {"source": "关联产品", "target": "", "applies_to": ["secondary"]},
            {"source": "备注：产品尺寸", "target": "", "applies_to": ["caption"]},
        ])
    product, template, _ = _batch_render_input(record, default_template().to_dict())
    html = renderer.PageRenderer().html(product, template).html
    assert '<span>商品规格</span></h2>' in html
    assert ('<span>关联商品</span></h2>' in html) is not remove_heading
    assert ('说明：商品尺寸' in html) is not remove_heading
    if remove_heading:
        assert f'data-layout-kind="section-title" data-layout-key="{picture}"' not in html
        assert not product.image_captions
    assert '<span>产品参数</span></h1>' in html
    assert '产品宽度 10mm' in html
    assert f'data-image-anchor="{picture}"' in html
    assert [(section.key, section.title) for section in template.sections] == [
        ("产品参数.产品尺寸", "产品尺寸"), (picture, "关联产品")]
