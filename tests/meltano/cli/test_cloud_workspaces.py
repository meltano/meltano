from __future__ import annotations

import json
import typing as t

import pytest

from fixtures.cloud import API_URL, WORKSPACE_ID, page, rows
from meltano.cli import cli
from meltano.core.cloud.error import CloudNotAuthenticatedError

if t.TYPE_CHECKING:
    from pathlib import Path

    import requests_mock
    from click.testing import CliRunner

    from meltano.core.project import Project

OTHER_WORKSPACE_ID = "11111111-1eca-4021-a054-dc653756b4cd"
UNKNOWN_WORKSPACE_ID = "22222222-1eca-4021-a054-dc653756b4cd"
COMMAND = ("cloud", "workspaces", "list")
URL = f"{API_URL}/workspaces"
ANALYTICS = {"id": WORKSPACE_ID, "name": "Analytics"}
DEVELOPMENT = {"id": OTHER_WORKSPACE_ID, "name": "Development"}

pytestmark = pytest.mark.usefixtures("cloud_env")


class TestCloudWorkspacesList:
    @pytest.mark.usefixtures("outside_project")
    def test_lists_every_page(
        self,
        cli_runner: CliRunner,
        api: requests_mock.Mocker,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setenv("MELTANO_CLOUD_WORKSPACE_ID", OTHER_WORKSPACE_ID)
        api.get(
            URL,
            [
                {"json": page("workspaces", item, total_items=2, total_pages=2)}
                for item in (ANALYTICS, DEVELOPMENT)
            ],
        )
        result = cli_runner.invoke(cli, COMMAND)

        assert result.exit_code == 0, result.output
        table = rows(result)
        assert table["NAME"] == ["NAME", "ACTIVE", "ID"]
        assert table["Analytics"] == ["Analytics", WORKSPACE_ID]
        assert table["Development"] == ["Development", "*", OTHER_WORKSPACE_ID]
        assert list(table).index("Analytics") < list(table).index("Development")
        assert [r.qs["page"] for r in api.request_history] == [["0"], ["1"]]
        assert all(r.qs["sort"] == ["name", "id"] for r in api.request_history)

    @pytest.mark.usefixtures("outside_project")
    def test_narrow_terminal_shows_whole_ids(
        self,
        cli_runner: CliRunner,
        api: requests_mock.Mocker,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setenv("COLUMNS", "40")
        name = "Squared [prod]"
        api.get(URL, json=page("workspaces", {"id": WORKSPACE_ID, "name": name}))
        result = cli_runner.invoke(cli, COMMAND)

        assert result.exit_code == 0, result.output
        assert rows(result)["Squared"] == ["Squared", "[prod]", WORKSPACE_ID]

    @pytest.mark.parametrize(
        ("configured", "active"),
        (
            pytest.param(None, None, id="not-set"),
            pytest.param(WORKSPACE_ID, WORKSPACE_ID, id="set"),
            pytest.param(WORKSPACE_ID.upper(), WORKSPACE_ID, id="upper-case"),
            pytest.param("not-an-id", None, id="malformed"),
            pytest.param(123, None, id="not-a-string"),
            pytest.param(UNKNOWN_WORKSPACE_ID, None, id="no-access"),
        ),
    )
    def test_active_workspace_of_a_project(
        self,
        project: Project,
        cli_runner: CliRunner,
        api: requests_mock.Mocker,
        configured: str | int | None,
        active: str | None,
    ) -> None:
        api.get(URL, json=page("workspaces", ANALYTICS, DEVELOPMENT))
        if configured is not None:
            project.settings.set("cloud.workspace_id", configured)
        try:
            result = cli_runner.invoke(cli, (*COMMAND, "--format=json"))
        finally:
            project.settings.unset("cloud.workspace_id")

        assert result.exit_code == 0, result.output
        assert json.loads(result.stdout) == [
            {**workspace, "active": workspace["id"] == active}
            for workspace in (ANALYTICS, DEVELOPMENT)
        ]

    @pytest.mark.usefixtures("outside_project")
    def test_no_workspaces(
        self,
        cli_runner: CliRunner,
        api: requests_mock.Mocker,
    ) -> None:
        api.get(URL, json=page("workspaces", total_pages=0))

        result = cli_runner.invoke(cli, COMMAND)
        assert result.exit_code == 0, result.output
        assert not result.stdout
        assert "do not have access to any" in result.stderr

        result = cli_runner.invoke(cli, (*COMMAND, "--format=json"))
        assert result.exit_code == 0, result.output
        assert json.loads(result.stdout) == []

    @pytest.mark.usefixtures("outside_project")
    def test_not_logged_in(
        self,
        cli_runner: CliRunner,
        api: requests_mock.Mocker,
        credentials_path: Path,
    ) -> None:
        credentials_path.unlink()
        result = cli_runner.invoke(cli, COMMAND)

        assert result.exit_code == 1
        assert isinstance(result.exception, CloudNotAuthenticatedError)
        assert "meltano cloud auth login" in str(result.exception)
        assert not api.called
