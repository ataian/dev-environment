# Install dev-environment

## Discover and confirm

1. Establish the operator's project root before discovery or writes. Resolve it to a canonical absolute directory. Find actual nested Git roots and module directories. Inspect their guides, manifests, lockfiles, scripts, CI, Makefiles, test config and existing helpers. Derive native build, check, test, selector syntax, working directories and prerequisites from those sources.
2. Confirm ambiguous checkout, module and service choices before writing. The runner requires source mounts, `<project>/dev/` and the cache to be disjoint. If the supplied root is also the source checkout or the proposed paths overlap, stop and ask for a suitable enclosing root or layout. Do not change checkout boundaries or infer paths from a fixed directory depth.
3. Agree supported workflows with the operator: native `test-selected` when supported, `start` for selected services and approved dependencies, and any project-specific unit, `profile` or E2E workflow needed. Use `services: []` when none are selected. Mark unselected `profile` and E2E unsupported. Confirm Docker probes and Hermes profile grants separately before execution.
4. Check host and project prerequisites for the selected scope using the [toolchain contract](toolchain.md). For each selected custom helper, trace all called scripts, data, images and service dependencies. Bundle adapted host resources under `dev/helpers/` and container resources at `/opt/project-dev`. Use the configured checkout and acquired tools image for any isolated runtime helper. Keep Java and similar tools in the image, document remaining host tools such as `jq` or `timeout`, and preserve applicable isolation and scoped cleanup checks. Obtain separate approval for any required socket or privileged workflow. Omit MTB-specific helpers and inputs when unused.

## Render, check and publish

1. Stage candidates away from their destinations. Render `dev.json`, `Dockerfile`, `Dockerfile.dockerignore` and `compose.yaml` from observed requirements. Prepare byte- and mode-preserving copies of `scripts/dev.sh` for `dev/dev.sh` and `scripts/{dev-runner.py,run-in-tools.sh}` for `dev/helpers/`. Distribute only the skill, its references and shipped scripts. Keep package tests and planning files outside the install.
   - On explicit installer upgrade, use the approved current `dev.json` bytes or their verified digest as the merge base. Add only missing command definitions. Retain equal definitions, all other existing commands, unknown keys and cache contents. A conflicting definition blocks publication. Recheck the approved merge base before writing. Apply the trusted-prior-bytes rule below to changed owned helpers and other replaced installer files. `dev.sh update` refreshes the tools image only.
2. Prepare a short `dev/AGENTS.md`. Record each selected checkout and native working directory, prerequisites, exclusions and exact supported invocations. Render the canonical absolute launcher path, verb and any concrete selector as single POSIX-shell command lines (for example with Python `shlex.join`), usable from the nested checkout. Stop if a command cannot be rendered safely on one line. Use Markdown backtick delimiters that preserve the exact commands. List `help`, `build`, `check`, `test`, `update` and only configured optional verbs. Label pending probes and unsupported workflows.
3. Preflight every destination, including parent directories, the cache and each checkout-root `AGENTS.md` using the pointer rule below. Refuse symlinks, unexpected file types, foreign files at target paths and unreviewed changes to prior installer files. An identical verified file is a no-op. Replace a changed installer file only when a trusted prior copy or digest proves the current bytes and the operator approves the replacement. For an explicit `dev.json` upgrade, use the approved merge base above. Preserve unrelated files and cache contents. If a destination conflicts or a required prerequisite fails, stop before publication and report it. Recheck destination identity before writing. Publish the checked install files and create the project-local writable cache outside source and install mounts if absent. Use `cmp` on all three installed scripts and verify `help`. Before the first runtime probe, validate Compose with the approved local context and Docker/Compose overrides unset:

   ```bash
   python3 - "$install" <<'PY'
   import os
   import sys

   docker_overrides = {
       "DOCKER_HOST", "DOCKER_CONTEXT", "DOCKER_CONFIG", "DOCKER_CERT_PATH",
       "DOCKER_TLS", "DOCKER_TLS_VERIFY", "BUILDX_BUILDER", "BUILDKIT_HOST",
   }
   env = {
       key: value for key, value in os.environ.items()
       if key not in docker_overrides and not key.startswith("COMPOSE_")
   }
   env["DEV_TOOLS_IMAGE"] = "dev-tools:config-only"
   env["DEV_TOOLS_USER"] = f"{os.getuid()}:{os.getgid()}"
   install = sys.argv[1]
   argv = [
       "docker", "--context", "default", "compose", "--env-file", "/dev/null",
       "-f", f"{install}/compose.yaml", "config", "--quiet",
   ]
   os.execvpe(argv[0], argv, env)
   PY
   ```

   Set `install` to the canonical `dev/` path. If current authorization covers rendering only, report Compose validation and runtime probes as pending.
4. In each selected checkout's root `AGENTS.md`, use one installer-owned block. Compute the Markdown link from that checkout root to the actual `dev/AGENTS.md` and verify it resolves there. For `sample-project/sources/amber-engine/`:

   ```markdown
   <!-- dev-environment: begin -->
   For containerized builds, checks and tests, read [the dev guide](../../dev/AGENTS.md).
   <!-- dev-environment: end -->
   ```

   Add the block if absent. Leave identical text untouched on reinstall. If the link changes, replace only a single block whose bytes match the previous verified installer block. Stop on malformed or duplicate markers, an unrecognized edit within the block, or a competing pointer. Preserve all bytes outside the block, including unrelated instructions. Recheck the original file before replacing it and verify exactly one resolving pointer after writing.
5. If Hermes integration was requested, complete the launcher grant and list readback below before workflow verification. Otherwise use the already authorized operator context. From the actual nested checkout, run the exact documented check command and one existing representative test per selected test workflow through the launcher. Use the selected verb where supported. For browser tests observe app readiness, browser startup, the requested tests and disposable runtime shutdown. In `dev/AGENTS.md` record command, selected test and result (including exit status). If a probe is unavailable, cannot isolate a representative test, or fails, record the concrete blocker and pending or failed status. Keep new tests and full-suite qualification outside routine installation.

## Hermes grants

1. For requested Hermes integration, identify the authorized profiles (Planner, Coder and Reviewer for a team), their actual config paths and the installed Hermes version. Verify native approval behavior and obtain operator approval for the profiles and the two launcher entries before writes.
2. Let `P` be the safely rendered, literal absolute path of the bound `dev.sh`. Derive exactly two entries from that path: `P` for bare invocation and `P + " *"` for invocations with arguments. Apply both to every target profile. Role, verb and selector do not determine the entries. The launcher validates arguments. Use the same rendering in the guide and terminal. Hermes 0.23.1 trims command text and entries, then compares literals and uses case-sensitive glob matching for entries containing `*`, `?` or `[`, even inside quotes. Stop if `P` is unsafe, contains a glob metacharacter, or the version or approval is unavailable. The derived suffix is the only new wildcard. Preserve native shell guards, hardline rules and operator denies. Add no generic Docker or shell grants.
3. Publish the checked launcher before grants. Merge the two entries into each current `command_allowlist`. Preserve existing entries and unrelated settings. Stop on malformed config or a concurrent change that cannot be reconciled safely. Read back each effective list and verify the expected entries and preservation before workflow verification. In an isolated profile with normal guards enabled, check the documented rendering and a nearby ungranted rendering. Record native matched rule and approval provenance when flagged, or record ordinary pass without exposed approval provenance. If authority, readback or behavior cannot be verified, report the grant step as incomplete.
