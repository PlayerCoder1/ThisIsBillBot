import asyncio
import logging
import re
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

import requests
from ankama_launcher_emulator.consts import (
    SMAILPRO_OUTLOOK_DISABLED_UNTIL_PATH,
)
from ankama_launcher_emulator.exceptions import HaapiHttpError
from ankama_launcher_emulator.utils.atomic_file import (
    acquire_file_lock,
    atomic_write_text,
)
from ankama_launcher_emulator.utils.email_address import has_valid_email_format
from ankama_launcher_emulator.utils.internet import raise_for_status_with_content
from ankama_launcher_emulator.web._client.mail_providers.manual import (
    extract_confirmation_code,
)
from pydantic import BaseModel, ValidationError

logger = logging.getLogger(__name__)
logger.setLevel(logging.DEBUG)

SMAILPRO_BASE_URL = "https://app.sonjj.com"
SMAILPRO_CODE_TIMEOUT_SECONDS = 2 * 60
SMAILPRO_INITIAL_DELAY_SECONDS = 15.0
SMAILPRO_POLL_INTERVAL_SECONDS = 15.0
SMAILPRO_REQUEST_TIMEOUT_SECONDS = 15.0
SMAILPRO_OUTLOOK_DISABLE_DURATION = timedelta(days=1)
SMAILPRO_MAILBOX_PAGE_LIMIT = 3

MailboxKind = Literal["gmail", "outlook"]
_MAILBOX_PATH: dict[MailboxKind, str] = {"gmail": "temp_gmail", "outlook": "temp_outlook"}


@dataclass(frozen=True)
class SmailProSettings:
    api_key: str
    email: str
    kind: MailboxKind
    timestamp: int
    consumed_message_ids: frozenset[str] = frozenset()
    mark_message_consumed: Callable[[str], None] | None = None


class GmailMailbox(BaseModel):
    email: str
    timestamp: int


class OutlookMailbox(BaseModel):
    emails: list[str]
    timestamp: int


class MailboxPagination(BaseModel):
    total_pages: int


class GmailMailboxPage(BaseModel):
    data: list[GmailMailbox]
    pagination: MailboxPagination


class OutlookMailboxPage(BaseModel):
    data: list[OutlookMailbox]
    pagination: MailboxPagination


class SmailProMailboxAttemptsExhausted(ValueError):
    pass


class SmailProMailboxListError(RuntimeError):
    pass


class OutlookDisableState(BaseModel):
    disabled_until: datetime


def is_outlook_generation_disabled(*, now: datetime | None = None) -> bool:
    if not SMAILPRO_OUTLOOK_DISABLED_UNTIL_PATH.exists():
        return False
    state = OutlookDisableState.model_validate_json(
        SMAILPRO_OUTLOOK_DISABLED_UNTIL_PATH.read_text(encoding="utf-8")
    )
    return state.disabled_until > (now or datetime.now(UTC))


def disable_outlook_generation() -> datetime:
    disabled_until = datetime.now(UTC) + SMAILPRO_OUTLOOK_DISABLE_DURATION
    with acquire_file_lock(SMAILPRO_OUTLOOK_DISABLED_UNTIL_PATH):
        if SMAILPRO_OUTLOOK_DISABLED_UNTIL_PATH.exists():
            previous_state = OutlookDisableState.model_validate_json(
                SMAILPRO_OUTLOOK_DISABLED_UNTIL_PATH.read_text(encoding="utf-8")
            )
            disabled_until = max(disabled_until, previous_state.disabled_until)
        atomic_write_text(
            SMAILPRO_OUTLOOK_DISABLED_UNTIL_PATH,
            OutlookDisableState(disabled_until=disabled_until).model_dump_json(),
        )
    logger.warning(
        "[SmailPro] Outlook generation disabled until %s after provider token failure.", disabled_until
    )
    return disabled_until


def is_outlook_token_refresh_failure(error: HaapiHttpError) -> bool:
    return (
        error.status_code == 400
        and "Outlook token refresh failed" in str(error)
        and "AADSTS700016" in str(error)
    )


def _session(api_key: str) -> requests.Session:
    session = requests.Session()
    session.headers["X-Api-Key"] = api_key
    return session


def has_separated_mailbox_name(email: str) -> bool:
    local_part, separator, domain = email.partition("@")
    return bool(separator and domain and re.search(r"[a-z][._-][a-z]", local_part, re.IGNORECASE))


def _list_mailbox_page(
    session: requests.Session, kind: MailboxKind, page: int
) -> tuple[list[tuple[str, int]], int]:
    response = session.get(
        f"{SMAILPRO_BASE_URL}/v1/{_MAILBOX_PATH[kind]}/list",
        params={"type": "real", "page": page, "limit": 100 if kind == "gmail" else 10},
        timeout=SMAILPRO_REQUEST_TIMEOUT_SECONDS,
    )
    body = raise_for_status_with_content(response)
    if kind == "gmail":
        gmail = GmailMailboxPage.model_validate(body)
        return [(entry.email, entry.timestamp) for entry in gmail.data], gmail.pagination.total_pages
    outlook = OutlookMailboxPage.model_validate(body)
    return (
        [(email, entry.timestamp) for entry in outlook.data for email in entry.emails],
        outlook.pagination.total_pages,
    )


def list_available_mailboxes(api_key: str, known_emails: set[str]) -> list[SmailProSettings]:
    seen = {email.casefold() for email in known_emails}
    kinds: tuple[MailboxKind, ...] = ("gmail",) if is_outlook_generation_disabled() else ("gmail", "outlook")
    available: list[SmailProSettings] = []
    received_page = False
    with _session(api_key) as session:
        for kind in kinds:
            for page in range(1, SMAILPRO_MAILBOX_PAGE_LIMIT + 1):
                try:
                    entries, total_pages = _list_mailbox_page(session, kind, page)
                except (requests.RequestException, ValidationError) as error:
                    if (
                        kind == "outlook"
                        and isinstance(error, HaapiHttpError)
                        and is_outlook_token_refresh_failure(error)
                    ):
                        disable_outlook_generation()
                    logger.warning("[SmailPro] Could not list %s mailboxes (%s)", kind, type(error).__name__)
                    break
                received_page = True
                before = len(available)
                for email, timestamp in entries:
                    key = email.casefold()
                    if key in seen or timestamp <= 0 or not has_valid_email_format(email):
                        continue
                    if has_separated_mailbox_name(email):
                        available.append(SmailProSettings(api_key, email, kind, timestamp))
                        seen.add(key)
                if len(available) > before or page >= total_pages:
                    break
    if not received_page:
        raise SmailProMailboxListError("SmailPro returned no valid mailbox list from any active provider.")
    return available


class SmailProMailProvider:
    def __init__(self, settings: SmailProSettings) -> None:
        self._settings = settings
        self._session = _session(settings.api_key)
        self._consumed_message_ids = set(settings.consumed_message_ids)

        self._existing_message_ids: frozenset[str] = frozenset()

    async def snapshot_inbox(self) -> None:
        messages = await asyncio.to_thread(self._inbox_messages)
        self._existing_message_ids = frozenset(
            mid for message in messages if isinstance(mid := message.get("mid"), str)
        )

    async def wait_for_code(self, *, since: datetime, timeout_seconds: int) -> str | None:
        existing_message_ids = self._existing_message_ids
        effective_timeout_seconds = min(timeout_seconds, SMAILPRO_CODE_TIMEOUT_SECONDS)
        deadline = time.monotonic() + effective_timeout_seconds
        await asyncio.sleep(min(SMAILPRO_INITIAL_DELAY_SECONDS, effective_timeout_seconds))
        while time.monotonic() < deadline:
            code = await asyncio.to_thread(self._find_code, existing_message_ids)
            if code is not None:
                return code
            remaining_seconds = deadline - time.monotonic()
            await asyncio.sleep(min(SMAILPRO_POLL_INTERVAL_SECONDS, remaining_seconds))
        return None

    def _find_code(self, existing_message_ids: frozenset[str]) -> str | None:
        for message in self._inbox_messages():
            mid = message.get("mid")
            if not isinstance(mid, str) or mid in existing_message_ids:
                continue
            if mid in self._consumed_message_ids:
                logger.debug("[SmailPro] Skipping consumed Ankama message mid=%s.", mid)
                continue
            if not _is_ankama_message(message):
                logger.debug("[SmailPro] Skipping non-Ankama message mid=%s.", mid)
                continue
            body = self._fetch_message_body(mid)
            if body is None:
                continue
            code = extract_confirmation_code(body)
            if code is None:
                logger.debug("[SmailPro] No confirmation code found in mid=%s body.", mid)
                continue
            self._consumed_message_ids.add(mid)
            if self._settings.mark_message_consumed is not None:
                self._settings.mark_message_consumed(mid)
            logger.info(f"[SmailPro] Confirmation code found. {code}")
            return code
        return None

    def _inbox_messages(self) -> list[dict[str, Any]]:
        response = self._session.get(
            f"{SMAILPRO_BASE_URL}/v1/{_MAILBOX_PATH[self._settings.kind]}/inbox",
            params={"email": self._settings.email, "timestamp": self._settings.timestamp},
            timeout=SMAILPRO_REQUEST_TIMEOUT_SECONDS,
        )

        try:
            body: dict[str, Any] = raise_for_status_with_content(response)
        except HaapiHttpError as error:
            if self._settings.kind == "outlook" and is_outlook_token_refresh_failure(error):
                disable_outlook_generation()
            raise
        messages: list[dict[str, Any]] = body.get("messages", [])
        logger.debug("[SmailPro] Inbox returned %d message(s) for %s.", len(messages), self._settings.email)
        return messages

    def _fetch_message_body(self, mid: str) -> str | None:
        response = self._session.get(
            f"{SMAILPRO_BASE_URL}/v1/{_MAILBOX_PATH[self._settings.kind]}/message",
            params={"email": self._settings.email, "mid": mid},
            timeout=SMAILPRO_REQUEST_TIMEOUT_SECONDS,
        )
        body: dict[str, Any] = raise_for_status_with_content(response)
        text: str | None = body.get("body") or body.get("html")
        return text


def _is_ankama_message(message: dict[str, Any]) -> bool:
    for field_name in ("textFrom", "textSubject"):
        value = message.get(field_name)
        if isinstance(value, str) and "ankama" in value.casefold():
            return True
    return False
