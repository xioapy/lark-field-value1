"""参数图页面类型优先筛选测试。"""

from pathlib import Path

import pytest
from PIL import Image

from components.image_locator import DetailImageLocator, ScoreResult, TechSpecScorer
from components.parameter_image_rules import (
    ParameterImageRuleError,
    ParameterImageRuleLoader,
)
from components.pipeline_models import OcrDocument, OcrLine


class StubOcrEngine:
    def __init__(self, documents: dict[str, OcrDocument]) -> None:
        self.documents = documents

    def analyze(self, image_path: str) -> OcrDocument:
        return self.documents[Path(image_path).name]


class BatchStubOcrEngine(StubOcrEngine):
    def __init__(self, documents: dict[str, OcrDocument], *, fail_batch: bool = False) -> None:
        super().__init__(documents)
        self.fail_batch = fail_batch
        self.batches: list[list[str]] = []
        self.individual_calls: list[str] = []

    def analyze(self, image_path: str) -> OcrDocument:
        self.individual_calls.append(Path(image_path).name)
        return super().analyze(image_path)

    def analyze_many(self, image_paths: list[str]) -> list[OcrDocument]:
        names = [Path(path).name for path in image_paths]
        self.batches.append(names)
        if self.fail_batch:
            raise RuntimeError("batch failed")
        return [self.documents[name] for name in names]


def _document(*texts: str) -> OcrDocument:
    return OcrDocument(
        lines=[OcrLine(text=text, bbox=(0, index * 20, 200, index * 20 + 18)) for index, text in enumerate(texts)],
        full_text=" ".join(texts),
    )


def _image(path: Path) -> None:
    Image.new("RGB", (40, 40), "white").save(path)


def _score(total: int) -> ScoreResult:
    return ScoreResult(
        total_score=total,
        param_score=0,
        keyword_score=0,
        color_score=total,
        matched_keywords=[],
        param_items=[],
        summary=f"总分{total}",
    )


def _write_rule_files(directory: Path) -> None:
    files = {
        "filename-exclude.yaml": "keywords:\n  - 主图\n",
        "filename-scoring-keyword.yaml": "keywords:\n  - 技术参数\n",
        "page-title-include.yaml": "titles:\n  - 技术参数\n  - 接口说明\n  - 接口参数\n",
        "page-title-exclude.yaml": "titles:\n  - 公司介绍\n",
        "page-title-exclude-continue.yaml": "titles:\n  - 安装说明\n",
        "page-evidence-exclude.yaml": "evidence:\n  - 证书编号\n  - 检验结论\n",
        "scoring-keyword.yaml": "keywords:\n  - 技术参数\n  - 接口\n",
    }
    for name, content in files.items():
        (directory / name).write_text(content, encoding="utf-8")


def test_find_detail_directory_accepts_detail_page_exact_name(tmp_path: Path) -> None:
    detail_page = tmp_path / "详情页"
    detail_page.mkdir()
    (tmp_path / "APP图片").mkdir()

    assert DetailImageLocator().find_detail_directory(tmp_path) == detail_page


@pytest.mark.parametrize("directory_name", ["APP图片", "app图片", "App图片", "PC图片", "pc图片", "Pc图片"])
def test_find_detail_directory_matches_app_and_pc_case_insensitively(
    tmp_path: Path, directory_name: str,
) -> None:
    detail_dir = tmp_path / directory_name
    detail_dir.mkdir()

    assert DetailImageLocator().find_detail_directory(tmp_path) == detail_dir


def test_find_tech_spec_images_in_paths_can_select_across_current_and_child_directory(tmp_path: Path) -> None:
    child = tmp_path / "主图"
    child.mkdir()
    first = tmp_path / "参数1.jpg"
    second = child / "参数2.jpg"
    unrelated = child / "封面.jpg"
    for path in (first, second, unrelated):
        path.write_bytes(b"image")

    selected = DetailImageLocator().find_tech_spec_images_in_paths([unrelated, second, first])

    assert [item.path for item in selected] == [first, second]


def test_parameter_title_with_two_parameters_outranks_report_title() -> None:
    result = DetailImageLocator.classify_page_type(
        _document("检测报告", "技术参数", "电压：220V", "阻抗：50Ω")
    )

    assert result.decision == "force_include"
    assert result.matched_titles == ("技术参数",)


def test_report_title_with_parameter_title_and_one_parameter_is_excluded() -> None:
    result = DetailImageLocator.classify_page_type(
        _document("检测报告", "技术参数", "电压：220V")
    )

    assert result.decision == "force_exclude"
    assert result.matched_titles[0] == "检测报告"


def test_iso_management_certification_title_is_force_excluded() -> None:
    result = DetailImageLocator.classify_page_type(
        _document("ISO管理体系认证", "技术参数", "电压：220V")
    )

    assert result.decision == "force_exclude"
    assert result.matched_titles == ("ISO管理体系认证",)


def test_iso_campaign_certification_title_is_force_excluded() -> None:
    result = DetailImageLocator.classify_page_type(
        _document("通过ISO管理体系认证", "全面推进品牌建设", "技术参数")
    )

    assert result.decision == "force_exclude"
    assert result.matched_titles == ("通过ISO管理体系认证",)


def test_weapon_equipment_management_certification_title_is_force_excluded() -> None:
    result = DetailImageLocator.classify_page_type(
        _document("武器装备质量管理体系认证", "接口说明", "功耗：15W")
    )

    assert result.decision == "force_exclude"
    assert result.matched_titles == ("武器装备质量管理体系认证",)


def test_quality_certification_title_is_force_excluded() -> None:
    result = DetailImageLocator.classify_page_type(
        _document("品质认证", "技术参数", "功耗：15W")
    )

    assert result.decision == "force_exclude"
    assert result.matched_titles == ("品质认证",)


@pytest.mark.parametrize(
    "title",
    ["公司介绍", "企业介绍", "双重防雷防浪涌", "产品防伪标识", "产品包装"],
)
def test_clear_marketing_or_packaging_title_is_force_excluded(title: str) -> None:
    result = DetailImageLocator.classify_page_type(_document(title))

    assert result.decision == "force_exclude"


def test_marketing_and_parameter_titles_with_one_parameter_are_excluded() -> None:
    result = DetailImageLocator.classify_page_type(
        _document("双重防雷防浪涌", "技术参数", "防雷等级：三级")
    )

    assert result.decision == "force_exclude"


def test_interface_description_title_is_force_included() -> None:
    result = DetailImageLocator.classify_page_type(_document("接口说明"))

    assert result.decision == "force_include"
    assert result.matched_titles == ("接口说明",)


@pytest.mark.parametrize(
    "title",
    [
        "产品规格信息",
        "产品概述",
        "E1(2M)接口参数",
        "电话口参数",
        "EM接口参数",
        "商品概述",
        "物理特性",
        "电源接口参数",
        "二线音频接口参数",
        "磁石电话口参数",
        "环境适应性",
        "尺寸说明",
        "以太网接口参数",
        "RS232接口参数",
        "安全与EMC标准",
    ],
)
def test_approved_parameter_page_titles_are_force_included(title: str) -> None:
    result = DetailImageLocator.classify_page_type(_document(title))

    assert result.decision == "force_include"
    assert result.matched_titles == (title,)


def test_packaging_spec_title_without_parameters_uses_score() -> None:
    result = DetailImageLocator.classify_page_type(_document("包装规格"))

    assert result.decision == "score"


def test_title_with_colon_and_short_detail_is_force_included() -> None:
    result = DetailImageLocator.classify_page_type(_document("技术参数：尺寸图"))

    assert result.decision == "force_include"
    assert result.matched_titles == ("技术参数",)


def test_interface_manual_sentence_does_not_match_title() -> None:
    result = DetailImageLocator.classify_page_type(_document("请查看接口说明书"))

    assert result.decision == "score"


def test_generic_certification_word_does_not_exclude_parameter_page() -> None:
    result = DetailImageLocator.classify_page_type(
        _document("产品说明", "符合 CE 认证", "工作电压 220V")
    )

    assert result.decision == "score"


def test_two_stable_negative_evidence_items_force_exclusion() -> None:
    result = DetailImageLocator.classify_page_type(
        _document("检验报告编号：A-01", "检验结论：合格")
    )

    assert result.decision == "force_exclude"
    assert result.matched_evidence == ("检验报告编号", "检验结论")


def test_installation_title_is_excluded_without_breaking_parameter_range() -> None:
    result = DetailImageLocator.classify_page_type(_document("安装说明"))

    assert result.decision == "exclude_continue"
    assert result.matched_titles == ("安装说明",)


def test_rule_loader_accepts_comments_and_reloads_after_file_change(tmp_path: Path) -> None:
    _write_rule_files(tmp_path)
    loader = ParameterImageRuleLoader(tmp_path)

    initial = loader.load()
    assert initial.page_title_exclude_continue == ("安装说明",)

    (tmp_path / "page-title-exclude-continue.yaml").write_text(
        "# 新增透明排除页\ntitles:\n  - 安装说明\n  - 安装尺寸图\n",
        encoding="utf-8",
    )
    reloaded = loader.load()

    assert reloaded.page_title_exclude_continue == ("安装说明", "安装尺寸图")


def test_rule_loader_rejects_invalid_file_with_filename(tmp_path: Path) -> None:
    _write_rule_files(tmp_path)
    invalid = tmp_path / "page-title-include.yaml"
    invalid.write_text("keywords:\n  - 技术参数\n", encoding="utf-8")

    with pytest.raises(ParameterImageRuleError, match="page-title-include.yaml"):
        ParameterImageRuleLoader(tmp_path).load()


def test_force_include_bypasses_threshold_and_outranks_score_candidate(
    monkeypatch, tmp_path
) -> None:
    forced = tmp_path / "详情5.jpg"
    scored = tmp_path / "详惇6.jpg"
    _image(forced)
    _image(scored)
    locator = DetailImageLocator(ocr_engine=StubOcrEngine({
        forced.name: _document("技术参数"),
        scored.name: _document("普通页面"),
    }))
    scores = {forced.name: _score(10), scored.name: _score(100)}
    monkeypatch.setattr(
        locator.scorer,
        "score_image",
        lambda path, _text: scores[Path(path).name],
    )

    candidates = locator.find_tech_spec_images(
        tmp_path,
        max_candidates=1,
        confidence_threshold=0.65,
    )

    assert [candidate.path.name for candidate in candidates] == [forced.name]
    assert candidates[0].confidence == 0.1
    assert candidates[0].decision == "force_include"


def test_ordinary_candidate_still_obeys_confidence_threshold(
    monkeypatch, tmp_path
) -> None:
    image = tmp_path / "详情1.jpg"
    _image(image)
    locator = DetailImageLocator(
        ocr_engine=StubOcrEngine({image.name: _document("普通页面")})
    )
    monkeypatch.setattr(locator.scorer, "score_image", lambda *_args: _score(60))

    candidates = locator.find_tech_spec_images(
        tmp_path,
        confidence_threshold=0.65,
    )

    assert candidates == []


def test_no_ocr_engine_keeps_filename_fallback(tmp_path) -> None:
    parameter_image = tmp_path / "技术参数.jpg"
    ordinary_image = tmp_path / "详情1.jpg"
    _image(parameter_image)
    _image(ordinary_image)

    candidates = DetailImageLocator().find_tech_spec_images(
        tmp_path,
        confidence_threshold=0.3,
    )

    assert [candidate.path.name for candidate in candidates] == [parameter_image.name]
    assert candidates[0].decision == "score"


def test_parameter_images_are_selected_as_one_continuous_range(
    monkeypatch, tmp_path
) -> None:
    names = ["02.jpg", "03.jpg", "04-1.jpg", "04-2.jpg", "05-1.jpg", "05-2.jpg", "06.jpg"]
    paths = {name: tmp_path / name for name in names}
    for path in paths.values():
        _image(path)
    documents = {
        "02.jpg": _document("ISO管理体系认证"),
        "03.jpg": _document("普通介绍"),
        "04-1.jpg": _document("产品规格信息"),
        "04-2.jpg": _document("技术参数"),
        "05-1.jpg": _document("接口说明"),
        "05-2.jpg": _document("光接口参数", "光口速率：155M"),
        "06.jpg": _document("应用展示"),
    }
    scores = {
        "03.jpg": _score(10),
        "04-1.jpg": _score(70),
        "04-2.jpg": _score(90),
        "05-1.jpg": _score(60),
        "05-2.jpg": _score(90),
        "06.jpg": _score(10),
    }
    locator = DetailImageLocator(ocr_engine=StubOcrEngine(documents))
    monkeypatch.setattr(
        locator.scorer,
        "score_image",
        lambda path, _text: scores[Path(path).name],
    )

    candidates = locator.find_tech_spec_images(
        tmp_path,
        max_candidates=6,
        confidence_threshold=0.65,
    )

    assert [candidate.path.name for candidate in candidates] == [
        "04-1.jpg",
        "04-2.jpg",
        "05-1.jpg",
    ]
    assert "02.jpg" not in [candidate.path.name for candidate in candidates]


def test_transparent_excluded_page_is_skipped_without_breaking_range(
    monkeypatch, tmp_path
) -> None:
    names = ["APP详情4.jpg", "APP详情5.jpg", "APP详情6.jpg", "APP详情7.jpg"]
    for name in names:
        _image(tmp_path / name)
    documents = {
        "APP详情4.jpg": _document("技术参数"),
        "APP详情5.jpg": _document("接口说明"),
        "APP详情6.jpg": _document("安装说明"),
        "APP详情7.jpg": _document("接口参数"),
    }
    locator = DetailImageLocator(ocr_engine=StubOcrEngine(documents))
    monkeypatch.setattr(locator.scorer, "score_image", lambda *_args: _score(90))
    events: list[dict[str, object]] = []

    candidates = locator.find_tech_spec_images(
        tmp_path,
        max_candidates=3,
        confidence_threshold=0.65,
        progress_callback=events.append,
    )

    assert [candidate.path.name for candidate in candidates] == [
        "APP详情4.jpg", "APP详情5.jpg", "APP详情7.jpg",
    ]
    selection = next(event for event in events if event["kind"] == "selection")
    assert selection["skipped_images"] == ["APP详情6.jpg"]


def test_multiple_transparent_excluded_pages_do_not_count_toward_limit(
    monkeypatch, tmp_path
) -> None:
    names = ["04.jpg", "05.jpg", "06.jpg", "07.jpg", "08.jpg"]
    for name in names:
        _image(tmp_path / name)
    documents = {
        "04.jpg": _document("技术参数"),
        "05.jpg": _document("安装说明"),
        "06.jpg": _document("安装说明"),
        "07.jpg": _document("接口说明"),
        "08.jpg": _document("接口参数"),
    }
    locator = DetailImageLocator(ocr_engine=StubOcrEngine(documents))
    monkeypatch.setattr(locator.scorer, "score_image", lambda *_args: _score(90))

    candidates = locator.find_tech_spec_images(
        tmp_path,
        max_candidates=3,
        confidence_threshold=0.65,
    )

    assert [candidate.path.name for candidate in candidates] == [
        "04.jpg", "07.jpg", "08.jpg",
    ]


def test_candidate_limit_keeps_a_contiguous_window(monkeypatch, tmp_path) -> None:
    names = ["04-1.jpg", "04-2.jpg", "05-1.jpg", "05-2.jpg"]
    paths = {name: tmp_path / name for name in names}
    for path in paths.values():
        _image(path)
    documents = {
        "04-1.jpg": _document("产品规格信息"),
        "04-2.jpg": _document("技术参数"),
        "05-1.jpg": _document("接口说明"),
        "05-2.jpg": _document("光接口参数", "光口速率：155M"),
    }
    scores = {
        "04-1.jpg": _score(70),
        "04-2.jpg": _score(90),
        "05-1.jpg": _score(60),
        "05-2.jpg": _score(90),
    }
    locator = DetailImageLocator(ocr_engine=StubOcrEngine(documents))
    monkeypatch.setattr(
        locator.scorer,
        "score_image",
        lambda path, _text: scores[Path(path).name],
    )

    candidates = locator.find_tech_spec_images(
        tmp_path,
        max_candidates=3,
        confidence_threshold=0.65,
    )

    # “产品规格信息”现为强制纳入标题；因此左侧窗口包含三个强锚点，
    # 比后续窗口优先级更高。
    assert [candidate.path.name for candidate in candidates] == [
        "04-1.jpg",
        "04-2.jpg",
        "05-1.jpg",
    ]


def test_unrelated_weak_page_breaks_parameter_image_range(monkeypatch, tmp_path) -> None:
    names = ["04.jpg", "05.jpg", "06.jpg"]
    for name in names:
        _image(tmp_path / name)
    documents = {
        "04.jpg": _document("技术参数"),
        "05.jpg": _document("公司介绍"),
        "06.jpg": _document("接口参数"),
    }
    scores = {
        "04.jpg": _score(90),
        "05.jpg": _score(5),
        "06.jpg": _score(85),
    }
    locator = DetailImageLocator(ocr_engine=StubOcrEngine(documents))
    monkeypatch.setattr(
        locator.scorer,
        "score_image",
        lambda path, _text: scores[Path(path).name],
    )

    candidates = locator.find_tech_spec_images(
        tmp_path,
        max_candidates=6,
        confidence_threshold=0.65,
    )

    assert [candidate.path.name for candidate in candidates] in (["04.jpg"], ["06.jpg"])


def test_boundary_score_page_does_not_extend_parameter_range(monkeypatch, tmp_path) -> None:
    """0.30 的宣传页不得因紧邻参数锚点而被补入。"""
    names = ["01.jpg", "02.jpg", "03.jpg"]
    for name in names:
        _image(tmp_path / name)
    documents = {
        "01.jpg": _document("型号：BY-OLP-BD-J02", "三年免费质保"),
        "02.jpg": _document("技术参数"),
        "03.jpg": _document("接口说明"),
    }
    scores = {
        "01.jpg": _score(30),
        "02.jpg": _score(90),
        "03.jpg": _score(90),
    }
    locator = DetailImageLocator(ocr_engine=StubOcrEngine(documents))
    monkeypatch.setattr(
        locator.scorer,
        "score_image",
        lambda path, _text: scores[Path(path).name],
    )

    candidates = locator.find_tech_spec_images(
        tmp_path,
        max_candidates=6,
        confidence_threshold=0.65,
    )

    assert [candidate.path.name for candidate in candidates] == ["02.jpg", "03.jpg"]


def test_score_below_045_does_not_extend_parameter_range(monkeypatch, tmp_path) -> None:
    names = ["01.jpg", "02.jpg"]
    for name in names:
        _image(tmp_path / name)
    documents = {
        "01.jpg": _document("技术参数"),
        "02.jpg": _document("普通页面", "尺寸：10mm"),
    }
    scores = {"01.jpg": _score(90), "02.jpg": _score(44)}
    locator = DetailImageLocator(ocr_engine=StubOcrEngine(documents))
    monkeypatch.setattr(
        locator.scorer,
        "score_image",
        lambda path, _text: scores[Path(path).name],
    )

    candidates = locator.find_tech_spec_images(tmp_path, confidence_threshold=0.65)

    assert [candidate.path.name for candidate in candidates] == ["01.jpg"]


def test_white_low_saturation_image_only_gets_five_color_points(tmp_path) -> None:
    image = tmp_path / "white.jpg"
    _image(image)

    assert TechSpecScorer()._detect_color_features(str(image)) == 5


@pytest.mark.parametrize("keyword", ["认证", "质保", "售后", "品控与售后", "包装及质保"])
def test_marketing_words_do_not_add_keyword_score(keyword: str) -> None:
    score, matched = TechSpecScorer()._detect_keywords(keyword)

    assert score == 0
    assert matched == []


def test_locator_ocr_uses_configured_batch_size(tmp_path) -> None:
    names = [f"{index:02d}.jpg" for index in range(1, 6)]
    documents = {}
    for name in names:
        _image(tmp_path / name)
        documents[name] = _document("技术参数")
    engine = BatchStubOcrEngine(documents)

    candidates = DetailImageLocator(ocr_engine=engine).find_tech_spec_images(
        tmp_path,
        ocr_concurrency=3,
    )

    assert engine.batches == [names[:3], names[3:]]
    assert engine.individual_calls == []
    assert [candidate.path.name for candidate in candidates] == [names[-1]]


def test_locator_ocr_batch_failure_falls_back_to_individual_calls(tmp_path) -> None:
    names = ["01.jpg", "02.jpg", "03.jpg"]
    documents = {}
    for name in names:
        _image(tmp_path / name)
        documents[name] = _document("技术参数")
    engine = BatchStubOcrEngine(documents, fail_batch=True)

    candidates = DetailImageLocator(ocr_engine=engine).find_tech_spec_images(
        tmp_path,
        ocr_concurrency=3,
    )

    assert engine.batches == [names]
    assert engine.individual_calls == names
    assert [candidate.path.name for candidate in candidates] == [names[-1]]


@pytest.mark.parametrize("limit", [1, 2])
def test_title_union_prefers_smallest_complete_fragment(tmp_path, limit):
    documents = {
        "10.jpg": _document("技术参数"),
        "11.jpg": _document("接口说明"),
        "12.jpg": _document("品牌认证"),
        "APP.jpg": _document("技术参数", "接口说明"),
    }
    for name in documents:
        Image.new("RGB", (750, 10000 if name == "APP.jpg" else 500), "white").save(tmp_path / name)
    candidates = DetailImageLocator(ocr_engine=StubOcrEngine(documents)).find_tech_spec_images(
        tmp_path, max_candidates=limit,
    )
    assert [candidate.path.name for candidate in candidates] == (["APP.jpg"] if limit == 1 else ["10.jpg", "11.jpg"])
    assert "标题覆盖 2/2" in candidates[0].reason
    assert set().union(*(set(candidate.matched_titles) for candidate in candidates)) == {"技术参数", "接口说明"}


def test_title_union_reports_uncovered_titles_at_limit(tmp_path):
    documents = {"10.jpg": _document("技术参数"), "11.jpg": _document("接口说明")}
    for name in documents:
        _image(tmp_path / name)
    candidates = DetailImageLocator(ocr_engine=StubOcrEngine(documents)).find_tech_spec_images(tmp_path, max_candidates=1)
    assert len(candidates) == 1
    assert "标题覆盖 1/2" in candidates[0].reason
    assert "未覆盖" in candidates[0].reason


def test_title_union_does_not_cross_hard_exclusion(tmp_path):
    documents = {
        "10.jpg": _document("技术参数"), "11.jpg": _document("ISO管理体系认证"),
        "12.jpg": _document("接口说明"),
    }
    for name in documents:
        _image(tmp_path / name)
    candidates = DetailImageLocator(ocr_engine=StubOcrEngine(documents)).find_tech_spec_images(tmp_path)
    assert len(candidates) == 1
    assert "未覆盖" in candidates[0].reason


def test_title_union_uses_stitcher_scaled_area(tmp_path):
    documents = {"11.jpg": _document("技术参数"), "APP.jpg": _document("技术参数")}
    Image.new("RGB", (4000, 1000), "white").save(tmp_path / "11.jpg")
    Image.new("RGB", (1000, 1100), "white").save(tmp_path / "APP.jpg")
    candidates = DetailImageLocator(ocr_engine=StubOcrEngine(documents)).find_tech_spec_images(tmp_path)
    assert [candidate.path.name for candidate in candidates] == ["11.jpg"]
    assert "1000000 像素" in candidates[0].reason


def test_transparent_title_exclusion_has_priority_over_include():
    assert DetailImageLocator.classify_page_type(_document("商品参数")).decision == "exclude_continue"
