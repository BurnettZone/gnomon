"""Is a permission box up on the session's terminal right now? Read off a rendered virtual screen.

The harness feeds the session's PTY output to a small terminal emulator (pyte, behind the tiny interface below) and asks ONE
question of the screen it draws: is the permission box on it? Three answers, never two:

* ``UP``      the box's shape (the line "Do you want to proceed?", an option row "1." and the footer "Esc to cancel") is on the
              screen with no input frame below the question line;
* ``NOTUP``   the screen shows no box (an input frame is under the question, or there is no box-like text at all);
* ``UNKNOWN`` the harness cannot tell (the renderer raised, the PTY size is not known, a synchronized update stayed open past
              1 s, or part of the box's shape is on screen without the rest and without a frame under it). UNKNOWN is a HOLD,
              never a release: the one thing this module must not do is read a box that is up as "not up".

The rule is the one in the spec ``gnomon:`` (rule-sentence-1 to 3). It judges the
screen and nothing else: no transcript, no keystroke, no clock about who answered. A clock appears in exactly one place: after a
box LEAVES the screen a write waits :data:`CLEAR_WAIT_S` seconds (counted from the moment the screen first read not-up), so the
gap between two separate boxes (measured 1.2 to 1.6 s) is covered. No clock ever ends a hold.

Placement: this module is imported by ``modal_prompt.ModalGuard`` ONLY when the flag ``box_by_screen`` is ON, and pyte is imported
lazily inside :func:`load_pyte` (so with the flag OFF nothing here is imported and pyte is never imported). Nothing a hook entry
module imports reaches this module (g48e; (test not in this release) pins it).

Stdlib plus pyte and wcwidth (unvendored, pinned in pyproject.toml, extra ``box-screen``).
"""

from __future__ import annotations

import re
from typing import Any, Callable, List, NamedTuple, Optional, Tuple

UP = "up"
NOTUP = "notup"
UNKNOWN = "unknown"

#: THE closed list of cause codes the log and the alert use (fail-cause-codes). A new reason for a hold or
#: for UNKNOWN adds a code HERE and a test ((test not in this release)) fails on an unlisted code.
CAUSE_BOX_UP = "box-up"
CAUSE_RENDERER_ERROR = "renderer-error"
CAUSE_SIZE = "size"
CAUSE_SYNC_OPEN = "sync-open"
CAUSE_PARTIAL_SHAPE = "partial-shape"
CAUSE_OTHER_HOLD = "other-hold"
CAUSE_CODES = (CAUSE_BOX_UP, CAUSE_RENDERER_ERROR, CAUSE_SIZE, CAUSE_SYNC_OPEN, CAUSE_PARTIAL_SHAPE, CAUSE_OTHER_HOLD)

#: A synchronized update (ESC [ ? 2026 h ... l) open longer than this reads UNKNOWN (cause sync-open). A CHOSEN bound, 27 times the
#: longest block measured (37 ms), not itself a measured one.
SYNC_BOUND_S = 1.0
#: After a box leaves the screen no harness line is written for this long, counted from the moment the screen first read not-up.
#: Chosen to cover the 1.2 to 1.6 s gap between two separate boxes with a margin; revisited when a logged gap exceeds 2.5 s.
CLEAR_WAIT_S = 3.0
#: box-up-after-release is logged when a box (or UNKNOWN) follows a release within this many seconds. A logging window only.
RELEASE_LOG_WINDOW_S = 10.0

QUESTION = "Do you want to proceed?"
FOOTER = "Esc to cancel"
_MAX_ROWS_UNDER_QUESTION = 7
_FOOTER_TAIL_ROWS = 2

#: ESC [ then one of < > = then digits and semicolons then a letter: terminal protocol queries and keyboard-mode switches. pyte would
#: draw the final letter (the "u" of ESC [ < u) on the option row, so they are removed before it sees them.
_KITTY = re.compile(rb"\x1b\[[<>=][0-9;]*[a-zA-Z]")
_MARK = re.compile(rb"\x1b\[\?(2026|1049|1047|47)([hl])")
_OPT = re.compile(r"^\s*(❯\s*)?1\.\s+\w")
#: an input frame: a rule of 20 or more "─", or a row that starts "❯" at column 0 and is not followed (after optional spaces) by a
#: digit and a point (so an option row at column 0, "❯ 1. Yes", is not mistaken for a frame).
_FRAME = re.compile(r"^\s*─{20,}|^❯(?!\s*\d\.)")
_RULE = re.compile(r"^\s*─{20,}")
#: What ends a recovery (a design ruling of 2026-11-06): a FULL REPAINT that began after the fault, never partial
#: diffs painted onto a reset screen. MEASURED on the five captures and the two status-line runs: the only whole-screen erase after the
#: start-up one is the repaint Claude Code makes after a resize (r1, twice: ``ESC[?2026h ESC[2J ESC[H`` opening ONE synchronized-update
#: block that rewrites the screen and closes with ``ESC[?2026l``); no ordinary frame, box or answer contains ``ESC[2J``. So a full
#: repaint is "a synchronized-update block that contains ESC[2J", opened after the fault, judged at its close. ``ESC[H`` with an erase to
#: the end of the screen was NOT seen in any capture and is not used.
FULL_REPAINT_ERASE = b"\x1b[2J"
_ESC_COMPLETE = re.compile(rb"\x1b\[[0-9;?<>=]*[ -/]*[@-~]")

#: The sequences pyte 0.8.2 cannot take (F-4). pyte passes a private ``?`` prefix to the handler of the final letter, and the
#: handlers of these finals do not accept it: ``TypeError`` on every occurrence, however the parameters read (measured on the real
#: ``_Screen`` over 17 parameter forms: ``@ A B C D E F G H L M P X a d e f g m r``; ``CSI ? 4 m``, the modifyOtherKeys query, is the one
#: that was met). ``J`` and ``K`` take it only with the erase parameters they define (J 0 to 3, K 0 to 2) and raise on any other. pyte
#: has no intermediate bytes at all (``CSI SP q`` the cursor style, ``CSI ! p`` the soft reset, ``CSI ? 25 $ p``): it raises on some and
#: draws the final letter on the screen for the rest. None of these draws anything a real terminal would, so each is removed before pyte
#: sees it, exactly like the keyboard-mode forms of ``_KITTY``. ``h l n c u s t i`` and the other finals that never raised are kept.
_PRIVATE_RAISES = rb"@ABCDEFGHLMPXadefgmr"
_UNSUPPORTED = re.compile(rb"\x1b\[(?:\?[0-9;]*(?:[" + _PRIVATE_RAISES + rb"JK])|\??[0-9;]*[ -/]+[@-~])")
_SELECTIVE_ERASE_OK = {b"J": (b"", b"0", b"1", b"2", b"3"), b"K": (b"", b"0", b"1", b"2")}


def _drop_unsupported(m: "re.Match[bytes]") -> bytes:
    seq = m.group(0)
    final = seq[-1:]
    if final in (b"J", b"K") and seq[2:3] == b"?" and not re.search(rb"[ -/]", seq[2:-1]):
        if seq[3:-1] in _SELECTIVE_ERASE_OK[final]:
            return seq                                        # a selective erase pyte takes
    return b""

PYTE_PIN = "pyte==0.8.2"
FIX_TEXT = ("install pyte 0.8.2 and wcwidth (pip install 'pyte==0.8.2' wcwidth, or pip install -e '.[box-screen]'), "
            "or switch the flag box_by_screen off")


class RendererUnavailable(ValueError):
    """The renderer cannot be imported. Raised at launch with the flag ON; the launch is refused (never a silent flag-off)."""


def load_pyte() -> Any:
    """Import pyte (and wcwidth, which it needs). The ONE place either is imported."""
    import wcwidth  # noqa: F401  (pyte needs it; import it here so the failure names the right module)
    import pyte

    return pyte


def require_renderer() -> None:
    """Raise :class:`RendererUnavailable` naming the failing import and the fix, or return."""
    try:
        load_pyte()
    except Exception as exc:  # noqa: BLE001 - ImportError or anything a broken install raises
        raise RendererUnavailable(
            f"the screen renderer cannot be imported ({type(exc).__name__}: {exc}); to start this session {FIX_TEXT}") from exc


class Reading(NamedTuple):
    """What the screen says now. ``cause`` is a code from :data:`CAUSE_CODES` for UP and UNKNOWN, ``None`` for NOTUP.
    ``left_at``: the ``now`` of the moment the screen FIRST read not-up after the box (``None`` while up or UNKNOWN, ``-inf`` if no
    box has been seen)."""
    state: str
    cause: Optional[str]
    left_at: Optional[float]


class _PyteRenderer:
    """The small interface to the emulator (feed bytes, resize, read the rows, reset): a different renderer is a swap behind it. A
    swapped renderer must pass every capture replay and every constructed screen before use."""

    def __init__(self, rows: int, cols: int) -> None:
        pyte = load_pyte()

        class _Screen(pyte.Screen):
            # the emulator must never answer the child: its replies would be typed into the PTY (write_process_input is
            # also never wired to the PTY; these overrides make the replies not exist at all)
            def __init__(self, *a: Any, **k: Any) -> None:
                super().__init__(*a, **k)
                self.replies: List[str] = []

            def write_process_input(self, data: str) -> None:
                self.replies.append(data)

            def report_device_status(self, *a: Any, **k: Any) -> None:
                pass

            def report_device_attributes(self, *a: Any, **k: Any) -> None:
                pass

            def set_title(self, *a: Any, **k: Any) -> None:
                pass

            def set_icon_name(self, *a: Any, **k: Any) -> None:
                pass

        self._pyte = pyte
        self._cls = _Screen
        self._wcwidth = __import__("wcwidth").wcwidth
        self.main = _Screen(cols, rows)
        self.alt = _Screen(cols, rows)
        self._sm = pyte.ByteStream(self.main)
        self._sa = pyte.ByteStream(self.alt)
        self.active = "main"
        #: the rendered rows of each screen, refreshed ONLY for the lines pyte marks dirty (a full ``display`` per chunk cost about
        #: 1.7 ms; a changed line costs microseconds). ``changed`` tells the reader whether the rows differ from the last ``rows()``.
        self._cache: dict = {"main": None, "alt": None}
        self._last_read = None
        self.changed = True

    def screen(self) -> Any:
        return self.alt if self.active == "alt" else self.main

    def feed(self, data: bytes) -> None:
        (self._sa if self.active == "alt" else self._sm).feed(data)

    def switch(self, to_alt: bool) -> None:
        self.active = "alt" if to_alt else "main"
        if to_alt:
            self.alt.reset()      # the alternate screen is cleared on entry (pyte has ONE buffer; this makes it two)

    def resize(self, rows: int, cols: int) -> None:
        self.main.resize(rows, cols)
        self.alt.resize(rows, cols)

    def _render_line(self, scr: Any, y: int) -> str:
        """One row as ``pyte.Screen.display`` renders it (the same wide-character stub skip), except that an EMPTY cell is empty text:
        pyte's own ``display`` raises on the orphaned stub left when half of a wide character is overwritten (``ESC[1;1H漢`` then
        ``ESC[1;1Ha``), and that fault would stick as UNKNOWN on every later feed. pyte's ``display`` is therefore never called on the
        reading path (``full_rows`` is the test oracle only). (test not in this release) compares this against ``display`` after every
        chunk of every capture. KNOWN DIFFERENCE (pyte 0.8.2, pinned by a test, not fixed here): a combining character drawn at column 0
        of a row is merged by pyte into the LAST cell of the PREVIOUS row without marking that row dirty, so this cache keeps the old
        text of that one cell until the row is next drawn; ``display`` shows the merged cell. The rule never keys on a row's last cell
        carrying a combining mark (its tokens are a question, an option number, a footer, runs of the rule character and the prompt
        glyph at column 0), and the pinned test shows the answer does not change."""
        wcw = self._wcwidth
        out = []
        is_wide = False
        line = scr.buffer[y]
        for x in range(scr.columns):
            if is_wide:
                is_wide = False
                continue
            cell = line[x].data
            is_wide = bool(cell) and wcw(cell[0]) == 2        # an empty cell (a stub) is empty text, never an error
            out.append(cell)
        return "".join(out)

    def rows(self) -> List[str]:
        """The active screen's rows (a list the caller must not modify). Sets ``changed``: False only when nothing was drawn on the
        active screen since the last call and the active screen is the one read last."""
        scr = self.screen()
        key = "alt" if self.active == "alt" else "main"
        cache = self._cache[key]
        if cache is None or len(cache) != scr.lines or len(scr.dirty) >= scr.lines:
            cache = [self._render_line(scr, y) for y in range(scr.lines)]
            self._cache[key] = cache
            changed = True
        elif scr.dirty:
            for y in scr.dirty:
                if 0 <= y < scr.lines:
                    cache[y] = self._render_line(scr, y)
            changed = True
        else:
            changed = False
        scr.dirty.clear()
        self.changed = changed or self._last_read != key
        self._last_read = key
        return cache

    def full_rows(self) -> List[str]:
        """pyte's own full rendering of the active screen (the oracle the cache is tested against)."""
        return list(self.screen().display)

    def reply_count(self) -> int:
        return len(self.main.replies) + len(self.alt.replies)


class BoxScreen:
    """The renderer plus the rule. Fed on the terminal thread (``feed``); read by anyone (``read``). No thread, no queue.

    ``size_reader() -> (rows, cols) | None`` is how the virtual screen mirrors the PTY: it is asked at every feed, so every place
    that applies a size to the PTY (launcher._set_default_winsize, the operator-terminal resize in proxy.py) is covered with no
    wiring of its own. ``None`` or an exception = the size is unknown = UNKNOWN (cause size).
    """

    def __init__(self, rows: int = 40, cols: int = 120, *,
                 size_reader: Optional[Callable[[], Optional[Tuple[int, int]]]] = None,
                 renderer_factory: Optional[Callable[[int, int], Any]] = None) -> None:
        self._factory = renderer_factory or _PyteRenderer
        self.rows, self.cols = rows, cols
        self._size_reader = size_reader
        self._size_ok = True
        self._r = self._factory(rows, cols)
        self._eval: Optional[Tuple[str, Optional[str]]] = None
        self._carry = b""
        self._in_sync = False
        self._sync_since: Optional[float] = None
        self._stored = Reading(NOTUP, None, float("-inf"))
        self._recover = False
        self._armed = False           # the open synchronized-update block began while a recovery was pending
        self._blk_2j = False          # ... and has erased the whole screen
        self._full_done = False       # a full repaint that began after the fault has CLOSED
        self._left_at: Optional[float] = float("-inf")
        #: the ``now`` of the last time a box (or UNKNOWN) gave way to NOT UP; ``-inf`` if never. Kept after the next box appears, so
        #: the gap between two boxes can be logged (box-up-after-release).
        self.released_at: float = float("-inf")
        self.errors = 0

    # -- the question asked of one screen -------------------------------------------------------------------------------
    @staticmethod
    def evaluate(lines: List[str]) -> Tuple[str, Optional[str]]:
        """``(state, cause)`` for the rows of one screen (blank rows dropped). The three answers of the rule."""
        ne = [l.rstrip() for l in lines if l.strip()]
        state, cause = BoxScreen._evaluate(ne)
        if state == NOTUP:
            # a NOT UP answer is still UNKNOWN when the last option row and the last footer have no frame below them (the exact
            # question QUOTED above a box of another wording found the box's own top rule as its frame and read NOT UP, silently)
            orow = [k for k, x in enumerate(ne) if _OPT.match(x)]
            frow = [k for k, x in enumerate(ne) if FOOTER in x]
            if orow and frow:
                last = max(orow[-1], frow[-1])
                if not any(_FRAME.match(x) for x in ne[last + 1:]):
                    return UNKNOWN, CAUSE_PARTIAL_SHAPE
        return state, cause

    @staticmethod
    def _evaluate(ne: List[str]) -> Tuple[str, Optional[str]]:
        res: List[str] = []
        for k, l in enumerate(ne):
            if QUESTION not in l:
                continue
            rest = ne[k + 1:]
            if any(_FRAME.match(x) for x in rest):
                res.append("FRAME")
                continue
            opts = [x for x in rest if _OPT.match(x)]
            foot = [x for x in rest[-_FOOTER_TAIL_ROWS:] if FOOTER in x]
            ok = bool(rest) and len(rest) <= _MAX_ROWS_UNDER_QUESTION and bool(opts) and bool(foot)
            res.append("UP" if ok else "FAIL")
        if "UP" in res:                                   # any up question row makes the screen up (a quoted box above a real one)
            return UP, CAUSE_BOX_UP
        if "FAIL" in res:
            return UNKNOWN, CAUSE_PARTIAL_SHAPE
        if res:
            return NOTUP, None                            # every question row has an input frame below it
        # no question row: an option row and the footer without it is a box of unknown wording
        orow = [k for k, x in enumerate(ne) if _OPT.match(x)]
        frow = [k for k, x in enumerate(ne) if FOOTER in x]
        if orow and frow:
            last = max(orow[-1], frow[-1])                # a frame counts only if it lies below BOTH
            if any(_FRAME.match(x) for x in ne[last + 1:]):
                return NOTUP, None
            return UNKNOWN, CAUSE_PARTIAL_SHAPE
        return NOTUP, None

    # -- feeding ---------------------------------------------------------------------------------------------------------
    def _judge(self, size_ok: bool = True) -> Reading:
        if not size_ok:
            # the size is unknown: the data is STILL fed (so no paint is lost), the answer is UNKNOWN, and when the size is known
            # again the hold ends only at the close of a synchronized-update block that erased the screen and BEGAN after the loss,
            # exactly as after a renderer error: a block open now is disarmed, and none is armed while the size stays unknown
            self._recover = True
            self._armed = self._blk_2j = self._full_done = False      # a block open now is not a repaint that began after the loss
            return Reading(UNKNOWN, CAUSE_SIZE, None)
        rows = self._r.rows()
        if self._eval is not None and not getattr(self._r, "changed", True):
            state, cause = self._eval                      # nothing drawn since the last judgement: the same screen, the same answer
        else:
            state, cause = self.evaluate(rows)
            self._eval = (state, cause)
        if self._recover:
            if not self._full_done:
                # after a fault or an unknown size only a full repaint that began afterwards ends the hold: what is on a reset screen
                # is the diffs painted since, and a lone frame-like triple there proves nothing about a box that is still up
                return Reading(UNKNOWN, CAUSE_RENDERER_ERROR, None)
            self._recover = self._full_done = False                # the screen is the terminal's again: the ordinary rule from here
        return Reading(state, cause, None)

    def _sync_size(self) -> bool:
        """Mirror the PTY's size. False = the size is unknown (UNKNOWN, cause size)."""
        rd = self._size_reader
        if rd is None:
            return self._size_ok
        try:
            sz = rd()
            if not sz or int(sz[0]) <= 0 or int(sz[1]) <= 0:
                self._size_ok = False
                return False
            rows, cols = int(sz[0]), int(sz[1])
            if (rows, cols) != (self.rows, self.cols):
                self._r.resize(rows, cols)
                self.rows, self.cols = rows, cols
            self._size_ok = True
            return True
        except Exception:  # noqa: BLE001 - a resize that raises is an unknown size
            self._size_ok = False
            return False

    def resize(self, rows: int, cols: int) -> None:
        """Explicit resize (tests, and any caller that is told a size rather than reading it). A resize that raises = size unknown."""
        try:
            self._r.resize(int(rows), int(cols))
            self.rows, self.cols = int(rows), int(cols)
            self._size_ok = True
        except Exception:  # noqa: BLE001
            self._size_ok = False

    def feed(self, data: bytes, now: float) -> Reading:
        """Feed one piece of PTY output and return the stored reading. Never raises: any exception is UNKNOWN (renderer-error)."""
        try:
            size_ok = self._sync_size()
            buf = self._carry + data
            cut = buf.rfind(b"\x1b")
            if cut != -1 and cut > len(buf) - 24 and not _ESC_COMPLETE.match(buf, cut):
                self._carry, buf = buf[cut:], buf[:cut]      # an unfinished escape sequence waits for the next piece
            else:
                self._carry = b""
            buf = _UNSUPPORTED.sub(_drop_unsupported, _KITTY.sub(b"", buf))
            pos = 0
            for mm in _MARK.finditer(buf):
                self._scan_erase(buf[pos:mm.start()])
                self._r.feed(buf[pos:mm.start()])
                pos = mm.end()
                mode, f = mm.group(1), mm.group(2)
                if mode == b"2026":
                    if f == b"h":
                        if not self._in_sync:                    # the 1 s counts from the FIRST open: a repeated h does not restart it
                            self._sync_since = now
                            self._armed, self._blk_2j = self._recover and size_ok, False       # armed only while the size is known
                        self._in_sync = True
                    else:
                        self._in_sync, self._sync_since = False, None
                        if self._armed and self._blk_2j:
                            self._full_done = True               # a full repaint, begun after the fault, is complete
                        self._armed = self._blk_2j = False
                        self._set(self._judge(size_ok), now)
                else:
                    self._r.switch(f == b"h")
            self._scan_erase(buf[pos:])
            self._r.feed(buf[pos:])
            if not self._in_sync or not size_ok:
                self._set(self._judge(size_ok), now)
            elif self._sync_since is not None and now - self._sync_since > SYNC_BOUND_S:
                self._set(Reading(UNKNOWN, CAUSE_SYNC_OPEN, None), now)
        except Exception:  # noqa: BLE001 - the renderer raised: the screen is lost, so the answer is UNKNOWN, never "no box"
            self.errors += 1
            try:
                self._r = self._factory(self.rows, self.cols)       # a reset screen is blank: UNKNOWN until a repaint is judged
                self._eval = None
            except Exception:  # noqa: BLE001
                pass
            self._in_sync, self._sync_since, self._carry, self._recover = False, None, b"", True
            self._armed = self._blk_2j = self._full_done = False
            self._set(Reading(UNKNOWN, CAUSE_RENDERER_ERROR, None), now)
        return self._stored

    def _scan_erase(self, seg: bytes) -> None:
        """Note an erase of the whole screen inside a synchronized-update block that began while a recovery was pending."""
        if self._armed and self._in_sync and FULL_REPAINT_ERASE in seg:
            self._blk_2j = True

    def _set(self, rd: Reading, now: float) -> None:
        if rd.state != NOTUP:
            self._left_at = None
        elif self._left_at is None:
            self._left_at = now                               # the moment the screen FIRST read not-up after the box
            self.released_at = now
        self._stored = Reading(rd.state, rd.cause, self._left_at if rd.state == NOTUP else None)

    # -- reading ---------------------------------------------------------------------------------------------------------
    def read(self, now: float) -> Reading:
        """The stored reading. A synchronized update left open past the bound turns it UNKNOWN even with no new bytes."""
        if self._in_sync and self._sync_since is not None and now - self._sync_since > SYNC_BOUND_S \
                and not (self._stored.state == UNKNOWN and self._stored.cause == CAUSE_SYNC_OPEN):
            self._set(Reading(UNKNOWN, CAUSE_SYNC_OPEN, None), now)      # the leaving clock is reset: UNKNOWN is not "left"
        return self._stored

    def may_write(self, now: float, wait: float = CLEAR_WAIT_S) -> bool:
        """True only when the screen reads not-up and has done so for ``wait`` seconds (counted from the transition)."""
        rd = self.read(now)
        if rd.state != NOTUP or rd.left_at is None:
            return False
        return (now - rd.left_at) >= wait

    def reply_count(self) -> int:
        """Bytes-replies the emulator tried to send (must stay 0: the emulator never answers the child)."""
        try:
            return self._r.reply_count()
        except Exception:  # noqa: BLE001
            return 0


def pty_size_reader(master_fd: int) -> Callable[[], Optional[Tuple[int, int]]]:
    """A size reader for a PTY master fd: ``TIOCGWINSZ`` on it, ``(rows, cols)`` or ``None`` when it cannot be read or is 0 by 0."""
    def _read() -> Optional[Tuple[int, int]]:
        import fcntl
        import struct
        import termios

        try:
            rows, cols, _x, _y = struct.unpack("HHHH", fcntl.ioctl(master_fd, termios.TIOCGWINSZ, b"\x00" * 8))
        except (OSError, ValueError):
            return None
        return (rows, cols) if rows > 0 and cols > 0 else None

    return _read


# --- the launch refusal (flag ON, renderer not importable) ------------------------------------------------------------------

LAUNCH_REFUSED_FILE = "launch-refused.jsonl"


def record_launch_refusal(instance_id: str, error: str, *, alerts_dir: str, alerts_on: bool,
                          now: Optional[float] = None) -> dict:
    """Leave the two records of a refused launch. At this point NO session, gate or session log exists, so nothing depends on one:

    (a) ONE line appended to ``launch-refused.jsonl`` in the alerts data root (fields ts, instance, import, fix), written whether or
        not the alerts flag is ON (it is where the 12-hour watch reads when no alert is raised);
    (b) with the alerts flag ON, one ``error`` alert, source ``launcher:<instance>``, key ``launch-refused:<instance>``, body naming
        the failing import and the fix.

    ``alerts.notify`` does NOT consult the alerts flag (its callers do; this is the caller), so (b) is gated here. Never raises:
    the refusal itself must still happen; a failure to record is returned in the result and printed by the caller."""
    import os
    import time

    out = {"file": None, "alert": None, "errors": []}
    ts = time.time() if now is None else now
    inst = str(instance_id or "unknown")
    try:
        from .. import alerts as _alerts

        store = _alerts.AlertStore(alerts_dir)
        os.makedirs(alerts_dir, mode=0o700, exist_ok=True)
        try:
            with store.locked():
                _alerts._append_jsonl(os.path.join(alerts_dir, LAUNCH_REFUSED_FILE),
                                      {"ts": ts, "instance": inst, "import": str(error)[:300], "fix": FIX_TEXT})
            out["file"] = os.path.join(alerts_dir, LAUNCH_REFUSED_FILE)
        except Exception as exc:  # noqa: BLE001
            out["errors"].append(f"launch-refused.jsonl: {type(exc).__name__}: {exc}")
        if alerts_on:
            try:
                out["alert"] = _alerts.notify(
                    "launcher:" + inst, "error", f"Launch refused for {inst}: screen renderer missing",
                    f"{str(error)[:300]} Fix: {FIX_TEXT}.", None, key="launch-refused:" + inst, store=store, now=ts,
                    macos=False)         # a dashboard alert only: a Mac notification is a second surface
            except Exception as exc:  # noqa: BLE001
                out["errors"].append(f"alert: {type(exc).__name__}: {exc}")
    except Exception as exc:  # noqa: BLE001
        out["errors"].append(f"{type(exc).__name__}: {exc}")
    return out
