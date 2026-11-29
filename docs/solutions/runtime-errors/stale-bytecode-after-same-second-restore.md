---
title: A source file restored within the same second keeps running its old bytecode
date: 2026-11-29
category: runtime-errors
module: local Python tooling (tests, mutation checks)
problem_type: tooling
component: development_environment
symptoms:
  - "a test keeps failing after the source was reverted to a version that had passed"
  - "the traceback names a line that no longer contains the raise it reports"
  - "dis shows a constant in the bytecode that the source file does not contain"
  - "clearing __pycache__ makes the failure disappear with no source change"
root_cause: stale_bytecode
resolution_type: environment_change
severity: medium
tags: [python, pycache, bytecode, mutation-testing, test-loop, false-failure]
---

# A source file restored within the same second keeps running its old bytecode

## Problem

A mutation check edited `adguardpool.py`, ran the tests, and restored the file
from a backup. The tests then kept failing in a way that made no sense: the
traceback pointed at `dial_node`, reported `NodeFailure`, and the line it named
(`raise AccountDead(status)`) raises a different class entirely. Reading the
source, `inspect.getsource`, and grepping the file all showed the correct code.

The conclusion drawn first — a shared base class or an external configuration
alias — was wrong. Both classes subclass `Exception` directly, nothing in the
repository aliases them, and no `conftest.py`, `sitecustomize.py`, or `PYTHON*`
environment variable was in play.

## Root cause

CPython validates a timestamp-based `.pyc` with two fields only: the source's
`mtime` **in whole seconds** and its size in bytes. Editing a file and restoring
it inside the same second, to a version of the same byte length, produces a
`__pycache__` entry that still "matches" the source. The interpreter then runs
the mutated bytecode while every human-readable view shows the restored source.

`dis` against the loaded code object is what settles it: the 407 branch loaded
`NodeFailure`, proving the executing code was not the file on disk.

## Fix

```bash
rm -rf pools/adguard-pool/__pycache__ tests/__pycache__
```

Then re-run. To keep it from happening again, either `touch` the source after a
restore, or run the mutation check with `PYTHONDONTWRITEBYTECODE=1`.

## Rules of thumb

- A failure whose traceback contradicts the source: disassemble the loaded code
  object (`dis.get_instructions(fn)`) before changing anything.
- Any mutate-then-restore loop is a stale-bytecode candidate. Prefer a copy of
  the file in a scratch directory, or export `PYTHONDONTWRITEBYTECODE=1` for the
  whole check.
- Before blaming a shared base class, an import alias, or configuration, print
  the identity of the classes you think are involved (`A is B`) and confirm no
  second copy of the module exists on disk (`find / -name <module>.py`).
