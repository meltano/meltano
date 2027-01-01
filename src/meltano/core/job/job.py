"""Defines Job model class."""

from __future__ import annotations

import asyncio
import os
import signal
import typing as t
from contextlib import asynccontextmanager, contextmanager, suppress
from datetime import datetime, timedelta, timezone
from enum import Enum, IntEnum

import structlog
from sqlalchemy import Index, String, literal
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.hybrid import Comparator, hybrid_property
from sqlalchemy.ext.mutable import MutableDict
from sqlalchemy.orm import Mapped, mapped_column

from meltano.core.error import Error, MeltanoConfigurationError
from meltano.core.models import SystemModel
from meltano.core.sqlalchemy import (
    DateTimeUTC,
    GUIDType,
    IntFlag,
    IntPK,
    JSONEncodedDict,
)
from meltano.core.utils import new_run_id

logger = structlog.stdlib.get_logger(__name__)

if t.TYPE_CHECKING:
    import sys

    from sqlalchemy.orm import Session

    if sys.version_info >= (3, 13):
        from collections.abc import AsyncGenerator, Generator
    else:
        from typing_extensions import AsyncGenerator, Generator


HEARTBEATLESS_JOB_VALID_HOURS = 24
HEARTBEAT_VALID_MINUTES = 5

SIGTERM_EXIT_CODE = 143  # 128 + SIGTERM's signal number (15)

_sigterm_received = False


def sigterm_received() -> bool:
    """Whether a SIGTERM was received while a job was running."""
    return _sigterm_received


class InconsistentStateError(Error):
    """Occur upon a wrong operation for the current state."""


class ImpossibleTransitionError(Error):
    """Occur upon a wrong transition."""


class State(Enum):
    """Represents status of a Job."""

    IDLE = (0, ("RUNNING", "FAIL"))
    RUNNING = (1, ("SUCCESS", "FAIL"))
    SUCCESS = (2, ())
    FAIL = (3, ("RUNNING",))
    DEAD = (4, ())
    STATE_EDIT = (5, ())

    def transitions(self) -> tuple[str, ...]:
        """Get possible next States for a job of this State.

        Returns:
            The possible states jobs in this state can be transitioned into
        """
        return self.value[1]

    def __str__(self) -> str:
        """Get a string representation of this State.

        Returns:
            the name of this State
        """
        return self.name


class StateComparator(Comparator[str | None]):
    """Compare Job._state to State enums."""

    def __eq__(self, other: State) -> t.Any:  # type: ignore[override] # noqa: ANN401
        """Enable SQLAlchemy to directly compare Job.state values with State.

        Args:
            other: the State enum to compare to

        Returns:
            Comparison between __clause_element__ and SQLAlchemy literal for State name
        """
        return self.__clause_element__() == literal(other.name)


def current_trigger() -> str | None:
    """Get the trigger for running job.

    Returns:
        The trigger for currently running job
    """
    return os.getenv("MELTANO_JOB_TRIGGER")


class Payload(IntEnum):
    """Flag indicating whether a Job has state in its payload field."""

    STATE = 1
    INCOMPLETE_STATE = 2


class Job(SystemModel):
    """Model class that represents a `meltano el` run in the system database.

    Includes State.STATE_EDIT rows which represent CLI invocations of the
    `meltano state` command which wrote state to the db. Queries that are
    meant to return only actual job runs should filter out records with
    state == State.STATE_EDIT.
    """

    __tablename__ = "runs"

    id: Mapped[IntPK]
    job_name: Mapped[str] = mapped_column(
        String().with_variant(String(1024), "mssql"),
    )
    run_id: Mapped[GUIDType]
    _state: Mapped[t.Optional[str]] = mapped_column(  # noqa: UP045
        String().with_variant(String(64), "mssql"),
        name="state",
    )
    started_at: Mapped[datetime] = mapped_column(DateTimeUTC)
    last_heartbeat_at: Mapped[t.Optional[datetime]] = mapped_column(DateTimeUTC)  # noqa: UP045
    ended_at: Mapped[t.Optional[datetime]] = mapped_column(DateTimeUTC)  # noqa: UP045
    payload: Mapped[dict] = mapped_column(MutableDict.as_mutable(JSONEncodedDict))
    payload_flags: Mapped[Payload] = mapped_column(IntFlag, default=0)
    trigger: Mapped[t.Optional[str]] = mapped_column(default=current_trigger)  # noqa: UP045

    __table_args__ = (
        Index(
            "ix_runs_job_state_started",
            job_name,
            _state,
            started_at.desc(),
        ),
    )

    def __init__(self, **kwargs: t.Any) -> None:
        """Construct a Job.

        Args:
            kwargs: keyword args to override defaults and pass to super
        """
        kwargs["_state"] = kwargs.pop("state", State.IDLE).name
        kwargs["payload"] = kwargs.get("payload", {})
        kwargs["run_id"] = kwargs.get("run_id") or new_run_id()
        super().__init__(**kwargs)

    @hybrid_property
    def state(self) -> State:
        """Get the job state as a State enum.

        Returns:
            State enum matching string value for this job state
        """
        return State[self._state]

    @state.setter  # type: ignore[no-redef]
    def state(self, value: State) -> None:
        """Set the _state value for this Job from a State enum.

        Args:
            value: the State enum to use.
        """
        self._state = str(value)

    @state.inplace.comparator  # type: ignore[no-redef]
    @classmethod
    def state(cls) -> StateComparator:
        """Use this comparison to compare Job.state to State.

        See:
            https://docs.sqlalchemy.org/en/14/orm/extensions/hybrid.html#building-custom-comparators

        Returns:
            Result of comparison
        """
        return StateComparator(cls._state)

    def is_running(self) -> bool:
        """Return whether Job is running.

        Returns:
            bool indicating whether this Job is running
        """
        return self.state is State.RUNNING

    def valid_until(self) -> datetime:
        """Return the datetime when this job goes stale.

        Returns:
            datetime when this job goes stale
        """
        if self.last_heartbeat_at:
            return self.last_heartbeat_at + timedelta(minutes=HEARTBEAT_VALID_MINUTES)

        return self.started_at + timedelta(hours=HEARTBEATLESS_JOB_VALID_HOURS)

    def is_stale(self) -> bool:
        """Return whether Job has gone stale.

        Running jobs with a heartbeat are considered stale after no heartbeat
        is recorded for 5 minutes.
        Legacy jobs without a heartbeat are considered stale after being in
        the running state for 24 hours.

        Returns:
            bool indicating whether this Job is stale
        """
        if not self.is_running():
            return False

        return datetime.now(timezone.utc) > self.valid_until()

    def has_error(self) -> bool:
        """Return whether a job has failed.

        Returns:
            bool indicating whether this Job has failed
        """
        return self.state is State.FAIL

    def is_complete(self) -> bool:
        """Return whether a job has completed.

        Returns:
            bool indicating whether this job has completed
        """
        return self.state in {State.SUCCESS, State.FAIL}

    def is_success(self) -> bool:
        """Return whether a job has succeeded.

        Returns:
            a bool indicating whether this job has succeeded
        """
        return self.state is State.SUCCESS

    def can_transit(self, state: State) -> bool:
        """Return whether this job can transit into the given state.

        Args:
            state: the state to check against

        Returns:
            bool indicating whether the given state is transitable from this job's state
        """
        return True if self.state is state else state.name in self.state.transitions()

    def transit(self, state: State) -> tuple[State, State]:
        """Transition this job into the given state.

        Args:
            state: The state to transition this job to

        Returns:
            A tuple with the original state and the new state

        Raises:
            ImpossibleTransitionError: when this job cannot transition into the
                given state
        """
        transition = (self.state, state)

        if not self.can_transit(state):
            raise ImpossibleTransitionError(transition)

        if self.state is state:
            return transition

        self.state = state  # type: ignore[method-assign]

        return transition

    @asynccontextmanager
    async def run(
        self,
        session: Session,
        *,
        heartbeat_interval: int = 1,
    ) -> AsyncGenerator[None]:
        """Run wrapped code in context of a job.

        Transitions state to RUNNING and SUCCESS/FAIL as appropriate and
        records heartbeats at the specified interval.

        Args:
            session: the session to use for writing to the db
            heartbeat_interval: seconds between heartbeats, greater than zero
                and less than the five-minute stale-job threshold

        Raises:
            MeltanoConfigurationError: if the heartbeat interval is outside
                the valid range
            BaseException: re-raises an exception occurring in the job running
                in this context
        """
        if not 0 < heartbeat_interval < HEARTBEAT_VALID_MINUTES * 60:
            reason = "Invalid job_heartbeat_interval"
            instruction = (
                f"Set job_heartbeat_interval to an integer between 1 and "
                f"{HEARTBEAT_VALID_MINUTES * 60 - 1} seconds"
            )
            raise MeltanoConfigurationError(reason, instruction)

        try:
            self.start()
            self.save(session)

            with self._handling_sigterm(session):
                async with self._heartbeating(session, heartbeat_interval):
                    yield

            self.success()
            self.save(session)
        except BaseException as err:
            if not self.is_running():
                raise

            self.fail(error=self._error_message(err))
            self.save(session)
            raise

    def start(self) -> None:
        """Mark the job has having started."""
        self.started_at = datetime.now(timezone.utc)
        self._heartbeat()
        self.transit(State.RUNNING)

    def fail(self, error: t.Any | None = None) -> None:  # noqa: ANN401
        """Mark the job as having failed.

        Args:
            error: the error to associate with the job's failure
        """
        self.ended_at = datetime.now(timezone.utc)
        self.transit(State.FAIL)
        if error:
            self.payload["error"] = str(error)

    def success(self) -> None:
        """Mark the job as having succeeded."""
        self.ended_at = datetime.now(timezone.utc)
        self.transit(State.SUCCESS)

    def fail_stale(self) -> bool:
        """Mark job as failed if it's gone stale.

        Returns:
            False if job is not stale, else True
        """
        if not self.is_stale():
            return False

        if self.last_heartbeat_at:
            reason = f"No heartbeat recorded for {HEARTBEAT_VALID_MINUTES} minutes."
        else:
            reason = f"Still running after {HEARTBEATLESS_JOB_VALID_HOURS} hours."

        self.fail(f"{reason} The process was likely killed unceremoniously.")

        return True

    def __repr__(self) -> str:
        """Represent as a string.

        Returns:
            A string representation of the job.
        """
        return (
            f"<Job(id='{self.id}', job_name='{self.job_name}', "
            f"state='{self.state}', started_at='{self.started_at}', "
            f"ended_at='{self.ended_at}')>"
        )

    def save(self, session: Session) -> Job:
        """Save the job in the db.

        Args:
            session: the session to use in querying the db

        Returns:
            the saved job
        """
        session.add(self)
        session.commit()

        return self

    def _heartbeat(self) -> None:
        """Update last_heartbeat_at for this job in the db."""
        self.last_heartbeat_at = datetime.now(timezone.utc)

    async def _heartbeater(self, session: Session, heartbeat_interval: int) -> None:
        """Heartbeat to the db at the specified interval.

        Args:
            session: the session to use for writing to the db
            heartbeat_interval: seconds between heartbeats
        """
        failing = False
        while True:
            self._heartbeat()
            try:
                self.save(session)
            except SQLAlchemyError:
                # A missed heartbeat must not end the task: roll back so the
                # session stays usable for the rest of the run, and retry at
                # the next interval. Only the first failure of a streak is
                # logged as a warning, to keep an outage from flooding the log.
                log = logger.debug if failing else logger.warning
                log("Failed to record job heartbeat", exc_info=True)
                failing = True
                with suppress(SQLAlchemyError):
                    session.rollback()
            else:
                failing = False

            await asyncio.sleep(heartbeat_interval)

    @asynccontextmanager
    async def _heartbeating(
        self,
        session: Session,
        heartbeat_interval: int,
    ) -> AsyncGenerator[None]:
        """Provide a context for heartbeating jobs.

        Args:
            session: the session to use for writing to the db
            heartbeat_interval: seconds between heartbeats
        """
        heartbeat_future = asyncio.ensure_future(
            self._heartbeater(session, heartbeat_interval),
        )
        try:
            yield
        finally:
            if not heartbeat_future.cancelled():
                heartbeat_future.cancel()

            with suppress(asyncio.CancelledError):
                await heartbeat_future

    @contextmanager
    def _handling_sigterm(self, session: Session) -> Generator[None]:  # noqa: ARG002
        # A new run should only report SIGTERMs delivered during that run, so
        # clear any stale flag from a previous run in this process
        global _sigterm_received
        _sigterm_received = False

        def cancel_task() -> None:
            # Cancel the task running the job so termination flows through the
            # same cancellation path as SIGINT, giving plugin subprocesses the
            # chance to finish their graceful shutdown before the process
            # exits: https://github.com/meltano/meltano/issues/9981
            global _sigterm_received
            _sigterm_received = True
            self._terminated_by_sigterm = True
            if task is not None:  # pragma: no branch
                task.cancel()

        def handler(*_) -> t.NoReturn:
            global _sigterm_received
            _sigterm_received = True
            self._terminated_by_sigterm = True
            raise SystemExit(SIGTERM_EXIT_CODE)

        loop: asyncio.AbstractEventLoop | None = None
        task: asyncio.Task | None = None
        with suppress(RuntimeError):
            loop = asyncio.get_running_loop()
            task = asyncio.current_task()

        added_loop_handler = False
        if loop is not None and task is not None:
            # Not available on Windows, where we fall back to the
            # `signal.signal` handler below
            with suppress(NotImplementedError):
                loop.add_signal_handler(signal.SIGTERM, cancel_task)
                added_loop_handler = True

        original_termination_handler = (
            None if added_loop_handler else signal.signal(signal.SIGTERM, handler)
        )

        try:
            yield
        finally:
            if added_loop_handler and loop is not None:
                loop.remove_signal_handler(signal.SIGTERM)
            else:
                signal.signal(signal.SIGTERM, original_termination_handler)

    def _error_message(self, err: BaseException) -> str:
        if isinstance(err, SystemExit):
            return "The process was terminated"

        if isinstance(err, asyncio.CancelledError) and getattr(
            self,
            "_terminated_by_sigterm",
            False,
        ):
            return "The process was terminated"

        if isinstance(err, KeyboardInterrupt | asyncio.CancelledError):
            return "The process was interrupted"

        if str(err):
            return str(err)

        return repr(err)
