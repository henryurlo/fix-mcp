"""Run one support case end to end, with a human approving actions.

    python -m fix_mcp.triage.cli --list
    python -m fix_mcp.triage.cli bad-symbology                 # rule baseline, no API key
    python -m fix_mcp.triage.cli inbound-gap --agent claude    # real model
    python -m fix_mcp.triage.cli stuck-ioc --deny-all          # never approve

Shows: the chat message, every tool call the agent made, the diagnosis, the
client reply, the ticket, and then asks YOU to approve each proposed action.
Only an approval here executes anything.
"""

from __future__ import annotations

import argparse
import json
import sys

from fix_mcp.triage.scenarios import SCENARIOS, get_scenario
from fix_mcp.triage.tools import ToolBox


def main(argv=None) -> int:
    p = argparse.ArgumentParser()
    p.add_argument("scenario", nargs="?")
    p.add_argument("--list", action="store_true")
    p.add_argument("--agent", choices=["rules", "claude"], default="rules")
    p.add_argument("--model", default=None)
    p.add_argument("--deny-all", action="store_true", help="deny every proposal without asking")
    p.add_argument("--approver", default="operator")
    a = p.parse_args(argv)

    if a.list or not a.scenario:
        for s in SCENARIOS:
            print(f"{s.id:20} {s.title}")
        return 0
    sc = get_scenario(a.scenario)
    if sc is None:
        print(f"unknown scenario {a.scenario}", file=sys.stderr)
        return 2

    if a.agent == "claude":
        from fix_mcp.triage.agents import DEFAULT_MODEL, ClaudeTriageAgent
        agent = ClaudeTriageAgent(model=a.model or DEFAULT_MODEL)
    else:
        from fix_mcp.triage.agents import RuleTriageAgent
        agent = RuleTriageAgent()

    world = sc.build()
    tb = ToolBox(world)
    print(f"== Chat from {sc.client} ==\n{sc.chat_message}\n")
    run = agent.triage(sc.chat_message, sc.client, tb)

    print("== Tool calls ==")
    for c in run.tool_calls:
        print(f"  {'ok ' if c['ok'] else 'ERR'} {c['name']}({json.dumps(c['input'])})")
    sub = run.submission or {}
    print(f"\n== Diagnosis ({run.stop}) ==")
    print(f"  incident: {sub.get('incident_type')}   root cause: {sub.get('root_cause')}")
    print(f"  {sub.get('what_happened', '')}")
    print(f"\n== Draft client reply ==\n  {sub.get('client_reply', '')}")
    print(f"\n== Draft ticket ==\n  {json.dumps(sub.get('ticket', {}), indent=2)}")
    print(f"\n== Ground truth ==\n  {sc.truth.incident_type} / {sc.truth.root_cause}: "
          f"{sc.truth.explanation}")

    for prop in run.proposals:
        rid = prop["request_id"]
        print(f"\n== Approval needed {rid} ==\n  {prop['action']} on {prop['target']} "
              f"{prop['params'] or ''}\n  reason: {prop['reason']}")
        answer = "n" if a.deny_all else input("  Approve? [y/N] ").strip().lower()
        if answer == "y":
            grant = world.gate.approve(rid, a.approver)
            print(f"  executed: {world.execute(grant)}")
        else:
            world.gate.deny(rid)
            print("  denied, nothing executed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
