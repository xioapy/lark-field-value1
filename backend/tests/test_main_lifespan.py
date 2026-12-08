import asyncio
import main


def test_lifespan_does_not_wait_for_history_backfill(monkeypatch):
    events: list[str] = []

    class FakeThread:
        def __init__(self, *, target, name, daemon):
            assert target is main._run_history_backfills
            assert name == "history-data-backfill"
            assert daemon is True

        def start(self):
            events.append("background-started")

    monkeypatch.setattr(main, "init_db", lambda: events.append("db-initialized"))
    monkeypatch.setattr(main, "_run_initial_migrations", lambda: events.append("migrated"))
    monkeypatch.setattr(main, "Thread", FakeThread)
    monkeypatch.setattr(
        "features.parameter_extraction.ocr_extractor.OcrMarkdownExtractor.validate_environment",
        lambda: "mineru",
    )

    async def run():
        async with main.lifespan(main.app):
            assert events == ["db-initialized", "migrated", "background-started"]

    asyncio.run(run())


def test_lifespan_stops_global_scan_scheduler(monkeypatch):
    events = []

    async def scheduler():
        try:
            events.append("started")
            await asyncio.Event().wait()
        finally:
            events.append("stopped")

    monkeypatch.setattr(main, "init_db", lambda: None)
    monkeypatch.setattr(main, "_run_initial_migrations", lambda: None)
    monkeypatch.setattr(main, "_run_history_backfills", lambda: None)
    monkeypatch.setattr(main, "_run_global_scan_schedule", scheduler)
    monkeypatch.setattr(
        "features.parameter_extraction.ocr_extractor.OcrMarkdownExtractor.validate_environment",
        lambda: "mineru",
    )

    async def run():
        async with main.lifespan(main.app):
            await asyncio.sleep(0)
            assert events == ["started"]
        assert events == ["started", "stopped"]

    asyncio.run(run())
