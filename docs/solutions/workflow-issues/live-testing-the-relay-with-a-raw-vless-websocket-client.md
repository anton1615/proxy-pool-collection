---
title: Live-testing the relay with a raw VLESS-over-WebSocket client
date: 2026-12-01
category: workflow-issues
module: public gateway (webui/gateway)
problem_type: workflow_issue
component: infrastructure
severity: medium
applies_when:
  - "running the README live check, or any keep-alive or throughput test, against the relay with a hand-written client instead of a Clash-family app"
  - "reading event=relay lines in the gateway log to decide whether a stream worked"
tags: [vless, websocket, relay, live-check, test-harness, log-reading]
---

# Live-testing the relay with a raw VLESS-over-WebSocket client

## Context

The README's live check starts with one raw WebSocket handshake (step 0) and
later holds a relay stream idle and runs a sustained download (steps 7 and 8).
On a host where no mihomo or FlClash may run, the natural tool is a small
stdlib client: `socket` plus `ssl`, WebSocket framing written by hand, and the
VLESS request built by hand. This session ran the live check that way. Three
keep-alive runs "failed" (round 2 or 3 of a stream got no answer) and were one
step short of being reported as a gateway fault. The fault was in the client.

## Guidance

**One VLESS target header per stream.** A VLESS stream is one TCP connection.
The request header (version, UUID, addon length, command, port, target
address) is the first bytes of the stream and is sent exactly once, followed
by whatever payload the target should receive. Every later write on that
stream is bare payload.

```python
# Wrong: a new target header before every HTTP request on the same stream.
for round in range(n):
    stream.request(host, 80, http_get)      # request() prepends the VLESS header
    stream.recv()

# Right: the header goes with the first payload; later rounds send payload only.
stream.request(host, 80, http_get)
for round in range(n - 1):
    stream.recv()
    time.sleep(every)
    stream.ws.send(http_get)
```

The header itself is small enough to build inline:

```python
target = b"\x01" + socket.inet_aton(ip) if is_ip else b"\x02" + bytes([len(host)]) + host
header = b"\x00" + uuid_bytes + b"\x00" + b"\x01" + struct.pack(">H", port) + target
ws.send(header + first_payload)
```

**Read `event=relay` lines as stream ends.** `Relay._handle` in
`webui/gateway/relay.py` logs one line per connection, after `_splice`
returned. `status` is the answer the instance listener gave to the handshake
(`_status_of`), and `dur` counts from the start of that handshake. The line
therefore says how a stream ended, not whether its payload was delivered:

| Log line | Meaning |
| --- | --- |
| `status=101 dur=0.001` | A handshake answered 101 and closed at once: what live-check step 0 writes for every instance |
| `status=101 dur=900.0` | A stream that lived 900 s: the idle close of step 7 |
| `status=502 dur=10.009` | The listener did not answer the handshake within `header_timeout` |
| `status=404 dur=0.000` | A path the relay refuses: wrong prefix, unknown pool or uid |

A burst of `dur=0.001` lines is a handshake sweep, not a fault. Whether a
test passed comes from the client's own result, never from these lines.

**An idle gap is the upstream's business.** HTTP keep-alive on one stream
reuses one TCP connection through the pool node. When the remote server or
the node drops an idle connection, `Relay._splice` sees the EOF and
propagates it with `shutdown(SHUT_WR)`; the client's next request then ends
at once. That is a property of the node, and it differs per pool: in this
session one node carried a request every 60 s for 17 minutes while another
closed after one 60 s gap. Only a close before `idle_timeout` on a stream
that carried no gap longer than that is the gateway's doing.

**Run an on-host control next to the public path.** The same client with the
relay's loopback address and no TLS (`host 127.0.0.1`, the relay port)
removes Funnel and TLS from the picture. A failure that appears only on the
public path, with the handshake as its failing stage, is the path.

**Size transfers for the action being tested.** A relay stream on a fast
host can carry 100 MB in about 4 s. To act during a download, use 200 MB and
act about 1 s in, and check the client's byte count against the file size.

## Why This Matters

When the header is re-sent, the listener has already dialed the target, so
mihomo forwards the second header as payload on the same TCP connection. The
remote server answers a malformed request or closes the connection, and the
client sees silence or EOF two or three exchanges in. The gateway log shows
`status=101` with a duration of a minute or more, which reads as "the relay
closed an active stream". Chasing that costs an afternoon and can end in a
wrong bug report against the relay.

## When to Apply

- Any hand-written client for the relay: handshake check, idle hold,
  keep-alive, throughput, or a download that must survive a reload.
- Any time the gateway log is the evidence for a relay result.

## Examples

Idle close, measured from the handshake: upgrade the WebSocket, send
nothing, wait for the close. Expected at `idle_timeout` (`900` in
`webui/gateway/config.example.json`); measured 900.1 s on the host and 902 s
through the public path.

Keep-alive with the rule applied: one stream, a request every 60 s, 17
rounds, never closed, over 1064 s.

Reload during a download: a `PUT /configs` to the controller with the same
config text, issued 1 s into a 200 MB download, came back in 2.5 s; the
download ran to its last byte and the log held no new
`proxy listening at` line, so the listeners were not re-created.

## Related

- README, "Live check": steps 0, 7, and 8.
- `docs/solutions/integration-issues/mihomo-vless-listener-users-list.md`:
  the other live-check lesson, a listener config mihomo refuses.
