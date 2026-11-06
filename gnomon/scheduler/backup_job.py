"""The Backup job kind's spawn helper (spec).

A job of kind ``backup`` is ``{kind: backup, pair: NAME}``. The Scheduler starts ONE program, the Backup plug-in's
``backup.py``, and nothing else: the argv is built here from constants plus the pair name, judged by the Apps exec
check (``appshost.rules.final_check``, interpreter ``-I -B``, root = the plug-in folder), and its judged identities are
re-verified immediately before exec, exactly as ``appshost.host`` does for an action. No job-supplied argv, cwd or env.

Pins (set at the operator's confirm, recomputed before every spawn): sha256 of ``backup.py`` and sha256 of the named
pair's entry in ``data/pairs.json`` together with ``never_backup``.

Exit codes of the plug-in (fixed by the spec): 0 done, 1 failed, 2 refused, 3 already running, 4 in progress.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
from typing import Any, Dict, List, Optional, Tuple

from ..appshost import fsafe as _fsafe
from ..appshost import rules as _rules
from ..appshost.redact import redact_line
from ..appshost.launchd import SAFE_APP_PATH

DEFAULT_PLUGIN_DIR = "~/gnomon-work/private/gnomon-plugins/backup"
PROGRAM = "backup.py"
PAIR_RE = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9_.-]{0,59}\Z")
_LANG_RE = re.compile(r"[A-Za-z0-9_.@-]{1,40}")
DEFAULT_LANG = "en_US.UTF-8"
_INTERPRETERS = ("/Library/Frameworks/Python.framework/Versions/Current/bin/python3", "/opt/homebrew/bin/python3",
                 "/usr/bin/python3")
TAIL_LINES = 20

EXIT_DONE, EXIT_FAILED, EXIT_REFUSED, EXIT_RUNNING, EXIT_IN_PROGRESS = 0, 1, 2, 3, 4


class PinError(Exception):
    """A pinned file cannot be read or does not match. ``which`` is ``backup.py`` or ``pair-entry``."""

    def __init__(self, which: str, why: str) -> None:
        super().__init__(f"{which}: {why}")
        self.which, self.why = which, why


class SpawnRefused(Exception):
    pass


def plugin_dir(configured: Optional[str] = None) -> str:
    return os.path.realpath(os.path.abspath(os.path.expanduser(configured or DEFAULT_PLUGIN_DIR)))


def default_interpreter() -> str:
    """The first interpreter of the fixed list that exists (an absolute path outside the home, as final_check needs)."""
    for p in _INTERPRETERS:
        if os.path.isfile(p) and os.access(p, os.X_OK):
            return p
    raise SpawnRefused("no system interpreter found in the fixed list " + ", ".join(_INTERPRETERS))


def build_argv(interpreter: str, plug: str, pair: str) -> List[str]:
    """The constant argv: [python3, -I, -B, <abs>/backup.py, run, --pair, NAME]."""
    if not PAIR_RE.match(pair or ""):
        raise SpawnRefused(f"not a pair name: {pair!r}")
    return _rules.harden_argv([interpreter, PROGRAM, "run", "--pair", pair], plug)


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _read_pairs(plug: str) -> Dict[str, Any]:
    try:
        with open(os.path.join(plug, "data", "pairs.json"), "rb") as fh:
            doc = json.loads(fh.read())
    except (OSError, ValueError) as exc:
        raise PinError("pair-entry", f"pairs.json cannot be read ({type(exc).__name__})")
    if not isinstance(doc, dict) or not isinstance(doc.get("pairs"), list):
        raise PinError("pair-entry", "pairs.json has no pairs list")
    return doc


def pair_entry(plug: str, pair: str) -> Tuple[Dict[str, Any], List[Any]]:
    doc = _read_pairs(plug)
    for e in doc["pairs"]:
        if isinstance(e, dict) and e.get("name") == pair:
            nb = doc.get("never_backup")
            return e, nb if isinstance(nb, list) else []
    raise PinError("pair-entry", f"pairs.json has no pair named {pair!r}")


def compute_pins(plug: str, pair: str) -> Dict[str, str]:
    """{backup_py_sha256, pair_sha256}. Raises :class:`PinError`."""
    try:
        with open(os.path.join(plug, PROGRAM), "rb") as fh:
            prog = _sha(fh.read())
    except OSError as exc:
        raise PinError("backup.py", f"cannot be read ({type(exc).__name__})")
    entry, never = pair_entry(plug, pair)
    # every top-level key except "pairs" (never_backup, the split-name list, any later key) is read by the plug-in's own checks,
    # so a change to any of them needs a new confirmation; another pair's entry does not
    top = {k: v for k, v in _read_pairs(plug).items() if k != "pairs"}
    body = json.dumps({"pair": entry, "top": top}, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return {"backup_py_sha256": prog, "pair_sha256": _sha(body.encode("ascii"))}


def pins_mismatch(plug: str, pair: str, pinned: Any) -> Optional[str]:
    """None when the files still match the confirmed pins, else ``pin:backup.py`` / ``pin:pair-entry``."""
    if not isinstance(pinned, dict):
        return "pin:missing"
    try:
        now = compute_pins(plug, pair)
    except PinError as exc:
        return "pin:" + exc.which
    if now["backup_py_sha256"] != pinned.get("backup_py_sha256"):
        return "pin:backup.py"
    if now["pair_sha256"] != pinned.get("pair_sha256"):
        return "pin:pair-entry"
    return None


def describe_pair(plug: str, pair: str) -> str:
    """What the confirm view and the presence prompt show: tool, source(s), destination, flags, excludes and never_backup
    (everything the pin covers that he can read). Best effort, never raises."""
    try:
        e, never = pair_entry(plug, pair)
        src = e.get("source")
        src = ", ".join(map(str, src)) if isinstance(src, list) else str(src)
        return (f"{e.get('tool')} {src} -> {e.get('dest')}; flags: {' '.join(map(str, e.get('flags') or [])) or '(none)'}; "
                f"excludes: {', '.join(map(str, e.get('excludes') or [])) or '(none)'}; never backed up: "
                f"{', '.join(map(str, never)) or '(none)'}")
    except Exception:  # noqa: BLE001
        return "(pair not readable)"


def closed_env() -> Dict[str, str]:
    """PATH, HOME (the web job's, so rclone finds its config), LANG. Nothing else is inherited."""
    lang = os.environ.get("LANG", "")
    return {"PATH": SAFE_APP_PATH, "HOME": os.path.expanduser("~"),
            "LANG": lang if _LANG_RE.fullmatch(lang or "") else DEFAULT_LANG}


def start_child(interpreter: str, plug: str, pair: str, log_path: str) -> "subprocess.Popen[bytes]":
    """Judge, re-verify, then exec the constant argv: new session, no stdin, output to ``log_path``, closed env."""
    root = os.path.realpath(plug)
    raw = (interpreter, PROGRAM, "run", "--pair", pair)
    argv = build_argv(interpreter, root, pair)
    try:
        judged = _rules.final_check(argv, raw=raw, n_fixed=len(argv), cwd=root, root=root, where="backup")
        log_fd = _fsafe.open_append_fd(log_path)
        with os.fdopen(log_fd, "ab") as log:
            judged.verify(argv)                                   # identities unchanged since the judgement
            return subprocess.Popen(list(argv), executable=judged.exec_target(), cwd=root, env=closed_env(),
                                    stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
    except _rules.RuleViolation as exc:
        raise SpawnRefused("final check: " + exc.message)


def read_status(plug: str, pair: str) -> Optional[Dict[str, Any]]:
    """The plug-in's status file for the pair, read once; None when absent or unreadable."""
    try:
        with open(os.path.join(plug, "data", "status", pair + ".json"), "rb") as fh:
            doc = json.loads(fh.read())
        return doc if isinstance(doc, dict) else None
    except (OSError, ValueError):
        return None


def lock_held(plug: str, pair: str) -> bool:
    """True when the plug-in's per-pair lock (data/locks/NAME.lock, an flock) is held by a live process. A missing lock file
    counts as not held. Opens read-only, never creates or truncates anything."""
    import fcntl

    try:
        fd = os.open(os.path.join(plug, "data", "locks", pair + ".lock"), os.O_RDONLY | os.O_NONBLOCK)
    except OSError:
        return False
    try:
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        fcntl.flock(fd, fcntl.LOCK_UN)
        return False
    except OSError:
        return True
    finally:
        os.close(fd)


def log_tail(path: str, n: int = TAIL_LINES) -> List[str]:
    """The last ``n`` lines of the child's log, redacted line by line (requirement-log-redaction)."""
    try:
        with open(path, "rb") as fh:
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            fh.seek(max(0, size - 64 * 1024))
            data = fh.read().decode("utf-8", "replace")
    except OSError:
        return []
    return [redact_line(x) for x in data.splitlines()[-n:]]
