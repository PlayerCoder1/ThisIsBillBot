from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest
from ankama_launcher_emulator.controller import bot_storage
from ankama_launcher_emulator.haapi.haapi import upsert_settings_account
from ankama_launcher_emulator.interfaces.bak_api import (
    ShopiArticle,
    ShopiReferenceOneOf,
    ShopiReferenceValue,
    ShopiSingleReference,
)
from ankama_launcher_emulator.interfaces.game import GameIdEnum
from ankama_launcher_emulator.interfaces.local_storage import BotRecord
from ankama_launcher_emulator.interfaces.paysafecard import PaysafecardPurchaseStatus
from ankama_launcher_emulator.interfaces.zaap_files import GameSubscription, UserAccount

from DBDofusUnity.datas.protos.non_obf.game.account_pb2 import AccountInformationUpdateEvent
from DBDofusUnity.datas.protos.non_obf.game.bak_pb2 import BakShopTokenEvent
from src.consts import DOFUS_SUBSCRIPTION_REFERENCE_ID, SUBSCRIPTION_DAYS
from src.core.behaviors.account import paysafecard_subscription as payment
from src.core.behaviors.account.subscription_articles import is_target_subscription_article
from src.core.bot.bot import Bot


def _article(*, reference_id: str, quantity: int) -> ShopiArticle:
    return ShopiArticle(
        id="article",
        single_references=[
            ShopiSingleReference(
                line_number=1,
                quantity=quantity,
                reference=ShopiReferenceOneOf(
                    discriminator="VirtualSubscriptionReference",
                    virtual_subscription_reference=ShopiReferenceValue(id=reference_id),
                ),
            )
        ],
        payment_modes=[],
    )


def test_target_subscription_article_matches_reference_and_duration() -> None:
    assert is_target_subscription_article(
        _article(reference_id=DOFUS_SUBSCRIPTION_REFERENCE_ID, quantity=SUBSCRIPTION_DAYS)
    )
    assert not is_target_subscription_article(
        _article(reference_id=DOFUS_SUBSCRIPTION_REFERENCE_ID, quantity=SUBSCRIPTION_DAYS + 1)
    )


@pytest.mark.parametrize("ambiguous", [True, False])
def test_paysafecard_submission_waits_for_confirmation(
    runtime_bot: Bot, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, ambiguous: bool
) -> None:
    behavior = runtime_bot.paysafecard_subscription_behavior
    state = behavior.game_state
    state.player.bak_token = "test-token"
    login = state.player.login
    monkeypatch.setattr(bot_storage, "BOTS_STORAGE_PATH", tmp_path / "bots.json")
    bot_storage.BotStorageController().upsert_record(
        login, create=lambda: BotRecord(email=login, hardware_id="test"), update=lambda _: None
    )
    upsert_settings_account(
        login,
        UserAccount(
            login=login,
            nickname=None,
            id=1,
            type="ANKAMA",
            firstname="",
            lastname="",
            tag=None,
            security=[],
            locked="",
            gameList=[
                GameSubscription(
                    isFreeToPlay=True,
                    isFormerSubscriber=False,
                    isSubscribed=False,
                    totalPlayTime=0,
                    endOfSubscribe=None,
                    id=GameIdEnum.DOFUS,
                )
            ],
        ),
    )
    monkeypatch.setattr(payment.BotConfigService, "get_bot_http_proxy_url", Mock(return_value=None))
    shop = Mock()
    shop.get_subscription_articles.return_value = [
        _article(reference_id=DOFUS_SUBSCRIPTION_REFERENCE_ID, quantity=SUBSCRIPTION_DAYS)
    ]
    shop.get_shop_access_token.return_value = "shop-token"
    shop.prepare_paysafecard_cart.return_value = "test-cart"
    monkeypatch.setattr(payment, "BakHaapi", Mock(return_value=shop))
    pin = Mock(return_value="test-pin")
    monkeypatch.setattr(behavior.paysafecard_pool, "get_next_pin", pin)
    outcome = (
        payment.PaysafecardPaymentOutcome.AMBIGUOUS
        if ambiguous
        else payment.PaysafecardPaymentOutcome.SUCCEEDED
    )
    submit = AsyncMock(return_value=outcome)
    monkeypatch.setattr(payment, "purchase_with_paysafecard", submit)
    monkeypatch.setattr(behavior, "_start_worker", lambda operation: operation())
    monkeypatch.setattr(behavior.event_manager, "on_send_game_callback", Mock())
    finished = Mock()

    try:
        behavior.start(callback=finished, parent=None)
        behavior.event_manager.process_msg(BakShopTokenEvent(token="test-shop-key"))
        pending = behavior.purchase_storage.load_purchase()
        assert pending is not None
        assert pending.status is PaysafecardPurchaseStatus.AWAITING_CONFIRMATION
        assert pending.order_id == "test-cart"
        if ambiguous:
            error = payment.PaysafecardSubscriptionErrorCode.PAYMENT_CONFIRMATION_PENDING
            finished.assert_called_once_with(error, None)
            restarted = replace(behavior)
            restarted_finished = Mock()
            restarted.start(callback=restarted_finished, parent=None)
            restarted_finished.assert_called_once_with(error, None)
            assert restarted.purchase_storage.load_purchase() == pending
            subscription = restarted.subscription_storage.get_subscribe_info(login)
            assert subscription is not None
            assert not subscription.is_subscribe
            assert subscription.end_of_subscribe is None
        else:
            finished.assert_not_called()
            expiration = (datetime.now(UTC) + timedelta(days=1)).replace(microsecond=0)
            behavior.event_manager.process_msg(
                AccountInformationUpdateEvent(subscription_end_date=int(expiration.timestamp()) * 1_000)
            )
            subscription = behavior.subscription_storage.get_subscribe_info(login)
            assert subscription is not None
            assert subscription.is_subscribe
            assert subscription.end_of_subscribe == expiration
            assert behavior.purchase_storage.load_purchase() is None
            finished.assert_called_once_with(None, expiration)
        pin.assert_called_once()
        submit.assert_awaited_once()
    finally:
        behavior.stop()
