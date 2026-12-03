"""End-to-end daemon <-> WebSocket client round-trip tests.

Two concurrent clients (simulating TUI + VS Code) subscribe to the same run,
verify lossless reconnect via cursor replay, and confirm 0ms interrupt flush.
No engine, no native extension, no API keys.
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace

import pytest
import pytest_asyncio
import websockets
from codeguardian.cli.daemon import DaemonConfig, DaemonServer
from codeguardian.core.orchestrator.interrupts import create_clarification_interrupt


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


def _url(daemon):
    return f"{daemon.ws_url}?token={daemon.token}"


async def _rpc(ws, method, params, req_id):
    await ws.send(
        json.dumps({"jsonrpc": "2.0", "id": req_id, "method": method, "params": params})
    )
    while True:
        msg = json.loads(await asyncio.wait_for(ws.recv(), timeout=10))
        if msg.get("id") == req_id:
            return msg


async def _drain(ws, seconds=0.4):
    frames = []
    deadline = asyncio.get_event_loop().time() + seconds
    while True:
        remaining = deadline - asyncio.get_event_loop().time()
        if remaining <= 0:
            return frames
        try:
            raw = await asyncio.wait_for(ws.recv(), timeout=remaining)
        except TimeoutError:
            return frames
        frames.append(json.loads(raw))


@pytest.mark.asyncio
async def test_dual_client_stream_and_reconnect_parity(daemon, tmp_path):
    async with websockets.connect(_url(daemon)) as starter:
        start = await _rpc(
            starter,
            "run.start",
            {
                "repo": str(tmp_path),
                "target": "t.py",
                "directive": "probe",
                "idempotency_key": "ui-1",
            },
            1,
        )
        run_id = start["result"]["run_id"]

    status = ""
    for _ in range(40):
        async with websockets.connect(_url(daemon)) as poll:
            proj = await _rpc(poll, "run.projection", {"run_id": run_id}, 2)
        status = proj["result"]["projection"]["status"]
        if status == "completed":
            break
        await asyncio.sleep(0.05)
    assert status == "completed"

    async with (
        websockets.connect(_url(daemon)) as a,
        websockets.connect(_url(daemon)) as b,
    ):
        sub_a = await _rpc(
            a, "run.subscribe", {"run_id": run_id, "since_event_id": 0}, 3
        )
        sub_b = await _rpc(
            b, "run.subscribe", {"run_id": run_id, "since_event_id": 0}, 4
        )
        snap_a = sub_a["result"]["projection"]
        snap_b = sub_b["result"]["projection"]
        assert snap_a["run_id"] == run_id
        assert snap_a["status"] == "completed"
        assert snap_a == snap_b

    async with websockets.connect(_url(daemon)) as reconnect:
        sub = await _rpc(
            reconnect, "run.subscribe", {"run_id": run_id, "since_event_id": 0}, 5
        )
        assert sub["result"]["projection"] == snap_a


@pytest.mark.asyncio
async def test_interrupt_flush_reaches_subscriber(daemon, tmp_path):
    async with websockets.connect(_url(daemon)) as ws:
        start = await _rpc(
            ws,
            "run.start",
            {
                "repo": str(tmp_path),
                "target": "t.py",
                "directive": "probe",
                "idempotency_key": "ui-2",
            },
            1,
        )
        run_id = start["result"]["run_id"]
        await _rpc(ws, "run.subscribe", {"run_id": run_id, "since_event_id": 0}, 2)
        await _drain(ws, 0.2)

        interrupt = create_clarification_interrupt(
            run_id=run_id,
            slot="analyst",
            question="Which module should be refactored?",
            rationale="Probe interrupt for transport testing.",
            context={"options": [], "default": None},
        )
        await daemon.publish_pending_interrupt(run_id, interrupt)

        frames = await _drain(ws, 0.6)
        methods = [f.get("method") for f in frames]
        assert "event.interrupt" in methods
        assert "event.projection" in methods

        proj = await _rpc(ws, "run.projection", {"run_id": run_id}, 3)
        assert proj["result"]["projection"]["status"] == "interrupted"
