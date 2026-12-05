import asyncio
from datetime import UTC, datetime
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import MagicMock, patch

from ankama_launcher_emulator.controller import (
    mail_account as mail_account_module,
)
from ankama_launcher_emulator.controller.mail_account import (
    MailAccountController,
)
from ankama_launcher_emulator.interfaces.mail_account import (
    MailAccountsFile,
    SmailProAccountConfig,
)
from ankama_launcher_emulator.web._client.mail_providers import (
    smailpro as smailpro_module,
)
from ankama_launcher_emulator.web._client.mail_providers.smailpro import (
    SmailProMailProvider,
    SmailProMailboxListError,
    SmailProSettings,
    list_available_mailboxes,
)


def _response(json_body: dict[str, object]) -> MagicMock:
    response = MagicMock()
    response.json.return_value = json_body
    response.raise_for_status.return_value = None
    return response


class TestListMailboxes(TestCase):
    def test_pages_past_known_and_incompatible_gmail_addresses_and_reads_outlook(self) -> None:
        responses = [
            _response(
                {
                    "data": [
                        {"email": "Known.Name@gmail.com", "timestamp": 1},
                        {"email": "unseparated@gmail.com", "timestamp": 2},
                    ],
                    "pagination": {"total_pages": 2},
                }
            ),
            _response(
                {
                    "data": [{"email": "new.name@gmail.com", "timestamp": 3}],
                    "pagination": {"total_pages": 2},
                }
            ),
            _response(
                {
                    "data": [{"emails": ["one.name@outlook.com", "two.name@outlook.com"], "timestamp": 4}],
                    "pagination": {"total_pages": 1},
                }
            ),
        ]
        with (
            patch.object(smailpro_module, "is_outlook_generation_disabled", return_value=False),
            patch("requests.Session.get", side_effect=responses) as get,
        ):
            settings = list_available_mailboxes("api-key", {"known.name@gmail.com"})

        self.assertEqual(
            settings,
            [
                SmailProSettings("api-key", "new.name@gmail.com", "gmail", 3),
                SmailProSettings("api-key", "one.name@outlook.com", "outlook", 4),
                SmailProSettings("api-key", "two.name@outlook.com", "outlook", 4),
            ],
        )
        self.assertEqual(
            [call.args[0].rsplit("/", 2)[-2:] for call in get.call_args_list],
            [
                ["temp_gmail", "list"],
                ["temp_gmail", "list"],
                ["temp_outlook", "list"],
            ],
        )
        self.assertEqual(
            [call.kwargs["params"] for call in get.call_args_list],
            [
                {"type": "real", "page": 1, "limit": 100},
                {"type": "real", "page": 2, "limit": 100},
                {"type": "real", "page": 1, "limit": 10},
            ],
        )

    def test_caps_pagination_and_skips_disabled_outlook(self) -> None:
        response = _response({"data": [], "pagination": {"total_pages": 99}})
        with (
            patch.object(smailpro_module, "is_outlook_generation_disabled", return_value=True),
            patch("requests.Session.get", return_value=response) as get,
        ):
            self.assertEqual(list_available_mailboxes("api-key", set()), [])

        self.assertEqual(get.call_count, 3)
        self.assertTrue(all(call.args[0].endswith("/temp_gmail/list") for call in get.call_args_list))

    def test_keeps_gmail_when_outlook_fails(self) -> None:
        response = _response(
            {
                "data": [{"email": "new.name@gmail.com", "timestamp": 3}],
                "pagination": {"total_pages": 1},
            }
        )
        with (
            patch.object(smailpro_module, "is_outlook_generation_disabled", return_value=False),
            patch(
                "requests.Session.get",
                side_effect=[
                    response,
                    smailpro_module.HaapiHttpError("unavailable", 503),
                ],
            ),
        ):
            settings = list_available_mailboxes("api-key", set())
        self.assertEqual(settings, [SmailProSettings("api-key", "new.name@gmail.com", "gmail", 3)])

    def test_reports_failure_when_neither_provider_returns_a_valid_page(self) -> None:
        with (
            patch.object(smailpro_module, "is_outlook_generation_disabled", return_value=False),
            patch("requests.Session.get", return_value=_response({})),
            self.assertRaises(SmailProMailboxListError),
        ):
            list_available_mailboxes("api-key", set())

    def test_outlook_token_refresh_failure_disables_outlook_for_one_day(self) -> None:
        provider = SmailProMailProvider(
            SmailProSettings(
                api_key="api-key", email="temp@outlook.com", kind="outlook", timestamp=1723680000
            )
        )
        error = smailpro_module.HaapiHttpError(
            "Outlook token refresh failed: 400 unauthorized_client - AADSTS700016", 400
        )

        with (
            patch("requests.Session.get", return_value=_response({})),
            patch.object(smailpro_module, "raise_for_status_with_content", side_effect=error),
            patch.object(smailpro_module, "disable_outlook_generation") as disable_outlook_generation,
        ):
            with self.assertRaises(smailpro_module.HaapiHttpError):
                provider._inbox_messages()

        disable_outlook_generation.assert_called_once_with()


class TestProvisionSmailProEmail(TestCase):
    def test_keeps_manually_saved_smailpro_address_without_separator_available(self) -> None:
        controller = MailAccountController()
        email = "existingname@gmail.com"
        controller.save_config(email, SmailProAccountConfig(api_key="api-key", email=email, timestamp=1), create=True)

        self.assertEqual(controller.peek_next_available_email(), email)

    def test_skips_available_outlook_mailboxes_during_outage(self) -> None:
        accounts_file = MailAccountsFile.model_validate(
            {
                "accounts": {
                    "some.one@outlook.com": {
                        "config": {
                            "provider": "smailpro",
                            "api_key": "api-key",
                            "email": "some.one@outlook.com",
                            "kind": "outlook",
                            "timestamp": 1723680000,
                        }
                    }
                }
            }
        )
        controller = MailAccountController()

        with (
            patch.object(controller, "_load", return_value=accounts_file),
            patch.object(mail_account_module, "is_outlook_generation_disabled", return_value=True),
        ):
            email = controller.peek_next_available_email()

        self.assertIsNone(email)

    def test_saves_batch_and_reuses_it_without_overwriting_existing_entries(self) -> None:
        controller = MailAccountController()
        with (
            patch.object(mail_account_module, "is_outlook_generation_disabled", return_value=False),
            patch.object(
                mail_account_module,
                "list_available_mailboxes",
                return_value=[
                    SmailProSettings("api-key", "Existing.Name@gmail.com", "gmail", 1),
                    SmailProSettings("api-key", "first.name@gmail.com", "gmail", 2),
                    SmailProSettings("api-key", "second.name@outlook.com", "outlook", 3),
                ],
            ) as list_mailboxes,
        ):
            controller.mark_used("existing.name@gmail.com")
            first = controller.provision_smailpro_email("api-key")
            self.assertEqual(first, "first.name@gmail.com")
            controller.mark_used(first)
            second = controller.peek_next_available_email()
            self.assertEqual(second, "second.name@outlook.com")
            config = controller.get_config("second.name@outlook.com")
            assert isinstance(config, SmailProAccountConfig)
            self.assertEqual((config.kind, config.timestamp), ("outlook", 3))
            entries = controller.get_all_entries()
            self.assertTrue(entries["existing.name@gmail.com"].is_used)
            self.assertEqual(len(entries), 3)
        list_mailboxes.assert_called_once_with("api-key", {"existing.name@gmail.com"})


class TestSmailProMailProviderWaitForCode(IsolatedAsyncioTestCase):
    async def test_finds_code_from_recent_message(self) -> None:
        inbox_response = _response(
            {
                "messages": [
                    {
                        "mid": "m1",
                        "textFrom": "Ankama",
                        "textDate": "Thu, 18 Jun 2026 09:59:44 +0000",
                    },
                ]
            }
        )
        message_response = _response({"body": "Votre code de confirmation est 123456"})
        provider = SmailProMailProvider(
            SmailProSettings(api_key="api-key", email="temp@gmail.com", kind="gmail", timestamp=1723680000)
        )

        with (
            patch.object(smailpro_module, "SMAILPRO_INITIAL_DELAY_SECONDS", 0),
            patch("requests.Session.get", side_effect=[inbox_response, message_response]) as get,
            self.assertLogs(smailpro_module.logger, level="INFO") as logs,
        ):
            code = await provider.wait_for_code(
                since=datetime(2026, 6, 18, 10, 0, tzinfo=UTC), timeout_seconds=5
            )

        self.assertEqual(code, "123456")
        inbox_call = get.call_args_list[0]
        self.assertTrue(inbox_call.args[0].endswith("/v1/temp_gmail/inbox"))
        self.assertEqual(inbox_call.kwargs["params"]["timestamp"], 1723680000)
        self.assertEqual(len(logs.output), 1)

    def test_ignores_non_ankama_message_with_six_digit_tracking_identifier(self) -> None:
        inbox_response = _response(
            {
                "messages": [
                    {
                        "mid": "reddit",
                        "textFrom": "Reddit",
                        "textSubject": "Daily digest",
                        "textDate": "Thu, 18 Jun 2026 10:01:00 +0000",
                    },
                    {
                        "mid": "ankama",
                        "textSubject": "Votre code Ankama",
                        "textDate": "Thu, 18 Jun 2026 10:02:00 +0000",
                    },
                ]
            }
        )
        message_response = _response({"body": "Votre code de confirmation est 123456"})
        provider = SmailProMailProvider(
            SmailProSettings(api_key="api-key", email="temp@gmail.com", kind="gmail", timestamp=1723680000)
        )

        with patch("requests.Session.get", side_effect=[inbox_response, message_response]) as get:
            code = provider._find_code(frozenset())

        self.assertEqual(code, "123456")
        self.assertEqual(get.call_count, 2)
        self.assertEqual(get.call_args_list[1].kwargs["params"]["mid"], "ankama")

    async def test_authentication_ignores_messages_already_visible_before_request(self) -> None:
        registration_inbox = _response(
            {
                "messages": [
                    {"mid": "registration", "textFrom": "Ankama", "textDate": "2026-06-18T10:01:00Z"},
                ]
            }
        )
        authentication_inbox = _response(
            {
                "messages": [
                    {"mid": "older", "textFrom": "Ankama", "textDate": "2026-06-18T10:02:00Z"},
                    {"mid": "authentication", "textFrom": "Ankama", "textDate": "2026-06-18T09:50:00Z"},
                ]
            }
        )
        provider = SmailProMailProvider(
            SmailProSettings(
                api_key="api-key", email="temp@outlook.com", kind="outlook", timestamp=1723680000
            )
        )

        with patch(
            "requests.Session.get",
            side_effect=[
                registration_inbox,
                _response({"body": "Code inscription 123456"}),
                _response({"messages": [{"mid": "older"}]}),
                authentication_inbox,
                _response({"body": "Code authentification 654321"}),
            ],
        ) as get:
            registration_code = provider._find_code(frozenset())
            await provider.snapshot_inbox()
            with patch.object(smailpro_module, "SMAILPRO_INITIAL_DELAY_SECONDS", 0):
                authentication_code = await provider.wait_for_code(
                    since=datetime(2026, 6, 18, 10, 5, tzinfo=UTC), timeout_seconds=5
                )

        self.assertEqual(registration_code, "123456")
        self.assertEqual(authentication_code, "654321")
        self.assertEqual(get.call_args_list[0].kwargs["params"]["timestamp"], 1723680000)
        self.assertEqual(get.call_args_list[2].kwargs["params"]["timestamp"], 1723680000)
        self.assertEqual(get.call_args_list[4].kwargs["params"]["mid"], "authentication")

    def test_recreated_provider_skips_registration_message_already_consumed(self) -> None:
        settings = SmailProSettings(
            api_key="api-key",
            email="temp@gmail.com",
            kind="gmail",
            timestamp=1723680000,
        )
        consumed_message_ids: list[str] = []
        registration_provider = SmailProMailProvider(
            SmailProSettings(
                api_key=settings.api_key,
                email=settings.email,
                kind=settings.kind,
                timestamp=settings.timestamp,
                mark_message_consumed=consumed_message_ids.append,
            )
        )
        registration_message = {
            "mid": "registration",
            "textFrom": "Ankama",
            "textDate": "Thu, 18 Jun 2026 10:05:00 +0000",
        }
        registration_inbox = _response({"messages": [registration_message]})
        authentication_inbox = _response(
            {
                "messages": [
                    registration_message,
                    {
                        "mid": "authentication",
                        "textFrom": "Ankama",
                        "textDate": "Thu, 18 Jun 2026 10:06:00 +0000",
                    },
                ]
            }
        )

        with patch(
            "requests.Session.get",
            side_effect=[
                registration_inbox,
                _response({"body": "Code inscription 123456"}),
                authentication_inbox,
                _response({"body": "Code authentification 654321"}),
            ],
        ) as get:
            registration_code = registration_provider._find_code(frozenset())
            authentication_provider = SmailProMailProvider(
                SmailProSettings(
                    api_key=settings.api_key,
                    email=settings.email,
                    kind=settings.kind,
                    timestamp=settings.timestamp,
                    consumed_message_ids=frozenset(consumed_message_ids),
                )
            )
            authentication_code = authentication_provider._find_code(frozenset())

        self.assertEqual(registration_code, "123456")
        self.assertEqual(authentication_code, "654321")
        self.assertEqual(consumed_message_ids, ["registration"])
        self.assertEqual(get.call_args_list[3].kwargs["params"]["mid"], "authentication")

    async def test_caps_paid_inbox_wait(self) -> None:
        provider = SmailProMailProvider(
            SmailProSettings(api_key="api-key", email="temp@gmail.com", kind="gmail", timestamp=1723680000)
        )

        with (
            patch.object(provider, "_find_code", return_value=None),
            patch.object(smailpro_module, "SMAILPRO_CODE_TIMEOUT_SECONDS", 0.03),
            patch.object(smailpro_module, "SMAILPRO_INITIAL_DELAY_SECONDS", 0.01),
            patch.object(smailpro_module, "SMAILPRO_POLL_INTERVAL_SECONDS", 0.01),
        ):
            code = await asyncio.wait_for(
                provider.wait_for_code(since=datetime(2026, 6, 18, 10, 0, tzinfo=UTC), timeout_seconds=1200),
                timeout=0.2,
            )

        self.assertIsNone(code)
