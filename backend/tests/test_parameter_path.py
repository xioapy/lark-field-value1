import pytest

from features.shared.parameter_path import (
    normalize_parameter_path,
    parse_parameter_path,
    serialize_parameter_path,
)


def test_parameter_path_round_trips_escaped_dot_in_any_level():
    parts = ("接口说明", "3.5mm音频接口参数", "音频接口")
    path = serialize_parameter_path(parts)

    assert path == r"接口说明.3\.5mm音频接口参数.音频接口"
    assert parse_parameter_path(path) == parts
    assert normalize_parameter_path(path) == path


def test_parameter_path_round_trips_literal_backslash():
    path = serialize_parameter_path(("接口说明", r"A\B", "接口"))

    assert path == r"接口说明.A\\B.接口"
    assert parse_parameter_path(path) == ("接口说明", r"A\B", "接口")


@pytest.mark.parametrize("path", ["A.B\\", r"A.B\x.C"])
def test_parameter_path_rejects_invalid_escape(path):
    with pytest.raises(ValueError, match="转义"):
        parse_parameter_path(path)


def test_parameter_path_keeps_legacy_full_width_separators():
    assert normalize_parameter_path(" 接口说明 ． 音频接口参数 。 音频接口 ") == (
        "接口说明.音频接口参数.音频接口"
    )


def test_parameter_path_preserves_circled_numbers_as_distinct_fields():
    circled = "产品规格信息.141半柔高频线缆内部结构.①内部导体"
    plain = "产品规格信息.141半柔高频线缆内部结构.1内部导体"
    assert normalize_parameter_path(circled) == circled
    assert normalize_parameter_path(plain) == plain
    assert normalize_parameter_path(circled) != normalize_parameter_path(plain)
