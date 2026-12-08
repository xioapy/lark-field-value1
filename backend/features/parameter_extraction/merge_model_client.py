"""Markdown 合并模型的统一 OpenAI-compatible 客户端。"""

from __future__ import annotations

import asyncio
from typing import Any

from langchain_core.messages import HumanMessage, SystemMessage
from langchain_openai import ChatOpenAI

from config import settings
from llm_config import MERGE_MODEL_OPTIONS, normalize_merge_model


class MergeModelError(RuntimeError):
    pass


def _content_text(value: Any) -> str:
    content = value.content if hasattr(value, "content") else value
    if isinstance(content, list):
        return "".join(
            item.get("text", "") if isinstance(item, dict) else str(item)
            for item in content
        ).strip()
    return str(content or "").strip()


class MergeModelClient:
    """对 DeepSeek 与百炼模型提供相同的文本/JSON 调用接口。"""

    def __init__(
        self,
        model: str,
        *,
        thinking_enabled: bool = True,
        reasoning_effort: str = "high",
        temperature: float = 0,
    ) -> None:
        self.model = normalize_merge_model(model)
        self.thinking_enabled = thinking_enabled
        self.reasoning_effort = reasoning_effort
        option = next(item for item in MERGE_MODEL_OPTIONS if item["id"] == self.model)
        self.provider = str(option["provider"])
        self.context_window = int(option["context_window"])

        if self.provider == "deepseek":
            api_key = settings.DEEPSEEK_API_KEY
            base_url = settings.DEEPSEEK_BASE_URL
            if not api_key:
                raise MergeModelError("DeepSeek 未配置：请在后端环境变量设置 DEEPSEEK_API_KEY")
            extra_body: dict[str, Any] = {}
            if thinking_enabled:
                extra_body = {"thinking": {"type": "enabled"}}
        else:
            api_key = settings.DASHSCOPE_API_KEY
            base_url = settings.DASHSCOPE_BASE_URL
            if not api_key:
                raise MergeModelError("百炼未配置：请在后端环境变量设置 DASHSCOPE_API_KEY")
            extra_body = (
                {"enable_thinking": True}
                if thinking_enabled else {}
            )

        kwargs: dict[str, Any] = {
            "model": self.model,
            "api_key": api_key,
            "base_url": base_url,
            "temperature": temperature,
            "request_timeout": settings.MERGE_REQUEST_TIMEOUT,
            # 由本服务统一重试，便于把格式错误和请求错误纳入同一批次检查点。
            "max_retries": 0,
        }
        if self.provider == "deepseek" and thinking_enabled:
            kwargs["reasoning_effort"] = reasoning_effort
        if extra_body:
            kwargs["extra_body"] = extra_body
        self.llm = ChatOpenAI(**kwargs)

    async def _invoke(self, messages: list[Any], *, json_output: bool) -> str:
        llm = self.llm.bind(response_format={"type": "json_object"}) if json_output else self.llm
        last_error: BaseException | None = None
        for attempt in range(settings.MERGE_MAX_RETRIES + 1):
            try:
                return _content_text(await llm.ainvoke(messages))
            except BaseException as error:
                last_error = error
                if attempt >= settings.MERGE_MAX_RETRIES:
                    break
                await asyncio.sleep(min(2 ** attempt, 4))
        raise MergeModelError(f"合并模型 {self.model} 请求失败：{last_error}") from last_error

    async def complete_text(self, system: str, prompt: str) -> str:
        return await self._invoke(
            [SystemMessage(content=system), HumanMessage(content=prompt)],
            json_output=False,
        )

    async def complete_json(self, system: str, prompt: str) -> str:
        return await self._invoke(
            [SystemMessage(content=system), HumanMessage(content=prompt)],
            json_output=True,
        )
