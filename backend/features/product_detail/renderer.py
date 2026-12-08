from __future__ import annotations

import base64
import hashlib
import html
import io
import json
import mimetypes
import re
import sys
from dataclasses import asdict, dataclass, field, replace
from functools import lru_cache
from pathlib import Path
from typing import Any

from PIL import Image
from features.shared.parameter_path import normalize_parameter_path, parse_parameter_path, serialize_parameter_path
from playwright.sync_api import Browser, Page, Playwright, sync_playwright

from .table_value import ParameterTable, parse_table_value

from .models import (
    AssetManifest,
    DividerConfig,
    FieldConfig,
    ImageBand,
    LayoutBox,
    PrefixConfig,
    ProductRecord,
    RenderResult,
    TemplateConfig,
    TextBoxConfig,
    TextOverride,
    TextStyle,
    merge_content_layout,
    merge_divider_config,
    merge_text_config,
)
from .image_note_service import match_image_fields
from .caption_replacements import replacer
from .crop_policy import has_parameter_value
from .image_band_service import rendered_image_only_background, rendered_interface_bands, rendered_technical_background
from .image_caption_service import EMPTY_CAPTIONS, caption_color, caption_kind, caption_text, match_caption_fields
from . import design_style

INVALID_FILENAME = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_RENDER_FONT_ORIGIN = "https://parameter-chart-fonts.invalid"
_BUILTIN_FONTS = (
    ("Noto Sans SC", "NotoSansSC-VF.ttf", "100 900"),
    ("Noto Serif SC", "NotoSerifSC-VF.ttf", "100 900"),
    ("Source Han Sans CN", "SourceHanSansCN-Bold.otf", "700"),
)


def _resource_path(relative: str) -> Path:
    return Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent)) / relative


def ensure_application_font() -> bool:
    return _resource_path("assets/NotoSansSC-VF.ttf").exists()


def builtin_font_file(filename: str) -> Path:
    if filename not in {name for _, name, _ in _BUILTIN_FONTS}:
        raise FileNotFoundError(filename)
    path = _resource_path(f"assets/{filename}")
    if not path.is_file():
        raise FileNotFoundError(filename)
    return path


@lru_cache(maxsize=6)
def _builtin_font_data(path: Path, kind: str) -> str:
    return f"data:font/{kind};base64,{base64.b64encode(path.read_bytes()).decode('ascii')}"


@dataclass(slots=True)
class RenderedPage:
    image: Image.Image
    result: RenderResult
    html: str
    field_order: tuple[tuple[str, str], ...] = ()
    image_heights: dict[str, int] = field(default_factory=dict)


@dataclass(slots=True)
class HtmlDocument:
    html: str
    visible_fields: list[str]
    logical_width: int


def safe_filename(value: str) -> str:
    cleaned = INVALID_FILENAME.sub("_", value).strip().rstrip(".")
    return cleaned or "未命名"


def output_stem(record: ProductRecord) -> str:
    return safe_filename(record.sku) + (f"_{safe_filename(record.product_model)}" if record.product_model else "")


def output_filename(record: ProductRecord, extension: str = "png", page: int | None = None) -> str:
    suffix = f"_{page:02d}" if page is not None else ""
    return f"{output_stem(record)}{suffix}.{extension.lower()}"


def unique_output_path(directory: Path, filename: str) -> Path:
    candidate = directory / filename
    index = 2
    while candidate.exists():
        candidate = directory / f"{Path(filename).stem}_{index}{Path(filename).suffix}"
        index += 1
    return candidate


def _css(value: int | float, scale: int) -> str:
    return f"{float(value) * scale:g}px"


def _align_items(value: str) -> str:
    return {"top": "flex-start", "center": "center", "bottom": "flex-end"}.get(value, "baseline")


def _justify_items(value: str) -> str:
    return {"start": "flex-start", "end": "flex-end"}.get(value, value)


def merged_style(base: TextStyle, overrides: dict[str, Any] | None = None) -> TextStyle:
    data = asdict(base)
    data.update(overrides or {})
    return TextStyle.from_dict(data)


def _style_css(style: TextStyle, scale: int) -> str:
    return (
        f"font-family:{html.escape(style.font_family, quote=True)},'Microsoft YaHei UI',sans-serif;"
        f"font-size:{_css(style.font_size, scale)};color:{html.escape(style.color, quote=True)};"
        f"font-weight:{style.font_weight};letter-spacing:{_css(style.letter_spacing, scale)};"
        f"line-height:{style.line_height:g};text-align:{style.text_align};"
    )


def _box_css(box: TextBoxConfig, scale: int) -> str:
    width = f"width:{_css(box.width, scale)};max-width:100%;" if box.width > 0 else ""
    min_height = f"min-height:{_css(box.min_height, scale)};" if box.min_height > 0 else ""
    return (
        width + min_height
        + f"margin-left:{_css(max(0, box.x_offset), scale)};"
        + f"margin-top:{_css(max(0, box.space_before), scale)};"
        + f"margin-bottom:{_css(box.space_after, scale)};"
    )


def _box_overrides(box: TextBoxConfig) -> dict[str, Any]:
    return {key: value for key, value in asdict(box).items() if value != 0}


def _prefix_markup(prefix: PrefixConfig, scale: int, style: dict | None = None) -> str:
    explicit = design_style.PREFIX.keys() & (style or {}).keys()
    if explicit:
        mode = style.get("prefix_mode")
        prefix = replace(
            prefix,
            mode=mode if mode in {"none", "text"} else "shape" if mode is not None else prefix.mode,
            shape=mode if mode in {"dot", "square", "dash"} else prefix.shape,
            text=style.get("prefix_text", prefix.text or "·"),
            gap=style.get("prefix_gap", prefix.gap),
        )
    if prefix.mode == "none":
        return ""
    if prefix.mode == "text":
        value = prefix.text
    else:
        value = {"dot": "•", "square": "▪", "dash": "—"}.get(prefix.shape, "•")
    if explicit and not value:
        return ""
    css = _style_css(prefix.style, scale) + f"margin-right:{_css(prefix.gap, scale)};flex:0 0 auto;"
    if explicit:
        css += f"display:inline-block !important;margin-right:{_css(prefix.gap, scale)} !important;"
    return f'<span class="text-prefix prefix-{html.escape(prefix.mode, quote=True)}" style="{css}">{html.escape(value)}</span>'


def _field_value(record: ProductRecord, field: FieldConfig) -> str:
    if field.key in record.values:
        raw = record.values[field.key]
        try:
            return field.value_template.format(value=raw)
        except (KeyError, ValueError):
            return raw
    section, name = field.key.split(".", 1)
    raw = record.sections.get(section, {}).get(name, "")
    if not raw:
        return ""
    try:
        return field.value_template.format(value=raw)
    except (KeyError, ValueError):
        return raw


def _data_url(asset: AssetManifest) -> str:
    if not asset.data:
        return ""
    return f"data:{html.escape(asset.mime_type, quote=True)};base64,{asset.data}"


def _file_data_url(path: str) -> str:
    source = Path(path)
    if not source.is_file():
        raise ValueError(f"记录附件不存在：{source}")
    mime_type = mimetypes.guess_type(source.name)[0] or "image/png"
    return f"data:{mime_type};base64,{base64.b64encode(source.read_bytes()).decode('ascii')}"


def image_layout_key(path: str) -> str:
    return hashlib.sha256(path.encode("utf-8")).hexdigest()


def _record_images(paths: list[str], anchor: str, *, width: int, left: int, scale: int, field: bool = False,
                   alt: str | None = None, captions: dict[str, list[str | dict]] | None = None, caption_css: str = "",
                   main_png_paths: set[str] | None = None, main_png_height: int | None = None,
                   display_heights: dict[str, int | None] | None = None,
                   device_crop_paths: set[str] | None = None, image_sources: dict[str, str] | None = None,
                   design: TemplateConfig | None = None, context: tuple[str, str] = ("all", "any")) -> str:
    if not paths:
        return ""
    key = html.escape(anchor, quote=True)
    style = f"width:{_css(width, scale)};max-width:none;margin-left:-{_css(left, scale)};margin-right:0;flex:0 0 auto;grid-column:1/-1;justify-self:start;"
    captions = captions or {}
    main_png_paths = main_png_paths or set()
    device_crop_paths = device_crop_paths or set()
    image_sources = image_sources or {}
    display_heights = display_heights or {}
    image_style = "width:100%;height:auto;object-fit:contain;display:block"
    caption_line_css = ""
    device_spacing = ""
    device_data = ('data-design-device-spacing="true" '
                   if any(path in main_png_paths or path in device_crop_paths for path in paths) else "")
    if design:
        image_design = design_style.style_for(design, "image", anchor, *context)
        style += design_style.css(image_design, scale)
        device_spacing = design_style.css(image_design, scale, names={
            "device_space_before": "padding-top", "device_space_after": "padding-bottom",
        })
        caption_style = design_style.style_for(design, "caption", anchor, *context)
        caption_css += design_style.css(caption_style, scale, names={
            **design_style.CSS_NAMES, "space_before": "padding-top", "space_after": "padding-bottom", "vertical_gap": "row-gap",
        })
        caption_line_css = design_style.css(caption_style, scale, names={"color": "color"})

    def image_geometry(path: str) -> str:
        height = display_heights.get(path, main_png_height)
        if path in main_png_paths:
            style = ("width:auto;max-width:100%;height:auto;max-height:var(--pdg-main-png-height,none);object-fit:contain;display:block;"
                     "box-sizing:content-box;margin-inline:auto")
            return style if height is None else style + f";--pdg-main-png-height:{_css(height, scale)}"
        if path in device_crop_paths and height is not None:
            return f"width:auto;max-width:100%;height:{_css(height, scale)};object-fit:contain;display:block;margin-inline:auto"
        if display_heights.get(path) is not None:
            return f"{image_style};max-height:{_css(height, scale)}"
        return image_style

    return (f'<div class="record-field-images pdg-full-row-field" data-image-anchor="{key}" '
            f'data-design-content="{context[0]}" data-design-position="{context[1]}" '
            f'{device_data}'
            f'data-layout-kind="{"field" if field else "record-image"}" data-layout-key="{key}" style="{style}">') + "".join(
        f'<img class="field-image record-field-image'
        f'{" pdg-main-png" if path in main_png_paths else " pdg-device-crop" if path in device_crop_paths else ""}" '
        f'src="{_file_data_url(image_sources.get(path, path))}" alt="{html.escape(alt if alt is not None else anchor, quote=True)}" '
        f'data-image-layout-key="{image_layout_key(path)}" style="{image_geometry(path)};'
        f'{device_spacing if path in main_png_paths or path in device_crop_paths else ""}">'
        + (f'<div class="pdg-image-captions" style="{caption_css}">'
           + "".join(f'<div class="pdg-image-caption" data-caption-type="{caption_kind(line)}" '
                     f'style="color:{caption_color(line)};{caption_line_css}">{html.escape(caption_text(line))}</div>'
                     for line in captions[path])
           + '</div>' if captions.get(path) else "")
        for path in paths
    ) + '</div>'


def _divider_markup(divider: DividerConfig, scale: int, *, kind: str = "divider", key: str = "",
                    band_insets: tuple[int, int] | None = None, priority: bool = False) -> str:
    if not divider.visible or divider.width <= 0:
        return ""
    geometry = ""
    if band_insets is None or kind != "band-divider":
        geometry = (f"margin-top:{_css(divider.space_before, scale)};"
                    f"margin-bottom:{_css(divider.space_after, scale)};")
    if band_insets is not None:
        left, right = band_insets
        geometry += (f"margin-left:{_css(left, scale)};"
                     f"width:calc(100% - {_css(left + right, scale)});")
    css = (f'{geometry}height:{_css(divider.width, scale)};'
           f'border-top:{_css(divider.width, scale)} {divider.style} {html.escape(divider.color)};')
    if priority:
        css = css.replace(";", " !important;")
    return (
        f'<div class="divider" aria-hidden="true" data-layout-kind="{kind}" '
        f'data-layout-key="{html.escape(key, quote=True)}" style="{css}"></div>'
    )


def _heading_and_images(heading: str, paths: list[str], anchor: str, band: ImageBand | None,
                        *, width: int, left: int, line_insets: tuple[int, int], scale: int, captions: dict[str, list[str | dict]], caption_css: str,
                        main_png_paths: set[str], main_png_height: int | None, divider: DividerConfig,
                        device_crop_paths: set[str],
                        use_heading_divider: bool = False, use_group_divider: bool = False,
                        image_divider_insets: tuple[int, int] | None = None,
                        image_sources: dict[str, str] | None = None,
                        display_heights: dict[str, int | None] | None = None,
                        design: TemplateConfig | None = None, context: tuple[str, str] = ("all", "any"),
                        divider_placement: str | None = None, divider_priority: bool = False) -> str:
    images = _record_images(paths, anchor, width=width, left=0 if band else left, scale=scale,
                            captions=captions, caption_css=caption_css, main_png_paths=main_png_paths,
                            main_png_height=main_png_height, device_crop_paths=device_crop_paths, image_sources=image_sources,
                            display_heights=display_heights, design=design, context=context)
    if not band:
        if image_divider_insets is not None and divider.around_images and divider.visible and divider.width > 0:
            upper = _divider_markup(replace(divider, space_before=0), scale, kind="image-divider-top",
                                    key=anchor, band_insets=image_divider_insets, priority=True)
            lower = _divider_markup(replace(divider, space_after=0), scale, kind="image-divider-bottom",
                                    key=anchor, band_insets=image_divider_insets, priority=True)
            return heading + upper + images + lower
        return heading + images

    include_heading = band.include_heading or use_heading_divider
    inset = f'<div style="padding-left:{_css(left, scale)}">{heading}</div>' if heading and include_heading else ""
    # 共用标题间分隔线时，它的上边距折叠到色带外，下边距仍在色带内。
    inner_top = 0 if use_heading_divider else round(width * band.space_before)
    upper_kind = "heading-divider" if use_heading_divider else "band-divider"
    lower_kind = "divider" if use_group_divider else "band-divider"
    # 分隔线之后的留白在色带外，底色到下边线为止。
    gap_after = divider.space_after if not use_group_divider and divider.visible and divider.width > 0 else 0
    return (("" if include_heading else heading)
            + f'<div class="pdg-image-band" data-band-anchor="{html.escape(anchor, quote=True)}" '
              f'style="width:{_css(width, scale)};margin-left:-{_css(left, scale)};flex:0 0 auto;grid-column:1/-1;justify-self:start;'
              f'margin-bottom:{_css(gap_after, scale)};background:{band.background}">'
            + ("" if divider_placement == "after" else _divider_markup(
                divider, scale, kind=upper_kind, key=anchor, band_insets=line_insets, priority=divider_priority))
            + f'<div style="padding-top:{_css(inner_top, scale)};'
              f'padding-bottom:{_css(round(width * band.space_after), scale)}">{inset}{images}</div>'
            + ("" if divider_placement == "after" else _divider_markup(
                divider, scale, kind=lower_kind, key=anchor, band_insets=line_insets, priority=divider_priority)) + '</div>')


def _caption_css(template: TemplateConfig, scale: int, *overrides: TextOverride, box_priority: bool = False) -> str:
    rules = (template.text_defaults.caption, *overrides)
    config = merge_text_config(template.text_base, *rules)
    gap = merge_content_layout(*rules)["vertical_gap"]
    box_css = f'padding-top:{_css(config.box.space_before, scale)};padding-bottom:{_css(config.box.space_after, scale)};'
    if box_priority:
        box_css = box_css.replace(";", " !important;")
    return _style_css(config.style, scale) + box_css + f'row-gap:{_css(gap, scale)};'


def _table_markup(table: ParameterTable) -> str:
    columns = table.columns

    def markup_row(index: int) -> str:
        tag = "th" if index == 0 else "td"
        cells = []
        for cell in table.rows[index]:
            attributes = ' scope="col"' if tag == "th" and cell.rowspan == 1 and cell.colspan == 1 else ""
            if cell.rowspan > 1:
                attributes += f' rowspan="{cell.rowspan}"'
            if cell.colspan > 1:
                attributes += f' colspan="{cell.colspan}"'
                if cell.colspan == columns and cell.rowspan == 1 and cell.text.strip():
                    attributes += ' class="pdg-table-group-heading"'
            cells.append(f"<{tag}{attributes}>{html.escape(cell.text)}</{tag}>")
        return "<tr>" + "".join(cells) + "</tr>"

    # HTML row spans are limited to a row group.
    if any(cell.rowspan > 1 for cell in table.rows[0]):
        head, body_start = "", 0
    else:
        head, body_start = f"<thead>{markup_row(0)}</thead>", 1
    body = "".join(markup_row(index) for index in range(body_start, len(table.rows)))
    density = " pdg-wide-table" if columns >= 7 else ""
    return f'<table class="pdg-value-table{density}"><colgroup>{"<col>" * columns}</colgroup>{head}<tbody>{body}</tbody></table>'


_TABLE_LAYOUT_SCRIPT = r"""
function compactTableColumns(table, columns, widths, minimum, fullWidths, available) {
  const setWidths = candidate => columns.forEach((column, index) => {
    column.style.width = `${candidate[index] / available * 100}%`;
  });
  setWidths(widths);
  const cells = Array.from(table.rows).flatMap(row => Array.from(row.cells)).filter(cell => cell.textContent.trim());
  const range = document.createRange();
  const countLines = () => cells.reduce((total, cell) => {
    const tops = new Set();
    for (const node of cell.childNodes) {
      if (node.nodeType !== Node.TEXT_NODE) continue;
      range.selectNodeContents(node);
      for (const rect of range.getClientRects()) tops.add(rect.top);
    }
    return total + tops.size;
  }, 0);
  let bestHeight = table.getBoundingClientRect().height;
  let bestLines = countLines();
  // Bound the number of browser layouts for wide tables and repeated pagination.
  for (let round = 0; round < 3; round++) {
    let next = widths;
    const donors = widths.map((width, index) => ({index, spare: width - minimum[index]}))
      .filter(donor => donor.spare >= 1).sort((left, right) => right.spare - left.spare).slice(0, 3);
    for (const [receiver, width] of widths.entries()) {
      for (const donor of donors) {
        if (donor.index === receiver) continue;
        const gains = fullWidths[receiver].filter(target => target > width && target <= width + donor.spare)
          .slice(0, 4).map(target => target - width);
        gains.push(donor.spare / 4, donor.spare / 2, donor.spare);
        for (const gain of new Set(gains)) {
          if (gain < 1) continue;
          const candidate = widths.slice();
          candidate[receiver] += gain;
          candidate[donor.index] -= gain;
          setWidths(candidate);
          const height = table.getBoundingClientRect().height;
          if (height > bestHeight + .25) continue;
          const lines = countLines();
          if (height < bestHeight - .25 || lines < bestLines) {
            bestHeight = height;
            bestLines = lines;
            next = candidate;
          }
        }
      }
    }
    if (next === widths) break;
    widths = next;
  }
  setWidths(widths);
}

function fitParameterTables(host) {
  const measure = document.createElement('canvas').getContext('2d');
  for (const table of host.querySelectorAll('.pdg-value-table')) {
    table.classList.remove('pdg-tight-table');
    const columns = Array.from(table.querySelectorAll(':scope > colgroup > col'));
    const count = columns.length;
    const available = table.getBoundingClientRect().width - 1;
    if (!count || available <= 0) continue;

    const samples = columns.map(() => []);
    const occupiedUntil = columns.map(() => 0);
    let headerRow = true;
    for (const [rowIndex, row] of Array.from(table.rows).entries()) {
      let column = 0;
      for (const cell of row.cells) {
        while (occupiedUntil[column] > rowIndex) column++;
        const end = column + cell.colSpan;
        occupiedUntil.fill(rowIndex + cell.rowSpan, column, end);
        cell.classList.remove('pdg-table-nowrap');
        const value = cell.textContent.trim();
        if (cell.colSpan === 1 && value) {
          const style = getComputedStyle(cell);
          const em = parseFloat(style.fontSize);
          measure.font = `${style.fontStyle} ${style.fontWeight} ${style.fontSize} ${style.fontFamily}`;
          const lines = value.split('\n');
          const width = Math.ceil(Math.max(...lines.map(line => measure.measureText(line).width)));
          const short = lines.length === 1 && width <= em * (headerRow ? 8 : 5);
          // Keep short list items together without letting the whole list set the column width.
          const parts = !short && lines.length === 1 ? value.split(/(?<=[，、,])(?!\d)/) : [];
          const listWidth = parts.length > 1 ? Math.ceil(Math.max(...parts.map(part => measure.measureText(part).width))) : 0;
          const list = listWidth > 0 && listWidth <= 5 * em;
          if (list && !cell.classList.contains('pdg-table-short-list')) {
            cell.replaceChildren(...parts.flatMap((part, index) => index ? [document.createElement('wbr'), part] : [part]));
            cell.classList.add('pdg-table-short-list');
          }
          samples[column].push({cell, em, width, short, listWidth: list ? listWidth : 0,
            padding: parseFloat(style.paddingInlineStart) + parseFloat(style.paddingInlineEnd)});
        }
        column = end;
      }
      // Full-width group titles should not determine the widths of individual columns.
      if (row.cells.length !== 1 || row.cells[0].colSpan !== count) headerRow = false;
    }

    const defaultPadding = parseFloat(getComputedStyle(table.rows[0].cells[0]).paddingInlineStart) * 2;
    const inset = samples.map(values => (values[0]?.padding ?? defaultPadding) + 1);
    const minimum = samples.map((values, index) => inset[index] + Math.max(0, ...values.map(
      value => value.short ? value.width : value.listWidth || Math.min(value.width, 2 * value.em))));
    const preferred = samples.map((values, index) => {
      const widths = values.map(value => value.width).sort((left, right) => left - right);
      return Math.max(minimum[index], inset[index] + (widths[Math.floor((widths.length - 1) * .75)] ?? 0));
    });
    const sum = values => values.reduce((total, value) => total + value, 0);
    if (sum(minimum) > available) {
      table.classList.add('pdg-tight-table');
      const compactPadding = parseFloat(getComputedStyle(table.rows[0].cells[0]).paddingInlineStart) * 2;
      for (const [index, values] of samples.entries()) {
        const style = values.length ? getComputedStyle(values[0].cell) : null;
        const compactInset = (style ? parseFloat(style.paddingInlineStart) + parseFloat(style.paddingInlineEnd) : compactPadding) + 1;
        minimum[index] -= inset[index] - compactInset;
        preferred[index] -= inset[index] - compactInset;
        inset[index] = compactInset;
      }
    }

    const base = sum(minimum);
    const demand = preferred.map((width, index) => width - minimum[index]);
    const extra = sum(demand);
    const widths = minimum.map((width, index) => base > available || !extra
        ? available * minimum[index] / base
        : width + (available - base) * demand[index] / extra);
    for (const [index, values] of samples.entries()) {
      const width = widths[index];
      for (const value of values) {
        value.cell.classList.toggle('pdg-table-nowrap', value.short && value.width + inset[index] <= width + .25);
      }
    }
    if (base <= available && count > 1) {
      const fullWidths = samples.map((values, index) => Array.from(new Set(values.map(
        value => value.width + inset[index] + 1))).sort((left, right) => left - right));
      compactTableColumns(table, columns, widths, minimum, fullWidths, available);
    } else {
      columns.forEach((column, index) => { column.style.width = `${widths[index] / available * 100}%`; });
    }
  }
}
"""


def displayed_attachments(record: ProductRecord, template: TemplateConfig) -> dict[str, list[str]]:
    anchors = {path for section in template.sections if section.visible
               for path in [serialize_parameter_path((section.primary or template.title,)),
                            serialize_parameter_path((section.primary or template.title, section.title)),
                            *(field.key for field in section.fields if field.visible)]}
    result: dict[str, list[str]] = {}
    for path, images in record.attachments.items():
        if path in anchors:
            result.setdefault(record.positioned_image_anchors.get(path, path), []).extend(images)
    return result


def _field_content(template, field):
    style = design_style.style_for(template, "content", field.key)
    mode = style.get("value_mode", field.content.mode)
    asset_id = style.get("asset_id", field.content.asset_id)
    return style, asset_id, mode == "image" and bool(asset_id)


class HtmlTemplateRenderer:
    """业务模板唯一渲染真源：浏览器预览和 PNG 导出都使用此 HTML。"""

    def build(self, record: ProductRecord, template: TemplateConfig, *, scale: int = 1,
              embed_builtin_fonts: bool = True, use_browser_fonts: bool = False,
              asset_font_token: str | None = None, cached_image_ocr: bool = False) -> HtmlDocument:
        scale = max(1, scale)
        canvas = design_style.canvas_for(template)
        canvas_design = design_style.style_for(template, "canvas")
        fixed_background = canvas_design.get("background_mode") == "fixed"
        content_width = max(80, canvas.width - canvas.margin_left - canvas.margin_right) * scale
        spacing = template.main_png_spacing
        assets = {item.id: item for item in template.assets}
        visible_fields: list[str] = []
        sections: list[str] = []
        hidden_evidence: list[str] = []
        rendered_primaries: set[str] = set()
        previous_divider_markup = ""
        displayed_images = displayed_attachments(record, template)
        image_only_backgrounds = {}
        for primary in {section.primary or template.title for section in template.sections if section.visible}:
            primary_sections = [section for section in template.sections
                                if section.visible and (section.primary or template.title) == primary]
            if primary == "技术参数" or any(section.fields for section in primary_sections):
                continue
            paths = [path for anchor, images in displayed_images.items()
                     if parse_parameter_path(anchor)[0] == primary for path in images]
            color = rendered_image_only_background(paths, record.main_png_paths)
            if color and not fixed_background:
                image_only_backgrounds[primary] = color
        interface_bands = rendered_interface_bands(displayed_images)
        interface_colors = {band.background for band in interface_bands.values()}
        interface_background = next(iter(interface_colors)) if len(interface_colors) == 1 and not fixed_background else None
        image_bands = {anchor: band for anchor, band in record.image_bands.items()
                       if not (interface_background and parse_parameter_path(anchor)[0] == "接口说明")}
        if fixed_background:
            image_bands = {anchor: replace(band, background=canvas.background) for anchor, band in image_bands.items()}
        technical_background = None if fixed_background else rendered_technical_background(
            displayed_images.get("技术参数", []), record.main_png_paths)
        page_background = html.escape(technical_background or canvas.background)
        image_fields = match_image_fields(record.values, displayed_images, record.image_field_aliases,
                                          cached_only=cached_image_ocr)
        captions = {path: [line for line in lines if caption_text(line).strip() not in EMPTY_CAPTIONS]
                    for path, lines in record.image_captions.items()}
        image_fields.update(match_caption_fields(record.values, displayed_images, captions, record.image_field_aliases))
        for path in record.protected_body_fields:
            image_fields.pop(path, None)
        image_render = dict(width=canvas.width, scale=scale, captions=captions,
                            main_png_paths=record.main_png_paths, main_png_height=record.main_png_height,
                            device_crop_paths=record.device_crop_paths, image_sources=record.image_sources,
                            display_heights=record.image_display_heights, design=template)
        line_insets = (canvas.margin_left, canvas.margin_right)
        seen_technical_text = False
        seen_text_primaries: set[str] = set()
        replace_secondary = replacer(record.text_replacement_rules, "secondary")
        positioned_primary_titles: set[str] = set()
        text_primaries = {section.primary or template.title for section in template.sections
                          if section.visible and any(field.visible and field.key not in record.positioned_image_anchors
                                                     for field in section.fields)}

        def primary_title(primary, config, first_image_gap=None):
            key = html.escape(primary, quote=True)
            title = html.escape(record.display_names.get(serialize_parameter_path((primary,)), primary), quote=True)
            title_design = design_style.style_for(template, "title", serialize_parameter_path((primary,)))
            override = design_style.css(title_design, scale)
            if first_image_gap is not None:
                override += f"margin-bottom:{_css(first_image_gap, scale)} !important;"
            return (
                f'<h1 class="{html.escape(template.title_class, quote=True)}" data-layout-kind="title" '
                f'data-layout-key="{key}" data-original-title="{title}" '
                f'style="{_style_css(config.style, scale)}{_box_css(config.box, scale)}{override}">'
                f'{_prefix_markup(config.prefix, scale, title_design)}<span>{title}</span></h1>'
            )

        for section in sorted((item for item in template.sections if item.visible), key=lambda item: item.order):
            primary = section.primary or template.title
            primary_scope = template.scope_overrides.get(primary)
            section_scope = template.scope_overrides.get(section.key)
            primary_title_override = primary_scope.title if primary_scope else TextOverride()
            scoped_section_override = primary_scope.section if primary_scope else TextOverride()
            exact_section_override = section_scope.section if section_scope else TextOverride()
            section_flow_layout = merge_content_layout(
                template.text_defaults.label,
                template.text_defaults.row,
                primary_scope.row if primary_scope else TextOverride(),
                section_scope.row if section_scope else TextOverride(),
            )
            section_anchor = serialize_parameter_path((primary, section.title))
            section_row_design = design_style.style_for(template, "row", section_anchor)
            section_flow_layout = design_style.row_layout(section_flow_layout, section_row_design)
            section_flow_css = design_style.css(section_row_design, scale, names={"horizontal_gap": "column-gap"})
            if "max_per_row" in section_row_design:
                section_flow_css += f'grid-template-columns:repeat({int(section_flow_layout["max_per_row"])},minmax(0,1fr)) !important;'
            fields_layout_class = "pdg-fields pdg-fields-flow"
            if section_flow_layout["compact"]:
                fields_layout_class += " pdg-fields-grid"
            field_rows: list[str] = []
            has_text_fields = False
            image_left = canvas.margin_left + max(0, section.x_offset)
            primary_anchor = serialize_parameter_path((primary,))
            section_images = record.attachments.get(section_anchor, [])
            primary_images = record.attachments.get(primary_anchor, []) if primary not in rendered_primaries else []
            fields = sorted((item for item in section.fields if item.visible), key=lambda item: item.order)
            contents = {item.key: _field_content(template, item) for item in fields if item.key not in record.positioned_image_anchors}
            display_text = any(has_parameter_value(_field_value(record, item)) and
                               not contents[item.key][2] and item.key not in image_fields
                               for item in fields if item.key not in record.positioned_image_anchors)
            has_images = bool(section_images or any(record.attachments.get(item.key) or
                              contents.get(item.key, ({}, "", False))[2] for item in fields))
            if display_text:
                seen_text_primaries.add(primary)
            content_kind = ("mixed" if display_text else "image") if has_images else "text"
            design_context = (content_kind, "after" if primary in seen_text_primaries else "before")
            for field in fields:
                if field.key in record.positioned_image_anchors:
                    original_anchor = record.positioned_image_anchors[field.key]
                    anchor_parts = parse_parameter_path(original_anchor)
                    image_primary_scope = template.scope_overrides.get(anchor_parts[0])
                    image_section_scope = template.scope_overrides.get(serialize_parameter_path(anchor_parts[:2])) if len(anchor_parts) > 1 else None
                    image_divider = merge_divider_config(
                        template.divider_defaults,
                        image_primary_scope.divider if image_primary_scope else None,
                        image_section_scope.divider if image_section_scope else None,
                    )
                    band = image_bands.get(original_anchor)
                    if anchor_parts[0] in image_only_backgrounds or (original_anchor == "技术参数" and technical_background):
                        band = None
                    heading = rule = ""
                    if (len(anchor_parts) == 1 and original_anchor != primary and original_anchor not in text_primaries
                            and not record.attachments.get(original_anchor)
                            and original_anchor not in positioned_primary_titles):
                        config = merge_text_config(template.text_base, template.text_defaults.title, template.title_override,
                                                   image_primary_scope.title if image_primary_scope else TextOverride())
                        config.box.space_after = 0
                        heading = primary_title(original_anchor, config)
                        rule = _divider_markup(image_divider, scale, kind="primary-divider", key=original_anchor)
                        positioned_primary_titles.add(original_anchor)
                    markup = _heading_and_images(
                        heading, record.attachments.get(field.key, []), original_anchor, band,
                        left=image_left, line_insets=line_insets, divider=image_divider,
                        caption_css=_caption_css(template, scale,
                            image_primary_scope.caption if image_primary_scope else TextOverride(),
                            image_section_scope.caption if image_section_scope else TextOverride()),
                        context=design_context, **image_render)
                    if heading:
                        markup = ('<div style="width:100%;grid-column:1/-1;flex:0 0 100%">'
                                  f'{rule}{markup}</div>')
                    field_rows.append(markup)
                    continue
                value = _field_value(record, field)
                record_images = record.attachments.get(field.key, [])
                is_record_image = bool(record_images)
                value_style, asset_id, is_image = contents[field.key]
                table = None if is_image or not value else parse_table_value(value, field_path=field.key)
                if not value and not is_image and not is_record_image:
                    continue
                if is_image and (asset_id not in assets or assets[asset_id].kind != "image"):
                    raise ValueError(f"字段 {field.key} 引用的图片素材不存在")
                has_text_fields |= has_parameter_value(value) and not is_image
                visible_fields.append(field.key)
                note_evidence = image_fields.get(field.key) if not is_image and value == record.values.get(field.key) else None
                if note_evidence:
                    hidden_evidence.append(
                        f'<span hidden data-image-covered-field="{html.escape(field.key, quote=True)}" '
                        f'data-image-note-evidence="{html.escape(json.dumps(note_evidence, ensure_ascii=False), quote=True)}"></span>'
                    )
                    if is_record_image:
                        field_rows.append(_record_images(record_images, field.key, width=canvas.width, left=image_left, scale=scale, field=True, image_sources=record.image_sources, design=template, context=design_context))
                    continue
                if is_record_image and not value:
                    field_rows.append(_record_images(record_images, field.key, width=canvas.width, left=image_left, scale=scale, field=True, alt=field.label, image_sources=record.image_sources, design=template, context=design_context))
                    continue
                legacy_label = TextOverride(style=dict(field.label_style), prefix=field.label_prefix, box=_box_overrides(field.label_box))
                label_config = merge_text_config(
                    template.text_base,
                    template.text_defaults.label,
                    primary_scope.label if primary_scope else TextOverride(),
                    section_scope.label if section_scope else TextOverride(),
                    legacy_label,
                    field.label_override,
                )
                row_config = merge_text_config(
                    template.text_base,
                    template.text_defaults.row,
                    primary_scope.row if primary_scope else TextOverride(),
                    section_scope.row if section_scope else TextOverride(),
                    field.row_override,
                )
                content_layout = merge_content_layout(
                    template.text_defaults.label,
                    template.text_defaults.row,
                    primary_scope.row if primary_scope else TextOverride(),
                    section_scope.row if section_scope else TextOverride(),
                    field.row_override,
                )
                row_design = design_style.style_for(template, "row", field.key)
                content_layout = design_style.row_layout(content_layout, row_design)
                # 旧模板字段 style 是内容样式来源；新 content_style 覆盖其上。
                legacy_overrides = asdict(field.style) if field.style != TextStyle() else {}
                legacy_content = TextOverride(
                    style={**legacy_overrides, **field.content_style},
                    prefix=field.content_prefix,
                    box=_box_overrides(field.content_box),
                )
                content_config = merge_text_config(
                    template.text_base,
                    template.text_defaults.content,
                    primary_scope.content if primary_scope else TextOverride(),
                    section_scope.content if section_scope else TextOverride(),
                    legacy_content,
                    field.content_override,
                )
                label_box = label_config.box
                if not label_box.width and field.label_width:
                    label_box = TextBoxConfig(
                        width=field.label_width,
                        min_height=label_box.min_height,
                        x_offset=label_box.x_offset,
                        y_offset=label_box.y_offset,
                        space_before=label_box.space_before,
                        space_after=label_box.space_after,
                    )
                display_label = record.display_names.get(field.key, field.label)
                label_text = "".join(display_label.split())
                label_text_class = "field-label-title"
                if len(label_text) <= 4 and not (label_text.isascii() and label_text.isalpha()):
                    label_text_class += " field-label-title-four"
                    label_markup = "".join(f"<span>{html.escape(character)}</span>" for character in label_text)
                else:
                    label_markup = html.escape(display_label)
                label_design = design_style.style_for(template, "label", field.key)
                label = (
                    f'<div class="field-label" data-layout-kind="label" data-layout-key="{html.escape(field.key, quote=True)}" '
                    f'style="{_style_css(label_config.style, scale)}{_box_css(label_box, scale)}'
                    f'{design_style.css(label_design, scale)}">'
                    f'{_prefix_markup(label_config.prefix, scale, label_design)}'
                    f'<span class="{label_text_class}">{label_markup}</span><span>：</span></div>'
                )
                section_value = record.source_structure.get(field.key) is False
                if section_value:
                    label = ""
                if is_image:
                    asset = assets[asset_id]
                    image_width = value_style.get("image_width", field.content.image_width)
                    image_style = (
                        f"width:{_css(image_width, scale)};max-width:100%;height:auto;object-fit:contain;"
                        f"margin-left:{_css(field.content.x_offset, scale)};margin-top:{_css(field.content.y_offset, scale)};"
                    )
                    if "image_width" in value_style:
                        image_style += f"width:{_css(image_width, scale)} !important;"
                    content = (
                        f'{_prefix_markup(content_config.prefix, scale)}<img class="field-image" '
                        f'data-asset-id="{html.escape(asset.id, quote=True)}" src="{_data_url(asset)}" '
                        f'alt="{html.escape(field.label)}" style="{image_style}">'
                    )
                elif table is not None:
                    content = _table_markup(table)
                    table_override = design_style.css(value_style, scale, names={key: design_style.CSS_NAMES[key]
                        for key in design_style.TEXT})
                    if table_override:
                        content = content.replace("<table ", f'<table style="{table_override}" ', 1)
                else:
                    separator = " " if value_style.get("wrap") == "single" else "<br>"
                    content = _prefix_markup(content_config.prefix, scale, value_style) + f'<span>{html.escape(value).replace(chr(10), separator)}</span>'
                wrap = value_style.get("wrap") if not is_image and table is None else None
                wrap_style = {"auto": "white-space:normal !important;overflow-wrap:anywhere !important;",
                              "single": "white-space:nowrap !important;overflow:hidden !important;text-overflow:ellipsis !important;"}.get(wrap, "")
                if wrap:
                    content = content.replace("<span>", f'<span style="display:block;min-width:0;{wrap_style}">', 1)
                content_node = (
                    f'<div class="field-content" data-layout-kind="content" data-layout-key="{html.escape(field.key, quote=True)}" '
                    f'data-design-value-mode="{ "image" if is_image else "table" if table is not None else "text"}" '
                    f'style="{_style_css(content_config.style, scale)}{_box_css(content_config.box, scale)}'
                    f'{design_style.css(value_style, scale)}{wrap_style}">{content}</div>'
                )
                row_box = TextBoxConfig(
                    width=row_config.box.width,
                    min_height=max(0, row_config.box.min_height),
                    x_offset=max(0, row_config.box.x_offset),
                    space_before=max(0, row_config.box.space_before),
                    space_after=max(row_config.box.space_after, int(content_layout["vertical_gap"])),
                )
                row_style = (
                    f"{_box_css(row_box, scale)}"
                    f"{design_style.css(row_design, scale)}"
                    f"--item-horizontal-gap:{_css(content_layout['horizontal_gap'], scale)};"
                    f"--content-gap:{_css(content_layout['gap'], scale)};"
                    f"--content-align:{_align_items(content_layout['align'])};"
                )
                row_style += design_style.css(row_design, scale, names={"gap": "column-gap"})
                if "vertical_gap" in row_design and "space_after" not in row_design:
                    row_style += f"margin-bottom:{_css(row_design['vertical_gap'], scale)} !important;"
                if "align" in row_design:
                    row_style += f"align-items:{_align_items(content_layout['align'])} !important;"
                flow_class = "pdg-full-row-field" if is_record_image or section_value else "pdg-compact-field" if content_layout["compact"] and table is None else "pdg-full-row-field"
                if section_value:
                    flow_class += " pdg-section-value"
                if table is not None:
                    flow_class += " pdg-table-field"
                field_rows.append(
                    f'<div class="{html.escape(template.field_class, quote=True)} pdg-inline-field {flow_class}" data-layout-kind="field" '
                    f'data-layout-key="{html.escape(field.key, quote=True)}" data-content-layout="pdg-inline-field" '
                    f'data-compact="{str(content_layout["compact"]).lower()}" '
                    f'data-design-vertical-gap="{content_layout["vertical_gap"]}" '
                    f'style="{row_style}">{label}{content_node}</div>'
                )
                if is_record_image and value:
                    field_rows.append(_record_images(record_images, field.key, width=canvas.width, left=image_left, scale=scale, image_sources=record.image_sources, design=template, context=design_context))
            if primary == "技术参数":
                seen_technical_text |= has_text_fields
            technical_image_section = (primary == "技术参数" and section.title != primary
                                       and bool(section_images) and not seen_technical_text)
            image_heading = template.technical_image_heading
            if not field_rows and not section_images and not primary_images:
                continue
            legacy_section = TextOverride(style=dict(section.title_style), prefix=section.prefix, box=_box_overrides(section.title_box))
            section_config = merge_text_config(
                template.text_base,
                template.text_defaults.section,
                scoped_section_override,
                legacy_section,
                section.title_override,
                exact_section_override,
            )
            if section_images:
                section_config.box.space_after = 0
            heading_geometry = ""
            if technical_image_section:
                inset = min(image_heading.inset, max(0, (canvas.width - 80) // 2))
                section_config = merge_text_config(template.text_base, TextOverride(
                    style={"font_family": image_heading.font_family, "font_size": image_heading.font_size,
                           "font_weight": image_heading.font_weight, "letter_spacing": image_heading.letter_spacing,
                           "color": image_heading.color, "line_height": 1.0, "text_align": "left"},
                    box={"width": canvas.width - inset * 2, "min_height": image_heading.height,
                         "space_before": 0, "space_after": image_heading.image_gap}),
                    section.title_override, exact_section_override)
                heading_geometry = (f"background:{html.escape(image_heading.background, quote=True)};"
                                    f"margin-left:{_css(inset - image_left, scale)};max-width:none;"
                                    f"padding-inline:{_css(image_heading.text_inset, scale)};"
                                    "box-sizing:border-box;display:flex;align-items:center;")
            section_design = design_style.style_for(template, "section", section_anchor, *design_context)
            heading_design = design_style.css(section_design, scale)
            if "inset" in section_design:
                heading_inset = section_design["inset"]
                heading_design += (f"margin-left:{_css(heading_inset - image_left, scale)} !important;"
                                   f"width:{_css(canvas.width - heading_inset * 2, scale)} !important;max-width:none !important;")
            same_named_secondary = primary.casefold() == section.title.casefold()
            secondary_title = record.display_names.get(section_anchor, replace_secondary(section.title))
            show_heading = bool(secondary_title.strip() and (field_rows or section_images)) and not (
                same_named_secondary
                and record.source_structure.get(serialize_parameter_path((primary, section.title))) is False
            )
            if section.key.startswith("@image-section:"):
                show_heading = False
            section_style = (
                f"margin-left:{_css(max(0, section.x_offset), scale)};"
                f"width:calc(100% - {_css(max(0, section.x_offset), scale)});"
            )
            title_config = merge_text_config(
                template.text_base,
                template.text_defaults.title,
                template.title_override,
                primary_title_override,
            )
            if primary_images or (section_images and not show_heading):
                title_config.box.space_after = 0
            first_image_heading = (
                show_heading and bool(section_images) and design_context == ("image", "before")
                and primary not in rendered_primaries and not primary_images
            )
            if technical_image_section and show_heading and primary not in rendered_primaries and not primary_images:
                title_config.box.space_after = image_heading.primary_gap
            first_image_gap = section_design.get("first_image_gap") if first_image_heading else None
            if first_image_gap is not None:
                heading_design += "margin-top:0 !important;"
            section_band = image_bands.get(section_anchor) if section_images else None
            if technical_image_section:
                section_band = None
            divider = merge_divider_config(
                template.divider_defaults,
                primary_scope.divider if primary_scope else None,
                section_scope.divider if section_scope else None,
            )
            divider_style = design_style.style_for(template, "divider", section_anchor, *design_context)
            placement = divider_style.get("placement")
            if placement == "around" and not section_images:
                placement = "after"
            if divider_style:
                divider = replace(divider, **{key: value for key, value in divider_style.items() if key != "placement"})
            if placement:
                divider = replace(divider, visible=placement != "hidden", around_images=placement == "around")
            heading_rule = ""
            interface_heading = (not placement and divider.visible and divider.width > 0 and primary == "接口说明"
                                 and primary not in rendered_primaries and show_heading and not primary_images)
            if interface_heading:
                title_config.box.space_after = 0
                section_config.box.space_before = 0
                if not section_band:
                    heading_rule = _divider_markup(divider, scale, kind="heading-divider", key=section.key, priority=bool(divider_style))
            heading_text_css = _style_css(section_config.style, scale)
            if technical_image_section:
                # 旧模板可能用通用!important锁定蓝色；图片二级专用设置应优先。
                heading_text_css = heading_text_css.replace(";", " !important;")
            first_image_attribute = ' data-design-first-image-heading="true"' if first_image_heading else ""
            heading = (
                f'<h2 data-layout-kind="section-title" data-layout-key="{html.escape(section.key, quote=True)}" '
                f'style="{heading_text_css}{_box_css(section_config.box, scale)}{heading_geometry}{heading_design}"{first_image_attribute}>'
                f'{_prefix_markup(section_config.prefix, scale, section_design)}<span>{html.escape(secondary_title)}</span></h2>'
            ) if show_heading else ""
            primary_heading = primary_title(primary, title_config, first_image_gap)
            primary_band = image_bands.get(primary_anchor) if primary_images else None
            if primary in image_only_backgrounds and not (primary == "接口说明" and interface_background):
                primary_band = section_band = None
            if primary == "技术参数" and technical_background:
                primary_band = None
            primary_rule = ""
            if primary not in rendered_primaries and (primary != "技术参数" or rendered_primaries):
                # 一级标题的分隔线与标题属于同一分页块。
                primary_divider = merge_divider_config(
                    template.divider_defaults, primary_scope.divider if primary_scope else None)
                primary_line_style = design_style.style_for(template, "divider", primary_anchor)
                if primary_line_style:
                    primary_divider = replace(primary_divider, **{key: value for key, value in primary_line_style.items() if key != "placement"})
                    if primary_line_style.get("placement"):
                        primary_divider = replace(primary_divider, visible=primary_line_style["placement"] != "hidden")
                primary_rule = _divider_markup(primary_divider, scale, kind="primary-divider", key=primary, priority=bool(primary_line_style))
                if primary_rule and sections and previous_divider_markup:
                    position = sections[-1].rfind(previous_divider_markup)
                    if position >= 0:
                        sections[-1] = sections[-1][:position] + sections[-1][position + len(previous_divider_markup):]
            primary_caption = primary_scope.caption if primary_scope else TextOverride()
            section_caption = section_scope.caption if section_scope else TextOverride()
            primary_caption_css = _caption_css(template, scale, primary_caption) if primary_images else ""
            framed_images = technical_image_section and divider.around_images and divider.visible and divider.width > 0
            section_caption_css = _caption_css(template, scale, primary_caption, section_caption,
                                               box_priority=framed_images) if section_images else ""
            band_ends_group = not field_rows and (section_band or (primary_band and not section_images))
            uses_section_divider = bool(band_ends_group and section_band and section_band.lower is None)
            divider_markup = "" if band_ends_group or section.key.startswith("@image-section:") else _divider_markup(divider, scale, key=section.key)
            if technical_image_section and not field_rows:
                divider_markup = ""
            if primary_images and not section_images and not field_rows and same_named_secondary and not show_heading:
                divider_markup = ""
            if placement:
                divider_markup = (_divider_markup(divider, scale, key=section.key, priority=True)
                                  if placement == "after" and not section.key.startswith("@image-section:") else "")
            elif divider_markup and divider_style:
                divider_markup = _divider_markup(divider, scale, key=section.key, priority=True)
            previous_divider_markup = "" if placement == "after" else divider_markup
            group_background = None if primary == "接口说明" and interface_background else image_only_backgrounds.get(primary)
            # 一级分隔线之前的留白属于上一块，底色从分隔线起向下延伸。
            background_start = primary_divider.space_before if primary_rule else 0
            group_fill = (f'linear-gradient(to bottom, transparent {_css(background_start, scale)}, '
                          f'{group_background} {_css(background_start, scale)})'
                          if group_background and background_start else group_background)
            group_geometry = (f'width:calc(100% + {_css(canvas.margin_left + canvas.margin_right, scale)});'
                           f'margin-left:-{_css(canvas.margin_left, scale)};'
                           f'padding-left:{_css(canvas.margin_left, scale)};padding-right:{_css(canvas.margin_right, scale)};'
                           f'background:{group_fill};' if group_background else '')
            group_geometry += design_style.css(section_design, scale, names={"group_after": "padding-bottom"})
            group_style = f' style="{group_geometry}"' if group_geometry else ""
            image_line_insets = ((inset - image_left, inset - canvas.margin_right) if technical_image_section
                                 else (0, 0) if placement == "around" else None)
            sections.append(
                f'<div class="pdg-section-group{" pdg-technical-image-section" if technical_image_section else ""}'
                f'{" pdg-technical-image-only" if technical_image_section and not field_rows else ""}" data-section-key="{html.escape(section.key, quote=True)}" '
                f'data-primary="{html.escape(primary, quote=True)}"'
                f' data-design-content="{content_kind}" data-design-position="{design_context[1]}"'
                f'{f" data-image-only-background={chr(34)}{group_background}{chr(34)}" if group_background else ""}'
                f'{f" data-interface-background={chr(34)}{interface_background}{chr(34)}" if interface_background and primary == "接口说明" and primary not in rendered_primaries else ""}'
                f'{group_style}>'
                f'{primary_rule}'
                f'{_heading_and_images(primary_heading, primary_images, primary, primary_band, left=canvas.margin_left, line_insets=line_insets, caption_css=primary_caption_css, divider=divider, context=design_context, **image_render)}'
                f'{heading_rule}'
                f'<section class="{html.escape(template.section_class, quote=True)}" data-layout-kind="section" '
                f'data-layout-key="{html.escape(section.key, quote=True)}" style="{section_style}">'
                f'{_heading_and_images(heading, section_images, section.key, section_band, left=image_left, line_insets=line_insets, caption_css=section_caption_css, divider=divider, use_heading_divider=interface_heading, use_group_divider=uses_section_divider, image_divider_insets=image_line_insets, context=design_context, divider_placement=placement, divider_priority=bool(divider_style), **image_render)}<div class="{fields_layout_class}" data-fields-layout="flow" style="'
                f'--items-justify:{_justify_items(section_flow_layout["justify"])};'
                f'--items-align:{_align_items(section_flow_layout["align"])};'
                f'--items-columns:{section_flow_layout["max_per_row"]};'
                f'--items-snap:{section_flow_layout["snap"]};'
                f'--grid-horizontal-gap:{_css(section_flow_layout["horizontal_gap"], scale)};{section_flow_css}">'
                f'{"".join(field_rows)}</div></section>'
                f'{divider_markup}</div>'
            )
            rendered_primaries.add(primary)

        font_faces: list[str] = []
        for family, filename, weight in _BUILTIN_FONTS:
            path = _resource_path(f"assets/{filename}")
            if path.exists():
                kind, font_format = ("otf", "opentype") if path.suffix == ".otf" else ("ttf", "truetype")
                if use_browser_fonts:
                    source = f"{_RENDER_FONT_ORIGIN}/{filename}"
                else:
                    source = _builtin_font_data(path, kind) if embed_builtin_fonts else path.as_uri()
                font_faces.append(f"@font-face{{font-family:'{family}';src:url('{source}') format('{font_format}');font-weight:{weight};}}")
        for asset in assets.values():
            if asset.kind != "font" or not asset.data:
                continue
            family = html.escape(str(asset.metadata.get("family", asset.name)), quote=True)
            weight = html.escape(str(asset.metadata.get("weight", 400)))
            source = f"{_RENDER_FONT_ORIGIN}/custom/{asset_font_token}/{asset.id}" if asset_font_token else _data_url(asset)
            font_faces.append(f"@font-face{{font-family:'{family}';src:url('{source}');font-weight:{weight};}}")
        css = f"""
{''.join(font_faces)}
*{{box-sizing:border-box}}html,body{{margin:0;padding:0;background:{page_background};overflow:hidden}}
body{{display:inline-block}}#pdg-document{{display:flex;flex-direction:column;gap:0;align-items:flex-start}}
.{template.page_class}{{width:{_css(canvas.width, scale)};min-height:0;padding:{_css(canvas.margin_top, scale)} {_css(canvas.margin_right, scale)} {_css(canvas.margin_bottom, scale)} {_css(canvas.margin_left, scale)};background:{page_background};overflow:visible}}
.pdg-section-group{{display:flex;flex-direction:column;width:100%;min-width:0}}
.pdg-main-png,.pdg-device-crop{{padding:{_css(spacing.before, scale)} 0 {_css(spacing.after, scale)}}}
.pdg-device-crop{{box-sizing:content-box}}
.pdg-technical-image-section .pdg-device-crop{{padding:0}}
.pdg-technical-image-only{{padding-bottom:{_css(template.technical_image_heading.section_gap, scale)}}}
.pdg-image-captions{{display:grid;padding-inline:{_css(24, scale)};overflow-wrap:anywhere}}
.{template.title_class}{{flex:0 0 auto;margin-right:0;width:{_css(content_width, 1)};overflow-wrap:anywhere}}
.{template.section_class}{{position:relative;flex:0 0 auto}}.{template.section_class} h2{{display:flex;align-items:baseline;padding:0;overflow-wrap:anywhere}}
.pdg-fields{{display:flex;flex-wrap:wrap;justify-content:var(--items-justify);align-items:var(--items-align);min-width:0}}
.pdg-fields-grid{{display:grid;grid-template-columns:repeat(var(--items-columns),minmax(0,1fr));column-gap:var(--grid-horizontal-gap)}}
.{template.field_class}{{display:flex;min-width:0;max-width:100%;overflow-wrap:anywhere;white-space:normal;margin-right:var(--item-horizontal-gap)}}
.{template.field_class}.pdg-inline-field{{column-gap:var(--content-gap);align-items:var(--content-align)}}
.{template.field_class}.pdg-compact-field{{flex:0 1 auto;width:auto}}
.pdg-fields-grid>.{template.field_class}.pdg-compact-field{{justify-self:var(--items-snap);margin-right:0}}
.{template.field_class}.pdg-full-row-field{{flex:0 0 100%;width:100%;margin-right:0;grid-column:1/-1}}
.pdg-fields-grid>.{template.field_class}.pdg-wide-field{{width:100%;grid-column:1/-1;justify-self:start}}
.pdg-fields>.{template.field_class}:last-child{{margin-right:0}}
.field-label,.field-content{{display:flex;align-items:baseline;min-width:0;overflow-wrap:anywhere}}.field-label{{flex:0 0 auto}}.field-content{{flex:0 1 auto}}.field-content img{{display:block}}
.pdg-section-value>.field-content{{width:100%;flex:1 1 auto}}
.field-label-title{{display:inline-block;white-space:nowrap}}.field-label-title-four{{display:inline-flex;width:4em;justify-content:space-between}}
.{template.field_class}.pdg-table-field{{flex-direction:column;align-items:stretch;row-gap:{_css(6, scale)}}}
.pdg-table-field>.field-content{{display:block;width:100%!important;min-width:0;flex:none}}
.pdg-value-table{{width:100%;border-collapse:collapse;table-layout:fixed;line-height:1.4;font-variant-numeric:tabular-nums;text-align:center;background:#fff}}
.pdg-value-table th,.pdg-value-table td{{border:1px solid #333;padding:{_css(6, scale)};vertical-align:top;overflow-wrap:anywhere;white-space:pre-line}}
.pdg-value-table th{{font-weight:normal}}
.pdg-value-table .pdg-table-group-heading{{text-align:left}}
.pdg-wide-table{{font-size:min(1em,{_css(18, scale)})}}
.pdg-wide-table th,.pdg-wide-table td{{padding-inline:{_css(4, scale)}}}
.pdg-value-table.pdg-tight-table :is(th,td){{padding-inline:{_css(2, scale)}}}
.pdg-value-table :is(th,td).pdg-table-nowrap{{white-space:nowrap}}
.pdg-table-short-list{{word-break:keep-all}}
.divider{{flex:0 0 auto;height:0;width:100%}}
.pdg-page-break{{position:relative;z-index:2;display:block;flex:0 0 0;width:{_css(canvas.width, scale)};height:0;color:#8b5cf6;font-size:{_css(10, scale)};line-height:1}}
.pdg-page-break::before{{position:absolute;right:0;left:0;top:0;border-top:{_css(1, scale)} dashed #c4b5fd;content:''}}
.pdg-page-break span{{position:absolute;z-index:1;left:50%;top:0;padding:0 {_css(8, scale)};transform:translate(-50%,-50%);background:#f5f3ff;border-radius:999px;white-space:nowrap}}
html[data-pdg-render-mode="export"] .pdg-page-break{{display:none!important}}
.pdg-snap-guide{{position:fixed;pointer-events:none;background:#188ce0;z-index:9999}}
{template.custom_css}
"""
        page_override = design_style.css(canvas_design, scale, names={"margin_left": "padding-left", "margin_right": "padding-right"})
        if fixed_background:
            page_override += f"background:{page_background} !important;"
        page_style = f' style="{page_override}"' if page_override else ""
        body = (
            f'<div id="pdg-document" data-testid="page-document"><main class="{html.escape(template.page_class, quote=True)}" '
            f'data-layout-kind="page" data-layout-key="page-1" data-page-index="1"{page_style}>'
            f'{"".join(sections)}</main></div>'
        )
        paging = f"""
<script>
{_TABLE_LAYOUT_SCRIPT}
window.__pdgPaginate=()=>{{
 const host=document.querySelector('#pdg-document'); const pageClass={template.page_class!r};
 fitParameterTables(host);
 const all=[...host.querySelectorAll('.pdg-section-group')];
 host.innerHTML=''; let index=1;
 const limit={canvas.page_height * scale};
 const marginTop={canvas.margin_top * scale},marginBottom={canvas.margin_bottom * scale};
 const pageOverride={json.dumps(page_override)};
 const topPriority={json.dumps("important" if "margin_top" in canvas_design else "")};
 const bottomPriority={json.dumps("important" if "margin_bottom" in canvas_design else "")};
 const makePage=()=>{{
   const pageNumber=index;
   const p=document.createElement('main');p.className=pageClass;p.dataset.layoutKind='page';
   p.dataset.layoutKey=`page-${{index}}`;p.dataset.pageIndex=String(index++);
   p.style.cssText=pageOverride;
   p.style.height='auto';p.style.minHeight='0';p.style.setProperty('padding-top',pageNumber===1?`${{marginTop}}px`:'0px',topPriority);
   p.style.setProperty('padding-bottom','0px',bottomPriority);host.append(p);return p;
 }};
 let previousPrimary='';
 for(const group of all){{
   const primary=group.dataset.primary||'';
   const heading=group.querySelector(':scope > [data-layout-kind="title"]');
   if(heading){{
     heading.hidden=primary===previousPrimary;
     const label=heading.querySelector('span:last-child');
     if(label)label.textContent=heading.dataset.originalTitle||primary;
   }}
   previousPrimary=primary;
 }}
 const overflows=p=>{{
   if(limit<=0)return false;
   const last=p.querySelector(':scope > .pdg-section-group:last-child');
   if(!last)return false;
   const pageRect=p.getBoundingClientRect(),lastRect=last.getBoundingClientRect();
   return lastRect.bottom-pageRect.top>limit+1;
 }};
 const fitFields=group=>{{
   for(const grid of group.querySelectorAll('.pdg-fields-grid')){{
     const gridStyle=getComputedStyle(grid);
     const columns=Number(gridStyle.getPropertyValue('--items-columns'))||1;
     const columnWidth=(grid.getBoundingClientRect().width-(parseFloat(gridStyle.columnGap)||0)*(columns-1))/columns;
     for(const field of grid.querySelectorAll(':scope > .pdg-compact-field')){{
       field.classList.remove('pdg-wide-field');
       const originalWidth=field.style.width,originalMaxWidth=field.style.maxWidth;
       if(!originalWidth)field.style.width='max-content';
       field.style.maxWidth='none';
       const naturalWidth=field.getBoundingClientRect().width+(parseFloat(getComputedStyle(field).marginLeft)||0);
       field.style.width=originalWidth;field.style.maxWidth=originalMaxWidth;
       if(naturalWidth>columnWidth+0.5)field.classList.add('pdg-wide-field');
     }}
   }}
 }};
 let page=makePage(),pageGroups=0,forceNew=false;
 for(const group of all){{
   if(forceNew){{page=makePage();pageGroups=0;forceNew=false}}
   page.append(group);
   fitFields(group);
   const color=group.dataset.imageOnlyBackground;
   const primaryLine=group.querySelector(':scope > [data-layout-kind="primary-divider"]');
   if(color && primaryLine){{
     const start=Math.max(0, primaryLine.getBoundingClientRect().top-group.getBoundingClientRect().top);
     group.style.background=`linear-gradient(to bottom, transparent ${{start}}px, ${{color}} ${{start}}px)`;
   }}
   if(overflows(page)&&pageGroups>0){{
     group.remove();page=makePage();pageGroups=0;page.append(group);
   }}
   if(overflows(page)){{
     page.dataset.oversize='true';forceNew=true;
   }}
   pageGroups+=1;
 }}
 const pages=[...host.querySelectorAll('[data-page-index]')];
 if(pages.length)pages[pages.length-1].style.setProperty('padding-bottom',`${{marginBottom}}px`,bottomPriority);
 let interfaceColor=null;
 for(const p of pages){{
   const start=p.querySelector('[data-interface-background]');
   if(start){{
     interfaceColor=start.dataset.interfaceBackground;
     const line=start.querySelector(':scope > [data-layout-kind="primary-divider"]');
     const y=Math.max(0,(line||start).getBoundingClientRect().top-p.getBoundingClientRect().top);
     p.style.background=`linear-gradient(to bottom, transparent ${{y}}px, ${{interfaceColor}} ${{y}}px)`;
   }}else if(interfaceColor) p.style.background=interfaceColor;
 }}
 for(let i=1;i<pages.length;i++){{
   const marker=document.createElement('div');marker.className='pdg-page-break';marker.dataset.pageBreak=String(i);
   marker.setAttribute('aria-label',`第 ${{i}} 页与第 ${{i+1}} 页的分页位置`);
   const label=document.createElement('span');label.textContent=`分页 ${{i}} / ${{pages.length}}`;marker.append(label);
   host.insertBefore(marker,pages[i]);
 }}
 document.documentElement.dataset.pdgReady='true'; return host.querySelectorAll('[data-page-index]').length;
}};
</script>"""
        document = f"<!doctype html><html><head><meta charset='utf-8'><style>{css}</style></head><body>{''.join(hidden_evidence)}{body}{paging}</body></html>"
        if record.require_complete_parameters:
            missing = set(record.values) - set(visible_fields)
            if missing:
                raise ValueError("生成布局缺少有值参数，请核对模板： " + "、".join(sorted(missing)))
        return HtmlDocument(document, visible_fields, canvas.width)


class PageRenderer:
    def __init__(self) -> None:
        self.template_renderer = HtmlTemplateRenderer()

    def html(self, record: ProductRecord, template: TemplateConfig, *, scale: int = 1,
             embed_builtin_fonts: bool = True, use_browser_fonts: bool = False,
             asset_font_token: str | None = None, cached_image_ocr: bool = False) -> HtmlDocument:
        return self.template_renderer.build(record, template, scale=scale, embed_builtin_fonts=embed_builtin_fonts,
                                            use_browser_fonts=use_browser_fonts, asset_font_token=asset_font_token,
                                            cached_image_ocr=cached_image_ocr)

    def render_pages(self, record: ProductRecord, template: TemplateConfig, *, scale: int | None = None) -> list[RenderedPage]:
        with BrowserRenderSession(self) as session:
            return session.render_pages(record, template, scale=scale)

    def render_many(self, records: list[ProductRecord], template: TemplateConfig, *, scale: int | None = None) -> list[list[RenderedPage]]:
        with BrowserRenderSession(self) as session:
            return [session.render_pages(record, template, scale=scale) for record in records]

    def _render_with_page(self, page: Page, record: ProductRecord, template: TemplateConfig, *, scale: int | None = None) -> list[RenderedPage]:
        render_scale = max(1, scale or template.canvas.export_scale)
        document = self.html(record, template, scale=render_scale, use_browser_fonts=True)
        page.set_viewport_size({"width": document.logical_width * render_scale + 40, "height": 800})
        page.set_content(document.html, wait_until="load")
        layouts = page.evaluate(
            """async () => {
                await document.fonts.ready;
                const images = Array.from(document.images);
                await Promise.all(images.map(async image => {
                    if (!image.complete) await new Promise((resolve, reject) => {
                        image.addEventListener('load', resolve, {once:true});
                        image.addEventListener('error', () => reject(new Error('图片加载失败')), {once:true});
                    });
                    if (!image.naturalWidth) throw new Error('图片解码失败');
                    if (image.decode) await image.decode();
                }));
                window.__pdgPaginate();
                document.documentElement.dataset.pdgRenderMode = 'export';
                return Array.from(document.querySelectorAll('[data-page-index]')).map(page => ({
                width: Math.ceil(page.getBoundingClientRect().width), height: page.getBoundingClientRect().height,
                oversize: page.dataset.oversize === 'true',
                coveredFields: Array.from(page.querySelectorAll('[data-image-covered-field]')).map(node => node.dataset.imageCoveredField),
                fieldOrder: Array.from(page.querySelectorAll('[data-image-anchor],[data-layout-kind="field"]')).map(node =>
                    node.dataset.imageAnchor ? ['image', node.dataset.imageAnchor] : ['parameter', node.dataset.layoutKey]),
                imageHeights: Array.from(page.querySelectorAll('[data-image-layout-key]')).map(image => {
                    const rect = image.getBoundingClientRect();
                    const style = getComputedStyle(image);
                    const width = rect.width - parseFloat(style.paddingLeft) - parseFloat(style.paddingRight);
                    const height = rect.height - parseFloat(style.paddingTop) - parseFloat(style.paddingBottom);
                    return [image.dataset.imageLayoutKey, Math.min(height, width * image.naturalHeight / image.naturalWidth)];
                }),
                violations: (() => {
                    const overlap = (a, b) => Math.min(a.right, b.right) - Math.max(a.left, b.left) > .5
                        && Math.min(a.bottom, b.bottom) - Math.max(a.top, b.top) > .5;
                    const result = [];
                    const checkSiblings = nodes => {
                        const boxes = nodes.map(node => node.getBoundingClientRect());
                        for (let i = 0; i < nodes.length; i++) for (let j = i + 1; j < nodes.length; j++) {
                            if (overlap(boxes[i], boxes[j])) result.push(`${nodes[i].dataset.layoutKind}:${nodes[i].dataset.layoutKey}|${nodes[j].dataset.layoutKind}:${nodes[j].dataset.layoutKey}`);
                        }
                    };
                    for (const group of page.querySelectorAll('.pdg-section-group')) {
                        checkSiblings(Array.from(group.children).filter(node => node.dataset.layoutKind));
                        const section = group.querySelector('[data-layout-kind="section"]');
                        if (section) checkSiblings(Array.from(section.children).filter(node => node.matches('[data-layout-kind],.pdg-fields')));
                    }
                    for (const fields of page.querySelectorAll('.pdg-fields')) checkSiblings(Array.from(fields.children));
                    for (const field of page.querySelectorAll('[data-layout-kind="field"]')) checkSiblings(Array.from(field.children).filter(node => node.dataset.layoutKind));
                    return result;
                })(),
                boxes: Array.from(page.querySelectorAll('[data-layout-kind]')).concat([page]).map(node => {
                    const r=node.getBoundingClientRect();
                    const pr=page.getBoundingClientRect();
                    return {kind:node.dataset.layoutKind,key:node.dataset.layoutKey,x:r.x-pr.x,y:r.y-pr.y,width:r.width,height:r.height};
                })
            }));
            }"""
        )
        roots = page.locator("[data-page-index]")
        rendered: list[RenderedPage] = []
        cumulative_height = 0.0
        previous_boundary = 0
        for index, layout in enumerate(layouts):
            cumulative_height += float(layout["height"])
            boundary = int(cumulative_height + 0.5)
            target_height = boundary - previous_boundary
            previous_boundary = boundary
            if layout["violations"]:
                raise ValueError("参数图元素发生碰撞：" + "；".join(layout["violations"][:5]))
            png = roots.nth(index).screenshot(type="png")
            image = Image.open(io.BytesIO(png)).convert("RGBA")
            if image.height > target_height:
                image = image.crop((0, 0, image.width, target_height))
            boxes = [LayoutBox(str(raw["kind"]), str(raw["key"]), float(raw["x"]) / render_scale,
                float(raw["y"]) / render_scale, float(raw["width"]) / render_scale,
                float(raw["height"]) / render_scale) for raw in layout["boxes"]]
            visible = [box.key for box in boxes if box.kind == "field"] + layout["coveredFields"]
            result = RenderResult(round(layout["width"] / render_scale), round(target_height / render_scale), boxes, visible, bool(layout["oversize"]))
            image_heights = {key: max(1, round(height / render_scale)) for key, height in layout["imageHeights"] if height > 0}
            rendered.append(RenderedPage(image, result, document.html, tuple(tuple(item) for item in layout["fieldOrder"]), image_heights))
        return rendered

    def render(self, record: ProductRecord, template: TemplateConfig, *, scale: int | None = None) -> RenderedPage:
        return self.render_pages(record, template, scale=scale)[0]

    def save(self, record: ProductRecord, template: TemplateConfig, path: str | Path) -> RenderResult:
        rendered = self.render(record, template)
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        rendered.image.save(target, "PNG")
        return rendered.result

    def save_pages(self, record: ProductRecord, template: TemplateConfig, directory: str | Path, *,
                   format_override: str | None = None) -> list[Path]:
        image_format = (format_override or template.canvas.export_format).lower()
        if image_format not in {"jpg", "png"}:
            raise ValueError("导出格式必须是 jpg 或 png")
        pages = self.render_pages(record, template)
        target_dir = Path(directory); target_dir.mkdir(parents=True, exist_ok=True)
        paths: list[Path] = []
        for index, rendered in enumerate(pages, 1):
            page_number = index if len(pages) > 1 else None
            target = target_dir / output_filename(record, image_format, page_number)
            target.write_bytes(image_bytes(rendered.image, image_format))
            paths.append(target)
        return paths


class BrowserRenderSession:
    def __init__(self, renderer: PageRenderer | None = None) -> None:
        self.renderer = renderer or PageRenderer()
        self.playwright: Playwright | None = None
        self.browser: Browser | None = None
        self.page: Page | None = None

    def __enter__(self) -> BrowserRenderSession:
        self.playwright = sync_playwright().start()
        try:
            # 导出位图时使用灰度抗锯齿，避免把屏幕专用的文字彩边写入图片。
            self.browser = self.playwright.chromium.launch(args=["--allow-file-access-from-files", "--disable-lcd-text"])
            self.page = self.browser.new_page(viewport={"width": 800, "height": 800}, device_scale_factor=1)
            fonts = {f"{_RENDER_FONT_ORIGIN}/{filename}": _resource_path(f"assets/{filename}")
                     for _, filename, _ in _BUILTIN_FONTS}

            def serve_font(route):
                path = fonts.get(route.request.url)
                if path is None or not path.is_file():
                    route.abort()
                    return
                route.fulfill(path=path, headers={"Access-Control-Allow-Origin": "*"})

            self.page.route(f"{_RENDER_FONT_ORIGIN}/**", serve_font)
        except Exception:
            self.close()
            raise
        return self

    def render_pages(self, record: ProductRecord, template: TemplateConfig, *, scale: int | None = None) -> list[RenderedPage]:
        if self.page is None:
            raise RuntimeError("渲染会话尚未启动")
        return self.renderer._render_with_page(self.page, record, template, scale=scale)

    def close(self) -> None:
        browser, playwright = self.browser, self.playwright
        self.page = self.browser = self.playwright = None
        try:
            if browser is not None:
                browser.close()
        finally:
            if playwright is not None:
                playwright.stop()

    def __exit__(self, exc_type: object, exc: object, traceback: object) -> None:
        self.close()


def image_png_bytes(image: Image.Image) -> bytes:
    data = io.BytesIO()
    image.save(data, "PNG")
    return data.getvalue()


def preview_metadata(pages):
    offset = 0
    segments = []
    anchors = {}
    for page in pages:
        segments.append(page.result.height)
        for box in page.result.boxes:
            if box.kind not in {"title", "section-title", "field"} or box.height <= 0 or not box.key:
                continue
            path = serialize_parameter_path((box.key,)) if box.kind == "title" else normalize_parameter_path(box.key)
            anchors.setdefault(path, offset + max(0, round(box.y)))
        offset += page.result.height
    return {"width": pages[0].result.width, "pages": segments, "anchors": anchors}


def save_thumbnail(image, path):
    width = min(400, image.width)
    height = max(1, round(image.height * width / image.width))
    image.convert("RGB").resize((width, height), Image.Resampling.LANCZOS).save(path, "JPEG", quality=82)


def image_bytes(image: Image.Image, image_format: str) -> bytes:
    if image_format == "png":
        return image_png_bytes(image)
    data = io.BytesIO()
    background = Image.new("RGB", image.size, "white")
    if image.mode == "RGBA":
        background.paste(image, mask=image.getchannel("A"))
    else:
        background.paste(image.convert("RGB"))
    background.save(data, "JPEG", quality=95, optimize=True, subsampling=0)
    return data.getvalue()


def html_hash(record: ProductRecord, template: TemplateConfig) -> str:
    return hashlib.sha256(PageRenderer().html(record, template).html.encode("utf-8")).hexdigest()
