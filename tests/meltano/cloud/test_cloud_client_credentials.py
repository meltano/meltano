from __future__ import annotations

import json
import typing as t
from datetime import datetime, timedelta
from datetime import timezone as tz
from unittest import mock
from urllib.parse import parse_qs

import pytest
import requests
import requests_mock as requests_mock_module

from meltano.cli import cli
from meltano.core.cloud.auth import CloudAuthService
from meltano.core.cloud.client_credentials import ApiClient
from meltano.core.cloud.credentials import Credentials, CredentialsStore
from meltano.core.cloud.error import (
    CloudApiClientIncompleteError,
    CloudApiClientRejectedError,
    CloudAuthenticationError,
    CloudDiscoveryError,
)
from meltano.core.hub import MeltanoHubService

if t.TYPE_CHECKING:
    from pathlib import Path

    from click.testing import CliRunner

# The test suite replaces this for the session, after this module is imported.
hub_cloud_credentials = MeltanoHubService.cloud_credentials

API_URL = "https://cloud.example.com/api"
RESOURCE_URL = "https://cloud.example.com/.well-known/oauth-protected-resource/api"
ISSUER = "https://identity.example.com/"
ISSUER_URL = "https://identity.example.com/.well-known/openid-configuration"
TOKEN_URL = "https://identity.example.com/oauth/token"

CLIENT_ID = "test-client-id"
CLIENT_SECRET = "s3cr3t-value"

RESOURCE = {"resource": API_URL, "authorization_servers": [ISSUER]}
ISSUER_METADATA = {"issuer": ISSUER, "token_endpoint": TOKEN_URL}
TOKEN = {"access_token": "new-token", "token_type": "Bearer", "expires_in": 86400}


@pytest.fixture(autouse=True)
def credentials_path(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    path = tmp_path / "creds.json"
    monkeypatch.setenv("MELTANO_CLOUD_API_URL", API_URL)
    monkeypatch.setenv("MELTANO_CLOUD_CLIENT_ID", CLIENT_ID)
    monkeypatch.setenv("MELTANO_CLOUD_CLIENT_SECRET", CLIENT_SECRET)
    monkeypatch.setenv("MELTANO_CLOUD_CREDENTIALS_PATH", str(path))
    monkeypatch.setenv("MELTANO_SNOWPLOW_COLLECTOR_ENDPOINTS", "[]")
    monkeypatch.setattr(CloudAuthService, "_api_client_sessions", {})
    return path


@pytest.fixture
def cloud() -> t.Iterator[requests_mock_module.Mocker]:
    """A deployment, and an identity provider of its own."""
    with requests_mock_module.Mocker() as mocker:
        mocker.get(RESOURCE_URL, json=RESOURCE)
        mocker.get(ISSUER_URL, json=ISSUER_METADATA)
        mocker.post(TOKEN_URL, json=TOKEN)
        yield mocker


@pytest.fixture
def service() -> CloudAuthService:
    return CloudAuthService()


def stored_session(**kwargs: t.Any) -> Credentials:
    values: dict[str, t.Any] = {
        "access_token": "stored-token",
        "expires_at": datetime.now(tz=tz.utc) + timedelta(hours=1),
        "client_id": CLIENT_ID,
        "api_url": API_URL,
    }
    return Credentials(**{**values, **kwargs})


def token_requests(cloud: requests_mock_module.Mocker) -> list[dict[str, list[str]]]:
    return [
        parse_qs(request.text)
        for request in cloud.request_history
        if request.method == "POST"
    ]


class TestApiClient:
    def test_repr_hides_the_secret(self) -> None:
        assert CLIENT_SECRET not in repr(ApiClient.from_env())

    @pytest.mark.parametrize(
        ("missing", "value"),
        (
            ("MELTANO_CLOUD_CLIENT_ID", None),
            ("MELTANO_CLOUD_CLIENT_SECRET", None),
            ("MELTANO_CLOUD_CLIENT_SECRET", ""),
        ),
    )
    def test_names_the_missing_variable(
        self,
        monkeypatch: pytest.MonkeyPatch,
        missing: str,
        value: str | None,
    ) -> None:
        if value is None:
            monkeypatch.delenv(missing)
        else:
            monkeypatch.setenv(missing, value)
        with pytest.raises(
            CloudApiClientIncompleteError,
            match=f"but '{missing}' is not",
        ) as exc_info:
            ApiClient.from_env()
        assert CLIENT_SECRET not in str(exc_info.value)

    def test_none_when_neither_is_set(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("MELTANO_CLOUD_CLIENT_ID")
        monkeypatch.delenv("MELTANO_CLOUD_CLIENT_SECRET")
        assert ApiClient.from_env() is None


class TestTokenRequest:
    def test_requests_a_token_from_the_discovered_endpoint(
        self,
        service: CloudAuthService,
        cloud: requests_mock_module.Mocker,
    ) -> None:
        credentials = service.require_credentials()

        assert credentials.access_token == "new-token"
        assert credentials.client_id == CLIENT_ID
        assert credentials.api_url == API_URL
        assert token_requests(cloud) == [
            {
                "grant_type": ["client_credentials"],
                "client_id": [CLIENT_ID],
                "client_secret": [CLIENT_SECRET],
                "audience": [API_URL],
            },
        ]

    @pytest.mark.parametrize("status", (400, 401, 403))
    def test_rejected_client(
        self,
        service: CloudAuthService,
        cloud: requests_mock_module.Mocker,
        status: int,
    ) -> None:
        cloud.post(
            TOKEN_URL,
            status_code=status,
            json={"error_description": f"Bad secret {CLIENT_SECRET}"},
        )
        with pytest.raises(CloudApiClientRejectedError, match=CLIENT_ID) as exc_info:
            service.require_credentials()
        assert "Bad secret ***" in str(exc_info.value)
        assert CLIENT_SECRET not in str(exc_info.value)

    def test_escapes_control_characters_in_an_error(
        self,
        service: CloudAuthService,
        cloud: requests_mock_module.Mocker,
    ) -> None:
        cloud.post(
            TOKEN_URL,
            status_code=401,
            json={"error_description": "No\x1b[2J\r\nLogged in"},
        )
        with pytest.raises(CloudApiClientRejectedError) as exc_info:
            service.require_credentials()
        assert "No\\x1b[2J\\r\\nLogged in" in str(exc_info.value)
        assert str(exc_info.value).isprintable()

    @pytest.mark.parametrize("extra", ({}, {"expires_in": None}))
    def test_token_without_a_lifetime_is_not_used_indefinitely(
        self,
        service: CloudAuthService,
        cloud: requests_mock_module.Mocker,
        extra: dict[str, None],
    ) -> None:
        cloud.post(TOKEN_URL, json={"access_token": "new-token", **extra})
        expires_at = service.require_credentials().expires_at
        assert expires_at is not None
        assert expires_at <= datetime.now(tz=tz.utc) + timedelta(minutes=5)

    @pytest.mark.parametrize("body", ("<html>", '["error"]', "{}"))
    def test_rejected_client_without_an_explanation(
        self,
        service: CloudAuthService,
        cloud: requests_mock_module.Mocker,
        body: str,
    ) -> None:
        cloud.post(TOKEN_URL, status_code=401, text=body)
        with pytest.raises(CloudApiClientRejectedError, match=CLIENT_ID):
            service.require_credentials()

    @pytest.mark.parametrize(
        ("response", "message"),
        (
            pytest.param({"status_code": 500}, "status 500", id="server-error"),
            pytest.param(
                {"status_code": 307, "headers": {"Location": "https://evil.test/"}},
                "status 307",
                id="redirect",
            ),
            pytest.param({"text": "<html>"}, "could not be read", id="not-json"),
            pytest.param({"json": []}, "could not be read", id="not-an-object"),
            pytest.param({"json": {}}, "could not be read", id="no-token"),
            pytest.param(
                {"json": {**TOKEN, "expires_in": "soon"}},
                "could not be read",
                id="bad-expiry",
            ),
            pytest.param(
                {"exc": requests.ConnectTimeout("timed out")},
                "Unable to reach",
                id="unreachable",
            ),
        ),
    )
    def test_failed_request(
        self,
        service: CloudAuthService,
        cloud: requests_mock_module.Mocker,
        response: dict[str, t.Any],
        message: str,
    ) -> None:
        cloud.post(TOKEN_URL, **response)
        with pytest.raises(CloudAuthenticationError, match=message) as exc_info:
            service.require_credentials()
        assert CLIENT_SECRET not in str(exc_info.value)
        # The redirect was not followed, or the secret would have gone with it.
        assert len(token_requests(cloud)) == 1

    def test_failed_request_does_not_expose_the_original_error(
        self,
        service: CloudAuthService,
        cloud: requests_mock_module.Mocker,
    ) -> None:
        # The original error holds the request, and so the secret. A traceback
        # must not show it.
        cloud.post(TOKEN_URL, exc=requests.ConnectTimeout("timed out"))
        with pytest.raises(CloudAuthenticationError) as exc_info:
            service.require_credentials()
        assert exc_info.value.__cause__ is None
        assert exc_info.value.__suppress_context__


class TestDiscovery:
    @pytest.mark.parametrize(
        ("url", "response", "message"),
        (
            pytest.param(
                RESOURCE_URL,
                {"status_code": 302, "headers": {"Location": "https://other.test/"}},
                "redirects to https://other.test/",
                id="resource-redirects",
            ),
            pytest.param(
                RESOURCE_URL,
                {"status_code": 404},
                "status 404",
                id="resource-not-found",
            ),
            pytest.param(
                RESOURCE_URL,
                {"text": "<!doctype html>"},
                "not JSON",
                id="resource-is-a-web-page",
            ),
            pytest.param(
                RESOURCE_URL,
                {"json": [RESOURCE]},
                "not a JSON object",
                id="resource-is-a-list",
            ),
            pytest.param(
                RESOURCE_URL,
                {"exc": requests.ConnectTimeout("timed out")},
                "timed out",
                id="resource-unreachable",
            ),
            pytest.param(
                RESOURCE_URL,
                {"json": {**RESOURCE, "resource": "https://victim.example.com/api"}},
                "it describes 'https://victim.example.com/api'",
                id="another-resource",
            ),
            pytest.param(
                RESOURCE_URL,
                {"json": {"authorization_servers": [ISSUER]}},
                "it describes None",
                id="no-resource",
            ),
            pytest.param(
                RESOURCE_URL,
                {"json": {**RESOURCE, "authorization_servers": []}},
                "names no identity provider",
                id="no-issuer",
            ),
            pytest.param(
                RESOURCE_URL,
                {
                    "json": {
                        **RESOURCE,
                        "authorization_servers": ["http://identity.example.com/"],
                    },
                },
                "identity provider, 'http://identity.example.com/'",
                id="insecure-issuer",
            ),
            pytest.param(
                RESOURCE_URL,
                {"json": {**RESOURCE, "authorization_servers": [{}]}},
                "identity provider, {}",
                id="malformed-issuer",
            ),
            pytest.param(
                RESOURCE_URL,
                {
                    "json": {
                        **RESOURCE,
                        "authorization_servers": ["https://localhost/"],
                    },
                },
                "identity provider, 'https://localhost/'",
                id="local-issuer",
            ),
            pytest.param(
                ISSUER_URL,
                {
                    "json": {
                        **ISSUER_METADATA,
                        "token_endpoint": "http://localhost:8080/token",
                    },
                },
                "token endpoint, 'http://localhost:8080/token'",
                id="local-token-endpoint",
            ),
            pytest.param(
                RESOURCE_URL,
                {"status_code": 302, "headers": {"Location": "https://a.test/\x1b[2J"}},
                "redirects to https://a.test/\\x1b[2J",
                id="control-characters",
            ),
            pytest.param(
                ISSUER_URL,
                {"status_code": 301, "headers": {"Location": "https://other.test/"}},
                "redirects to https://other.test/",
                id="issuer-redirects",
            ),
            pytest.param(
                ISSUER_URL,
                {"json": {**ISSUER_METADATA, "issuer": "https://other.test/"}},
                "it describes 'https://other.test/'",
                id="another-issuer",
            ),
            pytest.param(
                ISSUER_URL,
                {"json": {"issuer": ISSUER}},
                "token endpoint, None",
                id="no-token-endpoint",
            ),
            pytest.param(
                ISSUER_URL,
                {"json": {**ISSUER_METADATA, "token_endpoint": "http://other.test/t"}},
                "token endpoint, 'http://other.test/t'",
                id="insecure-token-endpoint",
            ),
        ),
    )
    def test_failure_does_not_send_the_secret(
        self,
        service: CloudAuthService,
        cloud: requests_mock_module.Mocker,
        url: str,
        response: dict[str, t.Any],
        message: str,
    ) -> None:
        cloud.get(url, **response)
        with pytest.raises(CloudDiscoveryError) as exc_info:
            service.require_credentials()
        assert message in str(exc_info.value)
        assert "No token or secret was sent" in str(exc_info.value)
        assert not token_requests(cloud)
        assert {request.hostname for request in cloud.request_history} <= {
            "cloud.example.com",
            "identity.example.com",
        }

    def test_allows_http_for_localhost(
        self,
        service: CloudAuthService,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        api_url = "http://localhost:8080/api"
        monkeypatch.setenv("MELTANO_CLOUD_API_URL", api_url)
        with requests_mock_module.Mocker() as cloud:
            cloud.get(
                "http://localhost:8080/.well-known/oauth-protected-resource/api",
                json={**RESOURCE, "resource": api_url},
            )
            token_url = "http://127.0.0.1:9000/token"
            cloud.get(
                ISSUER_URL,
                json={**ISSUER_METADATA, "token_endpoint": token_url},
            )
            cloud.post(token_url, json=TOKEN)
            assert service.require_credentials().api_url == api_url


class TestSessionReuse:
    def test_reuses_a_stored_session(
        self,
        service: CloudAuthService,
        cloud: requests_mock_module.Mocker,
    ) -> None:
        service.store.set(stored_session())
        assert service.require_credentials().access_token == "stored-token"
        assert not cloud.called

    @pytest.mark.parametrize(
        "changes",
        (
            pytest.param({"client_id": "another-client"}, id="another-client"),
            pytest.param(
                {"api_url": "https://other.example.com/api"},
                id="another-deployment",
            ),
            pytest.param(
                {"client_id": None, "api_url": None, "refresh_token": "rt"},
                id="browser-session",
            ),
        ),
    )
    def test_does_not_use_or_replace_another_session(
        self,
        service: CloudAuthService,
        cloud: requests_mock_module.Mocker,
        changes: dict[str, t.Any],
    ) -> None:
        stored = stored_session(**changes)
        service.store.set(stored)
        assert service.require_credentials().access_token == "new-token"
        assert len(token_requests(cloud)) == 1
        assert CloudAuthService().store.get() == stored

    def test_renews_an_expired_stored_session(
        self,
        service: CloudAuthService,
        cloud: requests_mock_module.Mocker,
    ) -> None:
        service.store.set(
            stored_session(expires_at=datetime.now(tz=tz.utc) - timedelta(hours=1)),
        )
        credentials = service.require_credentials()
        assert credentials.access_token == "new-token"
        assert len(token_requests(cloud)) == 1
        assert CloudAuthService().store.get() == credentials

    def test_requests_one_token_for_each_process(
        self,
        cloud: requests_mock_module.Mocker,
        credentials_path: Path,
    ) -> None:
        first = CloudAuthService().require_credentials()
        assert CloudAuthService().require_credentials() is first
        assert len(token_requests(cloud)) == 1
        assert not credentials_path.exists()

    # Both are within the leeway, so the token is already due for renewal.
    @pytest.mark.parametrize("expires_in", (0, 1))
    def test_requests_another_token_when_the_first_expires(
        self,
        cloud: requests_mock_module.Mocker,
        expires_in: int,
    ) -> None:
        cloud.post(TOKEN_URL, json={**TOKEN, "expires_in": expires_in})
        CloudAuthService().require_credentials()
        CloudAuthService().require_credentials()
        assert len(token_requests(cloud)) == 2

    def test_stored_session_works_without_the_variables(
        self,
        service: CloudAuthService,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        service.store.set(stored_session())
        monkeypatch.delenv("MELTANO_CLOUD_CLIENT_ID")
        monkeypatch.delenv("MELTANO_CLOUD_CLIENT_SECRET")
        assert service.get_credentials() == stored_session(
            expires_at=service.store.get().expires_at,
        )

        # It is not sent to a deployment that it was not issued for.
        monkeypatch.setenv("MELTANO_CLOUD_API_URL", "https://other.example.com/api")
        assert service.get_credentials() is None


class TestCommands:
    def test_login(
        self,
        cli_runner: CliRunner,
        cloud: requests_mock_module.Mocker,
        credentials_path: Path,
    ) -> None:
        with mock.patch("webbrowser.open_new_tab") as open_tab:
            result = cli_runner.invoke(cli, ("cloud", "auth", "login"))

        assert result.exit_code == 0, result.output
        assert f"Successfully logged in to Meltano Cloud as API client {CLIENT_ID}" in (
            result.stdout
        )
        open_tab.assert_not_called()

        stored = credentials_path.read_text()
        assert json.loads(stored)["access_token"] == "new-token"
        assert CLIENT_SECRET not in stored + result.output

        result = cli_runner.invoke(cli, ("cloud", "auth", "login"))
        assert f"Already logged in to Meltano Cloud as API client {CLIENT_ID}" in (
            result.stdout
        )
        assert len(token_requests(cloud)) == 1

        # This checks the secret again, rather than reusing the session.
        result = cli_runner.invoke(cli, ("cloud", "auth", "login", "--force"))
        assert result.exit_code == 0, result.output
        assert len(token_requests(cloud)) == 2

    @pytest.mark.parametrize("command", ("login", "status"))
    def test_incomplete_client(
        self,
        cli_runner: CliRunner,
        monkeypatch: pytest.MonkeyPatch,
        command: str,
    ) -> None:
        monkeypatch.delenv("MELTANO_CLOUD_CLIENT_SECRET")
        result = cli_runner.invoke(cli, ("cloud", "auth", command))
        assert result.exit_code == 1
        assert isinstance(result.exception, CloudApiClientIncompleteError)

    @pytest.mark.parametrize("stored", (True, False))
    def test_status(
        self,
        cli_runner: CliRunner,
        cloud: requests_mock_module.Mocker,
        credentials_path: Path,
        stored: bool,  # noqa: FBT001
    ) -> None:
        if stored:
            CredentialsStore(credentials_path).set(stored_session())

        # The user info endpoint is not mocked, so calling it would fail.
        result = cli_runner.invoke(cli, ("cloud", "auth", "status"))

        assert result.exit_code == 0, result.output
        assert f"Logged in to Meltano Cloud as API client {CLIENT_ID}." in result.stdout
        assert ("not stored" in result.stdout) is not stored
        assert (str(credentials_path) in result.stdout) is stored
        assert cloud.called is not stored

    def test_status_offline(
        self,
        cli_runner: CliRunner,
        cloud: requests_mock_module.Mocker,
    ) -> None:
        result = cli_runner.invoke(cli, ("cloud", "auth", "status", "--offline"))
        assert result.exit_code == 1
        assert not cloud.called

    def test_logout(
        self,
        cli_runner: CliRunner,
        cloud: requests_mock_module.Mocker,
        credentials_path: Path,
    ) -> None:
        CredentialsStore(credentials_path).set(stored_session())
        result = cli_runner.invoke(cli, ("cloud", "auth", "logout"))

        assert result.exit_code == 0, result.output
        assert "Successfully logged out" in result.stdout
        assert "will still authenticate" in result.stderr
        assert not credentials_path.exists()
        assert not cloud.called

    def test_logout_with_an_incomplete_client(
        self,
        cli_runner: CliRunner,
        monkeypatch: pytest.MonkeyPatch,
        credentials_path: Path,
    ) -> None:
        monkeypatch.delenv("MELTANO_CLOUD_CLIENT_ID")
        CredentialsStore(credentials_path).set(stored_session())
        result = cli_runner.invoke(cli, ("cloud", "auth", "logout"))
        assert result.exit_code == 0, result.output
        assert not credentials_path.exists()

    def test_pipelines_list_without_logging_in(
        self,
        cli_runner: CliRunner,
        cloud: requests_mock_module.Mocker,
        credentials_path: Path,
    ) -> None:
        workspace_id = "e8e23b01-1eca-4021-a054-dc653756b4cd"
        cloud.get(
            f"{API_URL}/workspaces/{workspace_id}/pipelines",
            request_headers={"Authorization": "Bearer new-token"},
            json={
                "_embedded": {"pipelines": [{"id": "1", "name": "orders"}]},
                "page": {"totalElements": 1, "totalPages": 1},
            },
        )
        command = ("cloud", "pipelines", "list", "--workspace", workspace_id)
        result = cli_runner.invoke(cli, command)

        assert result.exit_code == 0, result.output
        assert "orders" in result.stdout
        assert not credentials_path.exists()

        # A client can be deleted while its token has yet to expire.
        cloud.get(f"{API_URL}/workspaces/{workspace_id}/pipelines", status_code=401)
        result = cli_runner.invoke(cli, command)
        assert isinstance(result.exception, CloudApiClientRejectedError)


class TestHub:
    def test_uses_the_api_client(
        self,
        cloud: requests_mock_module.Mocker,
    ) -> None:
        credentials = hub_cloud_credentials()
        assert credentials is not None
        assert credentials.access_token == "new-token"
        assert len(token_requests(cloud)) == 1

    def test_unusable_api_client_does_not_stop_other_commands(
        self,
        cloud: requests_mock_module.Mocker,
    ) -> None:
        cloud.post(TOKEN_URL, status_code=401)
        with mock.patch("meltano.core.hub.client.logger") as logger:
            assert hub_cloud_credentials() is None
        logger.warning.assert_called_once()
        assert CLIENT_SECRET not in str(logger.warning.call_args)
