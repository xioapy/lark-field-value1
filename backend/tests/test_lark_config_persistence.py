import json
from datetime import datetime

from api import config as config_api
from models.task import ConfigUpdate, ModelSettings, ParameterImageDefaults


def test_partial_lark_update_preserves_unsubmitted_values(tmp_path, monkeypatch):
    monkeypatch.setattr(config_api.settings, "CONFIG_DIR", tmp_path)
    config_api.save_lark_config(
        {
            "app_id": "existing-app-id",
            "app_secret": "existing-secret",
            "default_color": "basetoken-table-bg-yellow-02",
            "tables_cache": [{"table_id": "tbl-existing"}],
        }
    )

    config_api.update_config(
        ConfigUpdate(
            lark={"default_color": "basetoken-table-bg-purple-02"}
        )
    )

    stored = json.loads((tmp_path / "lark.json").read_text(encoding="utf-8"))
    assert stored["app_id"] == "existing-app-id"
    assert stored["app_secret"] == "existing-secret"
    assert stored["tables_cache"] == [{"table_id": "tbl-existing"}]
    assert stored["default_color_token"] == "basetoken-table-bg-purple-02"


def test_lark_config_uses_prd_storage_contract(tmp_path, monkeypatch):
    monkeypatch.setattr(config_api.settings, "CONFIG_DIR", tmp_path)

    config_api.save_lark_config(
        {
            "app_id": "app-id",
            "app_secret": "secret",
            "default_color": "basetoken-table-bg-purple-02",
            "tables_cache": [],
        }
    )

    stored = json.loads((tmp_path / "lark.json").read_text(encoding="utf-8"))
    assert "default_color" not in stored
    assert stored["default_color_token"] == "basetoken-table-bg-purple-02"
    assert stored["updated_at"].endswith("Z")
    datetime.fromisoformat(stored["updated_at"].replace("Z", "+00:00"))


def test_load_lark_config_migrates_legacy_color_key(tmp_path, monkeypatch):
    monkeypatch.setattr(config_api.settings, "CONFIG_DIR", tmp_path)
    (tmp_path / "lark.json").write_text(
        json.dumps(
            {
                "app_id": "legacy-app",
                "app_secret": "legacy-secret",
                "default_color": "yellow",
                "tables_cache": [],
            }
        ),
        encoding="utf-8",
    )

    loaded = config_api.load_lark_config()

    assert loaded["app_id"] == "legacy-app"
    assert loaded["default_color"] == "yellow"


def test_model_defaults_persist_independently_from_lark_config(tmp_path, monkeypatch):
    monkeypatch.setattr(config_api.settings, "CONFIG_DIR", tmp_path)
    defaults = ModelSettings.model_validate({
        "image_extraction": {"model": "qwen3.7-plus", "temperature": 0.2},
        "field_mapping": {"model": "qwen3.7-flash", "temperature": 0.3},
        "schema_classification": {"model": "qwen3.7-flash", "temperature": 0.4},
        "merge": {"model": "deepseek-v4-pro", "thinking_enabled": False, "temperature": 0.5},
    })
    config_api.save_model_defaults(defaults)

    assert (tmp_path / "model_defaults.json").is_file()
    assert config_api.load_model_defaults() == defaults


def test_parameter_image_defaults_persist_complete_extraction_profile(tmp_path, monkeypatch):
    monkeypatch.setattr(config_api.settings, "CONFIG_DIR", tmp_path)
    defaults = ParameterImageDefaults(
        image_extraction_engine="ocr",
        ocr_failure_policy="ai_fallback",
        image_concurrency=9,
    )
    config_api.save_parameter_image_defaults(defaults)
    assert config_api.load_parameter_image_defaults() == defaults
