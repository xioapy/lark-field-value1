"""识别技术参数设备图下方独立、可重新排版的键值图注。"""

import re
from typing import Literal

import numpy as np

from features.shared.parameter_path import parse_parameter_path
from .image_note_service import _label, _normalized_note

CAPTION_PREFIX = "图注｜"
EMPTY_CAPTIONS = {"", "-", "—", "–", "－"}
BARE_DIMENSION = re.compile(r"(?:[ΦφØøR⌀]\s*)?\d+(?:\.\d+)?(?:\s*[±×]\s*\d+(?:\.\d+)?)*(?:\s*(?:mm|cm|毫米|厘米))?", re.I)


def _caption_pair(text):
    parts = re.split(r"[:：]", text.strip(), maxsplit=1)
    if len(parts) != 2 or not parts[1].strip():
        return None
    name = parts[0].strip()
    if not 1 <= len(name) <= 24 or not any(ch.isalpha() for ch in name):
        return None
    return name, parts[1].strip()


def caption_text(line: str | dict) -> str:
    return line if isinstance(line, str) else str(line.get("text") or "")


def caption_kind(line: str | dict) -> Literal["note", "dimension", "other"]:
    text = caption_text(line)
    label = re.split(r"[:：]", text, maxsplit=1)[0]
    if "备注" in label or "注" in label:
        return "note"
    if "尺寸" in label or all(axis in text for axis in "长宽高"):
        return "dimension"
    return "other"


def caption_color(line: str | dict) -> str:
    return "#b92b29" if caption_kind(line) == "dimension" else "#000000"


def leading_dimension_captions(image, lines, top, figure_top):
    """设备上方紧邻、含实际尺寸值的图注也可另排。"""
    candidates = sorted((line for line in lines if top <= line.bbox[1] < line.bbox[3] <= figure_top),
                        key=lambda line: line.bbox[3], reverse=True)
    matched = []
    next_top = figure_top
    for line in candidates:
        _, start, _, end = line.bbox
        pair = _caption_pair(line.text)
        measurement = pair[1] if pair else line.text if not re.search(r"[:：]", line.text) else ""
        if (line.confidence < .95 or caption_kind(line.text) != "dimension"
                or not re.search(r"\d\s*(?:mm|cm|毫米|厘米)\b", measurement, flags=re.IGNORECASE)
                or not 0 <= next_top - end <= 70):
            break
        matched.append(line)
        next_top = start
    if not matched:
        return []
    ink = np.asarray(image.crop((0, next_top, image.width, figure_top)).convert("L")) < 140
    for line in matched:
        left, start, right, end = line.bbox
        ink[max(0, start - next_top - 4):end - next_top + 4, max(0, left - 4):right + 4] = False
    if (ink.sum(axis=1) > 8).any():
        return []
    return [{"text": line.text.strip(), "bbox": list(line.bbox)} for line in reversed(matched)]


def split_figure_captions(image, lines, figure_bottom, bottom, *, figure_top=0):
    """返回可安全拆分的连续范围，以及设备外识别到的图注。"""
    if figure_bottom >= bottom:
        return None, [], False

    def is_caption_line(line):
        left, _, right, _ = line.bbox
        text = line.text
        recognized = _caption_pair(text) or (
            not re.search(r"[:：]", text) and caption_kind(text) != "other"
        )
        return recognized and abs((left + right) / 2 - image.width / 2) <= image.width * .12

    # 设备框内的文字随设备保留，只检查设备下沿之外的独立图注。
    # 设备框可能切过尺寸数字。先保护和下沿相交的非键值标注。
    edge = max([figure_bottom, *(line.bbox[3] for line in lines
               if line.bbox[1] < figure_bottom < line.bbox[3] <= bottom
               and not _caption_pair(line.text))])
    tail = sorted((line for line in lines if edge <= line.bbox[1] < bottom),
                  key=lambda line: (line.bbox[1], line.bbox[0]))
    if not tail:
        ink = np.asarray(image.crop((0, edge, image.width, bottom)).convert("L")) < 140
        return None, [], not (ink.sum(axis=1) > 8).any()

    caption_lines = []
    later_captions = []
    caption_limit = bottom
    previous = edge
    for index, line in enumerate(tail):
        _, top, _, end = line.bbox
        if (top >= previous and end <= bottom and not caption_lines and line.confidence >= .95
                and BARE_DIMENSION.fullmatch(line.text.strip())):
            # 独立线稿的尺寸值可能在模型框下方，仍随原图保留。
            previous = end
            continue
        recognized = is_caption_line(line)
        if top < previous or not recognized or end > bottom:
            # 连续裁切停在中断处，文字识别继续检查蓝框内的余下行。
            later_captions = [candidate for candidate in tail[index + 1:]
                              if max(previous, end) <= candidate.bbox[1] < candidate.bbox[3] <= bottom
                              and candidate.confidence >= .95 and is_caption_line(candidate)]
            if not later_captions and (top < previous or recognized and end > bottom):
                return None, [], False
            caption_limit = max(previous, top - 4)
            break
        caption_lines.append(line)
        previous = end
    captions = [{"text": line.text.strip(), "bbox": list(line.bbox)}
                for line in [*caption_lines, *later_captions] if line.confidence >= .95]
    if later_captions:
        return None, captions, False
    if not caption_lines:
        return None, [], False

    first = caption_lines[0].bbox[1]
    # OCR 残留的字形可比模型下沿多一两行像素；检查切线与图注，保留切线之前的图形。
    cut = max(edge, first - 4)
    if cut > edge and (np.asarray(image.crop((0, cut - 1, image.width, cut)).convert("L")) < 140).sum() > 8:
        return None, [], False
    ink = np.asarray(image.crop((0, cut, image.width, caption_limit)).convert("L")) < 140
    for line in caption_lines:
        left, top, right, end = line.bbox
        ink[max(0, top - cut - 4):end - cut + 4, max(0, left - 4):right + 4] = False
    if (ink.sum(axis=1) > 8).any():
        return None, [], False

    box = (0, cut, image.width, min(caption_limit, previous + 4))
    return box, captions if len(captions) == len(caption_lines) else [], True


def trailing_captions(image, lines, figure_bottom, bottom):
    return split_figure_captions(image, lines, figure_bottom, bottom)[1]


def match_caption_fields(values, attachments, captions, aliases):
    """图注只有确认同名同值、目标唯一时才代替正文展示。"""
    matches = {}
    for anchor, paths in attachments.items():
        prefix = parse_parameter_path(anchor)
        for path in paths:
            for line in captions.get(path, ()):
                text = caption_text(line)
                pair = _caption_pair(text)
                if not pair:
                    continue
                name, value = pair
                candidates = [field for field, current in values.items()
                              if parse_parameter_path(field)[:len(prefix)] == prefix
                              and _normalized_note(current) == _normalized_note(value)
                              and _label(name) in {_label(label) for label in
                                                   [parse_parameter_path(field)[-1], *aliases.get(field, ())]}]
                if len(candidates) == 1:
                    matches[candidates[0]] = {"anchor_path": anchor, "image_path": path, "caption": text}
    return matches
