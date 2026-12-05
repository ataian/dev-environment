# Install dev-environment

## Discover

1. Establish the canonical project root. Find nested Git roots, module directories, manifests,
   lockfiles, scripts, CI, Makefiles and test config; derive the native build, check and test
   commands, selector syntax and working directories from them.
2. `dev/`, the cache and every checkout stay disjoint. If a proposed path overlaps, ask for another
   enclosing root before writing.
3. Ask which services the project needs for testing and which loopback port the operator will
   reach through an SSH tunnel. Record the service names in `dev.json`; the published port lives in
   `compose.yaml`.

## Render

1. Write `dev/dev.json`, `dev/compose.yaml`, `dev/Dockerfile` and `dev/Dockerfile.dockerignore` per
   the [toolchain contract](toolchain.md). Put project-specific helpers under `dev/helpers/`.
2. Run `python3 -B <skill>/scripts/install.py --project <root> --rendered <staging>`. Without
   `--rendered` the installer writes the starter (empty `checkouts` and `commands`, no services).
   It copies `dev.sh` to `dev/dev.sh`, the helpers to `dev/helpers/`, `references/toolchain.md` to
   `dev/toolchain.md`, validates the Compose file, publishes the files, writes `dev/AGENTS.md` and
   adds the pointer block to each checkout's `AGENTS.md`. An existing `dev/` without a `dev.json`
   stops the run and asks for inspection.
3. Running the installer again with corrected files updates the install in place. The installed
   `dev.json` stays the base: its `checkouts`, `cache_dir` and `services` are not overwritten, with or
   without `--rendered`, and `commands` are merged verb by verb — for a verb that already exists the
   installed mapping wins, a verb that only the render brings is added, and a rendered mapping that
   differs is reported on stderr with exit 0 and left unapplied. Changing checkouts or services is an edit of `dev/dev.json` followed by a
   re-install. A re-install also drops the three 0.3.1 keys `engine`, `package_test` and
   `test_services` from `dev.json`.

## Functional check

1. `<project>/dev/dev.sh preflight` — expected exit 0.
2. `build`, `check` and `test` once each from the checkout — expected exit 0, build output writable
   by the invoking user.
3. With configured services: `dev.sh start`, request the published loopback port, `dev.sh stop`.
4. Report every command with its exit status. A failing verb is reported, not worked around.
5. To check a committed revision instead of the worktree: `git worktree add "$(mktemp -d)/check" <sha>`,
   then run that checkout's own Compose and smoke command from there. The launcher stays bound to
   the project checkout; the revision check uses the project's own procedure.

## Hermes profile grants

When a Hermes profile should call the launcher without a prompt, add two entries to that profile's
`command_allowlist`: the absolute `dev.sh` path, and the same path followed by ` *`. The first covers
the bare call, the second every call with an argument. Nothing else about the environment depends on
it.
