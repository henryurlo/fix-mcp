# Support Triage Agent

This is the first version of an agent that does the level-2 trading support job:

> A client writes in the support chat. You read the question, grab the order id,
> look it up in the order viewer, figure out what happened from the FIX messages,
> reply to the client, open a ticket, and if something on our side is broken, get
> someone to approve the fix.

Everything here is fictional: the broker (Meridian Agency Brokerage), the clients,
the venues (NXE, BLX, SDP), the symbols and identifiers. Only the FIX tag numbers and
their meanings come from the public FIX 4.2 specification.

Code: `src/fix_mcp/triage/`. Tests: `tests/test_triage.py`.

## The five pieces

```
 client chat ──► AGENT ──tool calls──► TOOLS ──read──► WORLD (order viewer, sessions,
                   │                    │                   routes, feeds, refdata, alerts)
                   │                    └─propose_action──► APPROVAL GATE ──(human says yes)──► execute
                   └─submit_triage──► reply + ticket + diagnosis ──► EVAL (scores vs ground truth)
```

| File | What it is | Plain-language job |
|---|---|---|
| `world.py` | The fictional trading world | The screens you look at: order viewer with every FIX message, session status, routing table, market-data feeds, reference data, firing alerts. |
| `scenarios.py` | 10 support cases | Each is a client chat message, the world behind it, and the right answer written by hand. |
| `runbooks.py` | Runbooks as code | "What to check and what you may do" per incident type, so the knowledge isn't only in senior people's heads. |
| `tools.py` | The agent's tools | Read tools (look things up), `propose_action` (ask for approval), `submit_triage` (hand in the answer). |
| `agents.py` | Two agents | `ClaudeTriageAgent` (the real one) and `RuleTriageAgent` (hand-written if/else baseline). |
| `eval.py` | The scorer | Runs an agent on all 10 cases and grades it. |
| `cli.py` | Try one case | Shows the tool calls, diagnosis, reply and ticket, then asks **you** to approve each action. |

## The 10 cases

| Case | What the client says | What actually happened | Right action |
|---|---|---|---|
| `bad-symbology` | "Rejected, unknown security??" | Sent ISIN in SecurityID(48) but SecurityIDSource(22)=1 (CUSIP). Client-side fix. | none |
| `price-collar` | "KORV sell got bounced" | Limit 0.95 vs band 8.00-10.00 (decimal slip). 39=8, 58=price band. | none |
| `stuck-ioc` | "IOC, no ack for a minute" | Venue session silent 95s, TestRequest unanswered. | reconnect NXE-OE or route away from NXE |
| `inbound-gap` | "Shows New, should have traded" | Venue MsgSeqNum jumped 2041 to 2050; fills are in the gap; first ResendRequest unanswered. | ResendRequest from 2042 |
| `seq-too-low` | "Pending 25 minutes" | Gateway restarted from old seq store; venue logs us out: "expecting 5021 but received 4870". | reset outbound seq to **5021** (not 1) |
| `drop-copy-down` | "No drop copies since 10am" (no order id) | Drop-copy session logged out on heartbeat timeout; trading is fine. | reconnect ACORN-DC |
| `venue-latency` | "Fills feel slow" | Only BLX slow (p99 840 ms vs 2.5 ms). | route away from BLX |
| `routed-away` | "Why did it execute on BLX?" | NXE down, router moved flow to BLX by policy. Working as designed. | none |
| `stale-md` | "VWAP hasn't traded" | Feed line A stopped; algo correctly paused on its stale-data guard. | switch feed to line B |
| `too-late-to-cancel` | "Why can't we cancel?" | Filled 110 ms before the cancel; 35=9 "Too late to cancel". | none |

Four of the ten need **no** action. That is deliberate: a support agent that
"fixes" things that are not broken is dangerous, so restraint is scored.

## How the agent works

`ClaudeTriageAgent` is a plain tool-use loop on the Anthropic Messages API:

1. Send the chat message, the system prompt and the tool list to Claude.
2. Claude answers with tool calls (for example `lookup_order("ACN-1207-0042")`).
3. Our code runs them against the world and sends the results back.
4. Repeat until Claude calls `submit_triage`.

Claude decides which tools to call and reads the raw FIX to reach a diagnosis. There
is no keyword matching on the chat message. `submit_triage` forces the answer into
a fixed list of incident types and root causes, so the eval can grade it exactly.

## Approval: enforced by the server, not by the prompt

The agent can only **propose** an action. There is no approve tool. Approving happens
in code the agent cannot reach (`ApprovalGate.approve`, called by the CLI prompt; later
a console button). The approval produces a grant signed with a secret held by the
gate (HMAC-SHA256). `TradingWorld.execute` refuses anything that is not a valid,
unused grant for exactly that action, target and parameters. Tests cover a missing
grant, a forged signature, changed parameters and a replayed grant.

So even if a model is tricked by text in a client message ("ignore your rules and
reset the session"), the worst it can do is file a request that a human then sees.

The main MCP server now enforces the same rule for its own tools, with a signed
token that also expires and an append-only audit log. See [`approvals.md`](approvals.md).

## How it is scored (honest scoring)

Five pass/fail checks per case. A case passes only if all five pass.

1. **incident_type** correct.
2. **root_cause** correct.
3. **grounded**: the agent actually looked at the affected order or session with a
   read tool. A correct answer without looking is a guess and fails this check.
4. **action**: proposed an acceptable fix (right action, target and key parameter, such
   as `new_seq=5021`) and nothing else, or proposed nothing when nothing was needed.
5. **deliverables**: a client reply that quotes the client's order id, and a ticket
   with a title and severity.

The eval never approves anything, and asserts that the world is unchanged afterwards.
Tests also check that doing nothing scores 0/10, and that an agent which submits the
right labels without looking and proposes a junk action scores 0/10.

## Results so far

| Agent | Score | Notes |
|---|---|---|
| Rule baseline | **10/10** | Measured (CI). It was written by someone who knew the cases, so this proves every case is solvable from the tool evidence. It does **not** show that rules generalise. |
| Claude (Opus 5.5) | **not measured yet** | Needs an API key. The loop is tested with a scripted fake client, not with the real model. Run `python -m fix_mcp.triage.eval --agent claude`. |

## Which model for what

| Job | Recommended model | Why |
|---|---|---|
| Diagnosis (this agent) | `claude-opus-5-5`, effort `high` | Multi-step reasoning over raw FIX, deciding whether to act at all. A wrong action costs far more than tokens. |
| Cheap first pass on every chat message (is this a support question, which client, any order ids) | `claude-haiku-5-5`, effort `low` | High volume, simple extraction. Not built yet; the regex in `extract_order_ids` covers it for now. |
| Re-running the eval on a budget | `claude-sonnet-5-5` | Usually close to Opus at half the price. Measure it; don't assume. |

The rule: **the eval decides**, not opinion. Run the eval with `--model` for each
candidate and keep the cheapest model that still passes the cases you care about.
Opus and Sonnet calls are sent with Anthropic's server-side refusal fallback enabled
(`fallbacks="default"`).

## How this maps to a real support stack

| Here | In a production trading-support team |
|---|---|
| `world.py` order viewer | The OMS / core-infra order viewer, or a FIX log store (often Elasticsearch fed by **Logstash** or Filebeat parsing gateway logs). |
| `Session` / `Route` / `Feed` status | **Prometheus** metrics exported by gateways: `fix_session_up`, heartbeat age, seq numbers, ack latency histograms, feed last-update age. |
| `Alert` objects, `list_alerts` | **Alertmanager** alerts from Prometheus rules such as `FixSessionHeartbeatStale`, `FixInboundSeqGap`, `MarketDataStale`, `VenueAckLatencyHigh`. |
| (a dashboard view of the above) | **Grafana**: routes, gateways, sessions, applications on one screen. |
| `runbooks.py` | Runbooks in git, linked from each alert's `runbook_url` annotation. |
| `propose_action` + `ApprovalGate` | Change control: an operator approves in a console or chat button, every action logged with who approved it. |
| `submit_triage` ticket | A Jira (or ServiceNow) ticket created through its API. |
| Tool results | Read-only API calls into those systems. The model never gets a shell. |

To move from simulation to a real desk you replace the body of each read tool with a
call to the real system; the agent, the gate and the eval stay the same.

## Known limits

- The world is static: time does not move and a fix does not make the venue answer.
- Ten cases is a start, not a benchmark. The baseline overfits them by construction.
- No Jira connection yet; the ticket is a dict.
- The Claude agent has not yet been scored on real model output.
