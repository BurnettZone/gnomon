"""The Team Room's four lights and their state API (spec section 9, ``GET /api/team-room/lights``).

Pure derivation: the web layer gathers one :class:`AgentInputs` per live agent from the dashboard's own readers and calls
:func:`build_response`. This module has no I/O besides the clock and the confidential-workspace read, and it NEVER receives
conversation, command, question, option, alert or DSD text: an input is a tri-state per source (``True`` / ``False`` /
``None`` = the source could not be read), so there is nothing to leak.

The response (``schema`` ``gnomon.lights/1``)::

    {"schema": "gnomon.lights/1", "generated_at": "<ISO time>",
     "agents": [{"instance_id": "<id>"|"agent-<n>", "member": bool, "workspace": "<id>"|"ws-<n>"|null,
                 "lights": {"dsd": "on|off|unknown", "waiting": ..., "gated": ..., "attention": ...}}]}

CONFIDENTIAL workspaces (spec 5.5): an agent whose home workspace is confidential, or whose confidential setting cannot be read
(the safe direction, exactly :func:`gnomon.harness.waiting_alert.read_confidential`), is published under an opaque ``agent-<n>``
and its workspace under an opaque ``ws-<n>``: indexes handed out by :class:`OpaqueIndexes` in order of first appearance, stable
while the web job runs, never derived from a name. Their rows come after every other row so list position leaks nothing.
A change to the response fields is a new schema version, never an edit of version 1 (checklist g142).
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Optional, Tuple

#: the feature flag that gates the route (registry default OFF while built; spec section 10)
FLAG_NAME = "team_room"
SCHEMA = "gnomon.lights/1"
ROUTE = "/api/team-room/lights"
#: the closed set of light names, in the order the response lists them
LIGHTS = ("dsd", "waiting", "gated", "attention")
ON, OFF, UNKNOWN = "on", "off", "unknown"
STATES = (ON, OFF, UNKNOWN)

#: ``read_confidential`` codes that mean "no workspace is defined for this session": nothing to name, nothing to hide
_NO_WORKSPACE_WHY = frozenset({"feature-inactive", "no-workspace", "no-session"})

Tri = Optional[bool]


def fold(parts: Iterable[Tri]) -> str:
    """Combine the readings of one light's sources. Any source ``True`` -> ``on``; else any source unreadable (``None``) ->
    ``unknown`` (never ``off``: an unreadable source is not an absent one); else ``off``. No source at all -> ``unknown``."""
    parts = list(parts)
    if any(p is True for p in parts):
        return ON
    if not parts or any(p is None for p in parts):
        return UNKNOWN
    return OFF


@dataclass
class AgentInputs:
    """What the web layer read for ONE live agent. Each list holds one tri-state per source of that light (see :func:`fold`).
    ``confidential`` is True also when the setting could not be read. ``workspace`` is the home workspace slug when one is
    defined and readable, else None. No field holds free text except the two identifiers."""
    instance_id: str
    member: bool = False
    confidential: bool = False
    workspace: Optional[str] = None
    dsd: List[Tri] = field(default_factory=list)
    waiting: List[Tri] = field(default_factory=list)
    gated: List[Tri] = field(default_factory=list)
    attention: List[Tri] = field(default_factory=list)


class OpaqueIndexes:
    """``agent-<n>`` / ``ws-<n>`` handed out in order of first appearance, stable for the life of this object (the web job).
    The key is held only to give the same agent the same index again; it is never part of any output."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._agents: Dict[str, int] = {}
        self._workspaces: Dict[str, int] = {}

    def agent(self, instance_id: str) -> str:
        with self._lock:
            n = self._agents.setdefault(instance_id, len(self._agents) + 1)
        return f"agent-{n}"

    def workspace(self, key: str) -> str:
        with self._lock:
            n = self._workspaces.setdefault(key, len(self._workspaces) + 1)
        return f"ws-{n}"


def read_home_workspace(session_dir: Optional[str]) -> Tuple[bool, Optional[str]]:
    """``(confidential, slug)`` for a session. Confidentiality is :func:`gnomon.harness.waiting_alert.read_confidential` (read now,
    never cached; an unreadable setting is confidential). The slug is the home workspace of the session's relaunch bundle, or None
    when none is defined. Never raises."""
    try:
        from ..harness.waiting_alert import read_confidential

        conf, why = read_confidential(session_dir)
    except Exception:  # noqa: BLE001 - cannot tell: the safe direction
        return True, None
    slug: Optional[str] = None
    if why not in _NO_WORKSPACE_WHY:
        try:
            from ..workspace import bundle as _bundle

            s = (_bundle.read_bundle(session_dir).home_workspace or {}).get("slug")   # type: ignore[arg-type]
            slug = s if isinstance(s, str) and s else None
        except Exception:  # noqa: BLE001
            slug = None
    return bool(conf), slug


def read_member(session_dir: Optional[str]) -> bool:
    """True when the session's ``.claude/launch.json`` says the room launched it (``team_room_member`` is the boolean ``true``;
    slice S1b writes that key). Anything else, an unreadable file included, is False: membership is never guessed."""
    if not session_dir:
        return False
    try:
        import json
        import os

        from ..safe_read import read_regular_bytes

        data = json.loads(read_regular_bytes(os.path.join(session_dir, ".claude", "launch.json"), 1024 * 1024).decode("utf-8"))
    except Exception:  # noqa: BLE001
        return False
    return isinstance(data, dict) and data.get("team_room_member") is True


def iso_now(now: Optional[float] = None) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() if now is None else now))


def build_response(agents: Iterable[AgentInputs], indexes: OpaqueIndexes, now: Optional[float] = None) -> Dict[str, Any]:
    """The whole response. Ordering: every non-confidential agent by instance id, then every confidential agent by its opaque
    index (so the order reveals nothing about a confidential agent's name)."""
    open_rows: List[Tuple[str, Dict[str, Any]]] = []
    conf_rows: List[Tuple[Tuple[int, str], Dict[str, Any]]] = []
    for a in agents:
        lights = {"dsd": fold(a.dsd), "waiting": fold(a.waiting), "gated": fold(a.gated), "attention": fold(a.attention)}
        if a.confidential:
            ident = indexes.agent(a.instance_id)
            ws = indexes.workspace(a.workspace if a.workspace else "\0agent:" + a.instance_id)
            row = {"instance_id": ident, "member": bool(a.member), "workspace": ws, "lights": lights}
            conf_rows.append(((int(ident.rsplit("-", 1)[-1]) if ident.rsplit("-", 1)[-1].isdigit() else 0, ident), row))
        else:
            row = {"instance_id": a.instance_id, "member": bool(a.member), "workspace": a.workspace or None, "lights": lights}
            open_rows.append((a.instance_id, row))
    open_rows.sort(key=lambda t: t[0])
    conf_rows.sort(key=lambda t: t[0])
    return {"schema": SCHEMA, "generated_at": iso_now(now), "agents": [r for _, r in open_rows] + [r for _, r in conf_rows]}
