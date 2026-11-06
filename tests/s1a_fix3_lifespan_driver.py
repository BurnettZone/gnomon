"""Helper (NOT a test) for tests/test_team_room_s1a_fix3_lifespan.py. Run as a SCRATCH process (isolated HOME and hub port come from
the caller's env): REAL uvicorn Servers with the REAL app -- the loopback listener on one 127.0.0.1 port plus the LAN listener
(the real LanListener, fake interface facts, a bind that lands on a second 127.0.0.1 port). Prints one JSON line.

argv: TREE MAINPORT LANPORT HUBPORT LAN_LIFESPAN(off|auto) GUARD(on|off)
Counters: ``start_hub`` is wrapped with a counter (every real lifespan body entry calls it once); ``stop_hub`` likewise; and the hub's
real bind/unbind (``hub_bind``/``hub_unbind``).
"""
import asyncio
import json
import socket
import sys
import urllib.request

TREE, MAINPORT, LANPORT, HUB, LAN_LIFESPAN, GUARD = sys.argv[1], int(sys.argv[2]), int(sys.argv[3]), int(sys.argv[4]), sys.argv[5], sys.argv[6]
sys.path[:0] = [TREE, TREE + "/web"]
import uvicorn  # noqa: E402
import backend.server as srv  # noqa: E402
from gnomon import netaccess as na  # noqa: E402

counts = {"start_hub": 0, "stop_hub": 0}
_sh, _xh = srv.controller.start_hub, srv.controller.stop_hub


def _start_hub(*a, **k):
    counts["start_hub"] += 1
    return _sh(*a, **k)


def _stop_hub(*a, **k):
    counts["stop_hub"] += 1
    return _xh(*a, **k)


srv.controller.start_hub, srv.controller.stop_hub = _start_hub, _stop_hub
# the hub's REAL bind / unbind (start_hub is idempotent: a second call while started never reaches these)
counts["hub_bind"] = counts["hub_unbind"] = 0
_hs, _hx = srv.controller._hub.start, srv.controller._hub.stop


def _hub_bind(*a, **k):
    counts["hub_bind"] += 1
    return _hs(*a, **k)


def _hub_unbind(*a, **k):
    counts["hub_unbind"] += 1
    return _hx(*a, **k)


srv.controller._hub.start, srv.controller._hub.stop = _hub_bind, _hub_unbind
if GUARD == "off":   # control: the once-per-process guard removed (the body runs on every entry)
    srv.app.router.lifespan_context = srv._lifespan_body

if LAN_LIFESPAN == "auto":   # control: the LAN Config left at lifespan="auto" (the defect as the Diamond measured it)
    def _make(app, address, port):
        class _S(uvicorn.Server):
            import contextlib

            @contextlib.contextmanager
            def capture_signals(self):
                yield
        return _S(na.web_config(app, address, port, log_level="warning", lifespan="auto"))
else:
    _make = na._make_uvicorn

facts = na.SystemFacts(interfaces={"lo0": ["127.0.0.1"], "en0": ["192.168.1.50"]}, default_interface="en0",
                       hardware_ports=frozenset({"en0"}), hostname="testhost.example")


def bind(addr, port):
    s = socket.socket()
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    s.bind(("127.0.0.1", LANPORT))
    s.listen()
    s.setblocking(False)
    return s


def hub_ok():
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "nope"}).encode()
    req = urllib.request.Request(f"http://127.0.0.1:{HUB}/mcp", data=body, headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=3) as r:
            return r.status == 200
    except Exception:
        return False


def web_ok():
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{MAINPORT}/api/health", timeout=3) as r:
            return r.status == 200
    except Exception:
        return False


async def go():
    out = {}
    lan = na.LanListener(srv.app, MAINPORT, {"GNOMON_WEB_LAN_INTERFACE": "en0"}, facts_fn=lambda: facts, bind=bind,
                         make_server=_make, interval=3600)
    main_server = uvicorn.Server(na.web_config(srv.app, "127.0.0.1", MAINPORT))
    runner = asyncio.ensure_future(lan.run())

    async def scenario():
        loop = asyncio.get_running_loop()
        await asyncio.sleep(6)
        out["after_start"] = dict(counts, hub=await loop.run_in_executor(None, hub_ok), web=await loop.run_in_executor(None, web_ok),
                                  lan_restarts=lan.restarts)
        facts.interfaces["en0"] = ["192.168.1.51"]
        await lan.tick()
        await asyncio.sleep(3)
        out["after_rebind"] = dict(counts, hub=await loop.run_in_executor(None, hub_ok), web=await loop.run_in_executor(None, web_ok),
                                   lan_restarts=lan.restarts)
        main_server.should_exit = True

    task = asyncio.ensure_future(scenario())
    try:
        await main_server.serve()
    finally:
        runner.cancel()
        await lan.stop()
        await asyncio.gather(task, return_exceptions=True)
    out["after_shutdown"] = dict(counts)
    print("RESULT " + json.dumps(out), flush=True)


asyncio.run(go())
