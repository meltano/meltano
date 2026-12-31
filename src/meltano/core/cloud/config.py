"""Configuration for authenticating with Meltano Cloud."""

from __future__ import annotations

import os
import typing as t
from dataclasses import KW_ONLY, dataclass, field, replace
from pathlib import Path
from urllib.parse import urljoin, urlparse

import platformdirs

from meltano.core.cloud.error import CloudApiUrlError
from meltano.core.user_config import get_user_config_service

if t.TYPE_CHECKING:
    from meltano.core.cloud.discovery import BrowserLogin

# The Meltano Cloud API. It serves an index of the plugins that Meltano
# supports, maintains and tests, and the login asks Auth0 for a token that this
# same API accepts, which is why the audience names it.
CLOUD_API_ROOT = "https://app.meltano.com/api"

# Points the CLI at another Meltano Cloud deployment, such as staging.
CLOUD_API_URL_ENV_VAR = "MELTANO_CLOUD_API_URL"

# The identity provider of the default deployment. Any other deployment names its
# own (see `meltano.core.cloud.discovery`), so none of these are configurable:
# pointing the CLI elsewhere only makes a login that cannot succeed.
AUTH_AUDIENCE = CLOUD_API_ROOT
AUTH_DOMAIN = "identity.matatika.com"
AUTH_CLIENT_ID = "OxWCH8ianlswOoKQ8i9X1cBg6cZ4NuwG"

# 'offline_access' is required for Auth0 to return a refresh token.
AUTH_SCOPES = ("openid", "profile", "email", "offline_access")

# Auth0 matches callback URLs exactly, so the login flow uses a fixed port
# rather than an ephemeral one. Both of these are registered for the Meltano
# CLI application; the second is tried when the first is already in use.
CALLBACK_HOST = "localhost"
CALLBACK_PORTS = (9999, 9998)
CALLBACK_PATH = "/callback"

# The user sees these two URLs in the browser, so they are links on a Meltano
# domain that redirect to the authorization and logout endpoints on the domain
# above. They carry no parameters.
LOGIN_LINK = "https://link.meltano.com/login"
LOGOUT_LINK = "https://link.meltano.com/logout"

# How long to wait for the user to complete the login flow in their browser.
LOGIN_TIMEOUT_SECONDS = 300.0

# How long to wait for Meltano Cloud or its identity provider to respond.
REQUEST_TIMEOUT_SECONDS = 30


def is_loopback_url(url: str) -> bool:
    """Whether a URL is for this machine.

    Args:
        url: The URL to check, which must be well formed.

    Returns:
        Whether the host is a loopback address.
    """
    return urlparse(url).hostname in {"localhost", "127.0.0.1", "::1"}


def is_secure_url(url: str) -> bool:
    """Whether a token or secret can safely be sent to a URL.

    Args:
        url: The URL to check.

    Returns:
        Whether the URL is well formed, uses HTTPS unless it is for this
        machine, and has no query or fragment.
    """
    try:
        parsed = urlparse(url)
        hostname = parsed.hostname
        _ = parsed.port  # Only validated when it is read.
    except ValueError:
        return False

    is_secure = parsed.scheme == "https" or (
        parsed.scheme == "http" and is_loopback_url(url)
    )
    return bool(hostname) and is_secure and "?" not in url and "#" not in url


def cloud_api_url() -> str:
    """Get the root URL of the Meltano Cloud API.

    The session token is sent to this address, so it is read from the process
    environment only. A project's `meltano.yml` or `.env` file, which someone
    else may have written, must not be able to choose where the token goes.

    Returns:
        The root URL, without a trailing slash.

    Raises:
        CloudApiUrlError: If the configured URL is malformed, or would not
            protect the token.
    """
    if not (url := os.environ.get(CLOUD_API_URL_ENV_VAR)):
        return CLOUD_API_ROOT

    # Paths are added to the end of the URL, so it cannot have a query or fragment.
    if not is_secure_url(url):
        raise CloudApiUrlError(CLOUD_API_URL_ENV_VAR, url)

    return url.rstrip("/")


@dataclass(slots=True)
class CloudAuthConfig:
    """Auth0 configuration for the Meltano Cloud login flow.

    Only the credentials path is resolved from the environment or the Meltano
    user configuration file. The rest describe the identity provider of the
    default deployment, unless they are replaced by `for_deployment`.
    """

    _: KW_ONLY
    domain: str = AUTH_DOMAIN
    client_id: str = AUTH_CLIENT_ID
    # Only set for a confidential client. A CLI is normally a public client,
    # which authenticates with PKCE alone and has no secret to keep.
    client_secret: str | None = None
    audience: str = AUTH_AUDIENCE
    scopes: tuple[str, ...] = AUTH_SCOPES
    callback_host: str = CALLBACK_HOST
    callback_ports: tuple[int, ...] = CALLBACK_PORTS
    callback_path: str = CALLBACK_PATH
    login_timeout_seconds: float = LOGIN_TIMEOUT_SECONDS
    credentials_path: Path = field(
        default_factory=lambda: (
            platformdirs.user_config_path("meltano") / "cloud" / "credentials.json"
        ),
    )
    # What another deployment said about its own identity provider.
    discovered: BrowserLogin | None = None

    @classmethod
    def from_env(cls, data: dict[str, t.Any] | None = None) -> CloudAuthConfig:
        """Create a configuration from the environment and user configuration.

        Args:
            data: The `cloud.auth` mapping from the user configuration file.
                Read from the user configuration file if not provided.

        Returns:
            The resolved configuration.
        """
        if data is None:
            cloud_config = get_user_config_service().config.cloud
            data = cloud_config.get("auth") or {}

        kwargs: dict[str, t.Any] = {}

        if path := os.environ.get("MELTANO_CLOUD_CREDENTIALS_PATH") or data.get(
            "credentials_path",
        ):
            kwargs["credentials_path"] = Path(path).expanduser().resolve()

        return cls(**kwargs)

    def for_deployment(self, discovered: BrowserLogin) -> CloudAuthConfig:
        """Create a configuration for a deployment other than the default.

        Args:
            discovered: What the deployment said about its identity provider.

        Returns:
            The configuration, which uses that identity provider only.
        """
        return replace(
            self,
            client_id=discovered.client_id,
            client_secret=None,
            audience=discovered.audience,
            discovered=discovered,
        )

    @property
    def base_url(self) -> str:
        """The base URL of the default deployment's Auth0 tenant."""
        return f"https://{self.domain}/"

    @property
    def authorize_url(self) -> str:
        """The Auth0 authorization endpoint."""
        return self.discovered.authorize_url if self.discovered else LOGIN_LINK

    @property
    def token_url(self) -> str:
        """The Auth0 token endpoint."""
        if self.discovered:
            return self.discovered.token_url
        return urljoin(self.base_url, "oauth/token")

    @property
    def revoke_url(self) -> str:
        """The Auth0 token revocation endpoint."""
        if self.discovered:
            return self.discovered.revoke_url
        return urljoin(self.base_url, "oauth/revoke")

    @property
    def user_info_url(self) -> str:
        """The Auth0 user info endpoint."""
        if self.discovered:
            return self.discovered.user_info_url
        return urljoin(self.base_url, "userinfo")

    @property
    def logout_url(self) -> str:
        """The Auth0 logout endpoint."""
        return self.discovered.logout_url if self.discovered else LOGOUT_LINK

    @property
    def scope(self) -> str:
        """The requested OAuth scopes, as a space-separated string."""
        return " ".join(self.scopes)
