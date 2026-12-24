"""Manager for state that persists across runs of a BlockSet.

'State' in this module refers to _Singer_ state, which is held in a Job's
'payload' field. This is not to be confused with the Job's 'state' field,
which refers to a given job run's status, e.g. 'RUNNING' or 'FAILED'.
"""

from __future__ import annotations

import copy
import datetime
import json
import sys
import typing as t

import structlog

if sys.version_info >= (3, 11):
    from typing import Self  # noqa: ICN003
else:
    from typing_extensions import Self

from meltano.core.job import Job, Payload, State
from meltano.core.job_state import SINGER_STATE_KEY
from meltano.core.project import Project
from meltano.core.state_store import (
    LoaderStateStoreManager,
    MeltanoState,
    state_store_manager_for_loader,
    state_store_manager_from_project_settings,
)

if t.TYPE_CHECKING:
    from collections.abc import Sequence
    from types import TracebackType

    from sqlalchemy.orm import Session

    from meltano.core.elt_context import PluginContext
    from meltano.core.state_store.base import StateStoreManager

logger = structlog.getLogger(__name__)


def _overlay(src: dict[str, t.Any], dest: dict[str, t.Any]) -> dict[str, t.Any]:
    """Merge ``src`` onto ``dest`` at depth, with ``src`` winning every clash.

    Objects present in both are merged key by key; anything else from ``src``
    (a plain value, a list, or an object where ``dest`` has a plain value)
    replaces what ``dest`` holds. ``dest`` is modified in place and returned.
    """
    for key, value in src.items():
        if isinstance(value, dict) and isinstance(dest.get(key), dict):
            _overlay(value, dest[key])
        else:
            dest[key] = copy.deepcopy(value)
    return dest


class InvalidJobStateError(Exception):
    """Invalid job state is parsed."""


class StatePersistenceError(Exception):
    """Failed to persist state to the configured state backend."""


class StateService:
    """Meltano Service used to manage job state.

    Currently only manages Singer state for Extract and Load jobs.
    """

    def __init__(
        self,
        project: Project | None = None,
        session: Session | None = None,
        loader: PluginContext | None = None,
    ):
        """Create a StateService object.

        Args:
            project: current meltano Project
            session: the session to use, if using SYSTEMDB state backend.
                The caller is responsible for managing the session lifecycle;
                closing the ``StateService`` only closes the state store
                manager, not the session.
            loader: the loader of the pipeline, if the state is that of a run.
        """
        self.project = project or Project.find()
        self.session = session
        self.loader = loader
        self._state_store_manager: StateStoreManager | None = None

    def __enter__(self) -> Self:
        """Enter the context manager."""
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        """Exit the context manager, closing the state store manager."""
        self.close()

    def close(self) -> None:
        """Close the state store manager, if one was created."""
        if self._state_store_manager is not None:
            self._state_store_manager.close()
            self._state_store_manager = None

    def list_state(self, state_id_pattern: str | None = None) -> dict:
        """List all state found in the db.

        Args:
            state_id_pattern: An optional glob-style pattern of state_ids to search for

        Returns:
            A dict with state_ids as keys and state payloads as values.
        """
        logger.info("Reading state from %s", self.state_store_manager.label)
        return {
            state_id: self.get_state(state_id)
            for state_id in self.state_store_manager.get_state_ids(state_id_pattern)
        }

    def _get_or_create_job(self, job: Job | str) -> Job:
        """If Job is passed, return it. If state_id is passed, create new and return.

        Args:
            job: either an existing Job to modify state for, or a state_id

        Returns:
            A new job with given state_id, or the given Job

        Raises:
            TypeError: if job is not of type Job or str
        """
        if isinstance(job, str):
            now = datetime.datetime.now(datetime.timezone.utc)
            return Job(
                job_name=job,
                state=State.STATE_EDIT,
                started_at=now,
                ended_at=now,
            )

        return job

    @property
    def state_store_manager(self) -> StateStoreManager:
        """Initialize and return the correct StateStoreManager.

        Returns:
            StateStoreManager instance.
        """
        if not self._state_store_manager:
            self._state_store_manager = (
                state_store_manager_for_loader(self.project.settings, self.loader)
                if self.loader
                else state_store_manager_from_project_settings(
                    self.project.settings,
                    self.session,
                )
            )
        return self._state_store_manager

    @staticmethod
    def validate_state(state: dict[str, t.Any]) -> None:
        """Check that the given state str is valid.

        Args:
            state: the state to validate

        Raises:
            InvalidJobStateError: if supplied state is not valid singer state
        """
        if SINGER_STATE_KEY not in state:
            msg = f"{SINGER_STATE_KEY} not found in top level of provided state"
            raise InvalidJobStateError(msg)

    def add_state(
        self,
        job: Job | str,
        new_state: str,
        payload_flags: Payload = Payload.STATE,
        *,
        validate: bool = True,
    ) -> None:
        """Add state for the given Job.

        Args:
            job: either an existing Job or a state_id that future runs may look
                up state for.
            new_state: the state to add for the given job.
            payload_flags: the payload_flags to set for the job
            validate: whether to validate the supplied state
        """
        new_state_dict: dict = json.loads(new_state)
        if validate:
            self.validate_state(new_state_dict)
        state_to_add_to = self._get_or_create_job(job)
        state_to_add_to.payload = new_state_dict
        state_to_add_to.payload_flags = payload_flags
        state_to_add_to.save(self.session)  # type: ignore[arg-type]  # ty:ignore[invalid-argument-type]
        logger.debug(
            "Added to state %s state payload %s",
            state_to_add_to.job_name,
            new_state_dict,
        )
        partial_state = (
            new_state_dict if payload_flags == Payload.INCOMPLETE_STATE else {}
        )
        completed_state = new_state_dict if payload_flags == Payload.STATE else {}
        job_state = MeltanoState(
            state_id=state_to_add_to.job_name,
            partial_state=partial_state,
            completed_state=completed_state,
        )
        try:
            self.state_store_manager.update(job_state)
        except Exception as err:
            msg = "Failed to persist state to the configured state backend"
            raise StatePersistenceError(msg) from err

    def get_state(self, state_id: str) -> dict:
        """Get state for the given state_id.

        Args:
            state_id: The state_id to get state for

        Returns:
            Dict representing state that would be used in the next run.
        """
        logger.info("Reading state from %s", self.state_store_manager.label)
        if state := self.state_store_manager.get(state_id=state_id):
            return json.loads(state.json_merged())
        return {}

    async def get_state_async(self, state_id: str) -> dict:
        """Get state for the given `state_id` inside a running event loop.

        A loader backend starts the loader to read the state. This method runs the
        loader on the event loop, so that `--timeout` and `SIGTERM` can stop it.

        Args:
            state_id: The `state_id` to get state for

        Returns:
            Dict representing state that would be used in the next run.
        """
        logger.info("Reading state from %s", self.state_store_manager.label)
        if isinstance(self.state_store_manager, LoaderStateStoreManager):
            await self.state_store_manager.read_states_async()
        if state := self.state_store_manager.get(state_id=state_id):
            return json.loads(state.json_merged())
        return {}

    def set_state(
        self,
        state_id: str,
        new_state: str,
        *,
        validate: bool = True,
    ) -> None:
        """Set the state for the state_id.

        Args:
            state_id: the state_id to set state for
            new_state: the state to update to
            validate: Whether to validate the supplied state.
        """
        self.add_state(
            state_id,
            new_state,
            payload_flags=Payload.STATE,
            validate=validate,
        )

    def clear_state(self, state_id: str, *, save: bool = True) -> None:  # noqa: ARG002
        """Clear the state for the state_id.

        Args:
            state_id: the state_id to clear state for
            save: Whether to immediately save the state
        """
        self.state_store_manager.clear(state_id)

    def clear_all_states(self) -> int:
        """Clear all states."""
        return self.state_store_manager.clear_all()

    def merge_state(self, state_id_src: str, state_id_dst: str) -> None:
        """Merge state from state_id_src into state_id_dst.

        Args:
            state_id_src: the state_id to get state from
            state_id_dst: the state_id_to merge state onto
        """
        self.merge_states([state_id_src], state_id_dst)

    def merge_states(self, state_ids_src: Sequence[str], state_id_dst: str) -> None:
        """Merge state from each of state_ids_src, in order, into state_id_dst.

        Where two sources set the same key, the later one wins, also when one
        holds an object and the other a plain value. Every source is
        read and checked before anything is written, and the result is written
        to state_id_dst in one update.

        Args:
            state_ids_src: the state_ids to get state from, in merge order
            state_id_dst: the state_id to merge state onto

        Raises:
            TypeError: if state_ids_src is a single string
            ValueError: if no source state_id is given
            InvalidJobStateError: if a source has no state or invalid state
        """
        if isinstance(state_ids_src, str):
            msg = "state_ids_src must be a sequence of state IDs, not a string"
            raise TypeError(msg)
        if not state_ids_src:
            msg = "At least one source state ID is required"
            raise ValueError(msg)

        merged: dict[str, t.Any] = {}
        for state_id_src in state_ids_src:
            state_src = self.get_state(state_id_src)
            if not state_src:
                msg = f"No state found for state ID '{state_id_src}'"
                raise InvalidJobStateError(msg)
            try:
                self.validate_state(state_src)
            except InvalidJobStateError as err:
                msg = f"Invalid state for state ID '{state_id_src}': {err}"
                raise InvalidJobStateError(msg) from err
            _overlay(state_src, merged)

        self.add_state(
            state_id_dst,
            json.dumps(merged),
            payload_flags=Payload.INCOMPLETE_STATE,
        )

    def copy_state(self, state_id_src: str, state_id_dst: str) -> None:
        """Copy state from Job state_id_src onto Job state_id_dst.

        Args:
            state_id_src: the state_id to get state from
            state_id_dst: the state_id_to copy state onto
        """
        self.set_state(state_id_dst, json.dumps(self.get_state(state_id_src)))

    def export_state(self) -> dict[str, dict[str, t.Any]]:
        """Export all states as a mapping preserving the completed/partial split.

        Returns:
            A dict mapping each state_id to ``{"completed": ..., "partial": ...}``.
        """
        logger.info("Exporting state from %s", self.state_store_manager.label)
        return {s.state_id: s.to_dict() for s in self.state_store_manager.get_all()}

    def import_state(self, states: dict[str, dict[str, t.Any]]) -> int:
        """Import states from a mapping, overwriting any existing state.

        Args:
            states: dict mapping state_id to ``{"completed": ..., "partial": ...}``

        Returns:
            The number of states written.
        """
        return self.state_store_manager.set_all(
            MeltanoState(
                state_id=state_id,
                completed_state=entry.get("completed"),
                partial_state=entry.get("partial"),
            )
            for state_id, entry in states.items()
        )

    def move_state(self, state_id_src: str, state_id_dst: str) -> None:
        """Move state from Job state_id_src to Job state_id_dst.

        Args:
            state_id_src: the state_id to get state from and clear
            state_id_dst: the state_id_to move state onto
        """
        self.set_state(state_id_dst, json.dumps(self.get_state(state_id_src)))
        self.clear_state(state_id_src)
