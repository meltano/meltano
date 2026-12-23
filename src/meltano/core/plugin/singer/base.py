from __future__ import annotations  # noqa: D100

import json
import logging
import sys
import typing as t
from textwrap import dedent

import anyio
import structlog

from meltano.core.behavior.hookable import hook
from meltano.core.constants import LOG_PARSER_SINGER_SDK
from meltano.core.plugin import BasePlugin
from meltano.core.setting_definition import SettingDefinition, json_dumps
from meltano.core.utils import (
    ESCAPED_DOT,
    has_unescaped_dot,
    nest_object,
    unescape_dots,
    uuid7,
)

if sys.version_info >= (3, 12):
    from typing import override  # noqa: ICN003
else:
    from typing_extensions import override

if t.TYPE_CHECKING:
    from sqlalchemy.orm import Session

    from meltano.core.plugin_invoker import PluginInvoker

logger = structlog.stdlib.get_logger(__name__)


def _get_sdk_logging(
    *,
    level: str,
    formatter: dict[str, t.Any],
) -> dict[str, t.Any]:
    return {
        "version": 1,
        "disable_existing_loggers": False,
        "formatters": {
            "singer_formatter": formatter,
        },
        "handlers": {
            "console": {
                "class": "logging.StreamHandler",
                "formatter": "singer_formatter",
                "stream": "ext://sys.stderr",
            },
        },
        "root": {
            "handlers": ["console"],
            "level": level,
        },
    }


class SingerPlugin(BasePlugin):
    """Base class for all Singer plugins."""

    EXTRA_SETTINGS: t.ClassVar[list[SettingDefinition]] = [
        SettingDefinition(name="_log_parser", value=LOG_PARSER_SINGER_SDK),
    ]

    def __init__(self, *args: t.Any, **kwargs: t.Any) -> None:
        """Initialize a `SingerPlugin`.

        Args:
            args: Positional arguments for the super class.
            kwargs: Keyword arguments for the super class.
        """
        super().__init__(*args, **kwargs)
        # Canonical class leads to an error if the UUID is defined here
        # directly. Also, this data attribute must be defined or we'll get
        # errors from Canonical.
        self._instance_uuid: str | None = None

    @override
    def process_config(self, config: dict) -> dict:
        non_null_config = {k: v for k, v in config.items() if v is not None}
        # Leave `\.` escapes in place for now. Once they are resolved a literal
        # dot is indistinguishable from a separator, and the pass below needs
        # that distinction to decide what is redundant.
        processed_config = nest_object(non_null_config, unescape=False)

        # Result at this point will contain duplicate entries for nested config
        # options. We need to pop those redundant entries recursively, and
        # resolve escaped dots into the literal keys the plugin expects.
        def _pop_non_leaf_keys(nested_config: dict) -> None:
            """Recursively pop redundant entries and unescape literal dots."""
            for key, val in list(nested_config.items()):
                if has_unescaped_dot(key):
                    nested_config.pop(key)
                    continue

                if ESCAPED_DOT in key:
                    nested_config[unescape_dots(key)] = nested_config.pop(key)

                if isinstance(val, dict):
                    _pop_non_leaf_keys(val)

        _pop_non_leaf_keys(processed_config)
        return processed_config

    @override
    def exec_env(self, plugin_invoker: PluginInvoker) -> dict[str, str]:
        """Get the environment variables for this tap.

        Args:
            plugin_invoker: the plugin invoker running

        Returns:
            the environment variables for this tap
        """
        return {
            "SINGER_SDK_LOG_CONFIG": str(plugin_invoker.files["singer_sdk_logging"]),
            "LOGGING_CONF_FILE": str(
                plugin_invoker.files["pipelinewise_singer_logging"],
            ),
        }

    @hook("before_configure")
    async def before_configure(
        self,
        invoker: PluginInvoker,
        session: Session,  # noqa: ARG002
    ) -> None:
        """Create configuration file."""
        config_path = invoker.files["config"]
        async with await anyio.open_file(config_path, "w") as config_file:
            config = invoker.plugin_config_processed
            await config_file.write(json_dumps(config, indent=2))

        logger.debug("Created configuration at %s", config_path)

    @hook("before_cleanup")
    async def before_cleanup(self, invoker: PluginInvoker) -> None:
        """Delete configuration file."""
        config_path = invoker.files["config"]
        config_path.unlink(missing_ok=True)
        logger.debug("Deleted configuration at %s", config_path)

    @hook("before_invoke")
    async def setup_logging_hook(
        self,
        plugin_invoker: PluginInvoker,
        exec_args: tuple[str, ...] = (),  # noqa: ARG002
    ) -> None:
        """Set up logging before invoking tap.

        Args:
            plugin_invoker: the plugin invoker running
            exec_args: the args being passed to the tap

        Returns:
            None
        """
        singer_sdk_logging = plugin_invoker.files["singer_sdk_logging"]
        pipelinewise_logging = plugin_invoker.files["pipelinewise_singer_logging"]

        logger = plugin_invoker.stderr_logger
        log_level = logging.getLevelName(logger.getEffectiveLevel())

        # Check if structured logging is enabled
        log_parser = plugin_invoker.get_log_parser()

        # https://sdk.meltano.com/en/v0.49.1/implementation/logging.html
        formatter = (
            {"()": "singer_sdk.logging.StructuredFormatter"}  # Structured logging
            if log_parser == LOG_PARSER_SINGER_SDK
            else {"format": "%(message)s"}  # Default logging configuration
        )

        async with await anyio.open_file(singer_sdk_logging, mode="w") as f:
            await f.write(
                json.dumps(
                    _get_sdk_logging(level=log_level, formatter=formatter),
                    indent=2,
                )
            )

        # https://github.com/transferwise/pipelinewise-singer-python/blob/da64a10cdbcad48ab373d4dab3d9e6dd6f58556b/singer/logger.py#L9C9-L9C26
        async with await anyio.open_file(pipelinewise_logging, mode="w") as f:
            await f.write(
                dedent(f"""\
                [loggers]
                keys=root

                [handlers]
                keys=console

                [formatters]
                keys=default

                [logger_root]
                level={log_level}
                handlers=console

                [handler_console]
                class=StreamHandler
                level={log_level}
                formatter=default
                args=(sys.stderr,)

                [formatter_default]
                format=%(message)s
                """),
            )

    @property
    def instance_uuid(self) -> str:
        """Multiple processes running at the same time have a unique value to use."""
        if not self._instance_uuid:
            self._instance_uuid = str(uuid7())
        return self._instance_uuid
