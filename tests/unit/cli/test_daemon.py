"""Unit tests for the headless daemon control plane.

Runs against a real DaemonServer with a fake run executor: no engine,
no native extension, no API keys. Covers the B6 error-category regression,
lockfile security, WebSocket auth, idempotency, and projection parity.
"""

from __future__ import annotations

import asyncio
import json
import os
import stat
from dataclasses import replace

import pytest
import pytest_asyncio
import websockets
from codeguardian.cli.daemon import DaemonConfig, DaemonServer, read_daemon_lockfile
from codeguardian.cli.rpc import serialize_domain_error
from codeguardian.core.errors import CodeGuardianError, ErrorCode


async def _fake_executor(*, session, daemon):
    running = replace(session.projection, seq=session.projection.seq + 1)
    await daemon.publish_projection_update(running)
    done = replace(running, seq=running.seq + 1, status="completed", active_slot=None)
    await daemon.publish_projection_update(done)


@pytest_asyncio.fixture
async def daemon(tmp_path, monkeypatch):
    monkeypatch.setenv("CODEGUARDIAN_HOME", str(tmp_path))
    config = DaemonConfig(
        host="127.0.0.1",
        port=0,
        lockfile_path=tmp_path / "daemon.json",
        db_path=tmp_path / "codeguardian.db",
    )
    server = DaemonServer(config, run_executor=_fake_executor)
    await server.start()
    try:
        yield server
    finally:
        await server.stop()


async def _call(daemon, method, params, req_id=1):
    url = f"{daemon.ws_url}?token={daemon.token}"
    async with websockets.connect(url) as ws:
        await ws.send(
            json.dumps(
                {"jsonrpc": "2.0", "id": req_id, "method": method, "params": params}
            )
        )
        while True:
            msg = json.loads(await asyncio.wait_for(ws.recv(), timeout=10))
            if msg.get("id") == req_id:
                return msg


def _start_params(tmp_path, key):
    return {
        "repo": str(tmp_path),
        "target": "t.py",
        "directive": "probe",
        "idempotency_key": key,
    }


def test_domain_error_category_comes_from_instance():
    """B6 regression: category must come from the exception, not the enum."""
    err = CodeGuardianError(ErrorCode.FILE_NOT_FOUND, "missing")
    data = serialize_domain_error(err)["data"]
    assert data["error_code"] == "FILE_NOT_FOUND"
    assert data["category"] == "user"
    assert data["suggested_action"]


@pytest.mark.asyncio
async def test_lockfile_roundtrip_and_permissions(daemon):
    info = read_daemon_lockfile(daemon.lockfile_path)
    assert info is not None
    assert info.pid == os.getpid()
    assert info.token == daemon.token
    assert stat.S_IMODE(daemon.lockfile_path.stat().st_mode) == 0o600


@pytest.mark.asyncio
async def test_ping_roundtrip(daemon):
    reply = await _call(daemon, "daemon.ping", {})
    assert reply["result"]["status"] == "ok"
    assert reply["result"]["pid"] == os.getpid()


@pytest.mark.asyncio
async def test_upgrade_rejects_missing_token_and_foreign_origin(daemon):
    async def probe(extra: str) -> bytes:
        reader, writer = await asyncio.open_connection("127.0.0.1", daemon.port)
        request = (
            "GET /rpc HTTP/1.1\r\nHost: 127.0.0.1\r\n"
            "Upgrade: websocket\r\nConnection: Upgrade\r\n"
            "Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\n"
            "Sec-WebSocket-Version: 13\r\n" + extra + "\r\n"
        )
        writer.write(request.encode("ascii"))
        await writer.drain()
        data = await asyncio.wait_for(reader.read(256), timeout=5)
        writer.close()
        return data

    assert b"401" in await probe("")
    assert b"403" in await probe("Origin: https://evil.example\r\n")


@pytest.mark.asyncio
async def test_run_start_idempotency_replay_and_conflict(daemon, tmp_path):
    params = _start_params(tmp_path, "key-1")
    first = await _call(daemon, "run.start", params, 1)
    run_id = first["result"]["run_id"]
    assert first["result"]["replayed"] is False

    replay = await _call(daemon, "run.start", params, 2)
    assert replay["result"]["replayed"] is True
    assert replay["result"]["run_id"] == run_id

    conflict = dict(params, directive="different")
    reply = await _call(daemon, "run.start", conflict, 3)
    assert reply["error"]["code"] == -32002


@pytest.mark.asyncio
async def test_run_start_missing_target_is_invalid_params(daemon):
    reply = await _call(
        daemon,
        "run.start",
        {"repo": "r", "directive": "d", "idempotency_key": "k"},
    )
    assert reply["error"]["code"] == -32602


@pytest.mark.asyncio
async def test_projection_parity_after_completion(daemon, tmp_path):
    reply = await _call(daemon, "run.start", _start_params(tmp_path, "key-2"))
    run_id = reply["result"]["run_id"]
    status = ""
    for _ in range(40):
        proj = await _call(daemon, "run.projection", {"run_id": run_id}, 5)
        status = proj["result"]["projection"]["status"]
        if status == "completed":
            break
        await asyncio.sleep(0.05)
    assert status == "completed"


@pytest.mark.asyncio
async def test_second_daemon_refuses_live_lockfile(tmp_path, monkeypatch):
    """Single-writer guard: a live owner's lockfile blocks a second daemon."""
    monkeypatch.setenv("CODEGUARDIAN_HOME", str(tmp_path))
    lockfile = tmp_path / "daemon.json"
    # The owner must be a *different* live process. The guard deliberately
    # lets a daemon rewrite its own lockfile, so os.getpid() would not trip
    # it. The parent process is alive for the whole test and is never this
    # process.
    lockfile.write_text(
        json.dumps(
            {
                "pid": os.getppid(),
                "host": "127.0.0.1",
                "port": 48910,
                "ws_url": "ws://127.0.0.1:48910/rpc",
                "token": "owner-token",
                "started_at": "2026-12-04T00:00:00Z",
                "version": "1.0.0",
            }
        ),
        encoding="utf-8",
    )
    config = DaemonConfig(
        host="127.0.0.1",
        port=0,
        lockfile_path=lockfile,
        db_path=tmp_path / "second.db",
    )
    server = DaemonServer(config, run_executor=_fake_executor)
    with pytest.raises(CodeGuardianError) as exc_info:
        await server.start()
    assert exc_info.value.code is ErrorCode.SYS_INVARIANT_VIOLATED
    assert server._store is None


def test_ephemeral_fallback_is_opt_in():
    """Production default must not silently hop ports on a bind conflict."""
    assert DaemonConfig().fallback_to_ephemeral is False
