"""Service for the pipelines in a Meltano Cloud workspace."""

from __future__ import annotations

import os
import re
import typing as t
import uuid
from dataclasses import dataclass

from meltano.core.cloud.client import CloudClient
from meltano.core.cloud.error import CloudWorkspaceIdError, CloudWorkspaceNotSetError
from meltano.core.schedule import JobSchedule

if t.TYPE_CHECKING:
    from meltano.core.project import Project

WORKSPACE_ID_SETTING = "cloud.workspace_id"
WORKSPACE_ID_ENV_VAR = "MELTANO_CLOUD_WORKSPACE_ID"


@dataclass(frozen=True, slots=True)
class CloudWorkspace:
    """A Meltano Cloud workspace."""

    id: str
    name: str


@dataclass(frozen=True, slots=True)
class CloudPipeline:
    """A Meltano Cloud pipeline, and the job in the project that it matches.

    Holds only what is safe to print. The API also returns the pipeline's
    properties, which can hold configuration values.
    """

    id: str
    name: str
    label: str | None
    status: str | None
    schedule: str | None
    job: str | None


def _pipeline_name(name: str) -> str:
    """Get the name that Meltano Cloud gives the pipeline of a schedule or job.

    Args:
        name: The name of the schedule or job.

    Returns:
        The name of the pipeline.
    """
    return re.sub(r":|[\s+]+", "-", name.strip(), flags=re.ASCII).lower()


class CloudPipelinesService:
    """Lists Meltano Cloud pipelines and matches them to jobs."""

    def __init__(
        self,
        project: Project | None = None,
        client: CloudClient | None = None,
    ) -> None:
        """Create a new service.

        Args:
            project: The project to match pipelines to, if there is one.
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
            return str(uuid.UUID(workspace_id))
        except ValueError as err:
            raise CloudWorkspaceIdError(workspace_id) from err

    def list_workspaces(self) -> list[CloudWorkspace]:
        """List the workspaces that the user can access.

        Returns:
            The workspaces, ordered by name.
        """
        return [
            CloudWorkspace(id=workspace["id"], name=workspace["name"])
            for workspace in self.client.get_workspaces()
        ]

    def list_pipelines(self, workspace_id: str) -> list[CloudPipeline]:
        """List the pipelines in a workspace.

        Args:
            workspace_id: The ID of the workspace.

        Returns:
            The pipelines, ordered by name.
        """
        jobs = self._jobs_by_pipeline_name()
        return [
            CloudPipeline(
                id=pipeline["id"],
                name=pipeline["name"],
                label=pipeline.get("label"),
                status=pipeline.get("status"),
                schedule=pipeline.get("schedule") or None,
                job=jobs.get(pipeline["name"]),
            )
            for pipeline in self.client.get_pipelines(workspace_id)
        ]

    def _jobs_by_pipeline_name(self) -> dict[str, str | None]:
        """Map the name of each pipeline that the project defines to its job.

        Meltano Cloud creates a pipeline for each schedule, and for each job that
        no schedule runs.

        Returns:
            The name of the job that each pipeline runs, or `None` for a schedule
            that does not run a job in the project.
        """
        if not self.project:
            return {}

        jobs = {job.name for job in self.project.meltano.jobs}
        scheduled = {
            schedule.name: schedule.job if isinstance(schedule, JobSchedule) else None
            for schedule in self.project.meltano.schedules
        }
        # The schedules come last, because Meltano Cloud deploys them last.
        pipelines: dict[str, str | None] = {
            job: job for job in jobs.difference(scheduled.values())
        }
        pipelines |= {
            name: job if job in jobs else None for name, job in scheduled.items()
        }
        return {_pipeline_name(name): job for name, job in pipelines.items()}
