"""An isolated process can exercise the actual restart without touching the test host."""

import os
from pathlib import Path
import subprocess
import sys
from unittest.mock import Mock

from src.cad_tools import utility_tools


def test_restart_acknowledges_first_and_exits_its_own_disposable_server(tmp_path):
    probe = r"""
import asyncio
import runpy
import sys

# A fresh interpreter doesn't inherit pytest's COM stubs on hosts without pywin32.
runpy.run_path(sys.argv[1])

from mcp import Client
from src import server

async def check():
    async with Client(server.mcp, mode="2026-07-28", raise_exceptions=True) as client:
        response = await client.call_tool("restart_mcp", {"delay_seconds":0.5,"exit_code":27})
        if response.is_error or "MCP restart requested" not in response.content[0].text:
            raise RuntimeError(response.content)
        print("acknowledged", flush=True)
        await asyncio.sleep(7)
        raise RuntimeError("The disposable server did not exit.")

asyncio.run(check())
"""
    env = {k: v for k, v in os.environ.items() if not k.startswith("CAD_MCP_")}
    env.update(
        CAD_MCP_TOOL_PROFILE="full",
        CAD_MCP_WORKSPACE_ROOT=str(tmp_path),
        CAD_MCP_LOG_PATH=str(tmp_path / "local.log"),
        PYTHONPATH=str(Path(__file__).resolve().parents[1]),
        PYTHONUTF8="1",
    )
    conftest = Path(__file__).resolve().with_name("conftest.py")
    completed = subprocess.run(
        [sys.executable, "-c", probe, str(conftest)],
        env=env,
        cwd=tmp_path,
        capture_output=True,
        timeout=45,
        check=False,
    )
    assert completed.returncode == 27, completed.stderr
    assert b"acknowledged" in completed.stdout


def test_restart_invalid_or_unbounded_delay(monkeypatch):
    schedule = Mock()
    monkeypatch.setattr(utility_tools, "_schedule_process_exit", schedule)
    assert not utility_tools.restart_mcp(float("nan")).ok
    assert not utility_tools.restart_mcp(exit_code=2**31).ok
    schedule.assert_not_called()
    utility_tools.restart_mcp(1000, 0)
    schedule.assert_called_once_with(60.0, 0)
