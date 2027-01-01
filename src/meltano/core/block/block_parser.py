"""Utilities for parsing string lists of plugins.

Turns string lists of plugins into `BlockSet` and `PluginCommand` instances.
"""

from __future__ import annotations

import typing as t

import click

from meltano.core._state import StateStrategy
from meltano.core.block.blockset import BlockSet, BlockSetValidationError
from meltano.core.block.extract_load import ELBContextBuilder, ExtractLoadBlocks
from meltano.core.block.plugin_command import plugin_command_invoker
from meltano.core.block.singer import CONSUMERS
from meltano.core.plugin import PluginType
from meltano.core.plugin.error import PluginNotFoundError
from meltano.core.settings_service import FeatureFlags
from meltano.core.task_sets_service import TaskSetsService
from meltano.core.utils import EnvVarMissingBehavior, expand_env_vars

if t.TYPE_CHECKING:
    import sys
    import uuid

    import structlog
    from sqlalchemy.orm import Session

    from meltano.core.block.plugin_command import InvokerCommand
    from meltano.core.block.singer import SingerBlock
    from meltano.core.plugin.project_plugin import ProjectPlugin
    from meltano.core.project import Project
    from meltano.core.task_sets import TaskSets

    if sys.version_info >= (3, 13):
        from collections.abc import Generator
    else:
        from typing_extensions import Generator


def is_command_block(plugin: ProjectPlugin) -> bool:
    """Check if a plugin is a command block.

    Args:
        plugin: Plugin to check.

    Returns:
        True if plugin is a command block.
    """
    return plugin.type not in {
        PluginType.EXTRACTORS,
        PluginType.LOADERS,
        PluginType.MAPPERS,
    }


def validate_block_sets(
    log: structlog.BoundLogger,
    blocks: list[InvokerCommand | ExtractLoadBlocks],
) -> bool:
    """Perform validation of all blocks in a list that implement the BlockSet interface.

    Args:
        log: Logger to use in the event of a validation error.
        blocks: A list of blocks.

    Returns:
        True if all blocks are valid, False otherwise.
    """
    for idx, blk in enumerate(blocks):
        if isinstance(blk, BlockSet):
            log.debug("validating ExtractLoadBlock.", set_number=idx)
            try:
                blk.validate_set()
            except Exception as err:  # noqa: BLE001
                log.error("Validation failed.", err=err)  # noqa: TRY400
                return False
    return True


class BlockParser:  # noqa: D101
    def __init__(
        self,
        log: structlog.BoundLogger,
        project: Project,
        blocks: list[str],
        *,
        full_refresh: bool | None = False,
        refresh_catalog: bool | None = False,
        no_state_update: bool | None = False,
        force: bool | None = False,
        state_id_suffix: str | None = None,
        state_strategy: StateStrategy = StateStrategy.auto,
        run_id: uuid.UUID | None = None,
    ):
        """Parse a meltano run command invocation into a list of blocks.

        Args:
            log: Logger to use.
            project: Project to use.
            blocks: List of block names to parse.
            full_refresh: Whether to perform a full refresh (applies to all
                found sets).
            refresh_catalog: Whether to ignore cached catalog.
            no_state_update: Whether to run with or without state updates.
            force: Whether to force a run if a job is already running (applies
                to all found sets).
            state_id_suffix: State ID suffix to use for all found sets. Takes
                precedence over the suffix of a job.
            state_strategy: Strategy to use for state evolution.
            run_id: Custom run ID to use.

        Raises:
            ClickException: If a block name is not found.
        """
        self.log = log
        self.project = project

        self._full_refresh = full_refresh
        self._refresh_catalog = refresh_catalog
        self._no_state_update = no_state_update
        self._force = force
        self._state_id_suffix = state_id_suffix
        self._plugins: list[ProjectPlugin] = []
        self._job_state_id_suffixes: list[str | None] = []
        self._commands: dict[int, str] = {}
        self._mappings_ref: dict[int, str] = {}
        self._state_strategy = state_strategy
        self._run_id = run_id
        self._sessions: list[Session] = []

        task_sets_service: TaskSetsService = TaskSetsService(project)

        expanded_blocks = self._expand_jobs(blocks, task_sets_service)

        for idx, (name, job_state_id_suffix) in enumerate(expanded_blocks):
            try:
                parsed_name, command_name = name.split(":")
            except ValueError:
                parsed_name = name
                command_name = None

            try:
                plugin = self.project.plugins.find_plugin(parsed_name)
            except PluginNotFoundError as e:
                raise click.ClickException(f"Block {name} not found") from e  # noqa: EM102, TRY003

            if plugin and task_sets_service.exists(name):
                raise click.ClickException(  # noqa: TRY003
                    f"Ambiguous reference to '{name}' which matches a job "  # noqa: EM102
                    "name AND a plugin name.",
                )

            if plugin.type == PluginType.MAPPERS:
                self._mappings_ref[idx] = parsed_name

            self._plugins.append(plugin)
            self._job_state_id_suffixes.append(job_state_id_suffix)
            if command_name:
                self._commands[idx] = command_name
                self.log.debug(
                    "plugin command added for execution",
                    commands=self._commands,
                    command_name=command_name,
                    plugin_name=parsed_name,
                )

            self.log.debug("found plugin in cli invocation", plugin_name=plugin.name)

    @property
    def plugins(self) -> list[ProjectPlugin]:
        """The list of plugins in the block."""
        return self._plugins

    def _expand_jobs(
        self,
        blocks: list[str],
        task_sets: TaskSetsService,
    ) -> list[tuple[str, str | None]]:
        """Expand any jobs present in a list of blocks into their raw block names.

        Example:
            Given a job named "somejob" which consists of a single task of "tap target":
            ["somejob", "dbt:run"] -> ["tap", "target", "dbt:run"], each paired
            with the state ID suffix of the job it came from, if any.

        Args:
            blocks: List of block names to parse.
            task_sets: TaskSetsService to use.

        Returns:
            List of block names with jobs expanded, and their job's suffix.
        """
        expanded_blocks: list[tuple[str, str | None]] = []
        for name in blocks:
            if task_sets.exists(name):
                job = task_sets.get(name)
                tasks = job.flat_args
                self.log.debug("expanding job to tasks", job_name=name, tasks=tasks)
                suffix = self._expand_job_state_id_suffix(job)
                expanded_blocks.extend((task, suffix) for task in tasks)
            else:
                expanded_blocks.append((name, None))
        return expanded_blocks

    def _expand_job_state_id_suffix(self, job: TaskSets) -> str | None:
        """Expand environment variables in the state ID suffix of a job.

        Args:
            job: The job to get the suffix of.

        Returns:
            The expanded suffix, or `None` if it is not used by this run.
        """
        if self._state_id_suffix or not job.state_id_suffix:
            return None

        with self.project.settings.feature_flag(
            FeatureFlags.STRICT_ENV_VAR_MODE,
            raise_error=False,
        ) as strict_env_var_mode:
            return expand_env_vars(
                job.state_id_suffix,
                {**self.project.dotenv_env, **self.project.settings.env},
                if_missing=EnvVarMissingBehavior(strict_env_var_mode),
            )

    def find_blocks(
        self,
        offset: int = 0,
    ) -> Generator[ExtractLoadBlocks | InvokerCommand]:
        """Find all blocks in the invocation.

        Args:
            offset: Offset to start from.

        Yields:
            Blocks (either BlockSet or PluginCommandBlock).

        Raises:
            BlockSetValidationError: If unknown command is found or if a
                unexpected block sequence is found.
        """
        cur = offset
        while cur < len(self._plugins):
            plugin = self._plugins[cur]
            elb, idx = self._find_next_elb_set(cur)
            if elb:
                self.log.debug("found ExtractLoadBlocks set", offset=cur)
                yield elb
                cur += idx
            elif is_command_block(plugin):
                self.log.debug(
                    "found PluginCommand",
                    offset=cur,
                    plugin_type=plugin.type,
                )
                invoker = plugin_command_invoker(
                    self._plugins[cur],
                    self.project,
                    command=self._commands.get(cur),
                )
                self._sessions.append(invoker.context.session)
                yield invoker
                cur += 1
            else:
                raise BlockSetValidationError(  # noqa: TRY003
                    "Unknown command type or bad block sequence at index "  # noqa: EM102
                    f"{cur + 1}, starting block '{plugin.name}'",
                )

    def close_sessions(self) -> None:
        """Close the system database sessions opened while parsing blocks.

        Blocks only close their session once run, so the sessions of blocks that
        never run (e.g. `--dry-run`, `--only-install` or a parsing error) must be
        closed explicitly.
        """
        for session in self._sessions:
            session.close()
        self._sessions.clear()

    def _find_next_elb_set(
        self,
        offset: int = 0,
    ) -> tuple[ExtractLoadBlocks | None, int]:
        """Search plugins to find an extract EL block set.

        Args:
            offset: Optional starting offset for search.

        Returns:
            The `ExtractLoadBlocks` object, and offset for remaining plugins.

        Raises:
            BlockSetValidationError: If the block set is not valid.
        """
        blocks: list[SingerBlock] = []

        builder = (
            ELBContextBuilder(self.project)
            .with_force(force=self._force)
            .with_full_refresh(full_refresh=self._full_refresh)
            .with_refresh_catalog(refresh_catalog=self._refresh_catalog)
            .with_no_state_update(no_state_update=self._no_state_update)
            .with_state_id_suffix(
                # The job that the extractor came from determines the suffix
                self._state_id_suffix or self._job_state_id_suffixes[offset],
            )
            .with_state_strategy(state_strategy=self._state_strategy)
            .with_run_id(self._run_id)
        )
        self._sessions.append(builder.session)

        if self._plugins[offset].type != PluginType.EXTRACTORS:
            self.log.debug(
                "next block not extractor",
                offset=offset,
                plugin_type=self._plugins[offset].type,
            )
            return None, offset

        self.log.debug(
            "head of set is extractor as expected",
            block=self._plugins[offset].name,
        )

        blocks.append(builder.make_block(self._plugins[offset]))

        for idx, plugin in enumerate(self._plugins[offset + 1 :]):
            next_block = idx + 1

            if plugin.type not in CONSUMERS:
                self.log.debug(
                    "next block not a consumer of output",
                    offset=offset,
                    plugin_type=plugin.type,
                )
                return None, offset + next_block

            self.log.debug("found block", block_type=plugin.type, index=next_block)

            if plugin.type == PluginType.MAPPERS:
                self.log.debug(
                    "found mapper",
                    plugin_type=plugin.type,
                    plugin_name=plugin.name,
                    mapping=self._mappings_ref.get(next_block),
                    idx=next_block,
                )
                # Checks to see if the mapper plugin name is the same as the
                # mappings name. If they both match then a validation error is
                # raised because the meltano run command needs the mappings
                # name to obtain the settings to pass to the parent mapper
                # plugin. We also want to fail if the user names them the same
                # to stop errors due to ambiguous commands.
                if plugin.name == self._mappings_ref.get(next_block):
                    self.log.warning(
                        "Found unexpected mapper plugin name. ",
                        plugin_name=plugin.name,
                    )
                    raise BlockSetValidationError(  # noqa: TRY003
                        f"Expected unique mappings name not the mapper plugin "  # noqa: EM102
                        f"name: {plugin.name}.",
                    )
                blocks.append(builder.make_block(plugin))

            elif plugin.type == PluginType.LOADERS:
                self.log.debug("blocks", offset=offset, idx=next_block)
                blocks.append(builder.make_block(plugin))
                elb = ExtractLoadBlocks(builder.context(), blocks)
                return elb, idx + 2
            else:
                self.log.warning(
                    "Found unexpected plugin type for block in middle of block set.",
                    plugin_type=plugin.type,
                    plugin_name=plugin.name,
                )
                raise BlockSetValidationError(  # noqa: TRY003
                    f"Expected {PluginType.MAPPERS} or {PluginType.LOADERS}.",  # noqa: EM102
                )
        raise BlockSetValidationError("Loader missing in block set!")  # noqa: EM101, TRY003
