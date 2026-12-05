from collections.abc import Callable
from dataclasses import dataclass, field
from functools import partial

from src.core.behaviors.farms.base_farm_behavior import BaseFarmBehavior
from src.core.behaviors.farms.fight.attacker_behavior import AttackerBehavior
from src.core.behaviors.farms.fight.party_fighter_behavior import PartyFighterBehavior
from src.core.behaviors.movements.auto_trip.auto_trip_behavior import (
    AutoTripErrorCode,
)
from src.core.behaviors.movements.edge_behavior import EdgeError
from src.core.behaviors.movements.map_change_behavior import MapChangeError
from src.core.behaviors.movements.map_move_behavior import MapMoveBehavior
from src.core.engine.movements.map.path_finding.path_finding import Pathfinding
from src.core.engine.weights.fighter.weight_map import get_additional_weight_by_map_id


@dataclass
class FighterBehavior(BaseFarmBehavior):
    map_move_behavior: MapMoveBehavior
    path_finding: Pathfinding
    attacker_behavior: AttackerBehavior
    _party_fighter: PartyFighterBehavior | None = field(init=False, default=None)
    _waiting_for_party: bool = field(init=False, default=False)

    def run(
        self,
        area_id: int | None,
        sub_area_id: int | None,
        is_stopped_at_new_map_condition: Callable[[], bool] | None = None,
        multiplayer: bool | None = None,
    ) -> None:
        self.is_stopped_at_new_map_condition = is_stopped_at_new_map_condition
        start_leader = partial(self.start_fighting, area_id=area_id, sub_area_id=sub_area_id)
        if multiplayer is None:
            multiplayer = self.game_state.settings.multiplayer_fight
        if not multiplayer:
            return self.ensure_free_to_act(start_leader)

        self._party_fighter = PartyFighterBehavior(
            _logger=self._logger,
            game_state=self.game_state,
            event_manager=self.event_manager,
            fight_behavior=self.attacker_behavior.fight_behavior,
        )
        self._party_fighter.start(callback=None, parent=self)
        self.ensure_free_to_act(partial(self.follow_party, start_leader))

    def follow_party(self, start_leader: Callable[[], None]) -> None:
        fighter = self._party_fighter
        if fighter is None or self.check_stop_condition():
            return
        state = self.game_state
        if state.fight.in_fight or fighter.fight_id is not None:
            self.run_timer(1, partial(self.follow_party, start_leader))
            return
        if fighter.is_leader:
            self.logger.info("Leading multiplayer combat")
            return start_leader()

        destination = fighter.destination
        fighter.available = bool(destination and state.map.map_id == destination and not state.map.is_in_map_transition)
        if destination and state.map.map_id and state.map.map_id != destination and not state.map.is_in_map_transition:
            self.logger.info("Traveling to multiplayer combat rendezvous on map %s", destination)
            return self.random_farm_behavior.auto_trip_smart_behavior.start(
                callback=partial(self.on_party_travel_finished, start_leader),
                parent=self,
                map_ids={destination},
            )
        fighter.join_announced_fight()
        self.run_timer(1, partial(self.follow_party, start_leader))

    def on_party_travel_finished(self, start_leader: Callable[[], None], error_code: str | None) -> None:
        if error_code is not None:
            self.logger.warning("Multiplayer combat rendezvous is unreachable for now (%s)", error_code)
        self.run_timer(10 if error_code is not None else 0, partial(self.follow_party, start_leader))

    def start_fighting(
        self,
        area_id: int | None,
        sub_area_id: int | None,
    ) -> None:
        self.random_farm_behavior.init_random_farm(
            area_id,
            sub_area_id,
            lambda map_id: get_additional_weight_by_map_id(map_id, self.game_state.player.level),
        )
        if self.game_state.inventory.is_full_pods and self.game_state.inventory.can_use_bank:
            self.logger.info(
                f"Inventory full ({self.game_state.inventory.pod_percentage:.0%}), triggering unload"
            )
            return self.on_full_pods()
        self.on_new_map()

    def on_new_map(self):
        if self.check_stop_condition():
            return

        if self._party_fighter is not None and not self._party_fighter.can_engage():
            if not self._waiting_for_party:
                self.logger.info("Multiplayer combat waiting for the group on this map")
                self._waiting_for_party = True
            return self.run_timer(1, self.on_new_map)
        self._waiting_for_party = False
        if self.game_state.map.map_id in self.random_farm_behavior.map_ids:
            self.attacker_behavior.start(
                callback=self.on_attacker_behavior_finish,
                parent=self,
                party_fighter=self._party_fighter,
            )
        else:
            self.run_next_step()

    def run_next_step(self):
        self.random_farm_behavior.start(parent=self, callback=self.on_random_farm_behavior_finished)

    def on_random_farm_behavior_finished(self, error_code: str | None):
        if error_code is not None and error_code is not MapChangeError.UNEXPECTED_NEW_MAP:
            if error_code is EdgeError.NO_VALID_TRANSITION:
                return self.run_next_step()
            if error_code is AutoTripErrorCode.PATH_NOT_FOUND:
                return self.finish(error_code)
            self.raise_if_error(error_code)
        self.on_new_map()

    def on_attacker_behavior_finish(self, error_code: str | None, count_fighted_on_map: int):
        if error_code is MapChangeError.UNEXPECTED_NEW_MAP:
            self.on_new_map()
            return
        self.raise_if_error(error_code)
        if self.game_state.inventory.is_full_pods and self.game_state.inventory.can_use_bank:
            self.on_full_pods()
        else:
            self.run_next_step()

    def clear_behavior(self) -> None:
        super().clear_behavior()
        self._party_fighter = None
        self._waiting_for_party = False
