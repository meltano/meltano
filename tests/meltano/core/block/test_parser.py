from __future__ import annotations

import typing as t
from unittest import mock

import pytest
import structlog
from sqlalchemy.orm import Session

from meltano.core.block.block_parser import BlockParser, is_command_block
from meltano.core.block.blockset import BlockSetValidationError
from meltano.core.block.extract_load import ExtractLoadBlocks
from meltano.core.task_sets import TaskSets

if t.TYPE_CHECKING:
    from collections.abc import Generator

    from meltano.core.plugin.project_plugin import ProjectPlugin
    from meltano.core.project import Project
    from meltano.core.task_sets_service import TaskSetsService


class TestParserUtils:
    def test_is_command_block(self, tap, dbt) -> None:
        assert not is_command_block(tap)
        assert is_command_block(dbt)


class TestBlockParserSessions:
    @pytest.fixture
    def logger(self) -> structlog.BoundLogger:
        return structlog.getLogger("test")

    @pytest.mark.usefixtures("tap", "target")
    def test_close_sessions_extract_load(self, project, logger, tap, target) -> None:
        parser = BlockParser(logger, project, [tap.name, target.name])
        with mock.patch.object(Session, "close", autospec=True) as close:
            assert len(list(parser.find_blocks(0))) == 1
            close.assert_not_called()

            parser.close_sessions()
            assert close.call_count == 1

            # Sessions are only closed once
            parser.close_sessions()
            assert close.call_count == 1

    @pytest.mark.usefixtures("dbt")
    def test_close_sessions_plugin_command(self, project, logger) -> None:
        parser = BlockParser(logger, project, ["dbt:run"])
        with mock.patch.object(Session, "close", autospec=True) as close:
            assert len(list(parser.find_blocks(0))) == 1
            close.assert_not_called()

            parser.close_sessions()
            # The command's own session, and that of the extract-load context
            # builder that was created while looking for an extract-load set
            assert close.call_count == 2

    @pytest.mark.usefixtures("tap", "target")
    def test_close_sessions_after_parse_error(
        self,
        project,
        logger,
        tap,
        target,
    ) -> None:
        # The second extractor has no loader, so parsing fails after the first
        # extract-load set was built
        parser = BlockParser(logger, project, [tap.name, target.name, tap.name])
        with mock.patch.object(Session, "close", autospec=True) as close:
            with pytest.raises(BlockSetValidationError):
                list(parser.find_blocks(0))

            close.assert_not_called()

            parser.close_sessions()
            # One session per extract-load set, including the incomplete one
            assert close.call_count == 2


class TestBlockParserStateIdSuffix:
    @pytest.fixture
    def base_state_id(
        self,
        project: Project,
        tap: ProjectPlugin,
        target: ProjectPlugin,
    ) -> Generator[str]:
        previous_environment = project.environment
        project.activate_environment("dev")
        yield f"dev:{tap.name}-to-{target.name}"
        project.environment = previous_environment

    @pytest.fixture
    def add_job(
        self,
        task_sets_service: TaskSetsService,
        tap: ProjectPlugin,
        target: ProjectPlugin,
    ) -> Generator[t.Callable[[str, str | None], None]]:
        names: list[str] = []

        def _add_job(name: str, state_id_suffix: str | None) -> None:
            task_sets_service.add(
                TaskSets(
                    name=name,
                    tasks=[f"{tap.name} {target.name}"],
                    state_id_suffix=state_id_suffix,
                ),
            )
            names.append(name)

        yield _add_job

        for name in names:
            task_sets_service.remove(name)

    def state_ids(
        self,
        project: Project,
        blocks: list[str],
        state_id_suffix: str | None = None,
    ) -> list[str]:
        parser = BlockParser(
            structlog.getLogger("test"),
            project,
            blocks,
            state_id_suffix=state_id_suffix,
        )
        try:
            state_ids = []
            for block in parser.find_blocks():
                assert isinstance(block, ExtractLoadBlocks)
                assert block.context.job is not None
                state_ids.append(block.context.job.job_name)
            return state_ids
        finally:
            parser.close_sessions()

    @pytest.mark.parametrize(
        ("cli_suffix", "job_suffix", "environment_suffix", "expected"),
        (
            pytest.param(None, None, None, "", id="none"),
            pytest.param(None, "job", None, ":job", id="job"),
            pytest.param(None, None, "env", ":env", id="environment"),
            pytest.param(None, "job", "env", ":job", id="job-over-environment"),
            pytest.param("cli", "job", "env", ":cli", id="cli-over-job"),
        ),
    )
    def test_precedence(
        self,
        project: Project,
        base_state_id: str,
        add_job: t.Callable[[str, str | None], None],
        monkeypatch: pytest.MonkeyPatch,
        cli_suffix: str | None,
        job_suffix: str | None,
        environment_suffix: str | None,
        expected: str,
    ) -> None:
        add_job("suffix-job", job_suffix)

        # Undone before the job is removed, which would save it to `meltano.yml`
        with monkeypatch.context() as mp:
            mp.setattr(project.environment, "state_id_suffix", environment_suffix)
            state_ids = self.state_ids(project, ["suffix-job"], cli_suffix)

        assert state_ids == [f"{base_state_id}{expected}"]

    def test_each_job_uses_its_own_suffix(
        self,
        project: Project,
        base_state_id: str,
        add_job: t.Callable[[str, str | None], None],
        tap: ProjectPlugin,
        target: ProjectPlugin,
    ) -> None:
        add_job("job-a", "a")
        add_job("job-b", "b")
        add_job("job-none", None)

        blocks = ["job-a", tap.name, target.name, "job-b", "job-none"]
        assert self.state_ids(project, blocks) == [
            f"{base_state_id}:a",
            base_state_id,
            f"{base_state_id}:b",
            base_state_id,
        ]

    def test_expands_env_vars(
        self,
        project: Project,
        base_state_id: str,
        add_job: t.Callable[[str, str | None], None],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setenv("TEST_JOB_SUFFIX", "expanded")
        add_job("env-var-job", "job-${TEST_JOB_SUFFIX}")

        assert self.state_ids(project, ["env-var-job"]) == [
            f"{base_state_id}:job-expanded",
        ]
