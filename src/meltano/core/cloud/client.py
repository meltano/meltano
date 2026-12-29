"""Client for the Meltano Cloud API."""

from __future__ import annotations

import typing as t
from http import HTTPStatus

import requests

from meltano.core.cloud.auth import CloudAuthService
from meltano.core.cloud.config import cloud_api_url
from meltano.core.cloud.error import (
    CloudApiClientRejectedError,
    CloudApiError,
    CloudNotAuthenticatedError,
    CloudWorkspaceNotFoundError,
)

if t.TYPE_CHECKING:
    from collections.abc import Iterator

# How long to wait for the API to respond.
REQUEST_TIMEOUT_SECONDS = 30

# How many items to request at a time.
PAGE_SIZE = 100


class CloudClient:
    """Reads from the Meltano Cloud API as the logged in user."""

    def __init__(
        self,
        auth_service: CloudAuthService | None = None,
        session: requests.Session | None = None,
    ) -> None:
        """Create a new client.

        Args:
            auth_service: The service that provides the user's credentials.
            session: The `requests` session to use for calls to the API.
        """
        self.api_url = cloud_api_url()
        self.auth_service = auth_service or CloudAuthService()
        self.session = session or requests.Session()

    def get_workspaces(self) -> Iterator[dict[str, t.Any]]:
        """Get the workspaces that the user can access.

        Yields:
            Each workspace, as the API represents it.
        """
        yield from self._get_all(
            "/workspaces",
            "workspaces",
            # A name can be shared, and items that tie can move between pages.
            sort=("name", "id"),
        )

    def get_pipelines(self, workspace_id: str) -> Iterator[dict[str, t.Any]]:
        """Get the pipelines in a workspace.

        Args:
            workspace_id: The ID of the workspace.

        Yields:
            Each pipeline, as the API represents it.

        Raises:
            CloudWorkspaceNotFoundError: If the workspace does not exist, or the
                user cannot access it.
        """
        try:
            yield from self._get_all(
                f"/workspaces/{workspace_id}/pipelines",
                "pipelines",
                sort=("name",),
            )
        except _ResourceUnavailableError as err:
            raise CloudWorkspaceNotFoundError(workspace_id) from err

    def _get_all(
        self,
        path: str,
        relation: str,
        *,
        sort: tuple[str, ...],
    ) -> Iterator[dict[str, t.Any]]:
        """Get the items on every page of a collection.

        Args:
            path: The path of the collection, relative to the API root.
            relation: The name that the collection embeds its items under.
            sort: The fields to sort by.

        Yields:
            Each item.

        Raises:
            CloudApiError: If a page is not in the expected form, or the pages
                hold fewer items than the API counted.
        """
        page = 0
        seen: set[str] = set()
        while True:
            data = self._get(path, {"page": page, "size": PAGE_SIZE, "sort": sort})
            try:
                # An empty collection has nothing embedded.
                items = data.get("_embedded", {}).get(relation, [])
                # The API can ignore the page size and return every item on each
                # page, while it still counts the pages. Items can also move
                # between pages, so do not rely on a page holding only new ones.
                new_items = {
                    item["id"]: item for item in items if item["id"] not in seen
                }
                total_items = int(data["page"]["totalElements"])
                total_pages = int(data["page"]["totalPages"])
            except (AttributeError, KeyError, TypeError, ValueError) as err:
                raise self._unexpected_response() from err

            yield from new_items.values()
            seen.update(new_items)

            page += 1
            if len(seen) >= total_items:
                return

            if page >= total_pages:
                reason = (
                    f"Meltano Cloud at {self.api_url} returned {len(seen)} of "
                    f"{total_items} {relation}"
                )
                raise CloudApiError(reason, "Try again")

    def _get(self, path: str, params: dict[str, t.Any]) -> t.Any:  # noqa: ANN401
        """Make a request to the API.

        Args:
            path: The path to request, relative to the API root.
            params: The query parameters.

        Returns:
            The decoded response.

        Raises:
            CloudNotAuthenticatedError: If the user is not logged in, or the API
                rejected the session.
            CloudApiClientRejectedError: If the API rejected the API client.
            CloudApiError: If the request failed.
        """
        credentials = self.auth_service.require_credentials()
        try:
            response = self.session.get(
                f"{self.api_url}{path}",
                params=params,
                headers={"Accept": "application/json", **credentials.auth_header},
                timeout=REQUEST_TIMEOUT_SECONDS,
                # The API never redirects. A host that does is not serving it, and
                # the page it leads to must not be read as a response.
                allow_redirects=False,
            )
        except requests.RequestException as err:
            reason = f"Could not connect to Meltano Cloud at {self.api_url}"
            instruction = "Check your network connection and try again"
            raise CloudApiError(reason, instruction) from err

        status = response.status_code
        if status == HTTPStatus.UNAUTHORIZED:
            if credentials.client_id:
                raise CloudApiClientRejectedError(credentials.client_id)
            raise CloudNotAuthenticatedError

        # A firewall in front of the API answers with a web page.
        is_html = "html" in response.headers.get("Content-Type", "")
        if status == HTTPStatus.FORBIDDEN and is_html:
            reason = f"Meltano Cloud at {self.api_url} blocked the request"
            instruction = (
                "Your network may not be allowed to connect. If you use a VPN, "
                "connect to it and try again"
            )
            raise CloudApiError(reason, instruction)

        if status in {HTTPStatus.FORBIDDEN, HTTPStatus.NOT_FOUND}:
            reason = f"Meltano Cloud could not provide {path} (status {status})"
            raise _ResourceUnavailableError(reason)

        if status != HTTPStatus.OK:
            reason = f"Meltano Cloud at {self.api_url} responded with status {status}"
            raise CloudApiError(reason, "Try again later")

        try:
            return response.json()
        except ValueError as err:
            raise self._unexpected_response() from err

    def _unexpected_response(self) -> CloudApiError:
        return CloudApiError(
            f"The response from Meltano Cloud at {self.api_url} could not be read",
            "Try again later",
        )


class _ResourceUnavailableError(CloudApiError):
    """A resource does not exist, or the user cannot access it."""
