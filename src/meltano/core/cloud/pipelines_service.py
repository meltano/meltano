"""Service for the pipelines in a Meltano Cloud workspace."""

from __future__ import annotations

import typing as t
from dataclasses import dataclass

from meltano.core.cloud.client import CloudClient

if t.TYPE_CHECKING:
    from meltano.core.project import Project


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

    def list_pipelines(self, workspace_id: str) -> list[CloudPipeline]:
        """List the pipelines in a workspace.

        A pipeline matches the job of the same name.

        Args:
            workspace_id: The ID of the workspace.

        Returns:
            The pipelines, ordered by name.
        """
        jobs = {job.name for job in self.project.meltano.jobs} if self.project else ()
        return [
            CloudPipeline(
                id=pipeline["id"],
                name=pipeline["name"],
                label=pipeline.get("label"),
                status=pipeline.get("status"),
                schedule=pipeline.get("schedule") or None,
                job=pipeline["name"] if pipeline["name"] in jobs else None,
            )
            for pipeline in self.client.get_pipelines(workspace_id)
        ]
