from __future__ import annotations

import asyncio
import tempfile
import zipfile
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import BinaryIO

from playwright.sync_api import Error as PlaywrightError

from .models import ProductRecord, TemplateConfig
from .renderer import BrowserRenderSession, PageRenderer, image_bytes, output_filename, output_stem

FIXED_ZIP_TIME = (1980, 1, 1, 0, 0, 0)


@dataclass(slots=True)
class SingleExport:
    content: bytes
    filename: str
    media_type: str


@dataclass(slots=True)
class BatchExport:
    file: BinaryIO
    filename: str = "product-details.zip"
    media_type: str = "application/zip"


def _zip_info(name: str) -> zipfile.ZipInfo:
    info = zipfile.ZipInfo(name, FIXED_ZIP_TIME)
    # PNG/JPEG 已压缩；再次 Deflate 只增加 CPU 时间，几乎不减少体积。
    info.compress_type = zipfile.ZIP_STORED
    info.create_system = 0
    info.external_attr = 0
    return info


class ExportService:
    """Serialize exports on one worker so a Chromium session can be safely reused."""

    def __init__(self, renderer: PageRenderer | None = None) -> None:
        self.renderer = renderer or PageRenderer()
        self.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="pdg-export")
        self.session: BrowserRenderSession | None = None
        self.closed = False

    def _ensure_session(self) -> BrowserRenderSession:
        if self.session is None:
            self.session = BrowserRenderSession(self.renderer)
            self.session.__enter__()
        return self.session

    def _reset_session(self) -> None:
        if self.session is not None:
            try:
                self.session.close()
            finally:
                self.session = None

    def _with_retry(self, operation):
        try:
            return operation(self._ensure_session())
        except PlaywrightError:
            self._reset_session()
            return operation(self._ensure_session())

    def _single(self, record: ProductRecord, template: TemplateConfig) -> SingleExport:
        def operation(session: BrowserRenderSession) -> SingleExport:
            pages = session.render_pages(record, template)
            image_format = template.canvas.export_format
            if len(pages) == 1:
                return SingleExport(
                    image_bytes(pages[0].image, image_format),
                    output_filename(record, image_format),
                    "image/jpeg" if image_format == "jpg" else "image/png",
                )
            output = tempfile.SpooledTemporaryFile(max_size=16 * 1024 * 1024, mode="w+b")
            with zipfile.ZipFile(output, "w", zipfile.ZIP_STORED) as archive:
                for index, rendered in enumerate(pages, 1):
                    name = output_filename(record, image_format, index)
                    archive.writestr(_zip_info(name), image_bytes(rendered.image, image_format))
            output.seek(0)
            content = output.read()
            output.close()
            return SingleExport(content, f"{output_stem(record)}.zip", "application/zip")

        return self._with_retry(operation)

    def _batch(self, records: list[ProductRecord], template: TemplateConfig) -> BatchExport:
        def render_part(session: BrowserRenderSession, indexed_records: list[tuple[int, ProductRecord]]):
            part = tempfile.SpooledTemporaryFile(max_size=32 * 1024 * 1024, mode="w+b")
            mappings: list[tuple[int, int, str, str]] = []
            try:
                with zipfile.ZipFile(part, "w", zipfile.ZIP_STORED) as archive:
                    for record_index, record in indexed_records:
                        image_format = template.canvas.export_format
                        pages = session.render_pages(record, template)
                        for page_index, rendered in enumerate(pages, 1):
                            page_number = page_index if len(pages) > 1 else None
                            output_name = output_filename(record, image_format, page_number)
                            internal_name = f"{record_index:06d}-{page_index:04d}.bin"
                            archive.writestr(_zip_info(internal_name), image_bytes(rendered.image, image_format))
                            mappings.append((record_index, page_index, internal_name, output_name))
                part.seek(0)
                return part, mappings
            except Exception:
                part.close()
                raise

        def render_secondary(indexed_records: list[tuple[int, ProductRecord]]):
            with BrowserRenderSession(self.renderer) as secondary:
                return render_part(secondary, indexed_records)

        def operation(session: BrowserRenderSession) -> BatchExport:
            output = tempfile.SpooledTemporaryFile(max_size=32 * 1024 * 1024, mode="w+b")
            indexed = list(enumerate(records))
            primary_records = indexed[::2]
            secondary_records = indexed[1::2]
            parts = []
            try:
                with ThreadPoolExecutor(max_workers=1, thread_name_prefix="pdg-export-secondary") as secondary_executor:
                    secondary_future = secondary_executor.submit(render_secondary, secondary_records)
                    parts.append(render_part(session, primary_records))
                    parts.append(secondary_future.result())
                sources = [(zipfile.ZipFile(part, "r"), part, mappings) for part, mappings in parts]
                with zipfile.ZipFile(output, "w", zipfile.ZIP_STORED) as archive:
                    merged = []
                    for source, _, mappings in sources:
                        merged.extend((record_index, page_index, output_name, source, internal_name)
                                      for record_index, page_index, internal_name, output_name in mappings)
                    for _, _, output_name, source, internal_name in sorted(merged, key=lambda item: (item[0], item[1])):
                        archive.writestr(_zip_info(output_name), source.read(internal_name))
                for source, part, _ in sources:
                    source.close()
                    part.close()
                output.seek(0)
                return BatchExport(output)
            except Exception:
                for part, _ in parts:
                    part.close()
                output.close()
                raise

        return self._with_retry(operation)

    async def export_one(self, record: ProductRecord, template: TemplateConfig) -> SingleExport:
        if self.closed:
            raise RuntimeError("导出服务已关闭")
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(self.executor, self._single, record, template)

    async def export_all(self, records: list[ProductRecord], template: TemplateConfig) -> BatchExport:
        if self.closed:
            raise RuntimeError("导出服务已关闭")
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(self.executor, self._batch, records, template)

    def close(self) -> None:
        if self.closed:
            return
        self.closed = True
        try:
            future = self.executor.submit(self._reset_session)
        except RuntimeError:
            return
        try:
            future.result(timeout=10)
        finally:
            self.executor.shutdown(wait=False, cancel_futures=True)
