"""Service for the Meltano Cloud workspaces that the user can access."""

from __future__ import annotations

import os
import typing as t
import uuid
from dataclasses import dataclass

from meltano.core.cloud.client import CloudClient
from meltano.core.cloud.error import CloudWorkspaceIdError, CloudWorkspaceNotSetError

if t.TYPE_CHECKING:
    from meltano.core.project import Project

WORKSPACE_ID_SETTING = "cloud.workspace_id"
WORKSPACE_ID_ENV_VAR = "MELTANO_CLOUD_WORKSPACE_ID"


@dataclass(frozen=True, slots=True)
class CloudWorkspace:
    """A Meltano Cloud workspace, and whether it is the configured one."""

    id: str
    name: str
    active: bool


class CloudWorkspacesService:
    """Lists Meltano Cloud workspaces and finds the one to use."""

    def __init__(
        self,
        project: Project | None = None,
        client: CloudClient | None = None,
    ) -> None:
        """Create a new service.

        Args:
            project: The project that a workspace is configured for, if there is one.
            client: The Meltano Cloud API client to use.
        """
        self.project = project
        self.client = client or CloudClient()

    def resolve_workspace_id(self, workspace_id: str | None = None) -> str:
        """Get the ID of the workspace to use.

        Args:
            workspace_id: The workspace that the user asked for, which is used
                instead of the configured one.

        Returns:
            The workspace ID.

        Raises:
            CloudWorkspaceNotSetError: If there is no workspace to use.
            CloudWorkspaceIdError: If the workspace ID is malformed.
        """
        # An empty ID that the user passed, such as from an unset shell variable,
        # is malformed. It must not select the configured workspace.
        if workspace_id is None:
            workspace_id = (
                self.project.settings.get(WORKSPACE_ID_SETTING)
                if self.project
                else os.environ.get(WORKSPACE_ID_ENV_VAR)
            )
            if not workspace_id:
                raise CloudWorkspaceNotSetError

        try:
            # An unquoted value in `meltano.yml` may not be a string.
            return str(uuid.UUID(str(workspace_id)))
        except ValueError as err:
            raise CloudWorkspaceIdError(workspace_id) from err

    def list_workspaces(self) -> list[CloudWorkspace]:
        """List the workspaces that the user can access.

        Returns:
            The workspaces, ordered by name. None is active if the configured
            workspace ID is not set, is malformed, or is not one of them.
        """
        try:
            active_id = self.resolve_workspace_id()
        except (CloudWorkspaceNotSetError, CloudWorkspaceIdError):
            active_id = None

        return [
            CloudWorkspace(
                id=workspace["id"],
                name=workspace["name"],
                active=workspace["id"] == active_id,
            )
            for workspace in self.client.get_workspaces()
        ]
