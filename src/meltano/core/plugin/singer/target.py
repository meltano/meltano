"""SingerTarget and supporting classes."""

from __future__ import annotations

import copy
import functools
import json
import sys
import typing as t
from datetime import datetime, timezone
from urllib.parse import urlparse

from structlog.stdlib import get_logger

from meltano.core.behavior.hookable import hook
from meltano.core.job import Payload
from meltano.core.setting_definition import SettingDefinition, SettingKind
from meltano.core.state_service import (
    SINGER_STATE_KEY,
    StatePersistenceError,
    StateService,
)
from meltano.core.state_store.loader import (
    LOADER,
    STATE_NAMESPACE,
    STATE_STORE_OFF,
    STATE_STORE_READ_WRITE,
    STATE_STORE_WRITE_ONLY,
    LoaderStateError,
    LoaderStateStoreManager,
)
from meltano.core.utils import merge

from . import PluginType, SingerPlugin

if sys.version_info >= (3, 12):
    from typing import override  # noqa: ICN003
else:
    from typing_extensions import override

if t.TYPE_CHECKING:
    from pathlib import Path

    from sqlalchemy.orm import Session

    from meltano.core.job import Job
    from meltano.core.plugin_invoker import PluginInvoker

logger = get_logger(__name__)


class BookmarkWriter:
    """A basic bookmark writer suitable for use as an output handler.

    Has a writelines method to support ingesting and persisting state messages.
    """

    def __init__(
        self,
        job: Job | None,
        session: Session,
        payload_flag: Payload = Payload.STATE,
        state_service: StateService | None = None,
        *,
        defer: bool = False,
    ):
        """Initialize the `BookmarkWriter`.

        Args:
            job: meltano el or meltano elt job associated with this invocation and whose
                state will be updated.
            session: SQLAlchemy session/engine object to be used to update state.
            payload_flag: A payload flag.
            state_service: `StateService` to use for bookmarking state.
            defer: Whether to keep only the last state, and persist it on `close`.
        """
        self.job = job
        self.session = session
        self.state_service = state_service or StateService(session=self.session)
        self.payload_flag = payload_flag
        self.defer = defer
        self.deferred_state: dict | None = None

    def writeline(self, line: str) -> None:
        """Persist a state entry.

        Args:
            line: raw json state line to decode/store
        """
        if self.job is None:
            logger.info(
                "Running outside a Job context: "
                "incremental state could not be updated.",
            )
            return

        new_state = {}
        try:
            new_state = json.loads(line)
        except Exception:  # noqa: BLE001
            logger.warning(
                "Received state is invalid, incremental state has not been updated",
            )
            return

        # Some targets may emit an empty state before receiving any state from the
        # tap. It carries no bookmarks, and persisting it would replace the
        # previous state.
        if not new_state:
            logger.warning(
                "Received empty state, incremental state has not been updated"
            )
            return

        if self.defer:
            self.deferred_state = new_state
            return

        self.persist(self.job, new_state)

    def close(self) -> None:
        """Persist the last state that `writeline` deferred."""
        if self.job and self.deferred_state:
            self.persist(self.job, self.deferred_state)
            self.deferred_state = None

    def persist(self, job: Job, new_state: dict) -> None:
        """Persist a state to the job and to the state backend.

        Args:
            job: the job of the run
            new_state: the Singer state to persist
        """
        job.payload[SINGER_STATE_KEY] = new_state
        job.payload_flags = Payload(max(self.payload_flag, job.payload_flags))

        try:
            job.save(self.session)
        except Exception as e:  # pragma: no cover  # noqa: BLE001
            logger.warning("Failed to persist job to the system database: %s", e)

        try:
            self.state_service.add_state(
                job,
                json.dumps(job.payload),
                job.payload_flags,
            )
        except StatePersistenceError:  # pragma: no cover
            logger.exception(
                "Failed to persist incremental state to the configured backend",
            )
            raise
        else:
            logger.info(
                f"Incremental state has been updated at {datetime.now(tz=timezone.utc)}.",  # noqa: E501, G004
            )
            logger.debug(f"Incremental state: {new_state}")  # noqa: G004


def merge_state_message(line: bytes, state: dict) -> bytes:
    """Merge the value of a Singer `STATE` message onto a state.

    Args:
        line: A Singer message.
        state: The state to merge the value onto.

    Returns:
        The message, with the merged state if it is a `STATE` message.
    """
    # A record can contain the same text, so parse only these lines and check
    # the type.
    if b'"STATE"' not in line:
        return line

    message = json.loads(line)
    if message["type"] != "STATE":
        return line

    message["value"] = merge(message["value"], copy.deepcopy(state))
    return f"{json.dumps(message)}\n".encode()


class SingerTarget(SingerPlugin):
    """A plugin for singer targets."""

    __plugin_type__ = PluginType.LOADERS

    EXTRA_SETTINGS: t.ClassVar[list[SettingDefinition]] = [
        *SingerPlugin.EXTRA_SETTINGS,
        SettingDefinition(name="_dialect", value="$MELTANO_LOADER_NAMESPACE"),
        SettingDefinition(
            name="_state_store",
            kind=SettingKind.OPTIONS,
            value=STATE_STORE_OFF,
            options=[
                {"label": "Off", "value": STATE_STORE_OFF},
                {"label": "Write-only", "value": STATE_STORE_WRITE_ONLY},
                {"label": "Read-write", "value": STATE_STORE_READ_WRITE},
            ],
        ),
    ]

    @override
    def exec_args(self, plugin_invoker: PluginInvoker) -> list[str | Path]:
        """Get command-line args to pass to the plugin.

        Args:
            plugin_invoker: PluginInvoker running this target.

        Returns:
            Command-line args for target
        """
        args: list[str | Path] = ["--config", plugin_invoker.files["config"]]
        if state_id := self.stored_state_id(plugin_invoker):
            args += ["--state-id", state_id, "--state-namespace", STATE_NAMESPACE]
        return args

    def stored_state_id(self, plugin_invoker: PluginInvoker) -> str | None:
        """Get the ID of the state that the target stores itself.

        The target stores the state of its pipeline when its `state_store` extra is
        `write-only` or `read-write`, or when it is the configured state backend.

        Args:
            plugin_invoker: PluginInvoker running this target.

        Returns:
            The state ID of the pipeline, or None if the target does not store it.

        Raises:
            LoaderStateError: If the extra is set on a target that does not declare
                the `state` capability.
        """
        elt_context = plugin_invoker.context
        if not elt_context or not elt_context.job:
            return None

        if self.is_state_backend(plugin_invoker):
            return elt_context.job.job_name

        if plugin_invoker.plugin_config_extras["_state_store"] == STATE_STORE_OFF:
            return None

        if "state" not in plugin_invoker.capabilities:
            msg = f"Loader '{plugin_invoker.plugin.name}' cannot store state"
            raise LoaderStateError(
                msg,
                instruction=(
                    "Set the `state_store` extra only on a loader that declares "
                    "the `state` capability"
                ),
            )
        return elt_context.job.job_name

    def is_state_backend(self, plugin_invoker: PluginInvoker) -> bool:
        """Get whether the target is the configured state backend.

        Args:
            plugin_invoker: PluginInvoker running this target.

        Returns:
            Whether the `state_backend.uri` setting names the target.
        """
        uri = urlparse(plugin_invoker.project.settings.get("state_backend.uri"))
        return uri.scheme == LOADER and uri.netloc == plugin_invoker.plugin.name

    @property
    @override
    def config_files(self) -> dict[str, str]:
        """Config files for this target."""
        return {
            "config": f"target.{self.instance_uuid}.config.json",
            "singer_sdk_logging": "target.singer_sdk_logging.json",
            "pipelinewise_singer_logging": "target.pipelinewise_logging.conf",
        }

    @property
    @override
    def output_files(self) -> dict[str, str]:
        """Output files for this target."""
        return {"state": "new_state.json"}

    @hook("before_cleanup")
    async def close_bookmark_writer_hook(self, plugin_invoker: PluginInvoker) -> None:
        """Persist the state that a bookmark writer deferred.

        Args:
            plugin_invoker: The invocation handler of the plugin instance.
        """
        handlers = plugin_invoker.output_handlers or {}
        for handler in handlers.get(plugin_invoker.StdioSource.STDOUT, []):
            if isinstance(handler, BookmarkWriter):
                handler.close()

    @hook("before_invoke")
    async def setup_bookmark_writer_hook(
        self,
        plugin_invoker: PluginInvoker,
        exec_args: list[str] | None,
    ) -> None:
        """Before invoke hook to trigger setting up the bookmark writer for this target.

        Args:
            plugin_invoker: The invocation handler of the plugin instance.
            exec_args: List of subcommand/args that we where invoked with.
        """
        exec_args = exec_args or []

        if "--discover" in exec_args or "--help" in exec_args:
            return

        self.setup_bookmark_writer(plugin_invoker)

    @hook("before_invoke")
    async def merge_state_hook(
        self,
        plugin_invoker: PluginInvoker,
        exec_args: list[str] | None,  # noqa: ARG002
    ) -> None:
        """Merge each state onto the stored state in a run that merges state.

        The target stores the state that it reads, so a merge run must pass it the
        merged state.

        Args:
            plugin_invoker: The invocation handler of the plugin instance.
            exec_args: The args of the invocation.
        """
        elt_context = plugin_invoker.context
        if (
            not elt_context
            or not elt_context.session
            or not elt_context.should_merge_states()
            or not (state_id := self.stored_state_id(plugin_invoker))
        ):
            return

        with StateService(
            plugin_invoker.project,
            elt_context.session,
            loader=elt_context.loader,
        ) as state_service:
            state = state_service.get_state(state_id).get(SINGER_STATE_KEY, {})
        plugin_invoker.stdin_transform = functools.partial(
            merge_state_message,
            state=state,
        )

    def setup_bookmark_writer(self, plugin_invoker: PluginInvoker) -> None:
        """Configure the bookmark writer.

        If running in a pipeline context, we configure the bookmark writer as
        an additional output handler on the invoker.

        This leverages calling back to `PluginInvokers.add_output_handler` to
        attach an additional output handler (the `BookmarkWriter`) to handle
        persisting state messages.

        Args:
            plugin_invoker: The invocation handler whose `add_out_handler` method
                will be called to attach the bookmark writer as an additional
                output handler.
        """
        elt_context = plugin_invoker.context
        if not elt_context or not elt_context.job or not elt_context.session:
            return

        if self.is_state_backend(plugin_invoker):
            return

        payload_flag = (
            Payload.INCOMPLETE_STATE
            if elt_context.should_merge_states()
            else Payload.STATE
        )

        state_service = StateService(plugin_invoker.project, elt_context.session)
        # A loader backend starts a process for each write, so write once per run.
        defer = isinstance(state_service.state_store_manager, LoaderStateStoreManager)
        plugin_invoker.add_output_handler(
            plugin_invoker.StdioSource.STDOUT,
            BookmarkWriter(
                elt_context.job,
                elt_context.session,
                payload_flag,
                state_service,
                defer=defer,
            ),
        )
