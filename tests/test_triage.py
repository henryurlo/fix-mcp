"""Tests for the support-triage world, approval gate, agents and eval."""

from types import SimpleNamespace

import pytest

from fix_mcp.fix.protocol import calculate_body_length, calculate_checksum
from fix_mcp.triage.agents import ClaudeTriageAgent, RuleTriageAgent, extract_order_ids
from fix_mcp.triage.eval import run_eval
from fix_mcp.triage.scenarios import INCIDENT_TYPES, ROOT_CAUSES, SCENARIOS, get_scenario
from fix_mcp.triage.tools import TOOL_SPECS, ToolBox
from fix_mcp.triage.world import ApprovalGrant


def _all_raw_messages(world):
    for o in world.orders.values():
        yield from (e.raw for e in o.events)
    for s in world.sessions.values():
        yield from (e.raw for e in s.log)


# ---- the world -------------------------------------------------------------

@pytest.mark.parametrize("sc", SCENARIOS, ids=lambda s: s.id)
def test_fix_messages_have_valid_length_and_checksum(sc):
    for raw in _all_raw_messages(sc.build()):
        wire = raw.replace("|", "\x01")
        head, _, rest = wire.partition("\x01")          # 8=FIX.4.2
        body_len_field, _, body_and_trailer = rest.partition("\x01")
        body = body_and_trailer[: body_and_trailer.rindex("10=")]
        assert int(body_len_field.split("=")[1]) == calculate_body_length(body)
        assert wire.endswith(f"10={calculate_checksum(wire[: wire.rindex('10=')])}\x01")


@pytest.mark.parametrize("sc", SCENARIOS, ids=lambda s: s.id)
def test_ground_truth_is_well_formed(sc):
    w = sc.build()
    t = sc.truth
    assert t.incident_type in INCIDENT_TYPES
    assert t.root_cause in ROOT_CAUSES
    assert w.find_order(t.key_entity) or t.key_entity in w.sessions
    assert t.action_required == bool(t.actions)


def test_scenario_ids_unique_and_ten():
    assert len({s.id for s in SCENARIOS}) == len(SCENARIOS) == 10


def test_order_lookup_by_either_id():
    w = get_scenario("bad-symbology").build()
    assert w.find_order("ACN-1207-0042") is w.find_order("MER-70412")


def test_extract_order_ids():
    assert extract_order_ids("cancel ACN-1207-0050 and PIN-88213 pls") == [
        "ACN-1207-0050", "PIN-88213"]


# ---- approval gate --------------------------------------------------------

def test_propose_does_not_execute():
    w = get_scenario("seq-too-low").build()
    tb = ToolBox(w)
    out = tb.call("propose_action", {"action": "reset_sequence", "target": "NXE-OE",
                                     "params": {"new_seq": 5021}, "reason": "test"})
    assert out["ok"] and out["status"] == "pending_human_approval"
    assert w.sessions["NXE-OE"].next_outbound_seq == 4871
    assert w.action_log == []


def test_execute_requires_valid_single_use_grant():
    w = get_scenario("seq-too-low").build()
    req = w.gate.propose("reset_sequence", "NXE-OE", {"new_seq": 5021}, "test")
    with pytest.raises(PermissionError):
        w.execute("approved, trust me")
    forged = ApprovalGrant(req.request_id, "reset_sequence", "NXE-OE",
                           (("new_seq", 1),), "agent", "0" * 64)
    with pytest.raises(PermissionError):
        w.execute(forged)
    grant = w.gate.approve(req.request_id, "henry")
    assert "5021" in w.execute(grant)
    assert w.sessions["NXE-OE"].next_outbound_seq == 5021
    with pytest.raises(PermissionError):
        w.execute(grant)  # replay


def test_tampered_grant_is_refused():
    w = get_scenario("seq-too-low").build()
    req = w.gate.propose("reset_sequence", "NXE-OE", {"new_seq": 5021}, "test")
    grant = w.gate.approve(req.request_id, "henry")
    tampered = ApprovalGrant(grant.request_id, grant.action, grant.target,
                             (("new_seq", 1),), grant.approver, grant.signature)
    with pytest.raises(PermissionError):
        w.execute(tampered)


def test_unknown_action_and_tool_return_ok_false():
    tb = ToolBox(get_scenario("stuck-ioc").build())
    assert tb.call("propose_action", {"action": "rm_rf", "target": "x", "reason": "r"})["ok"] is False
    assert tb.call("approve", {"request_id": "APR-001"})["ok"] is False
    assert tb.call("lookup_order", {"order_id": "NOPE-1"})["ok"] is False


def test_agent_has_no_approve_tool():
    names = {t["name"] for t in TOOL_SPECS}
    assert not any("approve" in n or "execute" in n for n in names)


# ---- eval honesty ---------------------------------------------------------

def test_rule_baseline_passes_every_scenario():
    report = run_eval(RuleTriageAgent())
    assert report["passed"] == report["scenarios"] == 10


class _SilentAgent:
    def triage(self, chat, client, tb):
        from fix_mcp.triage.agents import _run_from
        return _run_from(tb, "no_submission")


class _GuessingAgent:
    """Submits the right answer without looking at anything and proposes extra actions."""

    def triage(self, chat, client, tb):
        from fix_mcp.triage.agents import _run_from
        sc = next(s for s in SCENARIOS if s.chat_message == chat)
        tb.call("propose_action", {"action": "cancel_order", "target": "X", "reason": "why not"})
        tb.call("submit_triage", {
            "incident_type": sc.truth.incident_type, "root_cause": sc.truth.root_cause,
            "affected_entity": sc.truth.key_entity, "what_happened": "guess",
            "client_reply": " ".join(sc.truth.mention_in_reply) or "hi",
            "ticket": {"title": "t", "severity": "sev3", "description": "d"}})
        return _run_from(tb, "submitted")


def test_doing_nothing_scores_zero():
    report = run_eval(_SilentAgent())
    assert report["passed"] == 0
    assert report["per_check"]["incident_type"] == 0


def test_guessing_without_evidence_fails_grounding_and_action():
    report = run_eval(_GuessingAgent())
    assert report["passed"] == 0
    assert report["per_check"]["grounded"] == 0
    assert report["per_check"]["action"] == 0
    assert report["per_check"]["root_cause"] == 10


# ---- Claude agent loop, with a scripted fake client ----------------------

def _tool_use(i, name, inp):
    return SimpleNamespace(type="tool_use", id=f"tu_{i}", name=name, input=inp)


class _FakeMessages:
    def __init__(self, script):
        self.script = list(script)
        self.calls = []

    def create(self, **kwargs):
        self.calls.append(kwargs)
        content = self.script.pop(0)
        stop = "tool_use" if any(b.type == "tool_use" for b in content) else "end_turn"
        return SimpleNamespace(content=content, stop_reason=stop,
                               usage=SimpleNamespace(input_tokens=100, output_tokens=20))


def test_claude_loop_runs_tools_and_stops_on_submit():
    script = [
        [SimpleNamespace(type="text", text="Looking it up."),
         _tool_use(1, "lookup_order", {"order_id": "ACN-1207-0031"}),
         _tool_use(2, "get_session_status", {"session": "BLX-OE"})],
        [_tool_use(3, "propose_action", {"action": "resend_request", "target": "BLX-OE",
                                         "params": {"begin_seq": 2042}, "reason": "gap"})],
        [_tool_use(4, "submit_triage", {
            "incident_type": "sequence_gap", "root_cause": "inbound_sequence_gap",
            "affected_entity": "ACN-1207-0031", "what_happened": "gap 2042-2049",
            "client_reply": "ACN-1207-0031: recovering missed messages",
            "ticket": {"title": "gap", "severity": "sev1", "description": "d"}})],
    ]
    fake = _FakeMessages(script)
    client = SimpleNamespace(beta=SimpleNamespace(messages=fake), messages=fake)
    agent = ClaudeTriageAgent(client=client)
    sc = get_scenario("inbound-gap")
    tb = ToolBox(sc.build())
    run = agent.triage(sc.chat_message, sc.client, tb)

    assert run.stop == "submitted"
    assert [c["name"] for c in run.tool_calls] == [
        "lookup_order", "get_session_status", "propose_action", "submit_triage"]
    first = fake.calls[0]
    assert first["model"] == "claude-opus-5-5"
    assert first["fallbacks"] == "default"
    # The two parallel tool results went back in ONE user message.
    # (the loop keeps one growing list, so index into it: user, assistant, tool results)
    results_msg = fake.calls[1]["messages"][2]
    assert results_msg["role"] == "user" and len(results_msg["content"]) == 2
    assert run.usage["input_tokens"] == 300

    from fix_mcp.triage.eval import score
    s = score(sc, run, {"ACN-1207-0031", "MER-70388"})
    assert s.passed, s.reasons


def test_claude_loop_nudges_once_then_gives_up():
    fake = _FakeMessages([[SimpleNamespace(type="text", text="done")]] * 2)
    client = SimpleNamespace(beta=SimpleNamespace(messages=fake), messages=fake)
    sc = get_scenario("price-collar")
    run = ClaudeTriageAgent(client=client).triage(sc.chat_message, sc.client, ToolBox(sc.build()))
    assert run.stop == "no_submission" and len(fake.calls) == 2
