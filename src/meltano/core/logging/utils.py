"""Various utilities for configuring logging in a meltano project."""

from __future__ import annotations

import asyncio
import enum
import logging
import os
import sys
import typing as t
import warnings
from logging import config as logging_config
from pathlib import Path

import structlog
import yaml

from meltano.core.logging.formatters import (
    console_log_formatter,
    get_default_foreign_pre_chain,
    json_formatter,
    key_value_formatter,
    plain_formatter,
)
from meltano.core.utils import get_boolean_env_var, get_no_color_flag

if sys.version_info >= (3, 11):
    from enum import StrEnum
else:
    from backports.strenum import StrEnum

if sys.version_info >= (3, 12):
    from typing import override  # noqa: ICN003
else:
    from typing_extensions import override

logger = structlog.getLogger(__name__)


if t.TYPE_CHECKING:
    from meltano.core.project import Project


class SafeStreamHandler(logging.StreamHandler):
    """A StreamHandler that gracefully handles non-encodable characters.

    On Windows, the default console encoding (e.g. cp1252) may not support
    all Unicode characters, causing UnicodeEncodeError when logging plugin
    output containing non-ASCII text. This handler falls back to
    'backslashreplace' error handling — unencodable characters are escaped
    rather than raising an error and dropping the log entry.

    This handler is not used by default. See the Meltano logging guide for
    instructions on opting in via a custom ``logging.yaml`` config.
    """

    @override
    def emit(self, record: logging.LogRecord) -> None:
        """Emit a record, falling back to backslashreplace on encode errors."""
        stream = self.stream
        try:
            msg = self.format(record)
            stream.write(msg + self.terminator)
            self.flush()
        except UnicodeEncodeError:
            # Re-encode the message with backslashreplace to avoid data loss
            # while still producing readable output.
            try:
                encoding = getattr(stream, "encoding", "utf-8") or "utf-8"
                stream.write(
                    self.format(record)
                    .encode(encoding, errors="backslashreplace")
                    .decode(encoding, errors="replace")
                    + self.terminator
                )
                self.flush()
            except Exception:  # noqa: BLE001
                self.handleError(record)
        except RecursionError:  # pragma: no cover
            raise
        except Exception:  # noqa: BLE001  # pragma: no cover
            self.handleError(record)


LEVELS: dict[str, int] = {
    "debug": logging.DEBUG,
    "info": logging.INFO,
    "warning": logging.WARNING,
    "error": logging.ERROR,
    "critical": logging.CRITICAL,
    "disabled": logging.CRITICAL + 1,
}
DEFAULT_LEVEL = "info"
FORMAT = (
    "[%(asctime)s] [%(process)d|%(threadName)10s|%(name)s] [%(levelname)s] %(message)s"
)
_FRAMES_DEBUG = 100
_FRAMES_DEFAULT = 2


class LogFormat(StrEnum):
    """Log format options."""

    colored = enum.auto()
    uncolored = enum.auto()
    json = enum.auto()
    key_value = enum.auto()
    plain = enum.auto()


def parse_log_level(log_level: str) -> int:
    """Parse a level descriptor into an logging level.

    Args:
        log_level: level descriptor.

    Returns:
        int: actual logging level.
    """
    return LEVELS.get(log_level, LEVELS[DEFAULT_LEVEL])


def read_config(config_file: Path | None = None) -> dict | None:
    """Read a logging config yaml from disk.

    Args:
        config_file: path to the config file to read.

    Returns:
        dict: parsed yaml config
    """
    if config_file and os.path.exists(config_file):  # noqa: PTH110
        with config_file.open() as cf:
            return yaml.safe_load(cf.read())
    else:
        return None


def default_config(
    log_level: str,
    *,
    log_format: LogFormat | None = None,
) -> dict:
    """Generate a default logging config.

    Args:
        log_level: set log levels to provided level.
        log_format: set log format to provided format.

    Returns:
         A logging config suitable for use with `logging.config.dictConfig`.
    """
    # Convert log level to numeric value for disabled level
    numeric_level = parse_log_level(log_level.lower())
    log_level = log_level.upper()
    log_format = log_format or LogFormat.colored
    max_frames = _FRAMES_DEBUG if log_level == "DEBUG" else _FRAMES_DEFAULT
    formatter_config: dict[str, t.Any]

    match log_format:
        case LogFormat.colored:
            # Pre-build now so terminal detection runs before any stream capture
            # (e.g. Click's CliRunner replaces sys.stdout with StringIO on entry,
            # causing structlog's get_default_column_styles to see a non-tty and
            # return plain styles even when colors=True).
            colored_formatter = console_log_formatter(
                colors=(
                    (sys.stderr.isatty() or get_boolean_env_var("FORCE_COLOR"))
                    and not get_no_color_flag()
                ),
                max_frames=max_frames,
            )
            formatter_config = {"()": lambda: colored_formatter}
        case LogFormat.uncolored:
            formatter_config = {
                "()": console_log_formatter,
                "colors": False,
                "max_frames": max_frames,
            }
        case LogFormat.json:
            formatter_config = {"()": json_formatter}
        case LogFormat.key_value:
            formatter_config = {
                "()": key_value_formatter,
                "key_order": ["timestamp", "level", "event", "logger"],
            }
        case LogFormat.plain:
            formatter_config = {"()": plain_formatter}
        case _:  # pragma: no cover
            t.assert_never(log_format)

    return {
        "version": 1,
        "disable_existing_loggers": False,
        "formatters": {
            log_format: formatter_config,
        },
        "handlers": {
            "console": {
                "class": "logging.StreamHandler",
                "level": numeric_level if log_level == "DISABLED" else log_level,
                "formatter": log_format,
                "stream": "ext://sys.stderr",
            },
        },
        "loggers": {
            "": {
                "handlers": ["console"],
                "level": numeric_level if log_level == "DISABLED" else log_level,
                "propagate": True,
            },
            "snowplow_tracker.emitters": {
                "level": logging.ERROR,
            },
            "urllib3": {
                "level": logging.ERROR,
            },
            "asyncio": {
                "level": logging.INFO,
            },
            "alembic": {
                "level": logging.WARNING,
            },
            # Azure HTTP logs at info level are too noisy; see
            # https://github.com/meltano/meltano/issues/7723
            "azure.core.pipeline.policies.http_logging_policy": {
                "level": logging.WARNING,
            },
            "smart_open": {
                "level": logging.WARNING,
            },
        },
    }


def setup_logging(
    project: Project | None = None,
    log_level: str | None = DEFAULT_LEVEL,
    log_config: os.PathLike[str] | str | None = None,
    log_format: LogFormat | None = None,
) -> None:
    """Configure logging for a meltano project.

    Args:
        project: the meltano project
        log_level: set log levels to provided level.
        log_config: a logging config suitable for use with `logging.config.dictConfig`.
        log_format: set log format to provided format.
    """
    logging.basicConfig(force=True)
    log_level = log_level or DEFAULT_LEVEL
    log_format = log_format or LogFormat.colored

    if project:
        log_config = log_config or project.settings.get("cli.log_config")
        log_level = str(project.settings.get("cli.log_level"))
        log_format = LogFormat(project.settings.get("cli.log_format"))

    log_level = log_level.upper()

    config = None
    which_config: str | None = None
    if log_config:
        log_path = Path(log_config)
        config = read_config(log_path)
        suffix = log_path.suffix.lower()

        if config is None and suffix in {".yaml", ".yml"}:
            fallback = log_path.with_suffix(".yml" if suffix == ".yaml" else ".yaml")
            config = read_config(fallback)
            if config:
                which_config = (
                    f"Using logging configuration from {fallback} "
                    f"(fallback from {log_path})"
                )
        else:
            which_config = f"Using logging configuration from {log_path}"

    config = config or default_config(log_level, log_format=log_format)
    logging_config.dictConfig(config)
    structlog.configure(
        processors=[
            structlog.contextvars.merge_contextvars,
            structlog.stdlib.PositionalArgumentsFormatter(),
            *get_default_foreign_pre_chain(),
            structlog.processors.StackInfoRenderer(),
            structlog.stdlib.ProcessorFormatter.wrap_for_formatter,
        ],
        logger_factory=structlog.stdlib.LoggerFactory(),
        wrapper_class=structlog.stdlib.BoundLogger,
        cache_logger_on_first_use=True,
    )

    if which_config:
        logger.info(which_config)


def _showwarning(
    message: Warning | str,
    category: type[Warning],
    filename: str,
    lineno: int,
    file: t.TextIO | None = None,
    line: str | None = None,
) -> None:
    """Log a Python warning as a structured `warning` event.

    Args:
        message: The warning message.
        category: The warning category.
        filename: The file that triggered the warning.
        lineno: The line number that triggered the warning.
        file: An explicit stream to write the warning to, if any.
        line: The source line that triggered the warning, if known.
    """
    if file is not None:
        file.write(warnings.formatwarning(message, category, filename, lineno, line))
        return

    structlog.getLogger("py.warnings").warning(
        str(message),
        category=category.__name__,
        filename=filename,
        lineno=lineno,
    )


def capture_warnings() -> None:
    """Route Python warnings to structlog instead of the stdlib text format."""
    warnings.showwarning = _showwarning  # ty: ignore[invalid-assignment]


def change_console_log_level(log_level: int = logging.DEBUG) -> None:
    """Change the log level for the root logger, but only on the 'console' handler.

    Most useful when you want change the log level on the fly for console
    output, but want to respect other aspects of any potential logging config
    sourced configs (logging.yaml/logging.yml). Note that if a logging config
    without a 'console' handler is used, this will not override the log level.

    Args:
        log_level: set log levels to provided level.
    """
    root_logger = logging.getLogger()  # noqa: TID251
    root_logger.setLevel(log_level)
    for handler in root_logger.handlers:
        if handler.name == "console":
            handler.setLevel(log_level)


class SubprocessOutputWriter(t.Protocol):
    """A basic interface suitable for use with `capture_subprocess_output`."""

    def writeline(self, line: str) -> None:
        """Write the provided line to an output.

        Args:
            line: String to write
        """


class TransformedStreamWriter(t.NamedTuple):
    """A stream writer that transforms each line before it writes it."""

    wrapped: asyncio.StreamWriter
    transform: t.Callable[[bytes], bytes]


async def _write_line_writer(
    writer: SubprocessOutputWriter | asyncio.StreamWriter | TransformedStreamWriter,
    line: bytes,
) -> bool:
    if isinstance(writer, TransformedStreamWriter):
        line = writer.transform(line)
        writer = writer.wrapped

    # StreamWriters like a subprocess's stdin need special consideration
    if isinstance(writer, asyncio.StreamWriter):
        try:
            writer.write(line)
            await writer.drain()
        except (BrokenPipeError, ConnectionResetError):
            await writer.wait_closed()
            return False
    else:
        writer.writeline(line.decode(errors="replace"))

    return True


async def capture_subprocess_output(
    reader: asyncio.StreamReader | None,
    *line_writers: SubprocessOutputWriter,
) -> None:
    """Capture in real time the output stream of a subprocess that is run async.

    The stream has been set to asyncio.subprocess.PIPE and is provided using
    reader to this function.

    As new lines are captured for reader, they are written to output_stream.
    This async function should be run with await asyncio.wait() while waiting
    for the subprocess to end.

    Args:
        reader: `asyncio.StreamReader` object that is the output stream of the
            subprocess.
        line_writers: A `StreamWriter`, or object has a compatible writelines method.
    """
    while reader and not reader.at_eof():
        line = await reader.readline()
        if not line:
            continue

        for writer in line_writers:
            if not await _write_line_writer(writer, line):
                # If the destination stream is closed, we can stop capturing output.
                return
