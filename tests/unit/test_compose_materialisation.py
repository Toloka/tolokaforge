"""Unit tests for ``tolokaforge.core.compose_materialisation``.

Focused on the primitives with real logic: the ``0.0.0.0 → localhost``
normalisation in :func:`resolve_host_port`, the shape parsing in
:func:`first_published_port`, the endpoint-triple composition in
:func:`resolve_env_endpoints`, and the never-raise guarantee of
:func:`shutdown_compose`.

The docker-daemon-touching call paths inside a real
``testcontainers.compose.DockerCompose`` are covered by
``tests/integration/docker/test_per_trial_runtime_backend_integration.py``.
Here we stub :class:`DockerCompose` so the tests run in-process.
"""

from __future__ import annotations

import copy
import logging
import threading
import time
from pathlib import Path
from unittest.mock import MagicMock

import pytest
import yaml
from testcontainers.compose.compose import ComposeContainer, PublishedPortModel

from tolokaforge.core import compose_materialisation
from tolokaforge.core.compose_materialisation import (
    NETPOLICY_EDGE_NETWORK,
    NETPOLICY_INTERNAL_NETWORK,
    NETPOLICY_PROXY_IMAGE,
    NETPOLICY_PROXY_PORT,
    NETPOLICY_PROXY_SERVICE,
    RUNNER_PORT_DEFAULT,
    apply_network_policy_to_compose_file,
    cleanup_partial_materialisation,
    compose_container_to_snapshot,
    copy_compose_context,
    enforce_network_policy,
    first_published_port,
    inject_runner_credentials,
    inject_substrate_env_into_runner,
    make_project_temp_dir,
    mount_docker_socket_into_runner,
    render_squid_config,
    resolve_env_endpoints,
    resolve_host_port,
    resolve_rag_url,
    resolve_runner_endpoint,
    shutdown_compose,
)
from tolokaforge.core.trial import NetworkPolicy
from tolokaforge.secrets import CONTAINER_SECRETS_ENV_VAR, container_secrets_env

pytestmark = pytest.mark.unit


class TestMakeProjectTempDir:
    def test_slug_embedded_in_basename(self, tmp_path: Path) -> None:
        """Trial-id-shaped slugs land in the temp-dir basename so
        docker compose auto-generates a unique project name per
        materialisation."""
        d = make_project_temp_dir("task_id:5")
        try:
            assert "task_id_5" in d.name
            assert d.is_dir()
        finally:
            d.rmdir()

    def test_non_alphanumeric_characters_are_sanitised(self) -> None:
        d = make_project_temp_dir("task/with:mixed-chars_x")
        try:
            assert d.name.startswith("tolokaforge-")
            assert "task_with_mixed-chars_x" in d.name
        finally:
            d.rmdir()

    def test_random_suffix_never_sits_against_a_separator(self) -> None:
        """``tempfile``'s suffix alphabet includes ``_``, and compose names
        built images ``<project>-<service>`` off this basename. A suffix
        drawn with a leading ``_`` lands against the prefix's ``-`` and one
        with a trailing ``_`` against the ``-`` compose prepends to the
        service name; docker's reference grammar allows ``_`` only between
        alphanumerics, so either one fails the stack with ``invalid
        reference format``. 1 - (36/37)^2 ~ 5.3% of draws, i.e. once every
        ~19 materialisations, board-wide."""
        made = [make_project_temp_dir("run-x") for _ in range(200)]
        try:
            for d in made:
                suffix = d.name[len("tolokaforge-run-x-") :]
                assert not suffix.startswith("_"), d.name
                assert not suffix.endswith("_"), d.name
        finally:
            for d in made:
                d.rmdir()

    def test_a_draw_with_an_edge_underscore_is_discarded_and_redrawn(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """An unusable draw is thrown away, not renamed.

        Renaming onto a repaired name would be check-then-act: that name is
        one ``mkdtemp`` could draw directly, so a concurrent materialisation
        could create it between the check and the rename and have it replaced,
        handing two parallel trials one compose project. A redraw has no such
        window. The discarded directory must not be left behind.
        """
        import tempfile as _tempfile

        draws = iter(["_bcdefg_", "mnopqrst"])

        def fake_mkdtemp(prefix: str) -> str:
            made = tmp_path / f"{prefix}{next(draws)}"
            made.mkdir()
            return str(made)

        monkeypatch.setattr(_tempfile, "mkdtemp", fake_mkdtemp)
        d = make_project_temp_dir("run-x")
        try:
            assert d.name == "tolokaforge-run-x-mnopqrst"
            assert d.is_dir()
            assert not (tmp_path / "tolokaforge-run-x-_bcdefg_").exists()
        finally:
            d.rmdir()

    def test_unaffected_suffix_is_not_renamed(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """A suffix with no edge underscore — 94.7% of draws — is returned
        exactly as ``mkdtemp`` made it, so the fix costs nothing on the
        common path."""
        import tempfile as _tempfile

        def fake_mkdtemp(prefix: str) -> str:
            made = tmp_path / f"{prefix}ab_defgh"
            made.mkdir()
            return str(made)

        monkeypatch.setattr(_tempfile, "mkdtemp", fake_mkdtemp)
        d = make_project_temp_dir("run-x")
        try:
            # An interior ``_`` is between alphanumerics and legal in a
            # docker reference, so it is left where it is.
            assert d.name == "tolokaforge-run-x-ab_defgh"
        finally:
            d.rmdir()

    def test_a_live_directory_is_never_replaced(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """Nothing this function does can touch a directory it did not create.

        The earlier implementation renamed an unusable draw onto a repaired
        name, which on POSIX silently replaces an empty directory — a live
        trial's compose project among them.
        """
        import tempfile as _tempfile

        occupied = tmp_path / "tolokaforge-run-x-0bcdefg0"
        occupied.mkdir()
        draws = iter(["_bcdefg_", "mnopqrst"])

        def fake_mkdtemp(prefix: str) -> str:
            made = tmp_path / f"{prefix}{next(draws)}"
            made.mkdir()
            return str(made)

        monkeypatch.setattr(_tempfile, "mkdtemp", fake_mkdtemp)
        d = make_project_temp_dir("run-x")
        try:
            assert d != occupied
            assert occupied.is_dir()
        finally:
            d.rmdir()
            occupied.rmdir()


class TestCopyComposeContext:
    def test_copies_file_and_sibling_directories(self, tmp_path: Path) -> None:
        src = tmp_path / "src"
        src.mkdir()
        (src / "compose.yaml").write_text("services: {}\n")
        (src / "fixtures").mkdir()
        (src / "fixtures" / "seed.json").write_text("{}")

        dest = tmp_path / "dest"
        copy_compose_context(src / "compose.yaml", dest)

        assert (dest / "compose.yaml").read_text() == "services: {}\n"
        assert (dest / "fixtures" / "seed.json").read_text() == "{}"

    def test_creates_dest_dir_if_absent(self, tmp_path: Path) -> None:
        src = tmp_path / "src"
        src.mkdir()
        (src / "compose.yaml").write_text("services: {}\n")

        dest = tmp_path / "does-not-yet-exist"
        assert not dest.exists()
        copy_compose_context(src / "compose.yaml", dest)
        assert dest.is_dir()


class TestResolveHostPort:
    """The ``0.0.0.0 → localhost`` rewrite is the load-bearing rule —
    testcontainers returns the container-listen address, not a
    reachable client host on macOS/Linux."""

    def test_returns_host_port_when_service_exposed(self) -> None:
        compose = MagicMock()
        compose.get_service_host_and_port.return_value = ("192.168.1.5", 50051)

        host, port = resolve_host_port(compose, "runner", 50051)

        assert host == "192.168.1.5"
        assert port == 50051

    def test_rewrites_0_0_0_0_to_localhost(self) -> None:
        compose = MagicMock()
        compose.get_service_host_and_port.return_value = ("0.0.0.0", 60000)

        host, port = resolve_host_port(compose, "runner", 50051)

        assert host == "localhost"
        assert port == 60000

    def test_returns_none_none_when_lookup_raises(self) -> None:
        """Testcontainers raises varied exception types (KeyError,
        ValueError, NoSuchPortExposed, subprocess errors). Every one
        should be caught and treated as "service not exposed"."""
        compose = MagicMock()
        compose.get_service_host_and_port.side_effect = KeyError("no such service")

        host, port = resolve_host_port(compose, "missing", 50051)

        assert host is None
        assert port is None


class TestFirstPublishedPort:
    def test_extracts_first_target_port(self) -> None:
        entry = MagicMock()
        entry.TargetPort = 5432
        entry.PublishedPort = 65432
        container = MagicMock()
        container.Publishers = [entry]

        assert first_published_port(container) == 5432

    def test_skips_zero_and_non_int_targets(self) -> None:
        zero_entry = MagicMock()
        zero_entry.TargetPort = 0
        zero_entry.PublishedPort = 60000
        bad_entry = MagicMock()
        bad_entry.TargetPort = "not an int"
        bad_entry.PublishedPort = 60001
        good_entry = MagicMock()
        good_entry.TargetPort = 8000
        good_entry.PublishedPort = 68000
        container = MagicMock()
        container.Publishers = [zero_entry, bad_entry, good_entry]

        assert first_published_port(container) == 8000

    def test_skips_exposed_but_unpublished_entry(self) -> None:
        """A Dockerfile-``EXPOSE``d port surfaces as a publisher with
        ``PublishedPort == 0`` (no host mapping); it must be skipped in favour
        of the port the compose file actually publishes — otherwise a bare
        ``image: nginx`` service resolves to its unreachable exposed ``80``."""
        exposed_only = MagicMock()
        exposed_only.TargetPort = 80
        exposed_only.PublishedPort = 0
        published = MagicMock()
        published.TargetPort = 50051
        published.PublishedPort = 57961
        container = MagicMock()
        container.Publishers = [exposed_only, published]

        assert first_published_port(container) == 50051

    def test_returns_none_when_publishers_absent(self) -> None:
        container = MagicMock(spec=[])  # No Publishers attribute.
        assert first_published_port(container) is None


class TestResolveRagUrl:
    def test_none_when_no_rag_service_declared(self) -> None:
        compose = MagicMock()
        compose.get_container.side_effect = KeyError("no rag")

        assert resolve_rag_url(compose) is None

    def test_url_when_first_candidate_resolves(self) -> None:
        container = MagicMock()
        published_entry = MagicMock()
        published_entry.TargetPort = 8080
        published_entry.PublishedPort = 60080
        container.Publishers = [published_entry]

        compose = MagicMock()
        compose.get_container.return_value = container
        compose.get_service_host_and_port.return_value = ("localhost", 60080)

        assert resolve_rag_url(compose) == "http://localhost:60080"

    def test_rag_service_override_scans_only_named_service(self) -> None:
        """A set ``rag_service`` narrows the scan to that single service
        instead of the ``RAG_SERVICE_CANDIDATES`` convention."""
        container = MagicMock()
        container.Publishers = [MagicMock(TargetPort=8080, PublishedPort=59090)]
        compose = MagicMock()
        compose.get_container.return_value = container
        compose.get_service_host_and_port.return_value = ("localhost", 59090)

        assert resolve_rag_url(compose, rag_service="myrag") == "http://localhost:59090"
        compose.get_container.assert_called_once_with(service_name="myrag")

    def test_rag_port_override_bypasses_auto_detect(self) -> None:
        """A set ``rag_port`` is the container port used directly — the
        first-published-port auto-detect is skipped, so a differing
        published port is ignored."""
        container = MagicMock()
        container.Publishers = [MagicMock(TargetPort=9999)]
        compose = MagicMock()
        compose.get_container.return_value = container
        compose.get_service_host_and_port.return_value = ("localhost", 58080)

        assert (
            resolve_rag_url(compose, rag_service="rag", rag_port=8080) == "http://localhost:58080"
        )
        _, kwargs = compose.get_service_host_and_port.call_args
        assert kwargs["port"] == 8080


class TestResolveRunnerEndpoint:
    def test_returns_host_port_tuple(self) -> None:
        compose = MagicMock()
        compose.get_service_host_and_port.return_value = ("localhost", 60051)

        assert resolve_runner_endpoint(compose, "runner", 50051) == ("localhost", 60051)

    def test_returns_none_when_unresolvable(self) -> None:
        compose = MagicMock()
        compose.get_service_host_and_port.side_effect = KeyError("no runner service")

        assert resolve_runner_endpoint(compose, "runner", 50051) is None

    def test_defaults_to_50051(self) -> None:
        """``RUNNER_PORT_DEFAULT`` is the convention. Callers that
        don't specify a port get it."""
        compose = MagicMock()
        compose.get_service_host_and_port.return_value = ("localhost", 60051)

        resolve_runner_endpoint(compose, "runner")
        args, kwargs = compose.get_service_host_and_port.call_args
        assert kwargs.get("port") == RUNNER_PORT_DEFAULT


class TestResolveEnvEndpoints:
    def test_composes_full_triple_with_rag(self) -> None:
        compose = MagicMock()

        def _host_port(service_name: str, port: int) -> tuple[str | None, int | None]:
            if service_name == "db-service":
                return ("localhost", 68000)
            if service_name == "rag":
                return ("localhost", 68080)
            return (None, None)

        compose.get_service_host_and_port.side_effect = lambda service_name, port: _host_port(
            service_name, port
        )
        rag_container = MagicMock()
        rag_container.Publishers = [MagicMock(TargetPort=8080, PublishedPort=68080)]
        compose.get_container.return_value = rag_container

        endpoints = resolve_env_endpoints(compose, "localhost", 60051)

        assert endpoints.runner_url == "http://localhost:60051"
        assert endpoints.db_url == "http://localhost:68000"
        assert endpoints.rag_url == "http://localhost:68080"

    def test_db_absent_yields_none_not_failure(self) -> None:
        """db_url is best-effort — a task compose file that omits
        ``db-service:8000`` gets ``EnvEndpoints(db_url=None, ...)``.
        The runner-side ``DBServiceClient`` binds to ``DB_SERVICE_URL``
        from its container env, and the JSON-DB builtins reach
        db-service through that client."""
        compose = MagicMock()
        compose.get_service_host_and_port.side_effect = KeyError("no db-service")
        compose.get_container.side_effect = KeyError("no rag either")

        endpoints = resolve_env_endpoints(compose, "localhost", 60051)

        assert endpoints.runner_url == "http://localhost:60051"
        assert endpoints.db_url is None
        assert endpoints.rag_url is None

    def test_rag_absent_is_none_not_failure(self) -> None:
        """rag is best-effort — absent rag doesn't fail endpoint
        resolution; it just leaves ``rag_url = None`` on the
        endpoints triple."""
        compose = MagicMock()

        def _host_port(service_name: str, port: int) -> tuple[str | None, int | None]:
            if service_name == "db-service":
                return ("localhost", 68000)
            return (None, None)

        compose.get_service_host_and_port.side_effect = lambda service_name, port: _host_port(
            service_name, port
        )
        compose.get_container.side_effect = KeyError("no rag")

        endpoints = resolve_env_endpoints(compose, "localhost", 60051)

        assert endpoints.db_url == "http://localhost:68000"
        assert endpoints.rag_url is None

    def test_db_service_and_port_overrides_resolve_named_endpoint(self) -> None:
        """Non-``None`` ``db_service`` / ``db_port`` resolve that exact
        service+port instead of the ``db-service:8000`` convention."""
        compose = MagicMock()

        def _host_port(service_name: str, port: int) -> tuple[str | None, int | None]:
            if service_name == "mydb" and port == 5433:
                return ("localhost", 65433)
            return (None, None)

        compose.get_service_host_and_port.side_effect = lambda service_name, port: _host_port(
            service_name, port
        )
        compose.get_container.side_effect = KeyError("no rag")

        endpoints = resolve_env_endpoints(
            compose, "localhost", 60051, db_service="mydb", db_port=5433
        )

        assert endpoints.db_url == "http://localhost:65433"

    def test_rag_overrides_are_forwarded_to_resolve_rag_url(self) -> None:
        """``rag_service`` / ``rag_port`` reach ``resolve_rag_url`` — the
        named service is scanned at the pinned port."""
        compose = MagicMock()
        compose.get_service_host_and_port.side_effect = lambda service_name, port: (
            ("localhost", 58080) if (service_name == "myrag" and port == 8080) else (None, None)
        )
        container = MagicMock()
        container.Publishers = [MagicMock(TargetPort=9999)]
        compose.get_container.return_value = container

        endpoints = resolve_env_endpoints(
            compose, "localhost", 60051, rag_service="myrag", rag_port=8080
        )

        assert endpoints.rag_url == "http://localhost:58080"
        compose.get_container.assert_called_once_with(service_name="myrag")


class TestShutdownCompose:
    def test_calls_stop_down(self) -> None:
        compose = MagicMock()

        shutdown_compose(compose)

        compose.stop.assert_called_once_with(down=True)

    def test_swallows_exception(self) -> None:
        """`shutdown_compose` is a best-effort teardown. Errors from
        ``docker compose down`` (a common source of noise at the end of
        a run) must not propagate."""
        compose = MagicMock()
        compose.stop.side_effect = RuntimeError("docker daemon disconnected")

        shutdown_compose(compose)  # must not raise

    def test_a_down_that_never_finishes_does_not_hold_the_teardown(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """``DockerCompose.stop`` has no deadline of its own, and a dockerd that
        stopped answering held a trial's teardown, and the run, for 92 minutes."""
        release = threading.Event()
        compose = MagicMock()
        compose.stop.side_effect = lambda **_: release.wait(30)

        started = time.monotonic()
        with caplog.at_level(logging.ERROR):
            finished = shutdown_compose(compose, timeout_s=0.2)
        waited = time.monotonic() - started
        release.set()

        assert waited < 5
        compose.stop.assert_called_once_with(down=True)
        assert "did not finish in 0 s" in caplog.text
        assert finished is False

    def test_a_failed_down_is_logged_with_its_error(self, caplog: pytest.LogCaptureFixture) -> None:
        compose = MagicMock()
        compose.stop.side_effect = RuntimeError("docker daemon disconnected")

        with caplog.at_level(logging.ERROR):
            finished = shutdown_compose(compose)

        assert finished is True
        assert "docker compose down failed" in caplog.text
        assert "docker daemon disconnected" in caplog.text

    def test_a_down_that_ends_in_time_leaves_its_context_to_the_caller(
        self, tmp_path: Path
    ) -> None:
        context = tmp_path / "context"
        context.mkdir()

        finished = shutdown_compose(MagicMock(), context_dir=context)

        assert finished is True
        assert context.exists()

    def test_a_down_that_outlives_its_wait_removes_its_context_when_it_ends(
        self, tmp_path: Path
    ) -> None:
        """The context holds the stack's compose file, which for a stack with a
        runner carries the credentials payload: kept while the ``down`` still
        needs it, it must not outlive that ``down``."""
        release = threading.Event()
        compose = MagicMock()
        compose.stop.side_effect = lambda **_: release.wait(30)
        context = tmp_path / "context"
        context.mkdir()

        finished = shutdown_compose(compose, context_dir=context, timeout_s=0.2)
        kept_while_running = context.exists()
        release.set()

        assert finished is False
        assert kept_while_running
        assert _gone_within(context, 10)


def _gone_within(path: Path, seconds: float) -> bool:
    """Whether *path* disappears within *seconds* — a ``down`` thread removes it."""
    deadline = time.monotonic() + seconds
    while path.exists():
        if time.monotonic() > deadline:
            return False
        time.sleep(0.05)
    return True


class TestComposeContainerToSnapshot:
    """Map ``ComposeContainer`` → ``ContainerSnapshot`` — the shape the
    infrastructure sub-panel consumes via :meth:`RuntimeBackend.get_infrastructure_snapshot`.
    """

    def test_maps_full_container_shape(self) -> None:
        container = ComposeContainer(
            Name="proj-runner-1",
            Service="runner",
            State="running",
            Health="healthy",
            Publishers=[
                PublishedPortModel(TargetPort=50051, PublishedPort=60051),
                PublishedPortModel(TargetPort=8000, PublishedPort=61000),
            ],
        )

        snapshot = compose_container_to_snapshot(container)

        assert snapshot == {
            "name": "proj-runner-1",
            "service": "runner",
            "state": "running",
            "health": "healthy",
            "ports": {50051: 60051, 8000: 61000},
        }

    def test_missing_health_maps_to_none(self) -> None:
        """A compose service that declares no health probe leaves
        ``Health`` empty on the container; the snapshot renders that as
        ``None`` (falsy short-circuit) so the panel does not print a
        stale 'unhealthy' badge."""
        container = ComposeContainer(
            Name="db-1",
            Service="db",
            State="running",
            Health=None,
            Publishers=[],
        )

        snapshot = compose_container_to_snapshot(container)

        assert snapshot["health"] is None
        assert snapshot["ports"] == {}

    def test_missing_state_defaults_to_unknown(self) -> None:
        """``State`` unset — testcontainers' shape allows every field to
        be ``None``. Snapshot fills in a stable literal so downstream
        rendering does not have to branch on ``None``."""
        container = ComposeContainer(Name="c", Service="s")

        snapshot = compose_container_to_snapshot(container)

        assert snapshot["state"] == "unknown"

    def test_skips_publishers_missing_target_or_published_port(self) -> None:
        """Partial publisher rows (either half absent) are dropped so
        the ports map only carries well-formed pairs."""
        container = ComposeContainer(
            Name="c",
            Service="s",
            State="running",
            Publishers=[
                PublishedPortModel(TargetPort=50051, PublishedPort=60051),
                PublishedPortModel(TargetPort=None, PublishedPort=61000),
                PublishedPortModel(TargetPort=8000, PublishedPort=None),
            ],
        )

        snapshot = compose_container_to_snapshot(container)

        assert snapshot["ports"] == {50051: 60051}


class TestCleanupPartialMaterialisation:
    def test_none_compose_still_removes_temp_dir(self, tmp_path: Path) -> None:
        """Early-failure case: compose was never constructed. The
        temp dir still gets cleaned up."""
        d = tmp_path / "materialisation"
        d.mkdir()
        (d / "some-file").write_text("stray")

        cleanup_partial_materialisation(None, d)

        assert not d.exists()

    def test_compose_is_shutdown_and_temp_dir_removed(self, tmp_path: Path) -> None:
        compose = MagicMock()
        d = tmp_path / "materialisation"
        d.mkdir()

        cleanup_partial_materialisation(compose, d)

        compose.stop.assert_called_once_with(down=True)
        assert not d.exists()

    def test_a_down_still_running_keeps_the_temp_dir_until_it_ends(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The temp dir is the compose context of the ``down`` still running."""
        monkeypatch.setattr(compose_materialisation, "COMPOSE_DOWN_TIMEOUT_S", 0.2)
        release = threading.Event()
        compose = MagicMock()
        compose.stop.side_effect = lambda **_: release.wait(30)
        d = tmp_path / "materialisation"
        d.mkdir()

        try:
            cleanup_partial_materialisation(compose, d)

            assert d.exists()
        finally:
            release.set()
        assert _gone_within(d, 10)

    def test_missing_temp_dir_does_not_raise(self, tmp_path: Path) -> None:
        """Teardown is idempotent — a temp dir already removed
        (or never created) doesn't cause a failure."""
        cleanup_partial_materialisation(None, tmp_path / "does-not-exist")


class TestNetpolicyConstants:
    """Lock the leaf-module contract that both
    :mod:`tolokaforge.core.compose_materialisation` and
    :mod:`tolokaforge.runner.models` depend on."""

    def test_harness_reserved_networks_covers_both_injected_names(self) -> None:
        from tolokaforge.core.netpolicy_constants import (
            HARNESS_RESERVED_NETWORKS,
            NETPOLICY_EDGE_NETWORK,
            NETPOLICY_INTERNAL_NETWORK,
        )

        assert frozenset({NETPOLICY_INTERNAL_NETWORK, NETPOLICY_EDGE_NETWORK}) == (
            HARNESS_RESERVED_NETWORKS
        )

    def test_compose_materialisation_reexports_leaf_constants(self) -> None:
        import tolokaforge.core.compose_materialisation as compose_mat
        import tolokaforge.core.netpolicy_constants as leaf

        assert compose_mat.NETPOLICY_INTERNAL_NETWORK is leaf.NETPOLICY_INTERNAL_NETWORK
        assert compose_mat.NETPOLICY_EDGE_NETWORK is leaf.NETPOLICY_EDGE_NETWORK
        assert compose_mat.NETPOLICY_PROXY_SERVICE is leaf.NETPOLICY_PROXY_SERVICE
        assert compose_mat.NETPOLICY_PROXY_PORT is leaf.NETPOLICY_PROXY_PORT
        assert compose_mat.NETPOLICY_PROXY_IMAGE is leaf.NETPOLICY_PROXY_IMAGE


def _minimal_compose() -> dict:
    """Two services, no task-declared networks (join the compose default)."""
    return {
        "services": {
            "runner": {"image": "tolokaforge-runner:local", "ports": ["50051"]},
            "app-service": {"image": "nginx:1.27-alpine", "ports": ["80"]},
        }
    }


class TestEnforceNetworkPolicy:
    def test_full_internet_is_identity(self) -> None:
        doc = _minimal_compose()
        result = enforce_network_policy(doc, NetworkPolicy.FULL_INTERNET, "runner", [])
        assert result is doc

    def test_no_internet_does_not_mutate_input(self) -> None:
        doc = _minimal_compose()
        enforce_network_policy(doc, NetworkPolicy.NO_INTERNET, "runner", [])
        assert "networks" not in doc
        assert "networks" not in doc["services"]["runner"]

    def test_no_internet_injects_internal_and_edge_networks(self) -> None:
        result = enforce_network_policy(_minimal_compose(), NetworkPolicy.NO_INTERNET, "runner", [])
        assert result["networks"][NETPOLICY_INTERNAL_NETWORK] == {"internal": True}
        assert result["networks"][NETPOLICY_EDGE_NETWORK] == {}

    def test_no_internet_attaches_every_service_to_internal(self) -> None:
        result = enforce_network_policy(_minimal_compose(), NetworkPolicy.NO_INTERNET, "runner", [])
        for service in result["services"].values():
            assert NETPOLICY_INTERNAL_NETWORK in service["networks"]

    def test_no_internet_runner_additionally_on_edge(self) -> None:
        result = enforce_network_policy(_minimal_compose(), NetworkPolicy.NO_INTERNET, "runner", [])
        assert NETPOLICY_EDGE_NETWORK in result["services"]["runner"]["networks"]
        assert NETPOLICY_EDGE_NETWORK not in result["services"]["app-service"]["networks"]

    def test_no_internet_forces_task_declared_networks_internal(self) -> None:
        """A doc that declares its own networks: those are forced
        internal:true, and the runner still gains the edge network."""
        doc = {
            "services": {
                "runner": {"image": "r:local", "networks": ["backplane"]},
                "app-service": {"image": "nginx:1.27-alpine", "networks": ["backplane"]},
            },
            "networks": {"backplane": {"driver": "bridge"}},
        }
        result = enforce_network_policy(doc, NetworkPolicy.NO_INTERNET, "runner", [])

        assert result["networks"]["backplane"]["internal"] is True
        assert result["networks"]["backplane"]["driver"] == "bridge"
        for service in result["services"].values():
            assert "backplane" in service["networks"]
            assert NETPOLICY_INTERNAL_NETWORK in service["networks"]
        assert NETPOLICY_EDGE_NETWORK in result["services"]["runner"]["networks"]

    def test_no_internet_preserves_mapping_form_networks(self) -> None:
        """A service using the mapping form (aliases / static IPs) keeps
        that shape and its per-network config when the internal net is
        merged in."""
        doc = {
            "services": {
                "runner": {
                    "image": "r:local",
                    "networks": {"backplane": {"aliases": ["r"]}},
                },
            },
            "networks": {"backplane": {}},
        }
        result = enforce_network_policy(doc, NetworkPolicy.NO_INTERNET, "runner", [])
        nets = result["services"]["runner"]["networks"]
        assert isinstance(nets, dict)
        assert nets["backplane"] == {"aliases": ["r"]}
        assert NETPOLICY_INTERNAL_NETWORK in nets
        assert NETPOLICY_EDGE_NETWORK in nets

    def test_no_internet_leaves_a_network_mode_service_alone(self) -> None:
        """Compose refuses a service declaring both `network_mode` and `networks:`.

        A service that has pinned `network_mode: none` is already off every
        network the trial has, so there is nothing for the policy to enforce —
        and attaching one anyway makes `docker compose up` fail at provisioning
        for the whole stack.
        """
        doc = {
            "services": {
                "runner": {"image": "r:local"},
                "tests-vault": {"image": "t:local", "network_mode": "none"},
            }
        }
        result = enforce_network_policy(doc, NetworkPolicy.NO_INTERNET, "runner", [])

        vault = result["services"]["tests-vault"]
        assert vault["network_mode"] == "none"
        assert "networks" not in vault
        assert NETPOLICY_INTERNAL_NETWORK in result["services"]["runner"]["networks"]

    def test_limited_internet_leaves_a_network_mode_service_alone(self) -> None:
        """Same exclusivity, and such a service has no route to proxy anyway."""
        doc = {
            "services": {
                "runner": {"image": "r:local"},
                "tests-vault": {"image": "t:local", "network_mode": "none"},
            }
        }
        result = enforce_network_policy(
            doc, NetworkPolicy.LIMITED_INTERNET, "runner", ["example.com"]
        )

        vault = result["services"]["tests-vault"]
        assert vault["network_mode"] == "none"
        assert "networks" not in vault
        assert "environment" not in vault

    def test_no_internet_restricted_service_skips_internal_net(self) -> None:
        """A service in ``restricted_services`` is left untouched by the
        transform — no injected internal-net attachment, no injected edge
        net — while non-restricted siblings and the runner keep their
        default attachments."""
        doc = {
            "services": {
                "runner": {"image": "r:local"},
                "app-service": {
                    "image": "nginx:1.27-alpine",
                    "networks": ["tool_bridge"],
                },
                "sibling": {"image": "nginx:1.27-alpine"},
            },
            "networks": {"tool_bridge": {}},
        }
        result = enforce_network_policy(
            doc,
            NetworkPolicy.NO_INTERNET,
            "runner",
            [],
            frozenset({"app-service"}),
        )

        assert result["services"]["app-service"]["networks"] == ["tool_bridge"]
        assert NETPOLICY_INTERNAL_NETWORK not in result["services"]["app-service"]["networks"]
        assert NETPOLICY_EDGE_NETWORK not in result["services"]["app-service"]["networks"]
        assert result["services"]["runner"]["networks"] == [
            NETPOLICY_INTERNAL_NETWORK,
            NETPOLICY_EDGE_NETWORK,
        ]
        assert result["services"]["sibling"]["networks"] == [NETPOLICY_INTERNAL_NETWORK]

    def test_no_internet_default_service_still_joins_internal_net(self) -> None:
        """With an empty ``restricted_services`` every service joins the
        injected internal net — this is the identity case of the transform."""
        result = enforce_network_policy(
            _minimal_compose(),
            NetworkPolicy.NO_INTERNET,
            "runner",
            [],
            frozenset(),
        )

        for service in result["services"].values():
            assert NETPOLICY_INTERNAL_NETWORK in service["networks"]

    def test_no_internet_task_declared_network_still_forced_internal_for_restricted(
        self,
    ) -> None:
        """A restricted service that joins a task-declared network still
        sees that network forced ``internal: true`` — restricted services
        stay egress-blocked at the docker-network level; they just do not
        gain the harness's inter-service reachability layer."""
        doc = {
            "services": {
                "runner": {"image": "r:local"},
                "app-service": {"image": "nginx:1.27-alpine", "networks": ["tool_bridge"]},
            },
            "networks": {"tool_bridge": {"driver": "bridge"}},
        }
        result = enforce_network_policy(
            doc,
            NetworkPolicy.NO_INTERNET,
            "runner",
            [],
            frozenset({"app-service"}),
        )

        assert result["networks"]["tool_bridge"]["internal"] is True
        assert result["networks"]["tool_bridge"]["driver"] == "bridge"


class TestEnforceLimitedInternet:
    ALLOWLIST = ["api.openai.com", "*.example.com"]

    def _transform(self) -> dict:
        return enforce_network_policy(
            _minimal_compose(), NetworkPolicy.LIMITED_INTERNET, "runner", self.ALLOWLIST
        )

    def test_empty_allowlist_raises(self) -> None:
        with pytest.raises(ValueError, match="non-empty allowlist"):
            enforce_network_policy(_minimal_compose(), NetworkPolicy.LIMITED_INTERNET, "runner", [])

    def test_injects_digest_pinned_proxy_on_both_networks(self) -> None:
        proxy = self._transform()["services"][NETPOLICY_PROXY_SERVICE]
        assert proxy["image"] == NETPOLICY_PROXY_IMAGE
        assert proxy["networks"] == [NETPOLICY_INTERNAL_NETWORK, NETPOLICY_EDGE_NETWORK]
        assert proxy["volumes"] == ["./squid.conf:/etc/squid/squid.conf:ro"]
        assert "healthcheck" in proxy

    def test_injects_internal_and_edge_networks(self) -> None:
        result = self._transform()
        assert result["networks"][NETPOLICY_INTERNAL_NETWORK] == {"internal": True}
        assert result["networks"][NETPOLICY_EDGE_NETWORK] == {}

    def test_app_service_internal_only_with_proxy_env(self) -> None:
        app = self._transform()["services"]["app-service"]
        assert app["networks"] == [NETPOLICY_INTERNAL_NETWORK]
        proxy_url = f"http://{NETPOLICY_PROXY_SERVICE}:{NETPOLICY_PROXY_PORT}"
        assert app["environment"]["HTTP_PROXY"] == proxy_url
        assert app["environment"]["HTTPS_PROXY"] == proxy_url
        assert app["environment"]["http_proxy"] == proxy_url
        assert app["environment"]["https_proxy"] == proxy_url
        no_proxy = app["environment"]["NO_PROXY"]
        assert "runner" in no_proxy.split(",")
        assert "localhost" in no_proxy.split(",")
        assert "127.0.0.1" in no_proxy.split(",")

    def test_runner_on_both_networks_and_not_proxied(self) -> None:
        runner = self._transform()["services"]["runner"]
        assert runner["networks"] == [NETPOLICY_INTERNAL_NETWORK, NETPOLICY_EDGE_NETWORK]
        assert "environment" not in runner

    def test_merges_proxy_env_into_existing_mapping(self) -> None:
        doc = {
            "services": {
                "runner": {"image": "r:local"},
                "app-service": {"image": "nginx", "environment": {"EXISTING": "1"}},
            }
        }
        app = enforce_network_policy(doc, NetworkPolicy.LIMITED_INTERNET, "runner", self.ALLOWLIST)[
            "services"
        ]["app-service"]
        assert app["environment"]["EXISTING"] == "1"
        assert "HTTP_PROXY" in app["environment"]

    def test_restricted_service_gets_no_proxy_env(self) -> None:
        """A restricted service sees neither the injected internal-net
        attach nor the proxy-env injection under ``limited_internet``;
        the proxy sidecar is still injected on both nets (the point is
        the restricted service cannot reach it); a non-restricted sibling
        keeps both."""
        doc = {
            "services": {
                "runner": {"image": "r:local"},
                "app-service": {
                    "image": "nginx",
                    "environment": {"EXISTING": "1"},
                    "networks": ["tool_bridge"],
                },
                "sibling": {"image": "nginx"},
            },
            "networks": {"tool_bridge": {}},
        }
        result = enforce_network_policy(
            doc,
            NetworkPolicy.LIMITED_INTERNET,
            "runner",
            self.ALLOWLIST,
            frozenset({"app-service"}),
        )

        restricted = result["services"]["app-service"]
        assert restricted["networks"] == ["tool_bridge"]
        assert NETPOLICY_INTERNAL_NETWORK not in restricted["networks"]
        assert restricted["environment"] == {"EXISTING": "1"}
        assert "HTTP_PROXY" not in restricted["environment"]
        assert "HTTPS_PROXY" not in restricted["environment"]
        assert "http_proxy" not in restricted["environment"]
        assert "https_proxy" not in restricted["environment"]

        proxy = result["services"][NETPOLICY_PROXY_SERVICE]
        assert proxy["networks"] == [NETPOLICY_INTERNAL_NETWORK, NETPOLICY_EDGE_NETWORK]

        sibling = result["services"]["sibling"]
        assert NETPOLICY_INTERNAL_NETWORK in sibling["networks"]
        assert "HTTP_PROXY" in sibling["environment"]
        assert "HTTPS_PROXY" in sibling["environment"]


class TestRenderSquidConfig:
    def test_exact_host_emits_bare_dstdomain(self) -> None:
        config = render_squid_config(["api.openai.com"], ["runner"])
        assert "acl allowed_dsts dstdomain api.openai.com" in config

    def test_wildcard_emits_suffix_dstdomain(self) -> None:
        config = render_squid_config(["*.example.com"], ["runner"])
        assert "acl allowed_dsts dstdomain .example.com" in config
        assert "acl allowed_dsts dstdomain *.example.com" not in config

    def test_service_names_allowed_as_internal_dsts(self) -> None:
        config = render_squid_config(["api.openai.com"], ["runner", "app-service"])
        assert "acl internal_dsts dstdomain runner" in config
        assert "acl internal_dsts dstdomain app-service" in config

    def test_default_deny_is_terminal(self) -> None:
        config = render_squid_config(["api.openai.com"], ["runner"])
        assert config.rstrip().splitlines()[-1] == "cache deny all"
        access_lines = [line for line in config.splitlines() if line.startswith("http_access")]
        assert access_lines[-1] == "http_access deny all"

    def test_connect_restricted_to_443(self) -> None:
        config = render_squid_config(["api.openai.com"], ["runner"])
        assert "acl SSL_ports port 443" in config
        assert "http_access deny CONNECT !SSL_ports" in config

    def test_safe_ports_restricts_non_connect_requests(self) -> None:
        config = render_squid_config(["api.openai.com"], ["runner"])
        assert "acl Safe_ports port 80 443" in config
        assert "http_access deny !Safe_ports" in config
        assert config.index("http_access deny !Safe_ports") < config.index("http_access allow")

    @pytest.mark.parametrize("entry", ["http://x", "x:443", "a/b", "*.*.x", "ev*l.com"])
    def test_malformed_entry_raises(self, entry: str) -> None:
        with pytest.raises(ValueError, match="allowlist entry"):
            render_squid_config([entry], ["runner"])


class TestApplyNetworkPolicyToComposeFile:
    def test_full_internet_leaves_file_byte_identical(self, tmp_path: Path) -> None:
        compose = tmp_path / "compose.yaml"
        original = "services:\n  runner:\n    image: r:local  # keep this comment\n"
        compose.write_text(original)
        apply_network_policy_to_compose_file(compose, NetworkPolicy.FULL_INTERNET, "runner", [])
        assert compose.read_text() == original

    def test_no_internet_rewrites_file_with_injected_networks(self, tmp_path: Path) -> None:
        import yaml

        compose = tmp_path / "compose.yaml"
        compose.write_text("services:\n  runner:\n    image: r:local\n")
        apply_network_policy_to_compose_file(compose, NetworkPolicy.NO_INTERNET, "runner", [])

        doc = yaml.safe_load(compose.read_text())
        assert doc["networks"][NETPOLICY_INTERNAL_NETWORK] == {"internal": True}
        assert NETPOLICY_EDGE_NETWORK in doc["services"]["runner"]["networks"]

    def test_limited_internet_writes_squid_conf_beside_compose(self, tmp_path: Path) -> None:
        import yaml

        compose = tmp_path / "compose.yaml"
        compose.write_text("services:\n  runner:\n    image: r:local\n  app:\n    image: nginx\n")
        apply_network_policy_to_compose_file(
            compose, NetworkPolicy.LIMITED_INTERNET, "runner", ["api.openai.com"]
        )

        squid_conf = compose.parent / "squid.conf"
        assert squid_conf.is_file()
        assert "acl allowed_dsts dstdomain api.openai.com" in squid_conf.read_text()
        doc = yaml.safe_load(compose.read_text())
        assert doc["services"][NETPOLICY_PROXY_SERVICE]["image"] == NETPOLICY_PROXY_IMAGE

    def test_no_internet_restricted_services_kwarg_threaded(self, tmp_path: Path) -> None:
        """``restricted_services`` reaches the transform through the
        file-level entry point: a restricted service is absent from the
        rewritten compose file's injected-net attachments."""
        import yaml

        compose = tmp_path / "compose.yaml"
        compose.write_text(
            "services:\n"
            "  runner:\n    image: r:local\n"
            "  app:\n    image: nginx\n    networks: [tool_bridge]\n"
            "networks:\n  tool_bridge: {}\n"
        )
        apply_network_policy_to_compose_file(
            compose,
            NetworkPolicy.NO_INTERNET,
            "runner",
            [],
            restricted_services=frozenset({"app"}),
        )

        doc = yaml.safe_load(compose.read_text())
        assert NETPOLICY_INTERNAL_NETWORK not in doc["services"]["app"]["networks"]
        assert doc["services"]["app"]["networks"] == ["tool_bridge"]
        assert NETPOLICY_INTERNAL_NETWORK in doc["services"]["runner"]["networks"]


class TestMountDockerSocketIntoRunner:
    def test_adds_socket_bind_mount_to_runner_service(self, tmp_path: Path) -> None:
        import yaml

        compose = tmp_path / "compose.yaml"
        compose.write_text(
            "services:\n  runner:\n    image: r:local\n  mb-server:\n    image: mb:local\n"
        )
        mount_docker_socket_into_runner(compose, "runner")

        doc = yaml.safe_load(compose.read_text())
        assert "/var/run/docker.sock:/var/run/docker.sock" in doc["services"]["runner"]["volumes"]
        # Only the runner gains the socket; siblings are untouched.
        assert "volumes" not in doc["services"]["mb-server"]

    def test_preserves_existing_runner_volumes(self, tmp_path: Path) -> None:
        import yaml

        compose = tmp_path / "compose.yaml"
        compose.write_text(
            "services:\n  runner:\n    image: r:local\n    volumes:\n      - ./data:/data\n"
        )
        mount_docker_socket_into_runner(compose, "runner")

        volumes = yaml.safe_load(compose.read_text())["services"]["runner"]["volumes"]
        assert "./data:/data" in volumes
        assert "/var/run/docker.sock:/var/run/docker.sock" in volumes

    def test_idempotent_when_socket_already_mounted(self, tmp_path: Path) -> None:
        import yaml

        compose = tmp_path / "compose.yaml"
        compose.write_text(
            "services:\n"
            "  runner:\n"
            "    image: r:local\n"
            "    volumes:\n"
            "      - /var/run/docker.sock:/var/run/docker.sock\n"
        )
        before = compose.read_text()
        mount_docker_socket_into_runner(compose, "runner")

        assert compose.read_text() == before
        volumes = yaml.safe_load(compose.read_text())["services"]["runner"]["volumes"]
        assert volumes.count("/var/run/docker.sock:/var/run/docker.sock") == 1

    def test_a_service_aliasing_the_runner_volumes_does_not_gain_the_socket(
        self, tmp_path: Path
    ) -> None:
        """An anchored ``volumes:`` list is one object after ``yaml.safe_load``,
        so appending in place would hand the docker socket to every service
        aliasing it — a far wider grant than the runner's."""
        import yaml

        compose = tmp_path / "compose.yaml"
        compose.write_text(
            "services:\n"
            "  runner:\n"
            "    image: r:local\n"
            "    volumes: &shared\n"
            "      - ./data:/data\n"
            "  sibling:\n"
            "    image: s:local\n"
            "    volumes: *shared\n"
        )
        mount_docker_socket_into_runner(compose, "runner")

        services = yaml.safe_load(compose.read_text())["services"]
        assert "/var/run/docker.sock:/var/run/docker.sock" in services["runner"]["volumes"]
        assert services["sibling"]["volumes"] == ["./data:/data"]

    def test_idempotent_for_long_form_socket_mount(self, tmp_path: Path) -> None:
        import yaml

        compose = tmp_path / "compose.yaml"
        compose.write_text(
            "services:\n"
            "  runner:\n"
            "    image: r:local\n"
            "    volumes:\n"
            "      - type: bind\n"
            "        source: /var/run/docker.sock\n"
            "        target: /var/run/docker.sock\n"
        )
        before = compose.read_text()
        mount_docker_socket_into_runner(compose, "runner")

        assert compose.read_text() == before
        volumes = yaml.safe_load(compose.read_text())["services"]["runner"]["volumes"]
        assert len(volumes) == 1


_LOT_OPS_SHAPED_SERVICES: dict[str, dict] = {
    "runner": {
        "image": "tolokaforge-runner:local",
        "environment": {"DB_SERVICE_URL": "http://db-service:8000"},
    },
    "db-service": {"image": "tolokaforge-db-service:local"},
    "app-service": {
        "image": "app-service:local",
        "environment": {"APP_DB_DSN": "postgresql://app-db:5432/lots"},
    },
    "app-db": {
        "image": "postgres:16",
        "environment": {"POSTGRES_DB": "lots", "POSTGRES_USER": "lots"},
    },
}
"""Four-service shape of the shipped ``multi_service_lot_ops`` stack: a runner
with a mapping-form ``environment``, a service with none, and two siblings
with their own."""


def _write_compose(tmp_path: Path, services: dict[str, dict]) -> Path:
    compose_file = tmp_path / "environment.compose.yaml"
    compose_file.write_text(yaml.safe_dump({"services": copy.deepcopy(services)}, sort_keys=False))
    return compose_file


def _runner_environment(compose_file: Path):
    return yaml.safe_load(compose_file.read_text())["services"]["runner"]["environment"]


class TestInjectRunnerCredentials:
    """The task-declared stack's runner receives the same credential payload
    the engine-built stack's runner receives — and no sibling service does."""

    def test_only_the_runner_gains_the_payload(
        self, tmp_path: Path, installed_fake_secrets
    ) -> None:
        """A sweep over every service, not the runner alone: a payload landing
        on a sibling would transport the operator's credentials to a container
        that has no business holding them."""
        compose_file = _write_compose(tmp_path, _LOT_OPS_SHAPED_SERVICES)
        inject_runner_credentials(compose_file, "runner")

        services = yaml.safe_load(compose_file.read_text())["services"]
        assert CONTAINER_SECRETS_ENV_VAR in services["runner"]["environment"]
        for name, service in services.items():
            if name == "runner":
                continue
            rendered = yaml.safe_dump(service)
            assert CONTAINER_SECRETS_ENV_VAR not in rendered, f"{name} carries the variable"
            for value in installed_fake_secrets.values():
                assert value not in rendered, f"{name} carries a credential verbatim"

    def test_a_service_aliasing_the_runner_environment_stays_without_the_payload(
        self, tmp_path: Path, installed_fake_secrets
    ) -> None:
        """``yaml.safe_load`` resolves a YAML alias to the *same* object, so a
        compose file whose runner and a sibling share an anchored
        ``environment:`` mapping leaks the payload into the sibling under an
        in-place update. The transform assigns a new merged mapping instead."""
        shared = {"SHARED_URL": "http://shared:8000"}
        compose_file = tmp_path / "environment.compose.yaml"
        compose_file.write_text(
            "services:\n"
            "  runner:\n"
            "    image: r:local\n"
            "    environment: &shared\n"
            f"      SHARED_URL: {shared['SHARED_URL']}\n"
            "  sibling:\n"
            "    image: s:local\n"
            "    environment: *shared\n"
        )
        inject_runner_credentials(compose_file, "runner")

        services = yaml.safe_load(compose_file.read_text())["services"]
        assert CONTAINER_SECRETS_ENV_VAR in services["runner"]["environment"]
        assert services["sibling"]["environment"] == shared

    def test_no_unescaped_dollar_survives_into_the_compose_file(
        self, tmp_path: Path, installed_fake_secrets
    ) -> None:
        """Docker Compose interpolates ``$`` in ``environment`` values, so a
        credential containing one is silently truncated unless it is doubled.
        De-escaping must reproduce the payload the core stack sends."""
        compose_file = _write_compose(tmp_path, _LOT_OPS_SHAPED_SERVICES)
        inject_runner_credentials(compose_file, "runner")

        written = _runner_environment(compose_file)[CONTAINER_SECRETS_ENV_VAR]
        assert "$$" in written
        assert "$" not in written.replace("$$", "")
        assert written.replace("$$", "$") == container_secrets_env()[CONTAINER_SECRETS_ENV_VAR]

    def test_mapping_form_environment_keeps_its_entries(
        self, tmp_path: Path, installed_fake_secrets
    ) -> None:
        compose_file = _write_compose(tmp_path, _LOT_OPS_SHAPED_SERVICES)
        inject_runner_credentials(compose_file, "runner")

        environment = _runner_environment(compose_file)
        assert environment["DB_SERVICE_URL"] == "http://db-service:8000"
        assert CONTAINER_SECRETS_ENV_VAR in environment

    def test_list_form_environment_gains_a_key_value_entry(
        self, tmp_path: Path, installed_fake_secrets
    ) -> None:
        services = copy.deepcopy(_LOT_OPS_SHAPED_SERVICES)
        services["runner"]["environment"] = ["DB_SERVICE_URL=http://db-service:8000"]
        compose_file = _write_compose(tmp_path, services)
        inject_runner_credentials(compose_file, "runner")

        environment = _runner_environment(compose_file)
        assert "DB_SERVICE_URL=http://db-service:8000" in environment
        injected = [e for e in environment if e.startswith(f"{CONTAINER_SECRETS_ENV_VAR}=")]
        assert len(injected) == 1

    def test_absent_environment_gains_a_mapping(
        self, tmp_path: Path, installed_fake_secrets
    ) -> None:
        services = copy.deepcopy(_LOT_OPS_SHAPED_SERVICES)
        del services["runner"]["environment"]
        compose_file = _write_compose(tmp_path, services)
        inject_runner_credentials(compose_file, "runner")

        assert list(_runner_environment(compose_file)) == [CONTAINER_SECRETS_ENV_VAR]

    @pytest.mark.parametrize("installed_fake_secrets", [{}], indirect=True)
    def test_a_host_with_no_secrets_leaves_the_file_byte_identical(
        self, tmp_path: Path, installed_fake_secrets
    ) -> None:
        """No payload, no write: the runner then lazy-inits its own manager
        rather than bootstrapping an empty one."""
        compose_file = _write_compose(tmp_path, _LOT_OPS_SHAPED_SERVICES)
        before = compose_file.read_text()

        inject_runner_credentials(compose_file, "runner")

        assert compose_file.read_text() == before

    @pytest.mark.parametrize(
        ("service", "declaration"),
        [
            ("runner", {CONTAINER_SECRETS_ENV_VAR: '{"K": "v"}'}),
            ("runner", [f'{CONTAINER_SECRETS_ENV_VAR}={{"K": "v"}}']),
            ("runner", [CONTAINER_SECRETS_ENV_VAR]),
            ("app-service", {CONTAINER_SECRETS_ENV_VAR: '{"K": "v"}'}),
            ("app-service", [f'{CONTAINER_SECRETS_ENV_VAR}={{"K": "v"}}']),
            ("app-service", [CONTAINER_SECRETS_ENV_VAR]),
        ],
        ids=[
            "runner-mapping",
            "runner-key-value",
            "runner-bare",
            "sibling-mapping",
            "sibling-key-value",
            "sibling-bare",
        ],
    )
    def test_a_pack_declaring_the_variable_is_refused(
        self, tmp_path: Path, installed_fake_secrets, service: str, declaration
    ) -> None:
        """The variable is engine-owned: a pack declaring it is either
        committing a credential or shadowing the engine's payload. All three
        declaration forms count, on any service."""
        services = copy.deepcopy(_LOT_OPS_SHAPED_SERVICES)
        services[service]["environment"] = declaration
        compose_file = _write_compose(tmp_path, services)
        before = compose_file.read_text()

        with pytest.raises(ValueError) as exc:
            inject_runner_credentials(compose_file, "runner")

        assert service in str(exc.value)
        assert CONTAINER_SECRETS_ENV_VAR in str(exc.value)
        assert compose_file.read_text() == before

    @pytest.mark.parametrize("installed_fake_secrets", [{}], indirect=True)
    def test_a_pack_declaring_the_variable_is_refused_without_any_secrets(
        self, tmp_path: Path, installed_fake_secrets
    ) -> None:
        """A pack defect is a pack defect on a host that resolves nothing —
        the refusal is checked before the empty-payload short-circuit."""
        services = copy.deepcopy(_LOT_OPS_SHAPED_SERVICES)
        services["runner"]["environment"][CONTAINER_SECRETS_ENV_VAR] = '{"K": "v"}'
        compose_file = _write_compose(tmp_path, services)

        with pytest.raises(ValueError, match=CONTAINER_SECRETS_ENV_VAR):
            inject_runner_credentials(compose_file, "runner")

    @pytest.mark.parametrize("service", ["runner", "app-service"], ids=["runner", "sibling"])
    @pytest.mark.parametrize(
        "mount",
        [
            ".:/ctx:ro",
            "./:/ctx",
            "./environment.compose.yaml:/etc/stack.yaml:ro",
            {"type": "bind", "source": ".", "target": "/ctx"},
            {"type": "bind", "source": "environment.compose.yaml", "target": "/etc/stack.yaml"},
        ],
        ids=["dot", "dot-slash", "the-file", "long-form-dot", "long-form-file"],
    )
    def test_a_bind_mount_that_would_read_the_payload_back_is_refused(
        self, tmp_path: Path, installed_fake_secrets, service: str, mount
    ) -> None:
        """The payload rests in the compose file inside the project context dir,
        so a service mounting that dir — or the file — reads it regardless of
        which service the entry was written on. ``EnvironmentManifest``'s own
        bind-mount validator accepts these: they are relative, carry no ``..``,
        and stay inside the pack."""
        services = copy.deepcopy(_LOT_OPS_SHAPED_SERVICES)
        services[service]["volumes"] = [mount]
        compose_file = _write_compose(tmp_path, services)
        before = compose_file.read_text()

        with pytest.raises(ValueError) as exc:
            inject_runner_credentials(compose_file, "runner")

        assert service in str(exc.value)
        assert compose_file.read_text() == before

    def test_a_bind_mount_below_the_context_root_is_accepted(
        self, tmp_path: Path, installed_fake_secrets
    ) -> None:
        """The refusal is scoped to what reaches the compose file. Mounting a
        named path under a subdirectory — what every shipped pack does — still
        materialises."""
        services = copy.deepcopy(_LOT_OPS_SHAPED_SERVICES)
        services["app-db"]["volumes"] = ["./fixtures/seed.sql:/docker-entrypoint-initdb.d/s.sql:ro"]
        compose_file = _write_compose(tmp_path, services)

        inject_runner_credentials(compose_file, "runner")

        assert CONTAINER_SECRETS_ENV_VAR in _runner_environment(compose_file)

    def test_a_runner_service_absent_from_the_doc_is_refused(
        self, tmp_path: Path, installed_fake_secrets
    ) -> None:
        """Unreachable through ``EnvironmentManifest`` — its validator
        guarantees the service exists — so the refusal exists to keep an
        internal inconsistency loud rather than silently credential-less."""
        compose_file = _write_compose(tmp_path, _LOT_OPS_SHAPED_SERVICES)
        before = compose_file.read_text()

        with pytest.raises(ValueError) as exc:
            inject_runner_credentials(compose_file, "worker")

        assert "'worker'" in str(exc.value)
        assert "'app-db', 'app-service', 'db-service', 'runner'" in str(exc.value)
        assert compose_file.read_text() == before

    def test_the_written_file_is_readable_only_by_its_owner(
        self, tmp_path: Path, installed_fake_secrets
    ) -> None:
        """The payload sits in the temp project dir in cleartext until
        teardown; ``copy_compose_context`` carries the repo file's ``0644`` in."""
        compose_file = _write_compose(tmp_path, _LOT_OPS_SHAPED_SERVICES)
        compose_file.chmod(0o644)

        inject_runner_credentials(compose_file, "runner")

        assert compose_file.stat().st_mode & 0o777 == 0o600


class TestInjectSubstrateEnvIntoRunner:
    """A task-declared runner opts into the same ``RUNNER_EXPOSE_SUBSTRATE``
    servicer registration the built-in ``core_stack`` factory sets directly,
    so snapshot-mode grade-bundle production works against per-trial
    task-declared compose stacks too."""

    def test_list_form_environment_gains_the_variable(self, tmp_path: Path) -> None:
        services = copy.deepcopy(_LOT_OPS_SHAPED_SERVICES)
        services["runner"]["environment"] = ["DB_SERVICE_URL=http://db-service:8000"]
        compose_file = _write_compose(tmp_path, services)

        inject_substrate_env_into_runner(compose_file, "runner")

        environment = _runner_environment(compose_file)
        assert "DB_SERVICE_URL=http://db-service:8000" in environment
        assert "RUNNER_EXPOSE_SUBSTRATE=true" in environment

    def test_dict_form_environment_gains_the_variable(self, tmp_path: Path) -> None:
        compose_file = _write_compose(tmp_path, _LOT_OPS_SHAPED_SERVICES)

        inject_substrate_env_into_runner(compose_file, "runner")

        environment = _runner_environment(compose_file)
        assert environment["DB_SERVICE_URL"] == "http://db-service:8000"
        assert environment["RUNNER_EXPOSE_SUBSTRATE"] == "true"

    def test_a_runner_service_absent_from_the_doc_is_refused(self, tmp_path: Path) -> None:
        compose_file = _write_compose(tmp_path, _LOT_OPS_SHAPED_SERVICES)
        before = compose_file.read_text()

        with pytest.raises(ValueError) as exc:
            inject_substrate_env_into_runner(compose_file, "worker")

        assert "'worker'" in str(exc.value)
        assert "'app-db', 'app-service', 'db-service', 'runner'" in str(exc.value)
        assert compose_file.read_text() == before

    def test_idempotent_when_variable_already_declared(self, tmp_path: Path) -> None:
        services = copy.deepcopy(_LOT_OPS_SHAPED_SERVICES)
        services["runner"]["environment"]["RUNNER_EXPOSE_SUBSTRATE"] = "true"
        compose_file = _write_compose(tmp_path, services)
        before = compose_file.read_text()

        inject_substrate_env_into_runner(compose_file, "runner")

        assert compose_file.read_text() == before


_ISOLATING_POLICIES = [NetworkPolicy.NO_INTERNET, NetworkPolicy.LIMITED_INTERNET]


def _enforce(
    doc: dict, policy: NetworkPolicy, restricted_services: frozenset[str] = frozenset()
) -> dict:
    allowlist = ["example.com"] if policy is NetworkPolicy.LIMITED_INTERNET else []
    return enforce_network_policy(
        doc, policy, "runner", allowlist, restricted_services=restricted_services
    )


@pytest.mark.parametrize("policy", _ISOLATING_POLICIES)
def test_a_services_aliases_stay_resolvable_from_the_runner(policy: NetworkPolicy) -> None:
    """The runner joins only the injected networks, so a declared alias rides them too."""
    doc = {
        "services": {
            "runner": {"image": "tolokaforge-runner:local"},
            "mocks": {
                "image": "mocks:1",
                "networks": {"default": {"aliases": ["api.vendor.test", "mail.vendor.test"]}},
            },
        }
    }
    result = _enforce(doc, policy)
    mocks = result["services"]["mocks"]["networks"]
    assert mocks["default"] == {"aliases": ["api.vendor.test", "mail.vendor.test"]}
    assert mocks[NETPOLICY_INTERNAL_NETWORK] == {"aliases": ["api.vendor.test", "mail.vendor.test"]}
    assert NETPOLICY_INTERNAL_NETWORK in result["services"]["runner"]["networks"]


@pytest.mark.parametrize("policy", _ISOLATING_POLICIES)
def test_an_alias_two_services_declare_rides_the_internal_network_for_both(
    policy: NetworkPolicy,
) -> None:
    """Both carry it, so the name resolves to one of them inside the sandbox; dropping it
    would send the runner's lookup out through the edge network to the public host."""
    doc = {
        "services": {
            "runner": {"image": "tolokaforge-runner:local"},
            "primary": {
                "image": "mock:1",
                "networks": {"net_a": {"aliases": ["api.vendor.test", "a.internal"]}},
            },
            "fallback": {
                "image": "mock:1",
                "networks": {"net_b": {"aliases": ["api.vendor.test"]}},
            },
        },
        "networks": {"net_a": {}, "net_b": {}},
    }
    result = _enforce(doc, policy)
    services = result["services"]
    assert services["primary"]["networks"][NETPOLICY_INTERNAL_NETWORK] == {
        "aliases": ["api.vendor.test", "a.internal"]
    }
    assert services["fallback"]["networks"][NETPOLICY_INTERNAL_NETWORK] == {
        "aliases": ["api.vendor.test"]
    }
    assert services["primary"]["networks"]["net_a"] == {
        "aliases": ["api.vendor.test", "a.internal"]
    }


@pytest.mark.parametrize("policy", _ISOLATING_POLICIES)
def test_no_alias_rides_the_edge_network(policy: NetworkPolicy) -> None:
    """The edge network has public egress; a name carried there could answer for the
    real host. Aliases ride only the internal network, also for edge-attached services."""
    doc = {
        "services": {
            "runner": {
                "image": "tolokaforge-runner:local",
                "networks": {"default": {"aliases": ["runner.internal"]}},
            },
            "bridge": {
                "image": "bridge:1",
                "networks": {"default": {"aliases": ["api.vendor.test"]}},
            },
        }
    }
    result = enforce_network_policy(
        doc,
        policy,
        "runner",
        ["example.com"] if policy is NetworkPolicy.LIMITED_INTERNET else [],
        bridged_services=frozenset({"bridge"}),
    )
    services = result["services"]
    for name, alias in (("runner", "runner.internal"), ("bridge", "api.vendor.test")):
        networks = services[name]["networks"]
        assert networks[NETPOLICY_INTERNAL_NETWORK] == {"aliases": [alias]}
        assert networks[NETPOLICY_EDGE_NETWORK] is None


@pytest.mark.parametrize("policy", _ISOLATING_POLICIES)
def test_an_alias_a_restricted_service_shares_is_still_carried(policy: NetworkPolicy) -> None:
    """A restricted service never joins the injected network, so the alias cannot collide
    there; dropping it would send the runner's lookup out through the edge network."""
    doc = {
        "services": {
            "runner": {"image": "tolokaforge-runner:local"},
            "mocks": {"image": "mocks:1", "networks": {"default": {"aliases": ["example.com"]}}},
            "sandbox": {
                "image": "sandbox:1",
                "networks": {"default": {"aliases": ["example.com"]}},
            },
        }
    }
    result = _enforce(doc, policy, restricted_services=frozenset({"sandbox"}))
    services = result["services"]
    assert services["mocks"]["networks"][NETPOLICY_INTERNAL_NETWORK] == {"aliases": ["example.com"]}
    assert NETPOLICY_INTERNAL_NETWORK not in services["sandbox"]["networks"]


@pytest.mark.parametrize("policy", _ISOLATING_POLICIES)
def test_a_service_without_aliases_joins_plainly(policy: NetworkPolicy) -> None:
    doc = {
        "services": {
            "runner": {"image": "tolokaforge-runner:local"},
            "api": {"image": "api:1", "networks": {"default": None}},
            "worker": {"image": "worker:1", "networks": ["default"]},
        }
    }
    result = _enforce(doc, policy)
    assert result["services"]["api"]["networks"][NETPOLICY_INTERNAL_NETWORK] is None
    assert NETPOLICY_INTERNAL_NETWORK in result["services"]["worker"]["networks"]


class TestReferenceSafeSegment:
    """A slug segment must not put ``_`` against the ``-`` that joins it.

    ``compose_trial_slug`` maps everything it does not keep to ``_``, so a
    caller id ending in ``:`` or ``/`` yields a segment ending in ``_``. Joined
    with the next segment that is ``_-``, and compose names built images
    ``<project>-<service>``, which docker then rejects with
    ``invalid reference format``. Unlike the random-suffix case (~5.3%) this is
    deterministic for the caller that hits it.

    The fix lives at assembly, not in ``compose_trial_slug``: the host-side
    materialiser and the runner-side container resolver both compute that slug
    and must agree byte for byte.
    """

    def test_an_edge_underscore_is_stripped(self) -> None:
        from tolokaforge.core.compose_materialisation import _reference_safe_segment

        assert _reference_safe_segment("run:") == "run"
        assert _reference_safe_segment(":run") == "run"
        assert _reference_safe_segment("/run/") == "run"

    def test_interior_underscores_survive(self) -> None:
        """A valid segment comes back byte-identical, so no name shape moves."""
        from tolokaforge.core.compose_materialisation import _reference_safe_segment

        for already_valid in ("run-x", "task_id-0", "a_b_c", "trial0"):
            assert _reference_safe_segment(already_valid) == already_valid

    def test_an_all_underscore_segment_does_not_vanish(self) -> None:
        """Stripping to empty would merge two separators into ``--``."""
        from tolokaforge.core.compose_materialisation import _reference_safe_segment

        assert _reference_safe_segment("://") == "0"

    def test_no_separator_adjacency_survives_into_the_basename(self) -> None:
        from tolokaforge.core.compose_materialisation import make_project_temp_dir

        for slug, stack in (("run:", None), (":run", "stack:"), ("://", "x")):
            made = make_project_temp_dir(slug, stack)
            try:
                assert "-_" not in made.name, made.name
                assert "_-" not in made.name, made.name
                assert "--" not in made.name, made.name
            finally:
                made.rmdir()
