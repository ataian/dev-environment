# Maintainer smoke fixture

Run the contract from the Skill checkout. It includes the staged installer cases. Docker calls use its recording stub.

```bash
TMPDIR=/tmp python3 -B tests/dev_environment_smoke.py --contract
```

Expect exit 0. Keep stdout, stderr and the original exit status for review.

## Disposable runtime preparation

Run these recipes only after the Maker helper has created and verified the dedicated disposable engine. Use the same Skill checkout bytes for both fixtures and the launcher installer. The native and package exercises use independent synthetic project directories on that engine. Leave existing engines and workspaces outside the fixture. The helpers need Git, Docker with Buildx and Compose v2, RootlessKit, a shell and `curl`.

From the Skill checkout, set `BINDING` to the canonical absolute path of the five-field JSON exported by the disposable Maker recipe, then run:

```bash
SKILL=$(pwd -P)
FIXTURES=$(mktemp -d)
NATIVE="$FIXTURES/sample-project"
CHECKOUT="$NATIVE/sources/amber-engine"
RENDER="$FIXTURES/rendered"
PACKAGE="$FIXTURES/package-project"
APP="$PACKAGE/sources/sample-app"
mkdir -p "$CHECKOUT" "$RENDER" "$APP"
git -C "$CHECKOUT" init -q
cat > "$CHECKOUT/Makefile" <<'MAKE'
.PHONY: build check
build:
	@python3 -c 'from pathlib import Path; Path("build-output").write_text("fixture\n")'
check:
	@test ! -e .dev-smoke-check-fail
MAKE
cat > "$CHECKOUT/test_probe.py" <<'PY'
import unittest


class Probe(unittest.TestCase):
    def test_pass(self):
        self.assertEqual(2 + 2, 4)
PY
cat > "$RENDER/Dockerfile" <<'DOCKERFILE'
FROM python:3.12-slim
RUN apt-get update && apt-get install -y --no-install-recommends make && rm -rf /var/lib/apt/lists/*
ENTRYPOINT []
DOCKERFILE
printf '**\n' > "$RENDER/Dockerfile.dockerignore"
python3 -B - "$NATIVE" "$CHECKOUT" "$RENDER" <<'PY'
import json
from pathlib import Path
import sys

project, checkout, rendered = map(Path, sys.argv[1:])
cache = project / ".local/dev-cache"
commands = {
    "build": ["make", "build"],
    "check": ["make", "check"],
    "test": ["python3", "-m", "unittest"],
    "test-selected": ["python3", "-m", "unittest", "{selector}"],
}
config = {
    "checkouts": {"app": {"host_path": str(checkout), "mount": "/workspace"}},
    "commands": {verb: [{"checkout": "app", "workdir": ".", "argv": argv}]
                 for verb, argv in commands.items()},
    "cache_dir": str(cache),
    "services": [],
}
def bind(source, target, read_only=False):
    return {"type": "bind", "source": str(source), "target": target, "read_only": read_only,
            "bind": {"create_host_path": False}}
compose = {"services": {"tools": {
    "image": "${DEV_TOOLS_IMAGE:?Run dev.sh}", "user": "${DEV_TOOLS_USER:?Run dev.sh}",
    "entrypoint": [], "environment": {"HOME": "/opt/project-cache"},
    "volumes": [bind(checkout, "/workspace"), bind(project / "dev/helpers", "/opt/project-dev", True),
                bind(cache, "/opt/project-cache")],
}}}
(rendered / "dev.json").write_text(json.dumps(config))
(rendered / "compose.yaml").write_text(json.dumps(compose))
PY
python3 -B "$SKILL/scripts/install.py" --project "$NATIVE" --engine "$BINDING" --rendered "$RENDER"
printf 'retained cache\n' > "$NATIVE/.local/dev-cache/dev-smoke-marker"
printf 'retained service data\n' > "$NATIVE/.local/service-data"
DEV="$NATIVE/dev"
python3 -B tests/dev_environment_smoke.py --docker --install "$DEV"
python3 -B tests/dev_environment_smoke.py --update --install "$DEV"
```

Expect both modes to exit 0. The first requires a fresh identity and observes writable native build/check/test results. The second injects one failed refresh and verifies the active image and retained project state.

## Package and late activation

Use the installed **Add a package test later** guide. Start from the empty launcher and prepare the committed package described by its example. The synthetic script below adds fixed failure and hold arguments for the two cleanup checks. The smoke harness selects the full candidate ID and temporarily applies the example configuration. It restores the starter config and launcher path for review.

```bash
python3 -B "$SKILL/scripts/install.py" --project "$PACKAGE" --engine "$BINDING"
cat > "$APP/compose.yaml" <<'JSON'
{
  "services": {
    "frontend": {
      "image": "firefly-shape-frontend:0.1.0-synthetic",
      "build": {"context": ".", "dockerfile": "deploy/prototype/frontend.Dockerfile"},
      "restart": "unless-stopped",
      "cap_drop": ["ALL"],
      "security_opt": ["no-new-privileges:true"],
      "labels": {"dev.fixture": "frontend"},
      "networks": {"default": null, "api": null},
      "ports": [{"host_ip": "127.0.0.1", "published": 18765, "target": 8000, "protocol": "tcp"}],
      "volumes": [{"type": "volume", "source": "data", "target": "/data"}]
    },
    "backend": {
      "image": "firefly-shape-backend:0.1.0-synthetic",
      "build": {"context": ".", "dockerfile": "deploy/prototype/backend.Dockerfile"},
      "restart": "unless-stopped",
      "cap_drop": ["ALL"],
      "security_opt": ["no-new-privileges:true"],
      "tmpfs": ["/tmp"],
      "networks": {"api": null, "db": null},
      "depends_on": ["db"]
    },
    "db": {
      "image": "postgres:16-alpine",
      "environment": {"POSTGRES_HOST_AUTH_METHOD": "trust"},
      "networks": {"db": null},
      "healthcheck": {"test": ["CMD-SHELL", "pg_isready -U postgres"],
                      "interval": "1s", "timeout": "1s", "retries": 20},
      "volumes": [{"type": "volume", "source": "dbdata", "target": "/var/lib/postgresql/data"}]
    }
  },
  "networks": {"api": {"internal": true}, "db": {"internal": true}},
  "volumes": {"data": {}, "dbdata": {}}
}
JSON
mkdir -p "$APP/deploy/prototype"
cat > "$APP/deploy/prototype/frontend.Dockerfile" <<'DOCKERFILE'
FROM python:3.12-slim
COPY app.py /app.py
CMD ["python3", "/app.py"]
DOCKERFILE
cat > "$APP/deploy/prototype/backend.Dockerfile" <<'DOCKERFILE'
FROM busybox:1.37
CMD ["sleep", "infinity"]
DOCKERFILE
cat > "$APP/app.py" <<'PY'
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

DATA = Path("/data/value")

class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/":
            self.send_response(200)
            self.end_headers()
        elif self.path == "/value" and DATA.is_file():
            self.send_response(200)
            self.end_headers()
            self.wfile.write(DATA.read_bytes())
        else:
            self.send_error(404)

    def do_POST(self):
        if self.path != "/value":
            self.send_error(404)
            return
        DATA.write_bytes(self.rfile.read(int(self.headers["Content-Length"])))
        self.send_response(204)
        self.end_headers()

HTTPServer(("0.0.0.0", 8000), Handler).serve_forever()
PY
printf 'TEST_VALUE=sample-value\n' > "$APP/test.env"
cat > "$APP/smoke.sh" <<'SH'
#!/bin/sh
set -eu
url=http://127.0.0.1:18765/value
attempt=0
until curl -fsS --noproxy '*' -o /dev/null http://127.0.0.1:18765/; do
    attempt=$((attempt + 1))
    [ "$attempt" -lt 20 ]
    sleep 1
done
curl -fsS --noproxy '*' -X POST --data "$TEST_VALUE" "$url" >/dev/null
test "$(curl -fsS --noproxy '*' "$url")" = "$TEST_VALUE"
case "${1-}" in
    fail) exit 23 ;;
    hold) printf 'SMOKE_CLIENT_READY\n'; sleep 60 ;;
esac
SH
chmod +x "$APP/smoke.sh"
ENDPOINT=$(python3 -B -c 'import json,sys; print(json.load(open(sys.argv[1]))["endpoint"])' "$BINDING")
docker --host "$ENDPOINT" pull busybox:1.37
docker --host "$ENDPOINT" pull postgres:16-alpine
POSTGRES=$(docker --host "$ENDPOINT" image inspect --format '{{index .RepoDigests 0}}' postgres:16-alpine)
python3 -B - "$APP/compose.yaml" "$POSTGRES" <<'PY'
import json
import sys
from pathlib import Path

path, image = Path(sys.argv[1]), sys.argv[2]
model = json.loads(path.read_text())
model["services"]["db"]["image"] = image
path.write_text(json.dumps(model, indent=2) + "\n")
PY
git -C "$APP" init -q
git -C "$APP" add -- app.py compose.yaml smoke.sh test.env deploy/prototype
git -C "$APP" -c user.name='Smoke Fixture' -c user.email='smoke@example.invalid' commit -qm fixture
DEV="$PACKAGE/dev"
python3 -B tests/dev_environment_smoke.py --package --install "$DEV"
```

Expect exit 0 for the mode. Its expected launcher results are exit 2 with zero Docker calls before activation and for the nonexistent commit, exit 0 for read-only preflight and archived smoke, exit 23 for the fixed failure and exit 143 on SIGTERM. The fixture checks one read/write through the declared host port and sentinel, and one temporary dependency run. Missing disposable prerequisites block runtime verification. An available engine's failed workload or timeout is a failed check.

Reuse an already documented `test-e2e-selected` invocation only if an isolated Firefly source fixture is already prepared. Otherwise report the optional browser run as unexercised. The recording contract verifies selector forwarding.
