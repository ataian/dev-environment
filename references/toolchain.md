# Toolchain contract

Follow [installation](install.md) for discovery, ownership, copies, developer guidance and Hermes grants. The launcher uses its physical directory from any caller cwd.

- Host: Linux, Bash, Python 3.9+, Docker Engine, Buildx and Compose v2 with `config --no-env-resolution` and `up --wait`. Bind `dev.sh` to the Maker-supplied engine or an explicitly selected standalone Context; its builder is the context-backed builder of that same Context, not a separately created Buildx instance. Unset Docker endpoint, TLS, client-config and builder overrides. The launcher checks Context readback against its configured canonical Unix socket, runs every build through that Context (`--context`) with a daemon identity check on both routes, and pins workload and cleanup to the socket. No fallback to CLI defaults. Direct `docker` and `docker-compose` commands follow their own routing and existing grants.
- Ownership: rootless requires the launcher account to own the daemon socket, checkout roots and writable cache. The writable tools step uses container `0:0`, mapped to that account. Rootful uses the caller's numeric UID:GID. Keep existing ownership and ACLs.
- Tool image: provide `/bin/sh` and project-native dependencies. Put Java, Node, and similar toolchains in the image when required. Keep sources, secrets and caches outside the build context. The launcher snapshots only Dockerfile bytes and generates a deny-all ignore rule in a private temporary context.
- Browser runtime: include only for a selected browser workflow. For Playwright, resolve the exact version from the checkout lockfile at generation time. Install the matching configured browsers and OS libraries at image build time. Set the browser path to a readable image directory used by the native harness. Keep the Dockerfile-only context and use the live checkout in each test run. A missing dependency or failed preparation fails the command. Do not use a host browser or browser cache.
- Tools service: use exact checkout binds from `dev.json`, the read-only helper bind, and the writable cache bind and `HOME`. Use long binds with `create_host_path: false`. Do not add a Compose build, inherited entrypoint, Docker socket, privileged mode, or published ports. The tool container is not an agent sandbox.
- Services: `services` lists explicitly requested development services. Approve each transitive dependency through the generated Compose `depends_on` graph. Keep default project-scoped resource names and avoid fixed `container_name`. `start` targets only listed service roots and their approved dependencies. Use image-backed services because `start` disables builds. Ordinary commands start dependencies only when explicitly opted in with `test_services`.

## `dev.json`

| Field | Required value |
|---|---|
| `engine` | Object with exactly `context`, `endpoint`, `daemon_id`, `rootless` (boolean) and `builder`. The installer owns this binding. `builder` equals `context` and is not a separately created Buildx instance; a differing pair is rejected at launcher construction with `engine.builder is not the selected context's builder`. |
| `checkouts` | Map from logical names to `host_path` and `mount`. Host paths must be existing, canonical absolute directories, separate from `dev/` and cache. Single checkout mounts at `/workspace`. Multiple checkouts use separate, nonoverlapping absolute container paths outside the helper and cache mounts. |
| `commands` | Map from verbs to nonempty ordered step lists. Configure `build`, `check`, `test` and optional native verbs when available. `help`, `preflight`, `update`, `start`, `test-package-preflight` and `test-package` belong to the launcher. |
| Step | `checkout` names a declared checkout. `workdir` is relative to that checkout and MUST resolve to an existing directory inside it. `argv` is a string array with a nonempty executable. |
| `cache_dir` | Existing, writable, canonical absolute directory inside the project and separate from `dev/` and checkout mounts. |
| `services` | List of distinct development service names. An empty list disables `start`. |
| `test_services` | Optional object keyed by configured test verbs (`test` or `test-*`). Each value contains exactly `services`, a nonempty list of distinct Compose service names, and `readiness_timeout_seconds`, an integer from 1 to 300. |
| `package_test` | Optional. See [Package test](#package-test). |

A new project may start with `checkouts: {}`, `commands: {}` and `services: []`. Register actual Git roots and add native mappings when workflows become available. Add the normal [checkout guide pointer](install.md#render-check-and-publish) at discovery. Use actual native commands. Express prerequisites as ordered steps. The launcher stops at the first failure and returns its exit status. Reuse the native test harness, including its app startup, readiness and cleanup.

- Define `test-selected` only when the native tool supports selection. Keep its native selector mapping.
- For a selected E2E workflow, define `test-e2e` for the whole suite and `test-e2e-selected SELECTOR` for a test or file where native selection is supported. Use native selector syntax. Check argument forwarding against the configured tool so the selected command cannot silently run the whole suite.
- Each selected verb takes one nonempty selector and binds exactly one `{selector}` across its steps. Use a whole argument or the suffix of a literal argument such as `-Dtest={selector}`. For `test-e2e-selected`, the binding must be a non-executable argument and the operand cannot be a flag. The launcher substitutes once and passes the resulting argument as one native argv element without a shell. Other verbs take no operands.
- For a pnpm project whose test script is `playwright test`, one native mapping is `["corepack", "pnpm", "exec", "playwright", "test", "--grep={selector}"]`. Document the selector as a regex against Playwright's full title, which includes the spec filename and test title.

Example for `/fixture/sample-project/dev/`:

```json
{
  "engine": {
    "context": "sample-engine",
    "endpoint": "unix:///run/user/1000/docker-sample/docker.sock",
    "daemon_id": "sample-engine-id",
    "rootless": true,
    "builder": "sample-engine"
  },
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

Use `**` as the entire `Dockerfile.dockerignore` pattern list. Use discovered absolute paths when generating `compose.yaml`:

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
        source: /fixture/sample-project/sources/amber-engine
        target: /workspace
        bind:
          create_host_path: false
      - type: bind
        source: /fixture/sample-project/dev/helpers
        target: /opt/project-dev
        read_only: true
        bind:
          create_host_path: false
      - type: bind
        source: /fixture/sample-project/.local/dev-cache
        target: /opt/project-cache
        bind:
          create_host_path: false
```

## Image lifecycle

- Compose identity: `dev-<first 24 hex digits of SHA-256(canonical install path)>`. Active tag: `<identity>-tools:<SHA-256(Dockerfile bytes)>`.
- Ordinary commands inspect the active image and build only after confirming absence. The launcher acquires one immutable image ID for all steps and uses disposable `run --rm --no-deps --pull never` containers.
- `update` serializes with cold builds for the same install. It builds a unique candidate with `--pull --no-cache` and promotes the inspected candidate ID only after success. Failed builds leave the prior tag and project state untouched. Candidate tags from successful builds remain local along with earlier images.

## Pinned MTB provenance

Source: `/home/mariko/projects/mtb/de.uke.iam.mtb` at `e599bfac9d1216a8ee93f4bfc6aa5ddd9395b7d9`. Adapted patterns: `docker/dev/dev.sh` for path anchoring, Dockerfile-hash reuse and Compose argv dispatch, `docker/dev/compose.yaml` for UID:GID and source/cache binds, `docker/dev/Dockerfile.dockerignore` for deny-all context, and `docker/isolated/docker-local.sh` for local target checks.

| Traced workflow | Installation decision |
|---|---|
| `docker/dev/unit.sh` | Exclude the Maven Surefire log classifier and detached wait/cleanup path. Plain native commands return their own status. |
| `docker/dev/profile.sh` → `profile-prepare.sh`, `profile-inspect.jq`, `profile.mjs`, `profile.properties` | Include profile resources, images, scoped socket/cleanup and host `jq`/`timeout` only when a selected profile workflow requires them and the prerequisites are approved. |
| `docker/isolated/runtime.sh` → `docker-local.sh`, `inputs.sha256`, isolated Compose/Cypress definitions, jq audits and templates | For selected E2E, adapt helper paths to declared roots and the acquired tools image. Qualify required inputs, runtime dependencies, isolation and cleanup for that project. |

## Native cache

Check the native tool's effective writable store before approving a workflow. For a tool that defaults into the checkout, configure its native store under `/opt/project-cache`. For example, set `npm_config_cache=/opt/project-cache/npm` in the tools service and confirm `npm config get cache` and the ordinary command's output. Keep project output paths and persistent development data separate.

## Temporary test dependencies

Reuse the native harness when it already owns readiness and cleanup. Otherwise declare every dependency in the test verb's `test_services`, including transitive dependencies. Use preloaded image inputs, explicit synthetic values, the project default network and project-scoped named volumes. Use service DNS from tools. The launcher waits for readiness in a new Compose project, runs the native steps, then removes that project's containers, volumes and network. Keep the ordinary development project separate. Ordinary tools have no Docker socket. Any explicitly approved Docker-aware workflow must use the same validated engine, with no host TCP Docker API or fallback.

The launcher prints the run ID before allocation. On SIGINT or SIGTERM it stops the client and attempts scoped cleanup. When socket and daemon verification fails, it reports `cleanup unverified` and skips teardown. It preserves a failing workload's exit status. If the workload succeeds and cleanup fails or cannot be verified, it reports both outcomes and exits nonzero. After SIGKILL, recover only resources whose Compose project label matches the emitted run ID, using the verified bound engine. There is no automatic hard-kill recovery.

## Package test

A package test exercises the package built or pulled from the selected commit. The project owns the smoke assertions and synthetic data. Use the same installed `dev.sh` for both commands, with zero arguments.

| `package_test` field | Value |
|---|---|
| `checkout` | Required. An existing `checkouts` key whose `host_path` is the canonical absolute Git root. Use `git rev-parse --show-toplevel` there and register the printed path if needed. |
| `revision` | Required. Full ID of the chosen commit from that checkout. From the selected checkout run `git rev-parse --verify HEAD` when HEAD is the candidate and record the output. |
| `compose` | Required. Candidate-relative Compose file. |
| `smoke_argv` | Required. Candidate-relative committed executable script with an available shebang interpreter, followed by literal arguments. |
| `timeout_seconds` | Required. Integer from 1 to 900. Bounds smoke client execution and the Compose readiness wait. |
| `test_env_file` | Optional. Candidate-relative synthetic settings file with unique `TEST_*` keys, one literal `KEY=value` per line. Use letters, digits and `_./:@+-` in values. |

Preflight checks archive inputs and rendered Compose without building, starting or executing the smoke script. The run uses the same archived manifest, port bindings and build inputs. Compose uses a fresh project on its own run-owned networks: `default` is never `internal`, service networks such as `api` and `db` may be, and `ipam` stays empty. Use a candidate-local Dockerfile and build context; a service may set `image` beside `build`, and Compose tags the built image with it. The launcher verifies that each started container runs the image this run built, so a shared tag cannot hand a run another revision's code. Image-only services need preloaded inputs. Use only run-scoped named volumes and fixed TCP bindings on IPv4 wildcard or loopback. Keep the manifest self-contained. External resources, include/extends, live env, host mounts and namespace joining fail preflight. Compose in JSON syntax uses Python's standard library. YAML syntax requires PyYAML for prevalidation. Git archive links are unsupported.

The package test runs as the project owner against the bound engine with the candidate directory as its working directory. The team does not enter daemon, socket, builder or namespace details while adding or running the test. Report a missing engine to the operator. Install the script's local interpreter and required host tools in the approved environment. The example uses `/bin/sh` and `curl`. Application runtimes remain in the candidate images.

### Example

Register the Git root under `checkouts.app` with its real `host_path` and `mount: "/workspace"` when it is the first checkout. Record the ID printed by `git rev-parse --verify HEAD` at that root. Replace the placeholder below with the selected ID. For native workflows also add the matching tools bind to `dev/compose.yaml`.

```json
{
  "checkout": "app",
  "revision": "<chosen full commit ID>",
  "compose": "compose.yaml",
  "smoke_argv": ["smoke.sh"],
  "timeout_seconds": 30,
  "test_env_file": "test.env"
}
```

The example package has matching files at its Git root. Its image runs an HTTP handler on port 8000 and stores its synthetic value in `/data`. Replace the sample handler with the project's own package when adapting the example.

```json
{
  "services": {
    "app": {
      "build": ".",
      "ports": ["127.0.0.1:18765:8000"],
      "volumes": ["data:/data"]
    }
  },
  "volumes": {"data": {}}
}
```

The candidate's `Dockerfile` builds the sample application.

```dockerfile
FROM python:3.12-slim
COPY app.py /app.py
CMD ["python3", "/app.py"]
```

```python
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

value = Path("/data/value")

class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        body = value.read_bytes() if self.path == "/value" and value.is_file() else b""
        self.send_response(200)
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        if self.path != "/value":
            self.send_error(404)
            return
        value.write_bytes(self.rfile.read(int(self.headers["Content-Length"])))
        self.send_response(204)
        self.end_headers()

HTTPServer(("0.0.0.0", 8000), Handler).serve_forever()
```

Set `TEST_VALUE=sample-value` in committed `test.env`. Commit this executable `smoke.sh`.

```sh
#!/bin/sh
set -eu
url=http://127.0.0.1:18765/value
attempt=0
until curl -fsS --noproxy '*' -o /dev/null "http://127.0.0.1:18765/"; do
    attempt=$((attempt + 1))
    [ "$attempt" -lt 20 ]
    sleep 1
done
curl -fsS --noproxy '*' -X POST --data "$TEST_VALUE" "$url" >/dev/null
test "$(curl -fsS --noproxy '*' "$url")" = "$TEST_VALUE"
```

Run the absolute `test-package-preflight` and `test-package` commands in the installed guide. Expect both to exit 0. The smoke checks a write/read through the candidate over its declared host port. Correct wrong field values using the launcher diagnostics and rerun the same commands.
