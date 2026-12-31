from __future__ import annotations

import json
import typing as t
from functools import partial
from unittest import mock
from urllib.parse import parse_qs, urlparse

import click
import pytest
import requests
import requests_mock

from meltano.cli import cli
from meltano.core.cloud import pipelines_service
from meltano.core.cloud.client import CloudClient
from meltano.core.cloud.credentials import Credentials, CredentialsStore
from meltano.core.cloud.error import (
    CloudApiError,
    CloudNotAuthenticatedError,
    CloudWorkspaceIdError,
    CloudWorkspaceNotFoundError,
    CloudWorkspaceNotSetError,
)
from meltano.core.schedule import ELTSchedule, JobSchedule
from meltano.core.task_sets import TaskSets
from meltano.core.task_sets_service import TaskSetsService

if t.TYPE_CHECKING:
    from pathlib import Path

    from click.testing import CliRunner, Result

    from meltano.core.project import Project

API_URL = "https://cloud.example.com/api"
WORKSPACE_ID = "e8e23b01-1eca-4021-a054-dc653756b4cd"
OTHER_WORKSPACE_ID = "11111111-1eca-4021-a054-dc653756b4cd"
COMMAND = ("cloud", "pipelines", "list")


def pipelines_url(workspace_id: str = WORKSPACE_ID) -> str:
    return f"{API_URL}/workspaces/{workspace_id}/pipelines"


def pipeline(name: str, **kwargs: t.Any) -> dict[str, t.Any]:
    return {
        "id": f"id-{name}",
        "name": name,
        "label": name.title(),
        "status": "READY",
        "schedule": "0 0 * * *",
        "properties": {"TAP_PASSWORD": "hunter2"},
        **kwargs,
    }


def page(
    relation: str,
    *items: dict,
    total_items: int | None = None,
    total_pages: int = 1,
) -> dict[str, t.Any]:
    total_items = len(items) if total_items is None else total_items
    data: dict[str, t.Any] = {
        "page": {"totalElements": total_items, "totalPages": total_pages},
    }
    if items:
        data["_embedded"] = {relation: list(items)}
    return data


@pytest.fixture
def credentials_path(tmp_path: Path) -> Path:
    return tmp_path / "creds.json"


@pytest.fixture(autouse=True)
def cloud_env(monkeypatch: pytest.MonkeyPatch, credentials_path: Path) -> None:
    """Log in with a throwaway session, away from the real one."""
    monkeypatch.setenv("MELTANO_CLOUD_CREDENTIALS_PATH", str(credentials_path))
    monkeypatch.setenv("MELTANO_CLOUD_API_URL", API_URL)
    monkeypatch.setenv("MELTANO_SNOWPLOW_COLLECTOR_ENDPOINTS", "[]")
    monkeypatch.delenv("MELTANO_CLOUD_WORKSPACE_ID", raising=False)
    CredentialsStore(credentials_path).set(
        Credentials(access_token="at", api_url=API_URL),
    )


@pytest.fixture
def api(monkeypatch: pytest.MonkeyPatch) -> t.Iterator[requests_mock.Mocker]:
    # Mock only the client's own session. Other tests can leave telemetry being
    # sent in the background, which a global mock would intercept.
    session = requests.Session()
    monkeypatch.setattr(
        pipelines_service,
        "CloudClient",
        partial(CloudClient, session=session),
    )
    with requests_mock.Mocker(session=session) as mocker:
        yield mocker


@pytest.fixture
def outside_project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)


def rows(result: Result) -> dict[str, list[str]]:
    # Rich styles the output where color is forced, as it is in CI.
    lines = [line.split() for line in click.unstyle(result.stdout).splitlines()]
    return {line[0]: line for line in lines if line}


class TestCloudPipelinesList:
    @pytest.fixture
    def job(self, project: Project) -> t.Iterator[str]:
        service = TaskSetsService(project)
        service.add(TaskSets(name="customers", tasks=["tap-mock target-mock"]))
        yield "customers"
        service.remove("customers")

    def test_matches_jobs_on_every_page(
        self,
        cli_runner: CliRunner,
        api: requests_mock.Mocker,
        job: str,
    ) -> None:
        api.get(
            pipelines_url(),
            [
                {
                    "json": page(
                        "pipelines",
                        pipeline(job),
                        total_items=2,
                        total_pages=2,
                    ),
                },
                {
                    "json": page(
                        "pipelines",
                        pipeline("legacy", status="DRAFT", schedule=None),
                        total_items=2,
                        total_pages=2,
                    ),
                },
            ],
        )
        result = cli_runner.invoke(cli, (*COMMAND, "--workspace", WORKSPACE_ID))

        assert result.exit_code == 0, result.output
        table = rows(result)
        assert table["NAME"] == ["NAME", "LABEL", "STATUS", "SCHEDULE", "JOB"]
        assert table["customers"] == [
            *("customers", "Customers", "READY"),
            *("0", "0", "*", "*", "*"),
            "customers",
        ]
        assert table["legacy"] == ["legacy", "Legacy", "DRAFT", "-", "-"]
        assert "hunter2" not in result.output

        queries = [parse_qs(urlparse(r.url).query) for r in api.request_history]
        assert [query["page"] for query in queries] == [["0"], ["1"]]
        assert api.request_history[-1].headers["Authorization"] == "Bearer at"

    @pytest.mark.parametrize(
        ("name", "job"),
        (
            pytest.param("orders", "orders", id="job"),
            pytest.param("dailyload", "dailyLoad", id="job-renamed"),
            pytest.param("daily-customers", "customers", id="schedule"),
            pytest.param("eu-us-nightly-run", "customers", id="schedule-renamed"),
            pytest.param("customers", None, id="job-with-a-schedule"),
            pytest.param("shared", None, id="elt-schedule-named-as-a-job"),
            pytest.param("dangling", None, id="schedule-of-an-unknown-job"),
        ),
    )
    def test_matches_the_job_that_the_pipeline_runs(
        self,
        project: Project,
        monkeypatch: pytest.MonkeyPatch,
        name: str,
        job: str | None,
    ) -> None:
        monkeypatch.setattr(
            project.meltano,
            "jobs",
            [
                TaskSets(name=name, tasks=["tap-mock target-mock"])
                for name in ("orders", "dailyLoad", "customers", "shared")
            ],
        )
        monkeypatch.setattr(
            project.meltano,
            "schedules",
            [
                JobSchedule(name="daily-customers", interval="@daily", job="customers"),
                JobSchedule(
                    name=" EU:US + Nightly run", interval=None, job="customers"
                ),
                JobSchedule(name="dangling", interval="@daily", job="removed"),
                ELTSchedule(
                    name="shared",
                    interval="@daily",
                    extractor="tap-mock",
                    loader="target-mock",
                    transform="skip",
                ),
            ],
        )
        client = mock.create_autospec(CloudClient, instance=True)
        client.get_pipelines.return_value = [pipeline(name)]
        service = pipelines_service.CloudPipelinesService(project, client)
        assert [p.job for p in service.list_pipelines(WORKSPACE_ID)] == [job]

    @pytest.mark.usefixtures("outside_project")
    @pytest.mark.parametrize(
        ("pages", "requests_made"),
        (
            pytest.param([["a", "b"], ["a", "b"]], 1, id="page-size-ignored"),
            pytest.param([["a"], ["a", "b"]], 2, id="item-moved-between-pages"),
        ),
    )
    def test_lists_a_repeated_pipeline_once(
        self,
        cli_runner: CliRunner,
        api: requests_mock.Mocker,
        pages: list[list[str]],
        requests_made: int,
    ) -> None:
        api.get(
            pipelines_url(),
            [
                {
                    "json": page(
                        "pipelines",
                        *(pipeline(name) for name in names),
                        total_items=2,
                        total_pages=2,
                    ),
                }
                for names in pages
            ],
        )
        result = cli_runner.invoke(
            cli,
            (*COMMAND, "--workspace", WORKSPACE_ID, "--format=json"),
        )

        assert result.exit_code == 0, result.output
        assert [listed["name"] for listed in json.loads(result.stdout)] == ["a", "b"]
        assert api.call_count == requests_made

    @pytest.mark.usefixtures("project")
    def test_json(
        self,
        cli_runner: CliRunner,
        api: requests_mock.Mocker,
        job: str,
    ) -> None:
        api.get(
            pipelines_url(),
            json=page("pipelines", pipeline(job), pipeline("legacy", schedule="")),
        )
        result = cli_runner.invoke(
            cli,
            (*COMMAND, "--workspace", WORKSPACE_ID, "--format=json"),
        )

        assert result.exit_code == 0, result.output
        assert json.loads(result.stdout) == [
            {
                "id": "id-customers",
                "name": "customers",
                "label": "Customers",
                "status": "READY",
                "schedule": "0 0 * * *",
                "job": "customers",
            },
            {
                "id": "id-legacy",
                "name": "legacy",
                "label": "Legacy",
                "status": "READY",
                "schedule": None,
                "job": None,
            },
        ]

    def test_workspace_option_overrides_the_setting(
        self,
        project: Project,
        cli_runner: CliRunner,
        api: requests_mock.Mocker,
    ) -> None:
        configured = api.get(pipelines_url(), json=page("pipelines", pipeline("a")))
        other = api.get(
            pipelines_url(OTHER_WORKSPACE_ID),
            json=page("pipelines", pipeline("b")),
        )
        project.settings.set("cloud.workspace_id", WORKSPACE_ID)
        try:
            result = cli_runner.invoke(cli, COMMAND)
            assert result.exit_code == 0, result.output
            assert (configured.call_count, other.call_count) == (1, 0)

            result = cli_runner.invoke(
                cli,
                (*COMMAND, "--workspace", OTHER_WORKSPACE_ID),
            )
            assert result.exit_code == 0, result.output
            assert (configured.call_count, other.call_count) == (1, 1)
        finally:
            project.settings.unset("cloud.workspace_id")

    @pytest.mark.usefixtures("project")
    def test_no_workspace_lists_the_choices(
        self,
        cli_runner: CliRunner,
        api: requests_mock.Mocker,
    ) -> None:
        api.get(
            f"{API_URL}/workspaces",
            json=page("workspaces", {"id": WORKSPACE_ID, "name": "Squared [prod]"}),
        )
        result = cli_runner.invoke(cli, COMMAND)

        assert result.exit_code == 1
        assert isinstance(result.exception, CloudWorkspaceNotSetError)
        assert "Squared [prod]" in result.stderr
        assert WORKSPACE_ID in result.stderr

    @pytest.mark.usefixtures("outside_project")
    def test_no_workspaces_to_choose_from(
        self,
        cli_runner: CliRunner,
        api: requests_mock.Mocker,
    ) -> None:
        api.get(f"{API_URL}/workspaces", json=page("workspaces", total_pages=0))
        result = cli_runner.invoke(cli, COMMAND)

        assert isinstance(result.exception, CloudWorkspaceNotSetError)
        assert "do not have access to any" in result.stderr

    @pytest.mark.usefixtures("outside_project")
    @pytest.mark.parametrize("from_env", (True, False))
    def test_outside_a_project(
        self,
        cli_runner: CliRunner,
        api: requests_mock.Mocker,
        monkeypatch: pytest.MonkeyPatch,
        *,
        from_env: bool,
    ) -> None:
        api.get(pipelines_url(), json=page("pipelines", pipeline("customers")))
        args = COMMAND
        if from_env:
            monkeypatch.setenv("MELTANO_CLOUD_WORKSPACE_ID", WORKSPACE_ID)
        else:
            args = (*COMMAND, "--workspace", WORKSPACE_ID)
        result = cli_runner.invoke(cli, args)

        assert result.exit_code == 0, result.output
        assert rows(result)["customers"][-1] == "-"

    @pytest.mark.usefixtures("outside_project")
    def test_no_pipelines(
        self,
        cli_runner: CliRunner,
        api: requests_mock.Mocker,
    ) -> None:
        api.get(pipelines_url(), json=page("pipelines", total_pages=0))
        result = cli_runner.invoke(cli, (*COMMAND, "--workspace", WORKSPACE_ID))
        assert result.exit_code == 0, result.output
        assert "has no pipelines" in result.stderr


@pytest.mark.usefixtures("outside_project")
class TestCloudPipelinesListErrors:
    def test_not_logged_in(
        self,
        cli_runner: CliRunner,
        api: requests_mock.Mocker,
        credentials_path: Path,
    ) -> None:
        credentials_path.unlink()
        for args in (COMMAND, (*COMMAND, "--workspace", WORKSPACE_ID)):
            result = cli_runner.invoke(cli, args)
            assert result.exit_code == 1
            assert isinstance(result.exception, CloudNotAuthenticatedError)
            assert "meltano cloud auth login" in str(result.exception)
        assert not api.called

    @pytest.mark.parametrize("workspace_id", ("../profiles", ""))
    def test_malformed_workspace_id(
        self,
        cli_runner: CliRunner,
        api: requests_mock.Mocker,
        monkeypatch: pytest.MonkeyPatch,
        workspace_id: str,
    ) -> None:
        # The configured workspace must not be used instead.
        monkeypatch.setenv("MELTANO_CLOUD_WORKSPACE_ID", WORKSPACE_ID)
        result = cli_runner.invoke(cli, (*COMMAND, "--workspace", workspace_id))
        assert isinstance(result.exception, CloudWorkspaceIdError)
        assert not api.called

    @pytest.mark.parametrize(
        ("response", "error", "message"),
        (
            pytest.param(
                {"status_code": 401},
                CloudNotAuthenticatedError,
                "meltano cloud auth login",
                id="rejected-session",
            ),
            pytest.param(
                {"status_code": 403},
                CloudWorkspaceNotFoundError,
                WORKSPACE_ID,
                id="no-access",
            ),
            pytest.param(
                {"status_code": 404, "json": {"status": "NOT_FOUND"}},
                CloudWorkspaceNotFoundError,
                WORKSPACE_ID,
                id="not-found",
            ),
            pytest.param(
                {"status_code": 403, "headers": {"Content-Type": "text/html"}},
                CloudApiError,
                "blocked the request",
                id="firewall",
            ),
            pytest.param(
                {"status_code": 302, "headers": {"Location": "https://example.com"}},
                CloudApiError,
                "status 302",
                id="redirect",
            ),
            pytest.param(
                {"status_code": 500},
                CloudApiError,
                "status 500",
                id="server-error",
            ),
            pytest.param(
                {"text": "<html></html>"},
                CloudApiError,
                "could not be read",
                id="not-json",
            ),
            pytest.param(
                {"json": {"_links": {}}},
                CloudApiError,
                "could not be read",
                id="not-a-page",
            ),
            pytest.param(
                {"json": page("pipelines", total_items=2)},
                CloudApiError,
                "returned 0 of 2 pipelines",
                id="missing-items",
            ),
            pytest.param(
                {"exc": requests.exceptions.ConnectionError("refused")},
                CloudApiError,
                "Could not connect",
                id="unreachable",
            ),
        ),
    )
    def test_failed_request(
        self,
        cli_runner: CliRunner,
        api: requests_mock.Mocker,
        response: dict[str, t.Any],
        error: type[Exception],
        message: str,
    ) -> None:
        api.get(pipelines_url(), **response)
        result = cli_runner.invoke(cli, (*COMMAND, "--workspace", WORKSPACE_ID))

        assert result.exit_code == 1
        assert type(result.exception) is error
        assert message in str(result.exception)
        assert api.call_count == 1
