"""Meltano schedule definition."""

from __future__ import annotations

import re
import typing as t

from croniter import croniter

from meltano.core.behavior import NameEq
from meltano.core.behavior.canonical import Canonical
from meltano.core.job import JobFinder as StateJobFinder

if t.TYPE_CHECKING:
    from sqlalchemy.orm import Session

    from meltano.core.job import Job as StateJob

CRON_INTERVALS: dict[str, str | None] = {
    "@once": None,
    "@manual": None,
    "@none": None,
    "@hourly": "0 * * * *",
    "@daily": "0 0 * * *",
    "@weekly": "0 0 * * 0",
    "@monthly": "0 0 1 * *",
    "@yearly": "0 0 1 1 *",
    "@annually": "0 0 1 1 *",
    "@midnight": "0 0 * * *",
}


def is_valid_cron(expression: str) -> bool:
    """Check if a 5-field cron expression is valid.

    Aliases such as `@daily` are not cron expressions, see `CRON_INTERVALS`.

    Args:
        expression: The cron expression to validate

    Returns:
        True if the expression is valid, False otherwise
    """
    return (
        # croniter also accepts 6 and 7 fields (seconds and years)
        # TODO: Consider supporting seconds and year fields
        len(expression.split()) == 5
        # croniter also accepts "R" as a random value, e.g. "R * * * *"
        # `\b` avoids matching the "r" in "fri", "mar" and "apr"
        and not re.search(r"\bR", expression, re.IGNORECASE)
        and croniter.is_valid(expression)
    )


class Schedule(NameEq, Canonical):
    """A base schedule class."""

    name: str
    interval: str | None
    env: dict[str, str]

    def __init__(
        self,
        *,
        name: str,
        interval: str | None,
        env: dict[str, str] | None = None,
        **kwargs: t.Any,
    ):
        """Initialize a Schedule.

        Args:
            name: The name of the schedule.
            interval: The interval of the schedule.
            env: The env for this schedule.
            kwargs: The keyword arguments to initialize the schedule with.
        """
        super().__init__(**kwargs)

        # Attributes will be listed in meltano.yml in this order:
        self.name = name
        self.interval = interval
        self.env = env or {}

    @property
    def cron_interval(self) -> str | None:
        """Explicit cron interval expression for a cron alias."""
        return (
            CRON_INTERVALS.get(self.interval, self.interval) if self.interval else None
        )


class ELTSchedule(Schedule):
    """A schedule is an elt command or a job configured to run at a certain interval."""

    extractor: str
    loader: str
    transform: t.Literal["skip", "only", "run"]

    def __init__(
        self,
        *,
        extractor: str,
        loader: str,
        transform: t.Literal["skip", "only", "run"],
        **kwargs: t.Any,
    ):
        """Initialize a Schedule.

        Args:
            extractor: The name of the extractor.
            loader: The name of the loader.
            transform: The transform statement (eg: skip, only, run)
            kwargs: The keyword arguments to initialize the schedule with.
        """
        super().__init__(**kwargs)
        self.extractor = extractor
        self.loader = loader
        self.transform = transform

    @property
    def elt_args(self) -> list[str]:
        """List of arguments to pass to the elt command.

        Only valid if the schedule is an elt schedule.

        Raises:
            NotImplementedError: If the schedule is a job.
        """
        return [
            self.extractor,
            self.loader,
            f"--transform={self.transform}",
            f"--state-id={self.name}",
        ]

    def last_successful_run(self, session: Session) -> StateJob | None:
        """Return the last successful run for this schedule.

        Args:
            session: The database session.

        Returns:
            The last successful run for this schedule.

        Raises:
            NotImplementedError: If the schedule is a job.
        """
        return StateJobFinder(self.name).latest_success(session)


class JobSchedule(Schedule):
    """A schedule is a job configured to run at a certain interval."""

    job: str

    def __init__(self, *, job: str, **kwargs: t.Any) -> None:
        """Initialize a Schedule.

        Args:
            job: The name of the job.
            kwargs: The keyword arguments to initialize the schedule with.
        """
        super().__init__(**kwargs)
        self.job = job
