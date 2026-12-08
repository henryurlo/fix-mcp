# Human Approval for Risky Actions

**One sentence:** the MCP server itself refuses to run any action that touches
orders, FIX sessions, venues or reference data unless a named human approved
that exact action, and it writes every attempt to a tamper-evident log.

Code: [`src/fix_mcp/approvals.py`](../src/fix_mcp/approvals.py).
Tests: [`tests/test_approvals.py`](../tests/test_approvals.py).

## Why it lives in the server, not the prompt

A prompt saying "always ask before resetting a session" is a request. A model can
ignore it, misread it, or be talked out of it by text inside a client message.
A check in the server is a rule: the code path that resets the session is not
reached without a valid approval, whatever the model writes. This is the same idea
as a four-eyes check or a change ticket on a trading desk: the person who wants the
change is not the person who signs it off.

## The four classes of tool

Every tool is listed once in `TOOL_RISK`:

| Class | Meaning | Examples | Gated? |
|---|---|---|---|
| `read` | Looks, changes nothing | `query_orders`, `check_fix_sessions`, `tail_logs` | No |
| `sim` | Drives the training simulator; no real-desk equivalent | `advance_time`, `inject_event`, `save_snapshot` | No |
| `approval` | The approval plumbing itself | `request_approval`, `get_approval_audit` | No |
| `risky` | Changes orders, sessions, venues, reference data | `send_order`, `cancel_replace`, `fix_session_issue`, `reset_sequence`, `release_stuck_orders`, `update_venue_status` (route-away), `cancel_algo` | **Yes** |

**Fail closed:** a tool that is not in the list counts as risky. A test fails if a
new tool is added without declaring its class, so nobody can forget.

## The flow, step by step

```
 Agent                         Server                         Human operator
   |  reset BATS sequence  -->   BLOCKED, nothing ran
   |  request_approval     -->   APR-1A2B3C4D, pending
   |  "please approve APR-1A2B3C4D"  ---------------------->  reads tool + exact arguments
   |                                                          fix-mcp-approve <code> --by Henry
   |  <------------------------------------------------------ token (signed, 5 min, single use)
   |  reset BATS + token   -->   checks token, runs once, logs "executed by Henry"
   |  same token again     -->   BLOCKED: already used
```

1. **Request.** The agent calls `request_approval` with the tool, the exact
   arguments and its reason. Nothing runs. The server stores the request and
   prints a command for the human.
2. **Approve.** The human runs `fix-mcp-approve <code> --by "Name"` in their own
   terminal. It shows the tool and arguments and asks `Approve exactly this? [y/N]`.
3. **Token.** Approval produces a token holding the request id, the tool, a
   fingerprint (SHA-256) of the exact arguments, the approver's name and an expiry,
   signed with HMAC-SHA256 using a secret (`FIX_MCP_APPROVAL_SECRET`) that only the
   server and the operator's terminal have. The agent never sees the secret, so it
   cannot make its own tokens.
4. **Execute.** The agent calls the risky tool again with `approval_token`. Right
   before the tool runs, the server checks, in order: the signature is genuine;
   the tool matches; the arguments match the fingerprint; the token has not expired;
   the request was issued by this server and not denied; the token was never used.
   Any failure means `BLOCKED`, nothing runs, and the reason is logged.

## What each check stops

| Check | Attack or mistake it stops |
|---|---|
| Signature | The agent inventing a token |
| Same tool | Using an approval for "resend" to run a "cancel" |
| Argument fingerprint | Approval for "reset BATS to 2450", agent sends "reset BATS to 1" |
| Expiry (default 300 s) | An old approval used hours later when the market has moved |
| Single use | One approval replayed to run the same action ten times |
| Request issued here and not denied | Tokens for requests the server never saw, or that a human said no to |
| Named human approver | The agent signing as "claude" or "agent" |

## The audit log

Every risky attempt adds one line to `logs/approval-audit.jsonl` (set
`FIX_MCP_AUDIT_LOG` to move it): time, event (`requested`, `approved`, `denied`,
`blocked`, `executed`), request id, tool, arguments, who asked, who approved, the
decision, and the result (`ok` or `error`).

It is **append-only**: the code has no edit or delete. Each line also stores the
hash of the line before it (a hash chain, the same idea a blockchain or a
write-once compliance store uses). Change or remove any old line and
`AuditLog.verify()` reports the chain as broken. The `get_approval_audit` tool shows
the latest lines and whether the chain is intact.

## The console

The local web console (`/api/tool`, a human clicking buttons) runs risky tools
directly by default, logged as `operator_direct` with actor `dashboard`, so the demo
keeps working. That endpoint has no login, so this is only safe on your own
machine. Set `FIX_MCP_APPROVAL_SCOPE=all` to gate the console too; in a real
deployment the console would sit behind single sign-on and approvals would be a
button there.

## Settings

| Variable | Default | Purpose |
|---|---|---|
| `FIX_MCP_APPROVAL_SECRET` | random per run | Shared by the server and `fix-mcp-approve`. If unset, only in-process approvals work. |
| `FIX_MCP_APPROVAL_TTL` | `300` | Token lifetime in seconds |
| `FIX_MCP_AUDIT_LOG` | `logs/approval-audit.jsonl` | Audit file |
| `FIX_MCP_APPROVAL_SCOPE` | `agent` | `all` also gates the web console |

## How to explain it in an interview (30 seconds)

"The agent can investigate freely, but anything that changes orders or sessions is
blocked in the server unless a human approved that exact action. The approval is a
signed token bound to the tool and its arguments, valid once and for five minutes,
so the model cannot forge it, reuse it, or swap in different parameters. Every
attempt, allowed or blocked, goes into a hash-chained append-only log, which is what
an auditor or a post-incident review would ask for."

## Known limits

- Requests live in server memory; restarting the server drops pending requests
  (the audit file survives).
- The secret is a shared value in an environment variable. A real firm would keep
  it in a secrets manager and identify approvers through SSO, not a typed name.
- The triage agent (`fix_mcp.triage`) has its own gate of the same design for its
  simulated world; merging the two is on the backlog.
