"""审核任务内排除误拼区域和人工确认来自该区域的历史字段。"""

from pathlib import Path

from PIL import Image

from features.shared.parameter_path import parse_parameter_path, serialize_parameter_path


def source_paths(record):
    return {path for area in record.get("source_exclusions", []) for path in area["source_paths"]}


def source_groups(record):
    groups = {}
    for path in record.get("historical_values", {}):
        parts = parse_parameter_path(path)
        if len(parts) == 3:
            groups.setdefault(serialize_parameter_path(parts[:2]), []).append(path)
    return groups


def overlaps(a, b):
    return a[0] < b[2] and a[2] > b[0] and a[1] < b[3] and a[3] > b[1]


def contains(outer, inner):
    return outer[0] <= inner[0] and outer[1] <= inner[1] and outer[2] >= inner[2] and outer[3] >= inner[3]


def covered(record, box):
    return bool(box and len(box) == 4 and any(
        contains(area["box"], box) for area in record.get("source_exclusions", [])
    ))


def validate(record, exclusions, folder):
    source = Path(record["original"]).resolve()
    if not source.is_relative_to(folder.resolve()) or not source.is_file():
        raise ValueError("原图不属于本记录")
    with Image.open(source) as image:
        width, height = image.size
    paths = set(record.get("historical_values", {}))
    result = []
    for area in exclusions:
        box = list(area["box"])
        x1, y1, x2, y2 = box
        if not (0 <= x1 < x2 <= width and 0 <= y1 < y2 <= height):
            raise ValueError("舍弃范围为空或超出原图")
        if box == [0, 0, width, height]:
            raise ValueError("请保留有效参数图范围")
        selected = list(dict.fromkeys(path.casefold() for path in area["source_paths"]))
        if set(selected) - paths:
            raise ValueError("舍弃的历史字段不属于本记录")
        result.append({"box": box, "source_paths": selected})
    return result


def apply(record, exclusions):
    record["source_exclusions"] = exclusions
    for asset in record["assets"]:
        box = asset.get("source_box")
        if asset["origin"] != "extracted" or not box:
            continue
        previous = asset.pop("decision_before_source_exclusion", None)
        if previous is not None:
            asset["decision"] = previous
        if covered(record, box):
            asset["decision_before_source_exclusion"] = asset["decision"]
            asset["decision"] = "exclude"
        elif asset["decision"] != "exclude" and any(overlaps(area["box"], box) for area in exclusions):
            raise ValueError("舍弃区域与现有裁图部分重叠，请先缩小该裁图或明确排除该裁图")
