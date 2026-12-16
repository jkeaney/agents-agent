---
id: AP-1011
title: "Update the project devcontainer for aa and GitHub CLI"
name: "Repair development container"
status: done
class: standard
depends: [AP-1001]
files: [.devcontainer/devcontainer.json]
verify: "python3 -m unittest tests.test_install_entry"
slot: none
priority: P1
type: fix
scope: devcontainer
source: "owner container report and aa rebrand"
---

## Goal

Make the project development container rebuild with aa and gh available.

## Acceptance

- The source launcher symlink uses bin/aa and provides aa.
- GitHub CLI is installed during container creation.
- Configuration is valid JSON; existing volumes and compatibility environment remain intact.

## Non-goals

- No rebuild, GitHub authentication, publication or shared data changes.

## Context

- AP-1009 repaired the running private devcontainer; this separate preparation copy needs the equivalent change.
