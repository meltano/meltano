"""Errors raised while using Meltano Cloud."""

from __future__ import annotations

from meltano.core.error import MeltanoError


def _escape_control_characters(text: str) -> str:
    """Escape the characters that could change how a terminal shows a message.

    Args:
        text: The text, some of which may come from a server.

    Returns:
        The text, with every character that is not printable escaped.
    """
    return "".join(
        char if char.isprintable() else char.encode("unicode_escape").decode()
        for char in text
    )


class MeltanoCloudError(MeltanoError):
    """Base class for all Meltano Cloud errors."""


class CloudAuthenticationError(MeltanoCloudError):
    """Authentication with Meltano Cloud failed."""

    def __init__(self, reason: str, instruction: str | None = None) -> None:
        """Create a new exception.

        Args:
            reason: A short explanation of the failure.
            instruction: A short instruction on how to fix the failure.
        """
        # Either can repeat what an identity provider or a deployment said.
        super().__init__(
            _escape_control_characters(reason),
            _escape_control_characters(
                instruction or "Run 'meltano cloud auth login' to try again",
            ),
        )


class CloudNotAuthenticatedError(MeltanoCloudError):
    """No usable Meltano Cloud session is available."""

    def __init__(self) -> None:
        """Create a new exception."""
        super().__init__(
            "You are not logged in to Meltano Cloud",
            "Run 'meltano cloud auth login' to log in or register for Meltano Cloud",
        )


class CloudApiClientIncompleteError(MeltanoCloudError):
    """Only half of the API client is configured."""

    def __init__(self, *, present: str, missing: str) -> None:
        """Create a new exception.

        Args:
            present: The environment variable that is set.
            missing: The environment variable that is not set.
        """
        super().__init__(
            f"'{present}' is set, but '{missing}' is not",
            f"Set '{missing}' to log in to Meltano Cloud with an API client, or "
            f"unset '{present}' to log in with your browser",
        )


class CloudApiClientRejectedError(CloudAuthenticationError):
    """Meltano Cloud did not accept the API client."""

    def __init__(self, client_id: str, details: str | None = None) -> None:
        """Create a new exception.

        Args:
            client_id: The ID of the API client.
            details: The explanation that the identity provider gave.
        """
        suffix = f": {details}" if details else ""
        super().__init__(
            f"Meltano Cloud did not accept the API client '{client_id}'{suffix}",
            "Check the client ID and secret, that the API client still exists "
            "under 'API Keys' in your personal settings in Meltano Cloud, and that "
            "it belongs to the deployment you are using",
        )


class CloudDiscoveryError(CloudAuthenticationError):
    """A deployment did not say how to authenticate with it."""

    def __init__(self, url: str, reason: str) -> None:
        """Create a new exception.

        Args:
            url: The URL of the metadata that could not be used.
            reason: Why it could not be used.
        """
        super().__init__(
            "Unable to find out how to log in to Meltano Cloud. "
            f"The metadata at {url} cannot be used: {reason}",
            "No token or secret was sent. Check that 'MELTANO_CLOUD_API_URL' is "
            "the API address of a Meltano Cloud deployment that supports this",
        )


class CallbackServerError(MeltanoCloudError):
    """The local OAuth callback server could not be started."""

    def __init__(self, host: str, ports: tuple[int, ...]) -> None:
        """Create a new exception.

        Args:
            host: Host the callback server tried to bind to.
            ports: Ports the callback server tried to bind to.
        """
        port_list = " and ".join(str(port) for port in ports)
        plural = "s" if len(ports) > 1 else ""
        super().__init__(
            f"Unable to start the login callback server on {host}, because port"
            f"{plural} {port_list} {'are' if len(ports) > 1 else 'is'} in use",
            f"Free up {'one of those ports' if len(ports) > 1 else 'the port'} "
            "and run 'meltano cloud auth login' again",
        )


class CloudApiUrlError(MeltanoCloudError):
    """The configured Meltano Cloud API URL cannot be used."""

    def __init__(self, env_var: str, url: str) -> None:
        """Create a new exception.

        Args:
            env_var: The environment variable that holds the URL.
            url: The configured URL.
        """
        super().__init__(
            f"'{url}' is not a valid Meltano Cloud API URL",
            f"Set '{env_var}' to a URL that starts with 'https://' and has no query "
            "or fragment, or unset it",
        )


class CloudApiError(MeltanoCloudError):
    """A request to the Meltano Cloud API failed."""


class CloudWorkspaceNotSetError(MeltanoCloudError):
    """No Meltano Cloud workspace was chosen."""

    def __init__(self) -> None:
        """Create a new exception."""
        super().__init__(
            "No Meltano Cloud workspace is set",
            "Pass '--workspace <id>', or run "
            "'meltano config set meltano cloud.workspace_id <id>'",
        )


class CloudWorkspaceIdError(MeltanoCloudError):
    """A Meltano Cloud workspace ID is malformed."""

    def __init__(self, workspace_id: str) -> None:
        """Create a new exception.

        Args:
            workspace_id: The malformed workspace ID.
        """
        super().__init__(
            f"'{workspace_id}' is not a valid Meltano Cloud workspace ID",
            "Run 'meltano cloud pipelines list' without a workspace set to list "
            "the workspaces you can access",
        )


class CloudWorkspaceNotFoundError(MeltanoCloudError):
    """A workspace does not exist, or the user cannot access it."""

    def __init__(self, workspace_id: str) -> None:
        """Create a new exception.

        Args:
            workspace_id: The ID of the workspace.
        """
        super().__init__(
            f"Meltano Cloud workspace '{workspace_id}' does not exist, or you do "
            "not have access to it",
            "Check the workspace ID, and that you are logged in with the right account",
        )
