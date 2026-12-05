from collections.abc import Iterator
from threading import Event, RLock
from unittest.mock import Mock

import pytest

from DBDofusUnity.datas.protos.non_obf.game.common_pb2 import FightType
from DBDofusUnity.datas.protos.non_obf.game.fight_preparation_pb2 import (
    FightJoinRequest,
    FightStartEvent,
    FightStartingEvent,
)
from src.core.behaviors.farms.fight.party_fighter_behavior import PartyFighterBehavior
from src.core.config import get_default_fight_group_lvl_limit
from src.core.states.game_state import GameState


@pytest.fixture
def fighters() -> Iterator[list[PartyFighterBehavior]]:
    fighters = []
    try:
        yield fighters
    finally:
        for fighter in reversed(fighters):
            fighter.stop()


def add_fighter(
    fighters: list[PartyFighterBehavior], character_id: int, map_id: int = 100, server_id: int = 1
) -> PartyFighterBehavior:
    owner = Mock()
    player = Mock(server_id=server_id, character_id=character_id, limited_lvl=10)
    state = GameState(
        entity=Mock(),
        fight=Mock(),
        interactive=Mock(),
        inventory=Mock(),
        map=Mock(),
        player=player,
        guild_chest=Mock(),
        sale_hotel=Mock(),
        craft=Mock(),
        server=Mock(),
        dialog=Mock(),
    )
    state.map.map_id = map_id
    state.map.is_in_map_transition = False
    state.fight.in_fight = False
    owner.event_manager.lock = RLock()
    owner.event_manager.debug_recorder = None
    fighter = PartyFighterBehavior(
        _logger=Mock(), game_state=state, event_manager=owner.event_manager, fight_behavior=Mock()
    )
    fighter.start(callback=None, parent=None)
    fighters.append(fighter)
    return fighter


def test_only_leader_can_engage_after_rendezvous(fighters: list[PartyFighterBehavior]) -> None:
    leader = add_fighter(fighters, 1)
    send = leader.event_manager.send
    assert isinstance(send, Mock)

    assert not leader.can_engage()
    assert leader.destination == 100
    send.assert_not_called()

    follower = add_fighter(fighters, 2, map_id=200)
    assert follower.members == (leader, follower)
    assert not leader.can_engage()
    send.assert_not_called()

    follower.game_state.map.map_id = 100
    follower.available = True
    assert leader.prepare_engagement(-123)
    assert not follower.prepare_engagement(-123)
    send.assert_not_called()
    assert leader.monster_level_cap() == get_default_fight_group_lvl_limit(20)

    follower.game_state.fight.in_fight = True
    assert not leader.can_engage()


def test_follower_joins_only_the_announced_pvm_fight(fighters: list[PartyFighterBehavior]) -> None:
    leader = add_fighter(fighters, 1)
    follower = add_fighter(fighters, 2)
    follower.available = True
    assert leader.prepare_engagement(-123)
    send = follower.event_manager.send
    assert isinstance(send, Mock)

    event = FightStartingEvent(fight_id=42, fight_type=FightType.FIGHT_TYPE_PvM, attacker_id=1, defender_id=-456)
    leader.on_fight_starting(event)
    follower.join_announced_fight()
    send.assert_not_called()

    event.defender_id = -123
    leader.on_fight_starting(event)
    follower.join_announced_fight()
    follower.join_announced_fight()
    send.assert_called_once_with(FightJoinRequest(fighter_id=1, fight_id=42))

    follower.on_join_timeout(42)
    follower.join_announced_fight()
    send.assert_called_once()

    leader.game_state.entity.actor_fight_by_id = {1: Mock()}
    leader.on_fight_started(FightStartEvent())
    leader.clear_engagement()
    assert not leader.can_engage()


def test_follower_skips_cancelled_engagement(fighters: list[PartyFighterBehavior]) -> None:
    leader = add_fighter(fighters, 1)
    follower = add_fighter(fighters, 2)
    follower.available = True
    assert leader.prepare_engagement(-123)
    leader.on_fight_starting(
        FightStartingEvent(fight_id=42, fight_type=FightType.FIGHT_TYPE_PvM, attacker_id=1, defender_id=-123)
    )
    leader.clear_engagement()

    follower.join_announced_fight()

    send = follower.event_manager.send
    assert isinstance(send, Mock)
    send.assert_not_called()
    assert follower.game_state.expected_party_fighter_ids is None


def test_completed_poll_releases_its_timer(fighters: list[PartyFighterBehavior]) -> None:
    fighter = add_fighter(fighters, 1)
    completed = Event()

    fighter.run_timer(0, completed.set)

    assert completed.wait(timeout=2)
    assert not fighter.timers



def test_parties_accept_at_most_eight_fighters_from_one_server(fighters: list[PartyFighterBehavior]) -> None:
    for character_id in range(1, 10):
        add_fighter(fighters, character_id)
    other_server = add_fighter(fighters, 10, server_id=2)

    assert fighters[0].members == tuple(fighters[:8])
    assert fighters[8].members == (fighters[8],)
    assert other_server.members == (other_server,)
    assert not fighters[8].can_engage()

    fighters.pop(0).stop()
    assert fighters[0].is_leader


