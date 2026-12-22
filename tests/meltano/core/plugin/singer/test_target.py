from __future__ import annotations

import json
import typing as t
from unittest import mock

import pytest

from meltano.core.job import Job, Payload
from meltano.core.plugin import PluginType
from meltano.core.plugin.singer import target as target_module
from meltano.core.plugin.singer.target import BookmarkWriter, merge_state_message
from meltano.core.project_plugins_service import PluginAlreadyAddedException
from meltano.core.state_service import StatePersistenceError, StateService

if t.TYPE_CHECKING:
    from sqlalchemy.orm import Session

    from meltano.core.elt_context import ELTContextBuilder
    from meltano.core.plugin.singer.target import SingerTarget
    from meltano.core.project_add_service import ProjectAddService


@pytest.mark.parametrize(
    ("message", "expected"),
    (
        pytest.param(
            {"type": "STATE", "value": {"bookmarks": {"users": {"id": 2}}}},
            {
                "type": "STATE",
                "value": {"bookmarks": {"users": {"id": 2}, "orders": {"id": 7}}},
            },
            id="state",
        ),
        pytest.param(
            {"type": "RECORD", "stream": "users", "record": {"name": "STATE"}},
            {"type": "RECORD", "stream": "users", "record": {"name": "STATE"}},
            id="record-with-state-text",
        ),
    ),
)
def test_merge_state_message(message: dict, expected: dict) -> None:
    state = {"bookmarks": {"users": {"id": 1}, "orders": {"id": 7}}}
    line = f"{json.dumps(message)}\n".encode()

    merged = merge_state_message(line, state)

    assert json.loads(merged) == expected
    assert state == {"bookmarks": {"users": {"id": 1}, "orders": {"id": 7}}}


class TestBookmarkWriter:
    @pytest.mark.parametrize(
        ("state_line", "expected_state", "writer_payload_flag"),
        (
            pytest.param(
                "test",
                {"singer_state": {"foo": "bar"}},
                Payload.STATE,
                id="invalid_state",
            ),
            pytest.param(
                '{"qux": "quux"}',
                {"singer_state": {"qux": "quux"}},
                Payload.STATE,
                id="valid_state",
            ),
            pytest.param(
                '{"qux": "quux"}',
                {"singer_state": {"foo": "bar", "qux": "quux"}},
                Payload.INCOMPLETE_STATE,
                id="valid_incomplete_state",
            ),
            pytest.param(
                "{}",
                {"singer_state": {"foo": "bar"}},
                Payload.STATE,
                id="empty_state",
            ),
            pytest.param(
                "{}",
                {"singer_state": {"foo": "bar"}},
                Payload.INCOMPLETE_STATE,
                id="empty_incomplete_state",
            ),
            pytest.param(
                "null",
                {"singer_state": {"foo": "bar"}},
                Payload.STATE,
                id="null_state",
            ),
        ),
    )
    @pytest.mark.asyncio
    async def test_writeline(
        self,
        session: Session,
        state_line: str,
        expected_state: dict,
        writer_payload_flag: Payload,
    ) -> None:
        existing_state = {"singer_state": {"foo": "bar"}}
        state_service = StateService(session=session)

        job = Job(job_name="pytest_test_runner", payload=existing_state)
        job.save(session)
        state_service.add_state(job, json.dumps(existing_state))

        writer = BookmarkWriter(
            job,
            session,
            state_service=state_service,
            payload_flag=writer_payload_flag,
        )
        writer.writeline(state_line)

        assert state_service.get_state(job.job_name) == expected_state

    @pytest.mark.asyncio
    async def test_writeline_ignores_empty_state(
        self,
        session: Session,
    ) -> None:
        existing_state = {"singer_state": {"foo": "bar"}}
        state_service = StateService(session=session)

        job = Job(job_name="pytest_test_runner", payload=existing_state)
        job.save(session)
        state_service.add_state(job, json.dumps(existing_state))

        writer = BookmarkWriter(
            job,
            session,
            state_service=state_service,
            payload_flag=Payload.STATE,
        )
        # Log capture depends on how logging is configured, which varies between
        # tests, so assert on the module logger directly.
        with mock.patch.object(target_module, "logger") as mock_logger:
            writer.writeline("{}")

        mock_logger.warning.assert_called_once()
        assert "empty state" in mock_logger.warning.call_args.args[0]
        assert job.payload == existing_state
        assert state_service.get_state(job.job_name) == existing_state

    @pytest.mark.asyncio
    async def test_deferred_writeline(self, session: Session) -> None:
        existing_state = {"singer_state": {"foo": "bar"}}
        state_service = StateService(session=session)

        job = Job(job_name="pytest_test_runner", payload=existing_state)
        job.save(session)
        state_service.add_state(job, json.dumps(existing_state))

        writer = BookmarkWriter(
            job,
            session,
            state_service=state_service,
            payload_flag=Payload.STATE,
            defer=True,
        )
        writer.writeline('{"qux": "quux"}')
        writer.writeline('{"qux": "corge"}')
        writer.writeline("{}")

        assert state_service.get_state(job.job_name) == existing_state

        writer.close()

        assert state_service.get_state(job.job_name) == {
            "singer_state": {"qux": "corge"},
        }

    @pytest.mark.asyncio
    async def test_writeline_raises_on_state_backend_failure(
        self,
        session: Session,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        state_service = StateService(session=session)
        job = Job(job_name="pytest_test_runner", payload={"singer_state": {}})
        job.save(session)

        writer = BookmarkWriter(
            job,
            session,
            state_service=state_service,
            payload_flag=Payload.STATE,
        )

        def _raise_permission_error(
            *_unused_args: object,
            **_unused_kwargs: object,
        ) -> None:
            error_msg = "403 AuthorizationPermissionMismatch"
            raise PermissionError(error_msg)

        monkeypatch.setattr(
            state_service.state_store_manager,
            "update",
            _raise_permission_error,
        )

        with pytest.raises(StatePersistenceError) as err_info:
            writer.writeline('{"qux": "quux"}')

        assert isinstance(err_info.value.__cause__, PermissionError)
        assert "AuthorizationPermissionMismatch" in str(err_info.value.__cause__)


class TestSingerTarget:
    @pytest.fixture
    def subject(self, project_add_service: ProjectAddService):
        try:
            return project_add_service.add(PluginType.LOADERS, "target-mock")
        except PluginAlreadyAddedException as err:
            return err.plugin

    @pytest.mark.asyncio
    async def test_exec_args(self, subject, session, plugin_invoker_factory) -> None:
        invoker = plugin_invoker_factory(subject)
        async with invoker.prepared(session):
            assert subject.exec_args(invoker) == ["--config", invoker.files["config"]]

    @pytest.mark.asyncio
    async def test_setup_bookmark_writer(
        self,
        subject: SingerTarget,
        session,
        plugin_invoker_factory,
        elt_context_builder: ELTContextBuilder,
    ) -> None:
        job = Job(job_name="pytest_test_runner")

        # test noop run outside of pipeline context
        invoker = plugin_invoker_factory(subject, context=None)
        async with invoker.prepared(session):
            subject.setup_bookmark_writer(invoker)
            assert invoker.output_handlers is None

        # test noop run with job but no session
        elt_context = (
            elt_context_builder.with_session(None)
            .with_loader(subject.name)
            .with_job(job)
            .context()
        )

        invoker = plugin_invoker_factory(subject, context=elt_context)
        async with invoker.prepared(session):
            subject.setup_bookmark_writer(invoker)
            assert invoker.output_handlers is None

        # test noop run with session but no job
        elt_context = (
            elt_context_builder.with_session(session)
            .with_loader(subject.name)
            .with_job(None)
            .context()
        )

        invoker = plugin_invoker_factory(subject, context=elt_context)
        async with invoker.prepared(session):
            subject.setup_bookmark_writer(invoker)
            assert invoker.output_handlers is None

        # test running inside of pipeline context
        elt_context = (
            elt_context_builder.with_session(session)
            .with_loader(subject.name)
            .with_job(job)
            .context()
        )

        invoker = plugin_invoker_factory(subject, context=elt_context)
        async with invoker.prepared(session):
            subject.setup_bookmark_writer(invoker)
            assert len(invoker.output_handlers.get(invoker.StdioSource.STDOUT)) == 1
            assert (
                invoker.output_handlers.get(invoker.StdioSource.STDOUT)[0].payload_flag
                is Payload.STATE
            )

        # test w/ incomplete state (requires a filter and full refresh)
        elt_context = (
            elt_context_builder.with_session(session)
            .with_loader(subject.name)
            .with_job(job)
            .with_select_filter(["entity", "!other_entity"])
            .with_full_refresh(full_refresh=True)
            .context()
        )

        invoker = plugin_invoker_factory(subject, context=elt_context)
        async with invoker.prepared(session):
            subject.setup_bookmark_writer(invoker)
            assert len(invoker.output_handlers.get(invoker.StdioSource.STDOUT)) == 1
            assert (
                invoker.output_handlers.get(invoker.StdioSource.STDOUT)[0].payload_flag
                is Payload.INCOMPLETE_STATE
            )
