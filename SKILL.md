---
name: dev-environment
description: Set up a containerized build, check and test environment for a project.
version: 0.4.2
platforms: [linux]
---

# Dev environment

1. Establish the operator's project root. If it is missing, ask for its path and wait.
2. Discover checkouts, native build, check and test commands, selector syntax and working
   directories from manifests, lockfiles, scripts and CI.
3. Render the environment under `<project>/dev/` as described in
   [installation](references/install.md). Use the [toolchain contract](references/toolchain.md) for
   the file formats and the Compose layout.
4. Run the functional check from [installation](references/install.md#functional-check) and report
   each command with its exit status.
5. Report the install path, the exact launcher commands, the published service port and any
   workflow the project does not support.

## Operate an existing environment

Read `dev/AGENTS.md` and run builds, checks and tests through `dev.sh`; do not install or use a
host toolchain as a fallback. Report a failing verb instead of working around it.
