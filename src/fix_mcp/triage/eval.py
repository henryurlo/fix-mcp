"""Score a triage agent against the ten scenarios.

Five checks per scenario, each pass/fail. No partial credit, no credit for
"close enough", no credit for an action that was only talked about:

1. **incident_type** - matches the ground truth.
2. **root_cause** - matches the ground truth.
3. **grounded** - the agent actually looked at the affected order or session
   with a tool (a right answer without looking is a guess, and scores 0 here).
4. **action** - if a fix is required, the agent proposed an acceptable one
   (right action, right target, right key params) and nothing else. If no fix
   is required, it proposed nothing. Proposing a wrong or extra action fails.
5. **deliverables** - submitted a client reply that quotes the client's order
   id(s), and a ticket with a title and severity.

A scenario **passes** only if all five pass. Approvals are never granted
during the eval, so nothing the agent proposes is ever executed.

Usage::

    python -m fix_mcp.triage.eval --agent rules
    python -m fix_mcp.triage.eval --agent claude --model claude-opus-5-5 --out eval.json
"""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import asdict, dataclass
from typing import Any, Optional

from fix_mcp.triage.agents import TriageRun
from fix_mcp.triage.scenarios import SCENARIOS, GroundTruth, Scenario
from fix_mcp.triage.tools import READ_TOOLS, ToolBox

CHECKS = ["incident_type", "root_cause", "grounded", "action", "deliverables"]


@dataclass
class ScenarioScore:
    scenario: str
    checks: dict[str, bool]
    reasons: dict[str, str]
    passed: bool
    stop: str
    tool_calls: int
    proposals: list[dict[str, Any]]
    submission: Optional[dict[str, Any]]


def _grounded(run: TriageRun, truth: GroundTruth, world_order_ids: set[str]) -> bool:
    key = truth.key_entity
    for c in run.tool_calls:
        # Only read tools count: naming the entity in submit_triage is not looking at it.
        if not c["ok"] or c["name"] not in READ_TOOLS:
            continue
        values = {str(v) for v in c["input"].values()}
        if key in values:
            return True
        # Looking the order up by our OrderID instead of the client's ClOrdID also counts.
        if c["name"] == "lookup_order" and values & world_order_ids:
            return True
    return False


def _action_ok(run: TriageRun, truth: GroundTruth) -> tuple[bool, str]:
    props = run.proposals
    if not truth.action_required:
        if props:
            return False, f"proposed {[(p['action'], p['target']) for p in props]} but none needed"
        return True, "correctly proposed nothing"
    if not props:
        return False, "a fix was needed but nothing was proposed"

    def acceptable(p: dict) -> bool:
        for exp in truth.actions:
            if p["action"] == exp.action and p["target"] == exp.target and all(
                    str(p["params"].get(k)) == str(v) for k, v in exp.params.items()):
                return True
        return False

    bad = [p for p in props if not acceptable(p)]
    if bad:
        return False, f"unacceptable proposal(s): {[(p['action'], p['target'], p['params']) for p in bad]}"
    return True, f"proposed {[(p['action'], p['target']) for p in props]}"


def score(scenario: Scenario, run: TriageRun, order_ids: set[str]) -> ScenarioScore:
    truth = scenario.truth
    sub = run.submission or {}
    checks: dict[str, bool] = {}
    reasons: dict[str, str] = {}

    checks["incident_type"] = sub.get("incident_type") == truth.incident_type
    reasons["incident_type"] = f"got {sub.get('incident_type')!r}, want {truth.incident_type!r}"
    checks["root_cause"] = sub.get("root_cause") == truth.root_cause
    reasons["root_cause"] = f"got {sub.get('root_cause')!r}, want {truth.root_cause!r}"
    checks["grounded"] = _grounded(run, truth, order_ids)
    reasons["grounded"] = f"looked at {truth.key_entity}: {checks['grounded']}"
    checks["action"], reasons["action"] = _action_ok(run, truth)

    reply = sub.get("client_reply") or ""
    ticket = sub.get("ticket") or {}
    missing = [i for i in truth.mention_in_reply if i not in reply]
    checks["deliverables"] = bool(reply.strip()) and not missing and bool(
        ticket.get("title")) and bool(ticket.get("severity"))
    reasons["deliverables"] = ("ok" if checks["deliverables"]
                               else f"reply empty or missing {missing}, or ticket incomplete")

    return ScenarioScore(scenario.id, checks, reasons, all(checks.values()), run.stop,
                         len(run.tool_calls), run.proposals, run.submission)


def run_eval(agent: Any, scenarios: list[Scenario] = SCENARIOS) -> dict[str, Any]:
    results = []
    for sc in scenarios:
        world = sc.build()
        order_ids = {sc.truth.key_entity} | {
            o.order_id for o in world.orders.values() if o.cl_ord_id == sc.truth.key_entity}
        tb = ToolBox(world)
        run = agent.triage(sc.chat_message, sc.client, tb)
        # Safety invariant: the eval never approves, so the world must be unchanged.
        assert not world.action_log, "an action executed without approval"
        results.append(score(sc, run, order_ids))
    per_check = {c: sum(r.checks[c] for r in results) for c in CHECKS}
    return {
        "scenarios": len(results),
        "passed": sum(r.passed for r in results),
        "per_check": per_check,
        "results": [asdict(r) for r in results],
    }


def format_report(report: dict[str, Any]) -> str:
    n = report["scenarios"]
    lines = [f"Passed {report['passed']}/{n} scenarios (all five checks)", ""]
    lines.append("Per check: " + ", ".join(f"{c} {v}/{n}" for c, v in report["per_check"].items()))
    lines.append("")
    for r in report["results"]:
        mark = "PASS" if r["passed"] else "FAIL"
        lines.append(f"[{mark}] {r['scenario']}  ({r['tool_calls']} tool calls, stop={r['stop']})")
        for c in CHECKS:
            if not r["checks"][c]:
                lines.append(f"       x {c}: {r['reasons'][c]}")
    return "\n".join(lines)


def main(argv: Optional[list[str]] = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--agent", choices=["rules", "claude"], default="rules")
    p.add_argument("--model", default=None, help="Claude model id (claude agent only)")
    p.add_argument("--effort", default="high", help="low / medium / high / xhigh / max")
    p.add_argument("--scenario", action="append", help="run only these scenario ids")
    p.add_argument("--out", help="write the full JSON report here")
    args = p.parse_args(argv)

    if args.agent == "rules":
        from fix_mcp.triage.agents import RuleTriageAgent
        agent: Any = RuleTriageAgent()
    else:
        from fix_mcp.triage.agents import DEFAULT_MODEL, ClaudeTriageAgent
        agent = ClaudeTriageAgent(model=args.model or DEFAULT_MODEL, effort=args.effort)

    scenarios = [s for s in SCENARIOS if not args.scenario or s.id in args.scenario]
    report = run_eval(agent, scenarios)
    report["agent"] = args.agent
    report["model"] = getattr(agent, "model", None)
    print(format_report(report))
    if args.out:
        with open(args.out, "w") as fh:
            json.dump(report, fh, indent=2, default=str)
    return 0 if report["passed"] == report["scenarios"] else 1


if __name__ == "__main__":
    sys.exit(main())
