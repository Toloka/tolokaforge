"""Unit tests for terminal-bench adapter and Docker Compose exec wrapper."""

import re
import shutil
from pathlib import Path, PurePosixPath
from unittest.mock import MagicMock, patch

import pytest
import yaml
from tolokaforge_coding_harnesses.testing import (
    FakeEntryPoint,
    build_plugin,
    bundle_yaml,
    install_plugins,
    isolate_discovery,
)

from tolokaforge.docker.policy import Capability
from tolokaforge.docker.stacks.core import core_stack
from tolokaforge.runner.models import (
    AdapterType,
    EnvironmentManifest,
    EnvironmentPatch,
    InvocationStyle,
    NetworkPolicy,
    ToolSchema,
    ToolSource,
)
from tolokaforge.runner.tool_factory import (
    _STAGED_STDIO_SCRIPT,
    DockerComposeExecToolWrapper,
    ToolConfigurationError,
    ToolExecutionError,
    ToolFactory,
    ToolLifecycleContext,
)

pytestmark = [pytest.mark.unit, pytest.mark.usefixtures("env_backed_secrets")]


# =============================================================================
# Models: new enum values
# =============================================================================


class TestAdapterTypeEnum:
    def test_terminal_bench_value(self):
        assert AdapterType.TERMINAL_BENCH == "terminal_bench"
        assert AdapterType.TERMINAL_BENCH.value == "terminal_bench"

    def test_all_adapter_types_present(self):
        names = {e.value for e in AdapterType}
        assert "terminal_bench" in names
        assert "native" in names


class TestInvocationStyleEnum:
    def test_docker_compose_exec_value(self):
        assert InvocationStyle.DOCKER_COMPOSE_EXEC == "docker_compose_exec"

    def test_all_styles_present(self):
        names = {e.value for e in InvocationStyle}
        assert "docker_compose_exec" in names
        assert "tau_sync" in names
        assert "mcp_async" in names
        assert "mcp_server" in names


class TestToolSourceExtra:
    def test_extra_defaults_to_empty_dict(self):
        source = ToolSource(toolset="t", module_path="m", class_name="c")
        assert source.extra == {}

    def test_extra_accepts_arbitrary_data(self):
        source = ToolSource(
            toolset="terminal_bench",
            module_path="",
            class_name="bash",
            invocation_style=InvocationStyle.DOCKER_COMPOSE_EXEC,
            extra={
                "compose_file": "docker-compose.yaml",
                "task_dir": "/tasks/test",
                "service": "main",
                "env_vars": {"FOO": "bar"},
            },
        )
        assert source.extra["compose_file"] == "docker-compose.yaml"
        assert source.extra["env_vars"]["FOO"] == "bar"

    def test_extra_roundtrip_serialization(self):
        source = ToolSource(
            toolset="t",
            module_path="m",
            class_name="c",
            extra={"key": "value"},
        )
        dumped = source.model_dump()
        restored = ToolSource.model_validate(dumped)
        assert restored.extra == {"key": "value"}


# =============================================================================
# DockerComposeExecToolWrapper
# =============================================================================


@pytest.fixture
def wrapper_schema():
    """Minimal ToolSchema for the bash tool with the exec-only ``extra`` shape."""
    return ToolSchema(
        name="bash",
        description="Execute bash command",
        parameters={
            "type": "object",
            "properties": {"command": {"type": "string"}},
            "required": ["command"],
        },
        category="compute",
        timeout_s=60.0,
        source=ToolSource(
            toolset="terminal_bench",
            module_path="",
            class_name="bash",
            invocation_style=InvocationStyle.DOCKER_COMPOSE_EXEC,
            extra={"service": "main", "compose_project_prefix": "tbench_"},
        ),
    )


@pytest.fixture
def wrapper(wrapper_schema):
    return DockerComposeExecToolWrapper(
        tool_schema=wrapper_schema,
        service="main",
        compose_project_prefix="tbench_",
    )


class TestDockerComposeExecWrapperInit:
    def test_records_service_and_prefix_only(self, wrapper):
        assert wrapper._service == "main"
        assert wrapper._project_prefix == "tbench_"
        assert wrapper._trial_id is None
        assert wrapper._container is None

    def test_start_resolves_container_no_subprocess(self, wrapper_schema):
        w = DockerComposeExecToolWrapper(
            tool_schema=wrapper_schema,
            service="main",
            compose_project_prefix="tbench_",
        )
        with (
            patch("subprocess.run") as run_mock,
            patch("subprocess.Popen") as popen_mock,
        ):
            w.start(ToolLifecycleContext(trial_id="task-1:0"))
        run_mock.assert_not_called()
        popen_mock.assert_not_called()
        assert w._trial_id == "task-1:0"
        assert w._container == "tbench_task-1_0_main"


class TestDockerComposeExecWrapperExec:
    def test_exec_in_env_success(self, wrapper):
        """The wrapper spawns via ``Popen`` (not ``subprocess.run``) so a
        slow-agent timeout can surface buffered stdout — see
        ``tool_factory.exec_in_env``. This test patches ``Popen`` and
        drives its ``communicate()``."""
        wrapper.start(ToolLifecycleContext(trial_id="task-1:0"))
        fake_proc = type(
            "FakeProc",
            (),
            {
                "communicate": lambda self, timeout=None: ("hello world\n", ""),
                "returncode": 0,
                "kill": lambda self: None,
            },
        )()
        with patch("subprocess.Popen", return_value=fake_proc) as mock_popen:
            result = wrapper.exec_in_env("echo hello world", 30.0)
            assert result == "hello world\n"
            argv = mock_popen.call_args.args[0]
            assert argv[:6] == ["docker", "exec", "-i", "tbench_task-1_0_main", "bash", "-c"]
            assert argv[6] == _STAGED_STDIO_SCRIPT
            assert argv[-1] == "echo hello world"

    def test_exec_in_env_nonzero_exit(self, wrapper):
        wrapper.start(ToolLifecycleContext(trial_id="task-1:0"))
        fake_proc = type(
            "FakeProc",
            (),
            {
                "communicate": lambda self, timeout=None: ("partial", "error msg"),
                "returncode": 1,
                "kill": lambda self: None,
            },
        )()
        with patch("subprocess.Popen", return_value=fake_proc):
            result = wrapper.exec_in_env("bad cmd", 30.0)
            assert "partial" in result
            assert "[exit code: 1]" in result
            assert "error msg" in result

    def test_exec_before_start_fails_loud(self, wrapper):
        with pytest.raises(ToolExecutionError, match="container name unresolved"):
            wrapper.exec_in_env("echo hi", 30.0)

    @pytest.mark.asyncio
    async def test_execute_async(self, wrapper):
        wrapper.start(ToolLifecycleContext(trial_id="task-1:0"))
        with patch.object(wrapper, "exec_in_env", return_value="async result") as mock:
            result = await wrapper.execute({"command": "ls"})
            assert result == "async result"
            mock.assert_called_once_with("ls", 60.0)


# =============================================================================
# ToolFactory: DOCKER_COMPOSE_EXEC dispatch
# =============================================================================


class TestToolFactoryDockerComposeExec:
    @pytest.fixture
    def factory(self):
        db_client = MagicMock()
        return ToolFactory(db_client=db_client, trial_id="test:0")

    def test_create_docker_compose_exec_wrapper(self, factory):
        schema = ToolSchema(
            name="bash",
            description="Run command",
            parameters={"type": "object", "properties": {}},
            source=ToolSource(
                toolset="terminal_bench",
                module_path="",
                class_name="bash",
                invocation_style=InvocationStyle.DOCKER_COMPOSE_EXEC,
                extra={"service": "main", "compose_project_prefix": "tbench_"},
            ),
        )
        wrapper = factory._create_wrapper(schema)
        assert isinstance(wrapper, DockerComposeExecToolWrapper)
        assert wrapper._service == "main"
        assert wrapper._project_prefix == "tbench_"

    def test_missing_service_raises(self, factory):
        schema = ToolSchema(
            name="bash",
            description="Run command",
            parameters={"type": "object", "properties": {}},
            source=ToolSource(
                toolset="terminal_bench",
                module_path="",
                class_name="bash",
                invocation_style=InvocationStyle.DOCKER_COMPOSE_EXEC,
                extra={"compose_project_prefix": "tbench_"},
            ),
        )
        with pytest.raises(ToolConfigurationError, match=r"service.*compose_project_prefix"):
            factory._create_wrapper(schema)

    def test_missing_compose_project_prefix_raises(self, factory):
        schema = ToolSchema(
            name="bash",
            description="Run command",
            parameters={"type": "object", "properties": {}},
            source=ToolSource(
                toolset="terminal_bench",
                module_path="",
                class_name="bash",
                invocation_style=InvocationStyle.DOCKER_COMPOSE_EXEC,
                extra={"service": "main"},
            ),
        )
        with pytest.raises(ToolConfigurationError, match=r"service.*compose_project_prefix"):
            factory._create_wrapper(schema)


# =============================================================================
# core_stack: DinD configuration
# =============================================================================


class TestCoreStackDinD:
    def test_default_no_dind(self):
        """Without enable_dind, stack has 2 services (db + runner)."""
        stack = core_stack()
        assert "db-service" in stack.services
        assert "runner" in stack.services
        assert "dind" not in stack.services

    def test_enable_dind_adds_sidecar(self):
        """With enable_dind, stack gets a dind service."""
        stack = core_stack(enable_dind=True)
        assert "dind" in stack.services
        assert "db-service" in stack.services
        assert "runner" in stack.services

    def test_dind_is_privileged(self):
        stack = core_stack(enable_dind=True)
        dind = stack.services["dind"]
        assert dind.privileged is True

    def test_dind_uses_prebuilt_image(self):
        stack = core_stack(enable_dind=True)
        dind = stack.services["dind"]
        assert dind.use_prebuilt_image is True
        assert dind.prebuilt_tag == "dind"
        assert dind.image_name == "docker"

    def test_runner_has_docker_host_env(self):
        stack = core_stack(enable_dind=True)
        runner = stack.services["runner"]
        assert "DOCKER_HOST" in runner.environment
        assert runner.environment["DOCKER_HOST"] == "tcp://tolokaforge-dind:2375"

    def test_runner_depends_on_dind(self):
        stack = core_stack(enable_dind=True)
        runner = stack.services["runner"]
        assert "dind" in runner.depends_on

    def test_runner_shares_workspace_volume(self):
        stack = core_stack(enable_dind=True)
        runner = stack.services["runner"]
        dind = stack.services["dind"]

        runner_vol_targets = [m.target for m in runner.mounts]
        dind_vol_targets = [m.target for m in dind.mounts]

        assert "/workspace" in runner_vol_targets
        assert "/workspace" in dind_vol_targets

    def test_no_dind_no_docker_host(self):
        stack = core_stack(enable_dind=False)
        runner = stack.services["runner"]
        assert "DOCKER_HOST" not in runner.environment

    def test_no_dind_runner_not_privileged(self):
        stack = core_stack(enable_dind=False)
        runner = stack.services["runner"]
        assert runner.privileged is False

    def test_no_dind_runner_has_strict_caps(self):
        stack = core_stack(enable_dind=False)
        runner = stack.services["runner"]
        assert runner.resources is not None
        assert runner.resources.cap_drop == [Capability.ALL]


class TestTerminalBenchAdapterDockerStackRequirements:
    """Adapter declares the :class:`ComposeImageBuild` set each discovered task needs."""

    @pytest.fixture
    def fixture_dir(self) -> Path:
        return Path(__file__).parent.parent / "data" / "terminal_bench_tasks"

    @staticmethod
    def _services_by_task(adapter, builds) -> dict[str, list[str]]:
        """Each task's declared build services, in the order they are run."""
        by_compose_file: dict[Path, list[str]] = {}
        for build in builds:
            by_compose_file.setdefault(build.compose_file, []).append(build.service)
        # Project, do not filter: a build naming a compose file that belongs to no
        # discovered task would otherwise be dropped before the comparison, and the
        # exact-list assertions this helper replaced would have caught it.
        assert set(by_compose_file) == {
            adapter._environment(task_id).compose_file for task_id in adapter.get_task_ids()
        }, "a declared build names a compose file belonging to no discovered task"
        return {
            task_id: by_compose_file[adapter._environment(task_id).compose_file]
            for task_id in adapter.get_task_ids()
        }

    def test_image_builds_cover_the_agent_and_any_separate_verifier(self, fixture_dir, tmp_path):
        """Every task contributes its agent image; a separate-verifier task
        contributes its verifier image too.

        The verifier image is built from the task's own ``tests/`` and no
        registry carries it, so a requirements list that stops at the agent
        leaves the trial to pull a tag nothing produces.
        """
        from tolokaforge_adapter_terminal_bench.adapter import TerminalBenchAdapter

        adapter = TerminalBenchAdapter(
            {"terminal_bench_dir": str(fixture_dir), "staging_root": str(tmp_path)}
        )

        reqs = adapter.docker_stack_requirements()
        assert reqs.mount_docker_socket is False
        assert reqs.task_pack_mounts == []
        assert reqs.extra_runner_binds == []
        assert self._services_by_task(adapter, reqs.image_builds) == {
            "echo-hello": ["main"],
            "echo-hello-multi": ["main"],
            "echo-hello-single": ["main"],
            "echo-hello-skills": ["main"],
            "echo-hello-verified": ["main", "verifier"],
        }

    def test_declared_image_refs_match_what_the_compose_file_pins(self, fixture_dir, tmp_path):
        """What the adapter hands the orchestrator's pre-build seam and what
        compose will actually build have to be the same string — the
        orchestrator refuses the build when they differ."""
        from tolokaforge_adapter_terminal_bench.adapter import TerminalBenchAdapter

        adapter = TerminalBenchAdapter(
            {
                "terminal_bench_dir": str(fixture_dir),
                "staging_root": str(tmp_path),
                "agent_harness": "claude-code",
                "agent_model": "openrouter/anthropic/claude-sonnet-4-6",
            }
        )
        builds = adapter.docker_stack_requirements().image_builds
        # Base before the layer that is ``FROM`` it. The harness layer goes on the
        # agent only — the verifier runs the task's suite, never the agent's CLI.
        assert self._services_by_task(adapter, builds) == {
            "echo-hello": ["main-base", "main"],
            "echo-hello-multi": ["main-base", "main"],
            "echo-hello-single": ["main-base", "main"],
            "echo-hello-skills": ["main-base", "main"],
            "echo-hello-verified": ["main-base", "main", "verifier"],
        }
        for build in builds:
            with build.compose_file.open() as handle:
                doc = yaml.safe_load(handle)
            assert doc["services"][build.service]["image"] == build.expected_image_ref

    def test_declared_build_timeout_reaches_every_build_of_a_multi_container_task(
        self, fixture_dir, tmp_path
    ):
        """``[environment].build_timeout_sec`` is what bounds the build subprocess,
        so it has to arrive on every entry the task contributes — the sidecar-bearing
        task included, whose stack is exactly where an unbounded build hangs a board.

        Harness mode is what makes a task contribute more than one entry: it splits
        the build into a base layer and the layered agent image. The base and agent
        entries are locked here. The verifier entry is reachable only under
        ``environment_mode = "separate"``, which no fixture declares, so that third
        propagation site is covered once #2019's ``echo-hello-verified`` fixture
        carries a ``build_timeout_sec``.
        """
        from tolokaforge_adapter_terminal_bench.adapter import TerminalBenchAdapter

        adapter = TerminalBenchAdapter(
            {
                "terminal_bench_dir": str(fixture_dir),
                "staging_root": str(tmp_path),
                "agent_harness": "claude-code",
                "agent_model": "openrouter/anthropic/claude-sonnet-4-6",
            }
        )
        builds = adapter.docker_stack_requirements().image_builds

        multi_compose = adapter._environment("echo-hello-multi").compose_file
        entries = [b for b in builds if b.compose_file == multi_compose]
        assert [b.service for b in entries] == ["main-base", "main"]
        assert [b.timeout_sec for b in entries] == [900.0, 900.0]

    def test_a_task_declaring_no_build_timeout_carries_none(self, fixture_dir, tmp_path):
        """No invented default: a task that declares no budget must reach the
        orchestrator with ``None``, or a number nobody asked for would kill its build."""
        from tolokaforge_adapter_terminal_bench.adapter import TerminalBenchAdapter

        adapter = TerminalBenchAdapter(
            {"terminal_bench_dir": str(fixture_dir), "staging_root": str(tmp_path)}
        )
        builds = adapter.docker_stack_requirements().image_builds

        single_compose = adapter._environment("echo-hello-single").compose_file
        declared = {b.compose_file: b.timeout_sec for b in builds}
        assert declared[single_compose] is None

    def test_prebuild_images_false_returns_no_builds(self, fixture_dir, tmp_path):
        from tolokaforge_adapter_terminal_bench.adapter import TerminalBenchAdapter

        adapter = TerminalBenchAdapter(
            {
                "terminal_bench_dir": str(fixture_dir),
                "staging_root": str(tmp_path),
                "prebuild_images": False,
            }
        )
        reqs = adapter.docker_stack_requirements()
        assert reqs.image_builds == []

    def test_to_core_stack_kwargs_omits_image_builds(self, tmp_path):
        """``image_builds`` is the orchestrator's declarative seam, never a stack kwarg."""
        from tolokaforge.adapters.base import (
            ComposeImageBuild,
            DockerStackRequirements,
        )

        empty = DockerStackRequirements().to_core_stack_kwargs()
        assert empty == {}

        compose = tmp_path / "docker-compose.yaml"
        compose.write_text("services: {}\n")
        with_builds = DockerStackRequirements(
            image_builds=[
                ComposeImageBuild(
                    compose_file=compose, service="main", expected_image_ref="x:local"
                )
            ]
        ).to_core_stack_kwargs()
        assert with_builds == {}


class TestTerminalBenchAdapterRemovedParams:
    """Removed params fail loud in ``__init__`` with a rename hint."""

    @pytest.fixture
    def fixture_dir(self) -> Path:
        return Path(__file__).parent.parent / "data" / "terminal_bench_tasks"

    def test_runner_task_dir_removed(self, fixture_dir):
        from tolokaforge_adapter_terminal_bench.adapter import TerminalBenchAdapter

        with pytest.raises(ValueError, match=r"runner_task_dir.*staging_root"):
            TerminalBenchAdapter(
                {"terminal_bench_dir": str(fixture_dir), "runner_task_dir": "/mounted"}
            )

    def test_logs_host_root_removed(self, fixture_dir):
        from tolokaforge_adapter_terminal_bench.adapter import TerminalBenchAdapter

        with pytest.raises(ValueError, match=r"logs_host_root.*_logs"):
            TerminalBenchAdapter(
                {"terminal_bench_dir": str(fixture_dir), "logs_host_root": "/tmp/x"}
            )


class TestTerminalBenchAdapterEnvironmentManifest:
    """``get_task`` emits a two-stack :class:`EnvironmentPatch`;
    ``to_task_description`` emits the resolved multi-scope manifest.

    Structural agreement, not object identity — one patch + one resolver.
    """

    @pytest.fixture
    def fixture_dir(self) -> Path:
        return Path(__file__).parent.parent / "data" / "terminal_bench_tasks"

    @pytest.fixture
    def adapter(self, fixture_dir, tmp_path):
        from tolokaforge_adapter_terminal_bench.adapter import TerminalBenchAdapter

        return TerminalBenchAdapter(
            {"terminal_bench_dir": str(fixture_dir), "staging_root": str(tmp_path)}
        )

    def test_task_config_carries_two_stack_environment_patch(self, adapter):
        """The task's ``EnvironmentPatch`` declares the two-stack plan
        directly — an engine stack (run scope, owns the runner) and a task
        stack (trial scope, owns the agent service). INV-12: only the
        engine stack sets ``runner_service``."""
        task = adapter.get_task("echo-hello")
        assert isinstance(task.environment_manifest, EnvironmentPatch)
        assert task.environment_manifest.stack is None
        stacks = task.environment_manifest.stacks
        assert stacks is not None and set(stacks) == {"engine", "task"}
        env = adapter._environment("echo-hello")
        assert stacks["engine"].compose_file == env.engine_compose_file
        assert stacks["engine"].stack_scope == "run"
        assert stacks["engine"].runner_service == "runner"
        assert stacks["task"].compose_file == env.compose_file
        assert stacks["task"].stack_scope == "trial"
        assert stacks["task"].runner_service is None
        assert task.environment_manifest.network_policy is NetworkPolicy.FULL_INTERNET

    def test_task_description_carries_resolved_multi_scope_manifest(self, adapter):
        """The resolved manifest classifies as ``MULTI_SCOPE``; the scalar
        ``compose_file`` mirror is the engine stack (owner of ``runner_service``)."""
        from tolokaforge.runner.models import PlanShape

        td = adapter.to_task_description("echo-hello")
        manifest = td.environment_manifest
        assert isinstance(manifest, EnvironmentManifest)
        env = adapter._environment("echo-hello")
        assert manifest.compose_file == env.engine_compose_file
        assert manifest.runner_service == "runner"
        assert manifest.plan_shape is PlanShape.MULTI_SCOPE
        stack_ids = [decl.stack_id for decl in manifest.stacks]
        assert stack_ids == ["engine", "task"]
        by_id = {decl.stack_id: decl for decl in manifest.stacks}
        assert by_id["engine"].stack_scope == "run"
        assert by_id["engine"].runner_service == "runner"
        assert by_id["engine"].compose_file == env.engine_compose_file
        assert by_id["task"].stack_scope == "trial"
        assert by_id["task"].runner_service is None
        assert by_id["task"].compose_file == env.compose_file
        assert manifest.network_policy is NetworkPolicy.FULL_INTERNET

    def test_patch_and_manifest_point_at_same_compose_files(self, adapter):
        """Every stack the patch declares appears in the resolved manifest
        with the same compose-file pointer."""
        patch = adapter.get_task("echo-hello").environment_manifest
        manifest = adapter.to_task_description("echo-hello").environment_manifest
        assert {sid: sp.compose_file for sid, sp in patch.stacks.items()} == {
            decl.stack_id: decl.compose_file for decl in manifest.stacks
        }

    def test_tool_source_extra_is_two_key_shape(self, adapter):
        td = adapter.to_task_description("echo-hello")
        extra = td.agent_tools[0].source.extra
        env = adapter._environment("echo-hello")
        assert extra == {"service": env.agent_service, "compose_project_prefix": "tbench_"}


class TestSingleContainerTaskIsRunnable:
    """A task that ships no compose file still reaches a runnable environment.

    This is the shape 691 of the 974 delivered tasks use. Discovery finding it
    is only half the claim — the compose doc it never wrote has to be
    synthesised, and the timeout its ``task.toml`` declares has to reach the
    grader rather than being replaced by a default.
    """

    @pytest.fixture
    def adapter(self, tmp_path):
        from tolokaforge_adapter_terminal_bench.adapter import TerminalBenchAdapter

        return TerminalBenchAdapter(
            {
                "terminal_bench_dir": str(
                    Path(__file__).parent.parent / "data" / "terminal_bench_tasks"
                ),
                "staging_root": str(tmp_path),
            }
        )

    def test_compose_is_synthesised_from_the_dockerfile(self, adapter):
        import yaml as _yaml

        env = adapter._environment("echo-hello-single")
        with env.compose_file.open() as handle:
            doc = _yaml.safe_load(handle)

        assert env.agent_service == "main"
        service = doc["services"]["main"]
        assert service["build"]["context"] == "./environment"
        assert service["image"]
        # No ``/tests`` on the agent: the suite waits in the sidecar until grading.
        assert service["volumes"] == ["./_logs:/logs"]
        assert doc["services"]["tests-vault"]["volumes"] == ["./tests:/tests:ro"]
        # The pre-harbor ${T_BENCH_*} variables are the task-side dialect; the
        # synthesised doc is ours and nothing sets them, so one surviving here
        # would expand to an empty string at compose time. The trial-slug
        # variable the synthesiser stamps into container_name is expected.
        assert "T_BENCH_" not in env.compose_file.read_text()

    def test_declared_verifier_timeout_reaches_the_grading_config(self, adapter):
        """45s from ``task.toml`` arrives as the kind's ``timeout_s``.

        Dropped, the task would grade on the kind's 300s default — harmless
        here, but the corpus has 552 tasks declaring *more* than 300s, whose
        suites would be killed before writing a reward and scored zero.
        """
        td = adapter.to_task_description("echo-hello-single")
        assert td.grading.grading_method == "test_execution"
        assert td.grading.grading_method_config == {
            "timeout_s": 45.0,
            # The suite is carried into the agent's container at grading time,
            # from the sidecar that kept it out of the agent's reach.
            "stage_paths": [{"source": "/tests", "src_service": "tests-vault"}],
            # Every terminal-bench task grades as root unless it names another
            # user, and refuses a trial whose verifier wrote no reward.
            "user": "root",
            "require_reward": True,
        }

    def test_verifier_timeout_multiplier_scales_the_grading_budget(self, tmp_path):
        from tolokaforge_adapter_terminal_bench.adapter import TerminalBenchAdapter

        adapter = TerminalBenchAdapter(
            {
                "terminal_bench_dir": str(
                    Path(__file__).parent.parent / "data" / "terminal_bench_tasks"
                ),
                "staging_root": str(tmp_path),
                "verifier_timeout_multiplier": 3.0,
            }
        )
        td = adapter.to_task_description("echo-hello-single")
        assert td.grading.grading_method_config == {
            "timeout_s": 135.0,
            "stage_paths": [{"source": "/tests", "src_service": "tests-vault"}],
            "user": "root",
            "require_reward": True,
        }
        assert td.metadata["verifier_timeout_sec"] == 45.0
        assert td.metadata["verifier_timeout_budget_sec"] == 135.0

    def test_verifier_timeout_multiplier_must_be_positive(self, tmp_path):
        from tolokaforge_adapter_terminal_bench.adapter import TerminalBenchAdapter

        with pytest.raises(ValueError, match="verifier_timeout_multiplier"):
            TerminalBenchAdapter(
                {
                    "terminal_bench_dir": str(
                        Path(__file__).parent.parent / "data" / "terminal_bench_tasks"
                    ),
                    "staging_root": str(tmp_path),
                    "verifier_timeout_multiplier": 0,
                }
            )


class TestComposeSynthesisHarborFormat:
    """The canonical ``environment/`` compose shape — 197 of 974 delivered tasks.

    Upstream layers its own base compose under the task's and reads the task's
    file in place. We emit one merged document at the staging root instead, so
    three things it gets for free have to be done explicitly: the agent service
    inherits a build context, relative paths move up a directory, and the
    harbor variable set is resolved.
    """

    def test_agent_service_inherits_a_build_context(self, tmp_path):
        from tolokaforge_adapter_terminal_bench.compose_synthesis import (
            materialise_task_environment,
        )

        meta = _write_harbor_task(
            tmp_path,
            "inherits",
            {"services": {"main": {"volumes": ["src:/app"]}, "db": {"image": "postgres:16"}}},
        )
        env = materialise_task_environment(meta, staging_root=tmp_path / "staging")

        main = _load_synthesised(env)["services"]["main"]
        assert main["build"] == {"context": "./environment"}
        assert (env.staging_dir / "environment" / "Dockerfile").is_file()

    def test_a_declared_build_is_not_overridden(self, tmp_path):
        """The task's own build wins — the inherited one is only a fallback."""
        from tolokaforge_adapter_terminal_bench.compose_synthesis import (
            materialise_task_environment,
        )

        meta = _write_harbor_task(
            tmp_path,
            "declared",
            {"services": {"main": {"build": {"context": "./svc", "dockerfile": "Api.Dockerfile"}}}},
            extras={"environment/svc/Api.Dockerfile": "FROM python:3.11-slim\n"},
        )
        env = materialise_task_environment(meta, staging_root=tmp_path / "staging")

        build = _load_synthesised(env)["services"]["main"]["build"]
        assert build["dockerfile"] == "Api.Dockerfile"
        assert build["context"] == "environment/svc"
        assert (env.staging_dir / build["context"]).is_dir()

    def test_relative_build_contexts_move_with_the_compose_file(self, tmp_path):
        """``.`` meant ``environment/``; at the staging root it would mean the task root."""
        from tolokaforge_adapter_terminal_bench.compose_synthesis import (
            materialise_task_environment,
        )

        meta = _write_harbor_task(
            tmp_path,
            "reroot",
            {
                "services": {
                    "main": {"build": {"context": "."}},
                    "worker": {"build": "./svc"},
                    "db": {"image": "postgres:16"},
                }
            },
            extras={"environment/svc/Dockerfile": "FROM python:3.11-slim\n"},
        )
        env = materialise_task_environment(meta, staging_root=tmp_path / "staging")

        services = _load_synthesised(env)["services"]
        assert services["main"]["build"]["context"] == "environment"
        assert services["worker"]["build"] == "environment/svc"
        for context in ("environment", "environment/svc"):
            assert (env.staging_dir / context).is_dir()

    def test_harbor_variables_are_resolved(self, tmp_path):
        """``${CONTEXT_DIR}`` and friends have no value unless we give them one.

        Nothing in our stack sets them, and compose expands an unset variable
        to an empty string — a build context of ``""`` rather than an error.
        """
        from tolokaforge_adapter_terminal_bench.compose_synthesis import (
            materialise_task_environment,
        )

        meta = _write_harbor_task(
            tmp_path,
            "vars",
            {
                "services": {
                    "main": {
                        "build": {"context": "${CONTEXT_DIR}"},
                        "image": "${MAIN_IMAGE_NAME}",
                        "environment": {"WHERE": "${TEST_DIR}"},
                    },
                    "sidecar": {
                        "image": "busybox",
                        "volumes": ["${HOST_AGENT_LOGS_PATH}:${ENV_AGENT_LOGS_PATH}"],
                    },
                }
            },
        )
        env = materialise_task_environment(meta, staging_root=tmp_path / "staging")

        services = _load_synthesised(env)["services"]
        assert services["main"]["build"]["context"] == "./environment"
        assert services["main"]["image"] == "tbench-vars:local"
        assert services["main"]["environment"]["WHERE"] == "/tests"
        assert services["sidecar"]["volumes"] == ["./_logs/agent:/logs/agent"]

    def test_the_agent_services_own_volumes_survive(self, tmp_path):
        """A named volume on the agent service is how it shares source with siblings."""
        from tolokaforge_adapter_terminal_bench.compose_synthesis import (
            materialise_task_environment,
        )

        meta = _write_harbor_task(
            tmp_path,
            "shared",
            {
                "services": {
                    "main": {"volumes": ["app_src:/app"]},
                    "worker": {"image": "busybox", "volumes": ["app_src:/app"]},
                },
                "volumes": {"app_src": None},
            },
        )
        env = materialise_task_environment(meta, staging_root=tmp_path / "staging")

        doc = _load_synthesised(env)
        assert doc["services"]["main"]["volumes"] == [
            "app_src:/app",
            "./_logs:/logs",
        ]
        assert "app_src" in doc["volumes"]

    def test_a_task_mount_on_a_reserved_path_gives_way_to_ours(self, tmp_path):
        """Two mounts on one target is a compose error, and the reward lives under ours."""
        from tolokaforge_adapter_terminal_bench.compose_synthesis import (
            materialise_task_environment,
        )

        meta = _write_harbor_task(
            tmp_path,
            "reserved",
            {
                "services": {
                    "main": {
                        "volumes": [
                            "${HOST_VERIFIER_LOGS_PATH}:${ENV_VERIFIER_LOGS_PATH}",
                            "keep_me:/srv",
                        ]
                    }
                },
                "volumes": {"keep_me": None},
            },
        )
        env = materialise_task_environment(meta, staging_root=tmp_path / "staging")

        assert _load_synthesised(env)["services"]["main"]["volumes"] == [
            "keep_me:/srv",
            "./_logs:/logs",
        ]


class TestAgentCannotReadTheSuite:
    """The agent's container must not carry the suite it is scored by.

    Measured on the TBench Arena 100 pack, within-arm and within-task: trials
    whose agent could read ``/tests`` passed 90.8%, trials that did not 67.5%
    (sign test p < 1e-5 over 444 cells). Upstream Harbor uploads ``tests/``
    inside ``verify()``, after the agent phase, for exactly this reason. These
    tests pin the three halves of keeping it that way: no mount, no TEST_DIR,
    and something that still holds the suite until grading asks for it.
    """

    def _single_container(self, tmp_path, volumes=None):
        from tolokaforge_adapter_terminal_bench.compose_synthesis import (
            materialise_task_environment,
        )

        meta = _write_harbor_task(
            tmp_path,
            "leaky",
            {"services": {"main": {"volumes": list(volumes)} if volumes else {}}},
        )
        env = materialise_task_environment(meta, staging_root=tmp_path / "staging")
        return env, _load_synthesised(env)

    def test_the_agent_has_no_mount_targeting_tests(self, tmp_path):
        _, doc = self._single_container(tmp_path)
        targets = [str(m).split(":")[1] for m in doc["services"]["main"]["volumes"]]
        assert "/tests" not in targets

    def test_a_task_authored_tests_mount_is_dropped_too(self, tmp_path):
        """Otherwise a task could put the suite back where the sidecar removed it."""
        _, doc = self._single_container(tmp_path, volumes=["./tests:/tests", "keep:/srv"])
        assert doc["services"]["main"]["volumes"] == ["keep:/srv", "./_logs:/logs"]

    def test_a_root_compose_tests_mount_aimed_elsewhere_is_dropped_by_source(self, tmp_path):
        """Reserving the target alone is not enough.

        A root-compose task is authored against the directory the merged file
        is staged from, so its relative binds are *not* re-rooted — ``./tests``
        there resolves to the real staged suite. ``./tests:/opt/suite`` then
        hands the agent exactly the assertions it is scored by; only the path
        it reads them at differs. The filter has to look at where a mount comes
        *from*, not just where it lands.
        """
        from tolokaforge_adapter_terminal_bench.compose_synthesis import (
            materialise_task_environment,
        )

        meta = _write_task(
            tmp_path,
            "root-leak",
            {
                "services": {
                    "main": {
                        "image": "python:3.11-slim",
                        "command": ["sleep", "infinity"],
                        "volumes": [
                            "./tests:/opt/suite",
                            "./tests/data:/data",
                            "keep:/srv",
                        ],
                    }
                }
            },
        )
        env = materialise_task_environment(meta, staging_root=tmp_path / "staging")
        doc = _load_synthesised(env)
        assert doc["services"]["main"]["volumes"] == ["keep:/srv", "./_logs:/logs"]

    def test_an_environment_compose_tests_dir_is_not_the_suite(self, tmp_path):
        """``./tests`` under ``environment/`` is a different directory.

        For the canonical shape the synthesiser re-roots relative binds onto
        ``environment/``, so the task's own ``environment/tests`` fixture is
        not the staged grading suite and must survive. Over-matching here would
        silently break tasks that ship such a directory.
        """
        _, doc = self._single_container(tmp_path, volumes=["./tests:/opt/fixtures"])
        assert doc["services"]["main"]["volumes"] == [
            "./environment/tests:/opt/fixtures",
            "./_logs:/logs",
        ]

    def test_a_named_volume_is_not_mistaken_for_the_suite(self, tmp_path):
        """``tests:/app`` is a named volume, not the task's tests directory."""
        _, doc = self._single_container(tmp_path, volumes=["tests:/app", "./src:/src"])
        assert doc["services"]["main"]["volumes"] == [
            "tests:/app",
            "./environment/src:/src",
            "./_logs:/logs",
        ]

    def test_the_sidecar_overrides_the_images_healthcheck_without_disabling_it(self, tmp_path):
        """The sidecar replaces the entrypoint, so an inherited probe can never pass.

        The stack comes up with ``--wait``. A task image that declares a
        HEALTHCHECK against a process its own entrypoint starts would leave
        ``tests-vault`` permanently unhealthy and kill every trial of that task
        in provisioning — the same shape that took out six tasks on 2026-10-30.

        The override must not be ``disable: true``. Compose refuses to wait on a
        service whose healthcheck is disabled and fails the stack outright with
        "has no healthcheck configured", which is how run 42120491828 died; a
        service that declares none at all is merely waited on for "running".
        """
        _, doc = self._single_container(tmp_path)
        probe = doc["services"]["tests-vault"]["healthcheck"]
        assert probe["test"] == ["CMD-SHELL", "true"]
        assert "disable" not in probe

    def test_the_agent_has_no_TEST_DIR(self, tmp_path):
        """The variable and the mount move together, or it advertises the path."""
        _, doc = self._single_container(tmp_path)
        env_block = doc["services"]["main"].get("environment") or {}
        keys = (
            env_block if isinstance(env_block, dict) else [str(e).split("=")[0] for e in env_block]
        )
        assert "TEST_DIR" not in keys

    def test_the_sidecar_still_carries_the_suite_and_reaches_nothing(self, tmp_path):
        env, doc = self._single_container(tmp_path)
        assert env.tests_sidecar_service == "tests-vault"
        vault = doc["services"]["tests-vault"]
        assert vault["volumes"] == ["./tests:/tests:ro"]
        # Not on any network, so the agent cannot reach it even if the image
        # happened to start something that listens.
        assert vault["network_mode"] == "none"
        # Resolvable by the grader: the name the runner derives must be stamped.
        assert vault["container_name"] == "tbench_${TOLOKAFORGE_TRIAL_SLUG}_tests-vault"
        # Costs no second image to build or pin.
        assert vault["image"] == doc["services"]["main"]["image"]

    def test_a_task_naming_the_sidecar_itself_is_refused(self, tmp_path):
        """Silently replacing the task's own service would hide the suite."""
        from tolokaforge_adapter_terminal_bench.compose_synthesis import (
            materialise_task_environment,
        )

        meta = _write_harbor_task(
            tmp_path,
            "collide",
            {"services": {"main": {}, "tests-vault": {"image": "busybox"}}},
        )
        with pytest.raises(ValueError, match="tests-vault"):
            materialise_task_environment(meta, staging_root=tmp_path / "staging")

    def test_the_grading_config_stages_the_suite_in(self, fixture_dir, tmp_path):
        """The compose half is only half: grading has to carry /tests across."""
        from tolokaforge_adapter_terminal_bench.adapter import TerminalBenchAdapter

        adapter = TerminalBenchAdapter(
            {
                "terminal_bench_dir": str(fixture_dir),
                "staging_root": str(tmp_path),
            }
        )
        cfg = adapter.to_task_description("echo-hello-single").grading.grading_method_config
        assert cfg["stage_paths"] == [{"source": "/tests", "src_service": "tests-vault"}]

    @pytest.fixture
    def fixture_dir(self) -> Path:
        return Path(__file__).parent.parent / "data" / "terminal_bench_tasks"


class TestTerminalBenchAgentSystemPromptVerbatim:
    """T-Bench authors its own agent system prompt via
    ``TaskConfig.policies["agent_system_prompt"]`` (priority 1 in the
    engine's chain), returned verbatim.
    """

    @pytest.fixture
    def fixture_dir(self) -> Path:
        return Path(__file__).parent.parent / "data" / "terminal_bench_tasks"

    @pytest.fixture
    def adapter(self, fixture_dir, tmp_path):
        from tolokaforge_adapter_terminal_bench.adapter import TerminalBenchAdapter

        return TerminalBenchAdapter(
            {"terminal_bench_dir": str(fixture_dir), "staging_root": str(tmp_path)}
        )

    def test_task_config_carries_prompt_in_policies(self, adapter):
        task = adapter.get_task("echo-hello")
        assert task.system_prompt is None
        assert task.policies["agent_system_prompt"] == adapter.get_system_prompt("echo-hello")

    def test_engine_returns_adapter_prompt_verbatim(self, adapter, tmp_path):
        from tolokaforge.core.system_prompt import build_system_prompt

        task = adapter.get_task("echo-hello")
        assembled = build_system_prompt(task=task, task_dir=tmp_path)

        assert assembled == adapter.get_system_prompt("echo-hello")
        assert "<instructions>" not in assembled
        assert "<policy>" not in assembled
        assert "customer service" not in assembled.lower()


class TestTerminalBenchAdapterInstructionlessTask:
    """A pack whose instruction carries no text pins no opener, so the simulator
    writes turn 1.

    The key can be absent, null, or whitespace, and ``discover_tasks`` reports
    all three as a blank instruction. A blank ``initial_user_message`` is a
    task-contract error whose remedies — omit the key in ``task.yaml``, return
    ``None`` from ``get_task()`` — a terminal-bench pack cannot carry out for
    itself. The adapter must leave the field unset rather than forward the blank.
    """

    @pytest.mark.parametrize(
        "task_yaml",
        [
            pytest.param({"difficulty": "easy"}, id="instruction_absent"),
            pytest.param(
                {"difficulty": "easy", "instruction": "   \n  "}, id="instruction_whitespace"
            ),
            pytest.param({"difficulty": "easy", "instruction": None}, id="instruction_null"),
        ],
    )
    def test_get_task_leaves_initial_user_message_unset(self, tmp_path, task_yaml) -> None:
        from tolokaforge_adapter_terminal_bench.adapter import TerminalBenchAdapter

        fixture_dir = Path(__file__).parent.parent / "data" / "terminal_bench_tasks"
        tbench_dir = tmp_path / "tasks"
        shutil.copytree(fixture_dir, tbench_dir)
        (tbench_dir / "echo-hello" / "task.yaml").write_text(yaml.safe_dump(task_yaml))

        adapter = TerminalBenchAdapter(
            {"terminal_bench_dir": str(tbench_dir), "staging_root": str(tmp_path / "staging")}
        )

        assert adapter.get_task("echo-hello").initial_user_message is None


class TestTerminalBenchAdapterNoSubprocess:
    """Both accessors must stay daemon-free — canonical lane + ``--dry-run`` depend on it."""

    @pytest.fixture
    def fixture_dir(self) -> Path:
        return Path(__file__).parent.parent / "data" / "terminal_bench_tasks"

    def test_get_task_invokes_no_subprocess(self, fixture_dir, tmp_path):
        from tolokaforge_adapter_terminal_bench.adapter import TerminalBenchAdapter

        adapter = TerminalBenchAdapter(
            {"terminal_bench_dir": str(fixture_dir), "staging_root": str(tmp_path)}
        )
        with (
            patch("subprocess.run") as run_mock,
            patch("subprocess.Popen") as popen_mock,
            patch("subprocess.check_call") as check_call_mock,
            patch("subprocess.check_output") as check_output_mock,
        ):
            adapter.get_task("echo-hello")
        run_mock.assert_not_called()
        popen_mock.assert_not_called()
        check_call_mock.assert_not_called()
        check_output_mock.assert_not_called()

    def test_to_task_description_invokes_no_subprocess(self, fixture_dir, tmp_path):
        from tolokaforge_adapter_terminal_bench.adapter import TerminalBenchAdapter

        adapter = TerminalBenchAdapter(
            {"terminal_bench_dir": str(fixture_dir), "staging_root": str(tmp_path)}
        )
        with (
            patch("subprocess.run") as run_mock,
            patch("subprocess.Popen") as popen_mock,
            patch("subprocess.check_call") as check_call_mock,
            patch("subprocess.check_output") as check_output_mock,
        ):
            adapter.to_task_description("echo-hello")
        run_mock.assert_not_called()
        popen_mock.assert_not_called()
        check_call_mock.assert_not_called()
        check_output_mock.assert_not_called()


class TestTerminalBenchTasksProduceMultiScopePlan:
    """The terminal-bench adapter emits a two-stack MULTI_SCOPE plan —
    engine services live for the whole run, task services materialise per
    trial (ADR-0044 § 5)."""

    def test_adapter_manifest_is_multi_scope(self, tmp_path):
        from tolokaforge_adapter_terminal_bench.adapter import TerminalBenchAdapter

        from tolokaforge.core.models import (
            EvaluationConfig,
            ModelConfig,
            OrchestratorConfig,
            RunConfig,
        )
        from tolokaforge.core.orchestrator import Orchestrator
        from tolokaforge.runner.models import PlanShape

        fixture_dir = Path(__file__).parent.parent / "data" / "terminal_bench_tasks"
        adapter = TerminalBenchAdapter(
            {"terminal_bench_dir": str(fixture_dir), "staging_root": str(tmp_path)}
        )
        run_config = RunConfig(
            models={"agent": ModelConfig(provider="openai", name="gpt-4")},
            orchestrator=OrchestratorConfig(workers=1, repeats=1, auto_start_services=False),
            evaluation=EvaluationConfig(output_dir=str(tmp_path / "out")),
        )
        orch = Orchestrator(run_config)
        orch.adapter = adapter
        task = MagicMock()
        task.task_id = "echo-hello"
        orch.tasks = [task]

        manifest = orch._task_description("echo-hello").environment_manifest
        assert manifest is not None
        assert manifest.plan_shape is PlanShape.MULTI_SCOPE
        scopes = {decl.stack_scope for decl in manifest.stacks}
        assert scopes == {"run", "trial"}


# =============================================================================
# Task parser
# =============================================================================


class TestTaskParser:
    @pytest.fixture
    def fixture_dir(self):
        return Path(__file__).parent.parent / "data" / "terminal_bench_tasks"

    def test_discover_finds_echo_hello(self, fixture_dir):
        from tolokaforge_adapter_terminal_bench.task_parser import discover_tasks

        tasks = discover_tasks(fixture_dir)
        assert "echo-hello" in tasks

    def test_parsed_metadata(self, fixture_dir):
        from tolokaforge_adapter_terminal_bench.task_parser import discover_tasks

        tasks = discover_tasks(fixture_dir)
        meta = tasks["echo-hello"]
        assert meta.difficulty == "easy"
        assert meta.agent_timeout_sec == 60.0
        assert meta.verifier_timeout_sec == 30.0
        assert meta.cpus == 1
        assert meta.memory_mb == 512
        assert "shell" in meta.tags

    def test_parsed_instruction(self, fixture_dir):
        from tolokaforge_adapter_terminal_bench.task_parser import discover_tasks

        tasks = discover_tasks(fixture_dir)
        meta = tasks["echo-hello"]
        assert "Hello, World!" in meta.instruction

    def test_compose_file_path(self, fixture_dir):
        from tolokaforge_adapter_terminal_bench.task_parser import discover_tasks

        tasks = discover_tasks(fixture_dir)
        meta = tasks["echo-hello"]
        assert meta.compose_file.name == "docker-compose.yaml"
        assert meta.compose_file.exists()

    def test_single_container_task_is_discovered_without_a_compose_file(self, fixture_dir):
        """The corpus-majority shape: ``task.toml`` and a Dockerfile, nothing else.

        ``compose_file is None`` is the positive statement that this task
        declares one container, which is what tells materialisation to
        synthesise the compose doc rather than read one.
        """
        from tolokaforge_adapter_terminal_bench.task_parser import discover_tasks

        meta = discover_tasks(fixture_dir)["echo-hello-single"]
        assert meta.compose_file is None
        assert not (meta.task_dir / "task.yaml").exists()
        assert (meta.task_dir / "environment" / "Dockerfile").is_file()
        assert "greeting.txt" in meta.instruction

    def test_declared_verifier_timeout_is_carried_verbatim(self, fixture_dir):
        from tolokaforge_adapter_terminal_bench.task_parser import discover_tasks

        assert discover_tasks(fixture_dir)["echo-hello-single"].verifier_timeout_sec == 45.0

    def test_undeclared_verifier_timeout_is_none(self, tmp_path):
        """No ``[verifier]`` block leaves the grader's own default standing.

        A number invented here would reach the grading kind indistinguishable
        from one the task asked for, and silently outrank the default.
        """
        from tolokaforge_adapter_terminal_bench.task_parser import discover_tasks

        task_dir = tmp_path / "no-verifier-block"
        task_dir.mkdir()
        (task_dir / "task.toml").write_text('[metadata]\ndifficulty = "easy"\n')

        assert discover_tasks(tmp_path)["no-verifier-block"].verifier_timeout_sec is None

    def test_compose_under_environment_is_found(self, tmp_path):
        """``environment/docker-compose.yaml`` is the canonical location.

        197 of the 974 delivered tasks keep their compose there and 180 of
        those declare two or more services. Missing it would build the agent's
        container and silently drop every service it talks to — a task graded
        against a database that was never started.
        """
        import yaml as _yaml
        from tolokaforge_adapter_terminal_bench.task_parser import discover_tasks

        task_dir = tmp_path / "multi"
        (task_dir / "environment").mkdir(parents=True)
        (task_dir / "task.toml").write_text('[metadata]\ndifficulty = "easy"\n')
        compose = task_dir / "environment" / "docker-compose.yaml"
        compose.write_text(
            _yaml.safe_dump({"services": {"main": {"build": "."}, "db": {"image": "postgres:16"}}})
        )

        meta = discover_tasks(tmp_path)["multi"]
        assert meta.compose_file == compose
        with meta.compose_file.open() as handle:
            assert set(_yaml.safe_load(handle)["services"]) == {"main", "db"}

    def test_environment_compose_outranks_a_root_one(self, tmp_path):
        """Upstream reads only the ``environment/`` copy, so we do too."""
        import yaml as _yaml
        from tolokaforge_adapter_terminal_bench.task_parser import discover_tasks

        task_dir = tmp_path / "both"
        (task_dir / "environment").mkdir(parents=True)
        (task_dir / "task.toml").write_text('[metadata]\ndifficulty = "easy"\n')
        (task_dir / "docker-compose.yaml").write_text(
            _yaml.safe_dump({"services": {"main": {"build": "."}}})
        )
        (task_dir / "environment" / "docker-compose.yaml").write_text(
            _yaml.safe_dump({"services": {"main": {"build": "."}, "db": {"image": "postgres:16"}}})
        )

        meta = discover_tasks(tmp_path)["both"]
        assert meta.compose_file == task_dir / "environment" / "docker-compose.yaml"

    @pytest.mark.parametrize("declared", [0, -30, "sixty"])
    def test_an_unusable_verifier_timeout_is_refused_at_load(self, tmp_path, declared):
        """The grading kind enforces the same bound, but only after a trial is spent."""
        from tolokaforge_adapter_terminal_bench.task_parser import discover_tasks

        task_dir = tmp_path / "bad-timeout"
        task_dir.mkdir()
        (task_dir / "task.toml").write_text(
            f"[verifier]\ntimeout_sec = {declared!r}\n".replace("'", '"')
        )

        with pytest.raises(ValueError, match="verifier.timeout_sec"):
            discover_tasks(tmp_path)

    def test_empty_dir_returns_no_tasks(self, tmp_path):
        from tolokaforge_adapter_terminal_bench.task_parser import discover_tasks

        tasks = discover_tasks(tmp_path)
        assert tasks == {}


# =============================================================================
# compose_synthesis: task environment materialisation
# =============================================================================


def _write_task(
    tmp_path: Path, task_id: str, compose_body: dict, extras: dict[str, str] | None = None
):
    """Build a TerminalBenchTask on disk under ``tmp_path`` with the given compose body."""
    import yaml as _yaml
    from tolokaforge_adapter_terminal_bench.task_parser import TerminalBenchTask

    task_dir = tmp_path / task_id
    task_dir.mkdir()
    (task_dir / "docker-compose.yaml").write_text(_yaml.safe_dump(compose_body))
    for rel, content in (extras or {}).items():
        target = task_dir / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content)
    return TerminalBenchTask(
        task_id=task_id,
        task_dir=task_dir,
        compose_file=task_dir / "docker-compose.yaml",
        instruction="test",
    )


def _write_harbor_task(tmp_path: Path, task_id: str, compose_body: dict, extras=None):
    """A task in the canonical shape: compose under ``environment/``.

    The directory matters. Upstream reads that file in place, so paths inside
    it are relative to ``environment/`` rather than to the task root.
    """
    import yaml as _yaml
    from tolokaforge_adapter_terminal_bench.task_parser import TerminalBenchTask

    task_dir = tmp_path / task_id
    (task_dir / "environment").mkdir(parents=True)
    (task_dir / "environment" / "Dockerfile").write_text("FROM python:3.11-slim\n")
    compose = task_dir / "environment" / "docker-compose.yaml"
    compose.write_text(_yaml.safe_dump(compose_body))
    for rel, content in (extras or {}).items():
        target = task_dir / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content)
    return TerminalBenchTask(
        task_id=task_id,
        task_dir=task_dir,
        compose_file=compose,
        instruction="test",
    )


def _load_synthesised(env) -> dict:
    import yaml as _yaml

    with env.compose_file.open() as f:
        return _yaml.safe_load(f)


class TestComposeSynthesisFixBillingHolds:
    """The synthesised YAML for a real example task locks the emit contract."""

    def test_emitted_task_stack_shape(self, tmp_path):
        """The task stack owns only task-declared services — no runner, no db-service."""
        from tolokaforge_adapter_terminal_bench.compose_synthesis import (
            materialise_task_environment,
        )
        from tolokaforge_adapter_terminal_bench.task_parser import discover_tasks

        examples_dir = Path(__file__).parent.parent.parent / "examples" / "terminal_bench"
        tasks = discover_tasks(examples_dir)
        assert "fix-billing-holds" in tasks
        env = materialise_task_environment(tasks["fix-billing-holds"], staging_root=tmp_path)

        compose = _load_synthesised(env)
        assert set(compose["services"]) == {"main", "tests-vault"}
        main = compose["services"]["main"]
        assert main["image"] == "tbench-fix-billing-holds:local"
        assert main["container_name"] == "tbench_${TOLOKAFORGE_TRIAL_SLUG}_main"
        assert main["volumes"] == ["./_logs:/logs"]

        text = env.compose_file.read_text()
        assert "T_BENCH_" not in text
        assert "${CPUS}" not in text
        assert "${MEMORY}" not in text

    def test_engine_stack_owns_runner_and_db_service(self, tmp_path):
        """The run-scope engine stack has just the engine's own services;
        its runner depends only on db-service (INV: no cross-project depends_on)."""
        import yaml as _yaml
        from tolokaforge_adapter_terminal_bench.compose_synthesis import (
            materialise_task_environment,
        )
        from tolokaforge_adapter_terminal_bench.task_parser import discover_tasks

        examples_dir = Path(__file__).parent.parent.parent / "examples" / "terminal_bench"
        tasks = discover_tasks(examples_dir)
        env = materialise_task_environment(tasks["fix-billing-holds"], staging_root=tmp_path)

        with env.engine_compose_file.open() as f:
            engine = _yaml.safe_load(f)
        assert set(engine["services"]) == {"runner", "db-service"}
        assert engine["services"]["runner"]["depends_on"] == {
            "db-service": {"condition": "service_healthy"},
        }

    def test_environment_manifest_accepts_engine_compose_file(self, tmp_path):
        """The manifest's scalar ``compose_file`` mirrors the engine stack
        (owner of ``runner_service``, per INV-12), so its safety validators
        find the runner."""
        from tolokaforge_adapter_terminal_bench.compose_synthesis import (
            materialise_task_environment,
        )
        from tolokaforge_adapter_terminal_bench.task_parser import discover_tasks

        from tolokaforge.runner.models import EnvironmentManifest

        examples_dir = Path(__file__).parent.parent.parent / "examples" / "terminal_bench"
        tasks = discover_tasks(examples_dir)
        env = materialise_task_environment(tasks["fix-billing-holds"], staging_root=tmp_path)

        manifest = EnvironmentManifest(
            compose_file=env.engine_compose_file, runner_service="runner"
        )
        assert manifest.runner_service == "runner"


class TestComposeSynthesisAgentServiceResolution:
    def test_sole_service_is_agent(self, tmp_path):
        from tolokaforge_adapter_terminal_bench.compose_synthesis import (
            materialise_task_environment,
        )

        meta = _write_task(
            tmp_path,
            "app-only",
            {
                "services": {
                    "app": {
                        "image": "python:3.11-slim",
                        "command": ["sleep", "infinity"],
                    }
                }
            },
        )
        staging_root = tmp_path / "staging"
        env = materialise_task_environment(meta, staging_root=staging_root)

        assert env.agent_service == "app"
        compose = _load_synthesised(env)
        assert set(compose["services"]) == {"app", "tests-vault"}
        assert (
            compose["services"]["app"]["container_name"] == "tbench_${TOLOKAFORGE_TRIAL_SLUG}_app"
        )

    def test_multi_service_without_main_raises(self, tmp_path):
        from tolokaforge_adapter_terminal_bench.compose_synthesis import (
            materialise_task_environment,
        )

        meta = _write_task(
            tmp_path,
            "multi",
            {
                "services": {
                    "alice": {"image": "python:3.11-slim", "command": ["sleep", "infinity"]},
                    "bob": {"image": "python:3.11-slim", "command": ["sleep", "infinity"]},
                }
            },
        )
        with pytest.raises(ValueError, match=r"alice.*bob|bob.*alice"):
            materialise_task_environment(meta, staging_root=tmp_path / "staging")


class TestComposeSynthesisKeepAliveCommand:
    """A compose-bearing task whose image has no default process stays up.

    Provisioning waits on ``docker compose up --wait``. A container whose
    image was never given a CMD runs the base image's own default —
    ``bash`` for ``golang:1.22-bookworm`` — which exits the instant it
    starts, so the stack never comes up and every trial dies before the
    agent connects. Upstream supplies the command from a base compose layer
    the task never repeats; ``fix-delivery-convergence-lite`` says so in its
    own compose file ("given its command by Harbor") and was the measured
    casualty. :func:`_single_container_compose` already covers the 691 tasks
    that ship no compose file at all; these cover the ones that do.
    """

    def test_command_injected_when_dockerfile_declares_none(self, tmp_path):
        from tolokaforge_adapter_terminal_bench.compose_synthesis import (
            materialise_task_environment,
        )

        meta = _write_harbor_task(
            tmp_path,
            "no-cmd",
            {"services": {"main": {"build": {"context": "."}}}},
            extras={"environment/Dockerfile": "FROM golang:1.22-bookworm\nWORKDIR /app\n"},
        )
        env = materialise_task_environment(meta, staging_root=tmp_path / "staging")

        compose = _load_synthesised(env)
        assert compose["services"]["main"]["command"] == ["sh", "-c", "sleep infinity"]

    def test_dockerfile_cmd_is_left_to_run(self, tmp_path):
        """An image that already has a default process keeps it — overriding a
        real CMD with ``sleep infinity`` would silently stop the task's own
        service from ever starting."""
        from tolokaforge_adapter_terminal_bench.compose_synthesis import (
            materialise_task_environment,
        )

        meta = _write_harbor_task(
            tmp_path,
            "has-cmd",
            {"services": {"main": {"build": {"context": "."}}}},
            extras={
                "environment/Dockerfile": (
                    "FROM golang:1.22-bookworm\n# CMD in a comment does not count\n"
                    'CMD ["sleep", "infinity"]\n'
                )
            },
        )
        env = materialise_task_environment(meta, staging_root=tmp_path / "staging")

        assert "command" not in _load_synthesised(env)["services"]["main"]

    def test_dockerfile_entrypoint_is_left_to_run(self, tmp_path):
        from tolokaforge_adapter_terminal_bench.compose_synthesis import (
            materialise_task_environment,
        )

        meta = _write_harbor_task(
            tmp_path,
            "has-entrypoint",
            {"services": {"main": {"build": {"context": "."}}}},
            extras={
                "environment/Dockerfile": (
                    'FROM golang:1.22-bookworm\nentrypoint ["/entrypoint.sh"]\n'
                )
            },
        )
        env = materialise_task_environment(meta, staging_root=tmp_path / "staging")

        assert "command" not in _load_synthesised(env)["services"]["main"]

    def test_compose_declared_command_is_not_replaced(self, tmp_path):
        from tolokaforge_adapter_terminal_bench.compose_synthesis import (
            materialise_task_environment,
        )

        meta = _write_harbor_task(
            tmp_path,
            "compose-cmd",
            {
                "services": {
                    "main": {"build": {"context": "."}, "command": ["tail", "-f", "/dev/null"]}
                }
            },
            extras={"environment/Dockerfile": "FROM golang:1.22-bookworm\n"},
        )
        env = materialise_task_environment(meta, staging_root=tmp_path / "staging")

        assert _load_synthesised(env)["services"]["main"]["command"] == [
            "tail",
            "-f",
            "/dev/null",
        ]

    def test_compose_declared_entrypoint_is_not_joined_by_a_command(self, tmp_path):
        """A service with an ``entrypoint:`` and no ``command:`` is already
        told what to run; appending ``sleep infinity`` would be passed to it
        as arguments."""
        from tolokaforge_adapter_terminal_bench.compose_synthesis import (
            materialise_task_environment,
        )

        meta = _write_harbor_task(
            tmp_path,
            "compose-entrypoint",
            {"services": {"main": {"build": {"context": "."}, "entrypoint": "/entrypoint.sh"}}},
            extras={"environment/Dockerfile": "FROM golang:1.22-bookworm\n"},
        )
        env = materialise_task_environment(meta, staging_root=tmp_path / "staging")

        assert "command" not in _load_synthesised(env)["services"]["main"]


class TestComposeSynthesisRelativeBindSources:
    """Bind sources in an ``environment/`` compose file move with the file.

    Upstream reads that compose file in place, so ``./schema.sql`` in it
    means ``environment/schema.sql``; we emit one merged file at the staging
    root, one level up. Docker does not refuse a bind source that does not
    exist — it creates an empty *directory* and mounts it. That is how
    ``fix_resident_fund_liability_ledger`` came to mount a directory over
    postgres's ``/docker-entrypoint-initdb.d/10-schema.sql``, exit 1, and
    take the agent service down behind ``dependency failed to start``.
    """

    def _db_volumes(self, tmp_path, task_id, volumes):
        from tolokaforge_adapter_terminal_bench.compose_synthesis import (
            materialise_task_environment,
        )

        meta = _write_harbor_task(
            tmp_path,
            task_id,
            {
                "services": {
                    "main": {"build": {"context": "."}, "command": ["sleep", "infinity"]},
                    "db": {"image": "postgres:16-alpine", "volumes": volumes},
                }
            },
        )
        env = materialise_task_environment(meta, staging_root=tmp_path / "staging")
        return _load_synthesised(env)["services"]["db"]["volumes"]

    def test_relative_bind_source_is_rerooted(self, tmp_path):
        assert self._db_volumes(
            tmp_path,
            "ledger",
            ["./schema.sql:/docker-entrypoint-initdb.d/10-schema.sql:ro"],
        ) == ["./environment/schema.sql:/docker-entrypoint-initdb.d/10-schema.sql:ro"]

    def test_named_volume_is_left_alone(self, tmp_path):
        """``pgdata`` is a volume name, not a path. Re-rooting it would turn
        postgres's data volume into a bind mount of a directory we invent."""
        assert self._db_volumes(tmp_path, "named", ["pgdata:/var/lib/postgresql/data"]) == [
            "pgdata:/var/lib/postgresql/data"
        ]

    def test_absolute_source_is_left_alone(self, tmp_path):
        assert self._db_volumes(tmp_path, "abs", ["/var/run/docker.sock:/var/run/docker.sock"]) == [
            "/var/run/docker.sock:/var/run/docker.sock"
        ]

    def test_unsubstituted_variable_source_is_left_alone(self, tmp_path):
        """``${CONTEXT_DIR}`` resolves to the staging-relative environment
        directory on its own; re-rooting it first would double the segment."""
        assert self._db_volumes(tmp_path, "var", ["${CONTEXT_DIR}/seed.sql:/seed.sql"]) == [
            "./environment/seed.sql:/seed.sql"
        ]

    def test_long_form_bind_source_is_rerooted(self, tmp_path):
        assert self._db_volumes(
            tmp_path,
            "long",
            [{"type": "bind", "source": "./seed", "target": "/seed"}],
        ) == [{"type": "bind", "source": "./environment/seed", "target": "/seed"}]

    def test_long_form_named_volume_is_left_alone(self, tmp_path):
        assert self._db_volumes(
            tmp_path,
            "long-named",
            [{"type": "volume", "source": "pgdata", "target": "/var/lib/postgresql/data"}],
        ) == [{"type": "volume", "source": "pgdata", "target": "/var/lib/postgresql/data"}]

    def test_agent_mounts_we_append_are_not_rerooted(self, tmp_path):
        """``./tests`` and ``./_logs`` are authored against the staging root,
        not the task's compose file, so they must survive the pass that moves
        the task's own paths."""
        from tolokaforge_adapter_terminal_bench.compose_synthesis import (
            materialise_task_environment,
        )

        meta = _write_harbor_task(
            tmp_path,
            "agent-mounts",
            {
                "services": {
                    "main": {
                        "build": {"context": "."},
                        "command": ["sleep", "infinity"],
                        "volumes": ["./fixtures:/fixtures"],
                    }
                }
            },
        )
        env = materialise_task_environment(meta, staging_root=tmp_path / "staging")

        assert _load_synthesised(env)["services"]["main"]["volumes"] == [
            "./environment/fixtures:/fixtures",
            "./_logs:/logs",
        ]

    def test_root_compose_file_paths_are_not_moved(self, tmp_path):
        """A task whose compose file sits at the task root is already
        authored against the directory the merged file is staged from."""
        from tolokaforge_adapter_terminal_bench.compose_synthesis import (
            materialise_task_environment,
        )

        meta = _write_task(
            tmp_path,
            "root-compose",
            {
                "services": {
                    "main": {"image": "python:3.11-slim", "command": ["sleep", "infinity"]},
                    "db": {"image": "postgres:16-alpine", "volumes": ["./schema.sql:/schema.sql"]},
                }
            },
            extras={"schema.sql": "SELECT 1;\n"},
        )
        env = materialise_task_environment(meta, staging_root=tmp_path / "staging")

        assert _load_synthesised(env)["services"]["db"]["volumes"] == ["./schema.sql:/schema.sql"]


class TestComposeSynthesisResourceLimits:
    """Regression lock for the M3 CPUS/MEMORY resolution."""

    def test_deploy_limits_resolve_from_task_metadata(self, tmp_path):
        from tolokaforge_adapter_terminal_bench.compose_synthesis import (
            materialise_task_environment,
        )

        meta = _write_task(
            tmp_path,
            "deploy-limits",
            {
                "services": {
                    "main": {
                        "image": "${T_BENCH_TASK_DOCKER_CLIENT_IMAGE_NAME}",
                        "command": ["sleep", "infinity"],
                        "deploy": {
                            "resources": {
                                "limits": {"cpus": "${CPUS}", "memory": "${MEMORY}"},
                            }
                        },
                    }
                }
            },
        )
        env = materialise_task_environment(meta, staging_root=tmp_path / "staging")

        compose = _load_synthesised(env)
        limits = compose["services"]["main"]["deploy"]["resources"]["limits"]
        assert limits["cpus"] == "2"
        assert limits["memory"] == "4096M"


class TestComposeSynthesisStaging:
    def test_idempotent_second_call_returns_same_path(self, tmp_path):
        from tolokaforge_adapter_terminal_bench.compose_synthesis import (
            materialise_task_environment,
        )

        meta = _write_task(
            tmp_path,
            "idempotent",
            {"services": {"main": {"image": "python:3.11-slim"}}},
        )
        staging_root = tmp_path / "staging"

        first = materialise_task_environment(meta, staging_root=staging_root)
        second = materialise_task_environment(meta, staging_root=staging_root)

        assert first.staging_dir == second.staging_dir
        assert first.compose_file == second.compose_file
        assert first.engine_compose_file == second.engine_compose_file
        # Two subdirectories under staging_root — the task's digest-named
        # staging + the engine stack's digest-named shared dir.
        subdirs = sorted(p.name for p in staging_root.iterdir() if p.is_dir())
        assert len(subdirs) == 2
        assert any(name.startswith("engine-") for name in subdirs)
        assert any(name.startswith("idempotent-") for name in subdirs)

    def test_root_run_tests_promoted_to_tests_test_sh(self, tmp_path):
        from tolokaforge_adapter_terminal_bench.compose_synthesis import (
            materialise_task_environment,
        )

        meta = _write_task(
            tmp_path,
            "promote-script",
            {"services": {"main": {"image": "python:3.11-slim"}}},
            extras={"run-tests.sh": "#!/bin/bash\necho ok\n"},
        )
        env = materialise_task_environment(meta, staging_root=tmp_path / "staging")

        promoted = env.staging_dir / "tests" / "test.sh"
        assert promoted.exists()
        assert "echo ok" in promoted.read_text()

    def test_existing_tests_test_sh_wins(self, tmp_path):
        from tolokaforge_adapter_terminal_bench.compose_synthesis import (
            materialise_task_environment,
        )

        meta = _write_task(
            tmp_path,
            "existing-script",
            {"services": {"main": {"image": "python:3.11-slim"}}},
            extras={
                "run-tests.sh": "#!/bin/bash\necho root\n",
                "tests/test.sh": "#!/bin/bash\necho pack\n",
            },
        )
        env = materialise_task_environment(meta, staging_root=tmp_path / "staging")

        assert "echo pack" in (env.staging_dir / "tests" / "test.sh").read_text()

    def test_log_dirs_created(self, tmp_path):
        from tolokaforge_adapter_terminal_bench.compose_synthesis import (
            materialise_task_environment,
        )

        meta = _write_task(
            tmp_path,
            "log-dirs",
            {"services": {"main": {"image": "python:3.11-slim"}}},
        )
        env = materialise_task_environment(meta, staging_root=tmp_path / "staging")

        assert (env.staging_dir / "_logs" / "verifier").is_dir()
        assert (env.staging_dir / "_logs" / "agent").is_dir()

    def test_pycache_excluded(self, tmp_path):
        from tolokaforge_adapter_terminal_bench.compose_synthesis import (
            materialise_task_environment,
        )

        meta = _write_task(
            tmp_path,
            "no-cache",
            {"services": {"main": {"image": "python:3.11-slim"}}},
            extras={
                "tests/__pycache__/whatever.pyc": "bytes",
                "tests/test_something.py": "def test(): pass\n",
            },
        )
        env = materialise_task_environment(meta, staging_root=tmp_path / "staging")

        assert not (env.staging_dir / "tests" / "__pycache__").exists()
        assert (env.staging_dir / "tests" / "test_something.py").exists()


class TestComposeSynthesisContainerNameInterpolation:
    """Every task-stack service — agent, task-authored siblings, harness
    base — carries ``container_name`` that interpolates
    ``${TOLOKAFORGE_TRIAL_SLUG}``.

    Without the stamp, a task-authored ``container_name`` (or an anonymous
    service compose auto-names from the trial-scope project) can collide
    with a leftover container from the previous trial's teardown — the
    task stack materialises per trial, but Docker resource cleanup lags.
    Interpolating the slug always makes trial 2's names disjoint from
    trial 1's regardless of what the pack declared.
    """

    def test_task_authored_container_name_is_overwritten(self, tmp_path):
        """A task that pinned ``container_name: my_static_pg`` cannot smuggle
        that fixed name into the trial. The synthesis stamps its own."""
        from tolokaforge_adapter_terminal_bench.compose_synthesis import (
            materialise_task_environment,
        )

        meta = _write_task(
            tmp_path,
            "authored-name",
            {
                "services": {
                    "main": {"image": "python:3.11-slim"},
                    "helper": {"image": "postgres:16", "container_name": "my_static_pg"},
                }
            },
        )
        env = materialise_task_environment(meta, staging_root=tmp_path / "staging")
        compose = _load_synthesised(env)
        assert (
            compose["services"]["helper"]["container_name"]
            == "tbench_${TOLOKAFORGE_TRIAL_SLUG}_helper"
        )
        assert (
            compose["services"]["main"]["container_name"] == "tbench_${TOLOKAFORGE_TRIAL_SLUG}_main"
        )
        # The task's original literal never survives, so no collision with a
        # leftover of the same name across trials.
        assert "my_static_pg" not in env.compose_file.read_text()

    def test_harness_base_service_also_carries_the_interpolation(self, tmp_path):
        """The harness ``-base`` service is profile-gated (build-only, never
        started), but is stamped uniformly so no service in the task doc
        escapes the rule."""
        from tolokaforge_adapter_terminal_bench.compose_synthesis import (
            materialise_task_environment,
        )

        meta = _harness_task(tmp_path, "stamped", with_build=True)
        env = materialise_task_environment(
            meta, staging_root=tmp_path / "staging", agent_harness="claude-code"
        )
        compose = _load_synthesised(env)
        assert (
            compose["services"]["main-base"]["container_name"]
            == "tbench_${TOLOKAFORGE_TRIAL_SLUG}_main-base"
        )

    def test_engine_stack_services_carry_no_container_name(self, tmp_path):
        """The engine stack is run-scope — its ``.env`` never carries
        ``${TOLOKAFORGE_TRIAL_SLUG}``, so a container_name that referenced
        the placeholder there would leave the literal unresolved and cause
        an up-time collision. Engine services keep compose's own
        project-scoped naming instead."""
        import yaml as _yaml
        from tolokaforge_adapter_terminal_bench.compose_synthesis import (
            materialise_task_environment,
        )

        meta = _write_task(
            tmp_path,
            "engine-plain",
            {"services": {"main": {"image": "python:3.11-slim"}}},
        )
        env = materialise_task_environment(meta, staging_root=tmp_path / "staging")
        with env.engine_compose_file.open() as f:
            engine_doc = _yaml.safe_load(f)
        for name, body in engine_doc["services"].items():
            assert "container_name" not in body, (
                f"engine service {name!r} declared container_name — the run-scope stack "
                "would leave ${TOLOKAFORGE_TRIAL_SLUG} unresolved and collide across runs"
            )


class TestComposeSynthesisReservedNameCollision:
    def test_task_declares_runner_service_raises(self, tmp_path):
        from tolokaforge_adapter_terminal_bench.compose_synthesis import (
            materialise_task_environment,
        )

        meta = _write_task(
            tmp_path,
            "collides-with-runner",
            {
                "services": {
                    "main": {"image": "python:3.11-slim"},
                    "runner": {"image": "python:3.11-slim"},
                }
            },
        )
        with pytest.raises(
            ValueError, match="runner.*collides-with-runner|collides-with-runner.*runner"
        ):
            materialise_task_environment(meta, staging_root=tmp_path / "staging")

    def test_task_declares_db_service_raises(self, tmp_path):
        from tolokaforge_adapter_terminal_bench.compose_synthesis import (
            materialise_task_environment,
        )

        meta = _write_task(
            tmp_path,
            "collides-with-db",
            {
                "services": {
                    "main": {"image": "python:3.11-slim"},
                    "db-service": {"image": "postgres:16"},
                }
            },
        )
        with pytest.raises(ValueError, match="db-service"):
            materialise_task_environment(meta, staging_root=tmp_path / "staging")


class TestComposeSynthesisFloatingTagRejected:
    def test_latest_tag_rejected(self, tmp_path):
        from tolokaforge_adapter_terminal_bench.compose_synthesis import (
            materialise_task_environment,
        )

        meta = _write_task(
            tmp_path,
            "float-tag",
            {"services": {"main": {"image": "python:3.11-slim"}}},
        )
        with pytest.raises(ValueError, match="floating tag"):
            materialise_task_environment(
                meta, staging_root=tmp_path / "staging", image_tag="latest"
            )


class TestComposeSynthesisNoSubprocess:
    """Materialisation must stay daemon-free — the canonical adapter lane and dry-run depend on it."""

    def test_no_subprocess_invoked(self, tmp_path):
        from tolokaforge_adapter_terminal_bench.compose_synthesis import (
            materialise_task_environment,
        )

        meta = _write_task(
            tmp_path,
            "no-daemon",
            {"services": {"main": {"image": "python:3.11-slim"}}},
        )
        with patch("subprocess.Popen") as popen_mock:
            materialise_task_environment(meta, staging_root=tmp_path / "staging")
        popen_mock.assert_not_called()


# =============================================================================
# Harness mode: model-name resolution, image layering, skills, provider env
# =============================================================================


class TestHarnessModelPrefix:
    """A vendor CLI reaches OpenRouter through ``*_BASE_URL``, not litellm."""

    def test_openrouter_prefix_stripped_for_a_vendor_cli(self):
        """Claude-code no longer emits ``--model`` on the CLI (env quartet
        carries the model), but the resolved model name must still land in
        the env quartet with the ``openrouter/`` prefix stripped."""
        from tolokaforge_coding_harnesses import harness_command

        command = harness_command("claude-code", "go", "openrouter/anthropic/claude-sonnet-4-6")
        assert "export ANTHROPIC_MODEL=anthropic/claude-sonnet-4-6 " in command
        assert "openrouter/anthropic/claude-sonnet-4-6" not in command

    def test_codex_gets_the_bare_model_name(self):
        """codex refuses ``openai/gpt-5-mini`` as off-catalog and drops
        OPENAI_BASE_URL — the reference fix is the last-path-segment strip."""
        import shlex

        from tolokaforge_coding_harnesses import harness_command

        argv = shlex.split(harness_command("codex", "go", "openrouter/openai/gpt-5-mini"))
        assert argv[argv.index("--model") + 1] == "gpt-5-mini"

    def test_gemini_cli_gets_the_bare_model_name(self):
        import shlex

        from tolokaforge_coding_harnesses import harness_command

        argv = shlex.split(
            harness_command("gemini-cli", "go", "openrouter/google/gemini-2.5-flash")
        )
        assert argv[argv.index("--model") + 1] == "gemini-2.5-flash"

    def test_shipped_opencode_spec_declares_strip_openrouter_prefix_false(self):
        """Opencode's config template defines a provider literally named
        ``openrouter`` — stripping the prefix would re-route
        ``openrouter/<vendor>/<model>`` to a provider its config never
        declared. Lock the shipped default."""
        from tolokaforge_coding_harnesses import HARNESSES

        assert HARNESSES["opencode"].strip_openrouter_prefix is False

    def test_opencode_preserves_openrouter_prefix_so_config_provider_block_wins(self):
        """The user-visible behavior of the flag: an ``openrouter/vendor/model``
        slug reaches the opencode CLI intact so opencode routes to its
        ``openrouter`` provider block. If this test flips, opencode 401s
        again on Muse-family models — opencode's config declares no
        ``meta`` / ``qwen`` provider, so a stripped slug re-routes into a
        nonexistent block."""
        from tolokaforge_coding_harnesses import harness_model

        assert (
            harness_model("openrouter/meta/muse-glimmer-30b", "opencode")
            == "openrouter/meta/muse-glimmer-30b"
        )

    def test_default_strip_openrouter_prefix_removes_the_prefix(self):
        """Default preserves the pre-existing behavior for every harness
        besides opencode — kimi-code, claude-code, codex, grok-build,
        gemini-cli all rely on the strip."""
        from tolokaforge_coding_harnesses import harness_model

        assert (
            harness_model("openrouter/anthropic/claude-sonnet-5", "claude-code")
            == "anthropic/claude-sonnet-5"
        )

    def test_a_bare_model_name_is_untouched_for_claude_code(self):
        from tolokaforge_coding_harnesses import harness_model

        assert (
            harness_model("anthropic/claude-sonnet-4-6", "claude-code")
            == "anthropic/claude-sonnet-4-6"
        )

    def test_only_a_leading_prefix_is_stripped(self):
        from tolokaforge_coding_harnesses import harness_model

        assert harness_model("vendor/openrouter/x") == "vendor/openrouter/x"

    def test_the_engine_loop_never_rewrites_the_model(self, tmp_path):
        """litellm needs the prefix to pick its OpenRouter handler, and the
        engine loop hands the run config's model straight to litellm — so the
        adapter must not touch it (and publishes no CLI command at all)."""
        from tolokaforge_adapter_terminal_bench.adapter import TerminalBenchAdapter

        fixture_dir = Path(__file__).parent.parent / "data" / "terminal_bench_tasks"
        adapter = TerminalBenchAdapter(
            {"terminal_bench_dir": str(fixture_dir), "staging_root": str(tmp_path)}
        )
        metadata = adapter.to_task_description("echo-hello").metadata
        assert "agent_harness_command" not in metadata
        assert "agent_harness_model" not in metadata


_CONTENT_DIGEST = re.compile(r"^[0-9a-f]{8}$")


def _assert_layered_image(image: str, expected_prefix: str) -> None:
    """The layered ref is ``<base>-<harness>-<version>-<content digest>``.

    Asserted as prefix + digest shape rather than one literal: the digest
    moves whenever the layer's build context does, which is the point of it.
    """
    prefix, _, digest = image.rpartition("-")
    assert prefix == expected_prefix, image
    assert _CONTENT_DIGEST.match(digest), image


def _harness_task(tmp_path: Path, task_id: str, *, with_build: bool):
    main: dict = {"image": "${T_BENCH_TASK_DOCKER_CLIENT_IMAGE_NAME}"}
    if with_build:
        main["build"] = {"context": "./environment"}
    return _write_task(
        tmp_path,
        task_id,
        {"services": {"main": main}},
        extras={"environment/Dockerfile": "FROM python:3.11-slim\n"},
    )


class TestComposeSynthesisHarnessLayer:
    """Harness mode splits the agent image into base + CLI layer."""

    def test_default_harness_leaves_compose_and_staging_untouched(self, tmp_path):
        from tolokaforge_adapter_terminal_bench.compose_synthesis import (
            materialise_task_environment,
        )

        meta = _harness_task(tmp_path, "plain", with_build=True)
        env = materialise_task_environment(meta, staging_root=tmp_path / "staging")

        compose = _load_synthesised(env)
        assert set(compose["services"]) == {"main", "tests-vault"}
        assert compose["services"]["main"]["image"] == "tbench-plain:local"
        assert env.base_build_service is None
        assert not (env.staging_dir / "_harness").exists()

    def test_layered_compose_declares_base_and_layer(self, tmp_path):
        from tolokaforge_adapter_terminal_bench.compose_synthesis import (
            materialise_task_environment,
        )

        meta = _harness_task(tmp_path, "layered", with_build=True)
        env = materialise_task_environment(
            meta, staging_root=tmp_path / "staging", agent_harness="claude-code"
        )

        compose = _load_synthesised(env)
        assert set(compose["services"]) == {"main", "main-base", "tests-vault"}

        base = compose["services"]["main-base"]
        assert base["image"] == "tbench-layered:local"
        assert base["build"] == {"context": "./environment"}
        assert base["profiles"] == ["tolokaforge-build"]

        main = compose["services"]["main"]
        _assert_layered_image(main["image"], "tbench-layered:local-claude-code-2.1.233")
        assert main["build"] == {
            "context": ".",
            "dockerfile": "_harness/harness.Dockerfile",
        }
        assert env.base_build_service == "main-base"

    def test_base_service_never_starts_with_the_stack(self, tmp_path):
        """A compose profile is what keeps the build-only service out of ``up``."""
        from tolokaforge_adapter_terminal_bench.compose_synthesis import (
            materialise_task_environment,
        )

        meta = _harness_task(tmp_path, "profiled", with_build=True)
        env = materialise_task_environment(
            meta, staging_root=tmp_path / "staging", agent_harness="codex"
        )
        compose = _load_synthesised(env)
        assert compose["services"]["main-base"]["profiles"]
        assert "profiles" not in compose["services"]["main"]

    def test_harness_dockerfile_layers_on_the_base_image(self, tmp_path):
        from tolokaforge_adapter_terminal_bench.compose_synthesis import (
            materialise_task_environment,
        )

        meta = _harness_task(tmp_path, "dockerfile", with_build=True)
        env = materialise_task_environment(
            meta, staging_root=tmp_path / "staging", agent_harness="gemini-cli"
        )

        dockerfile = (env.staging_dir / "_harness" / "harness.Dockerfile").read_text()
        assert dockerfile.splitlines()[0] == "FROM tbench-dockerfile:local"
        assert "install-harness.sh npm @google/gemini-cli 0.55.1" in dockerfile
        assert (env.staging_dir / "_harness" / "install-harness.sh").exists()

    def test_task_without_build_context_inherits_the_environment_build(self, tmp_path):
        """A compose that names no build still has to name something buildable.

        The upstream harness supplies ``build.context: ${CONTEXT_DIR}`` from
        its own base layer, so 158 of the canonical compose files declare none.
        Taking them at their word left the agent service on a locally-tagged
        image with nothing in the stack building it, which compose can only
        answer by trying to pull a tag that was never pushed.
        """
        from tolokaforge_adapter_terminal_bench.compose_synthesis import (
            materialise_task_environment,
        )

        meta = _harness_task(tmp_path, "prebuilt", with_build=False)
        env = materialise_task_environment(
            meta, staging_root=tmp_path / "staging", agent_harness="claude-code"
        )

        compose = _load_synthesised(env)
        assert compose["services"]["main-base"]["build"] == {"context": "./environment"}
        assert env.base_build_service == "main-base"
        _assert_layered_image(
            compose["services"]["main"]["image"], "tbench-prebuilt:local-claude-code-2.1.233"
        )

    def test_registry_base_is_pulled_not_built(self, tmp_path):
        from tolokaforge_adapter_terminal_bench.compose_synthesis import (
            materialise_task_environment,
        )

        meta = _harness_task(tmp_path, "registry", with_build=True)
        env = materialise_task_environment(
            meta,
            staging_root=tmp_path / "staging",
            image_registry="reg.example/tbench",
            image_tag="v1",
            agent_harness="codex",
        )

        compose = _load_synthesised(env)
        assert "main-base" not in compose["services"]
        assert env.base_build_service is None
        _assert_layered_image(
            compose["services"]["main"]["image"], "reg.example/tbench/registry:v1-codex-0.147.0"
        )
        dockerfile = (env.staging_dir / "_harness" / "harness.Dockerfile").read_text()
        assert dockerfile.startswith("FROM reg.example/tbench/registry:v1\n")

    def test_editing_an_injected_script_moves_the_layered_image_ref(self, tmp_path, monkeypatch):
        """The regression this class exists for: an edit to a file the layer
        bakes in must reach the container. It only can if the image ref moves
        — a caller that reuses an image because its ref resolves otherwise
        runs the previous build, and a dead agent reads back as a trial."""
        from tolokaforge_adapter_terminal_bench import compose_synthesis
        from tolokaforge_adapter_terminal_bench.compose_synthesis import (
            materialise_task_environment,
        )

        meta = _harness_task(tmp_path, "edited", with_build=True)
        before = materialise_task_environment(
            meta, staging_root=tmp_path / "staging", agent_harness="claude-code"
        )

        edited = tmp_path / "install-harness.sh"
        edited.write_text((compose_synthesis.INSTALL_SCRIPT).read_text() + "\n# one more line\n")
        monkeypatch.setattr(compose_synthesis, "INSTALL_SCRIPT", edited)

        after = materialise_task_environment(
            meta, staging_root=tmp_path / "staging", agent_harness="claude-code"
        )
        assert after.agent_image != before.agent_image

    def test_editing_a_skill_moves_the_layered_image_ref(self, tmp_path):
        """The bundle is baked in by the shipped ``SkillDelivery``'s ``COPY``,
        so its bytes are part of the image's identity too."""
        from tolokaforge_adapter_terminal_bench.compose_synthesis import (
            materialise_task_environment,
        )

        meta = _harness_task(tmp_path, "skilled", with_build=True)
        skill = meta.task_dir / "skills" / "a" / "SKILL.md"
        skill.parent.mkdir(parents=True)
        skill.write_text("before\n")
        object.__setattr__(meta, "harness_skills_dir", "skills")

        before = materialise_task_environment(
            meta, staging_root=tmp_path / "staging", agent_harness="claude-code"
        )
        skill.write_text("after\n")
        after = materialise_task_environment(
            meta, staging_root=tmp_path / "staging", agent_harness="claude-code"
        )
        assert after.agent_image != before.agent_image

    def test_the_layered_image_ref_is_reproducible(self, tmp_path):
        """Two materialisations of untouched inputs must land on the same ref,
        or the skip never fires and every run rebuilds (and the canonical
        snapshots holding the ref would be machine-dependent)."""
        from tolokaforge_adapter_terminal_bench.compose_synthesis import (
            materialise_task_environment,
        )

        meta = _harness_task(tmp_path, "stable", with_build=True)
        refs = {
            materialise_task_environment(
                meta, staging_root=tmp_path / f"staging-{n}", agent_harness="claude-code"
            ).agent_image
            for n in range(2)
        }
        assert len(refs) == 1

    def test_switching_harness_changes_the_staging_digest(self, tmp_path):
        from tolokaforge_adapter_terminal_bench.compose_synthesis import (
            materialise_task_environment,
        )

        meta = _harness_task(tmp_path, "digest", with_build=True)
        a = materialise_task_environment(
            meta, staging_root=tmp_path / "staging", agent_harness="claude-code"
        )
        b = materialise_task_environment(
            meta, staging_root=tmp_path / "staging", agent_harness="codex"
        )
        assert a.staging_dir != b.staging_dir

    def test_unknown_harness_rejected(self, tmp_path):
        from tolokaforge_adapter_terminal_bench.compose_synthesis import (
            materialise_task_environment,
        )

        meta = _harness_task(tmp_path, "bad", with_build=True)
        with pytest.raises(ValueError, match="agent_harness"):
            materialise_task_environment(
                meta, staging_root=tmp_path / "staging", agent_harness="nope"
            )

    def test_task_declaring_base_service_name_raises_under_harness_mode(self, tmp_path):
        from tolokaforge_adapter_terminal_bench.compose_synthesis import (
            materialise_task_environment,
        )

        meta = _write_task(
            tmp_path,
            "collide",
            {
                "services": {
                    "main": {"image": "python:3.11-slim"},
                    "main-base": {"image": "busybox"},
                }
            },
        )
        with pytest.raises(ValueError, match="main-base"):
            materialise_task_environment(
                meta, staging_root=tmp_path / "staging", agent_harness="claude-code"
            )

    def test_the_same_task_is_fine_without_a_harness(self, tmp_path):
        """No harness, no injected base service — so nothing to collide with.

        The task-authored ``main-base`` sibling survives verbatim except for
        the ``container_name`` the trial-slug interpolation stamps on every
        task-stack service.
        """
        from tolokaforge_adapter_terminal_bench.compose_synthesis import (
            materialise_task_environment,
        )

        meta = _write_task(
            tmp_path,
            "collide-ok",
            {
                "services": {
                    "main": {"image": "python:3.11-slim"},
                    "main-base": {"image": "busybox"},
                }
            },
        )
        env = materialise_task_environment(meta, staging_root=tmp_path / "staging")
        assert _load_synthesised(env)["services"]["main-base"] == {
            "image": "busybox",
            "container_name": "tbench_${TOLOKAFORGE_TRIAL_SLUG}_main-base",
        }

    def test_layered_manifest_still_validates(self, tmp_path):
        """The engine compose file is the manifest's scalar mirror (owns
        ``runner_service`` per INV-12); the safety validators run against it.
        The task compose file's ``main-base`` build-only service lives on
        the task stack and is checked separately by ``_services_in_stack``."""
        import yaml as _yaml
        from tolokaforge_adapter_terminal_bench.compose_synthesis import (
            materialise_task_environment,
        )

        meta = _harness_task(tmp_path, "manifest", with_build=True)
        env = materialise_task_environment(
            meta, staging_root=tmp_path / "staging", agent_harness="claude-code"
        )
        manifest = EnvironmentManifest(
            compose_file=env.engine_compose_file, runner_service="runner"
        )
        assert "runner" in manifest.load_compose()["services"]
        with env.compose_file.open() as f:
            task_doc = _yaml.safe_load(f)
        assert "main-base" in task_doc["services"]


def _skills_task(tmp_path: Path, task_id: str, declared: str | None, files: dict[str, str]):
    """A task pack on disk declaring *declared* as its skills bundle.

    Goes through ``discover_tasks`` rather than constructing the dataclass, so
    the declaration is validated the way a real pack's is.
    """
    from tolokaforge_adapter_terminal_bench.task_parser import discover_tasks

    task_dir = tmp_path / task_id
    task_dir.mkdir(parents=True, exist_ok=True)
    (task_dir / "docker-compose.yaml").write_text(
        "services:\n  main:\n    build:\n      context: ./environment\n"
        "    image: ${T_BENCH_TASK_DOCKER_CLIENT_IMAGE_NAME}\n"
    )
    (task_dir / "environment").mkdir()
    (task_dir / "environment" / "Dockerfile").write_text("FROM python:3.11-slim\n")
    declaration = "" if declared is None else f"harness_skills_dir: {declared}\n"
    (task_dir / "task.yaml").write_text(f"instruction: do the thing\n{declaration}")
    for rel, content in files.items():
        target = task_dir / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content)
    return discover_tasks(tmp_path)[task_id]


class TestHarnessSkillsBundle:
    """A task pack ships its own skills; the operator's home directory never does.

    The parity policy refuses the out-of-tree host's ``~/.claude/skills``
    smuggling because a
    reward that depends on the eval machine's home directory is not a
    reproducible reward. These tests lock the replacement: the bundle is
    declared by the pack, contained inside it, copied only by a harness that
    reads skills, and hashed onto the artifact when it is.
    """

    def test_a_declared_bundle_is_parsed_as_declared(self, tmp_path):
        meta = _skills_task(tmp_path, "declared", "skills/", {"skills/README.md": "s"})
        assert meta.harness_skills_dir == "skills/"

    def test_no_declaration_is_no_bundle(self, tmp_path):
        meta = _skills_task(tmp_path, "bare", None, {})
        assert meta.harness_skills_dir is None

    def test_an_absolute_path_is_refused(self, tmp_path):
        with pytest.raises(ValueError, match="absolute path"):
            _skills_task(tmp_path, "absolute", "/etc/skills", {})

    def test_a_traversal_out_of_the_pack_is_refused(self, tmp_path):
        """``../`` is the direct route back to the operator's own files."""
        (tmp_path / "outside").mkdir()
        (tmp_path / "outside" / "SKILL.md").write_text("smuggled")
        with pytest.raises(ValueError, match="outside the task directory"):
            _skills_task(tmp_path, "traversal", "../outside", {})

    def test_a_symlink_out_of_the_pack_is_refused(self, tmp_path):
        """The traversal a pure string check would wave through.

        ``shutil.copytree`` follows symlinks when staging, so a link pointing at
        the operator's skills would copy their contents into the build context —
        exactly the contamination the policy rejects, wearing a relative path.
        """
        outside = tmp_path / "elsewhere"
        outside.mkdir()
        (outside / "SKILL.md").write_text("smuggled")
        task_dir = tmp_path / "linked"
        task_dir.mkdir()
        (task_dir / "skills").symlink_to(outside, target_is_directory=True)
        with pytest.raises(ValueError, match="outside the task directory"):
            _skills_task(tmp_path, "linked", "skills", {})

    def test_a_missing_directory_is_refused(self, tmp_path):
        """A typo must not read as "this task ships no skills"."""
        with pytest.raises(ValueError, match="not a directory"):
            _skills_task(tmp_path, "missing", "skils/", {})

    def test_a_file_is_not_a_bundle(self, tmp_path):
        with pytest.raises(ValueError, match="not a directory"):
            _skills_task(tmp_path, "file", "skills", {"skills": "not a directory"})

    def test_the_layer_copies_the_bundle_for_a_harness_that_reads_skills(self, tmp_path):
        from tolokaforge_adapter_terminal_bench.compose_synthesis import (
            materialise_task_environment,
        )

        meta = _skills_task(tmp_path, "copied", "skills/", {"skills/README.md": "s"})
        env = materialise_task_environment(
            meta, staging_root=tmp_path / "staging", agent_harness="claude-code"
        )
        dockerfile = (env.staging_dir / "_harness" / "harness.Dockerfile").read_text()
        assert "COPY skills/. /root/.claude/skills/" in dockerfile

    def test_the_bundle_survives_the_build_context_exclusions(self, tmp_path):
        """``.dockerignore`` excludes the staging tree, so the COPY needs an exception.

        Without it the layer's ``COPY`` fails the build outright — the bundle is
        not silently skipped, but the failure is a `docker build` error many
        steps from the cause.
        """
        from tolokaforge_adapter_terminal_bench.compose_synthesis import (
            materialise_task_environment,
        )

        meta = _skills_task(tmp_path, "context", "skills/", {"skills/nested/SKILL.md": "s"})
        env = materialise_task_environment(
            meta, staging_root=tmp_path / "staging", agent_harness="claude-code"
        )
        patterns = (env.staging_dir / ".dockerignore").read_text().split()
        assert "!skills" in patterns
        assert "!skills/**" in patterns

    def test_the_copy_line_follows_the_cli_install(self, tmp_path):
        """The CLI is installed before its skills land, so the layer cache
        invalidates on a bundle edit without reinstalling the CLI."""
        from tolokaforge_adapter_terminal_bench.compose_synthesis import (
            materialise_task_environment,
        )

        meta = _skills_task(tmp_path, "ordered", "skills/", {"skills/README.md": "s"})
        env = materialise_task_environment(
            meta, staging_root=tmp_path / "staging", agent_harness="claude-code"
        )
        lines = (env.staging_dir / "_harness" / "harness.Dockerfile").read_text().splitlines()
        assert lines[-1].startswith("COPY skills/.")
        assert lines[-2].startswith("RUN sh /opt/tolokaforge/install-harness.sh")

    def test_a_harness_that_reads_no_skills_drops_the_bundle_loudly(self, tmp_path):
        """Dropped, not refused — one task still runs under every harness."""
        from tolokaforge_adapter_terminal_bench.compose_synthesis import (
            materialise_task_environment,
        )

        meta = _skills_task(tmp_path, "dropped", "skills/", {"skills/README.md": "s"})
        with pytest.warns(UserWarning, match="declares no skills_dir_target"):
            env = materialise_task_environment(
                meta, staging_root=tmp_path / "staging", agent_harness="codex"
            )
        dockerfile = (env.staging_dir / "_harness" / "harness.Dockerfile").read_text()
        assert "COPY skills" not in dockerfile

    def test_a_pack_without_skills_warns_about_nothing(self, tmp_path, recwarn):
        from tolokaforge_adapter_terminal_bench.compose_synthesis import (
            materialise_task_environment,
        )

        meta = _skills_task(tmp_path, "quiet", None, {})
        materialise_task_environment(meta, staging_root=tmp_path / "staging", agent_harness="codex")
        assert [w for w in recwarn if "skills_dir_target" in str(w.message)] == []

    def test_editing_the_bundle_restages_the_build_context(self, tmp_path):
        """The staged Dockerfile is only valid for the bundle it was built
        against, so a bundle edit must not reuse the previous staging dir."""
        from tolokaforge_adapter_terminal_bench.compose_synthesis import (
            materialise_task_environment,
        )

        meta = _skills_task(tmp_path, "restaged", "skills/", {"skills/README.md": "before"})
        first = materialise_task_environment(
            meta, staging_root=tmp_path / "staging", agent_harness="claude-code"
        )
        (meta.task_dir / "skills" / "README.md").write_text("after")
        second = materialise_task_environment(
            meta, staging_root=tmp_path / "staging", agent_harness="claude-code"
        )
        assert first.staging_dir != second.staging_dir

    def test_the_bundle_digest_reads_path_and_content(self, tmp_path):
        """A rename with identical bytes is a different bundle: the path is how
        the CLI discovers a skill."""
        from tolokaforge_adapter_terminal_bench.compose_synthesis import skills_bundle_digest

        meta = _skills_task(tmp_path, "digest", "skills/", {"skills/a/SKILL.md": "same"})
        before = skills_bundle_digest(meta.task_dir, meta.harness_skills_dir)

        (meta.task_dir / "skills" / "a" / "SKILL.md").rename(meta.task_dir / "skills" / "b.md")
        renamed = skills_bundle_digest(meta.task_dir, meta.harness_skills_dir)
        assert renamed != before

        (meta.task_dir / "skills" / "b.md").write_text("edited")
        assert skills_bundle_digest(meta.task_dir, meta.harness_skills_dir) != renamed

    def test_the_artifact_records_the_bundle_that_reached_the_image(self, tmp_path):
        from tolokaforge_adapter_terminal_bench.adapter import TerminalBenchAdapter
        from tolokaforge_adapter_terminal_bench.compose_synthesis import skills_bundle_digest

        fixture_dir = Path(__file__).parent.parent / "data" / "terminal_bench_tasks"
        adapter = TerminalBenchAdapter(
            {
                "terminal_bench_dir": str(fixture_dir),
                "task_ids": ["echo-hello-skills"],
                "staging_root": str(tmp_path),
                "agent_harness": "claude-code",
                "agent_model": "m",
            }
        )
        metadata = adapter.to_task_description("echo-hello-skills").metadata
        assert metadata["harness_skills_bundle_sha"] == skills_bundle_digest(
            fixture_dir / "echo-hello-skills", "skills/"
        )

    def test_a_task_without_a_bundle_omits_the_key(self, tmp_path):
        """Absent has to stay distinguishable from "hashed to something"."""
        from tolokaforge_adapter_terminal_bench.adapter import TerminalBenchAdapter

        fixture_dir = Path(__file__).parent.parent / "data" / "terminal_bench_tasks"
        adapter = TerminalBenchAdapter(
            {
                "terminal_bench_dir": str(fixture_dir),
                "task_ids": ["echo-hello"],
                "staging_root": str(tmp_path),
                "agent_harness": "claude-code",
                "agent_model": "m",
            }
        )
        metadata = adapter.to_task_description("echo-hello").metadata
        assert "harness_skills_bundle_sha" not in metadata

    def test_a_dropped_bundle_is_not_recorded_as_installed(self, tmp_path):
        """The harness read no skills, so the artifact must not claim a bundle."""
        from tolokaforge_adapter_terminal_bench.adapter import TerminalBenchAdapter

        fixture_dir = Path(__file__).parent.parent / "data" / "terminal_bench_tasks"
        adapter = TerminalBenchAdapter(
            {
                "terminal_bench_dir": str(fixture_dir),
                "task_ids": ["echo-hello-skills"],
                "staging_root": str(tmp_path),
                "agent_harness": "codex",
                "agent_model": "m",
            }
        )
        metadata = adapter.to_task_description("echo-hello-skills").metadata
        assert "harness_skills_bundle_sha" not in metadata

    @staticmethod
    def _spec_with_target(target: str):
        from tolokaforge_coding_harnesses import HarnessSpec

        return HarnessSpec(
            install_source="cli",
            version="1.0.0",
            argv_prefix=("cli",),
            argv_suffix=(),
            skills_dir_target=target,
        )

    @pytest.mark.parametrize(
        "target",
        [
            "~/.claude/skills/",
            "$HOME/.claude/skills/",
            ".claude/skills/",
        ],
    )
    def test_a_target_nothing_will_expand_is_refused_at_registry_load(self, target):
        """Only two shapes are a skills path: absolute, or rooted at a
        ``${VAR}`` construct the resolver answers.

        A brace-less ``$HOME/...`` is the case worth naming: it is legal in a
        ``config_files`` key, because a shell writes that file. Nothing expands
        it here — the resolver leaves it alone and Docker would read it off the
        image's own ``ENV``, so the bundle would land somewhere the CLI never
        looks and the trial would still record skills.
        """
        with pytest.raises(ValueError, match="skills_dir_target"):
            self._spec_with_target(target)

    def test_a_construct_rooted_target_is_accepted(self):
        """The resolver answers it before delivery sees it."""
        assert self._spec_with_target("${HOME}/.claude/skills/").skills_dir_target == (
            "${HOME}/.claude/skills/"
        )


class TestTerminalBenchAdapterHarnessImageBuilds:
    """Harness mode declares two builds, base before layer."""

    def test_base_precedes_layer(self, tmp_path):
        from tolokaforge_adapter_terminal_bench.adapter import TerminalBenchAdapter

        examples_dir = Path(__file__).parent.parent.parent / "examples" / "terminal_bench"
        adapter = TerminalBenchAdapter(
            {
                "terminal_bench_dir": str(examples_dir),
                "task_ids": ["fix-billing-holds"],
                "staging_root": str(tmp_path),
                "agent_harness": "claude-code",
                "agent_model": "m",
            }
        )
        reqs = adapter.docker_stack_requirements()
        assert [b.service for b in reqs.image_builds] == ["main-base", "main"]

    def test_default_harness_declares_one_build(self, tmp_path):
        from tolokaforge_adapter_terminal_bench.adapter import TerminalBenchAdapter

        examples_dir = Path(__file__).parent.parent.parent / "examples" / "terminal_bench"
        adapter = TerminalBenchAdapter(
            {
                "terminal_bench_dir": str(examples_dir),
                "task_ids": ["fix-billing-holds"],
                "staging_root": str(tmp_path),
            }
        )
        reqs = adapter.docker_stack_requirements()
        assert [b.service for b in reqs.image_builds] == ["main"]

    def test_unknown_harness_rejected_at_construction(self, tmp_path):
        from tolokaforge_adapter_terminal_bench.adapter import TerminalBenchAdapter

        fixture_dir = Path(__file__).parent.parent / "data" / "terminal_bench_tasks"
        with pytest.raises(ValueError, match="agent_harness"):
            TerminalBenchAdapter(
                {
                    "terminal_bench_dir": str(fixture_dir),
                    "staging_root": str(tmp_path),
                    "agent_harness": "terminus-3",
                    "agent_model": "m",
                }
            )


class TestProviderEnvWire:
    """Provider credentials reach the container through the per-trial ``.env``."""

    @pytest.fixture
    def fixture_dir(self) -> Path:
        return Path(__file__).parent.parent / "data" / "terminal_bench_tasks"

    def _adapter(self, fixture_dir, tmp_path, **extra):
        from tolokaforge_adapter_terminal_bench.adapter import TerminalBenchAdapter

        return TerminalBenchAdapter(
            {
                "terminal_bench_dir": str(fixture_dir),
                "staging_root": str(tmp_path),
                "agent_harness": "claude-code",
                "agent_model": "openrouter/anthropic/claude-sonnet-4-6",
                **extra,
            }
        )

    def test_keys_land_in_task_stack_inputs(self, fixture_dir, tmp_path):
        """Provider keys ride the trial-scope task stack — its ``.env`` gets
        the values written per-trial. The run-scope engine stack takes none."""
        adapter = self._adapter(
            fixture_dir,
            tmp_path,
            agent_provider_env={
                "ANTHROPIC_API_KEY": "sk-test",
                "ANTHROPIC_BASE_URL": "https://proxy.example",
            },
        )
        patch_ = adapter.get_task("echo-hello").environment_manifest
        assert patch_.stacks["task"].inputs == {
            "TBENCH_PROVIDER_ANTHROPIC_API_KEY": "sk-test",
            "TBENCH_PROVIDER_ANTHROPIC_BASE_URL": "https://proxy.example",
        }
        assert patch_.stacks["engine"].inputs == {}

    def test_keys_survive_into_the_resolved_task_stack(self, fixture_dir, tmp_path):
        adapter = self._adapter(
            fixture_dir, tmp_path, agent_provider_env={"OPENAI_API_KEY": "sk-openai"}
        )
        manifest = adapter.to_task_description("echo-hello").environment_manifest
        assert manifest is not None
        task_decl = next(decl for decl in manifest.stacks if decl.stack_id == "task")
        assert task_decl.inputs["TBENCH_PROVIDER_OPENAI_API_KEY"] == "sk-openai"

    def test_agent_service_binds_them_to_a_namespaced_compose_input(self, fixture_dir, tmp_path):
        """Names only in the compose file — the value comes from the ``.env``."""
        adapter = self._adapter(
            fixture_dir, tmp_path, agent_provider_env={"GOOGLE_API_KEY": "sk-google"}
        )
        env = adapter._environment("echo-hello")
        environment = _load_synthesised(env)["services"]["main"]["environment"]
        assert "GOOGLE_API_KEY=${TBENCH_PROVIDER_GOOGLE_API_KEY}" in environment
        # TEST_DIR went with the /tests mount; see TestAgentCannotReadTheSuite.
        assert not any(str(entry).startswith("TEST_DIR") for entry in environment)
        assert "sk-google" not in env.compose_file.read_text()

    def test_the_compose_input_is_namespaced_away_from_the_provider_name(
        self, fixture_dir, tmp_path
    ):
        """Compose reads ``${VAR}`` from the invoking shell before the per-trial
        ``.env``. Interpolating the bare provider name would let whatever
        ``ANTHROPIC_API_KEY`` the operator's shell holds silently replace the
        declared value — a real key inside a benchmark container, and in its
        trial artifacts. Nothing sets the prefixed name by accident."""
        adapter = self._adapter(
            fixture_dir, tmp_path, agent_provider_env={"ANTHROPIC_API_KEY": "sk-declared"}
        )
        text = adapter._environment("echo-hello").compose_file.read_text()
        assert "${TBENCH_PROVIDER_ANTHROPIC_API_KEY}" in text
        assert "${ANTHROPIC_API_KEY}" not in text
        # A bare name would be a pass-through, which resolves the same unsafe way.
        environment = _load_synthesised(adapter._environment("echo-hello"))["services"]["main"][
            "environment"
        ]
        assert "ANTHROPIC_API_KEY" not in environment

    def test_task_bound_key_is_not_overwritten(self, tmp_path):
        from tolokaforge_adapter_terminal_bench.compose_synthesis import (
            materialise_task_environment,
        )

        meta = _write_task(
            tmp_path,
            "bound",
            {
                "services": {
                    "main": {"image": "python:3.11-slim", "environment": ["OPENAI_API_KEY=task"]}
                }
            },
        )
        env = materialise_task_environment(
            meta,
            staging_root=tmp_path / "staging",
            agent_harness="codex",
            provider_env_keys=["OPENAI_API_KEY"],
        )
        environment = _load_synthesised(env)["services"]["main"]["environment"]
        assert "OPENAI_API_KEY=${TBENCH_PROVIDER_OPENAI_API_KEY}" in environment
        assert "OPENAI_API_KEY=task" not in environment

    def test_mapping_shaped_environment_keeps_its_shape(self, tmp_path):
        from tolokaforge_adapter_terminal_bench.compose_synthesis import (
            materialise_task_environment,
        )

        meta = _write_task(
            tmp_path,
            "mapping",
            {"services": {"main": {"image": "python:3.11-slim", "environment": {"FOO": "bar"}}}},
        )
        env = materialise_task_environment(
            meta,
            staging_root=tmp_path / "staging",
            agent_harness="codex",
            provider_env_keys=["ANTHROPIC_API_KEY"],
        )
        environment = _load_synthesised(env)["services"]["main"]["environment"]
        assert environment["ANTHROPIC_API_KEY"] == "${TBENCH_PROVIDER_ANTHROPIC_API_KEY}"
        assert environment["FOO"] == "bar"

    def test_non_forwardable_key_rejected(self, fixture_dir, tmp_path):
        with pytest.raises(ValueError, match="AWS_SECRET_ACCESS_KEY"):
            self._adapter(
                fixture_dir, tmp_path, agent_provider_env={"AWS_SECRET_ACCESS_KEY": "nope"}
            )

    def test_rejection_names_the_accepted_set(self, fixture_dir, tmp_path):
        with pytest.raises(ValueError, match="ANTHROPIC_API_KEY"):
            self._adapter(fixture_dir, tmp_path, agent_provider_env={"PATH": "/usr/bin"})

    def test_secret_reference_is_expanded(self, fixture_dir, tmp_path, monkeypatch):
        monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-from-secret-manager")
        adapter = self._adapter(
            fixture_dir,
            tmp_path,
            agent_provider_env={"ANTHROPIC_API_KEY": "${secret:ANTHROPIC_API_KEY}"},
        )
        assert adapter.agent_provider_env["ANTHROPIC_API_KEY"] == "sk-from-secret-manager"

    def test_unresolvable_secret_reference_fails_loud(self, fixture_dir, tmp_path, monkeypatch):
        from tolokaforge.secrets import UnresolvedReferenceError

        monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
        with pytest.raises(UnresolvedReferenceError):
            self._adapter(
                fixture_dir,
                tmp_path,
                agent_provider_env={"ANTHROPIC_API_KEY": "${secret:ANTHROPIC_API_KEY}"},
            )

    def test_multiline_value_refused(self, fixture_dir, tmp_path):
        """Each value is one ``.env`` line; a newline would truncate it silently."""
        with pytest.raises(ValueError, match="newline"):
            self._adapter(
                fixture_dir, tmp_path, agent_provider_env={"OPENAI_API_KEY": "sk-a\nsk-b"}
            )

    def test_engine_loop_forwards_nothing_by_default(self, fixture_dir, tmp_path):
        """No harness, no shipped envelope: the engine's own LLM layer holds
        the credentials, so nothing reaches the task container."""
        from tolokaforge_adapter_terminal_bench.adapter import TerminalBenchAdapter

        adapter = TerminalBenchAdapter(
            {"terminal_bench_dir": str(fixture_dir), "staging_root": str(tmp_path)}
        )
        assert adapter.agent_provider_env == {}
        stacks = adapter.get_task("echo-hello").environment_manifest.stacks
        assert stacks["task"].inputs == {}
        assert stacks["engine"].inputs == {}

    def test_switching_keys_changes_the_staging_digest(self, tmp_path):
        from tolokaforge_adapter_terminal_bench.compose_synthesis import (
            materialise_task_environment,
        )

        meta = _harness_task(tmp_path, "keydigest", with_build=True)
        a = materialise_task_environment(
            meta, staging_root=tmp_path / "s", agent_harness="codex", provider_env_keys=[]
        )
        b = materialise_task_environment(
            meta,
            staging_root=tmp_path / "s",
            agent_harness="codex",
            provider_env_keys=["OPENAI_API_KEY"],
        )
        assert a.staging_dir != b.staging_dir


class TestHarnessProviderEnvOverlay:
    """A harness ships the provider envelope its CLI needs; a run config
    adjusts it key by key instead of restating it."""

    @pytest.fixture
    def fixture_dir(self) -> Path:
        return Path(__file__).parent.parent / "data" / "terminal_bench_tasks"

    def _adapter(self, fixture_dir, tmp_path, **extra):
        from tolokaforge_adapter_terminal_bench.adapter import TerminalBenchAdapter

        return TerminalBenchAdapter(
            {
                "terminal_bench_dir": str(fixture_dir),
                "staging_root": str(tmp_path),
                "agent_harness": "claude-code",
                "agent_model": "openrouter/anthropic/claude-sonnet-4-6",
                **extra,
            }
        )

    def test_claude_code_ships_the_anthropic_pair(self):
        from tolokaforge_coding_harnesses import HARNESSES

        assert HARNESSES["claude-code"].provider_env == {
            "ANTHROPIC_API_KEY": "${secret:OPENROUTER_API_KEY}",
            "ANTHROPIC_BASE_URL": "https://openrouter.ai/api",
        }

    def test_shipped_envelope_applies_when_the_run_config_declares_none(
        self, fixture_dir, tmp_path
    ):
        adapter = self._adapter(fixture_dir, tmp_path)
        assert adapter.agent_provider_env == {
            "ANTHROPIC_API_KEY": "sk-openrouter-test",
            "ANTHROPIC_BASE_URL": "https://openrouter.ai/api",
        }

    def test_declared_key_wins_and_the_rest_of_the_envelope_survives(self, fixture_dir, tmp_path):
        """Union, not replacement: an operator pointing the CLI at a different
        endpoint should not have to restate the credential to keep it."""
        adapter = self._adapter(
            fixture_dir,
            tmp_path,
            agent_provider_env={"ANTHROPIC_BASE_URL": "https://different.example"},
        )
        assert adapter.agent_provider_env == {
            "ANTHROPIC_API_KEY": "sk-openrouter-test",
            "ANTHROPIC_BASE_URL": "https://different.example",
        }

    def test_shipped_keys_reach_the_agent_service(self, fixture_dir, tmp_path):
        adapter = self._adapter(fixture_dir, tmp_path)
        environment = _load_synthesised(adapter._environment("echo-hello"))["services"]["main"][
            "environment"
        ]
        assert "ANTHROPIC_API_KEY=${TBENCH_PROVIDER_ANTHROPIC_API_KEY}" in environment
        assert "ANTHROPIC_BASE_URL=${TBENCH_PROVIDER_ANTHROPIC_BASE_URL}" in environment

    def test_unresolvable_shipped_secret_names_the_harness(
        self, fixture_dir, tmp_path, monkeypatch
    ):
        """The failure has to point at the harness that shipped the reference —
        the run config never mentioned the key, so naming ``agent_provider_env``
        would send the operator to a block that does not exist."""
        from tolokaforge.secrets import UnresolvedReferenceError

        monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
        with pytest.raises(UnresolvedReferenceError, match="claude-code"):
            self._adapter(fixture_dir, tmp_path)


class TestHarnessPresetsFileOverlay:
    """An operator ships harness entries without an adapter release."""

    @pytest.fixture
    def fixture_dir(self) -> Path:
        return Path(__file__).parent.parent / "data" / "terminal_bench_tasks"

    @staticmethod
    def _overlay(tmp_path: Path, body: str) -> Path:
        path = tmp_path / "harness_presets.yaml"
        path.write_text(body)
        return path

    def _adapter(self, fixture_dir, tmp_path, presets: Path | None, **extra):
        from tolokaforge_adapter_terminal_bench.adapter import TerminalBenchAdapter

        params = {
            "terminal_bench_dir": str(fixture_dir),
            "staging_root": str(tmp_path / "staging"),
            "agent_model": "openrouter/anthropic/claude-sonnet-4-6",
            **extra,
        }
        if presets is not None:
            params["harness_presets_file"] = str(presets)
        return TerminalBenchAdapter(params)

    def test_overlay_entry_replaces_the_shipped_spec(self, fixture_dir, tmp_path):
        """Whole-entry replacement, and it has to reach every surface that
        reads the spec — the recorded version and the layered image tag."""
        presets = self._overlay(
            tmp_path,
            "harnesses:\n"
            "  claude-code:\n"
            "    install_source: '@anthropic-ai/claude-code'\n"
            "    version: '0.0.0-overlay'\n"
            "    argv_prefix: [claude]\n"
            "    argv_suffix: ['--print']\n",
        )
        adapter = self._adapter(fixture_dir, tmp_path, presets, agent_harness="claude-code")
        assert adapter.harnesses["claude-code"].version == "0.0.0-overlay"
        # The shipped entry's other fields are gone, not merged underneath.
        assert adapter.harnesses["claude-code"].env_model_vars == ()
        td = adapter.to_task_description("echo-hello")
        assert td.metadata["agent_harness_version"] == "0.0.0-overlay"
        assert " --model " in td.metadata["agent_harness_command"]
        compose = _load_synthesised(adapter._environment("echo-hello"))
        _assert_layered_image(
            compose["services"]["main"]["image"],
            "tbench-echo-hello:local-claude-code-0.0.0-overlay",
        )

    def test_shipped_entries_the_overlay_leaves_alone_are_untouched(self, fixture_dir, tmp_path):
        from tolokaforge_coding_harnesses import HARNESSES

        presets = self._overlay(
            tmp_path,
            "harnesses:\n"
            "  codex:\n"
            "    install_source: '@openai/codex'\n"
            "    version: '0.0.0-overlay'\n"
            "    argv_prefix: [codex, exec]\n"
            "    argv_suffix: []\n",
        )
        adapter = self._adapter(fixture_dir, tmp_path, presets)
        assert adapter.harnesses["claude-code"] == HARNESSES["claude-code"]

    def test_overlay_can_add_a_harness(self, fixture_dir, tmp_path):
        presets = self._overlay(
            tmp_path,
            "harnesses:\n"
            "  in-house-cli:\n"
            "    install_source: '@acme/in-house-cli'\n"
            "    version: '1.2.3'\n"
            "    argv_prefix: [acme]\n"
            "    argv_suffix: ['--go']\n",
        )
        adapter = self._adapter(
            fixture_dir, tmp_path, presets, agent_harness="in-house-cli", agent_model="m"
        )
        command = adapter.to_task_description("echo-hello").metadata["agent_harness_command"]
        assert command.startswith("acme --model m --go ")

    def test_missing_overlay_file_is_refused_at_construction(self, fixture_dir, tmp_path):
        missing = tmp_path / "absent.yaml"
        with pytest.raises(ValueError, match="does not exist") as excinfo:
            self._adapter(fixture_dir, tmp_path, missing)
        assert str(missing) in str(excinfo.value)

    def test_invalid_overlay_entry_names_the_harness(self, fixture_dir, tmp_path):
        presets = self._overlay(
            tmp_path,
            "harnesses:\n  codex:\n    install_source: '@openai/codex'\n    argv_prefix: [codex]\n",
        )
        with pytest.raises(ValueError, match="codex"):
            self._adapter(fixture_dir, tmp_path, presets)

    def test_no_overlay_leaves_the_shipped_registry(self, fixture_dir, tmp_path):
        from tolokaforge_coding_harnesses import HARNESSES

        assert self._adapter(fixture_dir, tmp_path, None).harnesses == HARNESSES

    def test_shipped_gemini_litellm_overlay_resolves(self, fixture_dir, tmp_path, monkeypatch):
        """The shipped overlay example at
        ``examples/terminal_bench/gemini_litellm_overlay.yaml`` is the
        sanctioned path to route gemini-cli via a LiteLLM gateway. What a trial
        needs from it is a compose file docker can parse: the gateway endpoint
        reaches the container by name, its value arrives through the per-trial
        ``.env``, and no ``${secret:…}`` reference survives into the document —
        compose refuses the whole file with ``invalid interpolation format``
        when one does, and every trial dies in provisioning."""
        monkeypatch.setenv("LITELLM_API_KEY", "sk-litellm-test")
        monkeypatch.setenv("LITELLM_BASE_URL", "https://litellm.example.test")
        examples_dir = Path(__file__).parent.parent.parent / "examples" / "terminal_bench"
        overlay = examples_dir / "gemini_litellm_overlay.yaml"
        adapter = self._adapter(
            fixture_dir,
            tmp_path,
            overlay,
            agent_harness="gemini-cli",
            agent_model="gemini-3.1-pro-preview",
        )
        env = adapter._environment("echo-hello")
        environment = _load_synthesised(env)["services"]["main"]["environment"]
        assert "GOOGLE_GEMINI_BASE_URL=${TBENCH_PROVIDER_GOOGLE_GEMINI_BASE_URL}" in environment
        assert "GEMINI_CLI_TRUST_WORKSPACE=true" in environment
        assert "${secret:" not in env.compose_file.read_text()
        manifest = adapter.to_task_description("echo-hello").environment_manifest
        assert manifest is not None
        task_decl = next(decl for decl in manifest.stacks if decl.stack_id == "task")
        assert (
            task_decl.inputs["TBENCH_PROVIDER_GOOGLE_GEMINI_BASE_URL"]
            == "https://litellm.example.test/gemini"
        )


class TestHarnessRegistryPluginDiscovery:
    """A pip-installed bundle reaches a trial the adapter runs.

    Registry composition itself is locked in
    ``tolokaforge_coding_harnesses/tests/unit/test_registry_composition.py``;
    what is left here is the adapter seam — the ``disable_harness_plugins`` param
    and a discovered harness assembling into a task description.
    """

    _TASKS_DIR = Path(__file__).parent.parent / "data" / "terminal_bench_tasks"

    @pytest.fixture(autouse=True)
    def _isolated_discovery(self, monkeypatch):
        """Give every case its own discovery cache.

        The ``disable_harness_plugins`` case proves discovery never runs by
        making ``entry_points`` raise; a cache warmed by an earlier case would
        answer before that guard is reached and the proof would be vacuous.
        """
        isolate_discovery(monkeypatch)

    @pytest.fixture
    def plugin(self, tmp_path, monkeypatch):
        """Build an importable plugin package shipping a registry YAML."""

        def _build(
            package: str,
            distribution: str | None,
            harnesses: str,
            version: str = "1.0.0",
        ) -> FakeEntryPoint:
            return build_plugin(tmp_path, monkeypatch, package, distribution, harnesses, version)

        return _build

    _install = staticmethod(install_plugins)
    _bundle = staticmethod(bundle_yaml)

    def test_disable_harness_plugins_bypasses_discovery(self, monkeypatch, tmp_path):
        """An audit run pins the registry to what the adapter ships, whatever
        else happens to be installed in the environment — so discovery must not
        run at all, not merely have its result discarded."""
        import importlib.metadata

        from tolokaforge_adapter_terminal_bench.adapter import TerminalBenchAdapter

        from tolokaforge_coding_harnesses import (
            HARNESSES,
            resolve_effective_registry,
        )

        def _refuse(**kwargs):
            raise AssertionError(f"entry-point discovery ran for group {kwargs.get('group')!r}")

        monkeypatch.setattr(importlib.metadata, "entry_points", _refuse)
        resolved = resolve_effective_registry(discover_plugins=False)
        assert resolved.harnesses == HARNESSES
        assert resolved.plugin_bundles == ()
        adapter = TerminalBenchAdapter(
            {
                "terminal_bench_dir": str(self._TASKS_DIR),
                "staging_root": str(tmp_path / "staging"),
                "disable_harness_plugins": True,
            }
        )
        assert adapter.harnesses == HARNESSES

    def test_adapter_runs_a_harness_a_plugin_contributed(self, monkeypatch, plugin, tmp_path):
        from tolokaforge_adapter_terminal_bench.adapter import TerminalBenchAdapter

        self._install(
            monkeypatch,
            plugin("acme_harnesses", "acme-tbench-harnesses", self._bundle("acme-cli", "4.5.6")),
        )
        adapter = TerminalBenchAdapter(
            {
                "terminal_bench_dir": str(self._TASKS_DIR),
                "staging_root": str(tmp_path / "staging"),
                "agent_harness": "acme-cli",
                "agent_model": "m",
            }
        )
        command = adapter.to_task_description("echo-hello").metadata["agent_harness_command"]
        assert command.startswith("acme-cli --model m --go ")


class TestHarnessTaskDescriptionMetadata:
    """What the engine core reads to decide a trial runs a harness CLI."""

    @pytest.fixture
    def fixture_dir(self) -> Path:
        return Path(__file__).parent.parent / "data" / "terminal_bench_tasks"

    def test_harness_command_carries_the_instruction(self, fixture_dir, tmp_path):
        """claude-code publishes an instruction-on-stdin command; the task's
        instruction is the single ``printf`` argument, and the resolved model
        (with ``openrouter/`` stripped) lands in the env quartet."""
        from tolokaforge_adapter_terminal_bench.adapter import TerminalBenchAdapter

        adapter = TerminalBenchAdapter(
            {
                "terminal_bench_dir": str(fixture_dir),
                "staging_root": str(tmp_path),
                "agent_harness": "claude-code",
                "agent_model": "openrouter/anthropic/claude-sonnet-4-6",
            }
        )
        td = adapter.to_task_description("echo-hello")
        assert td.metadata["agent_harness"] == "claude-code"
        command = td.metadata["agent_harness_command"]
        instruction = adapter.get_task("echo-hello").initial_user_message
        # Env quartet carries the resolved model, no ``--model`` on the CLI.
        assert "export ANTHROPIC_MODEL=anthropic/claude-sonnet-4-6 " in command
        assert " --model " not in command
        # Instruction reaches the CLI on stdin.
        assert f"printf %s {instruction!r}".replace("'", "'") in command or (
            f"printf %s '{instruction}'" in command
        )
        assert command.rstrip().endswith(
            "claude --verbose --output-format=stream-json "
            "--permission-mode=bypassPermissions --print"
        )
        assert td.metadata["agent_harness_version"] == "2.1.233"

    def test_default_harness_publishes_no_command(self, fixture_dir, tmp_path):
        from tolokaforge_adapter_terminal_bench.adapter import TerminalBenchAdapter

        adapter = TerminalBenchAdapter(
            {"terminal_bench_dir": str(fixture_dir), "staging_root": str(tmp_path)}
        )
        td = adapter.to_task_description("echo-hello")
        assert td.metadata["agent_harness"] == "engine-loop"
        assert "agent_harness_command" not in td.metadata

    def test_harness_mode_gives_bash_the_whole_agent_budget(self, fixture_dir, tmp_path):
        """One exec runs the entire trial, so the per-call timeout is the trial's."""
        from tolokaforge_adapter_terminal_bench.adapter import TerminalBenchAdapter
        from tolokaforge_adapter_terminal_bench.task_parser import discover_tasks

        adapter = TerminalBenchAdapter(
            {
                "terminal_bench_dir": str(fixture_dir),
                "staging_root": str(tmp_path),
                "agent_harness": "codex",
                "agent_model": "m",
            }
        )
        expected = discover_tasks(fixture_dir)["echo-hello"].agent_timeout_sec
        assert adapter.to_task_description("echo-hello").agent_tools[0].timeout_s == expected

    def test_default_harness_keeps_the_per_call_timeout(self, fixture_dir, tmp_path):
        from tolokaforge_adapter_terminal_bench.adapter import TerminalBenchAdapter

        adapter = TerminalBenchAdapter(
            {"terminal_bench_dir": str(fixture_dir), "staging_root": str(tmp_path)}
        )
        assert adapter.to_task_description("echo-hello").agent_tools[0].timeout_s == 120.0


class TestTerminalBenchAdapterCodingHarnessOptIn:
    """The adapter opts into the orchestrator's ``models.agent.harness`` gate.

    The gate is the class-level ``supports_coding_harness`` flag the
    orchestrator's ``load_tasks`` reads (``tolokaforge/core/orchestrator.py``)
    before routing a run that names a harness. Any refactor that drops the
    :class:`CodingHarnessAdapterMixin` inheritance or shadows the flag with a
    ``False`` here would silently make a shipped ``examples/terminal_bench``
    harness run refuse to load, so lock the two together.
    """

    def test_class_inherits_the_coding_harness_mixin(self) -> None:
        from tolokaforge_adapter_terminal_bench.adapter import TerminalBenchAdapter
        from tolokaforge_coding_harnesses.adapter_support import (
            CodingHarnessAdapterMixin,
        )

        assert issubclass(TerminalBenchAdapter, CodingHarnessAdapterMixin)

    def test_supports_coding_harness_is_true(self) -> None:
        from tolokaforge_adapter_terminal_bench.adapter import TerminalBenchAdapter

        assert TerminalBenchAdapter.supports_coding_harness is True


class TestTheWireUsageLogPathOnTaskMetadata:
    """Where a harness's request middleware writes its per-request token usage.

    Published only for a harness that declares middleware, because the
    middleware is the only thing that writes those records — naming the path
    for a harness that boots no proxy would promise a file nothing creates.

    The path is the container's. The synthesised compose mounts ``/logs`` from
    the staging tree *relatively*, so the directory a trial actually writes
    into is the per-trial context copy the stack deletes at teardown; a host
    path would name a file that never gains the container's writes.
    """

    @pytest.fixture
    def fixture_dir(self) -> Path:
        return Path(__file__).parent.parent / "data" / "terminal_bench_tasks"

    def _metadata(self, fixture_dir: Path, tmp_path: Path, harness: str) -> dict:
        from tolokaforge_adapter_terminal_bench.adapter import TerminalBenchAdapter

        adapter = TerminalBenchAdapter(
            {
                "terminal_bench_dir": str(fixture_dir),
                "staging_root": str(tmp_path),
                "agent_harness": harness,
                "agent_model": "openrouter/moonshotai/kimi-k2",
            }
        )
        return adapter.to_task_description("echo-hello").metadata

    def test_a_middleware_harness_publishes_the_container_path(self, fixture_dir, tmp_path) -> None:
        from tolokaforge_adapter_terminal_bench.compose_synthesis import CONTAINER_LOGS_DIR

        from tolokaforge_coding_harnesses import (
            HARNESS_USAGE_LOG_METADATA_KEY,
            MIDDLEWARE_USAGE_LOG_CONTAINER_PATH,
        )

        metadata = self._metadata(fixture_dir, tmp_path, "kimi-code")

        published = metadata[HARNESS_USAGE_LOG_METADATA_KEY]
        assert published == MIDDLEWARE_USAGE_LOG_CONTAINER_PATH
        # Inside the directory the agent service mounts, or the proxy's writes
        # land somewhere the trial's own exec cannot reach.
        assert PurePosixPath(published).is_relative_to(CONTAINER_LOGS_DIR)

    def test_a_harness_with_no_middleware_publishes_no_path(self, fixture_dir, tmp_path) -> None:
        """``claude-code`` routes through no proxy, so nothing would ever
        write the file the key would name."""
        from tolokaforge_coding_harnesses import HARNESS_USAGE_LOG_METADATA_KEY

        metadata = self._metadata(fixture_dir, tmp_path, "claude-code")

        assert HARNESS_USAGE_LOG_METADATA_KEY not in metadata

    def test_engine_loop_mode_publishes_no_path(self, fixture_dir, tmp_path) -> None:
        from tolokaforge_coding_harnesses import ENGINE_LOOP, HARNESS_USAGE_LOG_METADATA_KEY

        metadata = self._metadata(fixture_dir, tmp_path, ENGINE_LOOP)

        assert HARNESS_USAGE_LOG_METADATA_KEY not in metadata


class TestAgentSystemPromptOverride:
    """``agent_system_prompt_file`` replaces the built-in agent prompt.

    The default prompt suits a model that narrates its own reasoning and stops
    when it is done. A model that emits a bare tool call every turn needs to be
    told to do both, and that difference belongs to the run rather than to the
    pack — hence a param rather than a second hard-coded string.
    """

    def test_default_prompt_when_the_key_is_absent(self, tmp_path: Path) -> None:
        from tolokaforge_adapter_terminal_bench.adapter import TerminalBenchAdapter

        adapter = TerminalBenchAdapter({"terminal_bench_dir": str(tmp_path)})
        assert "expert developer" in adapter.get_system_prompt("any-task")

    def test_the_file_contents_replace_the_default(self, tmp_path: Path) -> None:
        from tolokaforge_adapter_terminal_bench.adapter import TerminalBenchAdapter

        prompt = tmp_path / "prompt.md"
        prompt.write_text("State your analysis and plan before each batch.\n")

        adapter = TerminalBenchAdapter(
            {"terminal_bench_dir": str(tmp_path), "agent_system_prompt_file": str(prompt)}
        )

        assert adapter.get_system_prompt("any-task") == prompt.read_text()
        assert "expert developer" not in adapter.get_system_prompt("any-task")

    def test_the_override_reaches_the_task_policies(self, tmp_path: Path) -> None:
        """What the engine actually reads.

        ``build_system_prompt`` resolves ``policies["agent_system_prompt"]``
        first, so an override that never lands there changes nothing about the
        run while still looking configured.
        """
        from tolokaforge_adapter_terminal_bench.adapter import TerminalBenchAdapter

        fixture_dir = Path(__file__).parent.parent / "data" / "terminal_bench_tasks"
        prompt = tmp_path / "prompt.md"
        prompt.write_text("Analysis first.\n")

        adapter = TerminalBenchAdapter(
            {
                "terminal_bench_dir": str(fixture_dir),
                "staging_root": str(tmp_path / "stage"),
                "agent_system_prompt_file": str(prompt),
            }
        )
        task = adapter.get_task(adapter.get_task_ids()[0])

        assert task.policies["agent_system_prompt"] == "Analysis first.\n"

    def test_a_missing_file_fails_at_construction(self, tmp_path: Path) -> None:
        """Loudly, and before any image is built — not per task lookup."""
        from tolokaforge_adapter_terminal_bench.adapter import TerminalBenchAdapter

        with pytest.raises(ValueError, match="does not exist"):
            TerminalBenchAdapter(
                {
                    "terminal_bench_dir": str(tmp_path),
                    "agent_system_prompt_file": str(tmp_path / "nope.md"),
                }
            )

    def test_an_empty_file_fails_rather_than_silently_blanking_the_prompt(
        self, tmp_path: Path
    ) -> None:
        from tolokaforge_adapter_terminal_bench.adapter import TerminalBenchAdapter

        blank = tmp_path / "blank.md"
        blank.write_text("   \n")
        with pytest.raises(ValueError, match="is empty"):
            TerminalBenchAdapter(
                {
                    "terminal_bench_dir": str(tmp_path),
                    "agent_system_prompt_file": str(blank),
                }
            )

    def test_the_override_is_refused_under_a_coding_harness(self, tmp_path: Path) -> None:
        """Only the engine loop reads it; a CLI harness brings its own prompt, so a
        run that set it there would look configured and change nothing — refuse it."""
        from tolokaforge_adapter_terminal_bench.adapter import TerminalBenchAdapter

        prompt = tmp_path / "prompt.md"
        prompt.write_text("Analysis first.\n")

        with pytest.raises(ValueError, match="only read under"):
            TerminalBenchAdapter(
                {
                    "terminal_bench_dir": str(tmp_path),
                    "agent_harness": "claude-code",
                    "agent_model": "openrouter/anthropic/claude-sonnet-4-6",
                    "agent_system_prompt_file": str(prompt),
                }
            )

    def test_a_utf8_prompt_file_is_read_as_utf8(self, tmp_path: Path) -> None:
        """A non-ASCII prompt must survive a non-UTF-8 default locale."""
        from tolokaforge_adapter_terminal_bench.adapter import TerminalBenchAdapter

        prompt = tmp_path / "prompt.md"
        prompt.write_text("Analyse the façade, then résumé the work. 日本語\n", encoding="utf-8")

        adapter = TerminalBenchAdapter(
            {"terminal_bench_dir": str(tmp_path), "agent_system_prompt_file": str(prompt)}
        )

        assert adapter.get_system_prompt("any-task") == prompt.read_text(encoding="utf-8")


class TestTerminalBenchAgentToolSelection:
    """``adapter_params.agent_tool`` picks the one tool the agent is given.

    The tool surface is declared twice — ``TaskConfig.tools.agent`` and
    ``TaskDescription.agent_tools`` — and the two must name the same tool with
    the same configuration, or the model is told about one tool while the
    runner builds another.
    """

    @pytest.fixture
    def fixture_dir(self) -> Path:
        return Path(__file__).parent.parent / "data" / "terminal_bench_tasks"

    def _adapter(self, fixture_dir, tmp_path, **extra):
        from tolokaforge_adapter_terminal_bench.adapter import TerminalBenchAdapter

        return TerminalBenchAdapter(
            {
                "terminal_bench_dir": str(fixture_dir),
                "staging_root": str(tmp_path),
                **extra,
            }
        )

    # -- default: byte-identical to the pre-param emission -------------------

    def test_default_enables_one_shot_bash(self, fixture_dir, tmp_path):
        """Safety lock: no ``agent_tool`` means exactly what shipped before."""
        adapter = self._adapter(fixture_dir, tmp_path)

        assert adapter.agent_tool == "bash"
        assert adapter.get_task("echo-hello").tools.agent == {"enabled": ["bash"]}

    def test_default_tool_schema_is_the_compose_exec_shape(self, fixture_dir, tmp_path):
        adapter = self._adapter(fixture_dir, tmp_path)

        schema = adapter.to_task_description("echo-hello").agent_tools[0]

        assert schema.name == "bash"
        assert schema.tool_config == {}
        assert schema.source is not None
        assert schema.source.invocation_style is InvocationStyle.DOCKER_COMPOSE_EXEC
        assert schema.source.extra == {
            "service": adapter._environment("echo-hello").agent_service,
            "compose_project_prefix": "tbench_",
        }
        assert schema.timeout_s == 120.0

    def test_explicit_bash_matches_the_default(self, fixture_dir, tmp_path):
        default = self._adapter(fixture_dir, tmp_path)
        explicit = self._adapter(fixture_dir, tmp_path, agent_tool="bash")

        assert (
            explicit.get_task("echo-hello").tools.agent
            == default.get_task("echo-hello").tools.agent
        )
        assert (
            explicit.to_task_description("echo-hello").agent_tools
            == default.to_task_description("echo-hello").agent_tools
        )
        assert explicit.get_system_prompt("echo-hello") == default.get_system_prompt("echo-hello")

    # -- bash_session --------------------------------------------------------

    def test_bash_session_enables_the_persistent_shell(self, fixture_dir, tmp_path):
        adapter = self._adapter(fixture_dir, tmp_path, agent_tool="bash_session")

        block = adapter.get_task("echo-hello").tools.agent

        assert block["enabled"] == ["bash_session"]
        assert block["bash_session"] == {
            "service": adapter._environment("echo-hello").agent_service,
            "compose_project_prefix": "tbench_",
            "timeout_s": 120.0,
        }

    def test_bash_session_schema_is_sourceless_with_compose_tool_config(
        self, fixture_dir, tmp_path
    ):
        """No ``source`` is what routes the runner's factory through the builtin
        registry to the persistent shell; the compose backend is selected by the
        ``service`` key in ``tool_config``."""
        adapter = self._adapter(fixture_dir, tmp_path, agent_tool="bash_session")

        schema = adapter.to_task_description("echo-hello").agent_tools[0]

        assert schema.name == "bash_session"
        assert schema.source is None
        assert schema.tool_config == {
            "service": adapter._environment("echo-hello").agent_service,
            "compose_project_prefix": "tbench_",
            "timeout_s": 120.0,
        }
        assert schema.category == "compute"
        assert schema.timeout_s == 120.0
        assert set(schema.parameters["properties"]) == {"command", "restart"}

    def test_both_declaration_sites_agree(self, fixture_dir, tmp_path):
        """The enabled name and the emitted schema name are one decision, and
        the per-tool kwargs are the same dict on both surfaces."""
        for agent_tool in ("bash", "bash_session"):
            adapter = self._adapter(fixture_dir, tmp_path, agent_tool=agent_tool)
            block = adapter.get_task("echo-hello").tools.agent
            schema = adapter.to_task_description("echo-hello").agent_tools[0]

            assert block["enabled"] == [schema.name] == [agent_tool]
            assert block.get(schema.name, {}) == schema.tool_config

    def test_system_prompt_names_the_enabled_tool(self, fixture_dir, tmp_path):
        adapter = self._adapter(fixture_dir, tmp_path, agent_tool="bash_session")

        assert "Use the bash_session tool" in adapter.get_system_prompt("echo-hello")

    def test_bash_session_schema_builds_the_persistent_shell_wrapper(self, fixture_dir, tmp_path):
        """Wiring lock: the emitted schema is one the runner's factory accepts,
        and it resolves to the persistent-shell wrapper against the same
        container the one-shot tool would have exec'd into."""
        from tolokaforge.runner.tool_factory import PersistentShellToolWrapper

        adapter = self._adapter(fixture_dir, tmp_path, agent_tool="bash_session")
        schema = adapter.to_task_description("echo-hello").agent_tools[0]

        factory = ToolFactory(db_client=MagicMock(), trial_id="echo-hello:0")
        wrapper = factory._create_wrapper(schema)

        assert isinstance(wrapper, PersistentShellToolWrapper)
        assert wrapper.own_budget_s == 120.0
        assert (
            wrapper._resolve_container_name(
                "echo-hello:0", schema.tool_config["service"], "tbench_"
            )
            == f"tbench_echo-hello_0_{schema.tool_config['service']}"
        )

    def test_grading_is_unchanged_by_the_tool_selection(self, fixture_dir, tmp_path):
        """``test_execution`` reads the verifier's reward out of the container;
        it never looks at which tool the agent was given."""
        bash = self._adapter(fixture_dir, tmp_path)
        session = self._adapter(fixture_dir, tmp_path, agent_tool="bash_session")

        assert session.preferred_grader_kind() == bash.preferred_grader_kind() == "test_execution"
        assert (
            session.to_task_description("echo-hello").grading
            == bash.to_task_description("echo-hello").grading
        )

    # -- refusals ------------------------------------------------------------

    def test_unknown_agent_tool_rejected_at_construction(self, fixture_dir, tmp_path):
        with pytest.raises(
            ValueError, match=r"agent_tool 'tmux'.*\['bash', 'bash_session', 'bash_batch'\]"
        ):
            self._adapter(fixture_dir, tmp_path, agent_tool="tmux")

    def test_bash_session_rejected_under_a_coding_harness(self, fixture_dir, tmp_path):
        """A harness CLI runs the whole trial inside one tool call, so there is
        no sequence of calls for a session to persist across."""
        with pytest.raises(ValueError, match=r"agent_tool 'bash_session' requires agent_harness"):
            self._adapter(
                fixture_dir,
                tmp_path,
                agent_tool="bash_session",
                agent_harness="claude-code",
                agent_model="m",
            )


class TestTerminalBenchAgentCompletionTool:
    """``adapter_params.agent_completion_tool`` offers the agent a way to stop.

    Default off, and off means the emission is exactly what shipped before it
    existed — the packs this adapter runs today end at their turn budget or at
    a text-only turn, and neither should move because the option is available.
    """

    @pytest.fixture
    def fixture_dir(self) -> Path:
        return Path(__file__).parent.parent / "data" / "terminal_bench_tasks"

    def _adapter(self, fixture_dir, tmp_path, **extra):
        from tolokaforge_adapter_terminal_bench.adapter import TerminalBenchAdapter

        return TerminalBenchAdapter(
            {
                "terminal_bench_dir": str(fixture_dir),
                "staging_root": str(tmp_path),
                **extra,
            }
        )

    # -- default off ---------------------------------------------------------

    def test_default_offers_the_shell_alone(self, fixture_dir, tmp_path):
        """Safety lock: the surface a run gets without the param."""
        adapter = self._adapter(fixture_dir, tmp_path)

        assert adapter.agent_completion_tool is False
        assert adapter.get_task("echo-hello").tools.agent == {"enabled": ["bash"]}
        assert [t.name for t in adapter.to_task_description("echo-hello").agent_tools] == ["bash"]

    def test_explicit_false_matches_the_default(self, fixture_dir, tmp_path):
        default = self._adapter(fixture_dir, tmp_path, agent_tool="bash_session")
        explicit = self._adapter(
            fixture_dir, tmp_path, agent_tool="bash_session", agent_completion_tool=False
        )

        assert (
            explicit.get_task("echo-hello").tools.agent
            == default.get_task("echo-hello").tools.agent
        )
        assert (
            explicit.to_task_description("echo-hello").agent_tools
            == default.to_task_description("echo-hello").agent_tools
        )

    # -- enabled -------------------------------------------------------------

    def test_enabled_adds_the_completion_tool_beside_the_shell(self, fixture_dir, tmp_path):
        adapter = self._adapter(
            fixture_dir, tmp_path, agent_tool="bash_session", agent_completion_tool=True
        )

        block = adapter.get_task("echo-hello").tools.agent
        names = [t.name for t in adapter.to_task_description("echo-hello").agent_tools]

        assert block["enabled"] == ["bash_session", "submit"] == names

    def test_the_shell_is_unchanged_by_enabling_it(self, fixture_dir, tmp_path):
        """The completion tool is added, not substituted: an agent that never
        calls it must still see the same shell it would have seen."""
        without = self._adapter(fixture_dir, tmp_path, agent_tool="bash_session")
        with_submit = self._adapter(
            fixture_dir, tmp_path, agent_tool="bash_session", agent_completion_tool=True
        )

        assert (
            with_submit.to_task_description("echo-hello").agent_tools[0]
            == without.to_task_description("echo-hello").agent_tools[0]
        )

    def test_the_completion_schema_comes_from_the_registered_class(self, fixture_dir, tmp_path):
        """Not from a copy in this adapter: the parameters the model is shown
        are the ones the registered tool declares, or the two drift."""
        from tolokaforge.tools.builtin.submit import SubmitTool

        adapter = self._adapter(fixture_dir, tmp_path, agent_completion_tool=True)
        schema = adapter.to_task_description("echo-hello").agent_tools[1]
        function = SubmitTool().get_schema()["function"]

        assert schema.name == function["name"]
        assert schema.description == function["description"]
        assert schema.parameters == function["parameters"]
        assert schema.source is None

    def test_the_system_prompt_is_untouched(self, fixture_dir, tmp_path):
        """The agent learns of the tool through the tool, and nowhere else."""
        without = self._adapter(fixture_dir, tmp_path)
        with_submit = self._adapter(fixture_dir, tmp_path, agent_completion_tool=True)

        assert with_submit.get_system_prompt("echo-hello") == without.get_system_prompt(
            "echo-hello"
        )

    def test_no_model_name_reaches_the_emission(self, fixture_dir, tmp_path):
        """The param is a capability, not a workaround for one model: nothing
        about which model runs may influence what is emitted."""
        adapter = self._adapter(fixture_dir, tmp_path, agent_completion_tool=True)
        td = adapter.to_task_description("echo-hello")

        assert [t.name for t in td.agent_tools] == ["bash", "submit"]
        assert "model" not in td.agent_tools[1].model_dump(mode="json")["description"].lower()

    # -- refusals ------------------------------------------------------------

    def test_rejected_under_a_coding_harness(self, fixture_dir, tmp_path):
        """A harness CLI runs no turn loop, so nothing would read the signal —
        and the conductor's harness branch requires exactly one agent tool."""
        with pytest.raises(ValueError, match=r"agent_completion_tool requires agent_harness"):
            self._adapter(
                fixture_dir,
                tmp_path,
                agent_completion_tool=True,
                agent_harness="claude-code",
                agent_model="m",
            )


class TestTerminalBenchAgentPromptContract:
    """``adapter_params.agent_prompt_contract`` names a contract the engine composes.

    The adapter's own prompt is written into ``policies["agent_system_prompt"]``,
    which ``build_system_prompt`` returns before it considers anything else. So
    the adapter has to stand aside for any engine-side default to be reachable
    at all — that, rather than the new param, is the behavioural change here.
    """

    @pytest.fixture
    def fixture_dir(self) -> Path:
        return Path(__file__).parent.parent / "data" / "terminal_bench_tasks"

    def _adapter(self, fixture_dir, tmp_path, **extra):
        from tolokaforge_adapter_terminal_bench.adapter import TerminalBenchAdapter

        return TerminalBenchAdapter(
            {
                "terminal_bench_dir": str(fixture_dir),
                "staging_root": str(tmp_path),
                **extra,
            }
        )

    TASK_ID = "echo-hello"

    def test_default_emission_is_unchanged(self, fixture_dir, tmp_path):
        adapter = self._adapter(fixture_dir, tmp_path)
        task = adapter.get_task(self.TASK_ID)

        assert task.agent_prompt_contract is None
        assert "agent_system_prompt" in task.policies

    def test_selecting_a_contract_stops_the_adapter_writing_a_prompt(self, fixture_dir, tmp_path):
        adapter = self._adapter(fixture_dir, tmp_path, agent_prompt_contract="reasoning_agent")
        task = adapter.get_task(self.TASK_ID)

        assert task.agent_prompt_contract == "reasoning_agent"
        assert (
            "agent_system_prompt" not in task.policies
        ), "the highest-priority key must be absent, or no contract can be reached"

    def test_the_contract_reaches_the_built_prompt(self, fixture_dir, tmp_path):
        from tolokaforge.core.agent_prompt_contract import CONTRACTS
        from tolokaforge.core.system_prompt import build_system_prompt

        adapter = self._adapter(fixture_dir, tmp_path, agent_prompt_contract="reasoning_agent")
        task_id = self.TASK_ID
        task = adapter.get_task(task_id)

        built = build_system_prompt(task=task, task_dir=fixture_dir / self.TASK_ID)

        assert built.startswith(CONTRACTS["reasoning_agent"])

    def test_a_verbatim_prompt_file_still_wins(self, fixture_dir, tmp_path):
        prompt = tmp_path / "verbatim.md"
        prompt.write_text("EXACTLY THIS")
        adapter = self._adapter(fixture_dir, tmp_path, agent_system_prompt_file=str(prompt))
        task = adapter.get_task(self.TASK_ID)

        assert task.policies["agent_system_prompt"] == "EXACTLY THIS"

    def test_asking_for_both_is_refused_at_construction(self, fixture_dir, tmp_path):
        prompt = tmp_path / "verbatim.md"
        prompt.write_text("EXACTLY THIS")

        with pytest.raises(ValueError, match="not both"):
            self._adapter(
                fixture_dir,
                tmp_path,
                agent_system_prompt_file=str(prompt),
                agent_prompt_contract="reasoning_agent",
            )

    def test_an_unknown_contract_name_is_refused_at_construction(self, fixture_dir, tmp_path):
        """Before the run provisions anything.

        The prompt is built at the first trial, by which point the images are
        up; a typo found there has already cost the setup, and every task after
        it would run on the wrong prompt if the selector were merely ignored.
        """
        with pytest.raises(ValueError, match="unknown agent_prompt_contract"):
            self._adapter(fixture_dir, tmp_path, agent_prompt_contract="no_such_thing")

    def test_a_missing_contract_file_still_fails_when_the_prompt_is_built(
        self, fixture_dir, tmp_path
    ):
        """A path selector resolves against each task's own directory, which the
        adapter does not know at construction, so this one can only fail late."""
        from tolokaforge.core.agent_prompt_contract import UnknownAgentPromptContractError
        from tolokaforge.core.system_prompt import build_system_prompt

        adapter = self._adapter(fixture_dir, tmp_path, agent_prompt_contract="contracts/absent.md")
        task = adapter.get_task(self.TASK_ID)

        with pytest.raises(UnknownAgentPromptContractError):
            build_system_prompt(task=task, task_dir=fixture_dir / self.TASK_ID)


class TestTerminalBenchInteractionMode:
    """``adapter_params.interaction_mode`` picks the turn-loop shape.

    Default ``conversational``: a Terminal-Bench trial has always built a user
    simulator, and the mode a run grades under must move because a config says
    so, not because an adapter changed underneath it.
    """

    @pytest.fixture
    def fixture_dir(self) -> Path:
        return Path(__file__).parent.parent / "data" / "terminal_bench_tasks"

    def _adapter(self, fixture_dir, tmp_path, **extra):
        from tolokaforge_adapter_terminal_bench.adapter import TerminalBenchAdapter

        return TerminalBenchAdapter(
            {
                "terminal_bench_dir": str(fixture_dir),
                "staging_root": str(tmp_path),
                **extra,
            }
        )

    TASK_ID = "echo-hello"

    def test_the_default_is_conversational(self, fixture_dir, tmp_path):
        adapter = self._adapter(fixture_dir, tmp_path)

        assert adapter.get_task(self.TASK_ID).interaction_mode == "conversational"

    def test_a_run_may_ask_for_the_solo_shape(self, fixture_dir, tmp_path):
        adapter = self._adapter(
            fixture_dir,
            tmp_path,
            interaction_mode="agent_only",
            agent_prompt_contract="reasoning_agent",
        )

        assert adapter.get_task(self.TASK_ID).interaction_mode == "agent_only"

    def test_the_solo_shape_needs_a_prompt_that_names_the_exit(self, fixture_dir, tmp_path):
        """Under this mode a tool-call-free turn ends the trial at any index.

        The adapter's default prompt never says so, so a model that opens with
        a plan ends at turn 1 against an untouched container and the bundle
        reads as a completed trial.
        """
        with pytest.raises(ValueError, match=r"needs a prompt that tells the agent"):
            self._adapter(fixture_dir, tmp_path, interaction_mode="agent_only")

    def test_the_solo_shape_carries_the_opener_it_requires(self, fixture_dir, tmp_path):
        """``AgentOnlyTurnPolicy`` has no simulator to synthesise turn 0 from."""
        adapter = self._adapter(
            fixture_dir,
            tmp_path,
            interaction_mode="agent_only",
            agent_prompt_contract="reasoning_agent",
        )
        task = adapter.get_task(self.TASK_ID)

        assert task.initial_user_message, "a solo task without an opener fails at run start"

    def test_an_unknown_mode_is_refused(self, fixture_dir, tmp_path):
        with pytest.raises(ValueError, match=r"interaction_mode"):
            self._adapter(fixture_dir, tmp_path, interaction_mode="monologue")

    def test_the_solo_shape_is_refused_under_a_cli_harness(self, fixture_dir, tmp_path):
        """A CLI drives its own trial; there is no engine turn loop to reshape."""
        with pytest.raises(ValueError, match=r"interaction_mode 'agent_only' requires"):
            self._adapter(
                fixture_dir,
                tmp_path,
                interaction_mode="agent_only",
                agent_prompt_contract="reasoning_agent",
                agent_harness="claude-code",
                agent_model="m",
            )
