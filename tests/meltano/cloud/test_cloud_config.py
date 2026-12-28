from __future__ import annotations

import typing as t

import pytest

from meltano.core.cloud.config import CloudAuthConfig, cloud_api_url
from meltano.core.cloud.error import CloudApiUrlError

if t.TYPE_CHECKING:
    from pathlib import Path


class TestCloudAuthConfig:
    def test_defaults(self) -> None:
        config = CloudAuthConfig.from_env(data={})
        assert config.domain
        assert config.client_id
        assert config.audience
        assert config.scope == "openid profile email offline_access"
        assert config.callback_path == "/callback"
        # Both are registered as callback URLs, so the second is a real fallback.
        assert config.callback_ports == (9999, 9998)

    def test_urls(self) -> None:
        config = CloudAuthConfig(domain="example.auth0.com")
        assert config.authorize_url == "https://link.meltano.com/login"
        assert config.token_url == "https://example.auth0.com/oauth/token"
        assert config.revoke_url == "https://example.auth0.com/oauth/revoke"
        assert config.user_info_url == "https://example.auth0.com/userinfo"
        assert config.logout_url == "https://link.meltano.com/logout"

    def test_credentials_path_from_env(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        path = tmp_path / "creds.json"
        monkeypatch.setenv("MELTANO_CLOUD_CREDENTIALS_PATH", str(path))
        assert CloudAuthConfig.from_env(data={}).credentials_path == path.resolve()

    def test_only_the_credentials_path_is_configurable(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # Every other value describes the identity provider Meltano Cloud
        # runs, so pointing the CLI elsewhere only makes a login that cannot
        # succeed.
        monkeypatch.setenv("MELTANO_CLOUD_AUTH_DOMAIN", "elsewhere.auth0.com")
        monkeypatch.setenv("MELTANO_CLOUD_AUTH_CALLBACK_PORTS", "9100")
        config = CloudAuthConfig.from_env(data={"client_id": "someone-else"})
        assert config.domain != "elsewhere.auth0.com"
        assert config.callback_ports != (9100,)
        assert config.client_id != "someone-else"


class TestCloudApiUrl:
    def test_default(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("MELTANO_CLOUD_API_URL", raising=False)
        assert cloud_api_url() == "https://app.meltano.com/api"

    @pytest.mark.parametrize(
        ("url", "expected"),
        (
            ("https://cloud.example.com/api", "https://cloud.example.com/api"),
            ("https://cloud.example.com/api/", "https://cloud.example.com/api"),
            ("http://localhost:8080/api", "http://localhost:8080/api"),
        ),
    )
    def test_override(
        self,
        monkeypatch: pytest.MonkeyPatch,
        url: str,
        expected: str,
    ) -> None:
        monkeypatch.setenv("MELTANO_CLOUD_API_URL", url)
        assert cloud_api_url() == expected
        # The API is told apart by its address, but the login is not.
        assert CloudAuthConfig.from_env(data={}).audience == (
            "https://app.meltano.com/api"
        )

    @pytest.mark.parametrize(
        "url",
        (
            pytest.param("http://cloud.example.com/api", id="not-https"),
            pytest.param("cloud.example.com/api", id="no-scheme"),
            pytest.param("https://", id="no-host"),
            pytest.param("https://cloud.example.com/api?a=b", id="query"),
            pytest.param("https://cloud.example.com/api#a", id="fragment"),
            pytest.param("https://[cloud.example.com/api", id="unmatched-bracket"),
            pytest.param("https://cloud.example.com:port/api", id="invalid-port"),
        ),
    )
    def test_rejects_an_unusable_url(
        self,
        monkeypatch: pytest.MonkeyPatch,
        url: str,
    ) -> None:
        monkeypatch.setenv("MELTANO_CLOUD_API_URL", url)
        with pytest.raises(CloudApiUrlError, match="MELTANO_CLOUD_API_URL"):
            cloud_api_url()
