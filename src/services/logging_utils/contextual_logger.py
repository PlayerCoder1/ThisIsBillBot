from abc import ABC
from dataclasses import dataclass
from functools import cached_property
from logging import LoggerAdapter
from typing import cast

from src.services.logging_utils.loggers import BotLogger


@dataclass
class ContextualLogger(ABC):
    _logger: BotLogger

    @cached_property
    def logger(self):
        return cast(
            BotLogger,
            LoggerAdapter(self._logger, {"context": self.__class__.__name__}, merge_extra=True),
        )
