"""图片位置文本的安全解析与 Windows 路径规范化。"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import PureWindowsPath
from typing import Any
from urllib.parse import unquote, urlsplit

from features.shared.parameter_matcher import cell_text


MARKDOWN_LINK = re.compile(r"^\[(?P<label>.*)\]\((?P<target>.+)\)$")
WRAPPED_UNC_HOST = re.compile(
    r"^\\\\\[(?P<label_host>[^\\/\[\]()\s]+)\]"
    r"\((?P<target>https?://[^)]+)\)(?P<suffix>[\\/].+)$",
    re.IGNORECASE,
)
WINDOWS_DRIVE_PATH = re.compile(r"^[A-Za-z]:[\\/]")
CONTROL_CHARACTERS = re.compile(r"[\x00-\x1f]")


@dataclass(frozen=True)
class ImageLocationParseResult:
    """图片位置解析结果，可直接用于审计与路径处理。"""

    raw_value: str
    location: str = ""
    location_type: str = ""
    transformations: tuple[str, ...] = ()
    error_code: str | None = None

    @property
    def is_windows_path(self) -> bool:
        return self.error_code is None and self.location_type == "windows_path"


class ImageLocationParser:
    """识别飞书文本中的 UNC、盘符路径、Markdown 链接与 file URI。"""

    def parse(self, value: Any) -> ImageLocationParseResult:
        raw_value = cell_text(value)
        if not raw_value:
            return ImageLocationParseResult(raw_value="", error_code="EMPTY_PATH")
        if CONTROL_CHARACTERS.search(raw_value):
            return ImageLocationParseResult(
                raw_value=raw_value,
                error_code="INVALID_PATH_CHARACTERS",
            )

        transformations: list[str] = []
        candidate = raw_value.strip()

        wrapped_unc = WRAPPED_UNC_HOST.match(candidate)
        if wrapped_unc:
            target = urlsplit(wrapped_unc.group("target"))
            label_host = wrapped_unc.group("label_host")
            if target.hostname and target.hostname.casefold() == label_host.casefold():
                candidate = "\\\\" + label_host + wrapped_unc.group("suffix").replace("/", "\\")
                transformations.append("repair_wrapped_unc_host")
            else:
                return ImageLocationParseResult(
                    raw_value=raw_value,
                    error_code="AMBIGUOUS_WRAPPED_UNC_HOST",
                )

        markdown_link = MARKDOWN_LINK.fullmatch(candidate)
        if markdown_link:
            label = markdown_link.group("label").strip()
            target = markdown_link.group("target").strip()
            if self._looks_like_windows_path(label):
                candidate = label
                transformations.append("use_markdown_windows_label")
            elif self._looks_like_windows_path(target):
                candidate = target
                transformations.append("use_markdown_windows_target")
            elif target.lower().startswith("file:"):
                candidate, error = self._file_uri_to_windows_path(target)
                if error:
                    return ImageLocationParseResult(
                        raw_value=raw_value,
                        transformations=tuple(transformations),
                        error_code=error,
                    )
                transformations.append("decode_markdown_file_uri")
            else:
                return ImageLocationParseResult(
                    raw_value=raw_value,
                    location=target,
                    location_type="url",
                    transformations=tuple(transformations + ["use_markdown_target"]),
                    error_code="UNSUPPORTED_REMOTE_URL",
                )
        elif candidate.lower().startswith("file:"):
            candidate, error = self._file_uri_to_windows_path(candidate)
            if error:
                return ImageLocationParseResult(raw_value=raw_value, error_code=error)
            transformations.append("decode_file_uri")

        if not self._looks_like_windows_path(candidate):
            if urlsplit(candidate).scheme:
                return ImageLocationParseResult(
                    raw_value=raw_value,
                    location=candidate,
                    location_type="url",
                    transformations=tuple(transformations),
                    error_code="UNSUPPORTED_REMOTE_URL",
                )
            return ImageLocationParseResult(
                raw_value=raw_value,
                transformations=tuple(transformations),
                error_code="UNSUPPORTED_PATH_FORMAT",
            )

        normalized, error = self._normalize_windows_path(candidate)
        if error:
            return ImageLocationParseResult(
                raw_value=raw_value,
                transformations=tuple(transformations),
                error_code=error,
            )
        if normalized != candidate:
            transformations.append("normalize_windows_separators")
        return ImageLocationParseResult(
            raw_value=raw_value,
            location=normalized,
            location_type="windows_path",
            transformations=tuple(transformations),
        )

    @staticmethod
    def _looks_like_windows_path(value: str) -> bool:
        return value.startswith("\\\\") or WINDOWS_DRIVE_PATH.match(value) is not None

    @staticmethod
    def _normalize_windows_path(value: str) -> tuple[str, str | None]:
        candidate = value.replace("/", "\\")
        if candidate.startswith("\\\\?\\UNC\\"):
            unc_value = "\\\\" + candidate[len("\\\\?\\UNC\\"):]
        else:
            unc_value = candidate
        path = PureWindowsPath(unc_value)
        if unc_value.startswith("\\\\") and not path.drive:
            return "", "INVALID_UNC_PATH"
        if not unc_value.startswith("\\\\") and not WINDOWS_DRIVE_PATH.match(unc_value):
            return "", "INVALID_WINDOWS_PATH"
        return candidate, None

    @staticmethod
    def _file_uri_to_windows_path(value: str) -> tuple[str, str | None]:
        parsed = urlsplit(value)
        if parsed.scheme.lower() != "file" or parsed.query or parsed.fragment:
            return "", "INVALID_FILE_URI"
        host = parsed.hostname or ""
        decoded_path = unquote(parsed.path).replace("/", "\\")
        if host and host.lower() != "localhost":
            return "\\\\" + host + decoded_path, None
        if re.match(r"^\\[A-Za-z]:", decoded_path):
            return decoded_path[1:], None
        return "", "INVALID_FILE_URI"
