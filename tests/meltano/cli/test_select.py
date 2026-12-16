from __future__ import annotations

import json
import typing as t
from unittest import mock

import pytest

from asserts import assert_cli_runner
from meltano.cli import cli
from meltano.cli.utils import CliError
from meltano.core.plugin.error import PluginExecutionError
from meltano.core.plugin.singer.catalog import (
    ListSelectedExecutor,
    SelectedNode,
    SelectionType,
)
from meltano.core.select_service import SelectService

if t.TYPE_CHECKING:
    from fixtures.cli import MeltanoCliRunner
    from meltano.core.plugin.project_plugin import ProjectPlugin


class TestCliSelect:
    @pytest.mark.parametrize("first_mode", ("include", "exclude"))
    @pytest.mark.usefixtures("project")
    def test_warn_for_conflicting_whole_stream_patterns(
        self,
        cli_runner: MeltanoCliRunner,
        tap: ProjectPlugin,
        first_mode: str,
    ) -> None:
        base_args = ["select", tap.name]
        stream = f"conflict_probe_{first_mode}"
        unrelated = f"unrelated_probe_{first_mode}"
        pattern = f"{stream}.*"
        excluded = f"!{pattern}"
        first_flags = ["--exclude"] if first_mode == "exclude" else []
        second_flags = [] if first_mode == "exclude" else ["--exclude"]
        first = cli_runner.invoke(cli, [*base_args, *first_flags, stream, "*"])
        assert_cli_runner(first)
        assert "overridden" not in first.stderr

        other = cli_runner.invoke(cli, [*base_args, *second_flags, unrelated, "*"])
        assert_cli_runner(other)
        assert "overridden" not in other.stderr

        second = cli_runner.invoke(cli, [*base_args, *second_flags, stream, "*"])
        assert_cli_runner(second)
        assert f"Selection '{pattern}' is overridden by '{excluded}'." in second.stderr

        config = cli_runner.invoke(cli, ["config", "print", "--extras", tap.name])
        assert_cli_runner(config)
        assert {pattern, excluded} <= set(json.loads(config.stdout)["_select"])

        removed = cli_runner.invoke(
            cli,
            [*base_args, "--rm", "--exclude", stream, "*"],
        )
        assert_cli_runner(removed)
        assert "overridden" not in removed.stderr

    @pytest.mark.parametrize(
        ("existing", "args", "added", "warning"),
        (
            (
                "orders",
                ("--exclude", "orders"),
                "!orders.*",
                "'orders' is overridden by '!orders.*'",
            ),
            (
                "!orders",
                ("orders",),
                "orders.*",
                "'orders.*' is overridden by '!orders'",
            ),
            ("orders", ("orders",), "orders.*", None),
            ("!orders", ("!orders",), "!orders.*", None),
            ("!orders.id", ("orders",), "orders.*", None),
        ),
    )
    @pytest.mark.usefixtures("project")
    def test_select_against_configured_rule(
        self,
        cli_runner: MeltanoCliRunner,
        tap: ProjectPlugin,
        existing: str,
        args: tuple[str, ...],
        added: str,
        warning: str | None,
    ) -> None:
        configured = cli_runner.invoke(
            cli, ["config", "set", tap.name, "_select", json.dumps([existing])]
        )
        assert_cli_runner(configured)

        result = cli_runner.invoke(cli, ["select", tap.name, *args])
        assert_cli_runner(result)
        if warning is None:
            assert "overridden" not in result.stderr
        else:
            assert warning in result.stderr

        config = cli_runner.invoke(cli, ["config", "print", "--extras", tap.name])
        assert_cli_runner(config)
        assert json.loads(config.stdout)["_select"] == [existing, added]

    @pytest.mark.parametrize(
        "environment",
        (
            pytest.param(None, id="no-environment"),
            pytest.param("dev", id="dev"),
        ),
    )
    @pytest.mark.usefixtures("project")
    def test_update_select_pattern(
        self,
        cli_runner: MeltanoCliRunner,
        tap: ProjectPlugin,
        environment: str | None,
    ) -> None:
        environment_flag = () if environment is None else ("--environment", environment)
        # first, reset to defaults
        result = cli_runner.invoke(
            cli,
            [*environment_flag, "config", "reset", tap.name],
            input="y\n",
        )
        assert_cli_runner(result)
        # add select pattern
        result = cli_runner.invoke(
            cli,
            [*environment_flag, "select", tap.name, "mock", "*"],
        )
        assert_cli_runner(result)
        # verify pattern was added
        result = cli_runner.invoke(
            cli,
            [*environment_flag, "config", "print", "--extras", tap.name],
        )
        assert_cli_runner(result)
        json_config = json.loads(result.stdout)
        assert "mock.*" in json_config["_select"]
        # remove select pattern
        result = cli_runner.invoke(
            cli,
            [*environment_flag, "select", tap.name, "--rm", "mock", "*"],
        )
        assert_cli_runner(result)
        # verify select pattern removed
        result = cli_runner.invoke(
            cli,
            [*environment_flag, "config", "print", "--extras", tap.name],
        )
        assert_cli_runner(result)
        json_config = json.loads(result.stdout)
        assert "mock.*" not in json_config["_select"]

    @pytest.mark.parametrize(
        "environment",
        (
            pytest.param(None, id="no-environment"),
            pytest.param("dev", id="dev"),
        ),
    )
    @pytest.mark.usefixtures("project")
    def test_clear_select_patterns(
        self,
        cli_runner: MeltanoCliRunner,
        tap: ProjectPlugin,
        environment: str | None,
    ) -> None:
        environment_flag = () if environment is None else ("--environment", environment)
        # first, reset to defaults
        result = cli_runner.invoke(
            cli,
            [*environment_flag, "config", "reset", tap.name],
            input="y\n",
        )
        assert_cli_runner(result)
        # clearing leaves defaults as they were
        result = cli_runner.invoke(
            cli,
            [*environment_flag, "select", tap.name, "--clear"],
        )
        assert_cli_runner(result)
        result = cli_runner.invoke(
            cli,
            [*environment_flag, "config", "print", "--extras", tap.name],
        )
        assert_cli_runner(result)
        json_config = json.loads(result.stdout)
        assert json_config["_select"] == ["*.*"]
        # add multiple select patterns
        result = cli_runner.invoke(
            cli,
            [*environment_flag, "select", tap.name, "users", "*"],
        )
        assert_cli_runner(result)
        result = cli_runner.invoke(
            cli,
            [*environment_flag, "select", tap.name, "posts", "id"],
        )
        assert_cli_runner(result)
        result = cli_runner.invoke(
            cli,
            [*environment_flag, "select", tap.name, "--exclude", "posts", "secret"],
        )
        assert_cli_runner(result)
        # verify patterns were added
        result = cli_runner.invoke(
            cli,
            [*environment_flag, "config", "print", "--extras", tap.name],
        )
        assert_cli_runner(result)
        json_config = json.loads(result.stdout)
        assert "users.*" in json_config["_select"]
        assert "posts.id" in json_config["_select"]
        assert "!posts.secret" in json_config["_select"]
        # clear all select patterns
        result = cli_runner.invoke(
            cli,
            [*environment_flag, "select", tap.name, "--clear"],
        )
        assert_cli_runner(result)
        # verify all select patterns were removed (reverted to default)
        result = cli_runner.invoke(
            cli,
            [*environment_flag, "config", "print", "--extras", tap.name],
        )
        assert_cli_runner(result)
        json_config = json.loads(result.stdout)
        # After clearing, custom patterns are removed and we revert to default behavior
        # The config command shows resolved config, so _select will be ["*.*"]
        assert json_config["_select"] == ["*.*"]

    @pytest.mark.usefixtures("project")
    def test_select_list(
        self,
        cli_runner,
        tap,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        async def mock_list_all(*args, **kwargs):  # noqa: ARG001
            result = ListSelectedExecutor()
            result.streams = {
                SelectedNode(key="users", selection=SelectionType.SELECTED),
            }
            result.properties = {
                "users": {
                    SelectedNode(key="id", selection=SelectionType.SELECTED),
                    SelectedNode(key="name", selection=SelectionType.EXCLUDED),
                    SelectedNode(key="secret", selection=SelectionType.UNSUPPORTED),
                },
            }
            return result

        monkeypatch.setattr(
            SelectService,
            "list_all",
            mock_list_all,
        )

        with mock.patch(
            "meltano.core.select_service.PluginSettingsService.get",
            return_value=["users.id", "!users.name"],
        ):
            # list selection
            result = cli_runner.invoke(
                cli,
                [
                    "--no-environment",
                    "select",
                    tap.name,
                    "--list",
                    "--all",
                ],
            )
        assert_cli_runner(result)

        assert "users.id" in result.stdout
        assert "!users.name" in result.stdout
        assert "[selected   ] users.id" in result.stdout
        assert "[excluded   ] users.name" in result.stdout
        assert "[unsupported] users.secret" in result.stdout

    @pytest.mark.parametrize(
        ("show_all", "entities"),
        (
            pytest.param(
                True,
                [
                    {
                        "stream": "users",
                        "property": "id",
                        "selection": "selected",
                    },
                    {
                        "stream": "users",
                        "property": "name",
                        "selection": "excluded",
                    },
                    {
                        "stream": "users",
                        "property": "secret",
                        "selection": "unsupported",
                    },
                ],
                id="show-all",
            ),
            pytest.param(
                False,
                [
                    {
                        "stream": "users",
                        "property": "id",
                        "selection": "selected",
                    },
                ],
                id="show-selected",
            ),
        ),
    )
    @pytest.mark.usefixtures("project")
    def test_select_list_json(
        self,
        cli_runner: MeltanoCliRunner,
        tap: ProjectPlugin,
        monkeypatch: pytest.MonkeyPatch,
        show_all: bool,  # noqa: FBT001
        entities: list[dict[str, t.Any]],
    ) -> None:
        async def mock_list_all(*args, **kwargs):  # noqa: ARG001
            result = ListSelectedExecutor()
            result.streams = {
                SelectedNode(key="users", selection=SelectionType.SELECTED),
            }
            result.properties = {
                "users": {
                    SelectedNode(key="id", selection=SelectionType.SELECTED),
                    SelectedNode(key="name", selection=SelectionType.EXCLUDED),
                    SelectedNode(key="secret", selection=SelectionType.UNSUPPORTED),
                },
            }
            return result

        monkeypatch.setattr(
            SelectService,
            "list_all",
            mock_list_all,
        )

        args = ["--no-environment", "select", tap.name, "--json"]
        if show_all:
            args.append("--all")

        with mock.patch(
            "meltano.core.select_service.PluginSettingsService.get",
            return_value=["users.id", "!users.name"],
        ):
            # list selection
            result = cli_runner.invoke(cli, args)

        assert_cli_runner(result)

        json_result = json.loads(result.stdout)
        assert json_result["enabled_patterns"] == ["users.id", "!users.name"]
        assert json_result["streams"] == entities

    def test_select_list_catalog_not_found(
        self,
        cli_runner: MeltanoCliRunner,
        tap: ProjectPlugin,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        async def load_catalog(*args, **kwargs):  # noqa: ARG001
            raise FileNotFoundError

        monkeypatch.setattr(
            SelectService,
            "load_catalog",
            load_catalog,
        )

        result = cli_runner.invoke(
            cli, ["--no-environment", "select", tap.name, "--list"]
        )

        assert result.exit_code == 1
        assert isinstance(result.exception, CliError)
        assert isinstance(result.exception.__cause__, PluginExecutionError)
        assert result.exception.__cause__.args[0] == (
            "Could not find catalog. Verify that the tap supports discovery mode and "
            "advertises the `discover` capability as well as either `catalog` or "
            "`properties`"
        )
