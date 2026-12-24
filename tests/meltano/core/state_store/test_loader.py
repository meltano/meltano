from __future__ import annotations

import argparse
import asyncio
import json
import platform
import typing as t
from pathlib import Path

import pytest

from meltano.cli import cli
from meltano.core.plugin import PluginType
from meltano.core.plugin.project_plugin import ProjectPlugin
from meltano.core.state_service import StateService
from meltano.core.state_store import (
    MeltanoState,
    state_store_manager_from_project_settings,
)
from meltano.core.state_store.loader import LoaderStateError

if t.TYPE_CHECKING:
    from collections.abc import Callable

    from fixtures.cli import MeltanoCliRunner
    from meltano.core.project import Project
    from meltano.core.state_store import StateStoreManager

TAP_OUTPUT = [
    {
        "type": "SCHEMA",
        "stream": "users",
        "schema": {"properties": {"id": {"type": "integer"}}},
        "key_properties": ["id"],
    },
    {"type": "RECORD", "stream": "users", "record": {"id": 1}},
]
TAP_STATE = {"bookmarks": {"users": {"id": 1}}}
STATE_ID = "dev:tap-stub-to-target-stub"

run_and_el = pytest.mark.parametrize(
    "command",
    (
        pytest.param(["run"], id="run"),
        pytest.param(
            ["el", "--state-id", STATE_ID],
            marks=pytest.mark.skipif(
                platform.system() == "Windows",
                reason="ELT is not supported on Windows",
            ),
            id="el",
        ),
    ),
)


class StubReader(asyncio.StreamReader):
    """An output pipe that still holds the output after its process ended."""

    async def readline(self) -> bytes:
        await asyncio.sleep(0.01)
        return await super().readline()


class StubProcess:
    """A plugin process that runs in the test, with the API that Meltano uses."""

    def __init__(
        self,
        output: t.Iterable[str] = (),
        *,
        returncode: int = 0,
        error: str = "",
        on_message: Callable[[dict], None] | None = None,
    ) -> None:
        self.returncode = returncode
        self.stdout = StubReader()
        self.stderr = asyncio.StreamReader()
        self.stderr.feed_data(error.encode())
        self.stderr.feed_eof()
        for line in output:
            self.emit(line)
        # Meltano writes the Singer messages of the tap through `writeline`.
        self.stdin = self
        self.on_message = on_message
        self.done = asyncio.Event()
        if on_message is None:
            self.close()

    def emit(self, line: str) -> None:
        self.stdout.feed_data(f"{line}\n".encode())

    def writeline(self, line: str) -> None:
        assert self.on_message
        self.on_message(json.loads(line))

    def close(self) -> None:
        self.stdout.feed_eof()
        self.done.set()

    kill = terminate = close

    async def wait_closed(self) -> None:
        pass

    async def wait(self) -> int:
        await self.done.wait()
        return self.returncode

    async def communicate(self) -> tuple[bytes, bytes]:
        return await self.stdout.read(), await self.stderr.read()


class StubPlugins:
    """`tap-stub` and a `target-stub` loader that stores its state in `store`.

    The loader follows the contract of the `state` capability. It stores the state
    of each namespace in `namespaces`, where `store` is the `meltano` namespace.
    With `tap_state`, the extractor emits that state in place of the state it gets.
    With `hang`, its `--read-state` process, in `hung`, runs until Meltano stops it.
    With `write_error`, its `--write-state` process fails with that error.
    """

    def __init__(self) -> None:
        self.store: dict[str, dict] = {}
        self.namespaces: dict[str, dict[str, dict]] = {"meltano": self.store}
        self.log: list[str] = []
        self.reads = 0
        self.tap_state: dict | None = None
        self.hang = False
        self.hung: StubProcess | None = None
        self.write_error: str | None = None

    async def create_subprocess_exec(
        self,
        executable: str,
        *args: str | Path,
        **kwargs: t.Any,
    ) -> StubProcess:
        parser = argparse.ArgumentParser()
        parser.add_argument("--state", type=Path)
        parser.add_argument("--state-id")
        parser.add_argument("--read-state", action="store_true")
        parser.add_argument("--write-state", type=Path)
        parser.add_argument("--state-namespace", default="meltano")
        options, _ = parser.parse_known_args([str(arg) for arg in args])

        if executable == "tap-stub":
            state = self.tap_state or (
                json.loads(options.state.read_text()) if options.state else TAP_STATE
            )
            messages = [*TAP_OUTPUT, {"type": "STATE", "value": state}]
            return StubProcess(json.dumps(message) for message in messages)

        store = self.namespaces.setdefault(options.state_namespace, {})

        if options.read_state or options.write_state:
            # A loader that reads stdin would take the input of Meltano.
            assert kwargs["stdin"] is asyncio.subprocess.DEVNULL

        if options.read_state:
            self.reads += 1
            if self.hang:
                # A process that takes input stays open until it is closed.
                self.hung = StubProcess(on_message=lambda _: None)
                return self.hung
            return StubProcess([*self.log, json.dumps(store)])

        if options.write_state:
            if self.write_error:
                return StubProcess(returncode=1, error=self.write_error)
            for state_id, state in json.loads(options.write_state.read_text()).items():
                if state:
                    store[state_id] = state
                else:
                    store.pop(state_id, None)
            return StubProcess()

        def on_message(message: dict) -> None:
            if message["type"] == "STATE":
                if options.state_id and message["value"]:
                    store[options.state_id] = message["value"]
                process.emit(json.dumps(message["value"]))

        process = StubProcess(on_message=on_message)
        return process


def _add_plugin(
    project: Project,
    plugin_type: PluginType,
    name: str,
    capabilities: list[str],
) -> ProjectPlugin:
    return project.plugins.add_to_file(
        ProjectPlugin(
            plugin_type,
            name,
            namespace=name.replace("-", "_"),
            executable=name,
            capabilities=capabilities,
        ),
    )


@pytest.fixture(autouse=True)
def stubs(monkeypatch: pytest.MonkeyPatch) -> StubPlugins:
    stubs = StubPlugins()
    monkeypatch.setattr(asyncio, "create_subprocess_exec", stubs.create_subprocess_exec)
    return stubs


@pytest.fixture
def target_stub(project_function: Project) -> ProjectPlugin:
    return _add_plugin(project_function, PluginType.LOADERS, "target-stub", ["state"])


@pytest.fixture
def tap_stub(project_function: Project) -> ProjectPlugin:
    return _add_plugin(project_function, PluginType.EXTRACTORS, "tap-stub", ["state"])


@pytest.fixture
def manager(
    project_function: Project,
    target_stub: ProjectPlugin,  # noqa: ARG001
) -> t.Iterator[StateStoreManager]:
    project_function.settings.set(["state_backend", "uri"], "loader://target-stub")
    with state_store_manager_from_project_settings(project_function.settings) as m:
        yield m


def _state(state_id: str, bookmarks: dict[str, t.Any]) -> MeltanoState:
    return MeltanoState(
        state_id=state_id,
        completed_state={"singer_state": {"bookmarks": bookmarks}},
        partial_state={},
    )


class TestLoaderStateStoreManager:
    def test_set_and_get(
        self,
        manager: StateStoreManager,
        stubs: StubPlugins,
    ) -> None:
        assert manager.get("dev:tap-to-target") is None

        manager.set(_state("dev:tap-to-target", {"users": {"id": 1}}))

        assert stubs.store == {
            "dev:tap-to-target": {"bookmarks": {"users": {"id": 1}}},
        }
        state = manager.get("dev:tap-to-target")
        assert state is not None
        assert state.completed_state == {
            "singer_state": {"bookmarks": {"users": {"id": 1}}},
        }

    def test_get_state_ids(
        self,
        manager: StateStoreManager,
        stubs: StubPlugins,
    ) -> None:
        manager.set_all(
            [
                _state("dev:tap-a-to-target", {"a": {}}),
                _state("dev:tap-b-to-target", {"b": {}}),
                _state("prod:tap-a-to-target", {"a": {}}),
                MeltanoState("empty", partial_state={}, completed_state={}),
            ],
        )

        assert sorted(manager.get_state_ids()) == [
            "dev:tap-a-to-target",
            "dev:tap-b-to-target",
            "prod:tap-a-to-target",
        ]
        assert sorted(manager.get_state_ids("dev:*")) == [
            "dev:tap-a-to-target",
            "dev:tap-b-to-target",
        ]
        assert stubs.reads == 1

    def test_clear(self, manager: StateStoreManager) -> None:
        manager.set_all(
            [
                _state("dev:tap-a-to-target", {"a": {}}),
                _state("dev:tap-b-to-target", {"b": {}}),
            ],
        )

        manager.clear("dev:tap-a-to-target")
        assert list(manager.get_state_ids()) == ["dev:tap-b-to-target"]

        assert manager.clear_all() == 1
        assert list(manager.get_state_ids()) == []

    def test_set_without_singer_state(self, manager: StateStoreManager) -> None:
        with pytest.raises(LoaderStateError, match="has no 'singer_state' key"):
            manager.set(
                MeltanoState(
                    state_id="dev:tap-to-target",
                    completed_state={"a": 1},
                    partial_state={},
                ),
            )

    def test_invalid_loader_config(
        self,
        manager: StateStoreManager,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setenv("TARGET_STUB__STATE_MODE", "read_write")

        with pytest.raises(ValueError, match="'read_write' is not a valid choice"):
            manager.get("dev:tap-to-target")

    def test_loader_output_not_json(
        self,
        manager: StateStoreManager,
        stubs: StubPlugins,
    ) -> None:
        stubs.log = ["Loading data"]

        with pytest.raises(LoaderStateError, match="printed state that is not JSON"):
            manager.get("dev:tap-to-target")


@pytest.mark.usefixtures("tap_stub")
class TestLoaderStateInRun:
    def test_run_stores_state(
        self,
        cli_runner: MeltanoCliRunner,
        manager: StateStoreManager,
    ) -> None:
        result = cli_runner.invoke(cli, ["run", "tap-stub", "target-stub"])
        assert result.exit_code == 0, result.output
        assert "Incremental state has been updated" not in result.stderr

        state = manager.get(STATE_ID)
        assert state is not None
        assert state.completed_state == {
            "singer_state": {"bookmarks": {"users": {"id": 1}}},
        }

    @run_and_el
    @pytest.mark.usefixtures("manager")
    def test_run_fails_on_state_write_error(
        self,
        cli_runner: MeltanoCliRunner,
        project_function: Project,
        stubs: StubPlugins,
        command: list[str],
    ) -> None:
        _add_plugin(project_function, PluginType.LOADERS, "target-other", [])
        stubs.write_error = "read-only"

        result = cli_runner.invoke(cli, [*command, "tap-stub", "target-other"])
        assert result.exit_code == 1
        assert "read-only" in result.output


def _configured_state(project: Project) -> dict:
    with StateService(project) as state_service:
        return state_service.get_state(STATE_ID).get("singer_state", {})


def _set_configured_state(cli_runner: MeltanoCliRunner, state: dict) -> None:
    result = cli_runner.invoke(
        cli,
        ["state", "set", "--force", STATE_ID, json.dumps({"singer_state": state})],
    )
    assert result.exit_code == 0, result.output


@pytest.mark.usefixtures("tap_stub", "target_stub")
class TestLoaderStateWithConfiguredBackend:
    @pytest.fixture(autouse=True)
    def clear_configured_state(self, project_function: Project) -> None:
        # The system database outlives the test, so start without its states.
        with StateService(project_function) as state_service:
            state_service.clear_state(STATE_ID)

    def test_run_with_state_mode_off(
        self,
        cli_runner: MeltanoCliRunner,
        project_function: Project,
        stubs: StubPlugins,
    ) -> None:
        result = cli_runner.invoke(cli, ["run", "tap-stub", "target-stub"])
        assert result.exit_code == 0, result.output

        assert stubs.store == {}
        assert _configured_state(project_function) == TAP_STATE

    @pytest.mark.parametrize(
        ("state_mode", "state"),
        (
            pytest.param(
                "write-only", {"bookmarks": {"orders": {"id": 3}}}, id="write-only"
            ),
            pytest.param(
                "read-write", {"bookmarks": {"orders": {"id": 7}}}, id="read-write"
            ),
        ),
    )
    def test_run_reads_state(
        self,
        cli_runner: MeltanoCliRunner,
        monkeypatch: pytest.MonkeyPatch,
        project_function: Project,
        stubs: StubPlugins,
        state_mode: str,
        state: dict,
    ) -> None:
        monkeypatch.setenv("TARGET_STUB__STATE_MODE", state_mode)
        stubs.store[STATE_ID] = {"bookmarks": {"orders": {"id": 7}}}
        _set_configured_state(cli_runner, {"bookmarks": {"orders": {"id": 3}}})

        result = cli_runner.invoke(cli, ["run", "tap-stub", "target-stub"])
        assert result.exit_code == 0, result.output

        assert stubs.store == {STATE_ID: state}
        assert _configured_state(project_function) == state

    @run_and_el
    @pytest.mark.parametrize(
        ("states", "state"),
        (
            pytest.param({}, TAP_STATE, id="first-run"),
            pytest.param(
                {STATE_ID: {"bookmarks": {"orders": {"id": 7}}}},
                {"bookmarks": {"users": {"id": 1}, "orders": {"id": 7}}},
                id="later-run",
            ),
        ),
    )
    def test_merge_run_reads_loader_state_once(
        self,
        cli_runner: MeltanoCliRunner,
        monkeypatch: pytest.MonkeyPatch,
        stubs: StubPlugins,
        command: list[str],
        states: dict[str, dict],
        state: dict,
    ) -> None:
        monkeypatch.setenv("TARGET_STUB__STATE_MODE", "read-write")
        stubs.store.update(states)
        stubs.tap_state = TAP_STATE

        result = cli_runner.invoke(
            cli, [*command, "--state-strategy", "merge", "tap-stub", "target-stub"]
        )
        assert result.exit_code == 0, result.output

        assert stubs.store == {STATE_ID: state}
        assert stubs.reads == 1

    @pytest.mark.parametrize("args", ([], ["--full-refresh"]))
    def test_read_fails_without_loader_state(
        self,
        cli_runner: MeltanoCliRunner,
        monkeypatch: pytest.MonkeyPatch,
        stubs: StubPlugins,
        args: list[str],
    ) -> None:
        monkeypatch.setenv("TARGET_STUB__STATE_MODE", "read-write")
        _set_configured_state(cli_runner, {"bookmarks": {"orders": {"id": 7}}})

        result = cli_runner.invoke(cli, ["run", *args, "tap-stub", "target-stub"])
        assert result.exit_code == 1

        assert f"Loader 'target-stub' has no state for '{STATE_ID}'" in result.output
        assert "--full-refresh --state-strategy overwrite" in result.output
        assert stubs.store == {}

    def test_run_fails_without_state_namespace(
        self,
        cli_runner: MeltanoCliRunner,
        monkeypatch: pytest.MonkeyPatch,
        project_function: Project,
        target_stub: ProjectPlugin,
        stubs: StubPlugins,
    ) -> None:
        monkeypatch.setenv("TARGET_STUB__STATE_MODE", "write-only")
        target_stub.extras["state_namespace"] = "$NOT_SET"
        project_function.plugins.update_plugin(target_stub)

        result = cli_runner.invoke(cli, ["run", "tap-stub", "target-stub"])
        assert result.exit_code == 1

        assert "Loader 'target-stub' has no state namespace" in result.output
        assert stubs.namespaces == {"meltano": {}}

    @pytest.mark.parametrize("args", ([], ["--full-refresh"]))
    def test_timeout_stops_loader_read(
        self,
        cli_runner: MeltanoCliRunner,
        monkeypatch: pytest.MonkeyPatch,
        stubs: StubPlugins,
        args: list[str],
    ) -> None:
        monkeypatch.setenv("TARGET_STUB__STATE_MODE", "read-write")
        stubs.hang = True

        result = cli_runner.invoke(
            cli, ["run", "--timeout", "5", *args, "tap-stub", "target-stub"]
        )
        assert result.exit_code == 1, result.output

        assert "Run timed out" in result.output
        assert stubs.hung
        assert stubs.hung.done.is_set()

    @pytest.mark.parametrize(
        ("configured_state", "args"),
        (
            pytest.param({}, [], id="empty-configured-state"),
            pytest.param(
                {"bookmarks": {"orders": {"id": 7}}},
                ["--full-refresh", "--state-strategy", "overwrite"],
                id="overwrite",
            ),
        ),
    )
    def test_run_without_loader_state(
        self,
        cli_runner: MeltanoCliRunner,
        monkeypatch: pytest.MonkeyPatch,
        stubs: StubPlugins,
        configured_state: dict,
        args: list[str],
    ) -> None:
        monkeypatch.setenv("TARGET_STUB__STATE_MODE", "read-write")
        _set_configured_state(cli_runner, configured_state)

        result = cli_runner.invoke(cli, ["run", *args, "tap-stub", "target-stub"])
        assert result.exit_code == 0, result.output

        assert stubs.store == {STATE_ID: TAP_STATE}

    @pytest.mark.parametrize(
        ("backend", "state_mode", "args", "bookmarks"),
        (
            pytest.param(
                "systemdb",
                "read-write",
                ["--full-refresh"],
                {"users": {"id": 1}, "orders": {"id": 7}},
                id="merge-run",
            ),
            pytest.param(
                "loader://target-stub",
                "off",
                [],
                {"orders": {"id": 7}},
                id="backend-loader",
            ),
        ),
    )
    def test_run_uses_state_namespace_with_extractor_setting(
        self,
        cli_runner: MeltanoCliRunner,
        monkeypatch: pytest.MonkeyPatch,
        project_function: Project,
        target_stub: ProjectPlugin,
        stubs: StubPlugins,
        backend: str,
        state_mode: str,
        args: list[str],
        bookmarks: dict[str, t.Any],
    ) -> None:
        project_function.settings.set(["state_backend", "uri"], backend)
        monkeypatch.setenv("TARGET_STUB__STATE_MODE", state_mode)
        target_stub.extras["state_namespace"] = "$MELTANO_EXTRACTOR_NAMESPACE"
        project_function.plugins.update_plugin(target_stub)
        stubs.namespaces["tap_stub"] = {
            STATE_ID: {"bookmarks": {"orders": {"id": 7}}},
        }

        result = cli_runner.invoke(cli, ["run", *args, "tap-stub", "target-stub"])
        assert result.exit_code == 0, result.output

        assert stubs.namespaces == {
            "meltano": {},
            "tap_stub": {STATE_ID: {"bookmarks": bookmarks}},
        }

    @run_and_el
    def test_merge_run_fails_on_state_that_does_not_merge(
        self,
        cli_runner: MeltanoCliRunner,
        monkeypatch: pytest.MonkeyPatch,
        project_function: Project,
        stubs: StubPlugins,
        command: list[str],
    ) -> None:
        monkeypatch.setenv("TARGET_STUB__STATE_MODE", "write-only")
        _set_configured_state(cli_runner, {"bookmarks": {"users": "2024-01-01"}})

        result = cli_runner.invoke(
            cli, [*command, "--full-refresh", "tap-stub", "target-stub"]
        )
        assert result.exit_code == 1

        assert stubs.store == {}
        assert _configured_state(project_function) == {
            "bookmarks": {"users": "2024-01-01"},
        }

    def test_merge_run_keeps_bookmarks_of_configured_backend(
        self,
        cli_runner: MeltanoCliRunner,
        monkeypatch: pytest.MonkeyPatch,
        stubs: StubPlugins,
    ) -> None:
        monkeypatch.setenv("TARGET_STUB__STATE_MODE", "write-only")
        _set_configured_state(cli_runner, {"bookmarks": {"orders": {"id": 7}}})

        result = cli_runner.invoke(
            cli,
            ["run", "--full-refresh", "tap-stub", "target-stub"],
        )
        assert result.exit_code == 0, result.output

        assert stubs.store == {
            STATE_ID: {"bookmarks": {"users": {"id": 1}, "orders": {"id": 7}}},
        }

    @pytest.mark.parametrize(
        ("backend", "state_mode", "warns"),
        (
            pytest.param("systemdb", "read-write", True, id="read-write"),
            pytest.param("systemdb", "write-only", False, id="write-only"),
            pytest.param(
                "loader://target-stub", "read-write", False, id="backend-loader"
            ),
        ),
    )
    def test_state_command_warns_about_read_loader(
        self,
        cli_runner: MeltanoCliRunner,
        project_function: Project,
        backend: str,
        state_mode: str,
        warns: bool,  # noqa: FBT001
    ) -> None:
        project_function.settings.set(["state_backend", "uri"], backend)
        with project_function.meltano_update() as meltano_yml:
            env = next(e for e in meltano_yml.environments if e.name == "dev")
            env.env["TARGET_STUB__STATE_MODE"] = state_mode

        result = cli_runner.invoke(cli, ["state", "get", STATE_ID])
        assert result.exit_code == 0, result.output
        assert ("Loader 'target-stub' reads the state" in result.stderr) is warns


@pytest.mark.usefixtures("tap_stub")
@pytest.mark.parametrize(
    "backend",
    (
        pytest.param("systemdb", id="systemdb"),
        pytest.param("loader://target-stub", id="backend-loader"),
    ),
)
def test_run_without_state_capability(
    cli_runner: MeltanoCliRunner,
    monkeypatch: pytest.MonkeyPatch,
    project_function: Project,
    backend: str,
) -> None:
    _add_plugin(project_function, PluginType.LOADERS, "target-stub", [])
    project_function.settings.set(["state_backend", "uri"], backend)
    monkeypatch.setenv("TARGET_STUB__STATE_MODE", "write-only")

    # This run reads no state, so only the write can find the problem.
    result = cli_runner.invoke(
        cli,
        [
            "run",
            "--full-refresh",
            "--state-strategy",
            "overwrite",
            "tap-stub",
            "target-stub",
        ],
    )
    assert result.exit_code == 1
    assert "Loader 'target-stub' cannot store state" in result.output


def test_loader_without_state_capability(project_function: Project) -> None:
    _add_plugin(project_function, PluginType.LOADERS, "target-stub", [])
    project_function.settings.set(["state_backend", "uri"], "loader://target-stub")

    with pytest.raises(LoaderStateError, match="cannot store state"):
        state_store_manager_from_project_settings(project_function.settings)
