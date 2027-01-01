from __future__ import annotations

import json
import logging
import os
import tempfile
import typing as t
import uuid
from pathlib import Path
from unittest import mock
from unittest.mock import AsyncMock

import pytest

from meltano.core.block.blockset import BlockSetValidationError
from meltano.core.block.extract_load import (
    ELBContext,
    ELBContextBuilder,
    ExtractLoadBlocks,
    generate_state_id,
)
from meltano.core.block.ioblock import IOBlock
from meltano.core.block.singer import SingerBlock
from meltano.core.constants import STATE_ID_COMPONENT_DELIMITER
from meltano.core.environment import Environment
from meltano.core.job import Job, Payload, State
from meltano.core.logging import OutputLogger
from meltano.core.plugin import PluginType
from meltano.core.plugin_invoker import PluginInvoker
from meltano.core.project_plugins_service import PluginAlreadyAddedException
from meltano.core.runner import RunnerError
from meltano.core.runner.singer import SingerRunner

if t.TYPE_CHECKING:
    import sys

    from meltano.core.plugin.project_plugin import ProjectPlugin
    from meltano.core.project import Project

    if sys.version_info >= (3, 13):
        from collections.abc import Generator
    else:
        from typing_extensions import Generator

TEST_STATE_ID = "test_job"
MOCK_STATE_MESSAGE = json.dumps({"type": "STATE"})
MOCK_RECORD_MESSAGE = json.dumps({"type": "RECORD"})


def create_plugin_files(config_dir: Path, plugin: ProjectPlugin):
    for file in plugin.config_files.values():
        Path(os.path.join(config_dir, file)).touch()  # noqa: PTH118

    return config_dir


@pytest.fixture
def test_job(session) -> Job:
    return Job(
        job_name=TEST_STATE_ID,
        state=State.SUCCESS,
        payload_flags=Payload.STATE,
        payload={"singer_state": {"bookmarks": []}},
    ).save(session)


@pytest.fixture
def output_logger() -> OutputLogger:
    return OutputLogger("test.log")


@pytest.fixture
def elb_context(project, session, test_job, output_logger) -> ELBContext:
    return ELBContext(
        project=project,
        session=session,
        job=test_job,
        base_output_logger=output_logger,
    )


class TestELBContextBuilder:
    @pytest.fixture
    def target_postgres(self, project_add_service):
        try:
            return project_add_service.add(PluginType.LOADERS, "target-postgres")
        except PluginAlreadyAddedException as err:
            return err.plugin

    @pytest.mark.usefixtures("target")
    def test_builder_returns_elb_context(self, project, session, tap) -> None:
        """Ensure that builder is returning ELBContext and not itself."""
        builder = ELBContextBuilder(project)
        builder.session = session

        assert isinstance(builder.context(), ELBContext)
        assert isinstance(builder.make_block(tap).invoker.context, ELBContext)

    def test_make_block_returns_valid_singer_block(
        self,
        project,
        session,
        tap,
        target,
    ) -> None:
        """Ensure that calling make_block returns a valid SingerBlock."""
        builder = ELBContextBuilder(project)
        builder.session = session

        block = builder.make_block(tap)
        assert block.string_id == tap.name
        assert block.producer
        assert not block.consumer

        block = builder.make_block(target)
        assert block.string_id == target.name
        assert block.consumer
        assert not block.producer

    def test_make_block_tracks_envs(self, project, session, tap, target) -> None:
        """Ensure that calling make_block correctly stacks env vars."""
        builder = ELBContextBuilder(project)
        builder.session = session

        block = builder.make_block(tap)
        assert block.string_id == tap.name
        initial_dict = builder._env.copy()

        block2 = builder.make_block(target)
        assert block2.string_id == target.name
        assert initial_dict.items() <= builder._env.items()
        assert builder._env.items() >= block.context.env.items()
        assert builder._env.items() >= block2.context.env.items()

    @pytest.mark.asyncio
    async def test_validate_envs(self, project, session, tap, target_postgres) -> None:
        """Ensure that expected environment variables are present."""
        builder = ELBContextBuilder(project)
        builder.session = session

        block = builder.make_block(tap)
        assert block.string_id == tap.name
        assert block.producer
        assert not block.consumer

        async with block.invoker.prepared(session):
            tap_env = block.invoker.env()

        assert tap_env["MELTANO_EXTRACTOR_NAME"] == tap.name
        assert tap_env["MELTANO_EXTRACTOR_NAMESPACE"] == tap.namespace
        assert tap_env["MELTANO_EXTRACTOR_VARIANT"] == tap.variant

        block = builder.make_block(target_postgres)
        assert block.string_id == target_postgres.name
        assert block.consumer
        assert not block.producer

        async with block.invoker.prepared(session):
            target_env = block.invoker.env()

        assert target_env["MELTANO_LOADER_NAME"] == target_postgres.name
        assert target_env["MELTANO_LOADER_NAMESPACE"] == target_postgres.namespace
        assert target_env["MELTANO_LOADER_VARIANT"] == target_postgres.variant

        assert target_env["MELTANO_LOAD_HOST"] == os.getenv(
            "TARGET_POSTGRES_HOST",
            "localhost",
        )

        assert (
            target_env["MELTANO_LOAD_DEFAULT_TARGET_SCHEMA"]
            == target_env["MELTANO_EXTRACT__LOAD_SCHEMA"]
            == target_env["MELTANO_EXTRACTOR_NAMESPACE"]
        )


class TestExtractLoadBlocks:
    @pytest.mark.asyncio
    async def test_job_heartbeat_interval(
        self,
        project,
        session,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setenv("MELTANO_JOB_HEARTBEAT_INTERVAL", "30")
        project.refresh(environment=Environment(name="test"))
        job = Job(job_name="configured-heartbeat")
        context = ELBContext(
            project=project,
            session=session,
            job=job,
            update_state=False,
        )
        blocks = ExtractLoadBlocks(context, ())

        with (
            mock.patch.object(job, "run", wraps=job.run) as run_job,
            mock.patch.object(blocks, "execute", new_callable=AsyncMock),
        ):
            await blocks.run_with_job()

        run_job.assert_called_once_with(session, heartbeat_interval=30)

    @pytest.fixture
    def log_level_debug(self):
        # Set the intermediate logger rather than root: pytest's catching_logs
        # overrides root to log_level (INFO) during the test call, which would
        # suppress DEBUG even after setting root to DEBUG in fixture setup.
        logger = logging.getLogger("meltano.plugin.stdout")  # noqa: TID251
        orig = logger.level
        logger.setLevel(logging.DEBUG)
        try:
            yield
        finally:
            logger.setLevel(orig)

    @pytest.fixture
    def log(self, tmp_path: Path) -> Generator[t.IO[str]]:
        with tempfile.NamedTemporaryFile(mode="w+", dir=tmp_path) as file:
            yield file

    @pytest.fixture
    def tap_config_dir(self, tmp_path: Path, tap) -> Path:
        create_plugin_files(tmp_path, tap)
        return tmp_path

    @pytest.fixture
    def mapper_config_dir(self, tmp_path: Path, tap) -> Path:
        create_plugin_files(tmp_path, tap)
        return tmp_path

    @pytest.fixture
    def target_config_dir(self, tmp_path: Path, target) -> Path:
        create_plugin_files(tmp_path, target)
        return tmp_path

    @pytest.fixture
    def subject(self, session, elb_context):
        Job(
            job_name=TEST_STATE_ID,
            state=State.SUCCESS,
            payload_flags=Payload.STATE,
            payload={"singer_state": {"bookmarks": []}},
        ).save(session)

        return SingerRunner(elb_context)

    @pytest.fixture
    def process_mock_factory(self):
        def _factory(name):
            process_mock = mock.Mock()
            process_mock.name = name
            process_mock.wait = AsyncMock(return_value=0)
            return process_mock

        return _factory

    @pytest.fixture
    def tap_process(self, process_mock_factory, tap):
        tap = process_mock_factory(tap)
        tap.stdout.readline = AsyncMock(return_value="{}")
        tap.wait = AsyncMock(return_value=0)
        return tap

    @pytest.fixture
    def mapper_process(self, process_mock_factory, mapper):
        mapper = process_mock_factory(mapper)
        mapper.stdout.readline = AsyncMock(return_value="{}")
        mapper.wait = AsyncMock(return_value=0)
        return mapper

    @pytest.fixture
    def target_process(self, process_mock_factory, target):
        target = process_mock_factory(target)
        target.stdout.readline = AsyncMock(return_value="{}")
        target.wait = AsyncMock(return_value=0)
        return target

    @pytest.mark.usefixtures("log_level_debug")
    def test_log_level_debug_affects_invoker_logger(
        self,
        tap,
        tap_config_dir,
        plugin_invoker_factory,
    ) -> None:
        """log_level_debug must enable DEBUG on the logger _link_io checks.

        If the fixture stops covering the right logger namespace or the logger
        name constructed by get_logger changes, this test fails immediately
        rather than silently omitting the stdout link in test_link_io.
        """
        invoker = plugin_invoker_factory(tap, config_dir=tap_config_dir)
        assert invoker.get_logger("stdout", "stdlib").isEnabledFor(logging.DEBUG)

    @pytest.mark.asyncio
    @pytest.mark.usefixtures("session", "subject", "log", "log_level_debug")
    async def test_link_io(
        self,
        tap_config_dir,
        target_config_dir,
        mapper_config_dir,
        tap,
        target,
        mapper,
        tap_process,
        target_process,
        mapper_process,
        plugin_invoker_factory,
        elb_context,
    ) -> None:
        tap_process.stderr.at_eof.side_effect = (True,)
        tap_process.stdout.at_eof.side_effect = (False, False, True)
        tap_process.stdout.readline = AsyncMock(
            side_effect=(
                b"%b" % json.dumps({"key": "value"}).encode(),
                b"%b" % MOCK_RECORD_MESSAGE.encode(),
            ),
        )

        mapper_process.stderr.at_eof.side_effect = (True,)
        mapper_process.stdout.at_eof.side_effect = (False, False, True)
        mapper_process.stdout.readline = AsyncMock(
            side_effect=(
                b"%b" % json.dumps({"key": "mapper-mocked-value"}).encode(),
                b"%b" % MOCK_RECORD_MESSAGE.encode(),
            ),
        )

        tap_invoker = plugin_invoker_factory(tap, config_dir=tap_config_dir)
        mapper_invoker = plugin_invoker_factory(mapper, config_dir=mapper_config_dir)
        target_invoker = plugin_invoker_factory(target, config_dir=target_config_dir)

        invoke_async = AsyncMock(
            side_effect=(tap_process, mapper_process, target_process),
        )
        with mock.patch.object(PluginInvoker, "invoke_async", new=invoke_async):
            blocks = (
                SingerBlock(
                    block_ctx=elb_context,
                    project=elb_context.project,
                    plugin_invoker=tap_invoker,
                    plugin_args=[],
                ),
                SingerBlock(
                    block_ctx=elb_context,
                    project=elb_context.project,
                    plugin_invoker=mapper_invoker,
                    plugin_args=[],
                ),
                SingerBlock(
                    block_ctx=elb_context,
                    project=elb_context.project,
                    plugin_invoker=target_invoker,
                    plugin_args=[],
                ),
            )

            elb = ExtractLoadBlocks(elb_context, blocks)
            elb.validate_set()

            for block in elb.blocks:
                await block.pre(elb.context)
                await block.start()

            await elb._link_io()

            # Explicitly check the counts of each block's output to ensure they
            # are linked count is going to be logger + 1 for next blocks stdin
            assert len(elb.blocks[0].outputs) == 2

            # block0 should write output to block1 stdin
            assert elb.blocks[1].stdin in elb.blocks[0].outputs

            assert len(elb.blocks[2].outputs) == 1  # logger only
            # block1 should write output to block2 stdin
            assert elb.blocks[2].stdin in elb.blocks[1].outputs

            # block2 should write output to logger and no where else
            assert len(elb.blocks[2].outputs) == 1

    @pytest.mark.asyncio
    @pytest.mark.usefixtures("session", "subject", "log")
    async def test_extract_load_block(
        self,
        tap_config_dir,
        target_config_dir,
        mapper_config_dir,
        tap,
        target,
        mapper,
        tap_process,
        target_process,
        mapper_process,
        plugin_invoker_factory,
        elb_context,
    ) -> None:
        tap_process.stderr.at_eof.side_effect = (True,)
        tap_process.stdout.at_eof.side_effect = (False, False, True)
        tap_process.stdout.readline = AsyncMock(
            side_effect=(
                b"%b" % json.dumps({"key": "value"}).encode(),
                b"%b" % MOCK_RECORD_MESSAGE.encode(),
            ),
        )

        mapper_process.stderr.at_eof.side_effect = (True,)
        mapper_process.stdout.at_eof.side_effect = (False, False, True)
        mapper_process.stdout.readline = AsyncMock(
            side_effect=(
                b"%b" % json.dumps({"key": "mapper-value"}).encode(),
                b"%b" % MOCK_RECORD_MESSAGE.encode(),
            ),
        )

        tap_invoker = plugin_invoker_factory(tap, config_dir=tap_config_dir)
        mapper_invoker = plugin_invoker_factory(mapper, config_dir=mapper_config_dir)
        target_invoker = plugin_invoker_factory(target, config_dir=target_config_dir)

        invoke_async = AsyncMock(
            side_effect=(tap_process, mapper_process, target_process),
        )
        with mock.patch.object(PluginInvoker, "invoke_async", new=invoke_async):
            blocks = (
                SingerBlock(
                    block_ctx=elb_context,
                    project=elb_context.project,
                    plugin_invoker=tap_invoker,
                    plugin_args=[],
                ),
                SingerBlock(
                    block_ctx=elb_context,
                    project=elb_context.project,
                    plugin_invoker=mapper_invoker,
                    plugin_args=[],
                ),
                SingerBlock(
                    block_ctx=elb_context,
                    project=elb_context.project,
                    plugin_invoker=target_invoker,
                    plugin_args=[],
                ),
            )

            elb = ExtractLoadBlocks(elb_context, blocks)
            elb.validate_set()
            await elb.run()

            assert tap_process.wait.called
            assert tap_process.stdout.readline.called

            assert mapper_process.wait.called
            assert mapper_process.stdout.readline.called
            assert mapper_process.stdin.writeline.called

            assert target_process.wait.called
            assert target_process.stdin.writeline.called

            # sanity check to verify that we saw mapper output and not tap output
            first_write = target_process.stdin.writeline.call_args_list[0]
            assert "mapper" in first_write[0][0]

    @pytest.mark.asyncio
    @pytest.mark.usefixtures("session", "subject")
    async def test_elb_validation(
        self,
        tap_config_dir,
        target_config_dir,
        tap,
        target,
        tap_process,
        target_process,
        plugin_invoker_factory,
        elb_context,
    ) -> None:
        tap_process.stderr.at_eof.side_effect = (True,)
        tap_process.stdout.at_eof.side_effect = (False, False, True)
        tap_process.stdout.readline = AsyncMock(
            side_effect=(
                b"%b" % json.dumps({"key": "value"}).encode(),
                b"%b" % MOCK_RECORD_MESSAGE.encode(),
            ),
        )

        tap_invoker = plugin_invoker_factory(tap, config_dir=tap_config_dir)
        target_invoker = plugin_invoker_factory(target, config_dir=target_config_dir)

        invoke_async = AsyncMock(side_effect=(tap_process, target_process))
        with mock.patch.object(PluginInvoker, "invoke_async", new=invoke_async):
            blocks = (
                SingerBlock(
                    block_ctx=elb_context,
                    project=elb_context.project,
                    plugin_invoker=tap_invoker,
                    plugin_args=[],
                ),
            )

            elb = ExtractLoadBlocks(elb_context, blocks)

            with pytest.raises(
                BlockSetValidationError,
                match=r"^.*: last block in set should not be a producer",
            ):
                elb.validate_set()

            blocks = (
                SingerBlock(
                    block_ctx=elb_context,
                    project=elb_context.project,
                    plugin_invoker=target_invoker,
                    plugin_args=[],
                ),
                SingerBlock(
                    block_ctx=elb_context,
                    project=elb_context.project,
                    plugin_invoker=tap_invoker,
                    plugin_args=[],
                ),
            )
            elb = ExtractLoadBlocks(elb_context, blocks)
            with pytest.raises(
                BlockSetValidationError,
                match=r"^.*: first block in set should not be consumer",
            ):
                elb.validate_set()

            blocks = (
                SingerBlock(
                    block_ctx=elb_context,
                    project=elb_context.project,
                    plugin_invoker=tap_invoker,
                    plugin_args=[],
                ),
                SingerBlock(
                    block_ctx=elb_context,
                    project=elb_context.project,
                    plugin_invoker=tap_invoker,
                    plugin_args=[],
                ),
                SingerBlock(
                    block_ctx=elb_context,
                    project=elb_context.project,
                    plugin_invoker=target_invoker,
                    plugin_args=[],
                ),
            )
            elb = ExtractLoadBlocks(elb_context, blocks)
            with pytest.raises(
                BlockSetValidationError,
                match=r"^.*: intermediate blocks must be producers AND consumers",
            ):
                elb.validate_set()

    @pytest.mark.asyncio
    @pytest.mark.usefixtures("session", "subject")
    async def test_elb_with_job_context(
        self,
        tap_config_dir,
        mapper_config_dir,
        target_config_dir,
        tap,
        mapper,
        target,
        tap_process,
        mapper_process,
        target_process,
        plugin_invoker_factory,
        elb_context,
        project,
    ) -> None:
        tap_process.stderr.at_eof.side_effect = (True,)
        tap_process.stdout.at_eof.side_effect = (False, False, True)
        tap_process.stdout.readline = AsyncMock(
            side_effect=(
                b"%b" % json.dumps({"key": "value"}).encode(),
                b"%b" % MOCK_RECORD_MESSAGE.encode(),
            ),
        )

        mapper_process.stderr.at_eof.side_effect = (True,)
        mapper_process.stdout.at_eof.side_effect = (False, False, True)
        mapper_process.stdout.readline = AsyncMock(
            side_effect=(
                b"%b" % json.dumps({"key": "mapper-value"}).encode(),
                b"%b" % MOCK_RECORD_MESSAGE.encode(),
            ),
        )

        tap_invoker = plugin_invoker_factory(tap, config_dir=tap_config_dir)
        mapper_invoker = plugin_invoker_factory(mapper, config_dir=mapper_config_dir)
        target_invoker = plugin_invoker_factory(target, config_dir=target_config_dir)

        project.refresh(environment=Environment(name="test"))

        invoke_async = AsyncMock(
            side_effect=(tap_process, mapper_process, target_process),
        )
        with mock.patch.object(PluginInvoker, "invoke_async", new=invoke_async):
            blocks = (
                SingerBlock(
                    block_ctx=elb_context,
                    project=elb_context.project,
                    plugin_invoker=tap_invoker,
                    plugin_args=[],
                ),
                SingerBlock(
                    block_ctx=elb_context,
                    project=elb_context.project,
                    plugin_invoker=mapper_invoker,
                    plugin_args=[],
                ),
                SingerBlock(
                    block_ctx=elb_context,
                    project=elb_context.project,
                    plugin_invoker=target_invoker,
                    plugin_args=[],
                ),
            )

            elb = ExtractLoadBlocks(elb_context, blocks)
            elb.validate_set()

            assert elb.context.job.job_name == "test:tap-mock-to-target-mock"

            # Just to be sure, we double-check that state_id is the same for each block
            for block in blocks:
                assert block.context.job.job_name == "test:tap-mock-to-target-mock"

            elb.run_with_job = AsyncMock()

            await elb.run()
            assert elb.run_with_job.call_count == 1

    def test_custom_run_id(
        self,
        tap,
        target,
        project_with_environment: Project,
    ) -> None:
        run_id = uuid.UUID("12345678-1234-5678-1234-567812345678")
        builder = ELBContextBuilder(project_with_environment).with_run_id(run_id)
        assert builder._run_id == run_id

        elb_context = builder.context()
        tap_block = builder.make_block(tap)
        target_block = builder.make_block(target)
        extract_load_blocks = ExtractLoadBlocks(elb_context, (tap_block, target_block))
        assert extract_load_blocks.context.update_state
        assert extract_load_blocks.context.job is not None
        assert extract_load_blocks.context.job.run_id == run_id

    def test_no_state_update_resolves_state_id_without_job(
        self,
        tap,
        target,
        project_with_environment: Project,
    ) -> None:
        # `--no-state-update` must still resolve the state ID and loader so
        # saved state can be read, but must not create a job, since the job
        # is what enables state saving.
        builder = ELBContextBuilder(project_with_environment).with_no_state_update(
            no_state_update=True,
        )
        elb_context = builder.context()
        tap_block = builder.make_block(tap)
        target_block = builder.make_block(target)
        extract_load_blocks = ExtractLoadBlocks(elb_context, (tap_block, target_block))

        assert not extract_load_blocks.context.update_state
        assert extract_load_blocks.context.job is None
        assert extract_load_blocks.context.state_id == "dev:tap-mock-to-target-mock"


class TestExtractLoadUtils:
    def test_generate_state_id(self) -> None:
        block1 = mock.Mock(spec=IOBlock)
        block1.string_id = "block1"

        block2 = mock.Mock(spec=IOBlock)
        block2.string_id = "block2"

        project = mock.Mock()
        project.environment = Environment(name="test")

        # Verify that a state ID is generated correctly given an active
        # environment and optional suffix.
        assert (
            generate_state_id(project, None, block1, block2) == "test:block1-to-block2"
        )
        assert (
            generate_state_id(project, "suffix", block1, block2)
            == "test:block1-to-block2:suffix"
        )

    def test_generate_state_id_no_environment(self) -> None:
        block1 = mock.Mock(spec=IOBlock)
        block1.string_id = "block1"

        block2 = mock.Mock(spec=IOBlock)
        block2.string_id = "block2"

        project = mock.Mock()
        project.environment = None

        # Verify an error is raised when attempting to generate a state ID
        # with no active environment.
        with pytest.raises(RunnerError):
            generate_state_id(project, None, block1, block2)

    def test_generate_state_id_component_contains_delimiter(self) -> None:
        block1 = mock.Mock(spec=IOBlock)
        block1.string_id = "block1"

        block2 = mock.Mock(spec=IOBlock)
        block2.string_id = "block2"

        project = mock.Mock()
        project.environment = Environment(name="test")

        # Verify an error is raised when attempting to generate a state ID
        # with a component that contains the defined delimiter string.
        with pytest.raises(RunnerError):
            generate_state_id(project, STATE_ID_COMPONENT_DELIMITER, block1, block2)
