"""Authentication with a Meltano Cloud API client's ID and secret.

Implements the OAuth 2.0 client credentials grant (RFC 6749, section 4.4), for
use where nobody is present to complete a browser login, such as in CI.

The secret is only sent once the deployment has said which identity provider to
use. See `meltano.core.cloud.discovery`.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from http import HTTPStatus

import requests

from meltano.core.cloud.credentials import Credentials
from meltano.core.cloud.discovery import DiscoveryService
from meltano.core.cloud.error import (
    CloudApiClientIncompleteError,
    CloudApiClientRejectedError,
    CloudAuthenticationError,
)

CLIENT_ID_ENV_VAR = "MELTANO_CLOUD_CLIENT_ID"
CLIENT_SECRET_ENV_VAR = "MELTANO_CLOUD_CLIENT_SECRET"  # noqa: S105

# How long to wait for the identity provider to respond.
REQUEST_TIMEOUT_SECONDS = 30

# How long to use a token for when the identity provider does not say. This is
# short, because the token cannot be told apart from one that has expired, but
# lets the requests that one command makes share a token.
ASSUMED_LIFETIME_SECONDS = 300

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
        endpoint = DiscoveryService(self.api_url, self.session).discover()
        try:
            response = self.session.post(
                endpoint.token_url,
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
                f"Meltano Cloud authentication at {endpoint.token_url} responded with "
                f"status {response.status_code}"
            )
            raise CloudAuthenticationError(reason, "Try again later")

        try:
            data = response.json()
            if data.get("expires_in") is None:
                data["expires_in"] = ASSUMED_LIFETIME_SECONDS
            return Credentials.from_token_response(
                data,
                client_id=client.client_id,
                api_url=self.api_url,
            )
        except (AttributeError, KeyError, TypeError, ValueError):
            reason = (
                f"The authentication response from {endpoint.token_url} "
                "could not be read"
            )
            raise CloudAuthenticationError(reason, "Try again later") from None

    @staticmethod
    def _error_details(response: requests.Response, client: ApiClient) -> str | None:
        try:
            body = response.json()
            details = body.get("error_description") or body.get("error")
        except (AttributeError, ValueError):
            return None
        # Never repeat the secret, even if the identity provider does.
        return str(details).replace(client.client_secret, "***") if details else None
