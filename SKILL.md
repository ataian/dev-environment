---
name: dev-environment
description: Install and use containerized project build and test tools.
version: 0.2.0
platforms: [linux]
---

# Dev environment

1. First establish the operator's project root. If missing, ask for its path and wait. Use that root before inspecting checkouts or writing files.
2. Derive and agree native workflows from checkout manifests, lockfiles, scripts, CI and test config. Follow [installation](references/install.md) for discovery, rendering, explicit upgrades, verification and optional Hermes grants. Use the [toolchain contract](references/toolchain.md) for generated files and command mappings.
3. Report the install path, exact launcher commands, unsupported workflows, verification results and any pending authorization or prerequisite.

## Operate an existing environment

Read the project guide. Run every build, check, and test that needs a project toolchain through the documented launcher verb, including builds for a demo. Report a missing verb or failed invocation; do not install or use a host toolchain as a fallback.

Resolve package paths relative to this skill. Installation uses this package and the selected project's tooling. Host prerequisites and Docker access are in the toolchain contract.
