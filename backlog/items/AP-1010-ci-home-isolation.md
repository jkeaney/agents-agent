---
id: AP-1010
title: "Isolate package build home from runtime doctor tests"
name: "Fix CI install test isolation"
status: done
class: standard
depends: [AP-1001]
files: [tests/test_install_entry.py]
verify: "python3 -m unittest tests.test_install_entry"
slot: none
priority: P1
type: fix
scope: ci
source: "GitHub Actions 49697708727 and reproduced pip rustc diagnostic"
---

## Goal

Stop build tool state from contaminating the runtime home checked by doctor tests.

## Acceptance

- Pip builds in a separate temporary home from runtime tests.
- A Rust proxy that creates .rustup during pip probing reproduces the original setup and leaves the runtime home clean.
- The strict doctor no-home-write assertion remains and targeted tests pass.

## Non-goals

- No weakening assertions, production behavior changes, or workflow suppression.

## Context

- Both Python matrix jobs failed the same test after pip populated its shared temporary home.
