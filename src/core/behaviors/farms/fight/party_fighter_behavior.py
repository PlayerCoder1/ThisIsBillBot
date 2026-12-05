from __future__ import annotations

from dataclasses import dataclass, field, replace
from functools import partial
from threading import Lock

from DBDofusUnity.datas.protos.non_obf.game.common_pb2 import FightType
from DBDofusUnity.datas.protos.non_obf.game.fight_preparation_pb2 import FightJoinRequest, FightStartEvent, FightStartingEvent
from DBDofusUnity.datas.protos.non_obf.game.gamemap_pb2 import FightMapInformationEvent
from src.core.behaviors.behavior import Behavior
from src.core.behaviors.farms.fight.fight_behavior import FightBehavior
from src.core.config import get_default_fight_group_lvl_limit

MAX_PARTY_SIZE = 8
_groups: dict[int, list[FarmParty]] = {}
_groups_lock = Lock()


@dataclass(eq=False)
class FarmParty:
    members: list[PartyFighterBehavior] = field(default_factory=list)
    destination: int = 0


@dataclass(frozen=True)
class PartyEngagement:
    target_id: int
    map_id: int
    members: tuple[PartyFighterBehavior, ...]
    fighter_ids: frozenset[int]
    fight_id: int | None = None


@dataclass(eq=False)
class PartyFighterBehavior(Behavior):
    fight_behavior: FightBehavior
    party: FarmParty = field(init=False)
    server_id: int = field(init=False)
    character_id: int = field(init=False)
    _engagement: PartyEngagement | None = field(init=False, default=None)
    last_join_attempt: int | None = None
    available: bool = False
    fight_id: int | None = None
    missed_members: tuple[PartyFighterBehavior, ...] = ()

    @property
    def members(self) -> tuple[PartyFighterBehavior, ...]:
        with _groups_lock:
            return tuple(self.party.members)

    @property
    def is_leader(self) -> bool:
        members = self.members
        return bool(members and members[0] is self)

    @property
    def destination(self) -> int:
        with _groups_lock:
            return self.party.destination

    def run(self) -> None:
        player = self.game_state.player
        self.server_id = player.server_id
        self.character_id = player.character_id
        with _groups_lock:
            groups = _groups.setdefault(self.server_id, [])
            self.party = next((group for group in groups if len(group.members) < MAX_PARTY_SIZE), None) or FarmParty()
            if self.party not in groups:
                groups.append(self.party)
            self.party.members.append(self)
        events = self.event_manager
        events.on(FightStartingEvent, self.on_fight_starting, originator=self)
        events.on(FightStartEvent, self.on_fight_started, originator=self)

    def clear_behavior(self) -> None:
        super().clear_behavior()
        self.clear_engagement()
        with _groups_lock:
            if self.party.members[0] is self:
                self.party.destination = 0
            self.party.members.remove(self)
            if not self.party.members:
                groups = _groups[self.server_id]
                groups.remove(self.party)
                if not groups:
                    _groups.pop(self.server_id)

    def can_engage(self) -> bool:
        with _groups_lock:
            return self._can_engage()

    def _can_engage(self) -> bool:
        members = self.party.members
        if not members or members[0] is not self:
            return False
        state = self.game_state
        if state.map.is_in_map_transition or state.fight.in_fight or not state.map.map_id:
            return False
        self.party.destination = state.map.map_id
        followers = members[1:]
        if self.missed_members and any(member in followers for member in self.missed_members):
            return False
        if not followers or any(not member.is_available_on(state.map.map_id) for member in followers):
            return False
        return True

    def prepare_engagement(self, target_id: int) -> bool:
        with _groups_lock:
            if not self._can_engage():
                return False
            members = tuple(self.party.members)
            fighter_ids = frozenset(member.character_id for member in members)
            self.game_state.expected_party_fighter_ids = fighter_ids
            self._engagement = PartyEngagement(target_id, self.party.destination, members, fighter_ids)
            return True

    def is_available_on(self, map_id: int) -> bool:
        state = self.game_state
        return (
            self.available
            and state.map.map_id == map_id
            and not state.map.is_in_map_transition
            and not state.fight.in_fight
            and self.fight_id is None
        )

    def monster_level_cap(self) -> float:
        with _groups_lock:
            members = self._engagement.members if self._engagement is not None else tuple(self.party.members)
        return get_default_fight_group_lvl_limit(sum(member.game_state.player.limited_lvl for member in members))

    def on_fight_starting(self, msg: FightStartingEvent) -> None:
        with _groups_lock:
            engagement = self._engagement
            if (
                engagement is not None
                and msg.fight_type == FightType.FIGHT_TYPE_PvM
                and msg.attacker_id == self.character_id
                and msg.defender_id == engagement.target_id
                and msg.fight_id > 0
            ):
                self._engagement = replace(engagement, fight_id=msg.fight_id)

    def clear_engagement(self) -> None:
        with _groups_lock:
            self.game_state.expected_party_fighter_ids = None
            self._engagement = None

    def join_announced_fight(self) -> None:
        with self.event_manager.lock:
            with _groups_lock:
                members = self.party.members
                if self not in members or members[0] is self:
                    return
                leader = members[0]
                engagement = leader._engagement
                if engagement is None:
                    return
                fight_id = engagement.fight_id
                if (
                    fight_id is None
                    or fight_id == self.last_join_attempt
                    or self not in engagement.members
                    or not self.is_available_on(engagement.map_id)
                ):
                    return
                self.game_state.expected_party_fighter_ids = engagement.fighter_ids
                self.fight_id = self.last_join_attempt = fight_id
            self.event_manager.on(
                FightMapInformationEvent,
                self.on_fight_map,
                originator=self,
                once=True,
                timeout=15,
                on_timeout=partial(self.on_join_timeout, fight_id),
            )
            self.event_manager.send(FightJoinRequest(fighter_id=leader.character_id, fight_id=fight_id))

    def on_join_timeout(self, fight_id: int) -> None:
        if self.fight_id == fight_id:
            self.fight_id = None
            self.clear_engagement()
            self.logger.warning("Could not join the multiplayer fight")

    def on_fight_started(self, _: FightStartEvent) -> None:
        with _groups_lock:
            engagement = self._engagement
            missing_ids = self.game_state.missing_party_fighter_ids()
            self.game_state.expected_party_fighter_ids = None
            self._engagement = None
            if engagement is None or not missing_ids:
                return
            self.missed_members = tuple(member for member in engagement.members if member.character_id in missing_ids)
        self.logger.warning("Multiplayer combat paused. Restart Combat on members who missed the fight.")

    def on_fight_map(self, _: FightMapInformationEvent) -> None:
        self.fight_behavior.start(
            callback=self.on_fight_finished,
            parent=self,
            mode="multiplayer",
            ready_when=self.game_state.everyone_has_joined,
        )

    def on_fight_finished(self, error_code: str | None) -> None:
        self.fight_id = None
        self.clear_engagement()
        if error_code is not None:
            self.logger.warning("Multiplayer fight ended with %s", error_code)
