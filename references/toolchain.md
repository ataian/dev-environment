# Toolchain contract

Follow `install.md` for discovery, copies, developer guidance and Hermes grants. The launcher uses its physical directory from any caller cwd.

Host prerequisites: Linux, Bash, Python 3.9+, Docker Engine and Compose v2.

## `dev.json`

| Field | Value |
|---|---|
| `checkouts` | map of logical name → `host_path` (canonical absolute) and `mount`; single checkout mounts at `/workspace` |
| `commands` | map verb → ordered steps; each step `checkout`, `workdir` (relative), `argv`; `{selector}` as the last part of one argument for selected verbs |
| `cache_dir` | writable canonical directory inside the project, outside `dev/` and every checkout |
| `services` | names of the project services `dev.sh start` and `dev.sh stop` work on; an empty list disables both |
| `engine` | optional five-field binding written by the installer after explicit engine selection |

A bound launcher uses `docker --context <context>` for Docker operations and retains
`DOCKER_CONFIG` for context lookup. The binding requires `context`, a canonical Unix socket
`endpoint`, `daemon_id`, boolean `rootless`, and an explicit `builder`. The builder may have
a distinct name and must be a single-node Docker-driver builder on the bound endpoint. Buildx
and Compose builds use the recorded builder. Invalid or unresolvable bindings stop Docker
operations. Standalone installs without `engine` use the caller's Docker selection.

A new project may start with `checkouts: {}`, `commands: {}` and `services: []`. Register actual Git roots and add native mappings when workflows become available. Add the normal checkout guide pointer from `AGENTS.md` at discovery. Use actual native commands. Express prerequisites as ordered steps. The launcher stops at the first failure and returns its exit status. Reuse the native test harness, including its app startup, readiness and cleanup.

- Define `test-selected` only when the native tool supports selection. Keep its native selector mapping.
- For a selected E2E workflow, define `test-e2e` for the whole suite and `test-e2e-selected SELECTOR` for a test or file where native selection is supported. Use native selector syntax. Check argument forwarding against the configured tool so the selected command cannot silently run the whole suite.
- Each selected verb takes one nonempty selector and binds exactly one `{selector}` across its steps. Use a whole argument or the suffix of a literal argument such as `-Dtest={selector}`. For `test-e2e-selected`, the binding must be a non-executable argument and the operand cannot be a flag. The launcher substitutes once and passes the resulting argument as one native argv element without a shell. Other verbs take no operands.
- For a pnpm project whose test script is `playwright test`, one native mapping is `["corepack", "pnpm", "exec", "playwright", "test", "--grep={selector}"]`. Document the selector as a regex against Playwright's full title, which includes the spec filename and test title.

Example for `/fixture/sample-project/dev/`:

```json
{
  "checkouts": {
    "app": {"host_path": "/fixture/sample-project/sources/amber-engine", "mount": "/workspace"}
  },
  "commands": {
    "build": [{"checkout": "app", "workdir": ".", "argv": ["make", "build"]}],
    "check": [{"checkout": "app", "workdir": ".", "argv": ["make", "check"]}],
    "test": [{"checkout": "app", "workdir": ".", "argv": ["python3", "-m", "unittest"]}],
    "test-selected": [{"checkout": "app", "workdir": ".", "argv": ["python3", "-m", "unittest", "{selector}"]}]
  },
  "cache_dir": "/fixture/sample-project/.local/dev-cache",
  "services": []
}
```

Generate the Dockerfile from the project’s tool requirements. This example supports the Python fixture:

```dockerfile
FROM python:3.12-slim
RUN apt-get update && apt-get install -y --no-install-recommends make && rm -rf /var/lib/apt/lists/*
ENTRYPOINT []
```

`dev.json` carries no port. The published port is a property of the stack and lives in
`compose.yaml` only; `install.md` and the installer therefore never write one into the config.

## Compose layout

Use discovered absolute paths when generating `compose.yaml`:

```yaml
services:
  tools:
    image: "${DEV_TOOLS_IMAGE:?Run dev.sh}"
    user: "${DEV_TOOLS_USER:?Run dev.sh}"
    entrypoint: []
    environment:
      HOME: /opt/project-cache
    volumes:
      - type: bind
        source: /abs/project/sources/app
        target: /workspace
        bind: {create_host_path: false}
      - type: bind
        source: /abs/project/dev/helpers
        target: /opt/project-dev
        read_only: true
        bind: {create_host_path: false}
      - type: bind
        source: /abs/project/.local/dev-cache
        target: /opt/project-cache
        bind: {create_host_path: false}
    networks: [build]
  app:
    build: {context: /abs/project/sources/app, dockerfile: Dockerfile}
    networks: [build, backend]
    ports:
      - "127.0.0.1:8080:8000"   # reachable through an SSH tunnel
  db:
    image: postgres:16-alpine
    networks: [backend]
networks:
  build: {}
  backend: {internal: true}
```

- `tools` publishes no port; it reaches the checkouts read/write, the helper directory read-only and
  the cache read/write.
- Only `127.0.0.1:<port>` is published, so the operator reaches a running test service through an
  SSH tunnel. The publishing service also joins a non-internal network; a port on internal networks
  only is never reachable.
- Reach the published port through the engine host's loopback. Engines without published-port
  forwarding leave the port unreachable.
- Service-to-service traffic uses the `internal: true` network. When a test needs that service, the
  `tools` service joins both networks.
- Tools container user: `0:0` on a rootless engine, otherwise the caller's `uid:gid`.
- Image tag: `<compose project>-tools:<sha256 of dev/Dockerfile>`; built on first use, rebuilt by
  `update`.
- `Dockerfile` carries the project toolchain, `Dockerfile.dockerignore` contains `**`.
- Native caches live under `/opt/project-cache`.
- `start` runs `docker compose up -d` without `--no-build`, so a service that declares `build:` is
  built on first use. A project service builds from its own host context, given as an absolute path —
  the template's `/abs/project/sources/app`. `dev/` holds only the rendered files, never an
  application Dockerfile. The same checkout is additionally mounted at `/workspace` for the tools
  container, so native commands read the host tree.
- `services` plus `start`/`stop` bring the project stack up and down; a test that needs the stack
  starts it.

The launcher does not inspect the network model at all. The layout above is configuration guidance,
and staged preflight validates the Compose tools mounts and any explicit engine binding.

## Image lifecycle

- Compose identity: `dev-<first 24 hex digits of SHA-256(canonical install path)>`. Active tag: `<identity>-tools:<SHA-256(Dockerfile bytes)>`.
- Ordinary commands inspect the active image and build when Docker reports the image is absent. The launcher acquires one immutable image ID for all steps and uses disposable `run --rm --no-deps --pull never` containers.
- `update` serializes with cold builds for the same install. It builds a unique candidate with `--pull --no-cache` and promotes the inspected candidate ID only after success. Failed builds leave the prior tag and project state untouched. After promotion, cleanup attempts to remove the candidate tag, then the previous image by ID if present and different, with removal failures ignored.

## Native cache

Configure native writable stores under `/opt/project-cache`. For example, set
`npm_config_cache=/opt/project-cache/npm` in the tools service.
