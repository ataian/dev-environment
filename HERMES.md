# dev-environment coordination

- Board: `dev-environment`. Order: Task 1 → Task 2. Implementer: Anjin via Codex. Reviewer: Fujiko. Coordinator: Mariko, originating Desktop session.
- Baseline: new local repository, branch `dev-environment`, no commits. Plan and spec bytes are frozen. Use exact before/after artifact manifests and diffs for review; no commit, push, live installation, profile change or Hindsight write is authorized.
- Preflight: Task 1 defines launcher, configuration and contract tests; Task 2 consumes them in the standalone install and adds runtime acceptance. The shared files are `references/toolchain.md` and `tests/dev_environment_smoke.py`. Task 2 starts after Task 1 review approval.

## Current implementation: project-native test workflows

- Anjin via Codex → Fujiko on `dev-environment`. Local changes and disposable acceptance fixtures only; review the frozen diff, without a commit or push. No publication or changes to live Firefly, live profiles or host configuration. Maker adoption requires a released upstream and remains a separate deliverable.
