"""Authentication with a Meltano Cloud API client's ID and secret.

Implements the OAuth 2.0 client credentials grant (RFC 6749, section 4.4), for
use where nobody is present to complete a browser login, such as in CI.

Each Meltano Cloud deployment can have its own identity provider, so nothing
about it is assumed. The deployment names its identity provider and audience in
its protected resource metadata (RFC 9728), and the identity provider names its
token endpoint in its own metadata. The secret is only sent once both documents
have been read and checked.
"""

from __future__ import annotations

import os
import typing as t
from dataclasses import dataclass, field
from http import HTTPStatus
from urllib.parse import urlsplit, urlunsplit

import requests

from meltano.core.cloud.config import is_secure_url
from meltano.core.cloud.credentials import Credentials
from meltano.core.cloud.error import (
    CloudApiClientIncompleteError,
    CloudApiClientRejectedError,
    CloudAuthenticationError,
    CloudDiscoveryError,
)

CLIENT_ID_ENV_VAR = "MELTANO_CLOUD_CLIENT_ID"
CLIENT_SECRET_ENV_VAR = "MELTANO_CLOUD_CLIENT_SECRET"  # noqa: S105

PROTECTED_RESOURCE_PATH = "/.well-known/oauth-protected-resource"
OPENID_CONFIGURATION_PATH = "/.well-known/openid-configuration"

# How long to wait for the deployment or its identity provider to respond.
REQUEST_TIMEOUT_SECONDS = 30

# The statuses that a token endpoint uses to refuse a client.
REJECTED_STATUSES = frozenset(
    {HTTPStatus.BAD_REQUEST, HTTPStatus.UNAUTHORIZED, HTTPStatus.FORBIDDEN},
)


@dataclass(frozen=True, slots=True)
class ApiClient:
    """The ID and secret of a Meltano Cloud API client."""

    client_id: str
    client_secret: str = field(repr=False)

    @classmethod
    def from_env(cls) -> ApiClient | None:
        """Read the API client from the environment.

        Only the process environment is read. A project's `meltano.yml` or
        `.env` file is often committed, so it is no place for the secret.

        Returns:
            The API client, or `None` if neither variable is set.

        Raises:
            CloudApiClientIncompleteError: If only one variable is set.
        """
        client_id = os.environ.get(CLIENT_ID_ENV_VAR)
        client_secret = os.environ.get(CLIENT_SECRET_ENV_VAR)

        if client_id and client_secret:
            return cls(client_id=client_id, client_secret=client_secret)
        if client_id:
            raise CloudApiClientIncompleteError(
                present=CLIENT_ID_ENV_VAR,
                missing=CLIENT_SECRET_ENV_VAR,
            )
        if client_secret:
            raise CloudApiClientIncompleteError(
                present=CLIENT_SECRET_ENV_VAR,
                missing=CLIENT_ID_ENV_VAR,
            )
        return None


@dataclass(frozen=True, slots=True)
class TokenEndpoint:
    """Where to request a token for a deployment, and what to request."""

    url: str
    audience: str


class ClientCredentialsService:
    """Gets access tokens for a Meltano Cloud API client."""

    def __init__(self, api_url: str, session: requests.Session) -> None:
        """Create a new service.

        Args:
            api_url: The root URL of the deployment's API.
            session: The `requests` session to use.
        """
        self.api_url = api_url
        self.session = session

    def request_credentials(self, client: ApiClient) -> Credentials:
        """Request a new access token.

        Args:
            client: The API client to authenticate as.

        Returns:
            Credentials for the API client, which are only valid for this
            deployment.

        Raises:
            CloudApiClientRejectedError: If the identity provider refused the
                API client.
            CloudAuthenticationError: If the request failed.
        """
        endpoint = self.discover()
        try:
            response = self.session.post(
                endpoint.url,
                data={
                    "grant_type": "client_credentials",
                    "client_id": client.client_id,
                    "client_secret": client.client_secret,
                    "audience": endpoint.audience,
                },
                timeout=REQUEST_TIMEOUT_SECONDS,
                # Some redirects repeat the request, and the secret in it.
                allow_redirects=False,
            )
        except requests.RequestException as err:
            reason = f"Unable to reach Meltano Cloud authentication: {err}"
            instruction = "Check your network connection and try again"
            # The original error holds the request, and so the secret.
            raise CloudAuthenticationError(reason, instruction) from None

        if response.status_code in REJECTED_STATUSES:
            raise CloudApiClientRejectedError(
                client.client_id,
                self._error_details(response, client),
            )

        if response.status_code != HTTPStatus.OK:
            reason = (
                f"Meltano Cloud authentication at {endpoint.url} responded with "
                f"status {response.status_code}"
            )
            raise CloudAuthenticationError(reason, "Try again later")

        try:
            return Credentials.from_token_response(
                response.json(),
                client_id=client.client_id,
                api_url=self.api_url,
            )
        except (AttributeError, KeyError, TypeError, ValueError):
            reason = (
                f"The authentication response from {endpoint.url} could not be read"
            )
            raise CloudAuthenticationError(reason, "Try again later") from None

    def discover(self) -> TokenEndpoint:
        """Find where the deployment's access tokens come from.

        Returns:
            The token endpoint, and the audience to request.

        Raises:
            CloudDiscoveryError: If any part could not be found, or would not
                protect the client secret.
        """
        url = self._protected_resource_url()
        metadata = self._get_metadata(url)

        # RFC 9728 requires this check. Without it, a deployment could ask for
        # a token that is meant for another one, and then receive that token.
        resource = metadata.get("resource")
        if not isinstance(resource, str) or resource.rstrip("/") != self.api_url:
            reason = f"it describes {resource!r}, not {self.api_url!r}"
            raise CloudDiscoveryError(url, reason)

        issuers = metadata.get("authorization_servers")
        if not isinstance(issuers, list) or not issuers:
            raise CloudDiscoveryError(url, "it names no identity provider")
        issuer = self._require_secure_url(url, "identity provider", issuers[0])

        url = issuer.rstrip("/") + OPENID_CONFIGURATION_PATH
        metadata = self._get_metadata(url)
        if metadata.get("issuer") != issuer:
            reason = f"it describes {metadata.get('issuer')!r}, not {issuer!r}"
            raise CloudDiscoveryError(url, reason)

        token_url = self._require_secure_url(
            url,
            "token endpoint",
            metadata.get("token_endpoint"),
        )
        return TokenEndpoint(url=token_url, audience=resource)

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

    @staticmethod
    def _require_secure_url(source: str, name: str, value: object) -> str:
        if not isinstance(value, str) or not is_secure_url(value):
            reason = f"its {name}, {value!r}, is not a valid 'https://' URL"
            raise CloudDiscoveryError(source, reason)
        return value

    @staticmethod
    def _error_details(response: requests.Response, client: ApiClient) -> str | None:
        try:
            body = response.json()
            details = body.get("error_description") or body.get("error")
        except (AttributeError, ValueError):
            return None
        # Never repeat the secret, even if the identity provider does.
        return str(details).replace(client.client_secret, "***") if details else None
