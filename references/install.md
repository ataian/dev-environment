# Install dev-environment

## Discover

1. Establish the canonical project root. Find nested Git roots, module directories, manifests,
   lockfiles, scripts, CI, Makefiles and test config; derive the native build, check and test
   commands, selector syntax and working directories from them.
2. `dev/`, the cache and every checkout stay disjoint. If a proposed path overlaps, ask for another
   enclosing root before writing.
3. Ask which services the project needs for testing and which loopback port the operator will
   reach. Record the service names in `dev.json`; the published port lives in `compose.yaml`.

## Render

1. Write `dev/dev.json`, `dev/compose.yaml`, `dev/Dockerfile` and `dev/Dockerfile.dockerignore` per
   the [toolchain contract](toolchain.md). Put project-specific helpers under `dev/helpers/`.
2. Install from the chosen staging directory. Omit `--rendered` for the starter with empty
   checkouts, commands and services.
   - Standalone, caller's Docker selection:
     `python3 -B <skill>/scripts/install.py --project <root> --rendered <staging>`.
   - Standalone, explicit context and its namesake builder: add `--context <name> --builder <name>`.
   - Maker first install: Read `Engine-Bindung` from `HERMES.md` under `## Team-Infos`. Pass
     that absolute path as `<binding>` in
     `python3 -B <skill>/scripts/install.py --project <root> --rendered <staging> --engine <binding>`.
3. The installer stages `dev/dev.sh`, `dev/helpers/`, the project config, `dev/AGENTS.md` and
   `dev/toolchain.md`. It validates Compose before publication and adds a managed guide pointer
   to each Git checkout's `AGENTS.md`. An existing `dev/` without `dev.json` requires inspection
   before installation can proceed.

## Reinstall or update

- Keep installed `checkouts`, `cache_dir` and `services`. Keep installed command mappings
  and add new rendered verbs. Report conflicting rendered mappings on stderr with exit 0. To change
  installed mappings, checkouts or services, edit `dev/dev.json` before reinstalling. The installer
  drops obsolete `package_test` and `test_services` keys.
- An installed `engine` requires explicit engine selection on reinstall. Changing an installed
  binding or replacing existing bound launcher bytes requires `--engine`. Using `--engine`
  on any existing installation requires an approved `--before` snapshot, even if the prior
  `engine` is absent. Staged preflight verifies the selected binding before publication.

### Approved bound reinstall

1. Apply intended changes to installed `dev/dev.json` and keep local notes outside the generated
   block in `dev/AGENTS.md`. For replacements of `Dockerfile`, `compose.yaml` or
   `Dockerfile.dockerignore`, stage only the intended render files and include a staged `dev.json`
   (a copy of the edited installed config is sufficient).
2. After those edits, capture and approve the installed before-state. Record the exact prior
   `engine` (null if absent), `files` keyed by path relative to `dev/`, and `pointers` keyed by
   absolute path. Include each existing managed file (`dev.sh`, `helpers/dev-runner.py`,
   `helpers/run-in-tools.sh`, `dev.json`, `Dockerfile`, `compose.yaml`, `Dockerfile.dockerignore`,
   `AGENTS.md`, `toolchain.md`) and each existing `AGENTS.md` in a configured Git checkout.
   Each file or pointer entry accepts a SHA-256 string or an object with `sha256` and integer
   `mode`. Digest-only launcher entries require their Git baseline mode. Record modes to check
   them and approve nonstandard launcher modes.
3. Run `python3 -B <skill>/scripts/install.py --project <root> --engine <binding> --before <snapshot>`.
   Add `--rendered <staging>` to supply replacements. Matching the approved installed inventory
   allows explicit render replacements at their installed modes. Unsupplied render files stay in place.

The installer regenerates the block between `<!-- dev-environment: guide begin -->` and
`<!-- dev-environment: guide end -->` from the resulting config. It preserves local prose outside
the markers and rejects malformed markers. Keep a staged `AGENTS.md` out of the reinstall when an
installed guide exists, or supply an exact copy. Reconcile differing rendered copies of existing
project helpers and overlapping launcher script changes before retrying. If installed state changes
after approval, review the changes and capture a fresh approved snapshot. A failed stage or
publication preserves the prior installation.

## Hermes profile grants

For standalone use, when a Hermes profile should call the launcher without a prompt, add two
entries to its `command_allowlist`. The absolute `dev.sh` path covers the bare call. The same
path followed by ` *` covers calls with arguments. The environment works independently of these entries.
