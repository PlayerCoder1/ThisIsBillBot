import asyncio
from unittest import IsolatedAsyncioTestCase
from dataclasses import replace
from unittest.mock import AsyncMock, MagicMock, call, patch
from urllib.parse import parse_qs, urlparse

from playwright.async_api import Error as PlaywrightError

from ankama_launcher_emulator.controller.bot_storage import (
    BotStorageController,
)
from ankama_launcher_emulator.controller.mail_account import (
    MailAccountController,
)
from ankama_launcher_emulator.exceptions import HaapiHttpError
from ankama_launcher_emulator.haapi.urls import (
    REDIRECT_URI,
    build_register_url,
)
from ankama_launcher_emulator.interfaces.mail_account import (
    MailAccountEntry,
)
from ankama_launcher_emulator.web._client.mail_providers.manual import (
    extract_confirmation_code,
)
from ankama_launcher_emulator.web._client.pkce import (
    generate_code_challenge,
)
from ankama_launcher_emulator.web.auth import (
    registration as registration_module,
)
from ankama_launcher_emulator.web.auth.models import (
    RegistrationIdentity,
    RegistrationOptions,
    RegistrationResult,
)
from ankama_launcher_emulator.web.auth.oauth_state import (
    build_login_url,
)

from tests.fixtures.launcher import FakeBrowserContext, FakeMailProvider, IsolatedLauncherStorageTestCase


class TestRegistration(IsolatedLauncherStorageTestCase):
    def test_build_register_url_with_state_embeds_state_in_redirect_uri(self) -> None:
        state = "abc+123&="
        params = parse_qs(urlparse(build_register_url(state)).query)
        redirect = urlparse(params["redirect_uri"][0])

        self.assertEqual(redirect._replace(query="").geturl(), REDIRECT_URI)
        self.assertEqual(parse_qs(redirect.query), {"state": [state]})

    def test_generate_code_challenge_is_pkce_sha256_base64url(self) -> None:
        self.assertEqual(
            generate_code_challenge("abc"),
            "ungWv48Bz-pBQUDeXa4iI7ADYaOWF3qctBD_YfIAFa0",
        )

    def test_build_login_url_uses_launcher_oauth_context(self) -> None:
        params = parse_qs(urlparse(build_login_url("challenge")).query)

        self.assertEqual(params["client_id"], ["102"])
        self.assertEqual(params["redirect_uri"], ["zaap://login"])
        self.assertEqual(params["direct"], ["true"])

    def test_extract_confirmation_code_from_text_or_html(self) -> None:
        self.assertEqual(extract_confirmation_code("Votre code: 123456"), "123456")
        self.assertEqual(
            extract_confirmation_code("<div>Votre code</div><strong>654321</strong>"),
            "654321",
        )
        self.assertEqual(
            extract_confirmation_code(
                "<div>Votre code</div><span>1</span><span>2</span><span>3</span>"
                "<span>4</span><span>5</span><span>6</span>"
            ),
            "123456",
        )

    def test_reassign_schedule_profile_clears_api_key_but_preserves_password(self) -> None:
        BotStorageController().save_account("user@example.com", "secret", "C")
        BotStorageController().update_record(
            "user@example.com",
            lambda record: setattr(record, "encrypted_api_key", "old-api-key"),
        )
        BotStorageController().reassign_schedule_profile("user@example.com", "E")
        account = BotStorageController().get_generated_account_records()[0]

        self.assertEqual(account.password, "secret")
        self.assertEqual(account.schedule_profile, "E")
        self.assertIsNone(account.encrypted_api_key)

    def test_peek_next_available_email_excludes_bad_state_and_used(self) -> None:
        mail_controller = MailAccountController()
        mail_controller.record_bad_state("bad@example.com")
        mail_controller.mark_used("used@example.com")
        with mail_controller._acquire_file_lock():
            accounts_file = mail_controller._load()
            accounts_file.accounts.setdefault("good@example.com", MailAccountEntry())
            mail_controller._save(accounts_file)

        self.assertEqual(mail_controller.peek_next_available_email(), "good@example.com")


def _registration_options(
    confirmation_timeout_seconds: int = 1200,
    persist_account: bool = True,
) -> RegistrationOptions:
    return RegistrationOptions(
        email="new@example.com",
        password="password",
        identity=RegistrationIdentity(
            firstname="Jane",
            lastname="Doe",
            birthday_day="01",
            birthday_month="02",
            birthday_year="1990",
        ),
        mail_provider=FakeMailProvider(),
        confirmation_timeout_seconds=confirmation_timeout_seconds,
        persist_account=persist_account,
    )


class TestRegisterAccount(IsolatedAsyncioTestCase):
    async def test_confirmation_submission_classifies_rejected_code(self) -> None:
        page = MagicMock()
        page.url = "https://auth.ankama.com/register/ankama/code"
        page.locator.return_value.count = AsyncMock(return_value=1)
        navigation = MagicMock()
        navigation.__aenter__ = AsyncMock(return_value=navigation)
        navigation.__aexit__ = AsyncMock(return_value=None)
        rejected_response = MagicMock()
        rejected_response.ok = False
        rejected_response.status = 403
        rejected_response.url = "https://auth.ankama.com/register/ankama/code"
        rejected_response.text = AsyncMock(return_value="<html>Le code saisi n'est pas valide.</html>")
        navigation.value = asyncio.get_running_loop().create_future()
        navigation.value.set_result(rejected_response)
        page.expect_navigation.return_value = navigation

        with (
            patch.object(registration_module, "human_type_selector", new=AsyncMock()),
            patch.object(registration_module, "human_click_selector", new=AsyncMock()),
        ):
            result = await registration_module._submit_confirmation_code(page, "123456")

        self.assertFalse(result.accepted)
        self.assertTrue(result.rejected)

    async def test_confirmation_submission_accepts_expected_redirect_despite_final_404(self) -> None:
        page = MagicMock()
        page.url = f"{REDIRECT_URI}?code=authorization-code"
        page.locator.return_value.count = AsyncMock(return_value=1)
        navigation = MagicMock()
        navigation.__aenter__ = AsyncMock(return_value=navigation)
        navigation.__aexit__ = AsyncMock(return_value=None)
        response = MagicMock()
        response.ok = False
        response.status = 404
        response.url = page.url
        navigation.value = asyncio.get_running_loop().create_future()
        navigation.value.set_result(response)
        page.expect_navigation.return_value = navigation

        with (
            patch.object(registration_module, "human_type_selector", new=AsyncMock()),
            patch.object(registration_module, "human_click_selector", new=AsyncMock()),
        ):
            result = await registration_module._submit_confirmation_code(page, "123456")

        self.assertTrue(result.accepted)
        self.assertIsNone(result.failure_reason)

    async def test_confirmation_submission_recognizes_callback_code_when_navigation_raises(self) -> None:
        page = MagicMock()
        page.url = "https://auth.ankama.com/register/ankama/code"
        page.locator.return_value.count = AsyncMock(return_value=1)
        navigation = page.expect_navigation.return_value
        navigation.__aenter__.return_value = navigation
        navigation.value = asyncio.get_running_loop().create_future()
        response = MagicMock(status=400)
        response.request.url = f"{REDIRECT_URI}?code=authorization-code&state=test"
        response.request.is_navigation_request.return_value = True
        response.request.frame = page.main_frame
        response.request.redirected_from.method = "POST"
        response.request.redirected_from.url = page.url

        async def submit(*_args: object) -> None:
            listener = dict(event.args for event in page.on.call_args_list)["response"]
            listener(response)
            navigation.value.set_exception(PlaywrightError("net::ERR_HTTP_RESPONSE_CODE_FAILURE"))

        with (
            patch.object(registration_module, "human_type_selector", new=AsyncMock()),
            patch.object(registration_module, "human_click_selector", side_effect=submit),
        ):
            result = await registration_module._submit_confirmation_code(page, "123456")

        self.assertTrue(result.accepted)

    async def test_confirmation_submission_classifies_cloudfront_without_invalid_code_rejection(self) -> None:
        page = MagicMock()
        page.url = "https://auth.ankama.com/register/ankama/code"
        page.locator.return_value.count = AsyncMock(return_value=1)
        navigation = MagicMock()
        navigation.__aenter__ = AsyncMock(return_value=navigation)
        navigation.__aexit__ = AsyncMock(return_value=None)
        blocked_response = MagicMock()
        blocked_response.ok = False
        blocked_response.status = 403
        blocked_response.url = "https://auth.ankama.com/register/ankama/code"
        blocked_response.text = AsyncMock(return_value="403 ERROR Request blocked. Generated by CloudFront.")
        navigation.value = asyncio.get_running_loop().create_future()
        navigation.value.set_result(blocked_response)
        page.expect_navigation.return_value = navigation

        with (
            patch.object(registration_module, "human_type_selector", new=AsyncMock()),
            patch.object(registration_module, "human_click_selector", new=AsyncMock()),
        ):
            result = await registration_module._submit_confirmation_code(page, "123456")

        self.assertFalse(result.accepted)
        self.assertFalse(result.rejected)
        self.assertTrue(result.waf_blocked)

    async def test_retries_duplicate_email_in_the_same_browser_page(self) -> None:
        page = MagicMock()
        page.url = "https://auth.ankama.com/register/ankama/form-submit"
        page.goto = AsyncMock()
        browser_context = FakeBrowserContext(page)
        initial_options = _registration_options()
        replacement_options = replace(
            initial_options,
            email="replacement@example.com",
            mail_provider=FakeMailProvider(),
        )
        duplicate_failure = registration_module._RegistrationWaitResult(
            success=False,
            reason="registration form is still present after submit",
            form_errors=('"new@example.com" est déjà lié à un compte existant.',),
        )
        replacement_options_factory = AsyncMock(return_value=replacement_options)

        with (
            patch.object(registration_module, "launch_browser_context", return_value=browser_context),
            patch.object(registration_module, "get_registration_state", new=AsyncMock(return_value="state")),
            patch.object(registration_module, "_wait_for_registration_form_ready", new=AsyncMock()),
            patch.object(
                registration_module,
                "_submit_registration_attempt",
                new=AsyncMock(return_value=duplicate_failure),
            ),
            patch.object(
                registration_module,
                "_submit_replacement_email_attempt",
                new=AsyncMock(return_value=registration_module._RegistrationWaitResult(success=True)),
            ) as submit_replacement_email_attempt,
            patch.object(registration_module, "MailAccountController") as mail_account_controller,
            patch.object(registration_module, "BotStorageController") as bot_storage_controller,
            patch.object(registration_module, "human_wait", new=AsyncMock()),
            self.assertLogs(registration_module.logger, level="INFO") as logs,
        ):
            result = await registration_module.register_account(
                initial_options,
                replacement_options_factory=replacement_options_factory,
            )

        self.assertTrue(result.success)
        self.assertEqual(result.email, "replacement@example.com")
        browser_context.new_page.assert_awaited_once()
        page.goto.assert_awaited_once()
        replacement_options_factory.assert_awaited_once_with(initial_options)
        submit_replacement_email_attempt.assert_awaited_once_with(page, replacement_options)
        mail_account_controller.return_value.quarantine.assert_called_once_with(
            "new@example.com", "Address already linked to an Ankama account"
        )
        bot_storage_controller.return_value.save_account.assert_called_once_with(
            "replacement@example.com",
            "password",
            schedule_profile=None,
        )
        self.assertEqual(len(logs.output), 1)
        self.assertIn(
            "Ankama accepted replacement@example.com after 1 rejected mailbox(es); account saved.",
            logs.output[0],
        )

    async def test_replacement_attempt_only_replaces_the_email_field(self) -> None:
        page = MagicMock()
        page.url = "https://auth.ankama.com/register/ankama/form-submit"
        login_field = MagicMock()
        login_field.first.fill = AsyncMock()
        page.locator.return_value = login_field
        wait_result = registration_module._RegistrationWaitResult(success=True)

        with (
            patch.object(registration_module, "human_type_selector", new=AsyncMock()) as human_type_selector,
            patch.object(registration_module, "human_wait", new=AsyncMock()),
            patch.object(
                registration_module, "human_click_selector", new=AsyncMock()
            ) as human_click_selector,
            patch.object(registration_module, "_wait_for_result", new=AsyncMock(return_value=wait_result)),
        ):
            result = await registration_module._submit_replacement_email_attempt(
                page,
                _registration_options(),
            )

        self.assertIs(result, wait_result)
        login_field.first.fill.assert_awaited_once_with("")
        human_type_selector.assert_awaited_once_with(page, "#ankama-registration-login", "new@example.com")
        human_click_selector.assert_awaited_once_with(page, "button[type='submit']")

    async def test_register_next_available_email_finalizes_the_replacement_email(self) -> None:
        registration_result = RegistrationResult(
            success=True,
            email="replacement@example.com",
            password="password",
            final_url="https://auth.ankama.com/login-authorized",
        )

        with (
            patch.object(registration_module, "_next_email_to_register", return_value="initial@example.com"),
            patch.object(
                registration_module,
                "_register_email",
                new=AsyncMock(return_value=registration_result),
            ),
            patch.object(
                registration_module, "_finalize_registration_attempt"
            ) as finalize_registration_attempt,
        ):
            result = await registration_module.register_next_available_email("profile")

        self.assertIs(result, registration_result)
        finalize_registration_attempt.assert_called_once_with("replacement@example.com", registration_result)

    async def test_register_next_available_email_does_not_provision_smailpro_without_api_key(self) -> None:
        with (
            patch.object(registration_module.SettingsService, "sonji_api_key", return_value=None),
            patch.object(registration_module, "MailAccountController") as mail_account_controller,
        ):
            mail_account_controller.return_value.peek_next_available_email.return_value = None
            result = await registration_module.register_next_available_email("profile")

        self.assertIsNone(result)
        mail_account_controller.return_value.provision_smailpro_email.assert_not_called()

    async def test_registration_skips_when_smailpro_attempts_are_exhausted(self) -> None:
        message = "SmailPro returned no mailbox with a separated name."
        with (
            patch.object(registration_module.SettingsService, "sonji_api_key", return_value="api-key"),
            patch.object(registration_module, "MailAccountController") as mail_account_controller,
            patch.object(registration_module, "_register_email", new_callable=AsyncMock) as register_email,
            self.assertLogs(registration_module.logger, level="WARNING") as logs,
        ):
            controller = mail_account_controller.return_value
            controller.peek_next_available_email.return_value = None
            controller.provision_smailpro_email.side_effect = (
                registration_module.SmailProMailboxAttemptsExhausted(message)
            )
            result = await registration_module.register_next_available_email("profile")

        self.assertIsNone(result)
        register_email.assert_not_awaited()
        self.assertIn(message, logs.output[0])

    async def test_batch_continues_with_gmail_after_outlook_provider_outage(self) -> None:
        outlook_failure = RegistrationResult(
            success=False,
            email="temp@outlook.com",
            password="password",
            final_url="https://auth.ankama.com/register/ankama/code",
            error="Outlook token refresh failed: 400 unauthorized_client - AADSTS700016",
            outlook_generation_disabled=True,
        )
        gmail_success = RegistrationResult(
            success=True,
            email="temp@gmail.com",
            password="password",
            final_url="https://auth.ankama.com/login-authorized",
        )

        with (
            patch.object(
                registration_module,
                "_next_email_to_register",
                side_effect=["temp@outlook.com", "temp@gmail.com", None],
            ),
            patch.object(
                registration_module,
                "_register_email",
                new=AsyncMock(side_effect=[outlook_failure, gmail_success]),
            ) as register_email,
            patch.object(
                registration_module, "_finalize_registration_attempt"
            ) as finalize_registration_attempt,
            patch.object(registration_module.asyncio, "sleep", new=AsyncMock()),
        ):
            await registration_module.register_available_emails("profile")

        self.assertEqual(register_email.await_count, 2)
        finalize_registration_attempt.assert_has_calls(
            [
                call("temp@outlook.com", outlook_failure),
                call("temp@gmail.com", gmail_success),
            ]
        )

    async def test_preserves_mailbox_when_cloudfront_blocks_form_load(self) -> None:
        page = MagicMock()
        page.url = "https://auth.ankama.com/register/ankama"
        page.goto = AsyncMock()
        page.content = AsyncMock(return_value="403 ERROR Request blocked. Generated by CloudFront.")

        with (
            patch.object(registration_module, "launch_browser_context", return_value=FakeBrowserContext(page)),
            patch.object(registration_module, "get_registration_state", new=AsyncMock(return_value="state")),
            patch.object(registration_module, "MailAccountController") as mail_account_controller,
        ):
            result = await registration_module.register_account(_registration_options())

        self.assertFalse(result.success)
        self.assertEqual(result.error, "WAF/CloudFront blocked registration page")
        mail_account_controller.return_value.quarantine.assert_not_called()

    async def test_marks_outlook_provider_outage_for_batch_continuation(self) -> None:
        page = MagicMock()
        page.url = "https://auth.ankama.com/register/ankama/code"
        page.goto = AsyncMock()
        browser_context = FakeBrowserContext(page)
        provider_error = HaapiHttpError(
            "Outlook token refresh failed: 400 unauthorized_client - AADSTS700016",
            400,
        )

        with (
            patch.object(registration_module, "launch_browser_context", return_value=browser_context),
            patch.object(registration_module, "get_registration_state", new=AsyncMock(return_value="state")),
            patch.object(registration_module, "_wait_for_registration_form_ready", new=AsyncMock()),
            patch.object(
                registration_module,
                "_submit_registration_attempt",
                new=AsyncMock(side_effect=provider_error),
            ),
            patch.object(registration_module, "human_wait", new=AsyncMock()),
        ):
            result = await registration_module.register_account(_registration_options())

        self.assertFalse(result.success)
        self.assertTrue(result.outlook_generation_disabled)

    async def test_saves_account_after_successful_registration(self) -> None:
        page = MagicMock()
        page.url = "https://auth.ankama.com/login-authorized"
        page.goto = AsyncMock()
        page.click = AsyncMock()
        browser_context = FakeBrowserContext(page)

        with (
            patch.object(
                registration_module,
                "launch_browser_context",
                return_value=browser_context,
            ),
            patch.object(
                registration_module,
                "get_registration_state",
                new=AsyncMock(return_value="state"),
            ),
            patch.object(
                registration_module,
                "_wait_for_registration_form_ready",
                new=AsyncMock(),
            ),
            patch.object(
                registration_module,
                "_fill_registration_form",
                new=AsyncMock(),
            ),
            patch.object(
                registration_module,
                "_wait_for_result",
                new=AsyncMock(return_value=registration_module._RegistrationWaitResult(success=True)),
            ),
            patch.object(
                registration_module,
                "human_click_selector",
                new=AsyncMock(),
            ) as human_click_selector,
            patch.object(registration_module, "BotStorageController") as bot_storage_controller,
            patch.object(registration_module.asyncio, "sleep", new=AsyncMock()),
            patch.object(registration_module, "human_wait", new=AsyncMock()),
        ):
            result = await registration_module.register_account(_registration_options())

        self.assertTrue(result.success)
        human_click_selector.assert_awaited_once_with(page, "button[type='submit']")
        bot_storage_controller.return_value.save_account.assert_called_once_with(
            "new@example.com",
            "password",
            schedule_profile=None,
        )

    async def test_does_not_save_account_when_persistence_is_disabled(self) -> None:
        page = MagicMock()
        page.url = "https://auth.ankama.com/login-authorized"
        page.goto = AsyncMock()
        browser_context = FakeBrowserContext(page)

        with (
            patch.object(registration_module, "launch_browser_context", return_value=browser_context),
            patch.object(registration_module, "get_registration_state", new=AsyncMock(return_value="state")),
            patch.object(registration_module, "_wait_for_registration_form_ready", new=AsyncMock()),
            patch.object(registration_module, "_fill_registration_form", new=AsyncMock()),
            patch.object(
                registration_module,
                "_wait_for_result",
                new=AsyncMock(return_value=registration_module._RegistrationWaitResult(success=True)),
            ),
            patch.object(registration_module, "human_click_selector", new=AsyncMock()),
            patch.object(registration_module, "BotStorageController") as bot_storage_controller,
            patch.object(registration_module, "human_wait", new=AsyncMock()),
        ):
            result = await registration_module.register_account(_registration_options(persist_account=False))

        self.assertTrue(result.success)
        bot_storage_controller.return_value.save_account.assert_not_called()

    async def test_returns_failure_when_registration_times_out(self) -> None:
        page = MagicMock()
        page.url = "https://auth.ankama.com/register/ankama"
        page.goto = AsyncMock()
        page.click = AsyncMock()
        page.content = AsyncMock(return_value="<html>registration failed</html>")
        browser_context = FakeBrowserContext(page)
        failure = registration_module._RegistrationWaitResult(
            success=False,
            reason="registration form is still present after submit; visible form errors: Cette adresse Email n'est pas valide",
        )

        with (
            patch.object(
                registration_module,
                "launch_browser_context",
                return_value=browser_context,
            ),
            patch.object(
                registration_module,
                "get_registration_state",
                new=AsyncMock(return_value="state"),
            ),
            patch.object(
                registration_module,
                "_wait_for_registration_form_ready",
                new=AsyncMock(),
            ),
            patch.object(
                registration_module,
                "_fill_registration_form",
                new=AsyncMock(),
            ),
            patch.object(
                registration_module,
                "_wait_for_result",
                new=AsyncMock(return_value=failure),
            ),
            patch.object(
                registration_module,
                "human_click_selector",
                new=AsyncMock(),
            ),
            patch.object(registration_module, "BotStorageController") as bot_storage_controller,
            patch.object(registration_module, "MailAccountController") as mail_account_controller,
            patch.object(registration_module.asyncio, "sleep", new=AsyncMock()),
            patch.object(registration_module, "human_wait", new=AsyncMock()),
            self.assertLogs(registration_module.logger, level="ERROR") as logs,
        ):
            result = await registration_module.register_account(_registration_options())

        self.assertFalse(result.success)
        self.assertEqual(result.error, failure.reason)
        bot_storage_controller.return_value.save_account.assert_not_called()
        registration_module._finalize_registration_attempt(result.email, result)
        mail_account_controller.return_value.quarantine.assert_called_once_with(
            "new@example.com", "Registration rejected by Ankama"
        )
        self.assertEqual(len(logs.output), 1)
        self.assertIn("mailbox discarded", logs.output[0])

    async def test_wait_for_result_reports_visible_form_errors(self) -> None:
        page = MagicMock()
        page.url = "https://auth.ankama.com/register/ankama/form-submit"
        page.content = AsyncMock(return_value="<html><body>form rerendered</body></html>")

        with (
            patch.object(registration_module.asyncio, "sleep", new=AsyncMock()),
            patch.object(
                registration_module,
                "_extract_registration_form_errors",
                new=AsyncMock(return_value=("Adresse email deja utilisee",)),
            ),
        ):
            result = await registration_module._wait_for_result(
                page,
                _registration_options(),
                started_at=registration_module.datetime.now(registration_module.UTC),
            )

        self.assertFalse(result.success)
        self.assertEqual(result.form_errors, ("Adresse email deja utilisee",))
        self.assertIn("Adresse email deja utilisee", result.reason or "")

    async def test_registration_confirmation_timeout_quarantines_email(
        self,
    ) -> None:
        page = MagicMock()
        page.url = "https://auth.ankama.com/register/ankama/code"

        with (
            patch.object(registration_module, "MailAccountController") as mail_account_controller,
            self.assertRaises(registration_module.MailboxCodeTimeoutError),
        ):
            await registration_module._handle_confirmation_code(
                page,
                replace(_registration_options(confirmation_timeout_seconds=1), mail_provider=FakeMailProvider(code=None)),
                started_at=registration_module.datetime.now(registration_module.UTC),
            )

        mail_account_controller.return_value.quarantine.assert_called_once_with(
            "new@example.com", "Confirmation code timed out"
        )
