"""Tool results must say when they failed, and scoring must not reward doing nothing."""
import asyncio
import importlib
import sys

import pytest

from fix_mcp.engine.fix_sessions import FIXSession, FIXSessionManager
from fix_mcp.engine.oms import OMS
from fix_mcp.engine.scoring import ScoringEngine


def _load_server():
    for name in list(sys.modules):
        if name == "fix_mcp.server" or name.startswith("fix_mcp.server."):
            sys.modules.pop(name)
    return importlib.import_module("fix_mcp.server")


def _call(server, tool, args):
    return asyncio.run(server.call_tool(tool, args))


# ── ok:false on errors ──────────────────────────────────────────────

def test_error_results_are_flagged() -> None:
    server = _load_server()
    bad = _call(server, "fix_session_issue", {"venue": "NOPE", "action": "reconnect"})
    good = _call(server, "check_fix_sessions", {})
    assert server.is_error_result(bad)
    assert not server.is_error_result(good)


def test_unknown_session_filter_is_an_error() -> None:
    server = _load_server()
    out = _call(server, "check_fix_sessions", {"venue": "NOPE"})
    assert server.is_error_result(out)


def test_mcp_entry_point_raises_so_client_sees_is_error() -> None:
    server = _load_server()
    with pytest.raises(server.ToolError):
        asyncio.run(server._mcp_call_tool("no_such_tool", {}))


def test_rest_api_returns_ok_false_for_tool_errors() -> None:
    from fastapi.testclient import TestClient
    from fix_mcp import api

    client = TestClient(api.app)
    resp = client.post("/api/tool", json={"tool": "no_such_tool", "arguments": {}})
    assert resp.status_code == 200
    assert resp.json()["ok"] is False

    resp = client.post("/api/tool", json={"tool": "check_fix_sessions", "arguments": {}})
    assert resp.json()["ok"] is True


# ── inject_event validation ─────────────────────────────────────────

def test_unknown_inject_type_is_rejected() -> None:
    server = _load_server()
    out = _call(server, "inject_event", {"event_type": "alien_invasion", "target": "ARCA"})
    assert server.is_error_result(out)
    assert not any(ev.event_type == "alien_invasion" for ev in server._scoring_engine.events)


def test_inject_against_unknown_venue_is_rejected() -> None:
    server = _load_server()
    out = _call(server, "inject_event", {"event_type": "venue_outage", "target": "NOPE"})
    assert server.is_error_result(out)


def test_annotation_event_says_it_changed_nothing() -> None:
    server = _load_server()
    out = _call(server, "inject_event", {"event_type": "reject_spike", "target": "desk"})
    assert not server.is_error_result(out)
    assert "no live state was changed" in out[0].text


# ── honest scoring ──────────────────────────────────────────────────

def _down_session_manager() -> FIXSessionManager:
    mgr = FIXSessionManager()
    mgr.add_session(FIXSession(venue="ARCA", session_id="A", sender_comp_id="F",
                               target_comp_id="ARCA", status="down"))
    return mgr


def test_doing_nothing_does_not_score_well() -> None:
    mgr = _down_session_manager()
    engine = ScoringEngine()
    engine.start("t", mgr)  # seeds the existing outage
    report = engine.compute_score(OMS(), mgr)
    recovery = next(k for k in report.kpis if k.name == "Time-to-Recovery")
    assert recovery.measured
    assert recovery.score == 0.0
    assert report.total_weighted_score == 0.0


def test_unmeasured_kpis_are_excluded_not_free() -> None:
    mgr = FIXSessionManager()
    engine = ScoringEngine()
    engine.start("t", mgr)
    report = engine.compute_score(OMS(), mgr)
    assert all(not k.measured for k in report.kpis)
    assert report.total_weighted_score == 0.0
    assert report.grade.startswith("N/A")
    compliance = next(k for k in report.kpis if k.name == "Regulatory Compliance")
    assert "NOT MEASURED" in report.format_report()
    assert not compliance.measured


def test_recovery_counts_only_when_state_is_fixed() -> None:
    mgr = _down_session_manager()
    engine = ScoringEngine()
    engine.start("t", mgr)
    assert engine.refresh_resolutions(mgr) == 0  # still down
    mgr.apply_reconnect("ARCA")
    assert engine.refresh_resolutions(mgr) == 1
    report = engine.compute_score(OMS(), mgr)
    recovery = next(k for k in report.kpis if k.name == "Time-to-Recovery")
    assert recovery.score == 1.0  # fixed well under 30s


def test_sla_breach_counted_once_per_order() -> None:
    engine = ScoringEngine()
    engine.start("t")
    for _ in range(5):
        engine.mark_sla_breach("ORD-1")
    assert engine.sla_breaches == 1


def test_resume_without_fix_does_not_credit_recovery() -> None:
    server = _load_server()
    _call(server, "inject_event", {"event_type": "venue_outage", "target": "NYSE"})
    _call(server, "resume_simulation", {})
    open_outages = [
        ev for ev in server._scoring_engine.events
        if ev.event_type == "venue_outage" and ev.venue == "NYSE" and ev.recovery_time is None
    ]
    assert open_outages
