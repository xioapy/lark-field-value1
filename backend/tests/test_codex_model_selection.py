"""Picker pagination, strict model selection, and actual RPC config confirmation."""
from contextlib import contextmanager
import json
from pathlib import Path

import pytest

from features.field_review import codex_app_server_client as client


CATALOG = {"model": "gpt-6-sol", "displayName": "GPT-6 Sol", "hidden": False,
           "supportedReasoningEfforts": [{"reasoningEffort": "high"}], "defaultReasoningEffort": "low"}


def test_picker_queries_all_pages_and_filters_hidden(monkeypatch):
    calls = []

    def request(request_id, method, params):
        calls.append((method, params))
        if params["cursor"] is None:
            return {"data": [{**CATALOG, "hidden": True}], "nextCursor": "page2"}
        return {"data": [CATALOG], "nextCursor": None}

    @contextmanager
    def session(**kwargs):
        assert kwargs["query_models"] is True
        yield request, None, set(), None, None

    monkeypatch.setattr(client, "_app_server", session)
    result = client.get_available_models()
    assert result == {"models": [{"model": "gpt-6-sol", "display_name": "GPT-6 Sol",
                                 "supported_efforts": ["high"], "default_effort": "low"}],
                      "default_model": "gpt-6-sol", "default_effort": "high"}
    assert [method for method, _ in calls] == ["model/list", "model/list"]
    assert all(params["includeHidden"] is False for _, params in calls)


def test_picker_rejects_repeated_cursor():
    with pytest.raises(client.CodexRecommendationError, match="分页重复"):
        client._list_models(lambda *_: {"data": [], "nextCursor": "loop"})


@pytest.mark.parametrize("model,effort,actual_model,actual_effort,expected_error", [
    ("gpt-6.1-sol", "high", "gpt-6-sol", "high", "当前不可用"),
    ("gpt-6-sol", "ultra", "gpt-6-sol", "high", "不支持"),
    ("gpt-6-sol", "high", "gpt-6.1-sol", "high", "不一致"),
    ("gpt-6-sol", "high", "gpt-6-sol", "low", "不一致"),
    ("gpt-6-sol", "high", "gpt-6-sol", "high", None),
])
def test_explicit_selection_is_verified_and_actual_values_saved(tmp_path, monkeypatch, model, effort,
                                                               actual_model, actual_effort, expected_error):
    calls = []
    tmp_path.joinpath("models_cache.json").write_text(json.dumps({"models": [{"slug": "gpt-6-sol"}]}))
    allowed = ["get_task_context", "search_field_inventory", "get_field_evidence", "get_effective_mapping",
               "get_evidence_markdown", "get_evidence_image"]

    def request(request_id, method, params):
        calls.append((method, params))
        if method == "model/list":
            return {"data": [CATALOG]}
        if method == "thread/start":
            assert params["model"] == "gpt-6-sol"
            assert params["config"]["model_reasoning_effort"] == "high"
            assert params["approvalPolicy"] == "never" and params["sandbox"] == "read-only"
            return {"thread": {"id": "id"}, "model": actual_model, "reasoningEffort": actual_effort}
        if method == "mcpServerStatus/list":
            return {"data": [{"name": "field_review_readonly", "tools": {name: {"name": name} for name in allowed}}]}
        assert method == "turn/start" and params["model"] == "gpt-6-sol" and params["effort"] == "high"
        assert params["sandboxPolicy"] == {"type": "readOnly"} and params["approvalPolicy"] == "never"
        return {}

    events = iter([{"method": "item/completed", "params": {"item": {"type": "agentMessage", "text": '{"items":[]}'}}},
                   {"method": "turn/completed", "params": {"turn": {"status": "completed"}}}])

    @contextmanager
    def session(**kwargs):
        yield request, lambda: next(events), set(), tmp_path, tmp_path

    monkeypatch.setattr(client, "_app_server", session)
    if expected_error:
        with pytest.raises(client.CodexRecommendationError, match=expected_error):
            client.generate_recommendations({}, model=model, effort=effort)
        assert "turn/start" not in [method for method, _ in calls]
    else:
        result = client.generate_recommendations({}, model=model, effort=effort)
        assert result["actual_model"] == actual_model and result["actual_effort"] == actual_effort


def test_global_tools_are_eight_and_legacy_task_tools_stay_six(tmp_path, monkeypatch):
    tmp_path.joinpath("models_cache.json").write_text(json.dumps({"models": [{"slug": "gpt-6-sol"}]}))
    global_tools = {"get_group_history", "search_field_inventory", "get_field_evidence", "get_effective_mapping",
                    "get_evidence_markdown", "get_evidence_image", "get_approved_history", "get_history_coverage"}
    saw_turn = []

    def request(request_id, method, params):
        if method == "model/list":
            return {"data": [CATALOG]}
        if method == "thread/start":
            return {"thread": {"id": "id"}, "model": "gpt-6-sol", "reasoningEffort": "high"}
        if method == "mcpServerStatus/list":
            return {"data": [{"name": "field_review_readonly", "tools": {name: {"name": name} for name in global_tools}}]}
        assert method == "turn/start"
        saw_turn.append(params)
        return {}

    events = iter([{"method": "item/completed", "params": {"item": {"type": "agentMessage", "text": '{"items":[]}'}}},
                   {"method": "turn/completed", "params": {"turn": {"status": "completed"}}}])

    @contextmanager
    def session(**kwargs):
        assert kwargs["global_mode"]
        yield request, lambda: next(events), set(), tmp_path, tmp_path

    monkeypatch.setattr(client, "_app_server", session)
    client.generate_recommendations({"mode": "global", "history_mode": True}, model="gpt-6-sol", effort="high")
    assert len(saw_turn) == 1
    prompt = saw_turn[0]["input"][0]["text"]
    assert "get_approved_history" in prompt and "get_history_coverage" in prompt and "is_locked" in prompt
