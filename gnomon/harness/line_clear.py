r""" the agent's OWN compact and /exit clear the operator's input line and go ahead, and log what they cleared.

Spec: (revision 3). The operator asked that, when something has been entered into the prompt that blocks the command, it is
cleared, saved for review, and the command then goes ahead; and, for a line the
harness cannot read exactly, a best-effort save and then proceed.

This module holds the PURE parts: the flag read, the engage table, the plan, and the append-only file of cleared text. The
decision (box first, then the line) lives in :meth:`gnomon.harness.compact_gate.CompactGate.clear_decision`, because it
needs the gate's dialog reader, its line control and its session directory.

The rules, in the order they apply (spec rule-order):

1. flag OFF, or no dialog reader to ask: nothing here engages; every path is as before (for the ENGAGED commands only; the rest of
   the harness is untouched by this module).
2. a box or dialog is up, or the box reader fails: REFUSED, nothing typed, nothing cleared, nothing saved. The compact
   override does not lift it. A clearing key (ESC) answers a permission box (Esc equals No), so a box is never probed or cleared.
3. the line is empty: proceed exactly as before (no ESC ESC added, no file entry, no X121 record).
4. the line is partial or unknown: SAVE (appended and fsynced to ``operator-line-cleared.jsonl`` in the session directory),
   then CLEAR (ESC ESC through the injector), then the command. If the save fails nothing is cleared or typed.

An unreadable line is saved as far as the tap knows it (``exact`` false and the tap's cause code) and then the command goes
ahead: the unknown part is lost, and the record says so. This file is a DIFFERENT file from ``operator-line-saved.json``, whose
entries the D50 restore machinery puts back: an entry here is never restored.
"""
from __future__ import annotations

import json
import os
import stat
import uuid
from dataclasses import dataclass
from typing import Any, Dict, Optional

#: The flag (registry default OFF). The spec text names it with a legacy prefix in front; the registry's own
#: convention carries no such prefix (every KNOWN_FLAGS key is bare), so the registered name is this one.
FLAG_NAME = "clear_line_for_compact_and_exit"

#: Where the cleared text is kept, in the session directory (the folder that holds ``.claude/injection_log.jsonl``'s session).
CLEARED_FILENAME = "operator-line-cleared.jsonl"

#: The refusal reason when a box or dialog is up (or the reader failed).
REASON_DIALOG_OPEN = "dialog-open"

#: The engage table (spec rule-engage): the ONLY two commands that go ahead over the operator's text. A new row is a new act
#: over his text: it needs his word, a whole-text match and a test for that row (item 5).
COMMAND_COMPACT = "compact"
COMMAND_EXIT = "exit"
ENGAGE_COMMANDS = (COMMAND_COMPACT, COMMAND_EXIT)

#: the whole trimmed text of the one inject that engages.
EXIT_TEXT = "/exit"


def enabled() -> bool:
    """Is the flag on? Read at each use from the machine config and the registry default only (never from a session's
    ``launch.json``, which the session can write). Any failure to read it means OFF."""
    try:
        from .. import flags as _flags

        return bool(_flags.flag(FLAG_NAME))
    except Exception:  # noqa: BLE001 - an unreadable flag is OFF
        return False


def is_exit_text(text: Any) -> bool:
    """True when the WHOLE text, trimmed, is the single line ``/exit``. ``/exitx``, ``/exit now`` and a two-line text whose
    second line is ``/exit`` are not (they stay line-held as today)."""
    return isinstance(text, str) and text.strip() == EXIT_TEXT


@dataclass
class ClearPlan:
    """What the clear will do, decided BEFORE anything is written. ``path`` / ``entry_id`` are set once saved."""

    command: str                      # "compact" or "exit"
    text: str                         # what the tap knows of the line (may be "" when it knows nothing)
    exact: bool                       # True only when the tap knows the whole line
    cause: Optional[str]              # the tap's cause code when not exact (codes only, never text)
    line_state: str                   # "partial" or "unknown" (or "unreadable")
    idle_seconds: Optional[float]
    truncated: bool = False           # the tap kept only the first 64 KiB of a line it could not read exactly
    path: Optional[str] = None
    entry_id: Optional[str] = None
    saved_ts: Optional[float] = None


@dataclass
class ClearDecision:
    """``kind``: ``off`` (flag OFF), ``empty`` (line empty: as today), ``refuse`` or ``clear``."""

    kind: str
    plan: Optional[ClearPlan] = None
    reason: Optional[str] = None
    message: Optional[str] = None


def append_entry(path: str, entry: Dict[str, Any]) -> None:
    """Append ONE JSON line and fsync it before returning (save-before-clear). Raises ``OSError`` on any failure, so the caller
    refuses and clears nothing. Never rewrites or truncates the file: earlier entries are never touched.

    The file is opened ``O_NOFOLLOW`` (a symlink in its place is refused, never written through) and ``O_NONBLOCK`` (a FIFO with no
    reader cannot hang the call), and must then be a REGULAR file: anything else (FIFO, socket, device, directory) is refused."""
    line = (json.dumps(entry, ensure_ascii=False) + "\n").encode("utf-8")
    fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError("%s is not a regular file" % path)
        if os.write(fd, line) != len(line):
            raise OSError("short write to %s" % path)
        os.fsync(fd)
    finally:
        os.close(fd)


#: The most of the cleared file read back to confirm that a remembered entry is still in it (a larger file is read as "not found",
#: which only ever makes the caller save again).
MAX_READBACK_BYTES = 64 * 1024 * 1024


def entry_is_saved(path: str, entry_id: Any, text: str, command: str) -> bool:
    """Is an entry with this id, this text and this command STILL in the file at ``path``? The caller's memory of a save is not
    evidence: the operator may have moved or emptied his file since (P2-1). Never raises; ``False`` on any doubt (absent, not a
    regular file, a symlink, unreadable, too large, no such line), so the caller saves again. The open is ``O_NOFOLLOW`` and
    ``O_NONBLOCK`` and must yield a regular file, so a FIFO or symlink put in its place cannot hang or redirect the read."""
    if not isinstance(entry_id, str) or not entry_id:
        return False
    fd = -1
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size > MAX_READBACK_BYTES:
            return False
        with os.fdopen(fd, "rb", closefd=True) as fh:
            fd = -1
            data = fh.read(MAX_READBACK_BYTES + 1)
        if len(data) > MAX_READBACK_BYTES:
            return False
        for raw in data.splitlines():
            try:
                e = json.loads(raw.decode("utf-8"))
            except ValueError:
                continue
            if isinstance(e, dict) and e.get("id") == entry_id and e.get("text") == text and e.get("command") == command:
                return True
        return False
    except Exception:  # noqa: BLE001 - any doubt means "not saved"
        return False
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass


def new_entry_id(ts: float) -> str:
    return "%r-%s" % (ts, uuid.uuid4().hex[:8])
