"""AI/OCR 两种图片提取方式的统一 Markdown 输出入口。"""

from __future__ import annotations

import inspect
from typing import Any

from models.task import ImageExtractionEngine, OcrFailurePolicy
from features.parameter_extraction.category_prompts import CategoryScope
from features.parameter_extraction.ocr_extractor import OcrExtractionError, OcrMarkdownExtractor
from features.parameter_extraction.parameter_extractor import ExtractionOutput, ParameterExtractor


class ImageMarkdownExtractor:
    """只负责图片到严格 Markdown；后续解析与合并由任务执行器统一完成。"""

    def __init__(
        self,
        *,
        task_id: str,
        model: str,
        thinking_enabled: bool = False,
        temperature: float = 0.1,
        engine: ImageExtractionEngine | str,
        failure_policy: OcrFailurePolicy | str,
    ) -> None:
        self.engine = ImageExtractionEngine(engine)
        self.failure_policy = OcrFailurePolicy(failure_policy)
        self.ai = (
            ParameterExtractor(
                model=model,
                enable_thinking=thinking_enabled,
                temperature=temperature,
                extraction_method="markdown",
            )
            if self.engine == ImageExtractionEngine.AI
            or self.failure_policy == OcrFailurePolicy.AI_FALLBACK
            else None
        )
        self.ocr = OcrMarkdownExtractor(task_id) if self.engine == ImageExtractionEngine.OCR else None

    async def extract_many(
        self,
        targets: list[tuple[str, str]],
        *,
        category_scopes: list[CategoryScope] | None = None,
        max_concurrency: int,
        return_exceptions: bool,
        on_progress=None,
        include_raw: bool = True,
    ) -> list[ExtractionOutput | BaseException]:
        if category_scopes is not None and len(category_scopes) != len(targets):
            raise ValueError("图片品类作用域数量与提取图片数量不一致")
        if self.engine == ImageExtractionEngine.AI:
            assert self.ai is not None
            return await self.ai.extract_many(
                targets,
                **({"category_scopes": category_scopes} if category_scopes is not None else {}),
                max_concurrency=max_concurrency,
                return_exceptions=return_exceptions,
                on_progress=on_progress,
                include_raw=include_raw,
            )

        assert self.ocr is not None
        ocr_results = await self.ocr.extract_many(
            targets,
            max_concurrency=1,
            return_exceptions=True,
            on_progress=on_progress,
            include_raw=True,
            stop_on_error=self.failure_policy == OcrFailurePolicy.STRICT,
        )
        if self.failure_policy == OcrFailurePolicy.STRICT:
            if not return_exceptions:
                error = next((item for item in ocr_results if isinstance(item, BaseException)), None)
                if error:
                    raise error
            return ocr_results

        failed_indexes = [
            index for index, result in enumerate(ocr_results)
            if isinstance(result, BaseException)
        ]
        if not failed_indexes:
            return ocr_results
        assert self.ai is not None
        async def fallback_progress(
            index: int,
            _total: int,
            event: str,
            detail: str,
        ) -> None:
            if on_progress is None:
                return
            result = on_progress(
                failed_indexes[index],
                len(targets),
                event,
                f"AI 回退：{detail}",
            )
            if inspect.isawaitable(result):
                await result

        ai_results = await self.ai.extract_many(
            [targets[index] for index in failed_indexes],
            **({"category_scopes": [category_scopes[index] for index in failed_indexes]}
               if category_scopes is not None else {}),
            max_concurrency=max_concurrency,
            return_exceptions=True,
            on_progress=fallback_progress,
            include_raw=True,
        )
        for index, ai_result in zip(failed_indexes, ai_results, strict=True):
            ocr_error = ocr_results[index]
            if isinstance(ai_result, BaseException):
                combined = RuntimeError(f"{ocr_error}；AI 回退也失败：{ai_result}")
                if not return_exceptions:
                    raise combined
                ocr_results[index] = combined
                continue
            if not isinstance(ai_result, ExtractionOutput):
                raise TypeError("AI Markdown 提取未返回 ExtractionOutput")
            diagnostic_files: dict[str, str] = {}
            if isinstance(ocr_error, OcrExtractionError):
                failure_path = ocr_error.diagnostic_dir / "失败诊断.json"
                if failure_path.is_file():
                    diagnostic_files["ocr_failure"] = str(failure_path)
            ocr_results[index] = ExtractionOutput(
                parameters=ai_result.parameters,
                markdown=ai_result.markdown,
                requested_engine="ocr",
                actual_engine="ai",
                fallback_reason=str(ocr_error),
                diagnostics={"ocr_error": str(ocr_error), "fallback": "ai"},
                diagnostic_files=diagnostic_files,
            )
        return ocr_results

    def prompt_signature(self, category: str, category_scope: CategoryScope = None) -> str | None:
        """纯 OCR 无 AI 提示词；AI 主路径和回退路径共用同一版本。"""
        return self.ai.prompt_signature(category, category_scope) if self.ai else None
