import asyncio
import logging
import random
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from urllib.parse import parse_qs, parse_qsl, urlparse

from ankama_launcher_emulator.consts import ENV_PATH
from ankama_launcher_emulator.controller.bot_storage import (
    BotStorageController,
)
from ankama_launcher_emulator.controller.mail_account import (
    MailAccountController,
)
from ankama_launcher_emulator.controller.proxy import ProxyController
from ankama_launcher_emulator.controller.schedule_profile import (
    ScheduleProfileController,
)
from ankama_launcher_emulator.exceptions import HaapiHttpError
from ankama_launcher_emulator.haapi.urls import (
    REDIRECT_URI,
    build_register_url,
)
from ankama_launcher_emulator.utils.proxy import build_http_proxy_url
from ankama_launcher_emulator.web._client.browser import (
    launch_browser_context,
)
from ankama_launcher_emulator.web._client.browser_interactions import (
    detect_antibot_marker,
    human_click_selector,
    human_type_selector,
    human_wait,
    is_waf_or_cloudfront_block,
    visible_form_error_texts,
)
from ankama_launcher_emulator.web._client.mail_providers.base import (
    MailboxCodeTimeoutError,
)
from ankama_launcher_emulator.web._client.mail_providers.config import (
    resolve_mail_provider,
    snapshot_confirmation_inbox,
)
from ankama_launcher_emulator.web._client.mail_providers.smailpro import (
    SmailProMailboxAttemptsExhausted,
    is_outlook_token_refresh_failure,
)
from ankama_launcher_emulator.web.auth.identity import (
    DEFAULT_PASSWORD,
    random_identity,
)
from ankama_launcher_emulator.web.auth.models import (
    RegistrationOptions,
    RegistrationResult,
)
from ankama_launcher_emulator.web.auth.oauth_state import (
    get_registration_state,
)
from dotenv import load_dotenv
from playwright.async_api import Error as PlaywrightError
from playwright.async_api import Page, Request, Response

from src.controller.settings import SettingsService

logger = logging.getLogger(__name__)

MIN_DELAY_BETWEEN_ACCOUNTS_SEC = 8 * 60
MAX_DELAY_BETWEEN_ACCOUNTS_SEC = 20 * 60
REGISTRATION_FORM_READY_MARKERS = (
    'id="ankama-registration-login"',
    'id="ankama-registration-password"',
    'id="ankama-registration-birthday-day"',
    'id="ankama-registration-birthday-month"',
    'id="ankama-registration-birthday-year"',
    'type="submit"',
)


@dataclass(frozen=True)
class _RegistrationWaitResult:
    success: bool
    reason: str | None = None
    form_errors: tuple[str, ...] = ()
    antibot_marker: str | None = None


@dataclass(frozen=True)
class _ConfirmationCodeResult:
    accepted: bool
    rejected: bool = False
    waf_blocked: bool = False
    failure_reason: str | None = None


ReplacementOptionsFactory = Callable[[RegistrationOptions], Awaitable[RegistrationOptions | None]]


def is_aws_waf_marker(marker: str | None) -> bool:
    return marker in {"aws waf", "aws waf block"}


async def register_account(
    options: RegistrationOptions,
    *,
    replacement_options_factory: ReplacementOptionsFactory | None = None,
) -> RegistrationResult:
    logger.debug("[Register] Starting Ankama account registration for %s...", options.email)
    current_options = options
    rejected_mailbox_count = 0

    async with launch_browser_context(proxy_url=options.proxy_url, headless=False) as context:
        page = await context.new_page()
        try:
            state = await get_registration_state(page)
            register_url = build_register_url(state)
            await page.goto(
                register_url,
                wait_until="networkidle",
                timeout=20_000,
            )
            await _wait_for_registration_form_ready(page, options)
            await human_wait(min_seconds=3, max_seconds=4)
            discarded_email: str | None = None
            wait_result = await _submit_registration_attempt(page, current_options)

            while _is_duplicate_email_error(wait_result.form_errors):
                logger.debug(
                    "[Register] %s is already linked to an Ankama account; requesting a replacement.",
                    current_options.email,
                )
                MailAccountController().quarantine(
                    current_options.email, "Address already linked to an Ankama account"
                )
                discarded_email = current_options.email
                rejected_mailbox_count += 1
                if replacement_options_factory is None:
                    break
                replacement_options = await replacement_options_factory(current_options)
                if replacement_options is None:
                    break
                current_options = replacement_options
                wait_result = await _submit_replacement_email_attempt(page, current_options)

            if wait_result.success:
                if current_options.persist_account:
                    BotStorageController().save_account(
                        current_options.email,
                        current_options.password,
                        schedule_profile=current_options.schedule_profile,
                    )
                    persistence_status = "account saved"
                else:
                    persistence_status = "persistence disabled"
                logger.info(
                    "[Register] Ankama accepted %s after %d rejected mailbox(es); %s.",
                    current_options.email,
                    rejected_mailbox_count,
                    persistence_status,
                )
                return RegistrationResult(True, current_options.email, current_options.password, page.url)
            error = wait_result.reason or "registration did not complete before timeout"
            result = RegistrationResult(
                False,
                current_options.email,
                current_options.password,
                page.url,
                error,
                wait_result.antibot_marker,
            )
            mailbox_discarded = (
                _is_discardable_email_error(result) and current_options.email != discarded_email
            )
            if mailbox_discarded:
                MailAccountController().quarantine(current_options.email, "Registration rejected by Ankama")
            logger.error(
                "[Register] Registration failed for %s after %d rejected mailbox(es)%s: %s",
                current_options.email,
                rejected_mailbox_count,
                "; mailbox discarded" if mailbox_discarded else "",
                error,
            )
            return result
        except HaapiHttpError as exc:
            logger.error("[Register] Registration failed for %s: %s", current_options.email, exc)
            logger.debug("[Register] Failure at URL %s", page.url, exc_info=True)
            return RegistrationResult(
                False,
                current_options.email,
                current_options.password,
                page.url,
                str(exc),
                outlook_generation_disabled=is_outlook_token_refresh_failure(exc),
            )
        except Exception as exc:
            if is_waf_or_cloudfront_block(status_code=None, content=str(exc)):
                logger.error(
                    "[Register] WAF/CloudFront blocked registration for %s after %d rejected mailbox(es): %s",
                    current_options.email,
                    rejected_mailbox_count,
                    exc,
                )
                return RegistrationResult(
                    False,
                    current_options.email,
                    current_options.password,
                    page.url,
                    str(exc),
                )
            logger.error("[Register] Registration failed for %s: %s", current_options.email, exc)
            logger.debug("[Register] Failure at URL %s", page.url, exc_info=True)
            return RegistrationResult(
                False, current_options.email, current_options.password, page.url, str(exc)
            )


async def _submit_registration_attempt(page: Page, options: RegistrationOptions) -> _RegistrationWaitResult:
    await _fill_registration_form(page, options)
    await snapshot_confirmation_inbox(options.mail_provider)
    started_at = datetime.now(UTC)
    await human_click_selector(page, "button[type='submit']")
    logger.debug("[Register] Clicked submit, URL: %s", page.url)
    return await _wait_for_result(page, options, started_at)


async def _submit_replacement_email_attempt(
    page: Page, options: RegistrationOptions
) -> _RegistrationWaitResult:
    await page.locator("#ankama-registration-login").first.fill("")
    await human_type_selector(page, "#ankama-registration-login", options.email)
    await human_wait(min_seconds=0.3, max_seconds=0.5)
    await snapshot_confirmation_inbox(options.mail_provider)
    started_at = datetime.now(UTC)
    await human_click_selector(page, "button[type='submit']")
    logger.debug("[Register] Retried submit with replacement email %s, URL: %s", options.email, page.url)
    return await _wait_for_result(page, options, started_at)


async def _fill_registration_form(page: Page, options: RegistrationOptions) -> None:
    identity = options.identity
    await page.wait_for_selector("#ankama-registration-login", timeout=15_000)

    for field_id, value in [
        ("#ankama-registration-login", options.email),
        ("#ankama-registration-password", options.password),
        ("#ankama-registration-lastname", identity.lastname),
        ("#ankama-registration-firstname", identity.firstname),
    ]:
        await human_type_selector(page, field_id, value)
        await human_wait(min_seconds=0.3, max_seconds=0.5)

    for field_id, value in [
        ("#ankama-registration-birthday-day", identity.birthday_day.zfill(2)),
        ("#ankama-registration-birthday-month", identity.birthday_month.zfill(2)),
        ("#ankama-registration-birthday-year", identity.birthday_year),
    ]:
        await human_click_selector(page, field_id)
        await page.select_option(field_id, value)
        await human_wait(min_seconds=0.3, max_seconds=0.5)


async def _wait_for_registration_form_ready(page: Page, options: RegistrationOptions) -> None:
    timeout_seconds = _registration_timeout_seconds(options)
    for second_index in range(timeout_seconds):
        html = await page.content()
        if _is_registration_form_ready(html):
            return

        if is_waf_or_cloudfront_block(status_code=None, content=html):
            raise RuntimeError("WAF/CloudFront blocked registration page")

        antibot_detection = detect_antibot_marker(html)
        if antibot_detection is not None and (second_index == 0 or second_index % 15 == 0):
            logger.info(
                "[Register] %s detected before form fill; solve it in the browser window. (%ds elapsed)",
                antibot_detection.name,
                second_index,
            )
        elif second_index > 0 and second_index % 15 == 0:
            logger.debug(
                "[Register] Waiting for registration form... (%ds / %ds)",
                second_index,
                timeout_seconds,
            )
        await asyncio.sleep(1)
    raise TimeoutError(f"registration form did not become ready before timeout at {page.url}")


def _has_registration_callback_code(url: str) -> bool:
    callback = urlparse(url)
    params = parse_qs(callback.query, keep_blank_values=True)
    return (
        callback._replace(query="", fragment="").geturl() == REDIRECT_URI
        and len(params.get("code", [])) == 1
        and bool(params["code"][0])
        and "error" not in params
    )


async def _submit_confirmation_code(page: Page, code: str) -> _ConfirmationCodeResult:
    logger.debug("[Register] Submitting email confirmation code from %s.", urlparse(page.url).path)
    if await page.locator("#otp").count() > 0:
        await human_type_selector(page, "#otp", code)
    else:
        for index, digit in enumerate(code, start=1):
            selector = f'input[name="n{index}"]'
            if await page.locator(selector).count() > 0:
                await human_type_selector(page, selector, digit)
    navigation_steps: list[str] = []
    confirmation_url = urlparse(page.url)._replace(query="", fragment="")
    callback_received = False

    def record_navigation(request: Request, status: str) -> None:
        if not request.is_navigation_request() or request.frame != page.main_frame:
            return
        target = urlparse(request.url)
        query_keys = sorted({key for key, _ in parse_qsl(target.query, keep_blank_values=True)})
        navigation_steps.append(f"{request.method} {target.path} ({status}, query_keys={query_keys})")

    def record_response(response: Response) -> None:
        nonlocal callback_received
        request = response.request
        record_navigation(request, f"HTTP {response.status}")
        previous = request.redirected_from
        if (
            response.status == 400
            and _has_registration_callback_code(request.url)
            and request.is_navigation_request()
            and request.frame == page.main_frame
            and previous is not None
            and previous.method == "POST"
            and urlparse(previous.url)._replace(query="", fragment="") == confirmation_url
        ):
            callback_received = True

    def record_failed_request(request: Request) -> None:
        record_navigation(request, request.failure or "request failed")

    page.on("response", record_response)
    page.on("requestfailed", record_failed_request)
    try:
        async with page.expect_navigation(wait_until="domcontentloaded", timeout=30_000) as navigation:
            await human_click_selector(page, "button[type='submit']")
        response: Response | None = await navigation.value
    except PlaywrightError as error:
        if callback_received and "net::ERR_HTTP_RESPONSE_CODE_FAILURE" in str(error):
            logger.info(
                "[Register] Confirmation returned an authorization code; callback page returned HTTP 400."
            )
            return _ConfirmationCodeResult(accepted=True)
        logger.warning(
            "[Register] Confirmation navigation failed: %s",
            " -> ".join(navigation_steps) or "no navigation events captured",
        )
        raise
    finally:
        page.remove_listener("response", record_response)
        page.remove_listener("requestfailed", record_failed_request)
    logger.debug("[Register] Confirmation navigation: %s", " -> ".join(navigation_steps))
    response_body = await response.text() if response is not None and response.status == 403 else ""
    waf_blocked = response is not None and is_waf_or_cloudfront_block(
        status_code=response.status,
        content=response_body,
    )
    accepted = _has_registration_callback_code(page.url)
    rejected = response is not None and response.status == 403 and not waf_blocked
    form_errors = (
        await visible_form_error_texts(page) if not accepted and not rejected and not waf_blocked else ()
    )
    response_path = urlparse(response.url).path if response is not None else None
    page_path = urlparse(page.url).path
    failure_reason = None
    if not accepted and not rejected and not waf_blocked:
        details = [
            f"response status={response.status if response is not None else None}",
            f"response path={response_path}",
            f"page path={page_path}",
        ]
        if form_errors:
            details.append(f"visible form errors: {' | '.join(form_errors)}")
        failure_reason = "confirmation code submission did not reach the expected redirect; " + "; ".join(
            details
        )
    result = _ConfirmationCodeResult(
        accepted=accepted,
        rejected=rejected,
        waf_blocked=waf_blocked,
        failure_reason=failure_reason,
    )
    logger.debug(
        "[Register] Confirmation code submission result: response_present=%s status=%s ok=%s "
        "response_path=%s page_path=%s accepted=%s rejected=%s waf_blocked=%s "
        "visible_form_errors=%s failure_reason=%s",
        response is not None,
        response.status if response is not None else None,
        response.ok if response is not None else None,
        response_path,
        page_path,
        result.accepted,
        result.rejected,
        result.waf_blocked,
        form_errors,
        result.failure_reason,
    )
    return result


async def _handle_confirmation_code(
    page: Page, options: RegistrationOptions, started_at: datetime
) -> _ConfirmationCodeResult:
    logger.debug("[Register] Email confirmation required at %s.", urlparse(page.url).path)
    submitting_code = False

    async def via_browser() -> _ConfirmationCodeResult:
        while submitting_code or "/register/ankama/code" in page.url:
            await asyncio.sleep(0.3)
        result = _ConfirmationCodeResult(accepted=_has_registration_callback_code(page.url))
        logger.debug(
            "[Register] Browser left confirmation page: page_path=%s accepted=%s.",
            urlparse(page.url).path,
            result.accepted,
        )
        return result

    async def via_mailbox() -> _ConfirmationCodeResult:
        nonlocal submitting_code
        code = await options.mail_provider.wait_for_code(
            since=started_at,
            timeout_seconds=options.confirmation_timeout_seconds,
        )
        if code is None:
            logger.debug("[Register] Mailbox did not provide a confirmation code before its deadline.")
            raise MailboxCodeTimeoutError(
                f"Timed out waiting for registration confirmation code for {options.email}"
            )
        logger.debug("[Register] Mailbox provided a confirmation code.")
        if "/register/ankama/code" not in page.url:
            logger.debug(
                "[Register] Confirmation page was left before mailbox code submission: page_path=%s.",
                urlparse(page.url).path,
            )
            return _ConfirmationCodeResult(accepted=False)
        submitting_code = True
        return await _submit_confirmation_code(page, code)

    tasks = {
        "browser": asyncio.create_task(via_browser()),
        "mailbox": asyncio.create_task(via_mailbox()),
    }
    done, pending = await asyncio.wait(
        tasks.values(),
        return_when=asyncio.FIRST_COMPLETED,
        timeout=options.confirmation_timeout_seconds,
    )
    for source, task in tasks.items():
        if task in pending:
            logger.debug("[Register] Cancelling pending %s confirmation task.", source)
            task.cancel()
    if pending:
        await asyncio.gather(*pending, return_exceptions=True)
    for source, task in tasks.items():
        if task not in done:
            continue
        exception = task.exception()
        if exception is None:
            result = task.result()
            logger.debug(
                "[Register] %s confirmation task completed: accepted=%s rejected=%s waf_blocked=%s.",
                source,
                result.accepted,
                result.rejected,
                result.waf_blocked,
            )
        if isinstance(exception, MailboxCodeTimeoutError):
            MailAccountController().quarantine(options.email, "Confirmation code timed out")
            raise exception
    results = [task.result() for task in done if not task.cancelled()]
    return next((result for result in results if result.accepted), _ConfirmationCodeResult(accepted=False))


async def _wait_for_result(
    page: Page, options: RegistrationOptions, started_at: datetime
) -> _RegistrationWaitResult:
    code_handled = False
    timeout_seconds = _registration_timeout_seconds(options)
    for second_index in range(timeout_seconds):
        await asyncio.sleep(0.5)
        current_url = page.url
        html = await page.content()

        if "/register/ankama/code" in current_url and not code_handled:
            code_handled = True
            confirmation_result = await _handle_confirmation_code(page, options, started_at)
            if confirmation_result.accepted:
                return _RegistrationWaitResult(success=True)
            reason = (
                confirmation_result.failure_reason or "email confirmation code was not submitted or accepted"
            )
            if confirmation_result.waf_blocked:
                reason = "WAF/CloudFront blocked confirmation code submission"
            elif confirmation_result.rejected:
                reason = "Ankama rejected confirmation code"
            return _RegistrationWaitResult(
                success=False,
                reason=reason,
            )

        form_errors = ()
        if second_index > 5:
            form_errors = await _extract_registration_form_errors(page)

        form_is_ready = _is_registration_form_ready(html)
        if is_waf_or_cloudfront_block(status_code=None, content=html):
            reason = "WAF/CloudFront blocked registration page"
            logger.debug("[Register] %s", reason)
            return _RegistrationWaitResult(success=False, reason=reason)
        antibot_detection = detect_antibot_marker(html)
        if form_errors:
            reason = _format_form_failure_reason(
                form_errors=form_errors,
                current_url=current_url,
                antibot_marker=None,
            )
            logger.debug("[Register] %s", reason)
            return _RegistrationWaitResult(
                success=False,
                reason=reason,
                form_errors=form_errors,
            )

        if antibot_detection is not None:
            reason = f"registration blocked by antibot marker {antibot_detection.name} at {current_url}"
            logger.debug("[Register] %s", reason)
            return _RegistrationWaitResult(
                success=False,
                reason=reason,
                antibot_marker=antibot_detection.name,
            )

        if form_is_ready and second_index > 5:
            reason = _format_form_failure_reason(
                form_errors=(),
                current_url=current_url,
                antibot_marker=None,
            )
            logger.debug("[Register] %s", reason)
            return _RegistrationWaitResult(
                success=False,
                reason=reason,
            )
        if second_index > 0 and second_index % 15 == 0 and antibot_detection is None:
            logger.debug(
                "[Register] Still waiting... (%ds / %ds)",
                second_index,
                timeout_seconds,
            )
    return _RegistrationWaitResult(
        success=False,
        reason=f"registration did not complete before timeout at {page.url}",
    )


def _registration_timeout_seconds(options: RegistrationOptions) -> int:
    return min(options.confirmation_timeout_seconds, 60)


def _is_registration_form_ready(html: str) -> bool:
    return all(marker in html for marker in REGISTRATION_FORM_READY_MARKERS)


async def _extract_registration_form_errors(page: Page) -> tuple[str, ...]:
    return await visible_form_error_texts(page)


def _format_form_failure_reason(
    *,
    form_errors: tuple[str, ...],
    current_url: str,
    antibot_marker: str | None,
) -> str:
    reason = f"registration form is still present after submit at {current_url}"
    details: list[str] = []
    if form_errors:
        details.append(f"visible form errors: {' | '.join(form_errors)}")
    if antibot_marker is not None:
        details.append(f"antibot marker: {antibot_marker}")
    if not details:
        return f"{reason}; no visible form error text found"
    return f"{reason}; {'; '.join(details)}"


async def _register_email(
    email: str,
    schedule_profile: str,
) -> RegistrationResult:
    profile = ScheduleProfileController().get_profile(schedule_profile)
    if profile is None:
        raise ValueError(f"Unknown schedule profile {schedule_profile}")
    proxy = ProxyController().get_proxy(profile.proxy_id)
    options = RegistrationOptions(
        email=email,
        password=DEFAULT_PASSWORD,
        identity=random_identity(),
        mail_provider=resolve_mail_provider(email),
        schedule_profile=schedule_profile,
        proxy_url=build_http_proxy_url(proxy) if proxy is not None else None,
    )

    async def replacement_options_factory(
        current_options: RegistrationOptions,
    ) -> RegistrationOptions | None:
        replacement_email = await asyncio.to_thread(_next_email_to_register)
        if replacement_email is None:
            return None
        return replace(
            current_options,
            email=replacement_email,
            mail_provider=resolve_mail_provider(replacement_email),
        )

    return await register_account(options, replacement_options_factory=replacement_options_factory)


_DISCARDABLE_EMAIL_ERROR_MARKERS = (
    "n'est pas valide",
    "compte existant",
    "ankama rejected confirmation code",
)


def _is_duplicate_email_error(form_errors: tuple[str, ...]) -> bool:
    return any("compte existant" in error.casefold() for error in form_errors)


def _is_discardable_email_error(result: RegistrationResult) -> bool:
    return result.error is not None and any(
        marker in result.error.casefold() for marker in _DISCARDABLE_EMAIL_ERROR_MARKERS
    )


def _finalize_registration_attempt(email: str, result: RegistrationResult) -> None:
    if result.success:
        MailAccountController().mark_used(email)


def _next_email_to_register() -> str | None:
    email = MailAccountController().peek_next_available_email()
    if email is not None:
        return email
    api_key = SettingsService().sonji_api_key()
    if api_key is None:
        return None
    try:
        return MailAccountController().provision_smailpro_email(api_key)
    except SmailProMailboxAttemptsExhausted as error:
        logger.warning("[Register] %s", error)
        return None


async def register_next_available_email(
    schedule_profile: str,
) -> RegistrationResult | None:
    email = await asyncio.to_thread(_next_email_to_register)
    if email is None:
        return None
    result = await _register_email(email, schedule_profile)
    _finalize_registration_attempt(result.email, result)
    return result


def _first_schedule_profile_id() -> str:
    profiles = ScheduleProfileController().get_all_profiles()
    if not profiles:
        raise ValueError("Did not found any profile")
    return min(profiles)


async def register_available_emails(schedule_profile: str):
    while (email := await asyncio.to_thread(_next_email_to_register)) is not None:
        result = await _register_email(email, schedule_profile)
        _finalize_registration_attempt(result.email, result)
        if result.success:
            await asyncio.sleep(
                random.randint(MIN_DELAY_BETWEEN_ACCOUNTS_SEC, MAX_DELAY_BETWEEN_ACCOUNTS_SEC)
            )
            continue
        if _is_discardable_email_error(result):
            continue
        if result.outlook_generation_disabled:
            logger.warning("[Register] Outlook is unavailable; continuing batch with Gmail.")
            continue
        if result.antibot_marker is not None:
            logger.warning(
                "[Register] Stopping batch after antibot marker %s on %s",
                result.antibot_marker,
                result.email,
            )
            return
        logger.warning(
            "[Register] Stopping batch after failed registration for %s: %s",
            result.email,
            result.error,
        )
        return
    logger.warning("No more email available")


if __name__ == "__main__":
    load_dotenv(ENV_PATH)
    logger.setLevel(logging.DEBUG)
    logger.addHandler(logging.StreamHandler())
    asyncio.run(register_available_emails(_first_schedule_profile_id()))
