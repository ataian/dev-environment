# Development verification

Use the [maintainer fixture](../tests/smoke.md) in disposable Linux after the Maker helper exists. Contract and installer checks use the recording fixture. Keep maintainer fixtures outside project installations.

## Maker companion handoff

The Maker helper owns proposal, create or explicit reuse, prerequisite checks and live binding readback. Use one disposable team key, a dedicated rootless user service, Unix socket and data root, its own Context and a verified local Docker-driver builder. Exercise create and reuse with the same key. Verify both operations return the same socket, daemon ID and builder and preserve CLI defaults. Check prerequisites before apply. Record the exact missing prerequisite as blocked and stop real smoke when the helper cannot provision the disposable engine.

Export the verified binding as the JSON object `{context, endpoint, daemon_id, rootless, builder}`. Use `rootless: true` and the canonical `unix:///...` socket from readback. The launcher installer takes that explicit JSON. Keep the approved before-state and backups in the Maker update record. Call the reviewed Skill candidate using the following companion commands in the disposable environment after Maker exports `$BINDING`.

```bash
python3 -B "$SKILL/scripts/install.py" --project "$PROJECT" --engine "$BINDING"
python3 -B "$SKILL/scripts/install.py" --project "$EXISTING_PROJECT" \
  --engine "$BINDING" --before "$APPROVED_BEFORE"
"$EXISTING_PROJECT/dev/dev.sh" preflight
cmp "$SKILL/scripts/dev.sh" "$EXISTING_PROJECT/dev/dev.sh"
cmp "$SKILL/scripts/dev-runner.py" "$EXISTING_PROJECT/dev/helpers/dev-runner.py"
cmp "$SKILL/scripts/run-in-tools.sh" "$EXISTING_PROJECT/dev/helpers/run-in-tools.sh"
python3 -B - "$BINDING" "$EXISTING_PROJECT/dev/dev.json" <<'PY'
import json
import sys
from pathlib import Path

binding, config = (json.loads(Path(path).read_text()) for path in sys.argv[1:])
assert config["engine"] == binding
PY
```

Set `$EXISTING_PROJECT` to an already installed synthetic project with a different prior binding. In `$APPROVED_BEFORE`, record the inspected prior binding and exact SHA-256 digests of files to replace, including `dev.json`. Keep unrelated settings and file adaptations. Failed staged preflight leaves installed bytes intact and the Maker step pending. Use the same reviewed Skill bytes and disposable binding for all three real smoke modes.

## Private RootlessKit readback

For package tests, provision the private capability explicitly. This interface is for the later Maker helper and disposable recipe. The Skill consumes it.

- Run `dockerd` under RootlessKit as the project owner. Use a Unix listener created by `dockerd`, with no socket activation or TCP Docker API. Use a dedicated canonical state directory named `rootlesskit` beside the bound `docker.sock`, owned by that account and inaccessible to group and other users.
- The active RootlessKit parent must use `--state-dir=<that directory>`, `--net=slirp4netns`, `--port-driver=none` and `--disable-host-loopback`. Split value arguments also work. Use an attached private network namespace with no parent port publishing. Use a Docker/RootlessKit combination that keeps the declared Docker port in the child namespace with this configuration.
- Provide RootlessKit's standard `api.sock` and `child_pid` files in that state directory. The API peer must be the owner's RootlessKit parent. `rootlessctl --socket <state>/api.sock info --json` must report `stateDir`, the matching `childPID`, `networkDriver.driver: slirp4netns` and no active port driver. The kernel Unix socket peer for the bound daemon must be the owner's `dockerd` in that RootlessKit child process tree.
- The child and dockerd must share readable user and network namespace handles under `/proc`, distinct from those of the launcher. Allow the launcher account to enter both with `nsenter`, read the pinned Docker daemon ID from inside, and drop namespace capabilities with `setpriv` before running the client. A normal dedicated engine without these proofs can still run native workflows. Package preflight reports the missing capability.

When Maker implements its helper, its disposable recipe must document the exact provisioning and reuse commands for this readback. Then run its existing suite from the Maker worktree using the local candidate pin, followed by the Skill fixture commands.

```bash
python3 -B -m unittest discover -s references -p 'test_*.py'
```
