#!/usr/bin/env python3
"""Tests for transport selection: stdio stays the default, HTTP is opt-in.

The server used to be stdio-only, hard-wired to ``mcp.run()``. These tests pin
the argument parsing, the ``FastMCP.run()`` call the CLI produces for each
transport, and - for the HTTP case - that a real server started from the CLI
serves the tool surface over the wire.
"""

import asyncio
import os
import socket
import subprocess
import sys
import tempfile
import shutil
import time
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import main


@pytest.fixture
def allowed_dir():
    path = tempfile.mkdtemp()
    try:
        yield path
    finally:
        shutil.rmtree(path, ignore_errors=True)


def _free_port() -> int:
    """Bind an ephemeral port and hand the number back to the caller."""
    sock = socket.socket()
    try:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]
    finally:
        sock.close()


class TestTransportArguments:
    def test_stdio_is_the_default(self, allowed_dir):
        args = main.parse_args(["-d", allowed_dir])
        assert args.transport == "stdio"
        # stdio passes no transport arguments to FastMCP.run() at all.
        assert main.transport_kwargs(args) == {}

    def test_http_transport_takes_host_port_and_path(self, allowed_dir):
        args = main.parse_args(
            ["-d", allowed_dir, "--transport", "streamable-http",
             "--host", "127.0.0.1", "--port", "9100", "--path", "/files/"]
        )
        assert main.transport_kwargs(args) == {
            "transport": "streamable-http",
            "host": "127.0.0.1",
            "port": 9100,
            "path": "/files/",
        }

    def test_http_defaults_are_loopback(self, allowed_dir):
        args = main.parse_args(["-d", allowed_dir, "--transport", "streamable-http"])
        kwargs = main.transport_kwargs(args)
        assert kwargs["host"] == "127.0.0.1"
        assert kwargs["port"] == 8000
        assert kwargs["path"] == "/mcp/"

    def test_http_flags_are_ignored_under_stdio(self, allowed_dir):
        args = main.parse_args(
            ["-d", allowed_dir, "--host", "0.0.0.0", "--port", "9100"]
        )
        assert main.transport_kwargs(args) == {}

    def test_unknown_transport_is_rejected(self, allowed_dir):
        with pytest.raises(SystemExit):
            main.parse_args(["-d", allowed_dir, "--transport", "websocket"])

    @pytest.mark.parametrize("port", ["0", "65536", "-1", "http"])
    def test_invalid_port_is_rejected(self, allowed_dir, port):
        with pytest.raises(SystemExit):
            main.parse_args(["-d", allowed_dir, "--port", port])


class TestMainDispatchesTransport:
    def _run_main(self, monkeypatch, argv):
        calls = {}

        def fake_run(**kwargs):
            calls.update(kwargs)

        logger = SimpleNamespace(
            info=MagicMock(), warning=MagicMock(), debug=MagicMock(), error=MagicMock()
        )
        monkeypatch.setattr(main.mcp, "run", fake_run)
        monkeypatch.setattr(main, "setup_logging", lambda *a, **k: logger)
        main.main(argv)
        return calls, logger

    def test_main_runs_stdio_by_default(self, allowed_dir, monkeypatch):
        calls, _ = self._run_main(monkeypatch, ["-d", allowed_dir])
        assert calls == {}

    def test_main_passes_http_transport_to_fastmcp(self, allowed_dir, monkeypatch):
        calls, logger = self._run_main(
            monkeypatch,
            ["-d", allowed_dir, "--transport", "streamable-http",
             "--host", "127.0.0.1", "--port", "9100"],
        )
        assert calls == {
            "transport": "streamable-http",
            "host": "127.0.0.1",
            "port": 9100,
            "path": "/mcp/",
        }
        assert any("9100" in str(c) for c in logger.info.call_args_list)
        # Loopback binding is the supported, unauthenticated-safe case.
        logger.warning.assert_not_called()

    def test_non_loopback_host_logs_exposure_warning(self, allowed_dir, monkeypatch):
        _, logger = self._run_main(
            monkeypatch,
            ["-d", allowed_dir, "--transport", "streamable-http", "--host", "0.0.0.0"],
        )
        logger.warning.assert_called_once()
        assert "unauthenticated" in logger.warning.call_args[0][0]


class TestHttpTransportServesTools:
    """Start the CLI for real and speak MCP to it over HTTP."""

    def _start(self, allowed_dir):
        port = _free_port()
        proc = subprocess.Popen(
            [sys.executable, os.path.join(os.path.dirname(os.path.dirname(
                os.path.abspath(__file__))), "main.py"),
             "-d", allowed_dir, "--transport", "streamable-http",
             "--host", "127.0.0.1", "--port", str(port), "--log-level", "WARNING"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
        )
        deadline = time.time() + 30
        while time.time() < deadline:
            if proc.poll() is not None:
                raise AssertionError(
                    f"server exited early: {proc.stderr.read().decode(errors='replace')}"
                )
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=0.25):
                    return proc, f"http://127.0.0.1:{port}/mcp/"
            except OSError:
                time.sleep(0.1)
        proc.kill()
        raise AssertionError(f"server did not listen on port {port}")

    def test_tools_are_reachable_over_http(self, allowed_dir):
        target = os.path.join(allowed_dir, "over-http.txt")
        with open(target, "w", encoding="utf-8") as handle:
            handle.write("served over streamable-http\n")

        proc, url = self._start(allowed_dir)
        try:
            from fastmcp import Client

            async def exercise():
                async with Client(url) as client:
                    tools = {tool.name for tool in await client.list_tools()}
                    result = await client.call_tool("read_file", {"path": target})
                    # fastmcp 2.x returns the content blocks directly, 4.x
                    # wraps them in a CallToolResult.
                    blocks = getattr(result, "content", result)
                    return tools, "".join(
                        getattr(block, "text", "") or "" for block in blocks
                    )

            tools, text = asyncio.run(exercise())
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()

        assert {
            "read_file", "read_multiple_files", "write_file", "edit_file",
            "create_directory", "list_directory", "directory_tree", "move_file",
            "search_files", "get_file_info", "list_allowed_directories",
        } <= tools
        assert "served over streamable-http" in text
