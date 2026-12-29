"""Fixtures and helpers for tests of commands that use the Meltano Cloud API."""

from __future__ import annotations

import typing as t
from functools import partial

import click
import pytest
import requests
import requests_mock

from meltano.core.cloud import pipelines_service, workspaces_service
from meltano.core.cloud.client import CloudClient
from meltano.core.cloud.credentials import Credentials, CredentialsStore

if t.TYPE_CHECKING:
    from pathlib import Path

    from click.testing import Result

API_URL = "https://cloud.example.com/api"
WORKSPACE_ID = "e8e23b01-1eca-4021-a054-dc653756b4cd"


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


@pytest.fixture
def cloud_env(monkeypatch: pytest.MonkeyPatch, credentials_path: Path) -> None:
    """Log in with a throwaway session, away from the real one."""
    monkeypatch.setenv("MELTANO_CLOUD_CREDENTIALS_PATH", str(credentials_path))
    monkeypatch.setenv("MELTANO_CLOUD_API_URL", API_URL)
    monkeypatch.setenv("MELTANO_SNOWPLOW_COLLECTOR_ENDPOINTS", "[]")
    monkeypatch.delenv("MELTANO_CLOUD_WORKSPACE_ID", raising=False)
    CredentialsStore(credentials_path).set(Credentials(access_token="at"))


@pytest.fixture
def api(monkeypatch: pytest.MonkeyPatch) -> t.Iterator[requests_mock.Mocker]:
    # Mock only the client's own session. Other tests can leave telemetry being
    # sent in the background, which a global mock would intercept.
    session = requests.Session()
    client = partial(CloudClient, session=session)
    for service in (pipelines_service, workspaces_service):
        monkeypatch.setattr(service, "CloudClient", client)
    with requests_mock.Mocker(session=session) as mocker:
        yield mocker


@pytest.fixture
def outside_project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)


def rows(result: Result) -> dict[str, list[str]]:
    # Rich styles the output where color is forced, as it is in CI.
    lines = [line.split() for line in click.unstyle(result.stdout).splitlines()]
    return {line[0]: line for line in lines if line}
