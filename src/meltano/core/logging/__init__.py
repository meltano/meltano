"""Logging and log related utilities."""

from __future__ import annotations

from meltano.core.utils.subprocess_io import capture_subprocess_output

from .formatters import (
    console_log_formatter,
    json_formatter,
    key_value_formatter,
    plain_formatter,
)
from .job_logging_service import (
    JobLoggingService,
    MissingJobLogException,
    SizeThresholdJobLogException,
)
from .output_logger import OutputLogger
from .utils import (
    DEFAULT_LEVEL,
    LEVELS,
    LogFormat,
    capture_warnings,
    setup_logging,
)

__all__ = [
    "DEFAULT_LEVEL",
    "LEVELS",
    "JobLoggingService",
    "LogFormat",
    "MissingJobLogException",
    "OutputLogger",
    "SizeThresholdJobLogException",
    "capture_subprocess_output",
    "capture_warnings",
    "console_log_formatter",
    "json_formatter",
    "key_value_formatter",
    "plain_formatter",
    "setup_logging",
]
