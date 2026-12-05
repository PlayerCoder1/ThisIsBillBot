from datetime import datetime, timezone
from pathlib import Path

from src.services.user_activity import UserActivityEntry, UserActivityFile, UserActivityService


def test_activity_history_is_bounded_and_keeps_newest_entries(user_activity_path: Path) -> None:
    initial_entries = tuple(
        UserActivityEntry(
            happened_at=datetime.now(timezone.utc),
            severity="info",
            message=f"event-{index}",
            login="bot@example.com",
        )
        for index in range(500)
    )
    user_activity_path.write_text(UserActivityFile(entries=initial_entries).model_dump_json(), encoding="utf-8")
    service = UserActivityService()
    service.record("info", "event-500", login="bot@example.com")

    service.close()
    entries = service.recent()

    assert len(entries) == 500
    assert entries[0].message == "event-1"
    assert entries[-1].message == "event-500"
    assert len(UserActivityFile.model_validate_json(user_activity_path.read_text()).entries) == 500


def test_corrupt_activity_history_does_not_interrupt_recording(user_activity_path: Path) -> None:
    user_activity_path.write_text("not-json", encoding="utf-8")
    service = UserActivityService()
    service.record("info", "safe event")

    service.close()
    assert service.recent()[0].message == "safe event"
    assert UserActivityFile.model_validate_json(user_activity_path.read_text()).entries[0].message == "safe event"
