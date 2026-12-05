from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from DBDofusUnity.datas.protos.non_obf.game.gamemap_pb2 import MapObstacle
from DBDofusUnity.dofus_unity_reader.grid.map_point import MapPoint
from src.core.engine.contexts import MapMovementContext
from tests.fixtures.game_state import GameStateContext


def test_find_path_detours_and_reuses_search_for_unreachable_goal(
    game_state_ctx: GameStateContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    start = MapPoint.from_cell_id(300)
    x, y = start.x, start.y
    goal = MapPoint.from_coords(x + 2, y)
    obstacle = MapPoint.from_coords(x + 1, y)
    occupied = MapPoint.from_coords(x, y - 1)
    detour = [MapPoint.from_coords(x + dx, y + 1) for dx in range(3)]
    walkable = {point.cell_id for point in (start, goal, obstacle, occupied, *detour)}
    provider = game_state_ctx.data_map_provider

    def cell_data(cell_id: int) -> SimpleNamespace:
        return SimpleNamespace(movDuringRP=cell_id in walkable, speed=0)

    monkeypatch.setattr(provider, "get_cell_data", cell_data)
    monkeypatch.setattr(provider, "can_reach_mp", Mock(return_value=True))
    context = MapMovementContext(
        map_id=0,
        in_fight=False,
        obstacle_on_cell_id={obstacle.cell_id: MapObstacle(state=MapObstacle.OBSTACLE_CLOSED)},
        occupied_cell_ids=frozenset({occupied.cell_id}),
    )
    pathfinding = game_state_ctx.pathfinding
    route = pathfinding.find_path(context, start, {goal}, allow_diag=False, allow_trough_entity=False)
    assert route.end == goal
    steps = [element.step for element in route.path] + [route.end]
    assert steps == [start, *detour, goal]

    walkable.remove(goal.cell_id)
    fallback = pathfinding.find_path(context, start, {goal}, allow_diag=False, allow_trough_entity=False)
    assert fallback.start == start
    assert fallback.end == detour[-1]
    assert [element.step for element in fallback.path] == [start, *detour[:-1]]
