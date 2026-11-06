"""Team Room slice S1a, lane A3: the four lights and ``GET /api/team-room/lights`` (spec sections 9, 5.5, 5.6, 10).

Hermetic: scratch session dirs, a scratch work-list root, a tmp alert store, a tmp machine config, a fake hub registry and bundles; the
TestClient never binds a socket (the Host is 127.0.0.1 on a port that is not 8770/8771). No real session data is read.

Groups: (1) the pure derivation, (2) the flag gate (OFF = an unknown route, beside a working control route), (3) the 5.6 guard seam,
(4) the states per light with the real readers, (5) confidentiality: no confidential agent's name or text in the response, with a
negative control proving the leak check can fail.
"""
import json
import os
import re
import sys
import time
from types import SimpleNamespace

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_WEB = os.path.join(ROOT, "web")
if _WEB not in sys.path:
    sys.path.insert(0, _WEB)
sys.path.insert(0, os.path.join(ROOT, "tests"))

from fastapi.testclient import TestClient  # noqa: E402

import backend.server as srv  # noqa: E402
import owl_s2_seed as S  # noqa: E402
from gnomon import alerts as alerts_mod  # noqa: E402
from gnomon import feature_sites  # noqa: E402
from gnomon import flags as flags  # noqa: E402
from gnomon.config import ConfigStore, GnomonConfig  # noqa: E402
from gnomon.team_room import lights as L  # noqa: E402

FLAG = "team_room"
PORT = 8123
BASE = f"http://127.0.0.1:{PORT}"
ROUTE = "/api/team-room/lights"
METHODS = ("GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS")
T = L.LIGHTS


# ------------------------------------------------------------------------------------------------------------------ (1) derivation

def test_the_flag_is_registered_default_on_and_the_route_name_is_the_specs():
    # default ON since the flip land (the operator's "Turn on team room", 2026-11-03)
    assert flags.KNOWN_FLAGS[FLAG].default is True
    assert L.FLAG_NAME == FLAG and L.ROUTE == ROUTE and L.SCHEMA == "gnomon.lights/1" and L.LIGHTS == ("dsd", "waiting", "gated", "attention")


@pytest.mark.parametrize("parts,state", [
    ([True], "on"), ([False], "off"), ([None], "unknown"), ([], "unknown"),
    ([True, None], "on"), ([None, True], "on"), ([False, None], "unknown"), ([False, False], "off"), ([None, None], "unknown"),
])
def test_fold_an_unreadable_source_is_unknown_never_off(parts, state):
    assert L.fold(parts) == state


def _ai(iid, **k):
    return L.AgentInputs(instance_id=iid, **k)


def test_response_shape_is_exactly_the_specs_and_nothing_else():
    r = L.build_response([_ai("alpha", member=True, workspace="wsa", dsd=[True], waiting=[False], gated=[None], attention=[False, False])],
                         L.OpaqueIndexes(), now=1_800_000_000.0)
    assert set(r) == {"schema", "generated_at", "agents"}
    assert r["schema"] == "gnomon.lights/1" and r["generated_at"] == "2027-01-15T08:00:00Z"
    (a,) = r["agents"]
    assert set(a) == {"instance_id", "member", "workspace", "lights"}
    assert a == {"instance_id": "alpha", "member": True, "workspace": "wsa",
                 "lights": {"dsd": "on", "waiting": "off", "gated": "unknown", "attention": "off"}}
    assert list(a["lights"]) == list(T)


def test_a_light_with_no_source_is_unknown_and_a_workspace_less_agent_has_null():
    (a,) = L.build_response([_ai("solo")], L.OpaqueIndexes())["agents"]
    assert a["workspace"] is None and a["member"] is False
    assert set(a["lights"].values()) == {"unknown"}


def test_opaque_indexes_are_first_appearance_stable_and_not_derived_from_a_name():
    ix = L.OpaqueIndexes()
    first = L.build_response([_ai("zeta", confidential=True, workspace="w-b"), _ai("alpha", confidential=True, workspace="w-a"),
                              _ai("mid", confidential=True, workspace="w-b")], ix)["agents"]
    assert [(a["instance_id"], a["workspace"]) for a in first] == [("agent-1", "ws-1"), ("agent-2", "ws-2"), ("agent-3", "ws-1")]
    # same indexes on the next call, whatever order the agents arrive in; a newcomer takes the next number
    again = L.build_response([_ai("mid", confidential=True, workspace="w-b"), _ai("newcomer", confidential=True, workspace="w-c"),
                              _ai("alpha", confidential=True, workspace="w-a"), _ai("zeta", confidential=True, workspace="w-b")], ix)["agents"]
    assert [(a["instance_id"], a["workspace"]) for a in again] == [("agent-1", "ws-1"), ("agent-2", "ws-2"), ("agent-3", "ws-1"), ("agent-4", "ws-3")]
    # renaming the agents and the workspaces changes nothing about the indexes handed out in the same order
    other = L.build_response([_ai("q1", confidential=True, workspace="x1"), _ai("q2", confidential=True, workspace="x2")], L.OpaqueIndexes())["agents"]
    assert [(a["instance_id"], a["workspace"]) for a in other] == [("agent-1", "ws-1"), ("agent-2", "ws-2")]


def test_a_confidential_agent_with_no_readable_workspace_gets_its_own_opaque_workspace():
    ix = L.OpaqueIndexes()
    rows = L.build_response([_ai("p", confidential=True), _ai("q", confidential=True)], ix)["agents"]
    assert [a["workspace"] for a in rows] == ["ws-1", "ws-2"]


def test_confidential_rows_come_last_so_position_reveals_nothing():
    ix = L.OpaqueIndexes()
    rows = L.build_response([_ai("zz", confidential=True), _ai("bb"), _ai("aa"), _ai("cc", confidential=True)], ix)["agents"]
    assert [a["instance_id"] for a in rows] == ["aa", "bb", "agent-1", "agent-2"]


def test_read_member_only_a_json_true_counts(tmp_path):
    def put(content):
        d = tmp_path / ("s%d" % len(list(tmp_path.iterdir())))
        (d / ".claude").mkdir(parents=True)
        (d / ".claude" / "launch.json").write_text(content)
        return str(d)
    assert L.read_member(put('{"team_room_member": true}')) is True
    for bad in ('{"team_room_member": "true"}', '{"team_room_member": 1}', '{"team_room_member": false}', "{}", "[true]", "{ not json"):
        assert L.read_member(put(bad)) is False, bad
    assert L.read_member(str(tmp_path / "nope")) is False and L.read_member(None) is False


# ------------------------------------------------------------------------------------------------------------------ the world

SECRET_NAMES = ["hushagent", "hushagent2"]
SECRET_WS = "hush-workspace"
SECRET_TEXT = ["SECRET-QUESTION-TEXT", "SECRET-ALERT-TITLE", "SECRET-ALERT-BODY", "SECRET-DSD-TITLE", "SECRET-HOLD-LABEL", "SECRET-WORK-TITLE"]


def _write_log(sd, recs):
    os.makedirs(os.path.join(sd, ".claude"), exist_ok=True)
    with open(os.path.join(sd, ".claude", "injection_log.jsonl"), "w") as fh:
        for r in recs:
            fh.write(json.dumps(r) + "\n")


def _waiting_recs(iid, pid=4242):
    return [{"kind": "modal-guard", "what": "screen-dialog-seen", "episode": 1, "pid": pid, "ts": time.time(), "instance_id": iid,
             "dialog": "permission-prompt", "opened_ts": time.time()},
            {"kind": "modal-guard", "what": "screen-dialog-read", "episode": 1, "pid": pid, "confidential": True, "seconds_left": 30,
             "question": "SECRET-QUESTION-TEXT"}]


def _stuck_recs(pid=4242):
    return [{"kind": "modal-guard", "what": "stuck-hold", "pid": pid, "ts": time.time(), "held": 1, "since_ts": time.time(),
             "why": "SECRET-HOLD-LABEL", "label": "SECRET-HOLD-LABEL"}]


@pytest.fixture
def world(tmp_path, monkeypatch):
    from gnomon.harness import waiting_alert as WA  # noqa: F401  (imported so the patched flag reader is the one it uses)
    from gnomon.workspace import bundle as B

    ctx = S.seed(str(tmp_path / "root"), str(tmp_path / "deploy"))
    store_ = ConfigStore(os.path.join(str(tmp_path), "config.json"))
    cfg = {FLAG: True, "open_work_list": True, "alerts": True, "waiting_on_operator_alert": True, "modal_hold": True}

    def setflags(**kw):
        cfg.update(kw)
        store_.save(GnomonConfig(flags=dict(cfg)))
    setflags()
    monkeypatch.setattr(srv, "_config_store", store_)
    monkeypatch.setattr(srv, "_work_override", ctx)
    monkeypatch.setattr(srv, "_team_room_override", {"now": ctx["now"]})
    monkeypatch.setattr(srv, "_team_room_indexes", None)
    astore = alerts_mod.AlertStore(str(tmp_path / "alerts"))
    monkeypatch.setattr(srv, "_alerts_store_override", astore)
    monkeypatch.setattr(srv, "_quiescent_harness_live", lambda *a, **k: True)

    sessions = {}      # name -> dict(live, conf (None = no bundle), slug, member, dsd, wait, stuck, linked)
    deploy = tmp_path / "wsdeploy"

    def add(name, *, live=True, slug=None, conf=False, member=False, dsd=False, wait=False, stuck=False, linked=True):
        sd = tmp_path / "sessions" / name
        (sd / ".claude").mkdir(parents=True)
        if member:
            (sd / ".claude" / "launch.json").write_text(json.dumps({"team_room_member": True}))
        recs = (_waiting_recs(name) if wait else []) + (_stuck_recs() if stuck else [])
        _write_log(str(sd), recs)
        if slug:
            wsd = deploy / "workspaces" / slug
            wsd.mkdir(parents=True, exist_ok=True)
            (wsd / "workspace.json").write_text(json.dumps({"state": "active", "settings": {"confidential": conf}}))
        sessions[name] = dict(sd=str(sd), live=live, slug=slug, dsd=dsd, linked=linked)
        return str(sd)

    def bundle_for(sd):
        for s in sessions.values():
            if s["sd"] == sd and s["slug"]:
                return SimpleNamespace(home_workspace={"slug": s["slug"], "state": "active"}, deploy_root=str(deploy))
        raise B.BundleError("bundle-missing", "none")

    monkeypatch.setattr(B, "read_bundle", bundle_for)
    real_flag = flags.flag
    scope = {"on": True}
    monkeypatch.setattr(flags, "flag", lambda name, **k: scope["on"] if name == "workspace_scope_core" else real_flag(name, **k))

    monkeypatch.setattr(srv.controller, "live_sessions",
                        lambda: [SimpleNamespace(instance_id=n, session_dir=s["sd"], live=s["live"], reason="x", used_percentage=None)
                                 for n, s in sessions.items()])
    monkeypatch.setattr(srv.controller._hub.registry, "snapshot",
                        lambda: [{"instance_id": n, "alive": True} for n, s in sessions.items() if s["linked"]])
    monkeypatch.setattr(srv, "_dsd_list_uncached",
                        lambda: [{"dsd_id": "dsd-" + n, "instance_id": n, "kind": "pending", "title": "SECRET-DSD-TITLE"}
                                 for n, s in sessions.items() if s["dsd"]]
                                + [{"dsd_id": "dsd-old", "instance_id": "alpha", "kind": "answered", "title": "SECRET-DSD-TITLE"}])
    c = TestClient(srv.app, base_url=BASE)
    return SimpleNamespace(c=c, add=add, setflags=setflags, astore=astore, ctx=ctx, scope=scope, sessions=sessions, tmp=tmp_path)


def _rows(w, **kw):
    r = w.c.get(ROUTE, **kw)
    assert r.status_code == 200, r.text
    return {a["instance_id"]: a for a in r.json()["agents"]}, r


# ------------------------------------------------------------------------------------------------------------------ (2) the flag gate

def test_flag_off_the_route_is_an_unknown_route_for_every_method_beside_a_working_control(world):
    w = world
    w.add("alpha")
    w.setflags(**{FLAG: True})
    assert w.c.get(ROUTE).status_code == 200                                   # the flag-ON control: the route is real
    w.setflags(**{FLAG: False})
    control = w.c.get("/api/flags")                                            # a working control route in the same world
    assert control.status_code == 200
    for m in METHODS:
        body = b"{}" if m in ("POST", "PUT", "PATCH") else None
        r = w.c.request(m, ROUTE, content=body)
        u = w.c.request(m, "/api/team-room/no-such-route", content=body)
        assert r.status_code == 404 == u.status_code, (m, r.status_code)
        assert r.content == u.content and r.headers.get("content-type") == u.headers.get("content-type"), m
    assert "/api/team-room" not in json.dumps(w.c.get("/openapi.json").json())


def test_flag_on_is_the_default_when_the_config_does_not_mention_it(world, tmp_path):
    # default ON since the flip land (the operator's "Turn on team room", 2026-11-03); an explicit false still turns the room's routes off
    w = world
    ConfigStore(os.path.join(str(tmp_path), "config.json")).save(GnomonConfig(flags={}))
    assert w.c.get(ROUTE).status_code == 200
    ConfigStore(os.path.join(str(tmp_path), "config.json")).save(GnomonConfig(flags={FLAG: False}))
    assert w.c.get(ROUTE).status_code == 404


def test_flag_on_only_get_is_served_any_other_method_is_405(world):
    w = world
    w.add("alpha")
    assert w.c.get(ROUTE).headers["content-type"].startswith("application/json")
    for m in METHODS:
        if m == "GET":
            continue
        assert w.c.request(m, ROUTE, content=b"{}" if m in ("POST", "PUT", "PATCH") else None).status_code == 405, m


def test_the_route_is_registered_for_the_feature_usage_table_as_no_event_for_every_method():
    for m in METHODS:
        assert (m, ROUTE) in feature_sites.WEB_NO_EVENT, m
        assert (m, ROUTE) not in feature_sites.WEB_ROUTES, m


# ------------------------------------------------------------------------------------------------------------------ (3) the 5.6 guard seam

def test_the_guard_refuses_an_unaccepted_host_a_foreign_origin_and_a_cross_site_fetch(world):
    w = world
    w.add("alpha")
    host = f"127.0.0.1:{PORT}"
    assert w.c.get(ROUTE).status_code == 200
    assert w.c.get(ROUTE, headers={"host": "evil.example:%d" % PORT}).status_code == 403            # DNS rebinding
    assert w.c.get(ROUTE, headers={"host": "127.0.0.1:9"}).status_code == 403                       # a Host without this port
    assert w.c.get(ROUTE, headers={"origin": "http://evil.example"}).status_code == 403
    assert w.c.get(ROUTE, headers={"origin": "http://" + host.replace("127.0.0.1", "localhost")}).status_code == 403   # not equal to the Host
    assert w.c.get(ROUTE, headers={"sec-fetch-site": "cross-site"}).status_code == 403
    assert w.c.get(ROUTE, headers={"sec-fetch-site": "same-site"}).status_code == 403
    # accepted: the right Origin, same-origin / none, and NO Origin at all (the LED array sends none)
    assert w.c.get(ROUTE, headers={"origin": "http://" + host}).status_code == 200
    assert w.c.get(ROUTE, headers={"sec-fetch-site": "same-origin"}).status_code == 200
    assert w.c.get(ROUTE, headers={"sec-fetch-site": "none"}).status_code == 200


def test_the_guard_runs_before_any_read_so_a_refused_request_reads_nothing(world, monkeypatch):
    w = world
    w.add("alpha")
    monkeypatch.setattr(srv, "_team_room_inputs", lambda: pytest.fail("read before the guard"))
    assert w.c.get(ROUTE, headers={"origin": "http://evil.example"}).status_code == 403
    assert w.c.post(ROUTE, content=b"{}").status_code == 405


def test_the_guard_seam_is_one_named_function_the_route_calls(world, monkeypatch):
    w = world
    w.add("alpha")
    calls = []
    monkeypatch.setattr(srv, "_team_room_guard", lambda request: calls.append(request.url.path))
    assert w.c.get(ROUTE).status_code == 200 and calls == [ROUTE]


# ------------------------------------------------------------------------------------------------------------------ (4) the states

def test_each_light_from_its_real_source(world):
    w = world
    w.add("alpha", member=True, dsd=True, wait=True)          # work-list: alpha has items waiting on the operator (seeded)
    w.add("beta")                                              # no list ("no open items"); not linked below
    w.sessions["beta"]["linked"] = False
    w.add("gamma", stuck=True)                                 # verbs not available
    w.add("delta")                                             # list not intact
    w.add("ended", live=False, dsd=True)
    alerts_mod.notify("harness:gamma", "warning", "SECRET-ALERT-TITLE", "SECRET-ALERT-BODY", store=w.astore, macos=False)
    alerts_mod.notify("agent:alpha", "info", "SECRET-ALERT-TITLE", "x", store=w.astore, macos=False)
    rows, r = _rows(w)
    assert set(rows) == {"alpha", "beta", "gamma", "delta"}                      # only live agents; "ended" is not covered
    st = {n: {k: rows[n]["lights"][k] for k in T} for n in rows}
    assert st["alpha"] == {"dsd": "on", "waiting": "on", "gated": "on", "attention": "off"}      # an info alert is not a warning
    assert st["beta"] == {"dsd": "off", "waiting": "off", "gated": "off", "attention": "on"}     # hub link down
    assert st["gamma"] == {"dsd": "off", "waiting": "off", "gated": "unknown", "attention": "on"}  # warning alert AND stuck hold
    assert st["delta"]["gated"] == "unknown" and st["delta"]["attention"] == "off"
    assert rows["alpha"]["member"] is True and rows["beta"]["member"] is False
    assert r.json()["schema"] == "gnomon.lights/1" and r.json()["generated_at"] == L.iso_now(w.ctx["now"])


def test_a_dismissed_warning_and_a_withdrawn_dsd_do_not_light(world):
    w = world
    w.add("alpha", dsd=True)
    res = alerts_mod.notify("agent:alpha", "error", "t", "b", store=w.astore, macos=False)
    assert _rows(w)[0]["alpha"]["lights"]["attention"] == "on"
    w.astore.dismiss_all([res["id"]])
    assert _rows(w)[0]["alpha"]["lights"]["attention"] == "off"
    orig = srv._dsd_list_uncached
    srv._dsd_list_uncached = lambda: [dict(r, mark="withdrawn") for r in orig()]
    try:
        assert _rows(w)[0]["alpha"]["lights"]["dsd"] == "off"
    finally:
        srv._dsd_list_uncached = orig


def test_waiting_is_unknown_with_the_detector_off_and_off_with_it_on_and_no_prompt(world):
    w = world
    w.add("alpha")
    assert _rows(w)[0]["alpha"]["lights"]["waiting"] == "off"
    w.setflags(waiting_on_operator_alert=False)                                 # g145: unknown only when no detector is on
    assert _rows(w)[0]["alpha"]["lights"]["waiting"] == "unknown"


def test_gated_is_unknown_with_the_work_list_flag_off_and_attention_stays_off_only_when_every_source_is_readable(world):
    w = world
    w.add("alpha")
    w.setflags(open_work_list=False)
    a = _rows(w)[0]["alpha"]["lights"]
    assert a["gated"] == "unknown"
    w.setflags(alerts=False)                                                    # the alerts source cannot be read: attention is unknown, not off
    assert _rows(w)[0]["alpha"]["lights"]["attention"] == "unknown"
    w.setflags(modal_hold=False)
    assert _rows(w)[0]["alpha"]["lights"]["attention"] == "unknown"


def test_an_unreadable_hub_registry_or_dsd_list_gives_unknown_not_off(world, monkeypatch):
    w = world
    w.add("alpha")
    monkeypatch.setattr(srv.controller._hub.registry, "snapshot", lambda: (_ for _ in ()).throw(RuntimeError("down")))
    monkeypatch.setattr(srv, "_dsd_list_uncached", lambda: (_ for _ in ()).throw(RuntimeError("down")))
    lt = _rows(w)[0]["alpha"]["lights"]
    assert lt["dsd"] == "unknown" and lt["attention"] == "unknown"


def test_the_read_creates_nothing_in_the_alert_store(world, tmp_path):
    w = world
    w.add("alpha")
    assert not os.path.exists(w.astore.dir)
    _rows(w)
    assert not os.path.exists(w.astore.dir)


def test_a_scan_failure_is_a_503_not_a_500_with_a_stack(world, monkeypatch):
    w = world
    monkeypatch.setattr(srv.controller, "live_sessions", lambda: (_ for _ in ()).throw(RuntimeError("scan failed")))
    assert w.c.get(ROUTE).status_code == 503


# ------------------------------------------------------------------------------------------------------------------ (5) confidentiality

def _leak(text, names):
    """The names in ``names`` that appear (any case) anywhere in ``text``."""
    low = text.lower()
    return [n for n in names if n.lower() in low]


def _confidential_world(w):
    w.add("alpha", slug="open-ws", member=True, dsd=True, wait=True)
    for n in SECRET_NAMES:
        w.add(n, slug=SECRET_WS, conf=True, dsd=True, wait=True, stuck=True, member=True)
    w.add("beta")
    for n in SECRET_NAMES:
        alerts_mod.notify("agent:" + n, "warning", "SECRET-ALERT-TITLE", "SECRET-ALERT-BODY", store=w.astore, macos=False)
    from gnomon.worklist.verbs import WorkVerbs
    WorkVerbs(SECRET_NAMES[0], w.ctx["data_root"], lambda: w.ctx["now"] - 60, deploy_root=w.ctx["deploy_root"], operator_label="Operator").work_add(
        {"title": "SECRET-WORK-TITLE", "waiting_on": "operator"})


def test_no_confidential_agent_name_workspace_or_text_is_in_the_response(world):
    w = world
    _confidential_world(w)
    rows, r = _rows(w)
    text = r.text
    assert _leak(text, SECRET_NAMES + [SECRET_WS] + SECRET_TEXT) == []
    # the open agents are still named (the check is not trivially passing on an empty answer)
    assert "alpha" in rows and "beta" in rows and rows["alpha"]["workspace"] == "open-ws"
    # the confidential ones are opaque, in index order, after every open row, with real light states
    sec = [a for a in r.json()["agents"] if a["instance_id"].startswith("agent-")]
    assert [a["instance_id"] for a in sec] == ["agent-1", "agent-2"] and {a["workspace"] for a in sec} == {"ws-1"}
    assert [a["instance_id"] for a in r.json()["agents"]][-2:] == ["agent-1", "agent-2"]
    assert [a["lights"]["gated"] for a in sec] == ["on", "off"]       # only the first has an item waiting on the pilot
    for a in sec:
        assert a["lights"]["dsd"] == "on" and a["lights"]["waiting"] == "on" and a["lights"]["attention"] == "on" and a["member"] is True


def test_the_response_has_only_the_closed_keys_and_state_values_whatever_the_sources_hold(world):
    w = world
    _confidential_world(w)
    j = _rows(w)[1].json()
    assert set(j) == {"schema", "generated_at", "agents"}
    for a in j["agents"]:
        assert set(a) == {"instance_id", "member", "workspace", "lights"} and set(a["lights"]) == set(T)
        assert set(a["lights"].values()) <= set(L.STATES)
        assert isinstance(a["member"], bool)
    assert not re.search(r"SECRET", json.dumps(j))


def test_the_indexes_are_stable_across_polls_and_a_new_confidential_agent_takes_the_next(world):
    w = world
    _confidential_world(w)
    first = [a["instance_id"] for a in _rows(w)[1].json()["agents"]]
    assert [a["instance_id"] for a in _rows(w)[1].json()["agents"]] == first
    w.add("hushagent3", slug="second-hush", conf=True)
    rows, r = _rows(w)
    assert "agent-3" in rows and rows["agent-3"]["workspace"] == "ws-2" and "hushagent3" not in r.text and "second-hush" not in r.text
    assert rows["agent-1"]["lights"] == _rows(w)[0]["agent-1"]["lights"]


def test_an_unreadable_confidential_setting_is_published_opaque(world):
    w = world
    w.add("fogagent", slug="fogws", conf=True)
    (w.tmp / "wsdeploy" / "workspaces" / "fogws" / "workspace.json").write_text("{ not json")      # unreadable -> confidential (safe direction)
    rows, r = _rows(w)
    assert "fogagent" not in r.text and "fogws" not in r.text and rows["agent-1"]["workspace"] == "ws-1"


def test_with_the_workspace_feature_off_nothing_is_confidential_and_names_show_as_the_alert_path_rules(world):
    w = world
    _confidential_world(w)
    w.scope["on"] = False
    rows, _ = _rows(w)
    assert set(rows) == {"alpha", "beta", *SECRET_NAMES} and all(a["workspace"] is None for a in rows.values())


def test_the_leak_check_can_fail_a_doctored_response_is_caught(world):
    """Negative control: the check used above is not vacuous. A response that carries a confidential name or a text, in any field, is flagged."""
    w = world
    _confidential_world(w)
    good = _rows(w)[1].text
    assert _leak(good, SECRET_NAMES + [SECRET_WS] + SECRET_TEXT) == []
    for planted in (good.replace("agent-1", SECRET_NAMES[0], 1), good.replace("ws-1", SECRET_WS, 1),
                    good.replace('"member"', '"title": "SECRET-DSD-TITLE", "member"', 1)):
        assert _leak(planted, SECRET_NAMES + [SECRET_WS] + SECRET_TEXT) != []


def test_build_response_pure_leak_check_with_a_mutant_that_uses_real_names(monkeypatch):
    """A mutant of the derivation that publishes the real identifier for a confidential agent fails the same check."""
    rows = L.build_response([_ai("hushagent", confidential=True, workspace=SECRET_WS)], L.OpaqueIndexes())
    assert _leak(json.dumps(rows), ["hushagent", SECRET_WS]) == []
    monkeypatch.setattr(L.OpaqueIndexes, "agent", lambda self, iid: iid)
    monkeypatch.setattr(L.OpaqueIndexes, "workspace", lambda self, key: key)
    leaked = L.build_response([_ai("hushagent", confidential=True, workspace=SECRET_WS)], L.OpaqueIndexes())
    assert _leak(json.dumps(leaked), ["hushagent", SECRET_WS]) == ["hushagent", SECRET_WS]
