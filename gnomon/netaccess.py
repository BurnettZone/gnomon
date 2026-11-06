"""Team Room S1a, lane A1: the web job's network listener, interface selection and the one accepted-Host set.

Spec: the Team Room design (r10) 5.6 (Host set), 5.7 (the bind), section 14 items 5 to 7. Everything here is DORMANT
unless the deployment sets ``GNOMON_WEB_LAN_INTERFACE`` (an interface name, or ``auto`` for the default-route choice) or
``GNOMON_WEB_LAN_ADDRESS`` (an exact IPv4 address). With neither set, the web job binds exactly what it bound before
(``GNOMON_WEB_HOST``, default 127.0.0.1) and every function below answers "off".

Rules this module enforces (the tests for these rules are not part of this release):
  * NEVER bind a wildcard (``0.0.0.0``, ``""``, ``*``, ``::``): :func:`bind_lan_socket` refuses it.
  * The one extra address is the IPv4 address of ONE home-network interface: a hardware port (``networksetup
    -listallhardwareports``) whose address is RFC 1918. ``utun*``, ``ipsec*``, ``ppp*``, ``bridge*``, ``awdl*``, ``llw*``
    interfaces are REFUSED even when they hold the default route or are named in the setting.
  * IPv4 only; IPv6 is not served (stated limit, 5.6).
  * ONE place computes the accepted Host set: :func:`accepted_hosts`. A guard calls :func:`host_accepted`; it never keeps
    its own list (section 14 item 5).
  * The hub's sockets are not touched here (they stay on 127.0.0.1).

SEAMS with the other S1a lanes (names other lanes may import; signatures are the contract):
  * A2 (route guards): ``host_accepted(host_header: str, port: int) -> bool`` is THE Host check; ``accepted_hosts(port) ->
    frozenset[str]`` is the set (printed by the go-live check); ``listener_kind(scope) -> "loopback" | "lan" | "unknown"``
    and ``client_address(scope) -> str`` give C1's two fields (treat "unknown" as "lan").
  * A2/B2 (pages): ``header_note_html(listener="loopback"|"lan") -> str`` is the one shared header element (section 14
    item 7); it is ``""`` while no network listener is up, so every page stays byte-identical with the setting absent.
    ``inject_header_note(html, listener)`` puts it right after ``<body>``.
  * A3 (lights): nothing needed from this module.
"""

from __future__ import annotations

import asyncio
import contextlib
import ipaddress
import os
import re
import socket
import subprocess
import threading
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, FrozenSet, List, Mapping, Optional, Tuple

ENV_INTERFACE = "GNOMON_WEB_LAN_INTERFACE"
ENV_ADDRESS = "GNOMON_WEB_LAN_ADDRESS"
ENV_EXTRA_HOSTS = "GNOMON_WEB_EXTRA_HOSTS"
AUTO = "auto"

#: Interface name prefixes that are never served, even if named or holding the default route (5.7).
REFUSED_PREFIXES: Tuple[str, ...] = ("utun", "tun", "tap", "wg", "ipsec", "ppp", "tailscale", "bridge", "awdl", "llw", "gif", "stf")

RFC1918 = tuple(ipaddress.ip_network(n) for n in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"))
#: The shared-address block tailnets use (100.64.0.0/10). Never a home-network address.
CGNAT = ipaddress.ip_network("100.64.0.0/10")

WILDCARDS = frozenset({"", "*", "0.0.0.0", "::", "[::]", "0"})
LOOPBACK_NAMES = ("127.0.0.1", "localhost", "[::1]")

NO_INTERFACE_MESSAGE = "network access is on but no home-network interface was found"
NOTE_TEXT = "Reachable on your network, no sign-in"
HOST_ONLY_TEXT = ("On a network connection: Open buttons open the file on the Mac that runs Gnomon, not on this screen; "
                  "connecting Mail works only from a browser on that Mac.")
RECHECK_SECONDS = 60.0


def is_refused_interface(name: str) -> bool:
    n = (name or "").lower()
    return bool(re.fullmatch(r"lo\d*", n)) or any(n.startswith(p) for p in REFUSED_PREFIXES)


def is_rfc1918(addr: str) -> bool:
    try:
        ip = ipaddress.ip_address(addr)
    except ValueError:
        return False
    return ip.version == 4 and any(ip in n for n in RFC1918)


def is_wildcard(addr: Any) -> bool:
    return str(addr).strip().lower() in WILDCARDS


# --- facts about this machine (injectable; the real reader shells out read-only) -----------------------------------

@dataclass
class SystemFacts:
    #: interface name -> its IPv4 addresses
    interfaces: Dict[str, List[str]] = field(default_factory=dict)
    #: the interface of the IPv4 default route, or None
    default_interface: Optional[str] = None
    #: devices named by ``networksetup -listallhardwareports`` ("en0")
    hardware_ports: FrozenSet[str] = frozenset()
    hostname: str = ""


def parse_ifconfig(text: str) -> Dict[str, List[str]]:
    """``ifconfig -a`` output -> {interface: [ipv4,...]}. Pure."""
    out: Dict[str, List[str]] = {}
    cur: Optional[str] = None
    for line in text.splitlines():
        m = re.match(r"^([A-Za-z0-9_.-]+):\s", line)
        if m:
            cur = m.group(1)
            out.setdefault(cur, [])
            continue
        m = re.match(r"^\s+inet\s+(\d+\.\d+\.\d+\.\d+)\b", line)
        if m and cur:
            out[cur].append(m.group(1))
    return out


def parse_default_route(text: str) -> Optional[str]:
    """``route -n get default`` output -> the interface name. Pure."""
    for line in text.splitlines():
        m = re.match(r"^\s*interface:\s*(\S+)", line)
        if m:
            return m.group(1)
    return None


def parse_hardware_ports(text: str) -> FrozenSet[str]:
    """``networksetup -listallhardwareports`` output -> the device names. Pure."""
    return frozenset(m.group(1) for m in re.finditer(r"^Device:\s*(\S+)", text, re.M))


def _run(argv: List[str]) -> str:
    try:
        return subprocess.run(argv, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, timeout=10).stdout
    except (OSError, subprocess.SubprocessError):
        return ""


def gather_facts(run: Callable[[List[str]], str] = _run) -> SystemFacts:
    """Read-only: ``ifconfig -a``, ``route -n get default``, ``networksetup -listallhardwareports``."""
    return SystemFacts(interfaces=parse_ifconfig(run(["/sbin/ifconfig", "-a"])),
                       default_interface=parse_default_route(run(["/sbin/route", "-n", "get", "default"])),
                       hardware_ports=parse_hardware_ports(run(["/usr/sbin/networksetup", "-listallhardwareports"])),
                       hostname=socket.gethostname())


def refused_addresses(facts: SystemFacts) -> FrozenSet[str]:
    """Every IPv4 address this machine holds on a refused-class interface (tunnels, bridges, sharing). Discovered, never
    hard-coded: the go-live check fails a listener on any of them."""
    return frozenset(a for n, addrs in facts.interfaces.items() if is_refused_interface(n) for a in addrs)


# --- interface selection ------------------------------------------------------------------------------------------

@dataclass(frozen=True)
class Selection:
    enabled: bool                    # a deployment setting is present
    address: Optional[str] = None    # the one extra IPv4 address to bind, or None
    interface: Optional[str] = None
    source: str = "off"              # off | named-interface | named-address | default-route
    reason: str = ""                 # why address is None when enabled


def network_setting_present(env: Mapping[str, str]) -> bool:
    return bool((env.get(ENV_INTERFACE) or "").strip() or (env.get(ENV_ADDRESS) or "").strip())


def _qualify(iface: str, facts: SystemFacts, want: Optional[str], source: str) -> Selection:
    if is_refused_interface(iface):
        return Selection(True, None, iface, source, f"interface {iface} is a tunnel, bridge or sharing interface and is never served")
    if iface not in facts.hardware_ports:
        return Selection(True, None, iface, source, f"interface {iface} is not a hardware port (networksetup -listallhardwareports)")
    for a in facts.interfaces.get(iface, []):
        if want is not None and a != want:
            continue
        if is_rfc1918(a):
            return Selection(True, a, iface, source)
    return Selection(True, None, iface, source, f"interface {iface} holds no private (RFC 1918) IPv4 address" +
                     (f" matching {want}" if want else ""))


def select_interface(env: Mapping[str, str], facts: SystemFacts) -> Selection:
    """Pure: the setting + the machine's facts -> which one address to add. A named address wins over a named interface."""
    addr = (env.get(ENV_ADDRESS) or "").strip()
    name = (env.get(ENV_INTERFACE) or "").strip()
    if not addr and not name:
        return Selection(False)
    if addr:
        if is_wildcard(addr):
            return Selection(True, None, None, "named-address", f"{ENV_ADDRESS}={addr!r} is a wildcard; never bound")
        try:
            ip = ipaddress.ip_address(addr)
        except ValueError:
            return Selection(True, None, None, "named-address", f"{ENV_ADDRESS}={addr!r} is not an IP address")
        if ip.version != 4:
            return Selection(True, None, None, "named-address", "IPv6 is not served in v1")
        owners = [n for n, addrs in facts.interfaces.items() if addr in addrs]
        if not owners:
            return Selection(True, None, None, "named-address", f"no interface on this machine holds {addr}")
        # a refused-class owner decides: an address also on a tunnel is never served
        for n in owners:
            if is_refused_interface(n):
                return _qualify(n, facts, addr, "named-address")
        return _qualify(owners[0], facts, addr, "named-address")
    if name.lower() == AUTO:
        if not facts.default_interface:
            return Selection(True, None, None, "default-route", "no IPv4 default route")
        return _qualify(facts.default_interface, facts, None, "default-route")
    return _qualify(name, facts, None, "named-interface")


# --- the one accepted-Host set ------------------------------------------------------------------------------------

def parse_extra_hosts(value: str) -> Tuple[Tuple[str, ...], Tuple[str, ...]]:
    """Comma-separated names -> (accepted names lower-cased, rejected entries). A name has no port, scheme, path, space,
    wildcard or IPv6 literal; a wildcard here would defeat the DNS-rebinding refusal."""
    ok: List[str] = []
    bad: List[str] = []
    for raw in (value or "").split(","):
        e = raw.strip()
        if not e:
            continue
        if re.fullmatch(r"[A-Za-z0-9]([A-Za-z0-9-]*[A-Za-z0-9])?(\.[A-Za-z0-9]([A-Za-z0-9-]*[A-Za-z0-9])?)*", e):
            ok.append(e.lower())
        else:
            bad.append(e)
    return tuple(dict.fromkeys(ok)), tuple(bad)


@dataclass(frozen=True)
class NetworkSnapshot:
    enabled: bool = False
    address: Optional[str] = None
    interface: Optional[str] = None
    source: str = "off"
    reason: str = ""
    hostnames: Tuple[str, ...] = ()
    extra_hosts: Tuple[str, ...] = ()
    rejected_extras: Tuple[str, ...] = ()

    @property
    def listening(self) -> bool:
        return bool(self.enabled and self.address)


class NetworkState:
    """The web job's one record of what the network listener is doing. Updated by :class:`LanListener`; read by guards."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._snap = NetworkSnapshot()

    def set(self, snap: NetworkSnapshot) -> None:
        with self._lock:
            self._snap = snap

    def get(self) -> NetworkSnapshot:
        with self._lock:
            return self._snap


STATE = NetworkState()


def snapshot_for(sel: Selection, facts: SystemFacts, env: Mapping[str, str], bound: Optional[str]) -> NetworkSnapshot:
    """``bound`` is the address actually listening (None if the bind failed or nothing was selected)."""
    extras, rejected = parse_extra_hosts(env.get(ENV_EXTRA_HOSTS, ""))
    names: List[str] = []
    if bound:
        short = (facts.hostname or "").split(".")[0].lower()
        for n in (facts.hostname.lower(), short, short + ".local" if short else ""):
            if n and n not in names:
                names.append(n)
    reason = sel.reason
    if sel.address and not bound:
        reason = reason or f"could not bind {sel.address}"
    return NetworkSnapshot(sel.enabled, bound, sel.interface, sel.source, reason, tuple(names), extras if bound else (), rejected)


def accepted_hosts_for(snap: NetworkSnapshot, port: int) -> FrozenSet[str]:
    hosts = {f"{n}:{port}" for n in LOOPBACK_NAMES}
    if snap.listening:
        hosts.add(f"{snap.address}:{port}")
        hosts.update(f"{n}:{port}" for n in snap.hostnames)
        hosts.update(f"{n}:{port}" for n in snap.extra_hosts)
    return frozenset(hosts)


def accepted_hosts(port: int, state: NetworkState = STATE) -> FrozenSet[str]:
    """THE accepted Host values (with port) while this process runs. Computed here and nowhere else (section 14 item 5)."""
    return accepted_hosts_for(state.get(), int(port))


def host_accepted(host_header: Optional[str], port: int, state: NetworkState = STATE) -> bool:
    """The Host check. The three loopback names are matched EXACTLY as the old check did (so a loopback-only deployment answers
    byte-for-byte as before); every other name case-insensitively (a Host header is case-insensitive)."""
    raw = host_header or ""
    loopback = {f"{n}:{int(port)}" for n in LOOPBACK_NAMES}
    if raw in loopback:
        return True
    low = raw.strip().lower()
    return low not in loopback and low in accepted_hosts(port, state)


def listener_kind(scope: Mapping[str, Any]) -> str:
    """Which listener served this request, from the ASGI scope's local address: ``loopback``, ``lan`` or ``unknown``."""
    server = scope.get("server") if scope else None
    if not server or not server[0]:
        return "unknown"
    try:
        ip = ipaddress.ip_address(str(server[0]).strip("[]"))
    except ValueError:
        return "unknown"
    return "loopback" if ip.is_loopback else "lan"


def client_address(scope: Mapping[str, Any]) -> str:
    c = scope.get("client") if scope else None
    return str(c[0]) if c and c[0] else ""


# --- the header note (section 14 item 7) --------------------------------------------------------------------------

_NOTE_STYLE = ("flex:none;background:#3b3320;color:#f5d98a;font-family:var(--gm-font,-apple-system,BlinkMacSystemFont,"
               "'Helvetica Neue',sans-serif);font-size:12px;line-height:1.4;padding:3px 12px;text-align:center")


def header_note_html(listener: str = "loopback", state: NetworkState = STATE) -> str:
    """The one shared deployment-state element. ``""`` while network access is not enabled (pages byte-identical)."""
    snap = state.get()
    if not snap.enabled:
        return ""
    if not snap.listening:
        return (f'<div id="gnomon-network-note" role="note" data-state="no-interface" style="{_NOTE_STYLE}">'
                f"{NO_INTERFACE_MESSAGE[0].upper() + NO_INTERFACE_MESSAGE[1:]}</div>")
    host_only = f'<div id="gnomon-network-host-only" role="note">{HOST_ONLY_TEXT}</div>' if listener != "loopback" else ""
    return (f'<div id="gnomon-network-note" role="note" data-state="on" style="{_NOTE_STYLE}">{NOTE_TEXT}'
            f"{host_only}</div>")


def inject_header_note(html: str, listener: str = "loopback", state: NetworkState = STATE) -> str:
    note = header_note_html(listener, state)
    if not note:
        return html
    m = re.search(r"<body\b[^>]*>", html, re.I)
    return html[:m.end()] + "\n" + note + html[m.end():] if m else note + html


# --- binding (IPv4 only, never a wildcard) ------------------------------------------------------------------------

def bind_lan_socket(address: str, port: int, socket_factory: Callable[..., socket.socket] = socket.socket) -> socket.socket:
    """Bind and listen on ONE explicit IPv4 address. Refuses a wildcard and anything that is not a dotted IPv4."""
    if is_wildcard(address):
        raise ValueError(f"refusing to bind a wildcard address: {address!r}")
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        raise ValueError(f"not an IP address: {address!r}") from None
    if ip.version != 4 or ip.is_unspecified:
        raise ValueError(f"only a specific IPv4 address is bound, got {address!r}")
    s = socket_factory(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.bind((address, int(port)))
        s.listen(2048)
        s.setblocking(False)
    except BaseException:
        s.close()
        raise
    return s


def web_config(app: Any, host: str, port: int, **kw: Any) -> Any:
    """THE uvicorn Config for both web servers (loopback and LAN). ``proxy_headers=False`` always: with uvicorn's default, a peer on
    127.0.0.1 can set the recorded client address with X-Forwarded-For (integration ruling 3, 2026-10-29)."""
    import uvicorn

    kw["proxy_headers"] = False
    return uvicorn.Config(app, host=host, port=port, **kw)


CONFIG_LAN_SENTENCE = ("Turning a security setting OFF from here: this change needs your Mac password or Touch ID, "
                       "asked on the Mac that runs Gnomon.")


def config_network_note(listener: str) -> str:
    """The Config tab's sentence (spec 5.7 'Stated limit'): shown only when the page is served over the LAN listener. ``""`` otherwise
    (an ``unknown`` listener is treated as LAN: it says the true thing on a screen that may be remote)."""
    return "" if listener == "loopback" else CONFIG_LAN_SENTENCE


def refuse_wildcard_web_host(host: str) -> None:
    """``main()`` calls this before it binds anything: ``GNOMON_WEB_HOST`` set to a wildcard (0.0.0.0, ::, empty, ``*``) would
    expose the whole dashboard, with no sign-in, on every interface. Exits with a clear message (the one place the rule lives)."""
    unspecified = False
    try:
        unspecified = ipaddress.ip_address(str(host).strip().strip("[]")).is_unspecified
    except ValueError:
        pass
    try:   # the C library's own reading ("00.0.0.0", "0x0", "0.0" all bind the wildcard though ipaddress rejects them)
        unspecified = unspecified or socket.inet_aton(str(host).strip()) == b"\x00\x00\x00\x00"
    except OSError:
        pass
    if is_wildcard(host) or unspecified:
        raise SystemExit(f"refusing to start: GNOMON_WEB_HOST={host!r} is a wildcard bind (every network interface). "
                         f"Set it to 127.0.0.1, or leave it unset; to serve the home network use {ENV_INTERFACE} or "
                         f"{ENV_ADDRESS}, which bind one chosen address.")


def _tunnel_refusal(setting: str, value: str, why: str) -> SystemExit:
    return SystemExit(f"refusing to start: {setting}={value!r} {why}. A tunnel or shared-address network (a tailnet or VPN) must never "
                      f"carry the dashboard, which has no sign-in. Set it to 127.0.0.1, or for the home network use {ENV_INTERFACE} "
                      f"or {ENV_ADDRESS} with a hardware port's private (RFC 1918) address.")


def refuse_tunnel_settings(host: str, env: Mapping[str, str], facts_fn: Optional[Callable[[], SystemFacts]] = None) -> None:
    """P2-5 (Diamond b9061ff; owner ruling 2026-10-29): ``main()`` calls this before it binds anything. It exits with a refusal
    sentence when ``GNOMON_WEB_HOST`` or ``GNOMON_WEB_LAN_ADDRESS`` is an address inside 100.64.0.0/10 (the shared block tailnets
    use) or an address held by a tunnel-class interface (``utun*``, ``tun*``, ``tap*``, ``wg*``, ``ipsec*`` and the rest of
    :data:`REFUSED_PREFIXES`; discovered from ``ifconfig``, never hard-coded), or when ``GNOMON_WEB_LAN_INTERFACE`` names such an
    interface. A loopback host needs no machine facts (none are read). Host NAMES are resolved (IPv4) and each address is judged the same way."""
    candidates = [("GNOMON_WEB_HOST", str(host or "").strip())]
    lan = (env.get(ENV_ADDRESS) or "").strip()
    if lan:
        candidates.append((ENV_ADDRESS, lan))
    iface = (env.get(ENV_INTERFACE) or "").strip()
    if iface and iface.lower() != AUTO and is_refused_interface(iface):
        raise _tunnel_refusal(ENV_INTERFACE, iface, "names a tunnel, bridge or sharing interface")
    facts: Optional[SystemFacts] = None
    for setting, value in candidates:
        addrs: List[str] = []
        try:
            ipaddress.ip_address(value.strip("[]"))
            addrs = [value.strip("[]")]
        except ValueError:
            if value and value.lower() != "localhost" and not is_wildcard(value):
                try:
                    addrs = sorted({ai[4][0] for ai in socket.getaddrinfo(value, None, socket.AF_INET)})
                except OSError:
                    addrs = []    # unresolvable: the bind itself will fail loudly
        for a in addrs:
            ip = ipaddress.ip_address(a.split("%")[0])
            if ip.is_loopback or ip.is_unspecified:
                continue
            if ip.version == 4 and ip in CGNAT:
                raise _tunnel_refusal(setting, value, f"is {a}, inside 100.64.0.0/10 (the shared-address block tailnets use)")
            if facts is None:
                facts = (facts_fn or gather_facts)()
            for name, held in facts.interfaces.items():
                if a in held and is_refused_interface(name) and not re.fullmatch(r"lo\d*", name.lower()):
                    raise _tunnel_refusal(setting, value, f"is {a}, held by the tunnel, bridge or sharing interface {name}")


def _make_uvicorn(app: Any, address: str, port: int) -> Any:
    """A uvicorn Server for the network listener. It does NOT capture signals (the loopback server owns them)."""
    import uvicorn

    class _LanServer(uvicorn.Server):
        @contextlib.contextmanager
        def capture_signals(self):  # type: ignore[override]
            yield

    # lifespan="off": the app's lifespan (hub, go-live smoke, indexer, pollers, timers) runs ONCE per process, owned by the loopback
    # server. A LAN server with lifespan="auto" ran it a second time at start and again on every re-bind (delta Diamond P1-3).
    return _LanServer(web_config(app, address, port, log_level="warning", lifespan="off"))


class LanListener:
    """Runs the network listener beside the loopback one; re-checks the interface's address every ``interval`` seconds and
    restarts ONLY this listener on a change (page tokens live in the web job's process, so they survive it). Its uvicorn Server is built
    with lifespan="off", so a re-bind never touches the app's lifespan, which the loopback server owns."""

    def __init__(self, app: Any, port: int, env: Optional[Mapping[str, str]] = None,
                 facts_fn: Callable[[], SystemFacts] = gather_facts, interval: float = RECHECK_SECONDS,
                 make_server: Callable[[Any, str, int], Any] = _make_uvicorn,
                 bind: Callable[[str, int], socket.socket] = bind_lan_socket,
                 state: NetworkState = STATE, sleep: Callable[[float], Any] = asyncio.sleep) -> None:
        self.app, self.port, self.env = app, int(port), env if env is not None else os.environ
        self.facts_fn, self.interval, self.make_server, self.bind = facts_fn, interval, make_server, bind
        self.state, self._sleep = state, sleep
        self._address: Optional[str] = None
        self._server: Any = None
        self._task: Optional["asyncio.Task[Any]"] = None
        self._sock: Optional[socket.socket] = None
        self._stopping = False
        self.restarts = 0

    async def tick(self) -> NetworkSnapshot:
        facts = await asyncio.get_running_loop().run_in_executor(None, self.facts_fn)
        sel = select_interface(self.env, facts)
        want = sel.address if sel.enabled else None
        if want != self._address or (self._task is not None and self._task.done()):
            await self._stop_current()
            if want:
                try:
                    self._sock = self.bind(want, self.port)
                    self._server = self.make_server(self.app, want, self.port)
                    self._task = asyncio.ensure_future(self._server.serve(sockets=[self._sock]))
                    self._address = want
                    self.restarts += 1
                except (OSError, ValueError) as exc:
                    self._address = None
                    sel = Selection(True, want, sel.interface, sel.source, f"could not bind {want}: {exc}")
        snap = snapshot_for(sel, facts, self.env, self._address)
        self.state.set(snap)
        return snap

    async def _stop_current(self) -> None:
        if self._server is not None:
            self._server.should_exit = True
        if self._task is not None:
            with contextlib.suppress(BaseException):
                await asyncio.wait_for(self._task, 10)
        if self._sock is not None:
            with contextlib.suppress(OSError):
                self._sock.close()
        self._server = self._task = self._sock = None
        self._address = None

    async def run(self) -> None:
        while not self._stopping:
            await self.tick()
            await self._sleep(self.interval)

    async def stop(self) -> None:
        self._stopping = True
        await self._stop_current()
        self.state.set(NetworkSnapshot())


async def serve_with_lan(app: Any, host: str, port: int, env: Optional[Mapping[str, str]] = None) -> None:
    """Entry for ``main()`` when a network setting is present: the loopback server (owns signals) plus the LAN listener."""
    import uvicorn

    lan = LanListener(app, port, env)
    main_server = uvicorn.Server(web_config(app, host, port))
    runner = asyncio.ensure_future(lan.run())
    try:
        await main_server.serve()
    finally:
        runner.cancel()
        with contextlib.suppress(BaseException):
            await runner
        await lan.stop()
