"""Discovery of how to authenticate with a Meltano Cloud deployment.

Each Meltano Cloud deployment can have its own identity provider, so nothing
about it is assumed. The deployment names its identity provider and audience in
its protected resource metadata (RFC 9728), and the identity provider names its
endpoints in its own metadata. Both documents are read and checked before any
secret, token or user is sent to the identity provider.
"""

from __future__ import annotations

import typing as t
from dataclasses import dataclass
from http import HTTPStatus
from urllib.parse import urljoin, urlsplit, urlunsplit

import requests

from meltano.core.cloud.config import is_loopback_url, is_secure_url
from meltano.core.cloud.error import CloudDiscoveryError

PROTECTED_RESOURCE_PATH = "/.well-known/oauth-protected-resource"
OPENID_CONFIGURATION_PATH = "/.well-known/openid-configuration"

# The ID of the Meltano CLI's own application at the identity provider, which a
# browser login needs. RFC 9728 has no parameter for this, so Meltano Cloud adds
# one to its protected resource metadata.
CLI_CLIENT_ID_KEY = "meltano_cli_client_id"

# How long to wait for the deployment or its identity provider to respond.
REQUEST_TIMEOUT_SECONDS = 30


@dataclass(frozen=True, slots=True)
class TokenEndpoint:
    """Where to request a token for a deployment, and what to request."""

    token_url: str
    audience: str


@dataclass(frozen=True, slots=True)
class BrowserLogin(TokenEndpoint):
    """Everything a browser login to a deployment needs."""

    client_id: str
    authorize_url: str
    revoke_url: str
    user_info_url: str
    logout_url: str


class DiscoveryService:
    """Finds out how to authenticate with a deployment."""

    def __init__(self, api_url: str, session: requests.Session) -> None:
        """Create a new service.

        Args:
            api_url: The root URL of the deployment's API.
            session: The `requests` session to use.
        """
        self.api_url = api_url
        self.session = session

    def discover(self) -> TokenEndpoint:
        """Find where the deployment's access tokens come from.

        Returns:
            The token endpoint, and the audience to request.

        Raises:
            CloudDiscoveryError: If any part could not be found, or would not
                protect what is sent to it.
        """
        resource = self._get_resource()
        url, _, metadata = self._get_issuer(resource)
        return TokenEndpoint(
            token_url=self._endpoint(url, metadata, "token"),
            audience=resource["resource"],
        )

    def discover_browser_login(self) -> BrowserLogin:
        """Find how to log in to the deployment with a browser.

        Returns:
            The endpoints, the audience to request, and the CLI's client ID.

        Raises:
            CloudDiscoveryError: If any part could not be found, or would not
                protect what is sent to it.
        """
        resource = self._get_resource()
        client_id = resource.get(CLI_CLIENT_ID_KEY)
        if not isinstance(client_id, str) or not client_id:
            raise CloudDiscoveryError(
                self._protected_resource_url(),
                f"it has no '{CLI_CLIENT_ID_KEY}', which a browser login needs",
            )

        url, issuer, metadata = self._get_issuer(resource)
        return BrowserLogin(
            token_url=self._endpoint(url, metadata, "token"),
            audience=resource["resource"],
            client_id=client_id,
            authorize_url=self._endpoint(url, metadata, "authorization"),
            revoke_url=self._endpoint(url, metadata, "revocation"),
            user_info_url=self._endpoint(url, metadata, "userinfo"),
            # Auth0 does not always publish a logout endpoint, but always has this.
            logout_url=urljoin(issuer.rstrip("/") + "/", "v2/logout"),
        )

    def _get_resource(self) -> dict[str, t.Any]:
        """Get the deployment's metadata.

        Returns:
            The metadata, which is for this deployment.

        Raises:
            CloudDiscoveryError: If the metadata cannot be used.
        """
        url = self._protected_resource_url()
        metadata = self._get_metadata(url)

        # RFC 9728 requires this check. Without it, a deployment could ask for
        # a token that is meant for another one, and then receive that token.
        resource = metadata.get("resource")
        if not isinstance(resource, str) or resource.rstrip("/") != self.api_url:
            reason = f"it describes {resource!r}, not {self.api_url!r}"
            raise CloudDiscoveryError(url, reason)
        return metadata

    def _get_issuer(
        self,
        resource: dict[str, t.Any],
    ) -> tuple[str, str, dict[str, t.Any]]:
        """Get the metadata of the deployment's identity provider.

        Args:
            resource: The deployment's metadata.

        Returns:
            The URL of the metadata, the identity provider, and the metadata.

        Raises:
            CloudDiscoveryError: If the metadata cannot be used.
        """
        url = self._protected_resource_url()
        issuers = resource.get("authorization_servers")
        if not isinstance(issuers, list) or not issuers:
            raise CloudDiscoveryError(url, "it names no identity provider")
        issuer = self._require_secure_url(url, "identity provider", issuers[0])

        url = issuer.rstrip("/") + OPENID_CONFIGURATION_PATH
        metadata = self._get_metadata(url)
        if metadata.get("issuer") != issuer:
            reason = f"it describes {metadata.get('issuer')!r}, not {issuer!r}"
            raise CloudDiscoveryError(url, reason)
        return url, issuer, metadata

    def _endpoint(self, url: str, metadata: dict[str, t.Any], name: str) -> str:
        value = metadata.get(f"{name}_endpoint")
        return self._require_secure_url(url, f"{name} endpoint", value)

    def _protected_resource_url(self) -> str:
        """Get the URL of the deployment's metadata.

        Returns:
            The URL, which has the well-known path between the host and the path
            of the API, as described by RFC 9728.
        """
        parts = urlsplit(self.api_url)
        return urlunsplit(parts._replace(path=PROTECTED_RESOURCE_PATH + parts.path))

    def _get_metadata(self, url: str) -> dict[str, t.Any]:
        try:
            response = self.session.get(
                url,
                headers={"Accept": "application/json"},
                timeout=REQUEST_TIMEOUT_SECONDS,
                allow_redirects=False,
            )
        except requests.RequestException as err:
            raise CloudDiscoveryError(url, f"the request failed: {err}") from err

        if response.is_redirect:
            location = response.headers["Location"]
            raise CloudDiscoveryError(url, f"it redirects to {location}")

        if response.status_code != HTTPStatus.OK:
            reason = f"the response had status {response.status_code}"
            raise CloudDiscoveryError(url, reason)

        # A deployment that does not publish its metadata can answer with a web
        # page and a successful status.
        try:
            metadata = response.json()
        except ValueError as err:
            raise CloudDiscoveryError(url, "the response is not JSON") from err

        if not isinstance(metadata, dict):
            raise CloudDiscoveryError(url, "the response is not a JSON object")
        return metadata

    def _require_secure_url(self, source: str, name: str, value: object) -> str:
        if (
            not isinstance(value, str)
            or not is_secure_url(value)
            # Only a deployment on this machine has a reason to send a secret or
            # token to another service on it, where it may not be encrypted.
            or (is_loopback_url(value) and not is_loopback_url(self.api_url))
        ):
            reason = f"its {name}, {value!r}, is not an allowed 'https://' URL"
            raise CloudDiscoveryError(source, reason)
        return value
