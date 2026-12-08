"""参数图提取提示词的关键约束测试。"""

from features.parameter_extraction.parameter_extractor import load_prompt_template


def test_prompt_instructs_natural_joining_for_wrapped_parameter_values():
    prompt = load_prompt_template("extract_parameters.md")

    assert "不得保留换行符" in prompt
    assert "不得直接把两行文字无分隔地拼接" in prompt
    assert "结合完整参数项的语义、上下文和原文标点风格" in prompt
    assert "不得预设或机械套用固定连接符" in prompt
    assert "同一句被换行截断时直接续接" in prompt
    assert "PCM复用设备×1对(2台),220V电源线×2条" in prompt


def test_both_prompts_keep_nested_colons_in_the_parameter_value():
    for filename in ("extract_parameters.md", "extract_parameters_markdown.md"):
        prompt = load_prompt_template(filename)
        assert "参数值可包含冒号" in prompt
        assert "①内部导体：镀银铜 外径：1/0.94mm" in prompt
        assert "不得把“外径”另拆成参数" in prompt


def test_prompt_anchors_hierarchy_to_visual_title_styles():
    prompt = load_prompt_template("extract_parameters.md")

    assert "字号最大、黑色粗体的主标题是“一级”" in prompt
    assert "蓝色粗体或明显作为分区标题的文字是“二级”" in prompt
    assert "继承它上方最近出现的一级和二级" in prompt
    assert "不能输出空二级" in prompt
    assert "有明确上级标题时，不能把“商品概述”放到一级" in prompt


def test_both_prompts_repeat_observed_title_without_inventing_hierarchy():
    for filename in ("extract_parameters.md", "extract_parameters_markdown.md"):
        prompt = load_prompt_template(filename)
        assert "不添加图片中没有的一级、二级标题" in prompt
        assert "一级、二级均使用该标题" in prompt
        assert "二级重复当前一级" in prompt
        assert "技术参数.技术参数.品牌" in prompt
        assert "完全没有可确认标题时不猜一级、二级" in prompt
        assert "禁止一级与二级使用相同文字" not in prompt


def test_markdown_prompt_reuses_title_when_specification_has_no_parameter_name():
    prompt = load_prompt_template("extract_parameters_markdown.md")

    assert "正文没有单独参数名称" in prompt
    assert (
        "一级.产品标准.产品标准:"
        "GYTA53符合YD/T901-2009和IEC 60794-1标准"
    ) in prompt
