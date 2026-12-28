from __future__ import annotations

import logging
import sys
import typing as t
from http import HTTPStatus
from pathlib import Path
from unittest import mock

import click
import pytest
import requests.exceptions
import urllib3.exceptions
from requests import Response
from requests.adapters import BaseAdapter

from meltano.cli import cli
from meltano.cli.hub import hub
from meltano.core.cloud.config import CLOUD_API_ROOT
from meltano.core.cloud.credentials import Credentials
from meltano.core.hub.client import (
    HubAuthenticationRequiredError,
    HubConnectionError,
    HubPluginTypeNotFoundError,
    HubPluginVariantNotFoundError,
    MeltanoHubService,
    _connection_cause,
    _index_cache_path,
)
from meltano.core.plugin.base import PluginType, Variant
from meltano.core.plugin.error import PluginNotFoundError
from meltano.core.user_config import UserConfigReadError

if sys.version_info >= (3, 12):
    from typing import override  # noqa: ICN003
else:
    from typing_extensions import override

if t.TYPE_CHECKING:
    from collections import Counter

    from meltano.core.project import Project


@pytest.fixture
def _restore_hub_session_headers() -> t.Iterator[None]:
    """Stop Hub session headers from leaking between tests.

    `MeltanoHubService.session` is a class attribute, so a header that one test
    sets stays visible to every test that runs after it.

    Yields:
        None.
    """
    original = dict(MeltanoHubService.session.headers)
    MeltanoHubService.session.headers.pop("Authorization", None)
    yield
    MeltanoHubService.session.headers.clear()
    MeltanoHubService.session.headers.update(original)


def _stub_cloud_credentials(
    monkeypatch: pytest.MonkeyPatch,
    credentials: Credentials | None,
) -> None:
    """Pretend the user does or does not have a Meltano Cloud session.

    Args:
        monkeypatch: The pytest monkeypatch fixture.
        credentials: The session to report, or `None` when logged out.
    """
    monkeypatch.setattr(
        MeltanoHubService,
        "cloud_credentials",
        staticmethod(lambda: credentials),
    )


def _stub_hub_status(
    monkeypatch: pytest.MonkeyPatch,
    status_code: HTTPStatus,
    body: bytes = b"{}",
) -> None:
    """Make every Hub request answer with the given status.

    Args:
        monkeypatch: The pytest monkeypatch fixture.
        status_code: The status to answer with.
        body: The response body to answer with.
    """

    def _send(*args: t.Any, **kwargs: t.Any) -> Response:  # noqa: ARG001
        response = Response()
        response.status_code = status_code
        response._content = body
        return response

    monkeypatch.setattr(MeltanoHubService.session, "send", _send)


def _connection_error(reason: Exception) -> requests.exceptions.ConnectionError:
    """Wrap a urllib3 reason the way `requests` does."""
    return requests.exceptions.ConnectionError(mock.Mock(reason=reason))


class TestConnectionCause:
    def test_reads_the_error_urllib3_chained(self) -> None:
        reason = urllib3.exceptions.NewConnectionError(mock.Mock(), "unused")
        reason.__cause__ = ConnectionRefusedError(111, "Connection refused")
        assert _connection_cause(_connection_error(reason)) == (
            "[Errno 111] Connection refused"
        )

    def test_falls_back_to_the_reason_itself(self) -> None:
        # A TLS failure chains nothing, so its own message is the cause.
        reason = urllib3.exceptions.SSLError("certificate verify failed")
        assert _connection_cause(_connection_error(reason)) == (
            "certificate verify failed"
        )

    def test_no_cause_recorded(self) -> None:
        assert _connection_cause(requests.exceptions.ConnectionError()) is None


class TestMeltanoHubService:
    def test_find_definition_specified_variant(
        self,
        project: Project,
        hub_request_counter: Counter,
    ) -> None:
        definition = project.hub_service.find_definition(
            PluginType.EXTRACTORS,
            "tap-mock",
            variant_name="meltano",
        )
        assert definition.name == "tap-mock"
        assert definition.variants[0].name == "meltano"

        assert hub_request_counter["/extractors/index"] == 1
        assert hub_request_counter["/extractors/tap-mock--meltano"] == 1

    def test_find_definition_default_variant(
        self,
        project: Project,
        hub_request_counter: Counter,
    ) -> None:
        definition = project.hub_service.find_definition(
            PluginType.EXTRACTORS,
            "tap-mock",
        )
        assert definition.name == "tap-mock"
        assert definition.variants[0].name == "meltano"

        assert hub_request_counter["/extractors/index"] == 1
        assert hub_request_counter["/extractors/tap-mock--meltano"] == 1

    def test_find_definition_original_variant(
        self,
        project: Project,
        hub_request_counter: Counter,
    ) -> None:
        definition = project.hub_service.find_definition(
            PluginType.EXTRACTORS,
            "tap-mock",
            variant_name=Variant.ORIGINAL_NAME,
        )
        assert definition.name == "tap-mock"
        assert definition.variants[0].name == "meltano"

        assert hub_request_counter["/extractors/index"] == 1
        assert hub_request_counter["/extractors/tap-mock--meltano"] == 1

    @pytest.mark.parametrize(("refresh", "requests"), ((True, 2), (False, 1)))
    def test_find_definition_reuses_a_cached_definition(
        self,
        project: Project,
        hub_request_counter: Counter,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        *,
        refresh: bool,
        requests: int,
    ) -> None:
        monkeypatch.setattr("meltano.core.hub.client.index_cache_dir", lambda: tmp_path)
        for _ in range(2):
            project.hub_service.find_definition(
                PluginType.EXTRACTORS,
                "tap-mock",
                refresh=refresh,
            )

        assert hub_request_counter["/extractors/index"] == requests
        assert hub_request_counter["/extractors/tap-mock--meltano"] == requests

    def test_a_cache_that_cannot_be_written_does_not_fail_the_fetch(
        self,
        project: Project,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # A file where the cache folder belongs stops the folder being made.
        blocker = tmp_path / "blocker"
        blocker.touch()
        monkeypatch.setattr(
            "meltano.core.hub.client.index_cache_dir",
            lambda: blocker / "hub",
        )

        definition = project.hub_service.find_definition(
            PluginType.EXTRACTORS,
            "tap-mock",
        )

        assert definition.name == "tap-mock"

    def test_a_cache_that_cannot_be_read_does_not_fail_the_listing(
        self,
        project: Project,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr("meltano.core.hub.client.index_cache_dir", lambda: tmp_path)
        # A folder where the cache file belongs exists, but cannot be read.
        _index_cache_path(
            project.hub_service.plugin_type_endpoint(PluginType.EXTRACTORS),
        ).mkdir()

        plugins = project.hub_service.get_plugins_of_type(
            PluginType.EXTRACTORS,
            refresh=False,
        )

        assert "tap-mock" in plugins

    @pytest.mark.parametrize(
        ("refresh", "level"),
        ((True, logging.INFO), (False, logging.DEBUG)),
    )
    def test_a_background_fetch_is_logged_quietly(
        self,
        project: Project,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        *,
        refresh: bool,
        level: int,
    ) -> None:
        monkeypatch.setattr("meltano.core.hub.client.index_cache_dir", lambda: tmp_path)
        with mock.patch("meltano.core.hub.client.logger") as logger:
            project.hub_service.find_definition(
                PluginType.EXTRACTORS,
                "tap-mock",
                refresh=refresh,
            )

        assert logger.log.call_args.args[0] == level

    def test_definition_not_found(
        self,
        project: Project,
        hub_request_counter: Counter,
    ) -> None:
        with pytest.raises(PluginNotFoundError):
            project.hub_service.find_definition(PluginType.EXTRACTORS, "tap-not-found")

        assert hub_request_counter["/extractors/index"] == 1
        assert len(hub_request_counter) == 1

    def test_variant_not_found(
        self,
        project: Project,
        hub_request_counter: Counter,
    ) -> None:
        with pytest.raises(HubPluginVariantNotFoundError):
            project.hub_service.find_definition(
                PluginType.EXTRACTORS,
                "tap-mock",
                "not-found",
            )

        assert hub_request_counter["/extractors/index"] == 1
        assert len(hub_request_counter) == 1

    def test_get_plugins_of_type(
        self,
        project: Project,
        hub_request_counter: Counter,
    ) -> None:
        extractors = project.hub_service.get_plugins_of_type(PluginType.EXTRACTORS)
        assert len(extractors) == 9
        assert len(extractors["tap-mock"].variants) == 2
        assert extractors["tap-mock"].variant_labels == [
            "meltano (default)",
            "singer-io",
        ]
        assert hub_request_counter["/extractors/index"] == 1

    def test_hub_auth(self, project) -> None:
        project.settings.set("hub_url_auth", "Bearer s3cr3t")
        assert project.hub_service.session.headers["Authorization"] == "Bearer s3cr3t"

    @pytest.mark.usefixtures("_restore_hub_session_headers")
    def test_hub_auth_from_cloud_session(self, project: Project, monkeypatch) -> None:
        project.settings.unset("hub_url_auth")
        _stub_cloud_credentials(monkeypatch, Credentials(access_token="s3cr3t"))
        service = MeltanoHubService(project)
        assert service.session.headers["Authorization"] == "Bearer s3cr3t"

    @pytest.mark.usefixtures("_restore_hub_session_headers")
    def test_hub_auth_setting_wins_over_cloud_session(
        self,
        project: Project,
        monkeypatch,
    ) -> None:
        project.settings.set("hub_url_auth", "Bearer from-setting")
        _stub_cloud_credentials(monkeypatch, Credentials(access_token="from-cloud"))
        service = MeltanoHubService(project)
        assert service.session.headers["Authorization"] == "Bearer from-setting"

    @pytest.mark.usefixtures("_restore_hub_session_headers")
    def test_hub_auth_absent_when_logged_out(
        self,
        project: Project,
        monkeypatch,
    ) -> None:
        project.settings.unset("hub_url_auth")
        _stub_cloud_credentials(monkeypatch, None)
        service = MeltanoHubService(project)
        assert "Authorization" not in service.session.headers

    @pytest.mark.usefixtures("_restore_hub_session_headers")
    def test_logged_out_user_is_told_about_cloud(
        self,
        project: Project,
        monkeypatch,
        capsys,
    ) -> None:
        project.settings.unset("hub_url_auth")
        _stub_cloud_credentials(monkeypatch, None)
        with click.Context(cli):
            MeltanoHubService(project)
            assert "meltano cloud auth login" not in capsys.readouterr().err
        assert "meltano cloud auth login" in capsys.readouterr().err

    @pytest.mark.usefixtures("_restore_hub_session_headers")
    def test_failed_command_is_not_told_about_cloud(
        self,
        project: Project,
        monkeypatch,
        capsys,
    ) -> None:
        project.settings.unset("hub_url_auth")
        _stub_cloud_credentials(monkeypatch, None)
        error = PluginNotFoundError("tap-x")
        with pytest.raises(PluginNotFoundError), click.Context(cli):  # noqa: PT012
            MeltanoHubService(project)
            raise error
        assert "meltano cloud auth login" not in capsys.readouterr().err

    @pytest.mark.usefixtures("_restore_hub_session_headers")
    def test_logged_in_user_is_not_told_about_cloud(
        self,
        project: Project,
        monkeypatch,
        capsys,
    ) -> None:
        project.settings.unset("hub_url_auth")
        _stub_cloud_credentials(monkeypatch, Credentials(access_token="s3cr3t"))
        with click.Context(cli):
            MeltanoHubService(project)
        assert "meltano cloud auth login" not in capsys.readouterr().err

    @pytest.mark.usefixtures("_restore_hub_session_headers")
    @pytest.mark.parametrize(
        ("setting", "value"),
        (
            ("hub_url", "http://localhost:4000"),
            ("hub_api_root", "https://mysite.com/my-plugins"),
            ("hub_url_auth", "Bearer s3cr3t"),
        ),
    )
    def test_own_hub_is_not_told_about_cloud(
        self,
        project: Project,
        monkeypatch,
        capsys,
        setting: str,
        value: str,
    ) -> None:
        project.settings.unset("hub_url_auth")
        project.settings.set(setting, value)
        _stub_cloud_credentials(monkeypatch, None)
        with click.Context(cli):
            MeltanoHubService(project)
        project.settings.unset(setting)
        assert "meltano cloud auth login" not in capsys.readouterr().err

    @pytest.mark.usefixtures("_restore_hub_session_headers")
    def test_hub_api_url_default(self, project: Project, monkeypatch) -> None:
        project.settings.unset("hub_url_auth")
        _stub_cloud_credentials(monkeypatch, None)
        service = MeltanoHubService(project)
        assert service.hub_api_url == "https://hub.meltano.com/meltano/api/v1"

    @pytest.mark.usefixtures("_restore_hub_session_headers")
    def test_hub_api_url_is_cloud_when_logged_in(
        self,
        project: Project,
        monkeypatch,
    ) -> None:
        project.settings.unset("hub_url_auth")
        _stub_cloud_credentials(monkeypatch, Credentials(access_token="s3cr3t"))
        service = MeltanoHubService(project)
        assert service.hub_api_url == CLOUD_API_ROOT

    @pytest.mark.usefixtures("_restore_hub_session_headers")
    def test_hub_api_url_follows_the_cloud_api_url(
        self,
        project: Project,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # The session belongs to that deployment, so no other may receive it.
        project.settings.unset("hub_url_auth")
        monkeypatch.setenv("MELTANO_CLOUD_API_URL", "https://cloud.example.com/api")
        _stub_cloud_credentials(monkeypatch, Credentials(access_token="s3cr3t"))
        service = MeltanoHubService(project)
        assert service.hub_api_url == "https://cloud.example.com/api"

    @pytest.mark.usefixtures("_restore_hub_session_headers")
    def test_configured_hub_url_wins_over_cloud(
        self,
        project: Project,
        monkeypatch,
    ) -> None:
        project.settings.unset("hub_url_auth")
        project.settings.set("hub_url", "http://localhost:4000")
        _stub_cloud_credentials(monkeypatch, Credentials(access_token="s3cr3t"))
        service = MeltanoHubService(project)
        assert service.hub_api_url == "http://localhost:4000/meltano/api/v1"
        assert "Authorization" not in service.session.headers
        project.settings.unset("hub_url")

    @pytest.mark.usefixtures("_restore_hub_session_headers")
    def test_hub_api_root_wins_over_cloud(
        self,
        project: Project,
        monkeypatch,
    ) -> None:
        project.settings.unset("hub_url_auth")
        project.settings.set("hub_api_root", "https://mysite.com/my-plugins")
        _stub_cloud_credentials(monkeypatch, Credentials(access_token="s3cr3t"))
        service = MeltanoHubService(project)
        assert service.hub_api_url == "https://mysite.com/my-plugins"
        assert "Authorization" not in service.session.headers
        project.settings.unset("hub_api_root")

    @pytest.mark.usefixtures("_restore_hub_session_headers")
    def test_hub_auth_setting_keeps_the_default_hub(
        self,
        project: Project,
        monkeypatch,
    ) -> None:
        project.settings.set("hub_url_auth", "Bearer from-setting")
        _stub_cloud_credentials(monkeypatch, Credentials(access_token="from-cloud"))
        service = MeltanoHubService(project)
        assert service.hub_api_url == "https://hub.meltano.com/meltano/api/v1"

    def test_unreadable_user_config_is_treated_as_logged_out(
        self,
        monkeypatch,
    ) -> None:
        monkeypatch.setattr(
            "meltano.core.cloud.auth.CloudAuthService",
            mock.Mock(
                side_effect=UserConfigReadError(Path("config.yml"), ValueError()),
            ),
        )
        assert MeltanoHubService.cloud_credentials() is None

    def test_unauthenticated_request_points_at_cloud_login(
        self,
        project: Project,
        monkeypatch,
    ) -> None:
        project.settings.unset("hub_url_auth")
        _stub_cloud_credentials(monkeypatch, None)
        _stub_hub_status(monkeypatch, HTTPStatus.UNAUTHORIZED)

        with pytest.raises(
            HubAuthenticationRequiredError,
            match=r"meltano cloud auth login",
        ):
            project.hub_service.get_plugins_of_type(PluginType.EXTRACTORS)

    def test_rejection_detail_from_hub_is_surfaced(
        self,
        project: Project,
        monkeypatch,
    ) -> None:
        project.settings.unset("hub_url_auth")
        _stub_cloud_credentials(monkeypatch, None)
        _stub_hub_status(
            monkeypatch,
            HTTPStatus.UNAUTHORIZED,
            b'{"message": "Meltano Hub requires a Meltano Cloud account."}',
        )

        with pytest.raises(
            HubAuthenticationRequiredError,
            match=r"requires a Meltano Cloud account\. Run ",
        ):
            project.hub_service.get_plugins_of_type(PluginType.EXTRACTORS)

    @pytest.mark.parametrize(
        "body",
        (
            pytest.param(b"<html>gateway</html>", id="not-json"),
            pytest.param(b"{}", id="no-message"),
            pytest.param(b'{"message": ""}', id="empty"),
        ),
    )
    def test_unhelpful_rejection_bodies_fall_back(
        self,
        project: Project,
        monkeypatch,
        body: bytes,
    ) -> None:
        project.settings.unset("hub_url_auth")
        _stub_cloud_credentials(monkeypatch, None)
        _stub_hub_status(monkeypatch, HTTPStatus.UNAUTHORIZED, body)

        with pytest.raises(
            HubAuthenticationRequiredError,
            match=r"Meltano Hub requires authentication",
        ):
            project.hub_service.get_plugins_of_type(PluginType.EXTRACTORS)

    @pytest.mark.usefixtures("_restore_hub_session_headers")
    def test_unauthenticated_request_with_hub_auth_reports_status(
        self,
        project: Project,
        monkeypatch,
    ) -> None:
        project.settings.set("hub_url_auth", "Bearer s3cr3t")
        _stub_hub_status(monkeypatch, HTTPStatus.UNAUTHORIZED)

        with pytest.raises(HubConnectionError, match=r"\(401\)"):
            project.hub_service.get_plugins_of_type(PluginType.EXTRACTORS)

    def test_server_error(self, project: Project) -> None:
        with pytest.raises(
            HubConnectionError,
            match=r"Internal Server Error \(500\): can not retrieve plugin",
        ):
            project.hub_service.find_definition(
                PluginType.EXTRACTORS,
                "this-returns-500",
            )

    def test_request_headers(self, project: Project) -> None:
        with mock.patch("click.get_current_context") as get_context:
            get_context.return_value = click.Context(
                hub,
                info_name="hub",
                parent=click.Context(cli, info_name="meltano"),
            )
            request = project.hub_service._build_request("GET", "https://example.com")
            assert request.headers["X-Meltano-Command"] == "meltano hub"

        with mock.patch("click.get_current_context") as get_context:
            get_context.return_value = None
            request = project.hub_service._build_request("GET", "https://example.com")
            assert "X-Meltano-Command" not in request.headers

    def test_custom_ca(self, project, monkeypatch) -> None:
        send_kwargs = {}

        class _Adapter(BaseAdapter):
            @override
            def send(
                self,
                request,
                *args,
                **kwargs,
            ):
                nonlocal send_kwargs
                send_kwargs = kwargs

                response = Response()
                response._content = b'{"name": "tap-mock", "namespace": "tap_mock"}'
                response.status_code = 200
                return response

        mock_url = "hub://meltano"
        hub = project.hub_service
        hub.session.mount(mock_url, _Adapter())

        monkeypatch.setenv("REQUESTS_CA_BUNDLE", "/path/to/ca.pem")
        hub._get(mock_url)
        assert send_kwargs["verify"] == "/path/to/ca.pem"

    def test_custom_proxy(self, project, monkeypatch) -> None:
        send_kwargs = {}

        class _Adapter(BaseAdapter):
            @override
            def send(
                self,
                request,
                *args,
                **kwargs,
            ):
                nonlocal send_kwargs
                send_kwargs = kwargs

                response = Response()
                response._content = b'{"name": "tap-mock", "namespace": "tap_mock"}'
                response.status_code = 200
                return response

        mock_url = "hub://meltano"
        hub = project.hub_service
        hub.session.mount(mock_url, _Adapter())

        monkeypatch.setenv("HTTPS_PROXY", "https://www.example.com:3128/")
        hub._get(mock_url)
        assert send_kwargs["proxies"] == {"https": "https://www.example.com:3128/"}

    def test_connection_error(self, project: Project) -> None:
        with (
            mock.patch.object(
                project.hub_service.session,
                "send",
                side_effect=requests.exceptions.ConnectionError,
            ),
            pytest.raises(
                HubConnectionError,
                match=r"Could not connect to Meltano Hub at http",
            ) as exc_info,
        ):
            project.hub_service._get(project.hub_service.hub_api_url)

        assert isinstance(exc_info.value.__cause__, requests.exceptions.ConnectionError)

    def test_connection_error_names_the_cause(self, project: Project) -> None:
        reason = urllib3.exceptions.NewConnectionError(mock.Mock(), "unused")
        reason.__cause__ = ConnectionRefusedError(111, "Connection refused")
        with (
            mock.patch.object(
                project.hub_service.session,
                "send",
                side_effect=_connection_error(reason),
            ),
            pytest.raises(HubConnectionError, match=r"Connection refused"),
        ):
            project.hub_service._get(project.hub_service.hub_api_url)

    def test_plugin_type_not_found_error(self, project: Project) -> None:
        mock_response = Response()
        mock_response.status_code = HTTPStatus.NOT_FOUND

        with (
            mock.patch.object(project.hub_service, "_get", return_value=mock_response),
            pytest.raises(
                HubPluginTypeNotFoundError,
                match="is not supported in Meltano Hub",
            ),
        ):
            project.hub_service.get_plugins_of_type(PluginType.EXTRACTORS)

    def test_plugin_type_auth_error(self, project: Project) -> None:
        mock_response = Response()
        mock_response.status_code = HTTPStatus.UNAUTHORIZED
        mock_response.reason = "Unauthorized"

        with (
            mock.patch.object(project.hub_service, "_get", return_value=mock_response),
            pytest.raises(
                HubConnectionError,
                match=r"Unauthorized \(401\): can not retrieve plugins of type",
            ),
        ):
            project.hub_service.get_plugins_of_type(PluginType.EXTRACTORS)

    def test_server_error_on_index(self, project: Project) -> None:
        mock_response = Response()
        mock_response.status_code = HTTPStatus.INTERNAL_SERVER_ERROR
        mock_response.reason = "Internal Server Error"

        with (
            mock.patch.object(project.hub_service, "_get", return_value=mock_response),
            pytest.raises(HubConnectionError, match=r"Internal Server Error \(500\)"),
        ):
            project.hub_service.get_plugins_of_type(PluginType.EXTRACTORS)


@pytest.mark.usefixtures("_restore_hub_session_headers")
class TestMeltanoHubServiceWithoutProject:
    @pytest.fixture(autouse=True)
    def _clear_hub_env(self, monkeypatch: pytest.MonkeyPatch) -> None:
        for name in ("MELTANO_HUB_URL", "MELTANO_HUB_API_ROOT", "MELTANO_HUB_URL_AUTH"):
            monkeypatch.delenv(name, raising=False)

    @pytest.mark.parametrize(
        ("env", "hub_api_url"),
        (
            pytest.param({}, "https://hub.meltano.com/meltano/api/v1", id="default"),
            pytest.param(
                {"MELTANO_HUB_URL": "https://hub.example.com"},
                "https://hub.example.com/meltano/api/v1",
                id="hub-url",
            ),
            pytest.param(
                {"MELTANO_HUB_API_ROOT": "https://api.example.com"},
                "https://api.example.com",
                id="hub-api-root",
            ),
        ),
    )
    def test_hub_api_url_comes_from_the_environment(
        self,
        monkeypatch: pytest.MonkeyPatch,
        env: dict[str, str],
        hub_api_url: str,
    ) -> None:
        for name, value in env.items():
            monkeypatch.setenv(name, value)
        assert MeltanoHubService().hub_api_url == hub_api_url

    @pytest.mark.parametrize(
        ("env", "hub_api_url"),
        (
            pytest.param({}, CLOUD_API_ROOT, id="cloud"),
            pytest.param(
                {"MELTANO_HUB_URL": "https://hub.example.com"},
                "https://hub.example.com/meltano/api/v1",
                id="own-hub-wins",
            ),
        ),
    )
    def test_logged_in_user_reads_cloud_unless_a_hub_is_set(
        self,
        monkeypatch: pytest.MonkeyPatch,
        env: dict[str, str],
        hub_api_url: str,
    ) -> None:
        _stub_cloud_credentials(monkeypatch, Credentials(access_token="s3cr3t"))
        for name, value in env.items():
            monkeypatch.setenv(name, value)
        assert MeltanoHubService().hub_api_url == hub_api_url

    def test_hub_url_auth_comes_from_the_environment(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setenv("MELTANO_HUB_URL_AUTH", "Bearer s3cr3t")
        service = MeltanoHubService()

        assert service.session.headers["Authorization"] == "Bearer s3cr3t"
        assert "X-Project-ID" not in service.session.headers

    def test_project_id_of_an_earlier_service_is_not_sent(self) -> None:
        # The session is shared, so an earlier service for a project leaves its
        # project ID on it.
        MeltanoHubService.session.headers["X-Project-ID"] = "from-a-project"
        assert "X-Project-ID" not in MeltanoHubService().session.headers
