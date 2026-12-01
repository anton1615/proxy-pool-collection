---
title: mihomo rejects a VLESS listener whose users are a map, and the stubbed suite stays green
date: 2026-12-01
category: integration-issues
module: public gateway (webui/gateway)
problem_type: integration_issue
component: infrastructure
symptoms:
  - "mihomo exits at start with Parse config error: listener 0: 'users' is not a slice"
  - "the gateway logs controller_reload_failed on every reconcile and GET /<prefix>/sub answers 502"
  - "the whole unit suite passes, because the stub controller and the tests hold the same wrong shape as the code"
root_cause: wrong_api
resolution_type: code_fix
severity: critical
framework_version: mihomo v1.19.34
tags: [mihomo, vless, listener, config-schema, test-double, subscription]
---

# mihomo rejects a VLESS listener whose users are a map, and the stubbed suite stays green

## Problem

`build_config` in `webui/gateway/mihomo.py` wrote each VLESS listener's `users`
as a map keyed by the user name. mihomo reads a list of `{username, uuid}`
objects, so it refused every config that held a listener: the data plane
could not work on any host, while the test suite reported no failure.

## Symptoms

- mihomo v1.19.34 logs `level=fatal msg="Parse config error: listener 0:
  'users' is not a slice"` and exits when it starts on such a config.
- On a reload, `PUT /configs` answers an error; the gateway logs
  `controller_reload_failed`, keeps an empty applied inventory, and answers
  every subscription fetch with 502.

## What Didn't Work

- A stub controller written for the tests applied whatever listener list it
  received, and the test asserted the same map the code wrote. Both sides of
  the check shared one assumption, so a green suite said nothing about
  mihomo's schema.
- Reading mihomo's documentation was not enough on its own: the plan cited
  the VLESS listener reference page, and the map shape still reached the
  branch.

## Solution

Emit the list mihomo declares for a VLESS inbound listener (the VLESS option
struct in the inbound listener package of
[MetaCubeX/mihomo](https://github.com/MetaCubeX/mihomo/tree/Meta/listener/inbound)):
`Users []VlessUser`, with the `inbound:"users"`, `inbound:"username"` and
`inbound:"uuid"` tags:

```python
"users": [{"username": VLESS_USER, "uuid": cfg["vless_uuid"]}],
```

`tests/test_gateway_mihomo.py` pins that list shape. The same one-line change
was run against a real mihomo v1.19.34 in a scratch copy: the gateway's own
`Mihomo` class started the binary, reconciled two instances, each listener
answered a plain GET on its ws-path with 101, and a VLESS-over-WebSocket
request with the configured UUID reached a local echo server through a
socks5-pinned and an http-pinned listener.

## Why This Works

The listener schema belongs to mihomo, not to this repository. A test double
can stand in for the binary's behavior only after its shape has been checked
against the binary's source or the binary itself. With the list in place,
mihomo parses the config, binds each listener, and the gateway's own proof
(a plain GET on the ws-path) passes, so the subscription carries the
instances.

## Prevention

- When the gateway writes config for an external program, take the shape from
  that program's schema (its struct tags or its reference page) and name the
  source in the test that pins it.
- Before trusting a green suite for a config an external binary consumes, run
  the real binary once on the generated config, on a host that has it: start
  it on the config, confirm `PUT /configs` answers 204 and that the listener
  answers 101 on its ws-path. The repository's tests never depend on mihomo,
  so this stays an operator check; the README's live check step 0 is that
  check before anything is published.

## Related Issues

- README "Live check", step 0: one raw WebSocket handshake to a listener's
  node path must answer 101 before the Funnel listeners are published.
