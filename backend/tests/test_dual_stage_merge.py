from pathlib import Path

import openpyxl
import pytest
from models.task import Parameter
from features.parameter_extraction.additional_merge_service import (
    merge_additional_parameters,
    remove_mapped_additional_duplicates,
)
from config import settings
from features.parameter_extraction.markdown_merge_service import (
    FieldMapping,
    MarkdownMergeService,
    SourceMarkdown,
    build_batches,
    parse_markdown,
    serialize_markdown,
)
from features.parameter_extraction import merge_model_client
from features.parameter_extraction.pipeline_artifacts import build_review_workbook
from features.workflow.task_preflight_service import (
    is_baseline_filename,
    preflight_task,
    validate_baseline_selection,
)
from features.workflow.task_executor_v2 import TaskExecutorV2
from features.review_data.traceability import (
    SourceParameter,
    TraceableParameter,
    build_traceability_workbook,
    merge_additional_traceable_parameters,
    source_parameters_from_markdown,
    validate_final_traceability,
)
from features.parameter_extraction.markdown_merge_service import (
    SourceMarkdown,
    build_traceable_merge_prompt,
)


def _mapping(**overrides):
    payload = {
        "来源文件": "sku-2.md",
        "来源 SKU": "sku-2",
        "来源一级": "技术参数",
        "来源二级": "基本信息",
        "来源参数名称": "产品型号",
        "来源示例值": "B",
        "标准一级": "技术参数",
        "标准二级": "基本信息",
        "标准参数名称": "型号",
        "标准示例值": "A",
        "映射理由": "同义",
        "置信度": 0.95,
        "启用映射": True,
        "人工备注": "",
    }
    payload.update(overrides)
    return FieldMapping.model_validate(payload)


def test_baseline_suffix_only_matches_end_after_character_cleanup():
    assert is_baseline_filename("产品图 - 基准.jpg")
    assert is_baseline_filename("产品图-基准.JPG")
    assert not is_baseline_filename("基准-产品图.jpg")


def test_preflight_requires_manual_baseline_and_accepts_explicit_choice(tmp_path: Path):
    path = tmp_path / "sku.xlsx"
    workbook = openpyxl.Workbook()
    sheet = workbook.active
    sheet.append(["分类", "sku", "详情图路径"])
    sheet.append(["交换机", "001", "a.jpg"])
    sheet.append(["交换机", "002", "b.jpg"])
    workbook.save(path)
    workbook.close()

    result = preflight_task(str(path))
    assert result["ready"] is False
    assert validate_baseline_selection(result, {"交换机": "001"}) == {"交换机": "001"}


def test_preflight_reports_empty_workbook_as_validation_error(tmp_path: Path):
    path = tmp_path / "empty.xlsx"
    workbook = openpyxl.Workbook()
    workbook.save(path)
    workbook.close()

    with pytest.raises(ValueError, match="没有可读取的表头"):
        preflight_task(str(path))


def test_traceable_merge_prompt_is_loaded_from_prompts_directory():
    source_1 = SourceMarkdown(
        category="电话光端机",
        sku="100365055760",
        filename="0001_电话_485数据_网络100365055760.md",
        markdown="接口说明.光接口参数.光接口:FC(圆口)/单模单纤",
    )
    source_2 = SourceMarkdown(
        category="电话光端机",
        sku="100365267250",
        filename="0002_电话_开关量_网络100365267250.md",
        markdown="接口说明.光接口参数.工作波长:A端1310nm/1550nm",
    )
    prompt = build_traceable_merge_prompt(
        [],
        [source_1, source_2],
        error="输出格式不正确",
    )

    assert '<file role="基准及已合并结果">' in prompt
    assert 'name="0001_电话_485数据_网络100365055760.md" sku="100365055760"' in prompt
    assert 'name="0002_电话_开关量_网络100365267250.md" sku="100365267250"' in prompt
    assert "接口说明.光接口参数.光接口" in prompt
    assert "接口说明.光接口参数.工作波长" in prompt
    assert "上次输出校验错误：输出格式不正确" in prompt
    assert "不得创建基准不存在的一级；允许在已有一级下新增二级" in prompt
    assert "同一二级标题下出现多个带编号、序号、端口号或通道号的同类实例" in prompt
    assert "不得将实例编号提升到二级标题" in prompt
    assert "没有明确实例标识时，不得自行添加编号" in prompt
    assert "不得改为“光接口1参数”" in prompt
    assert "接口说明.光接口参数.光接口1传输距离:40Km" in prompt
    assert "完整路径相同但参数值不同，保留基准值" in prompt


def test_strict_markdown_keeps_value_colon_and_rejects_conflicting_path():
    parsed = parse_markdown("技术参数.网络.地址:http://example.test:8080")
    assert parsed[0].参数值 == "http://example.test:8080"
    duplicate = parse_markdown("技术参数.网络.地址:A\n技术参数.网络.地址:A")
    assert len(duplicate) == 1
    with pytest.raises(ValueError, match="冲突值"):
        parse_markdown("技术参数.网络.地址:A\n技术参数.网络.地址:B")


def test_additional_markdown_allows_empty_value_only_when_explicitly_enabled():
    with pytest.raises(ValueError, match="参数值为空"):
        parse_markdown("技术参数.网络.地址:")

    parsed = parse_markdown(
        "技术参数.网络.地址:",
        allow_empty_values=True,
    )
    assert parsed[0].参数值 == ""


def test_additional_merge_inserts_at_group_end_and_skips_synonym_mapping():
    stage_one = parse_markdown(
        "技术参数.基本信息.型号:A\n"
        "技术参数.物理特性.尺寸:1U\n"
        "接口参数.E1.数量:4"
    )
    additions = [
        {"一级": "技术参数", "二级": "基本信息", "参数名称": "产品型号", "参数值": "B"},
        {"一级": "技术参数", "二级": "基本信息", "参数名称": "名称", "参数值": "设备"},
        {"一级": "技术参数", "二级": "电源", "参数名称": "输入", "参数值": "220V"},
    ]
    result = merge_additional_parameters(stage_one, additions, [_mapping()])
    assert [item.参数名称 for item in result] == ["型号", "名称", "尺寸", "输入", "数量"]
    assert result[1].是否新增 is True
    assert all(item.参数名称 != "产品型号" for item in result)


def test_additional_merge_keeps_empty_value_for_column_clearing():
    stage_one = parse_markdown("技术参数.基本信息.型号:A")
    result = merge_additional_parameters(
        stage_one,
        [{"一级": "技术参数", "二级": "基本信息", "参数名称": "备注", "参数值": ""}],
        [],
    )

    assert result[-1].参数名称 == "备注"
    assert result[-1].参数值 == ""
    assert result[-1].是否新增 is True


def test_final_mapping_removes_additional_row_discovered_as_synonym_after_insert():
    rows = [
        Parameter(一级="技术参数", 二级="传输特性", 参数名称="传输距离限制", 参数值="标准值"),
        Parameter(
            一级="技术参数", 二级="传输特性", 参数名称="传输距离与限制",
            参数值="新增值", 是否新增=True,
        ),
    ]
    mapping = _mapping(
        **{
            "来源 SKU": "新增参数表",
            "来源二级": "传输特性",
            "来源参数名称": "传输距离与限制",
            "标准二级": "传输特性",
            "标准参数名称": "传输距离限制",
        }
    )
    result = remove_mapped_additional_duplicates(rows, [mapping])
    assert [item.参数名称 for item in result] == ["传输距离限制"]


def test_mapping_consolidation_uses_source_path_not_sku_as_unique_key():
    first = _mapping(**{"来源 SKU": "sku-1", "映射理由": "初版"})
    refined = _mapping(**{"来源 SKU": "sku-2", "映射理由": "第二阶段完善"})
    result = TaskExecutorV2._consolidate_mappings([first], [refined])
    assert len(result) == 1
    assert result[0].来源SKU == "sku-2"
    assert result[0].映射理由 == "第二阶段完善"


def test_global_mapping_preprocesses_source_markdown_and_preserves_original_traceability():
    source = TaskExecutorV2._source_with_traceability(
        SourceMarkdown(
            "交换机", "SKU-1", "sku-1.md", "产品信息.基本参数.产品型号:A-1"
        ),
        source_type="base_sku",
        source_order=1,
    )

    mapped = TaskExecutorV2._map_source_with_global_rules(
        source,
        {"产品信息.基本参数.产品型号": "技术参数.基本信息.型号"},
    )

    assert mapped.markdown == "技术参数.基本信息.型号:A-1"
    assert source.source_parameters[0].original_path == "产品信息.基本参数.产品型号"
    assert mapped.source_parameters[0].original_path == "技术参数.基本信息.型号"
    trace = [TraceableParameter(
        Parameter(一级="技术参数", 二级="基本信息", 参数名称="型号", 参数值="A-1"),
        (source.source_parameters[0].original_id,),
    )]
    report = validate_final_traceability(
        trace,
        list(source.source_parameters),
        expected_paths_by_id={source.source_parameters[0].original_id: "技术参数.基本信息.型号"},
    )
    assert report["passed"] is True


def test_batch_builder_limits_each_batch_to_ten_sources():
    baseline = SourceMarkdown("分类", "0", "0.md", "技术参数.基本信息.型号:A")
    sources = [
        SourceMarkdown("分类", str(index), f"{index}.md", f"技术参数.基本信息.字段{index}:{index}")
        for index in range(23)
    ]
    batches = build_batches(
        baseline,
        sources,
        context_window=1_000_000,
        threshold_ratio=0.7,
        max_skus=10,
    )
    assert [len(batch) for batch in batches] == [10, 10, 3]


def test_deepseek_merge_client_enables_thinking_without_exposing_key(monkeypatch):
    captured = {}

    class FakeChat:
        def __init__(self, **kwargs):
            captured.update(kwargs)

    monkeypatch.setattr(merge_model_client, "ChatOpenAI", FakeChat)
    monkeypatch.setattr(merge_model_client.settings, "DEEPSEEK_API_KEY", "secret-for-test")
    client = merge_model_client.MergeModelClient(
        "deepseek-v4-pro", thinking_enabled=True, reasoning_effort="high"
    )
    assert client.provider == "deepseek"
    assert captured["reasoning_effort"] == "high"
    assert captured["extra_body"] == {"thinking": {"type": "enabled"}}
    assert "secret-for-test" not in repr({key: value for key, value in captured.items() if key != "api_key"})


def test_qwen_merge_client_enables_thinking(monkeypatch):
    captured = {}

    class FakeChat:
        def __init__(self, **kwargs):
            captured.update(kwargs)

    monkeypatch.setattr(merge_model_client, "ChatOpenAI", FakeChat)
    monkeypatch.setattr(merge_model_client.settings, "DASHSCOPE_API_KEY", "qwen-test")
    merge_model_client.MergeModelClient("qwen3.8-max", thinking_enabled=True)
    assert captured["extra_body"] == {"enable_thinking": True}


def test_review_workbook_excludes_legacy_mapping_sheet(tmp_path: Path):
    output = tmp_path / "交换机.xlsx"
    build_review_workbook(
        "task-1",
        "交换机",
        parse_markdown("技术参数.基本信息.型号:A"),
        output,
        pipeline_version=2,
        prompt_version="v1",
    )
    workbook = openpyxl.load_workbook(output)
    assert workbook.sheetnames == ["审核表", "_系统信息"]
    assert workbook["_系统信息"].sheet_state == "hidden"
    workbook.close()


def test_serialize_round_trip_keeps_stage_two_row_order():
    rows = parse_markdown(
        "技术参数.基本信息.型号:A\n技术参数.基本信息.名称:设备"
    )
    assert [item.参数名称 for item in parse_markdown(serialize_markdown(rows))] == ["型号", "名称"]


@pytest.mark.asyncio
async def test_mapping_allows_empty_final_value_from_additional_parameter_source():
    class EmptyMappingClient:
        async def complete_json(self, *_args):
            return '{"mappings": []}'

    service = MarkdownMergeService(EmptyMappingClient(), validation_retries=0)
    source = SourceMarkdown(
        "PCM复用设备",
        "新增参数表",
        "新增参数.xlsx",
        "技术参数.基本信息.设备分类定义:",
        allow_empty_values=True,
    )

    mappings = await service.map_sources_to_final(
        [source],
        "技术参数.基本信息.设备分类定义:",
    )

    assert mappings == []


@pytest.mark.asyncio
async def test_merge_allows_explicitly_empty_additional_value():
    class EmptyValueMergeClient:
        context_window = 100_000

        async def complete_text(self, *_args):
            return (
                "技术参数.基本信息.型号:A <!-- original_id=[F001-P001] -->\n"
                "技术参数.功能支持.网管功能: <!-- original_id=[F002-P001] -->"
            )

    baseline = SourceMarkdown(
        "PCM复用设备", "sku-1", "baseline.md", "技术参数.基本信息.型号:A",
        source_type="base_sku", source_order=1,
    )
    additional = SourceMarkdown(
        "PCM复用设备", "新增参数表", "新增参数.xlsx", "技术参数.功能支持.网管功能:",
        allow_empty_values=True, source_type="additional", source_order=2,
    )

    result, _audit = await MarkdownMergeService(
        EmptyValueMergeClient(), validation_retries=0
    ).merge(baseline, [additional])

    assert "技术参数.功能支持.网管功能: <!-- original_id=[F002-P001] -->" in result


def _source_parameter(
    original_id: str,
    source_file: str,
    sku: str,
    source_type: str,
    path: str,
    value: str,
    position: int,
    source_order: int,
) -> SourceParameter:
    primary, secondary, name = path.split(".")
    return SourceParameter(
        original_id=original_id,
        source_file=source_file,
        sku=sku,
        source_type=source_type,
        original_path=path,
        value=value,
        primary=primary,
        secondary=secondary,
        name=name,
        position=position,
        source_order=source_order,
    )


def test_task_mapping_omits_relation_already_applied_by_global_mapping():
    source = _source_parameter(
        "F002-P001", "sku-2.md", "sku-2", "reference_sku",
        "产品信息.基本参数.产品型号", "B", 1, 2,
    )
    final = TraceableParameter(
        Parameter(
            一级="技术参数", 二级="基本信息", 参数名称="型号", 参数值="B"
        ),
        (source.original_id,),
    )

    mappings = TaskExecutorV2._traceability_field_mappings(
        [source],
        [final],
        {source.original_id: "技术参数.基本信息.型号"},
    )

    assert mappings == []


def test_task_mapping_omits_new_field_whose_path_did_not_change():
    source = _source_parameter(
        "F002-P001", "sku-2.md", "sku-2", "reference_sku",
        "技术参数.环境参数.防护等级", "IP40", 1, 2,
    )
    final = TraceableParameter(source.as_parameter(), (source.original_id,))

    mappings = TaskExecutorV2._traceability_field_mappings(
        [source],
        [final],
        {source.original_id: source.original_path},
    )

    assert mappings == []


def test_task_mapping_uses_original_source_for_new_post_global_relation():
    source = _source_parameter(
        "F002-P001", "sku-2.md", "sku-2", "reference_sku",
        "产品信息.基本参数.设备型号", "B", 1, 2,
    )
    final = TraceableParameter(
        Parameter(
            一级="技术参数", 二级="基本信息", 参数名称="型号", 参数值="B"
        ),
        (source.original_id,),
    )

    mappings = TaskExecutorV2._traceability_field_mappings(
        [source],
        [final],
        {source.original_id: "技术参数.基本信息.产品型号"},
    )

    assert len(mappings) == 1
    assert mappings[0].来源一级 == "产品信息"
    assert mappings[0].来源二级 == "基本参数"
    assert mappings[0].来源参数名称 == "设备型号"
    assert mappings[0].标准参数名称 == "型号"


def test_traceability_additional_mapping_and_lookup_workbook(tmp_path: Path):
    base = _source_parameter(
        "F001-P001", "base.md", "sku-1", "base_sku",
        "技术参数.基本信息.型号", "A", 1, 1,
    )
    additional = _source_parameter(
        "F002-P001", "新增参数.xlsx", "新增参数表", "additional",
        "技术参数.基本信息.产品型号", "B", 1, 2,
    )
    stage_one = [TraceableParameter(base.as_parameter(), (base.original_id,))]
    mapping = _mapping(
        **{
            "来源文件": additional.source_file,
            "来源 SKU": additional.sku,
            "来源参数名称": "产品型号",
            "来源示例值": "B",
            "标准参数名称": "型号",
            "标准示例值": "A",
        }
    )
    final = merge_additional_traceable_parameters(stage_one, [additional], [mapping])
    report = validate_final_traceability(final, [base, additional])
    assert report["covered_id_count"] == 2
    assert final[0].original_ids == ("F001-P001", "F002-P001")

    artifact = build_traceability_workbook({"交换机": final}, {"交换机": [base, additional]}, tmp_path / "字段反查表.xlsx")
    workbook = openpyxl.load_workbook(artifact)
    sheet = workbook["交换机"]
    assert sheet["A3"].value == "技术参数"
    assert sheet["C3"].value == "型号"
    assert sheet["D3"].value == "技术参数.基本信息.型号"
    assert sheet["H3"].value == "F001-P001,F002-P001"
    assert sheet.column_dimensions["H"].hidden is True
    workbook.close()


def test_field_comparison_workbook_merges_consecutive_hierarchy_cells(tmp_path: Path):
    first = _source_parameter(
        "F001-P001", "base.md", "sku-1", "base_sku",
        "技术参数.基本信息.型号", "A", 1, 1,
    )
    second = _source_parameter(
        "F001-P002", "base.md", "sku-1", "base_sku",
        "技术参数.基本信息.名称", "设备", 2, 1,
    )
    artifact = build_traceability_workbook(
        {
            "交换机": [
                TraceableParameter(first.as_parameter(), (first.original_id,)),
                TraceableParameter(second.as_parameter(), (second.original_id,)),
            ]
        },
        {"交换机": [first, second]},
        tmp_path / "字段对比表.xlsx",
    )
    workbook = openpyxl.load_workbook(artifact)
    sheet = workbook["交换机"]
    merged_ranges = {str(item) for item in sheet.merged_cells.ranges}
    assert {"A3:A4", "B3:B4"}.issubset(merged_ranges)
    assert sheet["A3"].border.top.style == "thin"
    assert sheet["A3"].border.left.style == "thin"
    assert sheet["A4"].border.bottom.style == "thin"
    assert sheet["A4"].border.right.style == "thin"
    assert sheet["B3"].border.top.style == "thin"
    assert sheet["B4"].border.bottom.style == "thin"
    assert sheet.freeze_panes == "D3"
    assert sheet.auto_filter.ref == "A2:F4"
    workbook.close()




@pytest.mark.asyncio
async def test_traceable_merge_retries_on_missing_id_and_returns_id_annotations():
    baseline = SourceMarkdown(
        "交换机", "sku-1", "base.md", "技术参数.基本信息.型号:A",
        source_type="base_sku", source_order=1,
        source_parameters=tuple([_source_parameter(
            "F001-P001", "base.md", "sku-1", "base_sku",
            "技术参数.基本信息.型号", "A", 1, 1,
        )]),
    )
    addition = SourceMarkdown(
        "交换机", "sku-2", "sku-2.md", "技术参数.基本信息.产品型号:B",
        source_type="reference_sku", source_order=2,
        source_parameters=tuple([_source_parameter(
            "F002-P001", "sku-2.md", "sku-2", "reference_sku",
            "技术参数.基本信息.产品型号", "B", 1, 2,
        )]),
    )

    class RetryClient:
        context_window = 100_000
        calls = 0

        async def complete_text(self, *_args):
            self.calls += 1
            return (
                "技术参数.基本信息.型号:A <!-- original_id=[F001-P001] -->"
                if self.calls == 1 else
                "技术参数.基本信息.型号:A <!-- original_id=[F001-P001,F002-P001] -->"
            )

    client = RetryClient()
    result, audit = await MarkdownMergeService(client, validation_retries=1).merge(baseline, [addition])
    assert client.calls == 2
    assert "F001-P001,F002-P001" in result
    assert audit[0]["attempt"] == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("output", "message"),
    [
        ("技术参数.基本信息.型号:A <!-- original_id=[F001-P001,F999-P001] -->", "未知 ID"),
        (
            "技术参数.基本信息.型号:A <!-- original_id=[F001-P001,F002-P001] -->\n"
            "技术参数.基本信息.名称:设备 <!-- original_id=[F001-P001] -->",
            "同时出现在",
        ),
        ("技术参数.基本信息.产品型号:A <!-- original_id=[F001-P001,F002-P001] -->", "删除了已有字段"),
    ],
)
async def test_traceable_merge_blocks_invalid_id_or_baseline_output(output: str, message: str):
    baseline = SourceMarkdown(
        "交换机", "sku-1", "base.md", "技术参数.基本信息.型号:A",
        source_type="base_sku", source_order=1,
        source_parameters=tuple([_source_parameter(
            "F001-P001", "base.md", "sku-1", "base_sku",
            "技术参数.基本信息.型号", "A", 1, 1,
        )]),
    )
    addition = SourceMarkdown(
        "交换机", "sku-2", "sku-2.md", "技术参数.基本信息.产品型号:B",
        source_type="reference_sku", source_order=2,
        source_parameters=tuple([_source_parameter(
            "F002-P001", "sku-2.md", "sku-2", "reference_sku",
            "技术参数.基本信息.产品型号", "B", 1, 2,
        )]),
    )

    class InvalidClient:
        context_window = 100_000

        async def complete_text(self, *_args):
            return output

    with pytest.raises(ValueError, match=message):
        await MarkdownMergeService(InvalidClient(), validation_retries=0).merge(baseline, [addition])


def test_final_traceability_rejects_rewritten_or_reordered_baseline_and_ids_are_stable():
    first = _source_parameter(
        "F001-P001", "base.md", "sku-1", "base_sku",
        "技术参数.基本信息.型号", "A", 1, 1,
    )
    second = _source_parameter(
        "F001-P002", "base.md", "sku-1", "base_sku",
        "技术参数.基本信息.名称", "设备", 2, 1,
    )
    rewritten = Parameter(一级="技术参数", 二级="基本信息", 参数名称="型号", 参数值="被改写")
    with pytest.raises(ValueError, match="基准字段被改写"):
        validate_final_traceability([TraceableParameter(rewritten, (first.original_id,))], [first])
    with pytest.raises(ValueError, match="相对顺序"):
        validate_final_traceability(
            [
                TraceableParameter(second.as_parameter(), (second.original_id,)),
                TraceableParameter(first.as_parameter(), (first.original_id,)),
            ],
            [first, second],
        )
    records_a = source_parameters_from_markdown(
        source_file="sku.md", sku="sku-1", source_type="reference_sku", source_order=2,
        markdown="技术参数.基本信息.型号:A\n技术参数.基本信息.名称:设备",
    )
    records_b = source_parameters_from_markdown(
        source_file="sku.md", sku="sku-1", source_type="reference_sku", source_order=2,
        markdown="技术参数.基本信息.型号:A\n技术参数.基本信息.名称:设备",
    )
    assert [item.original_id for item in records_a] == [item.original_id for item in records_b]
