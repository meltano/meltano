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
        on_close: Callable[[], None] | None = None,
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
        self.on_close = on_close
        self.done = asyncio.Event()
        if on_message is None:
            self.close()

    def emit(self, line: str) -> None:
        self.stdout.feed_data(f"{line}\n".encode())

    def writeline(self, line: str) -> None:
        assert self.on_message
        self.on_message(json.loads(line))

    def close(self) -> None:
        if self.on_close:
            self.on_close()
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
    """`tap-stub` and a `target-stub` loader that keeps its states in `store`.

    The loader follows the contract of the `state` capability. It fails when it
    gets the input of Meltano in a state mode, as a loader that reads stdin would.
    It keeps the states of each namespace in `namespaces`, where `store` is the
    `meltano` namespace. With a `database` setting, it keeps the states of that
    database in `databases`. With `hang`, its `--read-state` process, in `hung`,
    runs until Meltano stops it. With `write_error`, its `--write-state` process
    fails with that error.
    """

    def __init__(self) -> None:
        self.store: dict[str, dict] = {}
        self.namespaces: dict[str, dict[str, dict]] = {"meltano": self.store}
        self.databases: dict[str, dict[str, dict]] = {}
        self.error: str | None = None
        self.log: str | None = None
        self.reads = 0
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
        parser.add_argument("--config", type=Path)
        parser.add_argument("--state", type=Path)
        parser.add_argument("--state-id")
        parser.add_argument("--read-state", action="store_true")
        parser.add_argument("--write-state", type=Path)
        parser.add_argument("--state-namespace")
        options, _ = parser.parse_known_args([str(arg) for arg in args])

        if executable == "tap-stub":
            state = (
                json.loads(options.state.read_text()) if options.state else TAP_STATE
            )
            messages = [*TAP_OUTPUT, {"type": "STATE", "value": state}]
            return StubProcess(json.dumps(message) for message in messages)

        store = self.store
        if options.state_namespace:
            store = self.namespaces.setdefault(options.state_namespace, {})
        config = json.loads(options.config.read_text()) if options.config else {}
        if "database" in config:
            store = self.databases.setdefault(config["database"], {})

        state_mode = options.read_state or options.write_state
        if self.error or (
            state_mode and kwargs.get("stdin") is not asyncio.subprocess.DEVNULL
        ):
            return StubProcess(returncode=1, error=self.error or "Read stdin")

        if options.read_state:
            self.reads += 1
            if self.hang:
                # A process that takes input stays open until it is closed.
                self.hung = StubProcess(on_message=lambda _: None)
                return self.hung
            return StubProcess([*([self.log] if self.log else []), json.dumps(store)])

        if options.write_state:
            if self.write_error:
                return StubProcess(returncode=1, error=self.write_error)
            for state_id, state in json.loads(options.write_state.read_text()).items():
                if state:
                    store[state_id] = state
                else:
                    store.pop(state_id, None)
            return StubProcess()

        last_state: dict = {}

        def on_message(message: dict) -> None:
            nonlocal last_state
            if message["type"] == "STATE":
                process.emit(json.dumps(message["value"]))
                last_state = message["value"] or last_state

        def on_close() -> None:
            if options.state_id and last_state:
                store[options.state_id] = last_state

        process = StubProcess(on_message=on_message, on_close=on_close)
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

    def test_get_state_ids(self, manager: StateStoreManager) -> None:
        manager.set_all(
            [
                _state("dev:tap-a-to-target", {"a": {}}),
                _state("dev:tap-b-to-target", {"b": {}}),
                _state("prod:tap-a-to-target", {"a": {}}),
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
        assert [s.state_id for s in manager.get_all("prod:*")] == [
            "prod:tap-a-to-target",
        ]

    def test_list_state_reads_loader_once(
        self,
        project_function: Project,
        manager: StateStoreManager,
        stubs: StubPlugins,
    ) -> None:
        manager.set_all(
            [
                _state("dev:tap-a-to-target", {"a": {}}),
                _state("dev:tap-b-to-target", {"b": {}}),
            ],
        )

        with StateService(project_function) as state_service:
            states = state_service.list_state()

        assert states == {
            "dev:tap-a-to-target": {"singer_state": {"bookmarks": {"a": {}}}},
            "dev:tap-b-to-target": {"singer_state": {"bookmarks": {"b": {}}}},
        }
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

    def test_loader_failure(
        self,
        manager: StateStoreManager,
        stubs: StubPlugins,
    ) -> None:
        stubs.error = "Missing setting 'database'"

        with pytest.raises(LoaderStateError, match="Missing setting 'database'"):
            manager.get("dev:tap-to-target")

    def test_invalid_loader_config(
        self,
        manager: StateStoreManager,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setenv("TARGET_STUB__STATE_STORE", "read_write")

        with pytest.raises(ValueError, match="'read_write' is not a valid choice"):
            manager.get("dev:tap-to-target")

    def test_loader_output_not_json(
        self,
        manager: StateStoreManager,
        stubs: StubPlugins,
    ) -> None:
        stubs.log = "Loading data"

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


def _set_configured_state(
    cli_runner: MeltanoCliRunner,
    state: dict,
    state_id: str = STATE_ID,
) -> None:
    result = cli_runner.invoke(
        cli,
        ["state", "set", "--force", state_id, json.dumps({"singer_state": state})],
    )
    assert result.exit_code == 0, result.output


@pytest.mark.usefixtures("tap_stub", "target_stub")
class TestLoaderStateWithConfiguredBackend:
    @pytest.fixture(autouse=True)
    def clear_configured_state(self, project_function: Project) -> None:
        # The system database outlives the test, so start without its states.
        with StateService(project_function) as state_service:
            state_service.clear_state(STATE_ID)
            state_service.clear_state("el-state")

    @pytest.mark.parametrize(
        ("state_store", "loader_states"),
        (
            pytest.param("off", {}, id="off"),
            pytest.param("write-only", {STATE_ID: TAP_STATE}, id="write-only"),
            pytest.param("read-write", {STATE_ID: TAP_STATE}, id="read-write"),
        ),
    )
    def test_run_writes_state(
        self,
        cli_runner: MeltanoCliRunner,
        monkeypatch: pytest.MonkeyPatch,
        project_function: Project,
        stubs: StubPlugins,
        state_store: str,
        loader_states: dict[str, dict],
    ) -> None:
        monkeypatch.setenv("TARGET_STUB__STATE_STORE", state_store)

        result = cli_runner.invoke(cli, ["run", "tap-stub", "target-stub"])
        assert result.exit_code == 0, result.output

        assert stubs.store == loader_states
        assert _configured_state(project_function) == TAP_STATE

    @pytest.mark.parametrize(
        ("state_store", "state"),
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
        state_store: str,
        state: dict,
    ) -> None:
        monkeypatch.setenv("TARGET_STUB__STATE_STORE", state_store)
        stubs.store[STATE_ID] = {"bookmarks": {"orders": {"id": 7}}}
        _set_configured_state(cli_runner, {"bookmarks": {"orders": {"id": 3}}})

        result = cli_runner.invoke(cli, ["run", "tap-stub", "target-stub"])
        assert result.exit_code == 0, result.output

        assert stubs.store == {STATE_ID: state}
        assert _configured_state(project_function) == state

    def test_run_uses_state_namespace(
        self,
        cli_runner: MeltanoCliRunner,
        monkeypatch: pytest.MonkeyPatch,
        stubs: StubPlugins,
    ) -> None:
        monkeypatch.setenv("TARGET_STUB__STATE_STORE", "read-write")
        monkeypatch.setenv("TARGET_STUB__STATE_NAMESPACE", "analytics")
        stubs.namespaces["analytics"] = {
            STATE_ID: {"bookmarks": {"orders": {"id": 7}}},
        }

        result = cli_runner.invoke(cli, ["run", "tap-stub", "target-stub"])
        assert result.exit_code == 0, result.output

        assert stubs.namespaces == {
            "meltano": {},
            "analytics": {STATE_ID: {"bookmarks": {"orders": {"id": 7}}}},
        }

    @pytest.mark.skipif(
        platform.system() == "Windows",
        reason="ELT is not supported on Windows",
    )
    def test_el_merge_run_keeps_other_bookmarks(
        self,
        cli_runner: MeltanoCliRunner,
        monkeypatch: pytest.MonkeyPatch,
        stubs: StubPlugins,
    ) -> None:
        monkeypatch.setenv("TARGET_STUB__STATE_STORE", "read-write")
        stubs.store["el-state"] = {"bookmarks": {"orders": {"id": 7}}}

        result = cli_runner.invoke(
            cli,
            [
                "el",
                "tap-stub",
                "target-stub",
                "--state-id",
                "el-state",
                "--full-refresh",
            ],
        )
        assert result.exit_code == 0, result.output

        assert stubs.store == {
            "el-state": {"bookmarks": {"users": {"id": 1}, "orders": {"id": 7}}},
        }

    @pytest.mark.parametrize("args", ([], ["--full-refresh"]))
    def test_read_fails_without_loader_state(
        self,
        cli_runner: MeltanoCliRunner,
        monkeypatch: pytest.MonkeyPatch,
        stubs: StubPlugins,
        args: list[str],
    ) -> None:
        monkeypatch.setenv("TARGET_STUB__STATE_STORE", "read-write")
        _set_configured_state(cli_runner, {"bookmarks": {"orders": {"id": 7}}})

        result = cli_runner.invoke(cli, ["run", *args, "tap-stub", "target-stub"])
        assert result.exit_code == 1

        assert f"Loader 'target-stub' has no state for '{STATE_ID}'" in result.output
        assert "--full-refresh --state-strategy overwrite" in result.output
        assert stubs.store == {}

    @pytest.mark.parametrize("args", ([], ["--full-refresh"]))
    def test_timeout_stops_loader_read(
        self,
        cli_runner: MeltanoCliRunner,
        monkeypatch: pytest.MonkeyPatch,
        stubs: StubPlugins,
        args: list[str],
    ) -> None:
        monkeypatch.setenv("TARGET_STUB__STATE_STORE", "read-write")
        stubs.hang = True

        result = cli_runner.invoke(
            cli, ["run", "--timeout", "1", *args, "tap-stub", "target-stub"]
        )
        assert result.exit_code == 1, result.output

        assert "Run timed out" in result.output
        assert stubs.hung
        assert stubs.hung.done.is_set()

    def test_overwrite_without_loader_state(
        self,
        cli_runner: MeltanoCliRunner,
        monkeypatch: pytest.MonkeyPatch,
        stubs: StubPlugins,
    ) -> None:
        monkeypatch.setenv("TARGET_STUB__STATE_STORE", "read-write")
        _set_configured_state(cli_runner, {"bookmarks": {"orders": {"id": 7}}})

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
        assert result.exit_code == 0, result.output

        assert stubs.store == {STATE_ID: TAP_STATE}

    @pytest.mark.parametrize(
        ("args", "bookmarks"),
        (
            pytest.param([], {"orders": {"id": 7}}, id="run"),
            pytest.param(
                ["--full-refresh"],
                {"users": {"id": 1}, "orders": {"id": 7}},
                id="merge-run",
            ),
        ),
    )
    @pytest.mark.parametrize("backend", ("systemdb", "loader://target-stub"))
    def test_run_reads_state_with_extractor_settings(
        self,
        cli_runner: MeltanoCliRunner,
        monkeypatch: pytest.MonkeyPatch,
        target_stub: ProjectPlugin,
        project_function: Project,
        stubs: StubPlugins,
        args: list[str],
        bookmarks: dict[str, t.Any],
        backend: str,
    ) -> None:
        monkeypatch.setenv("TARGET_STUB__STATE_STORE", "read-write")
        project_function.settings.set(["state_backend", "uri"], backend)
        target_stub.config["database"] = "$MELTANO_EXTRACTOR_NAMESPACE"
        project_function.plugins.update_plugin(target_stub)
        stubs.databases["tap_stub"] = {
            STATE_ID: {"bookmarks": {"orders": {"id": 7}}},
        }

        result = cli_runner.invoke(cli, ["run", *args, "tap-stub", "target-stub"])
        assert result.exit_code == 0, result.output

        assert stubs.databases == {"tap_stub": {STATE_ID: {"bookmarks": bookmarks}}}

    @run_and_el
    def test_merge_run_fails_on_state_that_does_not_merge(
        self,
        cli_runner: MeltanoCliRunner,
        monkeypatch: pytest.MonkeyPatch,
        project_function: Project,
        stubs: StubPlugins,
        command: list[str],
    ) -> None:
        monkeypatch.setenv("TARGET_STUB__STATE_STORE", "write-only")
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
        monkeypatch.setenv("TARGET_STUB__STATE_STORE", "write-only")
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
        ("backend", "state_store", "warns"),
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
        state_store: str,
        warns: bool,  # noqa: FBT001
    ) -> None:
        project_function.settings.set(["state_backend", "uri"], backend)
        _set_configured_state(cli_runner, {"bookmarks": {}}, state_id="el-state")
        with project_function.meltano_update() as meltano_yml:
            env = next(e for e in meltano_yml.environments if e.name == "dev")
            env.env["TARGET_STUB__STATE_STORE"] = state_store

        result = cli_runner.invoke(
            cli, ["state", "copy", "--force", "el-state", STATE_ID]
        )
        assert result.exit_code == 0, result.output
        assert ("Loader 'target-stub' reads the state" in result.stderr) is warns


@pytest.mark.usefixtures("tap_stub")
@pytest.mark.parametrize("state_store", ("write-only", "read-write"))
def test_state_store_without_state_capability(
    cli_runner: MeltanoCliRunner,
    monkeypatch: pytest.MonkeyPatch,
    project_function: Project,
    state_store: str,
) -> None:
    _add_plugin(project_function, PluginType.LOADERS, "target-stub", [])
    monkeypatch.setenv("TARGET_STUB__STATE_STORE", state_store)

    result = cli_runner.invoke(cli, ["run", "tap-stub", "target-stub"])
    assert result.exit_code == 1
    assert "Loader 'target-stub' cannot store state" in result.output


def test_loader_without_state_capability(project_function: Project) -> None:
    _add_plugin(project_function, PluginType.LOADERS, "target-stub", [])
    project_function.settings.set(["state_backend", "uri"], "loader://target-stub")

    with pytest.raises(LoaderStateError, match="cannot store state"):
        state_store_manager_from_project_settings(project_function.settings)
