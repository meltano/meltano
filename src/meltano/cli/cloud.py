"""Meltano Cloud command."""

from __future__ import annotations

__lazy_modules__ = {
    "json",
    "meltano.core.cloud.auth",
    "meltano.core.cloud.credentials",
    "meltano.core.cloud.error",
    "meltano.core.cloud.pipelines_service",
    "meltano.core.cloud.workspaces_service",
    "rich.box",
    "rich.console",
    "rich.table",
    "rich.text",
    "webbrowser",
}

import json
import typing as t
import webbrowser
from dataclasses import asdict

import click
from rich.box import SIMPLE_HEAD
from rich.console import Console
from rich.table import Table
from rich.text import Text

from meltano.cli.utils import CliEnvironmentBehavior, InstrumentedCmd, InstrumentedGroup
from meltano.core.cloud.auth import CloudAuthService
from meltano.core.cloud.error import CloudWorkspaceNotSetError
from meltano.core.cloud.pipelines_service import CloudPipelinesService
from meltano.core.cloud.workspaces_service import CloudWorkspacesService

if t.TYPE_CHECKING:
    from collections.abc import Sequence

    from meltano.core.cloud.credentials import Credentials
    from meltano.core.cloud.pipelines_service import CloudPipeline
    from meltano.core.cloud.workspaces_service import CloudWorkspace

# Fits a workspace ID and the start of its name.
WORKSPACES_TABLE_MIN_WIDTH = 72


@click.group(
    cls=InstrumentedGroup,
    name="cloud",
    short_help="Interact with Meltano Cloud.",
)
def cloud() -> None:
    """Interact with Meltano Cloud.

    Read more at https://docs.meltano.com/reference/command-line-interface#cloud
    """


@cloud.group(
    cls=InstrumentedGroup,
    name="auth",
    short_help="Authenticate with Meltano Cloud.",
)
def auth() -> None:
    """Authenticate with Meltano Cloud.

    Read more at https://docs.meltano.com/reference/command-line-interface#cloud
    """


def _echo_authorize_url(login_url: str, opened: bool) -> None:  # noqa: FBT001
    """Tell the user how to complete the login flow.

    Args:
        login_url: The Auth0 login URL.
        opened: Whether a browser was opened for the login URL.
    """
    if opened:
        click.echo("Opening your browser to log in to Meltano Cloud.")
        click.echo("If it did not open, visit the following link:")
    else:
        click.echo("Visit the following link to log in to Meltano Cloud:")

    click.secho(login_url, fg="green")
    click.echo()
    click.echo("Waiting for you to complete the login...")


def _describe(credentials: Credentials) -> str:
    """Describe the logged in user.

    Args:
        credentials: The credentials to describe.

    Returns:
        The user's email address, name, or subject claim.
    """
    claims = credentials.claims
    return claims.get("email") or claims.get("name") or claims.get("sub") or "unknown"


@auth.command(cls=InstrumentedCmd, short_help="Log in to Meltano Cloud.")
@click.option(
    "--no-browser",
    is_flag=True,
    default=False,
    help="Print the login URL instead of opening a browser.",
)
@click.option(
    "--force",
    is_flag=True,
    default=False,
    help="Log in again even if you already have an active session.",
)
def login(*, no_browser: bool, force: bool) -> None:
    """Log in to Meltano Cloud.

    Opens the Meltano Cloud login page in your browser, and stores the
    resulting session for use by other Meltano Cloud commands.
    """
    service = CloudAuthService()

    if not force and (credentials := service.get_credentials()):
        click.secho(
            f"Already logged in to Meltano Cloud as {_describe(credentials)}.",
            fg="green",
        )
        click.echo("Use '--force' to log in again.")
        return

    credentials = service.login(
        open_browser=not no_browser,
        on_authorize_url=_echo_authorize_url,
    )
    click.secho(
        f"Successfully logged in to Meltano Cloud as {_describe(credentials)}.",
        fg="green",
    )


@auth.command(cls=InstrumentedCmd, short_help="Log out of Meltano Cloud.")
@click.option(
    "--web",
    is_flag=True,
    default=False,
    help="Also end the Meltano Cloud session in your browser.",
)
def logout(*, web: bool) -> None:
    """Log out of Meltano Cloud.

    Revokes the stored session and deletes it from this machine.
    """
    service = CloudAuthService()

    if not service.logout():
        click.echo("Not logged in to Meltano Cloud.")
        return

    if web:
        logout_url = service.browser_logout_url()
        if not webbrowser.open_new_tab(logout_url):
            click.echo("Visit the following link to complete logging out:")
            click.secho(logout_url, fg="green")

    click.secho("Successfully logged out of Meltano Cloud.", fg="green")


@auth.command(cls=InstrumentedCmd, short_help="Show the Meltano Cloud login status.")
@click.option(
    "--offline",
    is_flag=True,
    default=False,
    help="Do not contact Meltano Cloud to verify the stored session.",
)
def status(*, offline: bool) -> None:
    """Show whether you are logged in to Meltano Cloud, and as whom."""
    service = CloudAuthService()
    credentials = service.get_credentials()

    if credentials is None:
        click.secho("Not logged in to Meltano Cloud.", fg="yellow")
        click.echo("Run 'meltano cloud auth login' to log in.")
        raise click.exceptions.Exit(1)

    user = _describe(credentials)
    if not offline:
        user_info = service.get_user_info(credentials)
        user = user_info.get("email") or user_info.get("name") or user

    click.secho(f"Logged in to Meltano Cloud as {user}.", fg="green")
    if credentials.expires_at:
        click.echo(f"Session expires at:\t{credentials.expires_at.isoformat()}")
    click.echo(f"Credentials:\t\t{service.store.path}")


def _render_workspaces(
    workspaces: Sequence[CloudWorkspace],
    *,
    err: bool = False,
) -> None:
    """Print workspaces as a table, or say on stderr that there are none.

    Args:
        workspaces: The workspaces to print.
        err: Whether to print the table to stderr instead of stdout.
    """
    if not workspaces:
        click.echo("You do not have access to any Meltano Cloud workspaces.", err=True)
        return

    table = Table(box=SIMPLE_HEAD, pad_edge=False)
    table.add_column("NAME", overflow="fold")
    table.add_column("ACTIVE", no_wrap=True)
    table.add_column("ID", no_wrap=True)
    for workspace in workspaces:
        # Users choose the name, so do not read it as Rich markup.
        table.add_row(
            Text(workspace.name),
            "*" if workspace.active else "",
            workspace.id,
        )

    # Rich shortens IDs to fit a narrow terminal, and they must be shown in full.
    # Let the terminal wrap the lines instead.
    console = Console(stderr=err)
    console.width = max(console.width, WORKSPACES_TABLE_MIN_WIDTH)
    console.print(table)


@cloud.group(
    cls=InstrumentedGroup,
    name="workspaces",
    short_help="Interact with Meltano Cloud workspaces.",
)
def workspaces() -> None:
    """Interact with the Meltano Cloud workspaces that you can access.

    Read more at https://docs.meltano.com/reference/command-line-interface#workspaces
    """


@workspaces.command(
    cls=InstrumentedCmd,
    name="list",
    short_help="List the Meltano Cloud workspaces that you can access.",
    environment_behavior=CliEnvironmentBehavior.environment_optional_use_default,
)
@click.option(
    "--format",
    "list_format",
    type=click.Choice(["table", "json"]),
    default="table",
    show_default=True,
    help="Output format.",
)
@click.pass_context
def list_workspaces(ctx: click.Context, *, list_format: str) -> None:
    """List the Meltano Cloud workspaces that you can access, with their IDs.

    The active workspace, which the 'cloud.workspace_id' setting is set to, is
    marked with '*'. To connect a project to a workspace, run
    'meltano config set meltano cloud.workspace_id <id>'.

    Read more at https://docs.meltano.com/reference/command-line-interface#workspaces
    """
    listed = CloudWorkspacesService(ctx.obj["project"]).list_workspaces()

    if list_format == "json":
        click.echo(json.dumps([asdict(workspace) for workspace in listed], indent=2))
    else:
        _render_workspaces(listed)


@cloud.group(
    cls=InstrumentedGroup,
    name="pipelines",
    short_help="Interact with Meltano Cloud pipelines.",
)
def pipelines() -> None:
    """Interact with the pipelines in a Meltano Cloud workspace.

    Read more at https://docs.meltano.com/reference/command-line-interface#pipelines
    """


def _render_pipelines(pipelines: Sequence[CloudPipeline]) -> None:
    """Print pipelines as a table.

    Args:
        pipelines: The pipelines to print.
    """
    table = Table(box=SIMPLE_HEAD, pad_edge=False)
    for column in ("NAME", "LABEL", "STATUS", "SCHEDULE", "JOB"):
        table.add_column(column, overflow="fold")

    for pipeline in pipelines:
        values = (
            pipeline.name,
            pipeline.label,
            pipeline.status,
            pipeline.schedule,
            pipeline.job,
        )
        # Users choose these values, so do not read them as Rich markup.
        table.add_row(*(Text(value or "-") for value in values))

    Console().print(table)


@pipelines.command(
    cls=InstrumentedCmd,
    name="list",
    short_help="List the pipelines in a Meltano Cloud workspace.",
    environment_behavior=CliEnvironmentBehavior.environment_optional_use_default,
)
@click.option(
    "--workspace",
    "workspace_id",
    metavar="ID",
    help=(
        "ID of the workspace to list the pipelines of. "
        "Defaults to the 'cloud.workspace_id' setting."
    ),
)
@click.option(
    "--format",
    "list_format",
    type=click.Choice(["table", "json"]),
    default="table",
    show_default=True,
    help="Output format.",
)
@click.pass_context
def list_pipelines(
    ctx: click.Context,
    *,
    workspace_id: str | None,
    list_format: str,
) -> None:
    """List the pipelines in a Meltano Cloud workspace.

    Inside a Meltano project, each pipeline is shown with the job of the same
    name, which you can run locally with 'meltano run <job>'.

    Read more at https://docs.meltano.com/reference/command-line-interface#pipelines
    """
    project = ctx.obj["project"]
    workspaces_service = CloudWorkspacesService(project)

    try:
        workspace_id = workspaces_service.resolve_workspace_id(workspace_id)
    except CloudWorkspaceNotSetError:
        if choices := workspaces_service.list_workspaces():
            click.echo("You can access these Meltano Cloud workspaces:", err=True)
        _render_workspaces(choices, err=True)
        raise

    listed = CloudPipelinesService(project).list_pipelines(workspace_id)

    if list_format == "json":
        click.echo(json.dumps([asdict(pipeline) for pipeline in listed], indent=2))
    elif listed:
        _render_pipelines(listed)
    else:
        click.echo("This Meltano Cloud workspace has no pipelines.", err=True)
