from __future__ import annotations

import json
import os
import platform
import shlex
import sys
import typing as t
from pathlib import Path

import pytest
import structlog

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
    from fixtures.cli import MeltanoCliRunner
    from meltano.core.project import Project
    from meltano.core.state_store import StateStoreManager

STUB_LOADER = Path(__file__).with_name("stub_loader.py")

requires_posix_shell = pytest.mark.skipif(
    platform.system() == "Windows",
    reason="The test plugins are POSIX shell scripts",
)


@pytest.fixture
def stub_executable(tmp_path: Path) -> Path:
    executable = tmp_path / "target-stub"
    command = shlex.join([sys.executable, str(STUB_LOADER)])
    executable.write_text(f'#!/bin/sh\nexec {command} "$@"\n')
    executable.chmod(0o755)
    return executable


def _add_loader(
    project: Project,
    executable: Path,
    *,
    capabilities: list[str],
    config: dict[str, t.Any],
) -> ProjectPlugin:
    return project.plugins.add_to_file(
        ProjectPlugin(
            PluginType.LOADERS,
            "target-stub",
            namespace="target_stub",
            executable=str(executable),
            capabilities=capabilities,
            settings=[{"name": "state_path"}],
            config=config,
        ),
    )


@pytest.fixture(autouse=True)
def stdlib_structlog() -> t.Iterator[None]:
    # The plugin logging hook reads the level of a stdlib logger.
    original_config = structlog.get_config()
    structlog.configure(
        logger_factory=structlog.stdlib.LoggerFactory(),
        wrapper_class=structlog.stdlib.BoundLogger,
    )
    try:
        yield
    finally:
        structlog.configure(**original_config)


@pytest.fixture
def state_path(tmp_path: Path) -> Path:
    return tmp_path / "state.json"


@pytest.fixture
def manager(
    project_function: Project,
    stub_executable: Path,
    state_path: Path,
) -> t.Iterator[StateStoreManager]:
    _add_loader(
        project_function,
        stub_executable,
        capabilities=["state"],
        config={"state_path": str(state_path)},
    )
    project_function.settings.set(["state_backend", "uri"], "loader://target-stub")
    with state_store_manager_from_project_settings(project_function.settings) as m:
        yield m


def _state(state_id: str, bookmarks: dict[str, t.Any]) -> MeltanoState:
    return MeltanoState(
        state_id=state_id,
        completed_state={"singer_state": {"bookmarks": bookmarks}},
        partial_state={},
    )


@requires_posix_shell
class TestLoaderStateStoreManager:
    def test_set_and_get(self, manager: StateStoreManager) -> None:
        assert manager.get("dev:tap-to-target") is None

        manager.set(_state("dev:tap-to-target", {"users": {"id": 1}}))

        state = manager.get("dev:tap-to-target")
        assert state is not None
        assert state.completed_state == {
            "singer_state": {"bookmarks": {"users": {"id": 1}}},
        }

    def test_loader_stores_plain_singer_state(
        self,
        manager: StateStoreManager,
        state_path: Path,
    ) -> None:
        manager.set(_state("dev:tap-to-target", {"users": {"id": 1}}))

        assert json.loads(state_path.read_text()) == {
            "dev:tap-to-target": {"bookmarks": {"users": {"id": 1}}},
        }

    def test_update_merges_partial_state(self, manager: StateStoreManager) -> None:
        manager.set(_state("dev:tap-to-target", {"users": {"id": 1}}))

        manager.update(
            MeltanoState(
                state_id="dev:tap-to-target",
                partial_state={"singer_state": {"bookmarks": {"orders": {"id": 7}}}},
                completed_state={},
            ),
        )

        state = manager.get("dev:tap-to-target")
        assert state is not None
        assert state.completed_state == {
            "singer_state": {
                "bookmarks": {"users": {"id": 1}, "orders": {"id": 7}},
            },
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
        project_function: Project,
        stub_executable: Path,
    ) -> None:
        _add_loader(
            project_function,
            stub_executable,
            capabilities=["state"],
            config={},
        )
        project_function.settings.set(["state_backend", "uri"], "loader://target-stub")
        manager = state_store_manager_from_project_settings(project_function.settings)

        with pytest.raises(LoaderStateError, match="state_path"):
            manager.get("dev:tap-to-target")

    def test_loader_output_not_json(
        self,
        project_function: Project,
        tmp_path: Path,
    ) -> None:
        executable = tmp_path / "target-stub"
        executable.write_text("#!/bin/sh\necho 'Loading data'\n")
        executable.chmod(0o755)
        _add_loader(project_function, executable, capabilities=["state"], config={})
        project_function.settings.set(["state_backend", "uri"], "loader://target-stub")
        manager = state_store_manager_from_project_settings(project_function.settings)

        with pytest.raises(LoaderStateError, match="printed state that is not JSON"):
            manager.get("dev:tap-to-target")

    def test_loader_gets_no_stdin(
        self,
        project_function: Project,
        tmp_path: Path,
    ) -> None:
        executable = tmp_path / "target-stub"
        executable.write_text('#!/bin/sh\n[ -z "$(cat)" ] && echo "{}"\n')
        executable.chmod(0o755)
        _add_loader(project_function, executable, capabilities=["state"], config={})
        project_function.settings.set(["state_backend", "uri"], "loader://target-stub")
        manager = state_store_manager_from_project_settings(project_function.settings)

        read_fd, write_fd = os.pipe()
        os.write(write_fd, b"Data for Meltano")
        os.close(write_fd)
        original_stdin = os.dup(0)
        os.dup2(read_fd, 0)
        try:
            assert manager.get("dev:tap-to-target") is None
        finally:
            os.dup2(original_stdin, 0)
            os.close(read_fd)
            os.close(original_stdin)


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


@pytest.fixture
def tap_fake(project_function: Project, tmp_path: Path) -> ProjectPlugin:
    # The tap emits the state that it receives, or `TAP_STATE` if it gets none.
    executable = tmp_path / "tap-fake"
    lines = "\n".join(json.dumps(message) for message in TAP_OUTPUT)
    executable.write_text(
        "#!/bin/sh\n"
        f"state='{json.dumps(TAP_STATE)}'\n"
        "while [ $# -gt 0 ]; do\n"
        '  [ "$1" = --state ] && state=$(tr -d "\\n" < "$2")\n'
        "  shift\n"
        "done\n"
        f"cat <<'EOF'\n{lines}\nEOF\n"
        """printf '{"type": "STATE", "value": %s}\\n' "$state"\n""",
    )
    executable.chmod(0o755)
    return project_function.plugins.add_to_file(
        ProjectPlugin(
            PluginType.EXTRACTORS,
            "tap-fake",
            namespace="tap_fake",
            executable=str(executable),
            capabilities=["state"],
        ),
    )


@requires_posix_shell
@pytest.mark.usefixtures("tap_fake")
class TestLoaderStateInRun:
    def test_run_stores_state(
        self,
        cli_runner: MeltanoCliRunner,
        manager: StateStoreManager,
    ) -> None:
        result = cli_runner.invoke(cli, ["run", "tap-fake", "target-stub"])
        assert result.exit_code == 0, result.output
        assert "Incremental state has been updated" not in result.stderr

        state = manager.get("dev:tap-fake-to-target-stub")
        assert state is not None
        assert state.completed_state == {
            "singer_state": {"bookmarks": {"users": {"id": 1}}},
        }

    def test_merge_run_keeps_other_bookmarks(
        self,
        cli_runner: MeltanoCliRunner,
        manager: StateStoreManager,
    ) -> None:
        manager.set(_state("dev:tap-fake-to-target-stub", {"orders": {"id": 7}}))

        result = cli_runner.invoke(
            cli,
            ["run", "--full-refresh", "tap-fake", "target-stub"],
        )
        assert result.exit_code == 0, result.output

        state = manager.get("dev:tap-fake-to-target-stub")
        assert state is not None
        assert state.completed_state == {
            "singer_state": {
                "bookmarks": {"users": {"id": 1}, "orders": {"id": 7}},
            },
        }


STATE_ID = "dev:tap-fake-to-target-stub"


@pytest.fixture
def stub_loader(
    project_function: Project,
    stub_executable: Path,
    state_path: Path,
) -> ProjectPlugin:
    return _add_loader(
        project_function,
        stub_executable,
        capabilities=["state"],
        config={"state_path": str(state_path)},
    )


@requires_posix_shell
@pytest.mark.usefixtures("tap_fake", "stub_loader")
class TestLoaderStateWithConfiguredBackend:
    def test_run_keeps_state_in_loader(
        self,
        cli_runner: MeltanoCliRunner,
        project_function: Project,
        state_path: Path,
    ) -> None:
        result = cli_runner.invoke(cli, ["run", "tap-fake", "target-stub"])
        assert result.exit_code == 0, result.output

        assert json.loads(state_path.read_text()) == {STATE_ID: TAP_STATE}
        with StateService(project_function) as state_service:
            assert state_service.get_state(STATE_ID) == {}

    def test_el_keeps_state_in_loader(
        self,
        cli_runner: MeltanoCliRunner,
        state_path: Path,
    ) -> None:
        result = cli_runner.invoke(
            cli,
            ["el", "tap-fake", "target-stub", "--state-id", "el-state"],
        )
        assert result.exit_code == 0, result.output

        assert json.loads(state_path.read_text()) == {"el-state": TAP_STATE}

    def test_run_continues_from_configured_backend(
        self,
        cli_runner: MeltanoCliRunner,
        state_path: Path,
    ) -> None:
        # The system database outlives the test, so use a state ID of its own.
        state_id = f"{STATE_ID}:fallback"
        configured_state = {"bookmarks": {"orders": {"id": 7}}}
        result = cli_runner.invoke(
            cli,
            [
                "state",
                "set",
                "--force",
                state_id,
                json.dumps({"singer_state": configured_state}),
            ],
        )
        assert result.exit_code == 0, result.output

        result = cli_runner.invoke(
            cli,
            ["run", "--state-id-suffix", "fallback", "tap-fake", "target-stub"],
        )
        assert result.exit_code == 0, result.output

        assert json.loads(state_path.read_text()) == {state_id: configured_state}

    def test_state_command_names_loader(self, cli_runner: MeltanoCliRunner) -> None:
        result = cli_runner.invoke(cli, ["state", "list"])
        assert result.exit_code == 0, result.output
        assert "Loaders target-stub keep the state" in result.stderr


@requires_posix_shell
@pytest.mark.usefixtures("manager")
def test_state_command_skips_backend_loader(cli_runner: MeltanoCliRunner) -> None:
    result = cli_runner.invoke(cli, ["state", "list"])
    assert result.exit_code == 0, result.output
    assert "keep the state of their own pipelines" not in result.stderr


def test_loader_without_state_capability(
    project_function: Project,
    stub_executable: Path,
) -> None:
    _add_loader(
        project_function,
        stub_executable,
        capabilities=[],
        config={},
    )
    project_function.settings.set(["state_backend", "uri"], "loader://target-stub")

    with pytest.raises(LoaderStateError, match="cannot store state"):
        state_store_manager_from_project_settings(project_function.settings)
