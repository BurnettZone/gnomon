"""The DSD engine adapter: Gnomon's DSD answer and persist paths, re-pointed at the standalone ``dsd_engine`` package.

Behind the flag :data:`FLAG` (registry default OFF). With the flag OFF nothing imports this module and Gnomon's own
DSD code runs, byte for byte as before. This is the ONLY Gnomon module that imports ``dsd_engine`` (spec
); nothing imports this module at module level (a test asserts both).

Two paths are re-pointed:

* the web submit (``/api/dsd/submit/{dsd_id}``): :func:`submit` runs the unchanged :class:`DsdTabController.submit` with a
  round-trip object (:class:`EngineRoundTrip`) whose ``answer`` records the answer through ``DsdEngine.answer`` instead of
  Gnomon's own writer. The engine is built with channel ``"web"`` and the in-tab submit proof as its answer gate, so a
  recorded answer carries ``recorded-via: web-presence-check``. Every response shape is the one the route returns today.
* the hub's DSD store (``send_dsd_for_human_review``): :class:`EngineDSDStore` files a plain markdown DSD through
  ``DsdEngine.create``; any other payload (a generic object, or a record with ``extra`` keys) goes to Gnomon's own store.

NOT re-pointed (reads stay on Gnomon's inbox, which reads the same files): /api/dsd/list, present, browse, id-lookup,
status, notices, arrivals, documents/open, activity. The notice queue and injection stay Gnomon's and are driven from the
engine's ``on_answered`` hook.

When ``dsd_engine`` is not importable :func:`available` is False and every caller keeps Gnomon's own path, whatever the
flag says.
"""

from __future__ import annotations

import copy
import sys
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

from .dsd.model import answer_is_complete, enforce_single_select
from .dsd.persist import DsdMintRefused
from .dsd.roundtrip import CompleteResult

try:                                           # the engine is OPTIONAL: its absence is a normal state, not an error
    import dsd_engine as _engine
    IMPORT_ERROR = ""
except ImportError as _exc:                    # pragma: no cover - exercised by a test through a blocker
    _engine = None
    IMPORT_ERROR = f"{type(_exc).__name__}: {_exc}"

#: the engine API version this adapter was built and tested against; the engine must report exactly this (a module constant
#: of the engine, ``dsd_engine.API_VERSION``). Any other value, or none, means Gnomon's own path runs.
REQUIRED_API_VERSION = "1"

#: the registry flag (default OFF; a default ON is the operator's, checklist g2)
FLAG = "dsd_engine_adapter"

#: PLACEHOLDER, NOT WIRED, OFF. Whether the command line (and a library call) may record an answer on this host without
#: the in-tab presence proof is the operator's open decision (spec).
#: Nothing reads this switch: no required-gate setting and no command-line refusal are built by this change.
CLI_REQUIRES_GATE_PLACEHOLDER = False

#: the root-id prefix of an answer shard's root node (Gnomon's own family; spec ruling 4)
ROOT_PREFIX = "-"
#: the front-matter ``scope`` line Gnomon's writer puts in every answer file (kept word for word so the files match)
SCOPE = ("Minted DSD-answer nodes (D14 separate corpus). One root per answered DSD + one child per answered decision. "
         "Machine-written; do not hand-edit.")
#: Gnomon's own factory prefers the typed writer when lts-engine is importable; the adapter keeps that, so the live
#: node-visibility behaviour of a save is what it is today. (Both writers produce the same bytes.)
PREFER_TYPED = True
#: the ``source-path`` line Gnomon's own writer puts on every web answer (310 of 310 real files); the engine takes it as a setting
SOURCE_PATH = "(in-memory)"

_WARNED: Dict[str, bool] = {}


def capability_gaps(engine: Any = "default") -> List[str]:
    """What the adapter needs from the engine that ``engine`` lacks (empty = nothing missing). Checked by shape, because two
    builds can report the same ``__version__``: the ``source_path`` constructor argument, the ``web`` channel, the per-call
    ``answer_gate``, and ``web-presence-check`` among the recorded-via values."""
    import inspect

    eng = _engine if engine == "default" else engine
    if eng is None:
        return ["the package is not importable"]
    gaps: List[str] = []
    try:
        cls = eng.DsdEngine
        if "source_path" not in inspect.signature(cls.__init__).parameters:
            gaps.append("source_path (constructor argument)")
        if "channel" not in inspect.signature(cls.__init__).parameters:
            gaps.append("channel (constructor argument)")
        if "answer_gate" not in inspect.signature(cls.answer).parameters:
            gaps.append("answer_gate (per-call argument)")
    except Exception as exc:  # noqa: BLE001
        gaps.append(f"DsdEngine signature unreadable ({type(exc).__name__})")
    try:
        if "web" not in tuple(eng.api.CHANNELS):
            gaps.append("the web channel")
    except Exception:  # noqa: BLE001
        gaps.append("the web channel (api.CHANNELS unreadable)")
    try:
        if "web-presence-check" not in tuple(eng.persist.RECORDED_VIA_VALUES):
            gaps.append("recorded-via web-presence-check")
    except Exception:  # noqa: BLE001
        gaps.append("recorded-via values (persist.RECORDED_VIA_VALUES unreadable)")
    return gaps


def version_problem(engine: Any = "default") -> str:
    """Empty when the engine reports ``API_VERSION == REQUIRED_API_VERSION`` exactly (an exact ``str``, not a subclass, equal
    to it, nothing looser); otherwise a line naming both versions. Never raises for any ``Exception``: reading the attribute,
    comparing it and formatting a caught exception may each fail in any way (a property that raises, an object whose ``__eq__``
    or ``__str__`` raises). ``KeyboardInterrupt`` and ``SystemExit`` (``BaseException``) are deliberately NOT caught: an
    operator's interrupt or an exit request must still stop the process."""
    try:
        eng = _engine if (type(engine) is str and engine == "default") else engine
    except Exception:  # noqa: BLE001 - cannot happen for a str, kept so no shape of argument can raise
        eng = engine
    try:
        got = getattr(eng, "API_VERSION", None)
        if type(got) is str and str.__eq__(got, REQUIRED_API_VERSION) is True:
            return ""
        shown = "missing (the engine reports no API_VERSION)" if got is None else repr(got)
    except Exception as exc:  # noqa: BLE001 - any fault reading it is a mismatch, not a crash
        shown = f"unreadable ({_exc_text(exc)})"
    return f"API_VERSION mismatch: the engine reports {shown}, the adapter requires {REQUIRED_API_VERSION!r}"


def _exc_text(exc: BaseException) -> str:
    """``Type: message`` for a caught exception, falling back to the type name alone when its ``__str__`` raises."""
    try:
        return f"{type(exc).__name__}: {exc}"
    except Exception:  # noqa: BLE001
        try:
            return type(exc).__name__
        except Exception:  # noqa: BLE001
            return "an exception"


def unavailable_reason() -> str:
    """Empty when the installed engine can be used; otherwise one line saying why not."""
    if _engine is None:
        return f"not importable ({IMPORT_ERROR or 'not installed'})"
    bad = version_problem()
    if bad:
        return bad
    gaps = capability_gaps()
    return ("installed but lacks " + ", ".join(gaps)) if gaps else ""


def available() -> bool:
    """True when ``dsd_engine`` imports AND has every capability the adapter uses (never a 500 from a mismatched build)."""
    return unavailable_reason() == ""


def warn_once_unavailable(where: str) -> None:
    """Say, once per process and per place, that the flag is ON but the engine cannot be used and Gnomon's own path runs."""
    if _WARNED.get(where):
        return
    _WARNED[where] = True
    print(f"[gm-dsd-adapter] {FLAG} is ON but the DSD engine cannot be used ({unavailable_reason()}): "
          f"{where} uses Gnomon's own DSD code", file=sys.stderr, flush=True)


def _now() -> float:
    """The wall clock, looked up at call time (a default of ``time.time`` would bind the function at import)."""
    return time.time()


# -- the engine -----------------------------------------------------------------------------------------------

def engine_settings():
    """The identity Gnomon's answer files carry: corpus id, domain and product from the deployment's settings (read at
    call time, a refused ``dsd-corpus.json`` raises :class:`~gnomon.dsd.live.DsdCorpusError` exactly as today)."""
    from .dsd.live import dsd_settings

    cfg = dsd_settings()
    return _engine.DsdSettings(corpus_id=cfg["corpus_id"], domain=cfg["domain"], product=cfg["product"],
                               root_prefix=ROOT_PREFIX, scope=SCOPE)


def build_engine(*, root: str, answers_dir: str, clock: Callable[[], float] = _now,
                 on_answered: Optional[Callable[..., None]] = None,
                 is_registered: Optional[Callable[[str], bool]] = None,
                 doc_roots: Optional[List[str]] = None, answer_fields: bool = True):
    """A ``DsdEngine`` for Gnomon: channel ``web``, the local time zone, Gnomon's answers directory and identity."""
    return _engine.DsdEngine(root, settings=engine_settings(), clock=clock, is_registered=is_registered,
                             doc_roots=doc_roots, on_answered=on_answered, prefer_typed=PREFER_TYPED,
                             answer_fields=answer_fields, tz="local", answers_dir=answers_dir, channel="web",
                             source_path=SOURCE_PATH)


# -- the web submit -------------------------------------------------------------------------------------------

def _form_failures(doc, answers) -> List[str]:
    """Gnomon's own form gates, word for word as the legacy round-trip states them, so a refused save returns the same
    message and ``gate_failures`` as today. (The engine validates again; it can only add refusals.)"""
    by_id = {d.id: d for d in doc.decisions}
    failures: List[str] = []
    for dec_id, ans in answers.items():
        dec = by_id.get(dec_id)
        if dec is None:
            failures.append(f"answer for unknown decision {dec_id!r}")
            continue
        ok_single, why_single = enforce_single_select(dec, ans)
        if not ok_single:
            failures.append(why_single)
        ok_complete, why_complete = answer_is_complete(ans)
        if not ok_complete:
            failures.append(f"{dec_id}: {why_complete}")
    for dec in doc.decisions:
        if dec.slot_line is None:
            continue
        if dec.id not in answers:
            failures.append(
                f"{dec.id}: decision not answered — the completeness gate "
                f"requires every decision to be answered before save")
    return failures


def _note_mint(writer: Any, n_nodes: int, target: str) -> None:
    """Keep the answer's ``writer.detail`` line what it is today. The tab shows the writer's last-mint line; Gnomon's writer
    sets it when it mints, and with the engine doing the write that writer never runs. Best effort; never raises."""
    try:
        delegate = writer._resolve() if hasattr(writer, "_resolve") else writer
        if delegate is not None and hasattr(delegate, "last_detail"):
            delegate.last_detail = (f"minted {n_nodes} node(s) to {target}"
                                    " (no local index — the live lts-engine reads corpus content)")
    except Exception:  # noqa: BLE001
        pass


class EngineRefused(DsdMintRefused):
    """The engine refused an answer (nothing was written). Shown to the operator as ``REFUSED: <the engine's reason>``, the same
    shape as a refused deployment settings file; the controller turns it into a failed ``SubmitResult`` like any mint refusal."""

    def __init__(self, dsd_id: str, reason: str) -> None:
        self.node_id = dsd_id
        self.reason = reason
        RuntimeError.__init__(self, f"REFUSED: {reason}")


class EngineRoundTrip:
    """A drop-in for :class:`~gnomon.dsd.roundtrip.DsdRoundTrip` inside ``DsdTabController``: ``present`` is Gnomon's;
    ``answer`` records through the engine, then does Gnomon's notice (queue and inject) exactly as the legacy path."""

    def __init__(self, legacy, *, root: str, answers_dir: str, proof_passed: bool,
                 clock: Callable[[], float] = _now, doc_roots: Optional[List[str]] = None,
                 writer: Any = None, gate: Optional[Callable[[Dict[str, Any]], Any]] = None) -> None:
        self._gate = gate                        # None = the in-tab proof result the route already computed
        self._writer = writer                    # Gnomon's own writer object: only its status line is kept current (see _note_mint)
        self._legacy = legacy                    # supplies present(), the registry, the notice queue, answered_by, the flag reader
        self._root = root
        self._answers_dir = answers_dir
        self._proof_passed = proof_passed is True
        self._clock = clock
        self._doc_roots = doc_roots

    def present(self, *args, **kwargs):
        return self._legacy.present(*args, **kwargs)

    def answer(self, presented, answers, *, save: bool = False, mark_answered: bool = True,
               submit_evidence: Optional[str] = None) -> CompleteResult:
        if save:
            raise DsdMintRefused("the engine-backed round-trip does not write a source file (save=False only)")
        failures = _form_failures(presented.doc, answers)
        if failures:
            return CompleteResult(ok=False, message="REFUSED before save — form gate(s) failed:\n  - " + "\n  - ".join(failures),
                                  gate_failures=failures)
        written = presented.doc.render_answers(answers, mark_answered=mark_answered)
        fields_on = False
        reader = getattr(self._legacy, "_answer_fields", None)
        if reader is not None:
            try:
                fields_on = bool(reader())
            except Exception:  # noqa: BLE001 - a flag-read fault means OFF, as in the legacy path
                fields_on = False
        held: Dict[str, Any] = {}

        def _on_answered(pres, res) -> None:
            held["complete"] = self._notice(presented, res, written)

        engine = build_engine(root=self._root, answers_dir=self._answers_dir, clock=self._clock,
                              on_answered=_on_answered, doc_roots=self._doc_roots, answer_fields=fields_on)
        payload = {k: {"selected": list(v.labels), "comment": v.comment} for k, v in answers.items()}
        proof = self._proof_passed
        gate = self._gate if self._gate is not None else (lambda _ctx: proof)
        try:
            out = engine.answer(presented.dsd_id, payload, answer_fields=fields_on,
                                submit_evidence=submit_evidence or None,
                                answer_gate=gate)
        except _engine.DsdRefused as exc:
            raise EngineRefused(presented.dsd_id, exc.message) from None
        _note_mint(self._writer, len(out["minted"]), str(out["answer_file"]))
        done = held.get("complete")
        if done is None:                         # the hook did not run (cannot happen on ok); say so, never fake a notice
            return CompleteResult(ok=bool(out.get("ok")), message=str(out.get("message") or ""),
                                  root_node_id=out["root_node_id"], written_text=written, mint_target=str(out["answer_file"]),
                                  minted_node_ids=list(out["minted"]))
        return done

    def _notice(self, presented, res, written: str) -> CompleteResult:
        """Gnomon's notice step, the same text and the same order as the legacy round-trip: queue durably, then hand to
        the live harness. Never raises: a notice fault never turns a saved answer into a refusal."""
        from .dsd.live import DsdCorpusError
        from .dsd.notice import compose_notice, notice_command

        legacy = self._legacy
        root_id = res.root_node_id
        minted = list(res.minted_node_ids)
        n_decisions = max(len(minted) - 1, 0)
        base = dict(ok=True, root_node_id=root_id, written_text=written, saved_path="",
                    mint_target=str(res.mint_target), minted_node_ids=minted)
        answered_by = getattr(legacy, "_answered_by", None)
        try:
            notice_text = compose_notice(presented.dsd_id, root_id, n_decisions=n_decisions, answered_by=answered_by)
        except (ValueError, DsdCorpusError) as exc:
            return CompleteResult(message=(f"Answer saved + queryable ({len(minted)} node(s) minted, root {root_id}); "
                                           f"NO notice sent or queued: {exc} — the agent must pull {root_id} "
                                           f"from the graph"), **base)
        notice = {"dsd_id": presented.dsd_id, "root_id": root_id, "text": notice_text}
        notice_queued, notice_path, queue_err = False, "", ""
        queue = getattr(legacy, "_notice_queue", None)
        if queue is not None:
            try:
                rec = queue.enqueue(presented.instance_id, presented.dsd_id, root_id=root_id, text=notice_text,
                                    n_decisions=n_decisions, answered_by=answered_by)
                notice_queued = True
                notice_path = str(rec.get("path", ""))
            except Exception as exc:  # noqa: BLE001 - a full disk must not refuse the save
                queue_err = f"{type(exc).__name__}: {exc}"
        injected, inject_err = False, ""
        try:
            legacy._registry.route(presented.instance_id, notice_command(notice))
            injected = True
        except Exception as exc:  # noqa: BLE001 - UnknownSession et al.
            inject_err = f"{type(exc).__name__}: {exc}"
        head = f"Answer saved + queryable ({len(minted)} node(s) minted, root {root_id})"
        if notice_queued and injected:
            msg = (f"{head}; notice queued durably and handed to {presented.instance_id}'s "
                   f"live harness (the queue file is removed when the harness acks)")
        elif notice_queued:
            msg = (f"{head}; agent {presented.instance_id} not live ({inject_err}) — notice "
                   f"QUEUED durably, delivered when its harness next registers")
        elif injected:
            msg = (f"{head}; notice handed to {presented.instance_id}'s live harness but NOT "
                   f"queued durably ({queue_err or 'no notice queue wired'}) — if that "
                   f"delivery is lost the agent must pull {root_id} from the graph")
        else:
            msg = (f"{head}; agent {presented.instance_id} not live ({inject_err}) and the "
                   f"notice was NOT queued ({queue_err or 'no notice queue wired'}) — NOTHING "
                   f"will be delivered; the agent must pull {root_id} from the graph")
        return CompleteResult(message=msg, injected=injected, inject_text=notice_text, notice_queued=notice_queued,
                              notice_path=notice_path, **base)


def submit(dsd_ctrl, dsd_id: str, selections: Dict[str, Tuple[Optional[str], str]], *, submit_evidence: Optional[str],
           proof_passed: bool, answers_dir: str, clock: Callable[[], float] = _now,
           answer_gate: Optional[Callable[[Dict[str, Any]], Any]] = None):
    """Save the human's answers through the engine. ``dsd_ctrl`` is Gnomon's own ``DsdTabController``; its ``submit``
    runs unchanged (present, form, completeness, record flip, live check, result shape) with the engine-backed
    round-trip in place of the legacy one. ``proof_passed`` is the in-tab proof the route already checked. The engine's store
    root is the controller's own inbox root, so the engine and Gnomon's inbox read and write the same records."""
    if not available():
        raise RuntimeError("dsd_engine is not importable; the caller must check available() and keep Gnomon's own path")
    legacy = getattr(dsd_ctrl, "_rt")            # guarded by a test: a rename in the controller fails loudly there
    rt = EngineRoundTrip(legacy, root=getattr(getattr(dsd_ctrl, "_inbox"), "_root"), answers_dir=answers_dir, proof_passed=proof_passed, clock=clock,
                         doc_roots=getattr(dsd_ctrl, "_doc_roots", None), writer=getattr(dsd_ctrl, "_writer", None), gate=answer_gate)
    ctrl = copy.copy(dsd_ctrl)
    ctrl._rt = rt
    return ctrl.submit(dsd_id, selections, submit_evidence=submit_evidence)


# -- the hub's DSD store --------------------------------------------------------------------------------------

def make_store_class():
    """Build :class:`EngineDSDStore` (deferred so importing this module never imports the hub)."""
    from .hub.mcp import DSDRecord, DSDStore, ToolError
    from .profile import _validate_instance_id

    class EngineDSDStore(DSDStore):
        """``DSDStore`` whose plain-markdown ``persist`` files the DSD through ``DsdEngine.create``. Anything else (a
        generic payload, ``extra`` keys) is Gnomon's own ``persist``. The checks that name Gnomon's refusal texts run first,
        so a refused send says what it says today."""

        def persist(self, instance_id: str, dsd: Dict[str, Any], *, extra: Optional[Dict[str, Any]] = None):
            md = dsd.get("markdown") if isinstance(dsd, dict) else None
            if extra is not None or not (isinstance(dsd, dict) and set(dsd) == {"markdown"} and isinstance(md, str) and md.strip()):
                return super().persist(instance_id, dsd, extra=extra)
            _validate_instance_id(instance_id)
            if self._registry is not None and not self._registry.is_registered(instance_id):
                raise ToolError(f"no registered session: {instance_id!r}")
            from .dsd.model import parse_dsd, zero_options_message

            zmsg = zero_options_message(parse_dsd(md))
            if zmsg:
                raise ToolError(f"DSD context guard refused: {zmsg}")
            roots = self._doc_roots
            if roots is None:
                from .dsd.documents import allowed_roots

                roots = allowed_roots()
            engine = _engine.DsdEngine(self._root, settings=engine_settings(), clock=self._clock, doc_roots=list(roots),
                                       prefer_typed=PREFER_TYPED, tz="local", channel="web")
            try:
                out = engine.create(instance_id, md)
            except _engine.DsdRefused as exc:
                raise ToolError(exc.message) from None
            return DSDRecord(dsd_id=out["dsd_id"], instance_id=out["instance_id"], path=out["path"],
                             documents=list(out["documents"]), document_warnings=list(out["document_warnings"]))

    return EngineDSDStore
