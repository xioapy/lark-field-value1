from pathlib import Path
from types import SimpleNamespace

from features.lark_sync import design_sync_trigger


def test_immediate_design_sync_starts_configured_powershell_process(tmp_path, monkeypatch):
    script = tmp_path / "scripts" / "design_sync.ps1"
    config = tmp_path / "data" / "design-sync" / "config.json"
    script.parent.mkdir(parents=True)
    config.parent.mkdir(parents=True)
    script.write_text("", encoding="utf-8")
    config.write_text("{}", encoding="utf-8")
    launched = []
    monkeypatch.setattr(design_sync_trigger.os, "name", "nt")
    monkeypatch.setattr(design_sync_trigger.settings, "BASE_DIR", tmp_path)
    monkeypatch.setattr(design_sync_trigger.shutil, "which", lambda _name: "C:/PowerShell/pwsh.exe")
    monkeypatch.setattr(
        design_sync_trigger.subprocess,
        "Popen",
        lambda *args, **kwargs: launched.append((args, kwargs)) or SimpleNamespace(),
    )

    assert design_sync_trigger.request_design_sync()
    command = launched[0][0][0]
    assert command[0] == "C:/PowerShell/pwsh.exe"
    assert command[-2:] == ["-Action", "Run"]
    assert Path(launched[0][1]["cwd"]) == tmp_path


def test_immediate_design_sync_is_optional_when_not_configured(tmp_path, monkeypatch):
    monkeypatch.setattr(design_sync_trigger.os, "name", "nt")
    monkeypatch.setattr(design_sync_trigger.settings, "BASE_DIR", tmp_path)
    monkeypatch.setattr(design_sync_trigger.shutil, "which", lambda _name: "C:/PowerShell/pwsh.exe")

    assert not design_sync_trigger.request_design_sync()
