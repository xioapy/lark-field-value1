from __future__ import annotations

from dataclasses import asdict, dataclass, field, fields
from typing import Any


@dataclass(slots=True)
class TextStyle:
    font_family: str = "Noto Sans SC"
    font_size: float = 11
    font_weight: int = 400
    color: str = "#1D1D1F"
    letter_spacing: float = 0
    line_height: float = 1.25
    text_align: str = "left"

    @classmethod
    def from_dict(cls, raw: dict[str, Any] | None, *, defaults: TextStyle | None = None) -> TextStyle:
        data = asdict(defaults) if defaults else {}
        supplied = dict(raw or {})
        if "font_weight" not in supplied and "bold" in supplied:
            supplied["font_weight"] = 700 if supplied.get("bold") else 400
        if "line_height" not in supplied and "line_spacing" in supplied:
            supplied["line_height"] = supplied.get("line_spacing")
        allowed = {item.name for item in fields(cls)}
        data.update({key: value for key, value in supplied.items() if key in allowed})
        style = cls(**data)
        style.font_weight = min(900, max(100, int(round(style.font_weight / 100) * 100)))
        style.text_align = style.text_align if style.text_align in {"left", "center", "right"} else "left"
        return style


@dataclass(slots=True)
class TextBoxConfig:
    width: int = 0
    min_height: int = 0
    x_offset: int = 0
    y_offset: int = 0
    space_before: int = 0
    space_after: int = 0


@dataclass(slots=True)
class PrefixConfig:
    mode: str = "none"
    text: str = ""
    shape: str = "dot"
    style: TextStyle = field(default_factory=lambda: TextStyle(font_weight=400))
    gap: int = 4


@dataclass(slots=True)
class TextBaseConfig:
    style: TextStyle = field(default_factory=TextStyle)
    prefix: PrefixConfig = field(default_factory=PrefixConfig)
    box: TextBoxConfig = field(default_factory=TextBoxConfig)


@dataclass(slots=True)
class TextOverride:
    style: dict[str, Any] = field(default_factory=dict)
    prefix: PrefixConfig | None = None
    box: dict[str, Any] = field(default_factory=dict)
    # inline/gap/align 仅用于兼容旧模板；三级标题与内容始终零间距、首字基线同行。
    # compact/horizontal_gap/vertical_gap 控制完整参数项在父容器中的流式排列。
    content_layout: dict[str, Any] = field(default_factory=dict)


@dataclass(slots=True)
class TextDefaults:
    title: TextOverride = field(
        default_factory=lambda: TextOverride(
            style={"font_size": 20, "font_weight": 700, "line_height": 1.0, "text_align": "center"},
            box={"space_after": 18},
        )
    )
    section: TextOverride = field(
        default_factory=lambda: TextOverride(
            style={"font_size": 14, "color": "#1683D8", "font_weight": 700, "line_height": 1.0},
            box={"space_after": 9},
        )
    )
    label: TextOverride = field(
        default_factory=lambda: TextOverride(
            style={"font_weight": 700},
            prefix=PrefixConfig(mode="shape", shape="dot", gap=3),
            content_layout={
                "inline": True,
                "gap": 0,
                "align": "baseline",
                "compact": False,
                "horizontal_gap": 0,
                "vertical_gap": 4,
                "max_per_row": 2,
                "snap": "start",
            },
        )
    )
    content: TextOverride = field(default_factory=lambda: TextOverride(style={"font_weight": 700}))
    caption: TextOverride = field(default_factory=lambda: TextOverride(
        style={"font_family": "Noto Sans SC", "font_size": 23, "font_weight": 700, "line_height": 1.15,
               "color": "#000000", "text_align": "center"},
        box={"space_before": 2, "space_after": 50},
        content_layout={"vertical_gap": 29},
    ))
    row: TextOverride = field(
        default_factory=lambda: TextOverride(
            box={"space_before": 0, "space_after": 4, "x_offset": 0},
            content_layout={
                "compact": False,
                "gap": 0,
                "horizontal_gap": 0,
                "vertical_gap": 4,
                "justify": "start",
                "align": "baseline",
                "max_per_row": 2,
                "snap": "start",
            },
        )
    )


@dataclass(slots=True)
class DividerConfig:
    visible: bool = True
    color: str = "#000000"
    width: int = 1
    style: str = "solid"
    space_before: int = 29
    space_after: int = 30
    around_images: bool = False


@dataclass(slots=True)
class DividerOverride:
    visible: bool | None = None
    color: str | None = None
    width: int | None = None
    style: str | None = None
    space_before: int | None = None
    space_after: int | None = None
    around_images: bool | None = None


@dataclass(slots=True)
class ScopeOverride:
    """某个一级或二级路径下的角色覆盖；更具体的路径优先。"""

    title: TextOverride = field(default_factory=TextOverride)
    section: TextOverride = field(default_factory=TextOverride)
    row: TextOverride = field(default_factory=TextOverride)
    label: TextOverride = field(default_factory=TextOverride)
    content: TextOverride = field(default_factory=TextOverride)
    caption: TextOverride = field(default_factory=TextOverride)
    divider: DividerOverride = field(default_factory=DividerOverride)


@dataclass(slots=True)
class ContentConfig:
    mode: str = "text"
    asset_id: str = ""
    image_width: int = 120
    x_offset: int = 0
    y_offset: int = 0


@dataclass(slots=True)
class AssetManifest:
    id: str
    kind: str
    name: str
    mime_type: str
    sha256: str
    metadata: dict[str, Any] = field(default_factory=dict)
    data: str = ""


@dataclass(slots=True)
class FieldConfig:
    key: str
    label: str
    value_template: str = "{value}"
    visible: bool = True
    order: int = 0
    x_offset: int = 0
    y_offset: int = 0
    space_before: int = 0
    space_after: int = 4
    label_width: int = 0
    # 旧版字段整行样式继续保留并作为内容样式兼容来源。
    style: TextStyle = field(default_factory=TextStyle)
    label_style: dict[str, Any] = field(default_factory=dict)
    content_style: dict[str, Any] = field(default_factory=dict)
    label_box: TextBoxConfig = field(default_factory=TextBoxConfig)
    content_box: TextBoxConfig = field(default_factory=TextBoxConfig)
    label_prefix: PrefixConfig | None = None
    content_prefix: PrefixConfig | None = None
    label_override: TextOverride = field(default_factory=TextOverride)
    content_override: TextOverride = field(default_factory=TextOverride)
    row_override: TextOverride = field(default_factory=TextOverride)
    content: ContentConfig = field(default_factory=ContentConfig)


@dataclass(slots=True)
class SectionConfig:
    key: str
    title: str
    primary: str = ""
    visible: bool = True
    order: int = 0
    x_offset: int = 0
    y_offset: int = 0
    space_before: int = 14
    space_after: int = 6
    title_style: dict[str, Any] = field(default_factory=dict)
    title_box: TextBoxConfig = field(default_factory=TextBoxConfig)
    prefix: PrefixConfig | None = None
    title_override: TextOverride = field(default_factory=TextOverride)
    inline_heading: bool = False
    inline_gap: int = 12
    inline_align: str = "baseline"
    fields: list[FieldConfig] = field(default_factory=list)


@dataclass(slots=True)
class CanvasConfig:
    width: int = 379
    margin_left: int = 28
    margin_right: int = 25
    margin_top: int = 30
    margin_bottom: int = 0
    background: str = "#FFFFFF"
    export_scale: int = 2
    divider_color: str = "#000000"
    divider_width: int = 1
    divider_style: str = "solid"
    page_height: int = 0
    export_format: str = "jpg"


def _prefix(raw: dict[str, Any] | None) -> PrefixConfig | None:
    if raw is None:
        return None
    data = dict(raw)
    data["style"] = TextStyle.from_dict(data.get("style"))
    return PrefixConfig(**{key: value for key, value in data.items() if key in {item.name for item in fields(PrefixConfig)}})


def _box(raw: dict[str, Any] | None) -> TextBoxConfig:
    allowed = {item.name for item in fields(TextBoxConfig)}
    data = {key: value for key, value in dict(raw or {}).items() if key in allowed}
    for key in ("width", "min_height", "x_offset", "space_before", "space_after"):
        if key in data:
            data[key] = max(0, int(data[key]))
    data["y_offset"] = 0
    return TextBoxConfig(**data)


def _box_override(box: TextBoxConfig) -> dict[str, Any]:
    return {key: value for key, value in asdict(box).items() if value != 0}


def _content_layout(raw: dict[str, Any] | None) -> dict[str, Any]:
    data = {
        key: value
        for key, value in dict(raw or {}).items()
        if key in {"inline", "gap", "align", "justify", "compact", "horizontal_gap", "vertical_gap", "max_per_row", "snap"}
    }
    if "inline" in data:
        data["inline"] = bool(data["inline"])
    if "gap" in data:
        data["gap"] = max(0, int(data["gap"]))
    if "compact" in data:
        data["compact"] = bool(data["compact"])
    for key in ("horizontal_gap", "vertical_gap"):
        if key in data:
            data[key] = max(0, int(data[key]))
    if "max_per_row" in data:
        data["max_per_row"] = min(6, max(1, int(data["max_per_row"])))
    if data.get("align") not in {None, "baseline", "top", "center", "bottom"}:
        data["align"] = "baseline"
    if data.get("justify") not in {None, "start", "center", "end", "space-between", "space-around", "space-evenly"}:
        data["justify"] = "start"
    if data.get("snap") not in {None, "start", "center", "end"}:
        data["snap"] = "start"
    return data


def _text_override(raw: dict[str, Any] | TextOverride | None) -> TextOverride:
    if isinstance(raw, TextOverride):
        return raw
    data = dict(raw or {})
    box = {key: value for key, value in dict(data.get("box", {})).items() if key in {item.name for item in fields(TextBoxConfig)}}
    for key in ("width", "min_height", "x_offset", "space_before", "space_after"):
        if key in box:
            box[key] = max(0, int(box[key]))
    box.pop("y_offset", None)
    return TextOverride(
        style=dict(data.get("style", {})),
        prefix=_prefix(data.get("prefix")) if data.get("prefix") is not None else None,
        box=box,
        content_layout=_content_layout(data.get("content_layout")),
    )


def _text_base(raw: dict[str, Any] | None) -> TextBaseConfig:
    data = dict(raw or {})
    return TextBaseConfig(
        style=TextStyle.from_dict(data.get("style")),
        prefix=_prefix(data.get("prefix")) or PrefixConfig(),
        box=_box(data.get("box")),
    )


def _text_defaults(raw: dict[str, Any] | None) -> TextDefaults:
    if not raw:
        return TextDefaults()
    data = dict(raw)
    defaults = TextDefaults()
    for role in ("title", "section", "label", "content", "row"):
        if role in data:
            setattr(defaults, role, _text_override(data[role]))
    defaults.content.style.setdefault("font_weight", 700)
    caption = _text_override(data.get("caption"))
    defaults.caption.style.update(caption.style)
    defaults.caption.box.update(caption.box)
    defaults.caption.content_layout.update(caption.content_layout)
    return defaults


def _divider_override(raw: dict[str, Any] | DividerOverride | None) -> DividerOverride:
    if isinstance(raw, DividerOverride):
        return raw
    data = dict(raw or {})
    style = data.get("style")
    return DividerOverride(
        visible=bool(data["visible"]) if data.get("visible") is not None else None,
        around_images=bool(data["around_images"]) if data.get("around_images") is not None else None,
        color=str(data["color"]) if data.get("color") is not None else None,
        width=max(0, int(data["width"])) if data.get("width") is not None else None,
        style=style if style in {"solid", "dashed", "dotted"} else None,
        space_before=max(0, int(data["space_before"])) if data.get("space_before") is not None else None,
        space_after=max(0, int(data["space_after"])) if data.get("space_after") is not None else None,
    )


def _scope_override(raw: dict[str, Any] | ScopeOverride | None) -> ScopeOverride:
    if isinstance(raw, ScopeOverride):
        return raw
    data = dict(raw or {})
    return ScopeOverride(
        title=_text_override(data.get("title")),
        section=_text_override(data.get("section")),
        row=_text_override(data.get("row")),
        label=_text_override(data.get("label")),
        content=_text_override(data.get("content")),
        caption=_text_override(data.get("caption")),
        divider=_divider_override(data.get("divider")),
    )


def merge_text_config(base: TextBaseConfig, *overrides: TextOverride) -> TextBaseConfig:
    style = asdict(base.style)
    box = asdict(base.box)
    prefix = base.prefix
    for override in overrides:
        style.update(override.style)
        box.update(override.box)
        if override.prefix is not None:
            prefix = override.prefix
    return TextBaseConfig(style=TextStyle.from_dict(style), prefix=prefix, box=TextBoxConfig(**box))


def merge_content_layout(*overrides: TextOverride) -> dict[str, Any]:
    result: dict[str, Any] = {
        "inline": True,
        "gap": 0,
        "align": "baseline",
        "compact": False,
        "horizontal_gap": 0,
        "vertical_gap": 4,
        "justify": "start",
        "max_per_row": 2,
        "snap": "start",
    }
    for override in overrides:
        result.update(override.content_layout)
    normalized = _content_layout(result)
    normalized.update({"inline": True})
    return normalized


def merge_divider_config(base: DividerConfig, *overrides: DividerOverride | None) -> DividerConfig:
    data = asdict(base)
    for override in overrides:
        if override is None:
            continue
        for key, value in asdict(override).items():
            if value is not None:
                data[key] = value
    data["width"] = max(0, int(data["width"]))
    data["space_before"] = max(0, int(data["space_before"]))
    data["space_after"] = max(0, int(data["space_after"]))
    return DividerConfig(**data)


@dataclass(slots=True)
class TechnicalImageHeading:
    font_family: str = "Source Han Sans CN"
    font_size: float = 21.2
    font_weight: int = 700
    letter_spacing: float = 2.1
    color: str = "#000000"
    background: str = "#F7F7F7"
    height: int = 36
    inset: int = 64
    text_inset: int = 22
    primary_gap: int = 61
    image_gap: int = 17
    section_gap: int = 23

    @classmethod
    def from_dict(cls, raw: dict[str, Any] | None) -> TechnicalImageHeading:
        data = asdict(cls())
        data.update({key: value for key, value in (raw or {}).items() if key in data})
        for key in ("height", "inset", "text_inset", "primary_gap", "image_gap", "section_gap"):
            data[key] = max(0, int(data[key]))
        data["font_size"] = max(1, float(data["font_size"]))
        data["letter_spacing"] = max(0, float(data["letter_spacing"]))
        data["font_weight"] = min(900, max(100, int(round(float(data["font_weight"]) / 100) * 100)))
        return cls(**data)


@dataclass(slots=True)
class MainPngSpacing:
    before: int = 32
    after: int = 38

    @classmethod
    def from_dict(cls, raw: dict[str, Any] | None) -> MainPngSpacing:
        values = raw or {}
        return cls(before=max(0, int(values.get("before", 32))),
                   after=max(0, int(values.get("after", 38))))


@dataclass(slots=True)
class TemplateConfig:
    schema_version: int = 3
    title: str = "技术参数"
    title_style: TextStyle = field(
        default_factory=lambda: TextStyle(font_size=20, font_weight=700, line_height=1.0, text_align="center")
    )
    section_style: TextStyle = field(
        default_factory=lambda: TextStyle(font_size=14, color="#1683D8", font_weight=700, line_height=1.0)
    )
    label_style: TextStyle = field(default_factory=lambda: TextStyle(font_weight=700))
    content_style: TextStyle = field(default_factory=TextStyle)
    section_prefix: PrefixConfig = field(default_factory=PrefixConfig)
    label_prefix: PrefixConfig = field(default_factory=lambda: PrefixConfig(mode="shape", shape="dot", gap=3))
    content_prefix: PrefixConfig = field(default_factory=PrefixConfig)
    text_base: TextBaseConfig = field(default_factory=TextBaseConfig)
    text_defaults: TextDefaults = field(default_factory=TextDefaults)
    title_override: TextOverride = field(default_factory=TextOverride)
    title_space_before: int = 0
    title_space_after: int = 18
    canvas: CanvasConfig = field(default_factory=CanvasConfig)
    divider_defaults: DividerConfig = field(default_factory=DividerConfig)
    main_png_spacing: MainPngSpacing = field(default_factory=MainPngSpacing)
    technical_image_heading: TechnicalImageHeading = field(default_factory=TechnicalImageHeading)
    scope_overrides: dict[str, ScopeOverride] = field(default_factory=dict)
    sections: list[SectionConfig] = field(default_factory=list)
    assets: list[AssetManifest] = field(default_factory=list)
    custom_css: str = ""
    page_class: str = "product-detail-page"
    title_class: str = "product-detail-title"
    section_class: str = "product-detail-section"
    field_class: str = "product-detail-field"
    design: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        if not self.design:
            del data["design"]
        return data

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> TemplateConfig:
        from .design_style import validate_rules

        design = data.get("design") or {}
        if not isinstance(design, dict):
            raise ValueError("设计模板格式无效")
        if design:
            design = {"inherit_global": design.get("inherit_global") is True,
                      "rules": validate_rules(design.get("rules", [])),
                      **({"sku_rules": validate_rules(design["sku_rules"])} if design.get("sku_rules") else {})}
        source_version = int(data.get("schema_version", 1))
        if source_version not in {1, 2, 3}:
            raise ValueError("不支持的模板版本")
        default_label = TextStyle(font_weight=700)
        sections: list[SectionConfig] = []
        for section_raw in data.get("sections", []):
            section_data = dict(section_raw)
            parsed_fields: list[FieldConfig] = []
            for field_raw in section_data.pop("fields", []):
                field_data = dict(field_raw)
                legacy_style = TextStyle.from_dict(field_data.get("style"))
                field_data["style"] = legacy_style
                field_data["label_style"] = dict(field_data.get("label_style", {}))
                field_data["content_style"] = dict(field_data.get("content_style", {}))
                field_data.pop("default_value", None)  # 兼容撤销前保存的模板与草稿。
                field_data["label_box"] = TextBoxConfig(**field_data.get("label_box", {}))
                field_data["content_box"] = TextBoxConfig(**field_data.get("content_box", {}))
                field_data["label_prefix"] = _prefix(field_data.get("label_prefix"))
                field_data["content_prefix"] = _prefix(field_data.get("content_prefix"))
                field_data["label_override"] = _text_override(field_data.get("label_override"))
                field_data["content_override"] = _text_override(field_data.get("content_override"))
                field_data["row_override"] = _text_override(field_data.get("row_override"))
                field_data["content"] = ContentConfig(**field_data.get("content", {}))
                if source_version < 3:
                    legacy_before = max(0, int(field_data.get("space_before", 0)) + int(field_data.get("y_offset", 0)))
                    legacy_after = max(0, int(field_data.get("space_after", 4)))
                    legacy_x = max(0, int(field_data.get("x_offset", 0)))
                    if legacy_before or legacy_after != 4 or legacy_x:
                        field_data["row_override"].box.update({
                            "space_before": legacy_before,
                            "space_after": legacy_after,
                            "x_offset": legacy_x,
                        })
                field_data["x_offset"] = max(0, int(field_data.get("x_offset", 0)))
                field_data["y_offset"] = 0
                field_data["space_before"] = max(0, int(field_data.get("space_before", 0)))
                field_data["space_after"] = max(0, int(field_data.get("space_after", 4)))
                parsed_fields.append(FieldConfig(**field_data))
            section_data["title_style"] = dict(section_data.get("title_style", {}))
            section_data["title_box"] = TextBoxConfig(**section_data.get("title_box", {}))
            section_data["prefix"] = _prefix(section_data.get("prefix"))
            section_data["title_override"] = _text_override(section_data.get("title_override"))
            section_data["inline_align"] = section_data.get("inline_align", "baseline")
            if section_data["inline_align"] not in {"baseline", "top", "center"}:
                section_data["inline_align"] = "baseline"
            if source_version == 1:
                section_data.setdefault("primary", str(data.get("title") or "技术参数"))
            sections.append(SectionConfig(fields=parsed_fields, **section_data))
        assets = [AssetManifest(**item) for item in data.get("assets", [])]
        legacy_field_defaults = data.get("field_style") or data.get("content_style")
        canvas_data = dict(data.get("canvas", {}))
        canvas_data["divider_style"] = canvas_data.get("divider_style", "solid")
        if canvas_data["divider_style"] not in {"solid", "dashed", "dotted"}:
            canvas_data["divider_style"] = "solid"
        canvas_data["export_format"] = str(canvas_data.get("export_format", "jpg")).lower()
        if canvas_data["export_format"] not in {"jpg", "png"}:
            canvas_data["export_format"] = "jpg"
        canvas_data["page_height"] = max(0, int(canvas_data.get("page_height", 0)))
        canonical = "text_base" in data or "text_defaults" in data
        text_base = _text_base(data.get("text_base"))
        text_defaults = _text_defaults(data.get("text_defaults"))
        # 旧版标题/内容布局值归一化，同时保留新参数项流式布局配置。
        text_defaults.label.content_layout = merge_content_layout(text_defaults.label)
        title_override = _text_override(data.get("title_override"))
        divider_defaults = DividerConfig(
            visible=bool(dict(data.get("divider_defaults", {})).get("visible", True)),
            around_images=bool(dict(data.get("divider_defaults", {})).get("around_images", False)),
            color=str(dict(data.get("divider_defaults", {})).get("color", canvas_data.get("divider_color", "#000000"))),
            width=max(0, int(dict(data.get("divider_defaults", {})).get("width", canvas_data.get("divider_width", 1)))),
            style=str(dict(data.get("divider_defaults", {})).get("style", canvas_data.get("divider_style", "solid"))),
            space_before=max(0, int(dict(data.get("divider_defaults", {})).get("space_before", 29))),
            space_after=max(0, int(dict(data.get("divider_defaults", {})).get("space_after", 30))),
        )
        scope_overrides = {
            str(path): _scope_override(value)
            for path, value in dict(data.get("scope_overrides", {})).items()
            if str(path).strip()
        }
        if not canonical:
            text_defaults.title = TextOverride(
                style=asdict(TextStyle.from_dict(data.get("title_style"), defaults=cls().title_style)),
                prefix=PrefixConfig(),
                box={"space_before": int(data.get("title_space_before", 0)), "space_after": int(data.get("title_space_after", 18))},
            )
            text_defaults.section = TextOverride(
                style=asdict(TextStyle.from_dict(data.get("section_style"), defaults=cls().section_style)),
                prefix=_prefix(data.get("section_prefix")) or PrefixConfig(),
                box={"space_after": cls().section_style.font_size / 2 + 2},
            )
            text_defaults.label = TextOverride(
                style=asdict(TextStyle.from_dict(data.get("label_style"), defaults=default_label)),
                prefix=_prefix(data.get("label_prefix")) or PrefixConfig(mode="shape", shape="dot", gap=3),
                content_layout=merge_content_layout(),
            )
            text_defaults.content = TextOverride(
                style=asdict(TextStyle.from_dict(legacy_field_defaults, defaults=TextStyle())),
                prefix=_prefix(data.get("content_prefix")) or PrefixConfig(),
            )
            for section in sections:
                if section.title_style:
                    section.title_override.style = dict(section.title_style)
                if section.prefix is not None:
                    section.title_override.prefix = section.prefix
                section.title_override.box = _box_override(section.title_box)
                section.title_style = {}
                section.prefix = None
                section.title_box = TextBoxConfig()
                for field_config in section.fields:
                    field_config.label_override.style.update(field_config.label_style)
                    field_config.content_override.style.update(field_config.content_style)
                    if field_config.label_prefix is not None:
                        field_config.label_override.prefix = field_config.label_prefix
                    if field_config.content_prefix is not None:
                        field_config.content_override.prefix = field_config.content_prefix
                    field_config.label_override.box.update(_box_override(field_config.label_box))
                    field_config.content_override.box.update(_box_override(field_config.content_box))
                    field_config.style = TextStyle()
                    field_config.label_style = {}
                    field_config.content_style = {}
                    field_config.label_prefix = None
                    field_config.content_prefix = None
                    field_config.label_box = TextBoxConfig()
                    field_config.content_box = TextBoxConfig()
        return cls(
            schema_version=3,
            title=data.get("title", "技术参数"),
            title_style=TextStyle.from_dict(data.get("title_style"), defaults=cls().title_style),
            section_style=TextStyle.from_dict(data.get("section_style"), defaults=cls().section_style),
            label_style=TextStyle.from_dict(data.get("label_style"), defaults=default_label),
            content_style=TextStyle.from_dict(legacy_field_defaults, defaults=TextStyle()),
            section_prefix=_prefix(data.get("section_prefix")) or PrefixConfig(),
            label_prefix=_prefix(data.get("label_prefix")) or PrefixConfig(mode="shape", shape="dot", gap=3),
            content_prefix=_prefix(data.get("content_prefix")) or PrefixConfig(),
            text_base=text_base,
            text_defaults=text_defaults,
            title_override=title_override,
            title_space_before=int(data.get("title_space_before", 0)),
            title_space_after=int(data.get("title_space_after", 18)),
            canvas=CanvasConfig(**canvas_data),
            divider_defaults=divider_defaults,
            main_png_spacing=MainPngSpacing.from_dict(data.get("main_png_spacing")),
            technical_image_heading=TechnicalImageHeading.from_dict(data.get("technical_image_heading")),
            scope_overrides=scope_overrides,
            sections=sections,
            assets=assets,
            custom_css=str(data.get("custom_css", "")),
            page_class=str(data.get("page_class", "product-detail-page")),
            title_class=str(data.get("title_class", "product-detail-title")),
            section_class=str(data.get("section_class", "product-detail-section")),
            field_class=str(data.get("field_class", "product-detail-field")),
            design=design,
        )


@dataclass(slots=True)
class ImageBand:
    background: str
    upper: tuple[float, float, str] | None
    lower: tuple[float, float, str] | None
    space_before: float
    space_after: float
    include_heading: bool


@dataclass(slots=True)
class ProductRecord:
    row_number: int
    sku: str
    product_name: str
    product_model: str
    status: str
    metadata: dict[str, str]
    sections: dict[str, dict[str, str]]
    values: dict[str, str] = field(default_factory=dict)
    attachments: dict[str, list[str]] = field(default_factory=dict)
    image_field_aliases: dict[str, list[str]] = field(default_factory=dict)
    source_structure: dict[str, bool] = field(default_factory=dict)
    require_complete_parameters: bool = False
    image_bands: dict[str, ImageBand] = field(default_factory=dict)
    image_captions: dict[str, list[str | dict]] = field(default_factory=dict)
    main_png_paths: set[str] = field(default_factory=set)
    main_png_height: int | None = None
    image_display_heights: dict[str, int | None] = field(default_factory=dict)
    device_crop_paths: set[str] = field(default_factory=set)
    protected_body_fields: set[str] = field(default_factory=set)
    positioned_image_anchors: dict[str, str] = field(default_factory=dict)
    text_replacement_rules: list[dict] = field(default_factory=list)
    image_sources: dict[str, str] = field(default_factory=dict)
    display_names: dict[str, str] = field(default_factory=dict)


@dataclass(slots=True)
class LayoutBox:
    kind: str
    key: str
    x: float
    y: float
    width: float
    height: float


@dataclass(slots=True)
class RenderResult:
    width: int
    height: int
    boxes: list[LayoutBox]
    visible_fields: list[str]
    oversize: bool = False


@dataclass(slots=True)
class AuditResult:
    sku: str
    content_complete: bool
    placeholders_hidden: bool
    no_collisions: bool
    within_bounds: bool
    image_valid: bool
    deterministic: bool
    font_available: bool
    html_loaded: bool = True
    screenshot_height_matches: bool = True
    zoom_invariant: bool = True
    visual_content: bool = True
    page_count: int = 1
    oversize_pages: list[int] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    @property
    def passed(self) -> bool:
        return all(
            (
                self.content_complete,
                self.placeholders_hidden,
                self.no_collisions,
                self.within_bounds,
                self.image_valid,
                self.deterministic,
                self.font_available,
                self.html_loaded,
                self.screenshot_height_matches,
                self.zoom_invariant,
                self.visual_content,
            )
        )
