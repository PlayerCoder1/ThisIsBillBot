import asyncio
import logging
import sys
from dataclasses import replace
from pathlib import Path

sys.path.append(str(Path(__file__).parent.parent.parent))
sys.path.append(str(Path(__file__).resolve().parents[2] / "AnkamaLauncherEmulator"))

from src.controller.settings import SettingsService
from ankama_launcher_emulator.web._client.mail_providers.smailpro import (
    SmailProMailProvider,
    SmailProMailboxAttemptsExhausted,
    SmailProSettings,
    list_available_mailboxes,
)
from ankama_launcher_emulator.web.auth.identity import (
    DEFAULT_PASSWORD,
    random_identity,
)
from ankama_launcher_emulator.web.auth.models import RegistrationOptions
from ankama_launcher_emulator.web.auth.registration import (
    register_account,
)


async def _register_one() -> bool:
    api_key = SettingsService().sonji_api_key()
    if api_key is None:
        raise RuntimeError("A Sonji API key must be configured to run a registration debug attempt")

    remaining: list[SmailProSettings] = []
    used_emails: set[str] = set()

    async def create_mail_provider() -> tuple[str, SmailProMailProvider]:
        if not remaining:
            remaining.extend(await asyncio.to_thread(list_available_mailboxes, api_key, used_emails))
        if not remaining:
            raise SmailProMailboxAttemptsExhausted("SmailPro returned no new available mailbox.")
        settings = remaining.pop(0)
        used_emails.add(settings.email)
        return settings.email, SmailProMailProvider(settings)

    async def replacement_options_factory(options: RegistrationOptions) -> RegistrationOptions:
        email, mail_provider = await create_mail_provider()
        logging.info("[Register debug] Using replacement mailbox %s", email)
        return replace(
            options,
            email=email,
            mail_provider=mail_provider,
        )

    email, mail_provider = await create_mail_provider()
    logging.info("[Register debug] Using fresh mailbox %s", email)
    result = await register_account(
        RegistrationOptions(
            email=email,
            password=DEFAULT_PASSWORD,
            identity=random_identity(),
            mail_provider=mail_provider,
            persist_account=False,
        ),
        replacement_options_factory=replacement_options_factory,
    )
    logging.info(
        "[Register debug] success=%s email=%s password=%s final_url=%s error=%s antibot_marker=%s",
        result.success,
        result.email,
        result.password,
        result.final_url,
        result.error,
        result.antibot_marker,
    )
    return result.success


def main() -> None:
    logging.basicConfig(level=logging.DEBUG, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    raise SystemExit(0 if asyncio.run(_register_one()) else 1)


if __name__ == "__main__":
    main()
