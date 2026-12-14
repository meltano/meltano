"""Benchmarks for resolving plugin settings.

Resolution cost used to grow with the number of env vars in the process, so these
run with a few hundred env vars and a 3-level `inherit_from` chain.
"""

from __future__ import annotations

import typing as t

import pytest

from meltano.core.plugin import PluginType
from meltano.core.plugin.settings_service import PluginSettingsService

if t.TYPE_CHECKING:
    from pytest_codspeed import BenchmarkFixture

    from meltano.core.plugin.project_plugin import ProjectPlugin
    from meltano.core.project import Project
    from meltano.core.project_add_service import ProjectAddService

NUM_SETTINGS = 50
NUM_ENV_VARS = 500
INHERIT_DEPTH = 3


class TestSettingsBenchmarks:
    """Benchmarks for `PluginSettingsService` resolution."""

    @pytest.fixture(scope="class")
    @classmethod
    def tap_plugin(cls, project_add_service: ProjectAddService) -> ProjectPlugin:
        """A custom extractor at the end of an `inherit_from` chain."""
        plugin = project_add_service.add(
            PluginType.EXTRACTORS,
            "tap-settings-bench",
            namespace="tap_settings_bench",
            pip_url="tap-settings-bench",
            executable="tap-settings-bench",
            settings=[{"name": f"setting_{i}"} for i in range(NUM_SETTINGS)],
            config={f"setting_{i}": f"value_{i}" for i in range(0, NUM_SETTINGS, 2)},
        )
        for level in range(1, INHERIT_DEPTH + 1):
            plugin = project_add_service.add(
                PluginType.EXTRACTORS,
                f"tap-settings-bench--l{level}",
                inherit_from=plugin.name,
            )
        return plugin

    @pytest.fixture
    def many_env_vars(self, monkeypatch: pytest.MonkeyPatch) -> None:
        for i in range(NUM_ENV_VARS):
            monkeypatch.setenv(f"BENCH_SVC_{i}_SERVICE_HOST", "10.0.0.1")

    @pytest.mark.benchmark
    @pytest.mark.usefixtures("many_env_vars")
    def test_plugin_settings_as_dict(
        self,
        project: Project,
        tap_plugin: ProjectPlugin,
        benchmark: BenchmarkFixture,
    ) -> None:
        """Benchmark resolving all settings and extras of an inherited plugin."""

        def resolve() -> None:
            PluginSettingsService(project, tap_plugin).as_dict(
                extras=True,
                process=True,
            )

        benchmark(resolve)
