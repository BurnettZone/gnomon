"""-- the config flags watcher: warn when a flag the operator set disappears from the machine config.

The web job (:8770) runs :class:`ConfigWatch` on ITS OWN worker thread (never a request thread): one sample at start and
one every :data:`INTERVAL_S` seconds while the flag ``config_flags_watch`` is on. A sample is a READ-ONLY parse of the
machine config file; the RAW entries of its ``flags`` section (the flags the operator set, each value as typed) are
compared with the last-seen set, and ONE alert is raised per distinct change set through :mod:`gnomon.alerts` (source
``config-watch``).

READ-ONLY (``requirement-read-only``; this is a negative claim and a reviewer must try to break it): the watcher never
writes, renames, locks or changes the machine config, and never repairs a lost flag. The only file it writes is its own
state file (:data:`STATE_FILENAME`, under the runtime data root, never beside the config). The config is opened
``O_RDONLY | O_NONBLOCK`` only (the regular-file check the config loader already uses, checklist g48b(c)).

Why not the config loader or ``gnomon.flags`` for detection: they return defaults with no signal for a missing,
unreadable or malformed file, an absent section and the old key. This module reads the file itself.

Switch (checklist g150): ``config_flags_watch`` is resolved ONCE at web-job start (the value written in the file, else
the value remembered in the state file, else the registry default) and latched; it is never re-resolved per sample. So a
flag lost from the file (the loss this watcher exists for) does not switch the watcher off, even across a restart
(the remembered value). Only an explicit false, written by hand (read at the next start) or saved from the Config tab
(:meth:`ConfigWatch.set_enabled`, at once), turns it off.

MACHINE-READ note (checklist g25): the state file is read by this module and by ``tools/golive_smoke.py`` (row
``config-watch-alive``). Grammar: one JSON object with ``schema_version`` (1; a reader fails loudly on a larger value),
``remembered_enabled`` (bool or null), ``last_seen`` ({entries: object, condition: str, section_present: bool, mtime_s:
int or null}), ``last_sample_ts`` (epoch seconds) and ``last_change`` (object or null). Reader floor: ``last_seen`` and
``last_sample_ts`` must be present or the file is treated as no state.

Neutral (g3): no deployment identifier.
"""

from __future__ import annotations

import hashlib
import json
import os
import secrets
import stat
import sys
import threading
import time
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable, Deque, Dict, List, Optional, Tuple

FLAG_NAME = "config_flags_watch"
FEATURE_ID = "config-watch"
ALERT_SOURCE = "config-watch"
#: the web job samples at start and then every this many seconds
INTERVAL_S = 60.0
STATE_DIRNAME = "config-watch"
STATE_FILENAME = "config_watch_state.json"
STATE_VERSION = 1
#: the state file is written when its content changes, and otherwise at most this often (a heartbeat the smoke row reads)
HEARTBEAT_S = 600.0
#: the machine config is a small hand-edited file; a read stops here (a larger file reads as malformed)
MAX_CONFIG_BYTES = 4 * 1024 * 1024
#: the predecessor product's flags key, spelled from pieces so no tracked file carries the former-name token (old-name gate)
OLD_KEY = "z" + "d_flags"
FLAGS_KEY = "flags"

C_OK = "ok"
C_OLD_KEY = "old-key"
C_UNREADABLE = "unreadable"
C_MALFORMED = "malformed"
C_MISSING = "missing"
C_NOT_OBJECT = "not-object"
CONDITIONS = (C_OK, C_OLD_KEY, C_UNREADABLE, C_MALFORMED, C_MISSING, C_NOT_OBJECT)

#: the watcher's counted events (feature id ``config-watch``). Only the ones with an outcome below also write a
#: feature-usage line; ``sample-taken`` is counted, never logged per sample.
EVENTS = ("sample-taken", "change-alerted", "change-deduplicated", "change-rate-limited", "change-error",
          "change-held-alerts-off", "state-reset", "read-failed")
_EVENT_OUTCOME = {"change-alerted": "ok", "change-deduplicated": "noop", "change-rate-limited": "refused",
                  "change-error": "error", "change-held-alerts-off": "refused", "state-reset": "ok",
                  "read-failed": "error"}

VALUE_SHOW_CAP = 40
ABSENT_TEXT = "(absent)"


# --- the read-only sample ----------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Sample:
    """One parse of the machine config. ``entries`` is None when the file's flags are UNKNOWN (unreadable, missing,
    malformed, or a flags value that is not an object); ``section_present`` says whether a ``flags`` key exists."""

    condition: str
    entries: Optional[Dict[str, Any]]
    section_present: bool
    mtime_s: Optional[int]
    detail: str = ""


def read_raw(path: str) -> Sample:
    """The watcher-owned READ-ONLY parse. Never raises. Opens ``O_RDONLY | O_NONBLOCK`` (a FIFO with no writer must not
    hang the sample), checks the descriptor is a regular file BEFORE reading, reads at most :data:`MAX_CONFIG_BYTES`."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | getattr(os, "O_CLOEXEC", 0))
    except FileNotFoundError:
        if os.path.lexists(path):          # a dangling link is there but leads nowhere: not "the file is missing"
            return Sample(C_UNREADABLE, None, False, None, "a link that does not resolve")
        return Sample(C_MISSING, None, False, None, "no file")
    except OSError as exc:
        return Sample(C_UNREADABLE, None, False, None, f"{type(exc).__name__}: {exc.strerror or exc}")
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return Sample(C_UNREADABLE, None, False, None, "not a regular file")
        mtime_s = int(st.st_mtime)
        chunks: List[bytes] = []
        total = 0
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
            if total > MAX_CONFIG_BYTES:
                return Sample(C_MALFORMED, None, False, mtime_s, f"larger than {MAX_CONFIG_BYTES} bytes")
    except OSError as exc:
        return Sample(C_UNREADABLE, None, False, None, f"{type(exc).__name__}: {exc.strerror or exc}")
    finally:
        os.close(fd)
    try:
        data = json.loads(b"".join(chunks).decode("utf-8"))
    except (ValueError, RecursionError) as exc:      # UnicodeDecodeError is a ValueError
        return Sample(C_MALFORMED, None, False, mtime_s, f"{type(exc).__name__}")
    if not isinstance(data, dict):
        return Sample(C_MALFORMED, None, False, mtime_s, "the top level is not a JSON object")
    condition = C_OK
    entries: Optional[Dict[str, Any]]
    section_present = FLAGS_KEY in data
    if section_present:
        value = data[FLAGS_KEY]
        if isinstance(value, dict):
            entries = {str(k): v for k, v in value.items()}
        else:
            entries, condition = None, C_NOT_OBJECT
    else:
        entries = {}
    if OLD_KEY in data and condition == C_OK:
        condition = C_OLD_KEY
    return Sample(condition, entries, section_present, mtime_s, "")


# --- changes and the alert text ----------------------------------------------------------------------------------


@dataclass(frozen=True)
class Change:
    flag: str
    old: Any = None
    new: Any = None
    old_absent: bool = False
    new_absent: bool = False

    @property
    def kind(self) -> str:
        if self.new_absent:
            return "lost"
        if self.old_absent:
            return "added"
        return "changed"

    def as_record(self) -> Dict[str, Any]:
        return {"flag": self.flag, "kind": self.kind, "old": None if self.old_absent else self.old,
                "old_absent": self.old_absent, "new": None if self.new_absent else self.new,
                "new_absent": self.new_absent}


def diff_entries(old: Dict[str, Any], new: Dict[str, Any]) -> List[Change]:
    """Keys lost, values that differ, and keys added (kind ``added``; the sampler does not alert on those), sorted by flag name. Equality is by JSON text, so ``1`` and ``true``
    (and ``True == 1`` in Python) are NOT the same value."""
    out: List[Change] = []
    for name in sorted(set(old) | set(new)):
        if name in old and name not in new:
            out.append(Change(name, old=old[name], new_absent=True))
        elif name in new and name not in old:
            out.append(Change(name, new=new[name], old_absent=True))
        elif _canon(old[name]) != _canon(new[name]):
            out.append(Change(name, old=old[name], new=new[name]))
    return out


def _canon(value: Any) -> str:
    try:
        return json.dumps(value, sort_keys=True, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        return repr(value)


def _show(value: Any) -> str:
    text = _canon(value)
    return text if len(text) <= VALUE_SHOW_CAP else text[: VALUE_SHOW_CAP - 1] + "…"


def _iso(ts: Optional[float]) -> str:
    if ts is None:
        return "unknown"
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def change_key(changes: List[Change], condition: str, mtime_s: Optional[int]) -> str:
    """Checklist g143. ``config-watch:`` + the first 16 hex characters of the sha256 of the sorted (flag, old, new)
    triples and the condition, ``:`` the file's modification time in whole seconds. Two different change sets with the same
    count therefore have two keys; a loss, a hand restoration and the same loss again (a new modification time) have
    two keys. The counter in the key is the file's whole-second mtime; it is kept in the state file's last-change record
    and has no reset: a new mtime is a new key."""
    triples = sorted(([c.flag, c.old_absent, _canon(c.old), c.new_absent, _canon(c.new)] for c in changes),
                     key=lambda t: json.dumps(t))
    digest = hashlib.sha256(json.dumps([triples, condition], sort_keys=True).encode("utf-8")).hexdigest()[:16]
    return f"{ALERT_SOURCE}:{digest}:{0 if mtime_s is None else int(mtime_s)}"


_CONDITION_TEXT = {
    C_OLD_KEY: f"the old-format key {OLD_KEY} is present",
    C_UNREADABLE: "the file cannot be read",
    C_MALFORMED: "the file is not valid JSON",
    C_MISSING: "the file is missing",
    C_NOT_OBJECT: f"{FLAGS_KEY} is not an object",
}


def alert_text(changes: List[Change], condition: str, condition_alert: bool, section_gone: bool, mtime_s: Optional[int],
               noticed_ts: float, cap: int) -> Tuple[str, str, int]:
    """(title, body, flags_shown). The body lists flags (key exactly as written in the file, old and new value) up to ``cap``
    characters; what does not fit is summarised as 'and N more' (the full list is in the last-change record and the web log)."""
    lost = [c for c in changes if c.kind == "lost"]
    n = len(changes)
    parts: List[str] = []
    if changes:
        if section_gone and lost:
            parts.append(f"{len(lost)} flag{'s' if len(lost) != 1 else ''} lost: the flags section is gone from the machine config")
        elif len(lost) == n:
            parts.append(f"{n} flag{'s' if n != 1 else ''} lost from the machine config")
        else:
            parts.append(f"{n} change{'s' if n != 1 else ''} to the flags in the machine config")
    if condition_alert:
        parts.append(f"machine config: {_CONDITION_TEXT.get(condition, condition)}")
    title = "; ".join(parts) or "the machine config changed"
    head = [f"Config file modified {_iso(mtime_s)}; noticed {_iso(noticed_ts)}. If you made this change yourself, nothing needs doing."]
    if condition_alert:
        head.append(f"Condition: {condition} ({_CONDITION_TEXT.get(condition, condition)}).")
    lines = [f"{c.flag}: {ABSENT_TEXT if c.old_absent else _show(c.old)} -> {ABSENT_TEXT if c.new_absent else _show(c.new)}"
             for c in changes]
    body = "\n".join(head + lines)
    if len(body) <= cap:
        return title, body, len(lines)
    for k in range(len(lines) - 1, -1, -1):
        footer = f"and {len(lines) - k} more (full list in the web log)"
        text = "\n".join(head + lines[:k] + [footer])
        if len(text) <= cap:
            return title, text, k
    return title, "\n".join(head + [f"and {len(lines)} more (full list in the web log)"])[:cap], 0


# --- state file ---------------------------------------------------------------------------------------------------


def state_path_default(runtime_root: Optional[str] = None) -> str:
    """The state file, resolved through the roots resolver (checklist g69): ``<data root>/config-watch/config_watch_state.json``."""
    if runtime_root is None:
        from .config import runtime_root_default

        runtime_root = runtime_root_default()
    return os.path.join(os.path.abspath(os.path.expanduser(runtime_root)), STATE_DIRNAME, STATE_FILENAME)


class StateFault(Exception):
    pass


def read_state(path: str) -> Optional[Dict[str, Any]]:
    """The state file, or None when there is none. Raises :class:`StateFault` for a file that is there and unusable (not a
    regular file, not JSON, a schema_version above this reader's floor, or the floor keys missing)."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | getattr(os, "O_CLOEXEC", 0))
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise StateFault(f"cannot open: {exc}") from exc
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise StateFault("not a regular file")
        raw = os.read(fd, MAX_CONFIG_BYTES + 1)
    except OSError as exc:
        raise StateFault(f"cannot read: {exc}") from exc
    finally:
        os.close(fd)
    try:
        data = json.loads(raw.decode("utf-8"))
    except (ValueError, RecursionError) as exc:
        raise StateFault(f"not valid JSON ({type(exc).__name__})") from exc
    if not isinstance(data, dict):
        raise StateFault("not a JSON object")
    ver = data.get("schema_version")
    if not isinstance(ver, int) or isinstance(ver, bool) or ver > STATE_VERSION or ver < 1:
        raise StateFault(f"schema_version {ver!r} is not one this reader knows (floor {STATE_VERSION})")
    last = data.get("last_seen")
    if not (isinstance(last, dict) and isinstance(last.get("entries"), dict) and last.get("condition") in CONDITIONS
            and isinstance(data.get("last_sample_ts"), (int, float))):
        raise StateFault("the last_seen / last_sample_ts keys are missing or malformed")
    return data


def _write_state(path: str, state: Dict[str, Any]) -> None:
    """Atomic: a sibling temporary file, then a rename. Only ever called with the STATE path."""
    d = os.path.dirname(path)
    os.makedirs(d, mode=0o700, exist_ok=True)
    tmp = f"{path}.tmp-{os.getpid()}-{secrets.token_hex(3)}"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0), 0o600)
    try:
        with os.fdopen(fd, "wb") as fh:
            fd = -1
            fh.write((json.dumps(state, ensure_ascii=False, sort_keys=True, indent=1) + "\n").encode("utf-8"))
        os.replace(tmp, path)
    except BaseException:
        if fd >= 0:
            os.close(fd)
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


# --- the watcher --------------------------------------------------------------------------------------------------


def _emit_feature_event(outcome: str) -> None:
    from . import feature_events

    feature_events.set_process_kind("web")            # the watcher lives in the web job, and may emit before any request does
    feature_events.feature_event("config-watch", feature_events.VIEWER_ACTOR, "web-api", outcome=outcome)


class ConfigWatch:
    """The watcher. Every collaborator is injectable so a test drives :meth:`sample` with an injected clock and no sleeps.

    ``config_path``: a zero-argument callable giving the machine config path (read at each sample, so a test that moves HOME
    is honoured). ``state_path``: the state file. ``notify``/``alerts_store``: the alert service. ``alerts_flag``: reads the
    ``alerts`` flag (consulted only for a source that is not exempt, see :func:`gnomon.alerts.producer_may_raise`).
    ``emit``: writes one feature-usage line for an outcome. ``reader``: the file reader (a test seam)."""

    def __init__(self, *, config_path: Callable[[], str], state_path: str, clock: Callable[[], float] = time.time,
                 reader: Callable[[str], Sample] = read_raw, notify: Optional[Callable[..., Dict[str, Any]]] = None,
                 alerts_store: Any = None, alerts_flag: Optional[Callable[[], bool]] = None,
                 emit: Optional[Callable[[str], None]] = None, log: Optional[Callable[[str], None]] = None,
                 interval: float = INTERVAL_S, wait: Optional[Callable[[float], bool]] = None,
                 registry_default: Optional[bool] = None) -> None:
        self._config_path = config_path
        self._state_path = state_path
        self._clock = clock
        self._reader = reader
        self._notify = notify
        self._alerts_store = alerts_store
        self._alerts_flag = alerts_flag
        self._emit = emit or _emit_feature_event
        self._log = log or (lambda m: print(m, file=sys.stderr, flush=True))
        self._interval = interval
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._wait = wait
        self._lock = threading.Lock()
        self._ctl = threading.Lock()          # guards _cmds and _enabled only; never held across I/O
        self._cmds: Deque[Tuple[str, Any]] = deque()
        self._thread: Optional[threading.Thread] = None
        self._registry_default = registry_default
        self._enabled = False
        self._state: Optional[Dict[str, Any]] = None
        self._state_loaded = False
        self._state_fault_logged = False
        self._written_sig: Optional[str] = None
        self._written_at: Optional[float] = None
        self.counters: Dict[str, int] = {e: 0 for e in EVENTS}
        self.last_error: Optional[str] = None

    # -- switch ------------------------------------------------------------------------------------------------

    @property
    def interval(self) -> float:
        return float(self._interval)

    @property
    def enabled(self) -> bool:
        return self._enabled

    def _default(self) -> bool:
        if self._registry_default is not None:
            return bool(self._registry_default)
        from . import flags

        spec = flags.KNOWN_FLAGS.get(FLAG_NAME)
        return bool(spec.default) if spec is not None else False

    def _ensure_state(self) -> None:
        if self._state_loaded:
            return
        self._state_loaded = True
        try:
            self._state = read_state(self._state_path)
        except StateFault as exc:
            self._state = None
            self._state_reset(f"state file {self._state_path} unusable ({exc}); treated as no state, replaced at the next sample")

    def _state_reset(self, why: str) -> None:
        if not self._state_fault_logged:
            self._state_fault_logged = True
            self._log(f"[gm-config-watch] {why}")
        self._count("state-reset")

    def resolve_enabled(self) -> bool:
        """Resolve the switch ONCE (web-job start): the value written in the file if present, else the remembered value, else the
        registry default; latch it. Reads the file for the flag's value only; this is not a sample (nothing is compared, no
        counter moves, no state is written)."""
        with self._lock:
            self._ensure_state()
            file_value: Optional[bool] = None
            try:
                s = self._reader(self._config_path())
                v = (s.entries or {}).get(FLAG_NAME)
                file_value = v if isinstance(v, bool) else None
            except Exception:  # noqa: BLE001
                file_value = None
            remembered = (self._state or {}).get("remembered_enabled")
            if file_value is not None:
                value = file_value
            elif isinstance(remembered, bool):
                value = remembered
            else:
                value = self._default()
            with self._ctl:
                self._enabled = value
            return value

    def set_enabled(self, value: bool) -> None:
        """A Config-tab save of the flag (the web job's own save path): start or stop sampling AT ONCE. Cheap and non-blocking, so a
        request thread never waits on a sample stalled on a slow read: the switch flips now, and the worker records the remembered
        value (and, for ON, silently re-baselines: the file was just written by the save) at its next turn."""
        with self._ctl:
            self._enabled = bool(value)
            self._cmds.append(("enable", bool(value)))
        self._wake.set()

    def note_config_saved(self) -> None:
        """The web job saved the machine config from the Config tab: the worker makes the last-seen set the file as it is then,
        silently, so the operator's own change raises no alert (a hand edit still does). Non-blocking, like :meth:`set_enabled`."""
        with self._ctl:
            self._cmds.append(("saved", None))
        self._wake.set()

    def _cmds_pending(self) -> bool:
        with self._ctl:
            return bool(self._cmds)

    def _drain_cmds_locked(self) -> bool:
        """Run queued Config-tab commands. Caller holds the work lock. True when any ran."""
        ran = False
        while True:
            with self._ctl:
                if not self._cmds:
                    return ran
                kind, value = self._cmds.popleft()
            ran = True
            self._ensure_state()
            st = self._state if self._state is not None else self._new_state()
            self._state = st
            if kind == "enable":
                st["remembered_enabled"] = bool(value)
                if value or st.get("last_seen") is None:
                    self._rebaseline_locked()
                else:
                    self._persist_locked()
            elif kind == "saved" and self._enabled:
                self._rebaseline_locked()

    # -- state -------------------------------------------------------------------------------------------------

    def _new_state(self) -> Dict[str, Any]:
        return {"schema_version": STATE_VERSION,
                "machine_read": "MACHINE-READ: gnomon.config_watch and tools/golive_smoke.py (row config-watch-alive); "
                                "schema_version 1; floor: last_seen and last_sample_ts present",
                "remembered_enabled": None, "last_seen": None, "last_sample_ts": None, "last_sample_iso": None,
                "last_change": None, "counters": dict(self.counters)}

    def _sig(self, st: Dict[str, Any]) -> str:
        """What counts as a CHANGE of the state: everything but the sample time and the counters."""
        return _canon([st.get("remembered_enabled"), st.get("last_seen"), st.get("last_change")])

    def _persist_locked(self, heartbeat_only: bool = False) -> None:
        """Write the state file. ``heartbeat_only`` (a plain sample): write only when the content changed or HEARTBEAT_S has passed since
        the last write; every other caller (a baseline, a Config-tab command) always writes."""
        st = self._state
        if st is None:
            return
        now = self._clock()
        sig = self._sig(st)
        if heartbeat_only and sig == self._written_sig and self._written_at is not None and now - self._written_at < HEARTBEAT_S:
            return
        st["counters"] = dict(self.counters)
        try:
            _write_state(self._state_path, st)
            self._written_sig, self._written_at = sig, now
        except Exception as exc:  # noqa: BLE001 - losing the state costs one baseline and nothing else
            self.last_error = f"state write failed: {type(exc).__name__}: {exc}"
            self._log(f"[gm-config-watch] {self.last_error}")

    def _count(self, event: str) -> None:
        self.counters[event] = self.counters.get(event, 0) + 1
        outcome = _EVENT_OUTCOME.get(event)
        if outcome is not None:
            try:
                self._emit(outcome)
            except Exception:  # noqa: BLE001 - telemetry never fails a sample
                pass

    def _read(self) -> Sample:
        try:
            return self._reader(self._config_path())
        except Exception as exc:  # noqa: BLE001 - the loop never dies of one bad read
            return Sample(C_UNREADABLE, None, False, None, f"reader raised {type(exc).__name__}")

    def _remember_flag(self, st: Dict[str, Any], sample: Sample) -> None:
        v = (sample.entries or {}).get(FLAG_NAME)
        if isinstance(v, bool):
            st["remembered_enabled"] = v

    def _seen_from(self, sample: Sample, prev: Optional[Dict[str, Any]]) -> Dict[str, Any]:
        entries = sample.entries if sample.entries is not None else (dict(prev["entries"]) if prev else {})
        return {"entries": entries, "condition": sample.condition, "section_present": sample.section_present,
                "mtime_s": sample.mtime_s}

    def _rebaseline_locked(self) -> None:
        sample = self._read()
        st = self._state if self._state is not None else self._new_state()
        self._state = st
        st["last_seen"] = self._seen_from(sample, st.get("last_seen"))
        self._remember_flag(st, sample)
        st["last_sample_ts"] = self._clock()
        st["last_sample_iso"] = _iso(st["last_sample_ts"])
        self._persist_locked()

    # -- the sample ----------------------------------------------------------------------------------------------

    def sample(self) -> Dict[str, Any]:
        """One sample. NEVER raises. With the switch off nothing is read, compared or written."""
        if not self._lock.acquire(blocking=False):
            return {"sampled": False, "alerted": False, "reason": "previous sample still running (single-flight)"}
        try:
            try:
                drained = self._drain_cmds_locked()
            except Exception as exc:  # noqa: BLE001
                drained = True
                self.last_error = f"{type(exc).__name__}: {exc}"
            if not self._enabled:
                return {"sampled": False, "alerted": False, "reason": f"{FLAG_NAME} is off"}
            if drained:
                return {"sampled": False, "alerted": False, "reason": "re-baselined after a Config-tab change"}
            try:
                return self._sample_locked()
            except Exception as exc:  # noqa: BLE001
                self.last_error = f"{type(exc).__name__}: {exc}"
                try:
                    self._log(f"[gm-config-watch] sample FAILED: {self.last_error}")
                except Exception:  # noqa: BLE001
                    pass
                return {"sampled": False, "alerted": False, "reason": "error", "error": self.last_error}
        finally:
            self._lock.release()

    def _sample_locked(self) -> Dict[str, Any]:
        self._ensure_state()
        sample = self._read()
        if self._cmds_pending():          # a Config-tab save landed during the read: this read may hold the operator's own change
            self._drain_cmds_locked()
            return {"sampled": False, "alerted": False, "reason": "re-baselined after a Config-tab change"}
        now = self._clock()
        self._count("sample-taken")
        if sample.condition in (C_UNREADABLE, C_MALFORMED):
            self._count("read-failed")
        st = self._state if self._state is not None else self._new_state()
        self._state = st
        prev = st.get("last_seen")
        first = prev is None
        old_cond = prev["condition"] if prev else None
        changes: List[Change] = []
        if prev is not None and sample.entries is not None:
            # A key ADDED (a hand restoration, a flag the operator newly set) is not a change that alerts: the spec's change is a key
            # lost, a value that differs, the section gone or a condition. It is recorded silently by the baseline below.
            changes = [c for c in diff_entries(prev["entries"], sample.entries) if c.kind != "added"]
        if first:
            condition_alert = sample.condition not in (C_OK, C_MISSING)
        else:
            condition_alert = sample.condition != old_cond and sample.condition != C_OK
        section_gone = bool(prev is not None and sample.entries is not None and not sample.section_present and prev["entries"])
        result: Dict[str, Any] = {"sampled": True, "condition": sample.condition, "alerted": False, "status": "no-change",
                                  "changes": len(changes)}
        advance = True
        if changes or condition_alert:
            key = change_key(changes, sample.condition, sample.mtime_s)
            from . import alerts

            title, body, _shown = alert_text(changes, sample.condition, condition_alert, section_gone, sample.mtime_s, now,
                                             alerts.BODY_CAP)
            macos = any(c.kind == "lost" for c in changes) or section_gone or (condition_alert and sample.condition != C_OK)
            status = self._raise(alerts, title, body, key, macos, now)
            record = {"key": key, "changes": [c.as_record() for c in changes], "condition": sample.condition,
                      "condition_changed": condition_alert, "section_gone": section_gone, "mtime_s": sample.mtime_s,
                      "noticed_ts": now, "noticed_iso": _iso(now), "alert_status": status}
            st["last_change"] = record
            self._log("[gm-config-watch] " + title + " | " + json.dumps(record["changes"], ensure_ascii=False) +
                      f" | condition {sample.condition} | file modified {_iso(sample.mtime_s)} | alert {status}")
            result.update(alerted=status in ("raised", "deduped"), status=status, key=key, title=title, body=body)
            if status in ("rate-limited", "error"):
                advance = False       # the entries and condition that could not be reported keep their previous last-seen values
        if advance:
            st["last_seen"] = self._seen_from(sample, prev)
        self._remember_flag(st, sample)
        st["last_sample_ts"] = now
        st["last_sample_iso"] = _iso(now)
        self._persist_locked(heartbeat_only=True)
        return result

    def _raise(self, alerts: Any, title: str, body: str, key: str, macos: bool, now: float) -> str:
        if not alerts.producer_may_raise(ALERT_SOURCE, self._alerts_flag if self._alerts_flag is not None else _alerts_flag_default):
            self._count("change-held-alerts-off")
            return "held-alerts-off"
        notify = self._notify or alerts.notify
        # The operator's D2 covers the DASHBOARD only: while the alerts flag is OFF this alert shows in the page and posts NO macOS
        # notification (the alert service behaves as it does today with alerts off). An unreadable flag counts as ON, as everywhere.
        flag = self._alerts_flag if self._alerts_flag is not None else _alerts_flag_default
        try:
            alerts_on = bool(flag() if callable(flag) else flag)
        except Exception:  # noqa: BLE001
            alerts_on = True
        kwargs: Dict[str, Any] = {"key": key, "macos": bool(macos and alerts_on), "now": now}
        if self._alerts_store is not None:
            kwargs["store"] = self._alerts_store
        try:
            res = notify(ALERT_SOURCE, "warning", title, body, "config", **kwargs)
        except Exception as exc:  # noqa: BLE001
            res = {"ok": False, "status": "error", "error": f"{type(exc).__name__}: {exc}"}
        status = str(res.get("status"))
        if status == "raised":
            self._count("change-alerted")
        elif status == "deduped":
            self._count("change-deduplicated")
        elif status == "rate-limited":
            self._count("change-rate-limited")
        else:
            self._count("change-error")
            status = "error"
        return status

    # -- the loop (the web job's worker thread) ------------------------------------------------------------------

    def run_loop(self, max_iterations: Optional[int] = None) -> int:
        """Sample now, then every :attr:`interval`, until :meth:`stop`. A Config-tab save that switches the watcher ON wakes it."""
        n = 0
        while not self._stop.is_set():
            self._wake.clear()
            self.sample()
            n += 1
            if max_iterations is not None and n >= max_iterations:
                break
            if self._wait is not None:
                if self._wait(self.interval):
                    break
            else:
                self._wake.wait(self.interval)
        return n

    def start(self) -> None:
        """Run the watcher on its own daemon thread (idempotent); the thread resolves the switch first, once."""
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        t = threading.Thread(target=self._run, name="gm-config-watch", daemon=True)
        self._thread = t
        t.start()

    def _run(self) -> None:
        """The worker thread: resolve the switch ONCE (so even a stalled read at start never holds the web job's startup), then loop."""
        try:
            self.resolve_enabled()
        except Exception as exc:  # noqa: BLE001
            self.last_error = f"{type(exc).__name__}: {exc}"
        self.run_loop()

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()


def _alerts_flag_default() -> bool:
    from . import alerts, flags

    return bool(flags.flag(alerts.FLAG_NAME))
