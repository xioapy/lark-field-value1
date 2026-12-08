"""长图模型请求并发控制测试。"""

import asyncio
import time
from contextlib import asynccontextmanager

import pytest
from langchain_core.messages import AIMessageChunk

from features.parameter_extraction import parameter_extractor as extractor_module
from features.parameter_extraction.parameter_extractor import EmptyModelOutputError, ParameterExtractor


@pytest.fixture(autouse=True)
def reset_model_gates():
    with extractor_module._MODEL_GATES_LOCK:
        extractor_module._MODEL_GATES.clear()
    yield
    with extractor_module._MODEL_GATES_LOCK:
        extractor_module._MODEL_GATES.clear()


def _fake_extractor(model: str, llm):
    extractor = object.__new__(ParameterExtractor)
    extractor.model = model
    extractor.json_llm = llm
    extractor._build_message = lambda image_path, category: (image_path, category)
    extractor._parse_result = lambda result, category: [result]
    return extractor


@pytest.mark.asyncio
async def test_extract_many_limits_concurrency_and_preserves_order():
    extractor = object.__new__(ParameterExtractor)
    active = 0
    peak = 0

    async def fake_extract(image_path: str, category: str = ""):
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        await asyncio.sleep(0.01 if image_path == "2.jpg" else 0.02)
        active -= 1
        return [f"{category}:{image_path}"]

    extractor.extract = fake_extract
    targets = [(f"{index}.jpg", f"分类{index}") for index in range(5)]

    results = await extractor.extract_many(targets, max_concurrency=2)

    assert peak == 2
    assert results == [[f"分类{index}:{index}.jpg"] for index in range(5)]


@pytest.mark.asyncio
async def test_extract_many_rejects_invalid_concurrency():
    extractor = object.__new__(ParameterExtractor)

    with pytest.raises(ValueError, match="最大并发数"):
        await extractor.extract_many([("1.jpg", "分类")], max_concurrency=0)


@pytest.mark.asyncio
async def test_extract_many_cancels_other_requests_when_one_fails():
    extractor = object.__new__(ParameterExtractor)
    cancelled: set[str] = set()

    async def fake_extract(image_path: str, category: str = ""):
        if image_path == "失败.jpg":
            await asyncio.sleep(0.01)
            raise RuntimeError("模型请求失败")
        try:
            await asyncio.sleep(1)
        except asyncio.CancelledError:
            cancelled.add(image_path)
            raise
        return [category]

    extractor.extract = fake_extract

    with pytest.raises(RuntimeError, match="模型请求失败"):
        await extractor.extract_many(
            [("失败.jpg", "分类A"), ("等待.jpg", "分类B")],
            max_concurrency=2,
        )

    assert cancelled == {"等待.jpg"}


@pytest.mark.asyncio
async def test_extract_many_settled_mode_keeps_order_and_exceptions():
    extractor = object.__new__(ParameterExtractor)

    async def fake_extract(image_path: str, category: str = ""):
        if image_path == "失败.jpg":
            raise RuntimeError("模型请求失败")
        return [f"{category}:{image_path}"]

    extractor.extract = fake_extract
    results = await extractor.extract_many(
        [("成功.jpg", "分类A"), ("失败.jpg", "分类B")],
        max_concurrency=2,
        return_exceptions=True,
    )

    assert results[0] == ["分类A:成功.jpg"]
    assert isinstance(results[1], RuntimeError)
    assert str(results[1]) == "模型请求失败"


@pytest.mark.asyncio
async def test_extract_many_reports_each_image_completion_immediately():
    extractor = object.__new__(ParameterExtractor)
    events: list[tuple[int, int, str, str]] = []

    async def fake_extract(
        image_path: str,
        category: str = "",
        on_retry=None,
        on_request=None,
    ):
        if on_request:
            await on_request("started", 1, 1, "模型请求已发送")
        await asyncio.sleep(0.01 if image_path == "快.jpg" else 0.03)
        if on_request:
            await on_request("completed", 1, 1, "模型请求完成")
        return [f"{category}:{image_path}"]

    async def on_progress(index: int, total: int, event: str, message: str):
        events.append((index, total, event, message))

    extractor.extract = fake_extract
    results = await extractor.extract_many(
        [("慢.jpg", "分类A"), ("快.jpg", "分类B")],
        max_concurrency=2,
        on_progress=on_progress,
    )

    assert results == [["分类A:慢.jpg"], ["分类B:快.jpg"]]
    assert [(index, event) for index, _, event, _ in events] == [
        (0, "started"),
        (0, "llm_request_started"),
        (1, "started"),
        (1, "llm_request_started"),
        (1, "llm_request_completed"),
        (1, "completed"),
        (0, "llm_request_completed"),
        (0, "completed"),
    ]


@pytest.mark.asyncio
async def test_extract_reports_retry_and_uses_application_retry_limit(monkeypatch):
    attempts = 0
    retries: list[tuple[int, int, float, str]] = []
    requests: list[tuple[str, int, int, str]] = []

    class FlakyLlm:
        async def astream(self, _messages):
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise OSError("temporary upstream connection error")
            yield "ok"

    extractor = object.__new__(ParameterExtractor)
    extractor.model = "qwen3.8-max"
    extractor.json_llm = FlakyLlm()
    extractor._build_message = lambda _path, _category: "message"
    extractor._parse_result = lambda result, _category: [result]
    monkeypatch.setattr(extractor_module.settings, "DASHSCOPE_MAX_RETRIES", 1)
    monkeypatch.setattr(extractor_module.settings, "DASHSCOPE_RETRY_BACKOFF_MAX", 0)
    monkeypatch.setattr(extractor_module.settings, "DASHSCOPE_TOTAL_TIMEOUT", 60)

    async def on_retry(attempt: int, max_attempts: int, delay: float, error: Exception):
        retries.append((attempt, max_attempts, delay, str(error)))

    async def on_request(phase: str, attempt: int, max_attempts: int, detail: str):
        requests.append((phase, attempt, max_attempts, detail))

    assert await extractor.extract(
        "参数图.jpg", on_retry=on_retry, on_request=on_request
    ) == ["ok"]
    assert attempts == 2
    assert retries == [(1, 2, 0.0, "temporary upstream connection error")]
    assert [(phase, attempt, maximum) for phase, attempt, maximum, _ in requests] == [
        ("started", 1, 2),
        ("failed", 1, 2),
        ("started", 2, 2),
        ("completed", 2, 2),
    ]


@pytest.mark.asyncio
async def test_empty_stream_output_enters_existing_request_retry(monkeypatch):
    attempts = 0
    retries: list[Exception] = []

    class EmptyThenValidLlm:
        async def astream(self, _messages):
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                yield AIMessageChunk(
                    content="",
                    response_metadata={"finish_reason": "stop", "request_id": "req-1"},
                )
                return
            yield AIMessageChunk(content='{"parameters":[]}')

    extractor = object.__new__(ParameterExtractor)
    extractor.model = "qwen3.8-max"
    extractor.json_llm = EmptyThenValidLlm()
    extractor._build_message = lambda _path, _category: "message"
    monkeypatch.setattr(extractor_module.settings, "DASHSCOPE_MAX_RETRIES", 1)
    monkeypatch.setattr(extractor_module.settings, "DASHSCOPE_RETRY_BACKOFF_MAX", 0)
    monkeypatch.setattr(extractor_module.settings, "DASHSCOPE_TOTAL_TIMEOUT", 60)
    monkeypatch.setattr(extractor_module.settings, "LLM_REQUEST_START_INTERVAL_MS", 0)

    async def on_retry(_attempt, _maximum, _delay, error):
        retries.append(error)

    assert await extractor.extract("参数图.jpg", on_retry=on_retry) == []
    assert attempts == 2
    assert len(retries) == 1
    assert isinstance(retries[0], EmptyModelOutputError)
    assert retries[0].diagnostics.finish_reason == "stop"
    assert retries[0].diagnostics.response_length == 0
    assert retries[0].diagnostics.last_chunk_metadata == {
        "finish_reason": "stop",
        "request_id": "req-1",
    }


def test_retry_delay_uses_exponential_ceiling_and_random_jitter(monkeypatch):
    monkeypatch.setattr(extractor_module.settings, "DASHSCOPE_RETRY_BACKOFF_MAX", 8)
    monkeypatch.setattr(extractor_module.settings, "DASHSCOPE_RETRY_JITTER_MIN", 0.2)
    sampled: list[tuple[float, float]] = []

    def fake_uniform(floor: float, ceiling: float) -> float:
        sampled.append((floor, ceiling))
        return ceiling - 0.1

    monkeypatch.setattr(extractor_module.random, "uniform", fake_uniform)

    assert ParameterExtractor._retry_delay(3, remaining=20) == 3.9
    assert sampled == [(0.2, 4.0)]


@pytest.mark.asyncio
async def test_stream_keeps_receiving_after_first_content_exceeds_first_chunk_timeout(monkeypatch):
    class SlowAfterFirstChunk:
        async def astream(self, _messages):
            yield "{\"parameters\":"
            await asyncio.sleep(1.05)
            yield "[]}"

    extractor = object.__new__(ParameterExtractor)
    extractor.json_llm = SlowAfterFirstChunk()
    monkeypatch.setattr(extractor_module.settings, "DASHSCOPE_REQUEST_TIMEOUT", 1)

    result = await extractor._invoke_image_stream(
        ["message"], extractor_module.time.monotonic() + 2
    )

    assert result == '{"parameters":[]}'


@pytest.mark.asyncio
async def test_json_generation_abort_retries_and_resets_total_window_once(monkeypatch):
    attempts: list[float] = []
    clock = 0.0

    def fake_monotonic() -> float:
        nonlocal clock
        clock += 1.0
        return clock

    json_abort = RuntimeError(
        "<400> InternalError.Algo.InvalidParameter: Model output became abnormal "
        "while generating a JSON response for response_format."
    )

    extractor = object.__new__(ParameterExtractor)
    extractor.model = "qwen3.8-max"

    async def fake_stream(_messages, deadline):
        attempts.append(deadline)
        if len(attempts) == 1:
            raise json_abort
        return "ok"

    extractor._invoke_image_stream = fake_stream
    monkeypatch.setattr(extractor_module.time, "monotonic", fake_monotonic)
    monkeypatch.setattr(extractor_module.settings, "DASHSCOPE_MAX_RETRIES", 1)
    monkeypatch.setattr(extractor_module.settings, "DASHSCOPE_RETRY_BACKOFF_MAX", 0)
    monkeypatch.setattr(extractor_module.settings, "DASHSCOPE_TOTAL_TIMEOUT", 60)

    assert await extractor._invoke_image_with_retries(["message"], "参数图.jpg", None) == "ok"
    assert len(attempts) == 2
    assert attempts[1] > attempts[0]


@pytest.mark.asyncio
async def test_json_generation_abort_retries_at_most_three_times(monkeypatch):
    attempts = 0
    json_abort = RuntimeError(
        "<400> InternalError.Algo.InvalidParameter: Model output became abnormal "
        "while generating a JSON response for response_format."
    )

    extractor = object.__new__(ParameterExtractor)
    extractor.model = "qwen3.8-max"

    async def fake_stream(_messages, _deadline):
        nonlocal attempts
        attempts += 1
        raise json_abort

    extractor._invoke_image_stream = fake_stream
    monkeypatch.setattr(extractor_module.settings, "DASHSCOPE_MAX_RETRIES", 5)
    monkeypatch.setattr(
        extractor_module.settings,
        "DASHSCOPE_JSON_GENERATION_MAX_RETRIES",
        3,
    )
    monkeypatch.setattr(extractor_module.settings, "DASHSCOPE_RETRY_BACKOFF_MAX", 0)
    monkeypatch.setattr(extractor_module.settings, "DASHSCOPE_TOTAL_TIMEOUT", 60)

    with pytest.raises(RuntimeError, match="InternalError.Algo.InvalidParameter"):
        await extractor._invoke_image_with_retries(["message"], "参数图.jpg", None)

    # 1 次初始请求 + 3 次 JSON Mode 异常重试。
    assert attempts == 4


def test_retry_delay_respects_five_second_jitter_floor(monkeypatch):
    monkeypatch.setattr(extractor_module.settings, "DASHSCOPE_RETRY_BACKOFF_MAX", 8)
    monkeypatch.setattr(extractor_module.settings, "DASHSCOPE_RETRY_JITTER_MIN", 5)
    sampled: list[tuple[float, float]] = []

    def fake_uniform(floor: float, ceiling: float) -> float:
        sampled.append((floor, ceiling))
        return 6.0

    monkeypatch.setattr(extractor_module.random, "uniform", fake_uniform)

    assert ParameterExtractor._retry_delay(1, remaining=20) == 6.0
    assert sampled == [(5.0, 8.0)]


@pytest.mark.asyncio
async def test_model_gate_spaces_initial_request_starts(monkeypatch):
    monkeypatch.setattr(extractor_module.settings, "LLM_REQUEST_START_INTERVAL_MS", 30)
    gate = extractor_module.ModelRequestGate(limit=3)
    starts: list[float] = []

    async def invoke() -> None:
        async with gate:
            starts.append(extractor_module.time.monotonic())

    await asyncio.gather(*(invoke() for _ in range(3)))

    assert starts == sorted(starts)
    assert starts[1] - starts[0] >= 0.015
    assert starts[2] - starts[1] >= 0.015


@pytest.mark.asyncio
async def test_model_gate_wait_does_not_consume_image_timeout(monkeypatch):
    extractor = object.__new__(ParameterExtractor)
    extractor.model = "queued-model"
    deadlines = []

    @asynccontextmanager
    async def slow_gate(_model):
        await asyncio.sleep(0.05)
        yield

    async def fake_stream(_messages, deadline):
        deadlines.append(deadline)
        assert deadline > time.monotonic()
        return "ok"

    monkeypatch.setattr(extractor_module, "get_model_request_gate", slow_gate)
    extractor._invoke_image_stream = fake_stream
    window = extractor_module._RequestWindow(time.monotonic() + 0.02)

    assert await extractor._invoke_image_with_retries(["message"], "图.jpg", None, window) == "ok"
    assert len(deadlines) == 1


@pytest.mark.asyncio
async def test_same_model_extractors_share_process_wide_gate(monkeypatch):
    active = 0
    peak = 0

    class FakeLlm:
        async def astream(self, messages):
            nonlocal active, peak
            active += 1
            peak = max(peak, active)
            await asyncio.sleep(0.02)
            yield messages[0][0]
            active -= 1

    monkeypatch.setattr(extractor_module.settings, "LLM_MAX_CONCURRENCY", 2)
    monkeypatch.setattr(extractor_module.settings, "LLM_REQUEST_START_INTERVAL_MS", 0)
    with extractor_module._MODEL_GATES_LOCK:
        extractor_module._MODEL_GATES.clear()
    first = _fake_extractor("qwen3.8-max", FakeLlm())
    second = _fake_extractor("qwen3.8-max", FakeLlm())

    await asyncio.gather(
        first.extract_many(
            [(f"a{index}.jpg", "A") for index in range(3)],
            max_concurrency=3,
        ),
        second.extract_many(
            [(f"b{index}.jpg", "B") for index in range(3)],
            max_concurrency=3,
        ),
    )

    assert peak == 2


@pytest.mark.asyncio
async def test_different_models_use_independent_gates(monkeypatch):
    active = 0
    peak = 0

    class FakeLlm:
        async def astream(self, messages):
            nonlocal active, peak
            active += 1
            peak = max(peak, active)
            await asyncio.sleep(0.02)
            yield messages[0][0]
            active -= 1

    monkeypatch.setattr(extractor_module.settings, "LLM_MAX_CONCURRENCY", 1)
    monkeypatch.setattr(extractor_module.settings, "LLM_REQUEST_START_INTERVAL_MS", 0)
    with extractor_module._MODEL_GATES_LOCK:
        extractor_module._MODEL_GATES.clear()
    first = _fake_extractor("qwen3.8-max", FakeLlm())
    second = _fake_extractor("qwen3.7-plus", FakeLlm())

    await asyncio.gather(
        first.extract_many([("a.jpg", "A")], max_concurrency=1),
        second.extract_many([("b.jpg", "B")], max_concurrency=1),
    )

    assert peak == 2


def test_dashscope_client_has_queue_timeout_request_timeout_and_retries(monkeypatch):
    captured: list[dict] = []

    class FakeChatOpenAI:
        def __init__(self, **kwargs):
            captured.append(kwargs)

        def bind(self, **_kwargs):
            return self

    monkeypatch.setattr(extractor_module, "ChatOpenAI", FakeChatOpenAI)
    monkeypatch.setattr(extractor_module.settings, "DASHSCOPE_WAIT_TIMEOUT", 30)
    monkeypatch.setattr(extractor_module.settings, "DASHSCOPE_REQUEST_TIMEOUT", 150)
    monkeypatch.setattr(extractor_module.settings, "DASHSCOPE_MAX_RETRIES", 5)
    ParameterExtractor(model="qwen3.8-max", api_key="test-key")

    assert len(captured) == 2
    assert captured[0]["default_headers"] == {"X-DashScope-Wait-Timeout": "30"}
    assert captured[0]["request_timeout"] == 150
    assert captured[0]["max_retries"] == 5
    assert captured[1]["max_retries"] == 0


def test_deepseek_vision_client_uses_deepseek_environment_configuration(monkeypatch):
    captured: list[dict] = []

    class FakeChatOpenAI:
        def __init__(self, **kwargs):
            captured.append(kwargs)

        def bind(self, **_kwargs):
            return self

    monkeypatch.setattr(extractor_module, "ChatOpenAI", FakeChatOpenAI)
    monkeypatch.setattr(extractor_module.settings, "DEEPSEEK_API_KEY", "deepseek-test-key")
    monkeypatch.setattr(extractor_module.settings, "DEEPSEEK_BASE_URL", "https://api.deepseek.example")
    ParameterExtractor(model="deepseek-v4-flash-vision-exp")

    assert len(captured) == 2
    assert captured[0]["api_key"] == "deepseek-test-key"
    assert captured[0]["base_url"] == "https://api.deepseek.example"
    assert "default_headers" not in captured[0]
    assert captured[1]["max_retries"] == 0
