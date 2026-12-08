# Backlog and Incident Taxonomy

FIX-MCP is being narrowed to one goal: an **SRE platform for trading connectivity**.
It watches the plumbing between a broker, its clients, and the markets, detects
incidents, helps an operator diagnose them, and runs approved recoveries.

The agency-broker side (order routing as a business, client onboarding, compliance)
is deferred.

## Incident taxonomy

These are the incident types the platform must eventually detect and diagnose. They
come from day-to-day trading-support work, ordered from the bottom of the stack up.
Every new tool, monitor, scenario, and score should name which of these it covers.

| # | Incident type | What it looks like on the desk | Signals to detect it | First diagnostic questions |
|---|---|---|---|---|
| 1 | **TCP connection down / flapping** | Venue or client unreachable; repeated connect/disconnect | Socket state, connect failures, reconnect count, last bytes received | Is it one counterparty or many? Network, firewall, or the remote host? |
| 2 | **FIX session down or not logged on** | TCP is up but Logon rejected, or session drops after Logout | Session state, Logon/Logout/Reject reason (Text 58), heartbeat age vs HeartBtInt | Was the Logon rejected (why), or did heartbeats stop? |
| 3 | **Sequence gap / mismatch** | Counterparty expects a different MsgSeqNum; ResendRequest storm; "MsgSeqNum too low" | Expected vs actual inbound/outbound seq, ResendRequest (35=2), SequenceReset (35=4) | Who is ahead? Resend, gap-fill, or agreed reset to the **counterparty's** expected number? |
| 4 | **Stuck order** | Order sent, no ack (no 35=8) or stuck in PendingNew / PendingCancel | Order age vs ack SLA, orders per session with no ExecutionReport | Is the session healthy? Did the venue receive it? Cancel, resend, or call the venue? |
| 5 | **Rejected order** | Venue or OMS rejects (35=8 OrdStatus=8, or 35=3 / 35=j) | Reject reason (Text 58, OrdRejReason 103, SessionRejectReason 373), reject rate by venue/symbol/client | Bad symbol or reference data? Limit/risk check? Venue halt or SSR? |
| 6 | **Latency spike** | Acks and fills arrive slowly; algos fall behind schedule | Order-to-ack latency percentiles, heartbeat round trip, queue depth | Is it one venue or all? Our side (CPU, GC, queue) or theirs? |
| 7 | **Market-data problem** | Stale, crossed, or missing quotes; feed gap | Last-update age per symbol/feed, crossed/locked books, feed sequence gaps | Is the feed down or one symbol? Should algos pause? |
| 8 | **Routing / failover** | Order executed on a different venue than expected | Route state per venue (primary / routed-away), ExDestination (100) | Was it a route-away by policy (working as designed) or a misroute? |

Drop-copy sessions count as type 2 (a FIX session down), but they deserve their own
check: trading keeps working while the client's risk system goes blind.

### Design rule that follows from this

Incidents are **typed and keyed by what they affect** (a TCP link, a FIX session, an
order id, a symbol/feed), not just "session down". A tool result or score should be
able to say "incident type 3 on session BATS" or "incident type 4 on order ORD-1234".
Fixes in this backlog are checked against that rule so the code does not end up
handling only session drops.

## Primary objective (from 2026-12-08)

A **support triage agent** that does the level-2 support job: read a client chat,
find the order id, look it up in the order viewer, diagnose from the FIX messages,
draft the client reply and the ticket, and propose (never execute) the fix.
First version: `src/fix_mcp/triage/`, explained in [`triage-agent.md`](triage-agent.md).
Next steps for it:

- Measure the Claude agent on the eval (Opus 5.5 vs Sonnet 5.5 vs Haiku 5.5) and record the numbers.
- Add held-out scenarios the rule baseline was not written against.
- Wire `propose_action` approvals into the console and `create_ticket` into Jira (item 8).
- Stretch: voice simulation of calling a venue desk about a stuck order.

## Ordered backlog

1. **Install, CI, and README truth.** Pin `mcp<2` (mcp 2.x removed `Server.list_resources`),
   keep CI green, make the README describe what actually works.
2. **FIX sequence semantics.** A sequence reset must set the session to the number the
   counterparty expects (or an operator-supplied number), not force `1`.
   Covers incident type 3.
3. **Honest tool results and scoring.** Errors return `ok: false`; unknown event types in
   `inject_event` are rejected, not silently accepted; scoring only gives credit for
   actions that actually fixed something.
4. **Server-enforced approval.** Done. Every tool declares a risk class; risky ones are
   blocked unless they carry a human-signed, single-use, expiring token for the exact
   arguments; every attempt goes to a hash-chained audit log. See [`approvals.md`](approvals.md).
   Follow-ups: an approve button in the console behind a login, and one shared gate
   for the server and the triage agent.
5. **One end-to-end scenario on the real TCP path** (session drop -> detect -> diagnose ->
   approve -> recover over a real FIX TCP connection).
6. **Health monitor** that emits typed incidents for types 1 to 7 above.
7. **Real tool-calling agent** on the server side, using the MCP tools.
8. **Ticketing**: `create_ticket` to Jira with a JSON-file fallback; trim unused Postgres;
   record a demo video.
