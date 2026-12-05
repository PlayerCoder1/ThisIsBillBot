from unittest.mock import Mock

import pytest
from google.protobuf.message import Message

from DBDofusUnity.datas.protos.non_obf.game.common_pb2 import ObjectItem
from DBDofusUnity.datas.protos.non_obf.game.exchange_pb2 import (
    ExchangeObjectMovePricedRequest,
    SellingConditions,
)
from src.core.behaviors.sale_hotel import sale_hotel_sell_behavior as sell
from src.core.events_manager.event_manager import EventManager
from tests.fixtures.bot_runtime import make_blocking_state_recovery
from tests.fixtures.game_state import GameStateContext


@pytest.mark.parametrize("can_pay_tax", [True, False])
def test_listing_uses_market_lot_and_requires_kamas_for_tax(
    game_state_ctx: GameStateContext, monkeypatch: pytest.MonkeyPatch, can_pay_tax: bool
) -> None:
    state = game_state_ctx.game_state
    state.inventory.kamas = 10_000 if can_pay_tax else 0
    state.sale_hotel.bid_seller_condition = SellingConditions(max_item_per_account=10)
    event_manager = EventManager(_logger=game_state_ctx.logger)
    sent: list[Message] = []
    event_manager.on_send_game_callback = sent.append
    behavior = sell.SaleHotelSellBehavior(
        recovery=make_blocking_state_recovery(),
        event_manager=event_manager,
        game_state=state,
        _logger=game_state_ctx.logger,
        enter_sale_hotel_sell_behavior=Mock(),
        load_from_guild_chest_behavior=Mock(),
        load_from_bank_behavior=Mock(),
    )
    item = ObjectItem(uid=123, gid=1, quantity=10)
    monkeypatch.setattr(sell.GameDataController, "get_avg_price_by_gid", Mock(return_value={item.gid: 6_000}))
    for method in ("get_minimal_price_by_gid_and_quantity", "get_hdv_by_uid_by_player"):
        monkeypatch.setattr(sell.GameDataController, method, Mock(return_value={}))
    monkeypatch.setattr(behavior, "run", lambda: behavior.create_price([6000, 60000], item))
    monkeypatch.setattr(behavior, "run_timer", lambda _, callback: callback())
    finished = Mock()

    try:
        behavior.start(callback=finished, parent=None)
        if can_pay_tax:
            assert sent == [ExchangeObjectMovePricedRequest(object_uid=123, quantity=10, price=59_999)]
            finished.assert_not_called()
        else:
            assert sent == []
            finished.assert_called_once_with(sell.SaleHotelErrorCode.NOT_ENOUGH_KAMAS)
    finally:
        behavior.stop()
