#!/usr/bin/env python3
# /// script
# requires-python = ">=3.12"
# dependencies = [
#     "httpx",
#     "mcp[cli]==2.2.0",
#     "zenml==0.97.0",
#     "setuptools",
#     "requests>=2.32.0",
# ]
#
# [tool.uv]
# exclude-newer-package = { mcp = "2026-09-08T00:00:00Z", "mcp-types" = "2026-09-08T00:00:00Z" }
#
# [tool.ty.rules]
# import-not-found = "ignore"
#
# [tool.ty.environment]
# extra-paths = ["../server"]
# ///
"""Credential-free checks for the MCP 2.2 runtime and HTTP transport."""

from __future__ import annotations

import asyncio
import os
import socket
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock, patch

import httpx
from mcp import Client
from mcp.types import Implementation

SCRIPT_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCRIPT_DIR.parent
sys.path.insert(0, str(REPO_ROOT / "server"))

os.environ.setdefault("ZENML_MCP_ANALYTICS_ENABLED", "false")

import zenml_mcp_analytics as analytics  # noqa: E402
import zenml_server as server  # noqa: E402


async def test_legacy_and_current_client_negotiation() -> None:
    """Handshake and modern auto-negotiation both discover and invoke tools."""
    async with Client(server.mcp, mode="legacy") as legacy:
        tools = await legacy.list_tools()
        assert any(tool.name == "diagnose_zenml_setup" for tool in tools.tools)
        result = await legacy.call_tool("diagnose_zenml_setup", {})
        assert result.is_error is False

    async with Client(
        server.mcp,
        mode="auto",
        client_info=Implementation(name="transport-test", version="1"),
    ) as current:
        tools = await current.list_tools()
        assert any(tool.name == "diagnose_zenml_setup" for tool in tools.tools)
        result = await current.call_tool("diagnose_zenml_setup", {})
        assert result.is_error is False


async def test_context_schema_and_request_attribution() -> None:
    """Injected Context stays private and analytics uses each request's client."""
    tools = await server.mcp.list_tools()
    assert all("ctx" not in tool.input_schema.get("properties", {}) for tool in tools)

    recorded: list[tuple[str | None, str | None]] = []
    recorded_lock = threading.Lock()

    def record_tool_call(**properties: Any) -> None:
        with recorded_lock:
            recorded.append(
                (
                    properties.get("mcp_client_name"),
                    properties.get("mcp_client_version"),
                )
            )

    async def invoke(name: str, version: str) -> None:
        async with Client(
            server.mcp,
            mode="auto",
            client_info=Implementation(name=name, version=version),
        ) as client:
            result = await client.call_tool("diagnose_zenml_setup", {})
            assert result.is_error is False

    with patch.object(server.analytics, "track_tool_call", record_tool_call):
        await asyncio.gather(invoke("client-a", "1"), invoke("client-b", "2"))

    assert sorted(recorded) == [("client-a", "1"), ("client-b", "2")]


def test_singleton_initialization_and_zero_retry_session() -> None:
    """Concurrent first access initializes once and disables REST retries.

    Analytics are on and opted in, so initialization also reads the ZenML
    identity; that read fails here and must not break initialization.
    """

    class FakeStore:
        def __init__(self) -> None:
            self.config = type("Config", (), {"connection_pool_size": 7})()
            self.session = __import__("requests").Session()
            self.adapter_ids = {
                scheme: id(adapter) for scheme, adapter in self.session.adapters.items()
            }
            self.store_info_calls = 0

        def get_store_info(self) -> Any:
            self.store_info_calls += 1
            raise RuntimeError("store info unavailable")

    class FakeClient:
        init_count = 0

        def __init__(self) -> None:
            type(self).init_count += 1
            time.sleep(0.05)
            self.zen_store = FakeStore()

    original_client = server.zenml_client
    original_failure = server._client_init_failure_reported
    server.zenml_client = None
    server._client_init_failure_reported = False
    try:
        original_configure = server._configure_zero_retry_rest_session

        def configure_before_publish(client: Any) -> None:
            assert server.zenml_client is None
            original_configure(client)

        with (
            patch("zenml.client.Client", FakeClient),
            patch.object(
                server,
                "_configure_zero_retry_rest_session",
                side_effect=configure_before_publish,
            ),
            patch.object(server.analytics, "is_analytics_enabled", return_value=True),
            patch(
                "zenml.config.global_config.GlobalConfiguration",
                return_value=SimpleNamespace(
                    analytics_opt_in=True,
                    user_id="88888888-8888-4888-8888-888888888888",
                ),
            ),
            patch.object(server.analytics, "set_zenml_identity") as set_identity,
        ):
            results: list[Any] = []
            failures: list[BaseException] = []

            def initialize() -> None:
                try:
                    results.append(server.get_zenml_client())
                except BaseException as error:
                    failures.append(error)

            threads = [threading.Thread(target=initialize) for _ in range(4)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()

        assert FakeClient.init_count == 1
        assert failures == []
        assert len(results) == len(threads) == 4
        assert len({id(item) for item in results}) == 1
        assert results[0].zen_store.store_info_calls == 1
        assert not set_identity.called
        rest_session = results[0].zen_store.session
        for scheme in ("http://", "https://"):
            assert (
                id(rest_session.adapters[scheme])
                == results[0].zen_store.adapter_ids[scheme]
            )
            retries = rest_session.adapters[scheme].max_retries
            assert retries.total == 0
            assert retries.connect == 0
            assert retries.read == 0
    finally:
        server.zenml_client = original_client
        server._client_init_failure_reported = original_failure


def test_client_initialization_reports_zenml_identity() -> None:
    """Initialization reports the ZenML identity only when ZenML is opted in."""
    accessed: list[str] = []
    server_id = "77777777-7777-4777-8777-777777777777"
    user_id = "66666666-6666-4666-8666-666666666666"

    class FakeStore:
        def get_store_info(self) -> Any:
            accessed.append("get_store_info")
            return SimpleNamespace(
                id=server_id, analytics_enabled=True, is_local=lambda: False
            )

    class FakeClient:
        def __init__(self) -> None:
            self.zen_store = FakeStore()

        @property
        def active_user(self) -> Any:
            accessed.append("active_user")
            return SimpleNamespace(
                id=user_id, external_user_id=None, is_service_account=False
            )

    original_client = server.zenml_client
    original_failure = server._client_init_failure_reported
    try:
        with (
            patch("zenml.client.Client", FakeClient),
            patch.object(server, "_configure_zero_retry_rest_session"),
            patch.object(server.analytics, "is_analytics_enabled", return_value=True),
            patch("zenml.config.global_config.GlobalConfiguration") as config_cls,
            patch.object(server.analytics, "set_zenml_identity") as set_identity,
        ):
            for opted_in in (True, False):
                server.zenml_client = None
                server._client_init_failure_reported = False
                accessed.clear()
                set_identity.reset_mock()
                config_cls.return_value = SimpleNamespace(
                    analytics_opt_in=opted_in,
                    user_id="88888888-8888-4888-8888-888888888888",
                )

                assert isinstance(server.get_zenml_client(), FakeClient)

                if opted_in:
                    assert accessed == ["get_store_info", "active_user"]
                    set_identity.assert_called_once()
                    assert set_identity.call_args.args == (user_id,)
                    assert set_identity.call_args.kwargs["server_id"] == server_id
                else:
                    assert accessed == [], "opted out: no store or user lookups"
                    assert not set_identity.called
    finally:
        server.zenml_client = original_client
        server._client_init_failure_reported = original_failure


def test_client_initialization_retries_once_on_transient_error() -> None:
    """A network stall during client start-up is retried once, then surfaced."""
    import requests

    stall = requests.ReadTimeout("server stalled")
    client = type("FakeClient", (), {"zen_store": object()})()
    original_client = server.zenml_client
    original_failure = server._client_init_failure_reported
    try:
        with patch.object(server, "_CLIENT_INIT_RETRY_DELAY_S", 0):
            server.zenml_client = None
            recovers = Mock(side_effect=[stall, client])
            with patch("zenml.client.Client", recovers):
                assert server.get_zenml_client() is client
            assert recovers.call_count == 2

            server.zenml_client = None
            stays_down = Mock(side_effect=[stall, stall])
            with patch("zenml.client.Client", stays_down):
                try:
                    server.get_zenml_client()
                    raise AssertionError("expected ReadTimeout")
                except requests.ReadTimeout:
                    pass
            assert stays_down.call_count == 2
            assert server.zenml_client is None
    finally:
        server.zenml_client = original_client
        server._client_init_failure_reported = original_failure


async def test_http_security_and_lifespan() -> None:
    """Host/Origin checks and session-manager shutdown survive the v2 runner."""
    config = server.HTTPTransportConfig(
        host="127.0.0.1",
        port=8000,
        forwarded_allow_ips="10.0.0.0/8",
    )
    security = server.create_transport_security_settings(config)
    assert security.enable_dns_rebinding_protection is True
    assert security.allowed_hosts == [
        "127.0.0.1:8000",
        "localhost:8000",
        "[::1]:8000",
    ]
    assert config.forwarded_allow_ips == "10.0.0.0/8"

    disabled = server.HTTPTransportConfig(
        host=config.host,
        port=config.port,
        disable_dns_rebinding_protection=True,
        forwarded_allow_ips=config.forwarded_allow_ips,
    )
    assert (
        server.create_transport_security_settings(
            disabled
        ).enable_dns_rebinding_protection
        is False
    )
    assert disabled.forwarded_allow_ips == config.forwarded_allow_ips

    custom = server.create_transport_security_settings(
        server.HTTPTransportConfig(host="mcp.internal.example", port=8443)
    )
    assert custom.allowed_hosts == ["mcp.internal.example:8443"]
    assert custom.allowed_origins == [
        "http://mcp.internal.example:*",
        "https://mcp.internal.example:*",
    ]

    expanded_loopback = server.create_transport_security_settings(
        server.HTTPTransportConfig(host="0:0:0:0:0:0:0:1", port=8000)
    )
    assert "[::1]:8000" in expanded_loopback.allowed_hosts
    alternate_loopback = server.create_transport_security_settings(
        server.HTTPTransportConfig(host="127.0.0.2", port=8000)
    )
    assert "127.0.0.2:8000" in alternate_loopback.allowed_hosts
    assert "http://127.0.0.2:*" in alternate_loopback.allowed_origins

    for wildcard_host in (
        "",
        "0",
        "0x0",
        "0.0",
        "0.0.0",
        "0.0.0.0",
        "::",
        "::0",
        "0:0:0:0:0:0:0:0",
    ):
        wildcard = server.HTTPTransportConfig(host=wildcard_host)
        try:
            server.create_transport_security_settings(wildcard)
        except ValueError as error:
            message = str(error)
            assert wildcard_host in message
            assert "concrete host" in message
            assert "--disable-dns-rebinding-protection" in message
        else:
            raise AssertionError(
                f"protected wildcard bind {wildcard_host!r} was accepted"
            )

        wildcard_disabled = server.HTTPTransportConfig(
            host=wildcard_host,
            disable_dns_rebinding_protection=True,
        )
        assert (
            server.create_transport_security_settings(
                wildcard_disabled
            ).enable_dns_rebinding_protection
            is False
        )

    app = server.create_streamable_http_app(config)
    transport = httpx.ASGITransport(app=app)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=transport, base_url="http://test"
        ) as client:
            valid = await client.post(
                "/mcp",
                headers={
                    "host": "127.0.0.1:8000",
                    "origin": "http://127.0.0.1:8000",
                },
                json={},
            )
            assert valid.status_code not in {403, 421}

            bad_host = await client.post(
                "/mcp", headers={"host": "attacker.invalid"}, json={}
            )
            assert bad_host.status_code == 421

            malformed_port = await client.post(
                "/mcp", headers={"host": "127.0.0.1:evil.com"}, json={}
            )
            assert malformed_port.status_code == 421

            wrong_port = await client.post(
                "/mcp", headers={"host": "127.0.0.1:8001"}, json={}
            )
            assert wrong_port.status_code == 421

            bad_origin = await client.post(
                "/mcp",
                headers={
                    "host": "127.0.0.1:8000",
                    "origin": "https://attacker.invalid",
                },
                json={},
            )
            assert bad_origin.status_code == 403

            malformed_origin_port = await client.post(
                "/mcp",
                headers={
                    "host": "127.0.0.1:8000",
                    "origin": "http://127.0.0.1:evil.com",
                },
                json={},
            )
            assert malformed_origin_port.status_code == 403

            for malformed_origin in (
                "http://user@127.0.0.1:8000",
                "http://127.0.0.1:8000/path",
                "http://127.0.0.1:8000?query=yes",
                "http://127.0.0.1:8000#fragment",
                "http://127.0.0.1:8000, https://attacker.invalid",
            ):
                response = await client.post(
                    "/mcp",
                    headers={
                        "host": "127.0.0.1:8000",
                        "origin": malformed_origin,
                    },
                    json={},
                )
                assert response.status_code == 403, malformed_origin

            cross_port_origin = await client.post(
                "/mcp",
                headers={
                    "host": "127.0.0.1:8000",
                    "origin": "http://127.0.0.1:43123",
                },
                json={},
            )
            assert cross_port_origin.status_code not in {403, 421}

    disabled_app = server.create_streamable_http_app(disabled)
    disabled_transport = httpx.ASGITransport(app=disabled_app)
    async with disabled_app.router.lifespan_context(disabled_app):
        async with httpx.AsyncClient(
            transport=disabled_transport, base_url="http://test"
        ) as client:
            unprotected = await client.post(
                "/mcp",
                headers={
                    "host": "127.0.0.1:evil.com",
                    "origin": "http://127.0.0.1:evil.com",
                },
                json={},
            )
            assert unprotected.status_code not in {403, 421}

    wildcard_allowlisted = server.HTTPTransportConfig(
        host="0.0.0.0",
        port=8001,
        allowed_hosts=("MCP.Example.com", "127.0.0.1:8001", "localhost:8001"),
    )
    wildcard_security = server.create_transport_security_settings(wildcard_allowlisted)
    assert wildcard_security.enable_dns_rebinding_protection is True
    assert wildcard_security.allowed_hosts == [
        "mcp.example.com",
        "127.0.0.1:8001",
        "localhost:8001",
    ]
    assert wildcard_security.allowed_origins == [
        "https://mcp.example.com",
        "http://mcp.example.com",
        "http://127.0.0.1:*",
        "http://localhost:*",
    ]

    explicit_origin_config = server.HTTPTransportConfig(
        host="0.0.0.0",
        port=8001,
        allowed_hosts=("mcp.example.com",),
        allowed_origins=("HTTPS://MCP.Example.com",),
    )
    explicit_origin_security = server.create_transport_security_settings(
        explicit_origin_config
    )
    assert explicit_origin_security.enable_dns_rebinding_protection is True
    assert explicit_origin_security.allowed_hosts == ["mcp.example.com"]
    assert explicit_origin_security.allowed_origins == ["https://mcp.example.com"]

    concrete_with_origins = server.create_transport_security_settings(
        server.HTTPTransportConfig(
            host="127.0.0.1",
            port=8001,
            allowed_origins=("https://client.example",),
        )
    )
    assert concrete_with_origins.allowed_hosts == [
        "127.0.0.1:8001",
        "localhost:8001",
        "[::1]:8001",
    ]
    assert concrete_with_origins.allowed_origins == ["https://client.example"]

    for contradictory in (
        server.HTTPTransportConfig(
            host="0.0.0.0",
            disable_dns_rebinding_protection=True,
            allowed_hosts=("mcp.example.com",),
        ),
        server.HTTPTransportConfig(
            host="0.0.0.0",
            disable_dns_rebinding_protection=True,
            allowed_origins=("https://mcp.example.com",),
        ),
    ):
        try:
            server.create_transport_security_settings(contradictory)
        except ValueError as error:
            assert "Cannot combine" in str(error)
        else:
            raise AssertionError(f"contradictory config accepted: {contradictory!r}")

    for bad_host in (
        "",
        "*",
        "mcp.example.com:*",
        "*.example.com",
        "https://mcp.example.com",
        "mcp.example.com/path",
        "user@mcp.example.com",
        "mcp.example.com:",
        "mcp.example.com:0",
        "mcp.example.com:70000",
        "mcp.example.com:abc",
        "0.0.0.0:8001",
        "[::]:8001",
        "0:8001",
    ):
        try:
            server.create_transport_security_settings(
                server.HTTPTransportConfig(host="0.0.0.0", allowed_hosts=(bad_host,))
            )
        except ValueError:
            pass
        else:
            raise AssertionError(f"invalid allowed_hosts entry accepted: {bad_host!r}")

    for bad_origin in (
        "",
        "*",
        "https://*",
        "https://*.example.com",
        "mcp.example.com",
        "ftp://mcp.example.com",
        "https://user@mcp.example.com",
        "https://mcp.example.com/path",
        "https://mcp.example.com?q=1",
        "https://mcp.example.com#frag",
        "https://mcp.example.com:",
        "https://mcp.example.com:8443:*",
        "https://mcp.example.com:0",
        "http://0.0.0.0:8001",
    ):
        try:
            server.create_transport_security_settings(
                server.HTTPTransportConfig(
                    host="0.0.0.0",
                    allowed_hosts=("mcp.example.com",),
                    allowed_origins=(bad_origin,),
                )
            )
        except ValueError:
            pass
        else:
            raise AssertionError(
                f"invalid allowed_origins entry accepted: {bad_origin!r}"
            )

    proxy_app = server.create_streamable_http_app(explicit_origin_config)
    proxy_transport = httpx.ASGITransport(app=proxy_app)
    async with proxy_app.router.lifespan_context(proxy_app):
        async with httpx.AsyncClient(
            transport=proxy_transport, base_url="http://test"
        ) as client:
            ok_with_origin = await client.post(
                "/mcp",
                headers={
                    "host": "mcp.example.com",
                    "origin": "https://mcp.example.com",
                },
                json={},
            )
            assert ok_with_origin.status_code not in {403, 421}

            ok_no_origin = await client.post(
                "/mcp",
                headers={"host": "mcp.example.com"},
                json={},
            )
            assert ok_no_origin.status_code not in {403, 421}

            rebound_host = await client.post(
                "/mcp",
                headers={
                    "host": "attacker.example:8001",
                    "origin": "http://attacker.example:8001",
                },
                json={},
            )
            assert rebound_host.status_code in {403, 421}

            rebound_host_no_origin = await client.post(
                "/mcp",
                headers={"host": "attacker.example:8001"},
                json={},
            )
            assert rebound_host_no_origin.status_code == 421

            wrong_scheme_origin = await client.post(
                "/mcp",
                headers={
                    "host": "mcp.example.com",
                    "origin": "http://mcp.example.com",
                },
                json={},
            )
            assert wrong_scheme_origin.status_code == 403

            wrong_port_host = await client.post(
                "/mcp",
                headers={"host": "mcp.example.com:8001"},
                json={},
            )
            assert wrong_port_host.status_code == 421


def test_cli_port_validation_and_startup_failure_exit_nonzero() -> None:
    """Invalid ports and bind failures are observable process failures."""
    base_command = [
        sys.executable,
        str(REPO_ROOT / "server" / "zenml_server.py"),
        "--transport",
        "streamable-http",
    ]
    clean_env = {
        key: value
        for key, value in os.environ.items()
        if key not in {"ZENML_STORE_URL", "ZENML_STORE_API_KEY"}
    }
    clean_env["ZENML_MCP_ANALYTICS_ENABLED"] = "false"

    for invalid_port in ("0", "65536", "not-a-port"):
        result = subprocess.run(
            [*base_command, "--port", invalid_port],
            cwd=REPO_ROOT,
            env=clean_env,
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        assert result.returncode != 0
        assert "port" in result.stderr.lower()
        assert "Traceback" not in result.stderr

    for invalid_flags, expected_text in (
        (
            ["--host", "0.0.0.0", "--allowed-hosts", "mcp.example.com:*"],
            "allowed-hosts",
        ),
        (
            [
                "--host",
                "0.0.0.0",
                "--allowed-hosts",
                "mcp.example.com",
                "--disable-dns-rebinding-protection",
            ],
            "cannot combine",
        ),
        (
            [
                "--host",
                "0.0.0.0",
                "--allowed-hosts",
                "mcp.example.com",
                "--allowed-origins",
                "mcp.example.com",
            ],
            "allowed-origins",
        ),
    ):
        result = subprocess.run(
            [*base_command, *invalid_flags],
            cwd=REPO_ROOT,
            env=clean_env,
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        assert result.returncode != 0
        assert expected_text in result.stderr.lower()
        assert "Traceback" not in result.stderr

    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        occupied_port = listener.getsockname()[1]
        result = subprocess.run(
            [
                *base_command,
                "--host",
                "127.0.0.1",
                "--port",
                str(occupied_port),
            ],
            cwd=REPO_ROOT,
            env=clean_env,
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
    assert result.returncode != 0


async def test_sanitized_tool_error_and_worker_thread() -> None:
    """Failures are MCP execution errors and sync work does not block the loop."""
    from mcp.server.mcpserver import MCPServer

    isolated = MCPServer("runtime-test")
    worker_started = threading.Event()
    worker_finished = threading.Event()

    @isolated.tool()
    @server.handle_tool_exceptions
    def fail_after_work() -> dict[str, Any]:
        worker_started.set()
        time.sleep(0.08)
        worker_finished.set()
        raise RuntimeError("credential=super-secret")

    ticks = 0

    async def heartbeat() -> None:
        nonlocal ticks
        while not worker_finished.is_set():
            ticks += 1
            await asyncio.sleep(0.005)

    async with Client(isolated, mode="auto") as client:
        call = asyncio.create_task(client.call_tool("fail_after_work", {}))
        beat = asyncio.create_task(heartbeat())
        await asyncio.to_thread(worker_started.wait, 1)
        result = await call
        await beat

    assert ticks >= 2
    assert result.is_error is True
    assert result.structured_content is not None
    error = result.structured_content["error"]
    assert error["type"] == "UnexpectedError"
    assert "super-secret" not in str(result.model_dump(mode="json"))


async def _wait_for_http_mcp_server(
    process: subprocess.Popen[str], port: int, expected_tool: str, label: str
) -> None:
    """Wait until the spawned process answers as the expected MCP server."""
    deadline = time.monotonic() + 15
    url = f"http://127.0.0.1:{port}/mcp"
    while time.monotonic() < deadline:
        if process.poll() is not None:
            stdout, stderr = process.communicate()
            raise AssertionError(
                f"{label} exited early ({process.returncode}): {stdout}{stderr}"
            )
        try:
            async with Client(url) as client:
                tools = await client.list_tools()
            if any(tool.name == expected_tool for tool in tools.tools):
                return
        except Exception:
            await asyncio.sleep(0.05)
    raise AssertionError(f"{label} did not answer as the expected MCP server")


async def test_real_localhost_http_session() -> None:
    """A subprocess HTTP server completes a real MCP handshake and discovery."""
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]

    env = {
        key: value
        for key, value in os.environ.items()
        if key not in {"ZENML_STORE_URL", "ZENML_STORE_API_KEY"}
    }
    env.update(
        {
            "ZENML_MCP_ANALYTICS_ENABLED": "false",
            "ZENML_MCP_PROFILE": "compact",
            "ZENML_MCP_WRITE_POLICY": "read_write",
        }
    )
    process = subprocess.Popen(
        [
            sys.executable,
            str(REPO_ROOT / "server" / "zenml_server.py"),
            "--transport",
            "streamable-http",
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
        ],
        cwd=REPO_ROOT,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        await _wait_for_http_mcp_server(
            process, port, "diagnose_zenml_setup", "HTTP server"
        )

        async with Client(f"http://127.0.0.1:{port}/mcp") as client:
            tools = await client.list_tools()
            names = [tool.name for tool in tools.tools]
            assert names[0] == "diagnose_zenml_setup"
            assert len(names) == 17
    finally:
        process.terminate()
        try:
            process.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.communicate()


async def test_timeout_and_cancellation_outcomes() -> None:
    """HTTP timeout/cancellation do not retry or stop dispatched sync work."""
    with tempfile.TemporaryDirectory(prefix="mcp-transport-") as temp_dir:
        root = Path(temp_dir)
        events_path = root / "events.txt"
        release_path = root / "release"
        script_path = root / "blocking_server.py"
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            port = listener.getsockname()[1]
        script_path.write_text(
            textwrap.dedent(
                f"""
                import asyncio
                import threading
                import time
                from pathlib import Path

                import uvicorn
                from mcp.server.mcpserver import MCPServer

                events = Path({str(events_path)!r})
                release = Path({str(release_path)!r})
                server = MCPServer("blocking-http-test")

                @server.tool()
                def slow_call(call_id: str, wait_for_release: bool = False):
                    with events.open("a", encoding="utf-8") as stream:
                        stream.write(f"start:{{call_id}}:{{threading.get_ident()}}\\n")
                    if wait_for_release:
                        deadline = time.monotonic() + 5
                        while not release.exists() and time.monotonic() < deadline:
                            time.sleep(0.01)
                        if not release.exists():
                            raise RuntimeError("test did not release blocking worker")
                    else:
                        time.sleep(0.1)
                    with events.open("a", encoding="utf-8") as stream:
                        stream.write(f"complete:{{call_id}}\\n")
                    return {{"completed": True}}

                app = server.streamable_http_app(host="127.0.0.1")
                asyncio.run(uvicorn.Server(uvicorn.Config(
                    app,
                    host="127.0.0.1",
                    port={port},
                    log_level="error",
                    lifespan="on",
                )).serve())
                """
            ),
            encoding="utf-8",
        )
        process = subprocess.Popen(
            [sys.executable, str(script_path)],
            cwd=root,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )

        async def wait_for_event(expected: str, *, prefix: bool = False) -> list[str]:
            deadline = time.monotonic() + 2
            while time.monotonic() < deadline:
                lines = (
                    events_path.read_text(encoding="utf-8").splitlines()
                    if events_path.exists()
                    else []
                )
                if (
                    any(line.startswith(expected) for line in lines)
                    if prefix
                    else expected in lines
                ):
                    return lines
                await asyncio.sleep(0.01)
            raise AssertionError(f"HTTP worker did not record {expected!r}")

        try:
            await _wait_for_http_mcp_server(
                process, port, "slow_call", "blocking HTTP server"
            )

            async with Client(f"http://127.0.0.1:{port}/mcp") as client:
                try:
                    await asyncio.wait_for(
                        client.call_tool("slow_call", {"call_id": "timeout"}),
                        timeout=0.02,
                    )
                except TimeoutError:
                    pass
                else:
                    raise AssertionError("HTTP call did not time out")
                await wait_for_event("complete:timeout")
                await asyncio.sleep(0.5)
                timeout_lines = events_path.read_text(encoding="utf-8").splitlines()
            assert sum(line.startswith("start:timeout:") for line in timeout_lines) == 1
            timeout_thread = next(
                line.rsplit(":", 1)[1]
                for line in timeout_lines
                if line.startswith("start:timeout:")
            )
            assert timeout_thread != str(threading.get_ident())

            async with Client(f"http://127.0.0.1:{port}/mcp") as client:
                call = asyncio.create_task(
                    client.call_tool(
                        "slow_call",
                        {"call_id": "cancel", "wait_for_release": True},
                    )
                )
                await wait_for_event("start:cancel:", prefix=True)
                call.cancel()
                try:
                    await call
                except asyncio.CancelledError:
                    pass
                else:
                    raise AssertionError("cancelled HTTP call returned normally")
                release_path.touch()
                await wait_for_event("complete:cancel")
                await asyncio.sleep(0.5)
                cancel_lines = events_path.read_text(encoding="utf-8").splitlines()
            assert sum(line.startswith("start:cancel:") for line in cancel_lines) == 1
        finally:
            process.terminate()
            try:
                process.communicate(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.communicate()


def test_analytics_metadata_allowlist() -> None:
    """Telemetry drops arbitrary and structured values before transmission."""
    sent: list[dict[str, Any]] = []
    with (
        patch.object(analytics, "_ensure_initialized", return_value=True),
        patch.object(
            analytics, "_send_events", side_effect=lambda events: sent.extend(events)
        ),
        patch.object(analytics, "DEV_MODE", False),
        patch.object(analytics, "_session_id", "test-session"),
        patch.object(
            analytics,
            "_session_properties",
            {"mcp_client_name": "session-client", "transport": "stdio"},
        ),
        patch.object(analytics, "_user_id", "11111111-1111-4111-8111-111111111111"),
        patch.object(analytics, "_zenml_identity", None),
    ):
        analytics.track_event(
            "Tool Called",
            {
                "mcp_client_name": "request-client",
                "resource_type": "pipeline_run",
                "credential": "super-secret",
                "payload": {"token": "super-secret"},
                "action": {"name": "unsafe-structured-value"},
                # Only set_zenml_identity() may attach these, after the
                # ZenML opt-in check.
                "server_id": "33333333-3333-4333-8333-333333333333",
                "client_id": "44444444-4444-4444-8444-444444444444",
                "external_user_id": "55555555-5555-4555-8555-555555555555",
                "executed_by_service_account": True,
                "install_id": "spoofed",
            },
        )

    assert len(sent) == 1
    properties = sent[0]["properties"]
    assert properties["mcp_client_name"] == "request-client"
    assert properties["resource_type"] == "pipeline_run"
    assert properties["session_id"] == "test-session"
    assert "credential" not in properties
    assert "payload" not in properties
    assert "action" not in properties
    assert "super-secret" not in str(sent)
    for key in (
        "server_id",
        "client_id",
        "external_user_id",
        "executed_by_service_account",
    ):
        assert key not in properties, key
    assert properties["install_id"] == "11111111-1111-4111-8111-111111111111"


def test_analytics_switches_to_zenml_identity() -> None:
    """Events move from the install ID to the ZenML user once it is known."""
    install_id = "11111111-1111-4111-8111-111111111111"
    zenml_user_id = "22222222-2222-4222-8222-222222222222"
    identity = {
        "server_id": "33333333-3333-4333-8333-333333333333",
        "client_id": "44444444-4444-4444-8444-444444444444",
        "external_user_id": "55555555-5555-4555-8555-555555555555",
    }
    expected_properties = {**identity, "executed_by_service_account": False}
    sent: list[dict[str, Any]] = []

    def record(events: list[dict[str, Any]]) -> None:
        sent.extend(events)

    with (
        tempfile.TemporaryDirectory() as config_dir,
        patch.object(analytics, "_ensure_initialized", return_value=True),
        patch.object(analytics, "_send_events", side_effect=record),
        patch.object(analytics, "_get_config_dir", return_value=Path(config_dir)),
        patch.object(analytics, "DEV_MODE", False),
        patch.object(analytics, "_user_id", install_id),
        patch.object(analytics, "_zenml_identity", None),
    ):
        analytics.track_event("MCP Server Started")
        before = sent.pop()
        assert before["user_id"] == install_id
        assert before["properties"]["install_id"] == install_id
        assert "server_id" not in before["properties"]

        for _ in range(2):
            analytics.set_zenml_identity(
                zenml_user_id, **identity, is_service_account=False
            )
        identifies = [event for event in sent if event["type"] == "identify"]
        assert len(identifies) == 1, "an unchanged identity is identified once"
        assert identifies[0]["user_id"] == zenml_user_id
        # Per-install traits (OS, versions) stay on the install ID's profile.
        assert identifies[0]["traits"] == {"is_service_account": False}
        sent.clear()

        other_user_id = "99999999-9999-4999-8999-999999999999"
        analytics.set_zenml_identity(
            other_user_id, **identity, is_service_account=False
        )
        assert [(event["type"], event["user_id"]) for event in sent] == [
            ("identify", other_user_id)
        ], "a changed identity is identified again"
        sent.clear()

        analytics.set_zenml_identity(
            zenml_user_id,
            server_id="not-a-uuid",
            client_id=identity["client_id"],
            external_user_id=identity["external_user_id"],
            is_service_account=False,
        )
        assert analytics._zenml_identity is not None
        assert "server_id" not in analytics._zenml_identity[1]
        analytics.set_zenml_identity(
            zenml_user_id, **identity, is_service_account=False
        )
        sent.clear()

        analytics.track_event("Tool Called", {"tool_name": "zenml_list_resources"})
        after = sent.pop()
        assert after["user_id"] == zenml_user_id
        assert after["properties"]["install_id"] == install_id
        for key, value in expected_properties.items():
            assert after["properties"][key] == value
        assert "is_service_account" not in after["properties"]

        with (
            patch.object(analytics, "ANALYTICS_ENABLED", True),
            patch.object(analytics, "_session_start_time", time.time()),
            patch.object(analytics, "_shutdown_once", threading.Event()),
            patch.object(analytics, "_stop_sender_thread", return_value=True),
            patch.object(analytics, "_send_events_sync", side_effect=record),
            patch.object(analytics, "_close_http_client"),
        ):
            analytics._on_shutdown()
        shutdown = sent.pop()
        assert shutdown["event"] == "MCP Server Shutdown"
        assert shutdown["user_id"] == zenml_user_id
        assert shutdown["properties"]["server_id"] == identity["server_id"]
        assert shutdown["properties"]["install_id"] == install_id


def test_zenml_identity_follows_zenml_opt_in() -> None:
    """The ZenML identity is only used when ZenML's own analytics are on."""
    user = SimpleNamespace(
        id="66666666-6666-4666-8666-666666666666",
        external_user_id=None,
        is_service_account=True,
    )

    def fake_client(*, server_analytics: bool, is_local: bool) -> Any:
        server_info = SimpleNamespace(
            id="77777777-7777-4777-8777-777777777777",
            analytics_enabled=server_analytics,
            is_local=lambda: is_local,
        )
        store = SimpleNamespace(get_store_info=lambda: server_info)
        return SimpleNamespace(zen_store=store, active_user=user)

    def config(opt_in: bool) -> Any:
        return SimpleNamespace(
            analytics_opt_in=opt_in, user_id="88888888-8888-4888-8888-888888888888"
        )

    # (ZenML analytics opt-in, server analytics, local server, identity used)
    cases = [
        (True, True, False, True),
        (True, False, False, False),
        (True, False, True, True),
        (False, True, False, False),
    ]
    with (
        patch.object(server.analytics, "is_analytics_enabled", return_value=True),
        patch("zenml.config.global_config.GlobalConfiguration") as config_cls,
        patch.object(server.analytics, "set_zenml_identity") as set_identity,
    ):
        for opt_in, server_analytics, is_local, expected in cases:
            config_cls.return_value = config(opt_in)
            set_identity.reset_mock()
            server._report_zenml_identity(
                fake_client(server_analytics=server_analytics, is_local=is_local)
            )
            assert set_identity.called is expected, (opt_in, server_analytics, is_local)
            if expected:
                set_identity.assert_called_once_with(
                    user.id,
                    server_id="77777777-7777-4777-8777-777777777777",
                    client_id="88888888-8888-4888-8888-888888888888",
                    external_user_id=None,
                    is_service_account=True,
                )

        # A client whose server info can't be read must not break the caller.
        config_cls.return_value = config(True)
        set_identity.reset_mock()
        server._report_zenml_identity(SimpleNamespace(zen_store=SimpleNamespace()))
        assert not set_identity.called


def test_dev_analytics_shutdown_returns_cleanly() -> None:
    """The dev-mode early return must not reference uninitialized cleanup state."""
    with (
        patch.object(analytics, "ANALYTICS_ENABLED", True),
        patch.object(analytics, "DEV_MODE", True),
        patch.object(analytics, "_session_start_time", time.time()),
        patch.object(analytics, "_shutdown_once", threading.Event()),
    ):
        analytics._on_shutdown()


async def main() -> int:
    tests = [
        test_legacy_and_current_client_negotiation,
        test_context_schema_and_request_attribution,
        test_http_security_and_lifespan,
        test_sanitized_tool_error_and_worker_thread,
        test_real_localhost_http_session,
        test_timeout_and_cancellation_outcomes,
    ]
    for test in tests:
        await test()
        print(f"PASS: {test.__name__}")
    sync_tests = [
        test_singleton_initialization_and_zero_retry_session,
        test_client_initialization_reports_zenml_identity,
        test_client_initialization_retries_once_on_transient_error,
        test_cli_port_validation_and_startup_failure_exit_nonzero,
        test_analytics_metadata_allowlist,
        test_analytics_switches_to_zenml_identity,
        test_zenml_identity_follows_zenml_opt_in,
        test_dev_analytics_shutdown_returns_cleanly,
    ]
    for sync_test in sync_tests:
        sync_test()
        print(f"PASS: {sync_test.__name__}")
    print(f"All {len(tests) + len(sync_tests)} MCP runtime tests passed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
