"""State backend that stores state in the destination of a loader."""

from __future__ import annotations

import asyncio
import fnmatch
import json
import sys
import tempfile
import typing as t
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, suppress
from pathlib import Path
from urllib.parse import urlparse

from meltano.core.error import MeltanoError
from meltano.core.job_state import SINGER_STATE_KEY
from meltano.core.plugin import PluginType
from meltano.core.plugin_invoker import invoker_factory
from meltano.core.state_store.base import MeltanoState, StateStoreManager

if sys.version_info >= (3, 12):
    from typing import override  # noqa: ICN003
else:
    from typing_extensions import override

if t.TYPE_CHECKING:
    from collections.abc import Iterable

    from sqlalchemy.orm import Session

    from meltano.core.plugin.settings_service import PluginSettingsService
    from meltano.core.plugin_invoker import PluginInvoker
    from meltano.core.project import Project

    if sys.version_info >= (3, 13):
        from collections.abc import Generator
    else:
        from typing_extensions import Generator

LOADER = "loader"

# The values of the `state_mode` extra of a loader.
STATE_MODE_OFF = "off"
STATE_MODE_WRITE_ONLY = "write-only"
STATE_MODE_READ_WRITE = "read-write"


class LoaderStateError(MeltanoError):
    """The loader could not read or write state."""


def is_state_backend(project: Project, loader_name: str) -> bool:
    """Get whether the `state_backend.uri` setting names a loader.

    Args:
        project: The project that holds the loader.
        loader_name: The name of the loader.

    Returns:
        Whether the loader is the configured state backend.
    """
    uri = urlparse(project.settings.get("state_backend.uri"))
    return uri.scheme == LOADER and uri.netloc == loader_name


def _singer_state(state: MeltanoState) -> dict[str, t.Any]:
    merged = json.loads(state.json_merged())
    if merged and SINGER_STATE_KEY not in merged:
        msg = f"State for '{state.state_id}' has no '{SINGER_STATE_KEY}' key"
        raise LoaderStateError(
            msg,
            instruction="A loader state backend stores only Singer state",
        )
    return merged.get(SINGER_STATE_KEY, {})


def state_namespace(invoker: PluginInvoker) -> str:
    """Get where in the destination a loader stores state.

    Args:
        invoker: The prepared invoker of the loader.

    Returns:
        The value of the `state_namespace` extra.

    Raises:
        LoaderStateError: If the extra has no value.
    """
    if namespace := invoker.plugin_config_extras["_state_namespace"]:
        return namespace

    msg = f"Loader '{invoker.plugin.name}' has no state namespace"
    raise LoaderStateError(
        msg,
        instruction=(
            "Set the `state_namespace` extra of the loader, and check that each "
            "environment variable in its value is set"
        ),
    )


class LoaderStateStoreManager(StateStoreManager):
    """State backend that reads and writes state through a loader.

    The loader must declare the `state` capability. It stores the plain Singer
    state of each state ID, so this backend stores no partial state.
    """

    def __init__(
        self,
        *,
        project: Project,
        loader_name: str,
        session: Session,
        configured: StateStoreManager | None = None,
        settings_service: PluginSettingsService | None = None,
    ) -> None:
        """Initialize the manager.

        Args:
            project: The project that holds the loader.
            loader_name: The name of the loader that stores the state.
            session: The system database session, to read the loader settings.
            configured: The configured backend, which stores a copy of each state.
                A read fails for a state that only this backend has.
            settings_service: The loader settings of the pipeline, if the state is
                that of a run.

        Raises:
            LoaderStateError: If the loader does not declare the `state` capability.
        """
        self.project = project
        self.session = session
        self.configured = configured
        self.settings_service = settings_service
        # Each read starts the loader, so keep the states until the next write.
        self._states: dict[str, dict[str, t.Any]] | None = None
        self.loader = project.plugins.find_plugin(
            loader_name,
            plugin_type=PluginType.LOADERS,
        )
        if "state" not in self.loader.capabilities:
            msg = f"Loader '{loader_name}' cannot store state"
            raise LoaderStateError(
                msg,
                instruction=(
                    "Use a loader that declares the `state` capability as the "
                    "state backend"
                ),
            )

    @property
    @override
    def label(self) -> str:
        return f"loader '{self.loader.name}'"

    @override
    def set(self, state: MeltanoState) -> None:
        self._write_states({state.state_id: _singer_state(state)})

    @override
    def get(self, state_id: str) -> MeltanoState | None:
        if state := self._read_states().get(state_id):
            return MeltanoState(
                state_id=state_id,
                completed_state={SINGER_STATE_KEY: state},
                partial_state={},
            )
        if (
            self.configured
            and (configured_state := self.configured.get(state_id))
            and _singer_state(configured_state)
        ):
            msg = (
                f"Loader '{self.loader.name}' has no state for '{state_id}', but "
                f"the configured state backend ({self.configured.label}) has"
            )
            raise LoaderStateError(
                msg,
                instruction=(
                    "If the destination was dropped or replaced, run with "
                    "`--full-refresh --state-strategy overwrite` to load from the "
                    "beginning. To continue from the state in the configured "
                    "backend, run once with the `state_mode` extra of the loader "
                    f"set to `{STATE_MODE_WRITE_ONLY}`"
                ),
            )
        return None

    @override
    def delete(self, state_id: str) -> None:
        self._write_states({state_id: {}})

    @override
    def get_state_ids(self, pattern: str | None = None) -> Iterable[str]:
        return [
            s for s in self._read_states() if fnmatch.fnmatchcase(s, pattern or "*")
        ]

    @override
    def set_all(self, states: Iterable[MeltanoState]) -> int:
        to_write = {state.state_id: _singer_state(state) for state in states}
        self._write_states(to_write)
        return len(to_write)

    @override
    def clear_all(self) -> int:
        state_ids = self._read_states()
        self._write_states({state_id: {} for state_id in state_ids})
        return len(state_ids)

    @override
    def close(self) -> None:
        if self.configured:
            self.configured.close()

    @override
    @contextmanager
    def acquire_lock(self, state_id: str, *, retry_seconds: float) -> Generator[None]:
        # Meltano does not start a pipeline while another run of it is in progress,
        # and the loader cannot hold a lock across the read and the write of a merge.
        yield

    async def read_states_async(self) -> None:
        """Read the states on the running event loop, and keep them for a read."""
        self._states = self._parse_states(await self._invoke("--read-state"))

    def _read_states(self) -> dict[str, dict[str, t.Any]]:
        if self._states is None:
            self._states = self._parse_states(self._run("--read-state"))
        return self._states

    def _parse_states(self, output: str) -> dict[str, dict[str, t.Any]]:
        try:
            return json.loads(output)
        except json.JSONDecodeError as err:
            msg = f"Loader '{self.loader.name}' printed state that is not JSON: {err}"
            raise LoaderStateError(
                msg,
                instruction=(
                    "Check that the loader implements the `state` capability, "
                    "and prints nothing else on stdout"
                ),
            ) from err

    def _write_states(self, states: dict[str, dict[str, t.Any]]) -> None:
        self._states = None
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp, "state.json")
            path.write_text(json.dumps(states))
            self._run("--write-state", str(path))

    def _run(self, *args: str) -> str:
        # The callers are synchronous, and some of them run inside an event loop.
        with ThreadPoolExecutor(max_workers=1) as executor:
            return executor.submit(lambda: asyncio.run(self._invoke(*args))).result()

    async def _invoke(self, *args: str) -> str:
        # A run of the same loader keeps its config file in the plugin run
        # directory under the same name, so use a directory of its own.
        with tempfile.TemporaryDirectory() as run_dir:
            invoker = invoker_factory(
                self.project,
                self.loader,
                run_dir=Path(run_dir),
                plugin_settings_service=self.settings_service,
            )
            async with invoker.prepared(self.session):
                process = await invoker.invoke_async(
                    *args,
                    "--state-namespace",
                    state_namespace(invoker),
                    stdin=asyncio.subprocess.DEVNULL,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                )
                try:
                    stdout, stderr = await process.communicate()
                except asyncio.CancelledError:
                    with suppress(ProcessLookupError):
                        process.kill()
                    raise

        if process.returncode:
            msg = (
                f"Loader '{self.loader.name}' failed with exit code "
                f"{process.returncode}: {stderr.decode().strip()}"
            )
            raise LoaderStateError(msg, instruction="Check the loader configuration")
        return stdout.decode()
