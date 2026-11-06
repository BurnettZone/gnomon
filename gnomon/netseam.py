"""Team Room S1a, lane A2: the shared request checks (spec 5.6, 5.7), joined to lane A1's listeners and host set.

ONE host set (integration ruling 1, 2026-10-29): ``gnomon.netaccess.accepted_hosts`` / ``host_accepted`` is the only place the
accepted Host values are computed. This module CALLS it (``host_ok`` -> ``netaccess.host_accepted``; ``accepted_host_headers`` ->
``netaccess.accepted_hosts``; ``network_enabled`` -> "the network listener is up"). It keeps no host set of its own, so the old
``set_network_hosts`` / ``clear_network`` feed functions are gone: a second store could drift from A1's. Tests put the network on
by setting ``netaccess.STATE`` (see ``tests/team_room_s1a_a2_support.network_on``).

The listener of a request: each listener's ASGI wrapper may put ``scope["gnomon.listener"] = "loopback" | "lan"``. If it does not,
the listener is derived from ``scope["server"]`` (the socket's own local address, which uvicorn fills in): a loopback IP is
``loopback``, any other IP is ``lan``, ``localhost`` is ``loopback``, anything else is ``unknown`` (never under uvicorn).

With NO network listener (the default, and every fresh install) the accepted Host set is the three loopback names. The
cross-site checks (a present foreign Origin, a Sec-Fetch-Site other than same-origin or none) on the formerly unguarded
state-changing routes are UNCONDITIONAL (ruling 2): a hostile page in the operator's own browser can post to 127.0.0.1:8770, so
they do not wait for a listener. A MISSING Origin is still accepted there (curl, the mail-verb broker, local tools).

Pure functions: they take a Starlette ``Request`` and return None (pass) or a refusal sentence; the server raises the 403/415.
"""
from __future__ import annotations

import ipaddress
import re
from typing import Optional

from gnomon import netaccess

LISTENER_SCOPE_KEY = "gnomon.listener"
_LISTENERS = ("loopback", "lan")


def network_enabled() -> bool:
    """True while lane A1's network listener is up (A1 owns the state; this reads it)."""
    return netaccess.STATE.get().listening


def accepted_host_headers(port) -> frozenset:
    """Every Host header value accepted on ``port`` right now: lane A1's one set."""
    return netaccess.accepted_hosts(int(port))


def host_ok(request) -> bool:
    """The Host check every loopback-only route used (``_apps_host_ok``), now over lane A1's one accepted set."""
    server = request.scope.get("server")
    if not server or len(server) < 2:
        return False
    return netaccess.host_accepted(request.headers.get("host", ""), int(server[1]))


def listener_of(request) -> str:
    """Which listener served this request: ``loopback`` or ``lan`` (``unknown`` only if the scope names no usable server address)."""
    scope = request.scope
    marked = scope.get(LISTENER_SCOPE_KEY)
    if marked in _LISTENERS:
        return marked
    server = scope.get("server")
    host = server[0] if server and len(server) >= 1 else None
    if not isinstance(host, str) or not host:
        return "unknown"
    if host.lower() == "localhost":
        return "loopback"
    try:
        return "loopback" if ipaddress.ip_address(host.split("%")[0]).is_loopback else "lan"
    except ValueError:
        return "unknown"


_ADDR_SAFE = re.compile(r"^[0-9A-Fa-f:.%a-z]{1,64}$")


def client_address(request) -> str:
    """The peer address of the connection (text, bounded, one token), or ``unknown``. Both web servers run with
    ``proxy_headers=False`` (``netaccess.web_config``), so X-Forwarded-For cannot set it; the record is traceability, not a gate (spec 5.7 C1)."""
    client = request.scope.get("client")
    host = client[0] if client and len(client) >= 1 else None
    if isinstance(host, str) and _ADDR_SAFE.match(host):
        return host
    return "unknown"


def origin_suffix(client_address_text: str, listener: str) -> str:
    """C1 (Team Room S1a): where a DSD save came from, appended to the one-line submit-evidence: the client address of the
    connection and the listener that served it (``loopback`` or ``lan``). Traceability, not a gate. Values are cleaned to one short
    token each, so the line keeps no brackets and no newlines. (Lives here, not in ``gnomon/dsd/submit_proof.py``: that file is the
    byte-identical-to-live security-closure file the cut-over exemptions and parity pins name; it stays untouched.)"""
    def tok(v) -> str:
        v = re.sub(r"[^0-9A-Za-z:.%_-]", "", str(v or ""))[:64]
        return v or "unknown"
    return f"; client-address={tok(client_address_text)}; listener={tok(listener)}"


MULTI_ORIGIN_REFUSAL = "refused: a request may carry only one Origin header"


def multiple_origins(request) -> bool:
    """P3-1 (Diamond b9061ff): more than one ``Origin`` header is never a browser's request. The checks read the FIRST one only, so a
    second (``Origin: http://same`` then ``Origin: http://evil``) must not be read around: such a request is refused."""
    try:
        return len(request.headers.getlist("origin")) > 1
    except AttributeError:      # a plain mapping (tests) cannot hold duplicates
        return False


def _origin_refusal(request, *, require_origin: bool) -> Optional[str]:
    if multiple_origins(request):
        return MULTI_ORIGIN_REFUSAL
    host = request.headers.get("host", "")
    origin = request.headers.get("origin")
    if origin is None:
        if require_origin:
            return "refused: this route needs a same-origin Origin header"
    elif origin != "http://" + host:
        return "refused: a foreign Origin may not use this route"
    sfs = request.headers.get("sec-fetch-site")
    if sfs is not None and sfs not in ("same-origin", "none"):
        return "refused: Sec-Fetch-Site is not same-origin"
    return None


def state_change_refusal(request) -> Optional[str]:
    """Spec 5.7 'Checks on widened routes': a state-changing route that carried NO check before (launch, config, DSD submit, DSD
    activity, definition previews, the deliverables mark-seen).

    * The cross-site checks are UNCONDITIONAL (ruling 2, 2026-10-29): a present Origin that is not this request's own, or a
      Sec-Fetch-Site other than same-origin / none, is refused with or without a network listener. A MISSING Origin is accepted.
    * The accepted-Host check applies only while the network listener is up (with none, the route is as before)."""
    if network_enabled() and not host_ok(request):
        return "refused: this Host is not in the accepted set for this port"
    return _origin_refusal(request, require_origin=False)


def read_refusal(request) -> Optional[str]:
    """Spec 5.6 for the room's GET routes (the lights): accepted Host; a PRESENT Origin must be this request's own; Sec-Fetch-Site,
    when present, same-origin or none. A MISSING Origin is accepted (the ESP32 sends none; ruling 6)."""
    if not host_ok(request):
        return "refused: this Host is not in the accepted set for this port"
    return _origin_refusal(request, require_origin=False)


def room_refusal(request, *, multipart: bool = False) -> Optional[str]:
    """Spec 5.6 for the room's NEW routes (always on, they have no past behaviour): accepted Host, a present same-origin Origin,
    Sec-Fetch-Site same-origin/none, and an exact Content-Type (application/json, or multipart/form-data for the drop upload).
    Returns a refusal sentence, or None. The status is 415 for a wrong Content-Type (see ``room_status``), 403 otherwise."""
    if not host_ok(request):
        return "refused: this Host is not in the accepted set for this port"
    bad = _origin_refusal(request, require_origin=True)
    if bad:
        return bad
    ctype = request.headers.get("content-type", "").split(";")[0].strip().lower()
    want = "multipart/form-data" if multipart else "application/json"
    if ctype != want:
        return "refused: this route accepts only Content-Type: " + want
    return None


def room_status(refusal: str) -> int:
    return 415 if "Content-Type" in refusal else 403


# --- the web job's edge: one Host check for every route, one record per state-changing request ---------------------------------
#
# P1-2 / P2-3 (fix round 1 on the Diamond of b9061ff). A per-route Host check leaves every route that forgot it open to DNS
# rebinding, and a per-route record leaves every writer that forgot it unattributed. Both now live in ONE pure ASGI middleware that
# is the outermost layer of the app, so a new route inherits them without remembering anything.

import collections
import json as _json
import sys as _sys

STATE_CHANGING_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
HOST_REFUSAL = "refused: this Host is not in the accepted set for this port"

#: The operator's answer to the Host-check question is in and this is the default (2026-10-29). True = the accepted-Host check also applies to
#: every /api route while the network listener is off (the accepted names are then the loopback names with the port: the same one set,
#: ``netaccess.accepted_hosts``). False (commit A) = with no listener the Host check is not applied.
HOST_CHECK_WHEN_LISTENER_OFF = True

#: The last records, for tests and the go-live check (the log line is the durable one).
STATE_CHANGE_RECORDS: "collections.deque" = collections.deque(maxlen=200)

_PATH_SAFE = __import__("re").compile(r"[^0-9A-Za-z/_.:~@+=,-]")


def is_api_path(path: str) -> bool:
    return path == "/api" or path.startswith("/api/")


def edge_host_refusal(request, path: str) -> Optional[str]:
    """None = pass. While the network listener is up the accepted Host applies to EVERY path (a foreign Host is 403 whatever its
    Origin: API, pages, static files, docs). With it off the check applies to the ``/api`` routes only, and only in commit B."""
    if network_enabled():
        return None if host_ok(request) else HOST_REFUSAL
    if HOST_CHECK_WHEN_LISTENER_OFF and is_api_path(path) and not host_ok(request):
        return HOST_REFUSAL
    return None


def record_state_change(request, status) -> dict:
    """P2-3: one record and one log line for each state-changing request, refused or not: method, path (cleaned, no query), status,
    the client address of the connection, and the listener that served it (``loopback`` with no network listener). Traceability,
    not a gate (the C1 fields)."""
    rec = {"method": str(request.scope.get("method", "")), "path": _PATH_SAFE.sub("", str(request.scope.get("path", "")))[:160],
           "status": status, "client_address": client_address(request), "listener": listener_of(request)}
    STATE_CHANGE_RECORDS.append(rec)
    print(f"[gm-web] state-change: {rec['method']} {rec['path']} status={rec['status']} "
          f"client-address={rec['client_address']} listener={rec['listener']}", file=_sys.stdout, flush=True)
    return rec


class NetEdgeMiddleware:
    """Pure ASGI. Outermost layer: (1) duplicate Origin headers are refused on every request; (2) the accepted-Host check
    (:func:`edge_host_refusal`); (3) one record per state-changing request. Anything it refuses is a 403 JSON ``{"detail": ...}``,
    the same shape the route guards raise."""

    def __init__(self, app) -> None:
        self.app = app

    async def __call__(self, scope, receive, send) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return
        from starlette.requests import Request

        request = Request(scope)
        path = str(scope.get("path", ""))
        writes = str(scope.get("method", "")).upper() in STATE_CHANGING_METHODS
        why = MULTI_ORIGIN_REFUSAL if multiple_origins(request) else edge_host_refusal(request, path)
        status = {"v": None}

        async def spy(message):
            if message.get("type") == "http.response.start":
                status["v"] = message.get("status")
            await send(message)

        try:
            if why:
                body = _json.dumps({"detail": why}).encode()
                await spy({"type": "http.response.start", "status": 403,
                           "headers": [(b"content-type", b"application/json"), (b"content-length", str(len(body)).encode())]})
                await spy({"type": "http.response.body", "body": body})
            else:
                await self.app(scope, receive, spy if writes else send)
        finally:
            if writes:
                try:
                    record_state_change(request, status["v"] if status["v"] is not None else "none")
                except Exception:     # noqa: BLE001 - a record never fails a request
                    pass
