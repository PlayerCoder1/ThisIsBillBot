from datetime import datetime
from unittest.mock import Mock

import pytest
import schedule
from ankama_launcher_emulator.interfaces.schedule_profile import ScheduleProfile, TimeSlot

from src.controller.bot_config import BotConfig
from src.core.bot.lifecycle import scheduler
from src.core.bot.lifecycle.scheduler import BotScheduler


@pytest.mark.parametrize("quarantined", [False, True])
def test_starts_sunday_session_after_midnight(
    bot_scheduler: BotScheduler, monkeypatch: pytest.MonkeyPatch, quarantined: bool
) -> None:
    now = datetime(2026, 12, 7, 0, 15)

    class FixedClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now

    profile = ScheduleProfile(slots_by_day={"6": [TimeSlot(start="23:30", end="01:00")]})
    jobs = schedule.Scheduler()
    monkeypatch.setattr(scheduler, "datetime", FixedClock)
    monkeypatch.setattr(scheduler.schedule, "every", jobs.every)
    monkeypatch.setattr(scheduler.schedule, "cancel_job", jobs.cancel_job)
    monkeypatch.setattr(scheduler.random, "randint", lambda *_: 0)
    monkeypatch.setattr(scheduler.ScheduleProfileController, "get_profile", Mock(return_value=profile))
    record = Mock(quarantine_reason="Banned" if quarantined else None)
    monkeypatch.setattr(scheduler.BotStorageController, "get_record", Mock(return_value=record))
    monkeypatch.setattr(bot_scheduler, "get_bot_config", lambda: BotConfig(schedule_profile="A"))
    launch = Mock()
    monkeypatch.setattr(bot_scheduler.shared_signals.launch_account, "emit", launch)
    started = Mock()
    bot_scheduler.on_session_started = started

    try:
        bot_scheduler.start()
        if quarantined:
            started.assert_not_called()
            launch.assert_not_called()
        else:
            started.assert_called_once_with(datetime(2026, 12, 6, 23, 30), datetime(2026, 12, 7, 1))
            launch.assert_called_once_with(bot_scheduler.account.apikey.login)
    finally:
        bot_scheduler.stop()


@pytest.mark.parametrize("now", [datetime(2026, 12, 5, 17, 30, 25), datetime(2026, 12, 7, 1, 0, 25)])
def test_start_and_restart_skip_expired_slots(
    bot_scheduler: BotScheduler, monkeypatch: pytest.MonkeyPatch, now: datetime
) -> None:
    class FixedClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now

    bot_scheduler._randomized_slots_by_day = {
        5: [scheduler.RandomizedSlot(start="16:00", end="17:30")],
        6: [scheduler.RandomizedSlot(start="23:30", end="01:00")],
    }
    monkeypatch.setattr(scheduler, "datetime", FixedClock)
    monkeypatch.setattr(bot_scheduler, "_schedule_profile_jobs", Mock())
    monkeypatch.setattr(bot_scheduler, "_is_quarantined", lambda: False)
    monkeypatch.setattr(bot_scheduler, "get_bot_config", lambda: BotConfig(schedule_profile="A"))
    launch = Mock()
    monkeypatch.setattr(bot_scheduler.shared_signals.launch_account, "emit", launch)
    started = Mock()
    bot_scheduler.on_session_started = started

    bot_scheduler.start()
    bot_scheduler._planned_restart_bot()

    started.assert_not_called()
    launch.assert_not_called()
