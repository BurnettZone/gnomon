"""Team Room S1a fix round 3: the app's lifespan runs ONCE per process (delta Diamond P1-3).

REAL uvicorn Servers with the REAL app, in a scratch child process (scratch HOME, scratch hub port, scratch 127.0.0.1 ports): the
loopback listener plus the LAN listener (the real LanListener with fake interface facts and a bind onto a second loopback port).
The instrument is a counter around ``controller.start_hub`` (each real lifespan body entry calls it once), not a log grep.

  fixed      : LAN Config lifespan="off", guard on     -> 1 start after start, 1 after a re-bind, hub answers throughout
  control A  : LAN Config lifespan="auto", guard OFF   -> 2 starts (the defect, visible to the instrument), 3 after a re-bind
  control B  : LAN Config lifespan="auto", guard on    -> the guard refuses the second entry: still 1 (belt and braces)
Direct guard tests: a second concurrent entry is refused with one loud line and starts nothing; sequential entries are allowed.
"""
import asyncio
import json
import os
import socket
import subprocess
import sys

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
DRIVER = os.path.join(HERE, "s1a_fix3_lifespan_driver.py")


def _free():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _run(tmp_path, lan_lifespan, guard):
    home = tmp_path / "home"
    home.mkdir()
    ports = [_free(), _free(), _free()]
    env = {k: v for k, v in os.environ.items() if not k.startswith(("GNOMON_WEB_", "GNOMON_HUB_", "GNOMON_RUN"))}
    env.update(HOME=str(home), GNOMON_HUB_MCP_PORT=str(ports[2]), PYTEST_CURRENT_TEST="s1a-fix3-lifespan")
    p = subprocess.run([sys.executable, DRIVER, ROOT, str(ports[0]), str(ports[1]), str(ports[2]), lan_lifespan, guard], cwd=ROOT,
                       env=env, capture_output=True, text=True, timeout=120, stdin=subprocess.DEVNULL)
    lines = [ln for ln in p.stdout.splitlines() if ln.startswith("RESULT ")]
    assert lines, f"no RESULT (rc={p.returncode}): {p.stdout[-1500:]} {p.stderr[-1500:]}"
    return json.loads(lines[-1][7:]), p.stdout


def test_lifespan_runs_once_with_lan_lifespan_off_and_across_a_rebind(tmp_path):
    r, _ = _run(tmp_path, "off", "on")
    assert r["after_start"]["lan_restarts"] == 1
    assert r["after_start"]["start_hub"] == 1 and r["after_start"]["hub"] and r["after_start"]["web"]
    assert r["after_rebind"]["lan_restarts"] == 2          # the LAN server really was re-bound
    assert r["after_rebind"]["start_hub"] == 1 and r["after_rebind"]["stop_hub"] == 0
    assert r["after_rebind"]["hub"] and r["after_rebind"]["web"]
    assert r["after_shutdown"] == {"start_hub": 1, "stop_hub": 1, "hub_bind": 1, "hub_unbind": 1}


def test_positive_control_lan_lifespan_auto_without_guard_counts_two(tmp_path):
    """The instrument CAN see the defect: LAN lifespan left at auto and the guard removed -> 2 starts at start, a 3rd after a re-bind."""
    r, _ = _run(tmp_path, "auto", "off")
    assert r["after_start"]["start_hub"] == 2
    assert r["after_rebind"]["start_hub"] == 3 and r["after_rebind"]["stop_hub"] >= 1
    # what the second start does to the fixed hub port: start_hub is idempotent, so the DOUBLE start binds nothing twice (no port-in-use);
    # the harm is the re-bind: the LAN server's shutdown stops the hub and the new LAN server's startup binds it again (state reset)
    assert r["after_start"]["hub_bind"] == 1 and r["after_start"]["hub_unbind"] == 0
    assert r["after_rebind"]["hub_unbind"] >= 1 and r["after_rebind"]["hub_bind"] >= 2


def test_guard_alone_refuses_the_second_entry_when_lan_lifespan_is_auto(tmp_path):
    r, out = _run(tmp_path, "auto", "on")
    assert r["after_start"]["start_hub"] == 1 and r["after_rebind"]["start_hub"] == 1
    assert out.count("[gm-web] lifespan entered twice: refused") >= 1
    assert r["after_rebind"]["hub"] and r["after_rebind"]["web"]


def test_guard_direct_second_concurrent_entry_refused_then_sequential_allowed(capsys, monkeypatch):
    import backend.server as srv
    starts = []
    monkeypatch.setattr(srv, "_lifespan_held", False)
    base = srv._lifespan_starts

    from contextlib import asynccontextmanager

    @asynccontextmanager
    async def fake_body(app):
        starts.append(1)
        yield

    monkeypatch.setattr(srv, "_lifespan_body", fake_body)

    async def go():
        async with srv.lifespan(srv.app):
            async with srv.lifespan(srv.app):      # second, while the first is held
                pass
            assert srv._lifespan_held is True      # the refused entry did not release the owner's hold
        assert srv._lifespan_held is False
        async with srv.lifespan(srv.app):          # sequential re-entry is a new process-life (tests, restarts in-process)
            pass

    asyncio.run(go())
    assert len(starts) == 2 and srv._lifespan_starts == base + 2
    assert capsys.readouterr().out.count("[gm-web] lifespan entered twice: refused") == 1


def test_guard_control_removed_counter_reaches_two(monkeypatch):
    import backend.server as srv
    from contextlib import asynccontextmanager
    starts = []

    @asynccontextmanager
    async def fake_body(app):
        starts.append(1)
        yield

    async def go():
        async with fake_body(srv.app):
            async with fake_body(srv.app):
                pass

    asyncio.run(go())
    assert len(starts) == 2
