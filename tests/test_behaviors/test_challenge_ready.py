from collections.abc import Callable
from unittest.mock import Mock

import pytest
from google.protobuf.message import Message

from DBDofusUnity.datas.protos.non_obf.game.challenge_pb2 import ChallengeReadyRequest
from DBDofusUnity.datas.protos.non_obf.game.gamemap_pb2 import FightMapInformationEvent
from src.core.bot.bot import Bot


@pytest.mark.parametrize("multiplayer", [False, True])
def test_challenge_ready_waits_for_expected_fighters(
    runtime_bot: Bot, monkeypatch: pytest.MonkeyPatch, multiplayer: bool
) -> None:
    sent: list[Message] = []
    callbacks: list[Callable[[], None]] = []
    session = runtime_bot.game_session_behavior
    state = runtime_bot.game_state
    runtime_bot.event_manager.on_send_game_callback = sent.append
    monkeypatch.setattr(session, "run_timer", lambda _delay, callback: callbacks.append(callback))
    state.expected_party_fighter_ids = frozenset({state.player.character_id, 21, 22}) if multiplayer else None

    session.run()
    runtime_bot.event_manager.process_msg(FightMapInformationEvent())
    callbacks.pop(0)()

    if multiplayer:
        assert not any(isinstance(message, ChallengeReadyRequest) for message in sent)
        monkeypatch.setitem(state.entity.actor_fight_by_id, 21, Mock())
        callbacks.pop(0)()
        assert not any(isinstance(message, ChallengeReadyRequest) for message in sent)
        monkeypatch.setitem(state.entity.actor_fight_by_id, 22, Mock())
        callbacks.pop(0)()

    assert sum(isinstance(message, ChallengeReadyRequest) for message in sent) == 1
    assert not callbacks


def test_challenge_ready_is_cancelled_when_the_multiplayer_preparation_ends(
    runtime_bot: Bot, monkeypatch: pytest.MonkeyPatch
) -> None:
    sent: list[Message] = []
    callbacks: list[Callable[[], None]] = []
    session = runtime_bot.game_session_behavior
    state = runtime_bot.game_state
    runtime_bot.event_manager.on_send_game_callback = sent.append
    monkeypatch.setattr(session, "run_timer", lambda _delay, callback: callbacks.append(callback))
    state.expected_party_fighter_ids = frozenset({state.player.character_id, 21})

    session.run()
    runtime_bot.event_manager.process_msg(FightMapInformationEvent())
    callbacks.pop(0)()
    state.expected_party_fighter_ids = None
    callbacks.pop(0)()

    assert not any(isinstance(message, ChallengeReadyRequest) for message in sent)
    assert not callbacks
