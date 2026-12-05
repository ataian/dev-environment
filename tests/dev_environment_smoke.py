#!/usr/bin/env python3
"""Exercise an installed launcher with a recording stub or a real synthetic fixture.

The fixture uses the plan's install paths and dev.json schema. Its generated
Compose file supplies static binds and resolves DEV_TOOLS_IMAGE (immutable
image ID) and DEV_TOOLS_USER (numeric UID:GID) from the launcher environment.
The plan leaves the names of these two interpolation variables open.
"""

import argparse
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import socket
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
from uuid import uuid4


ROOT = Path(__file__).resolve().parents[1]
BASH = Path(shutil.which("bash") or "/bin/bash").resolve()
PROBES = {"context", "info", "version", "buildx", "inventory"}
BUILD_FAILURE = "synthetic daemon failure"


def write_json(path, value):
    path.write_text(json.dumps(value), encoding="utf-8")


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def sha256_file(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def option(argv, *names, default=None):
    for index, arg in enumerate(argv):
        if arg in names:
            return argv[index + 1]
        name, separator, value = arg.partition("=")
        if separator and name in names:
            return value
    return default


def image_key(state, ref):
    return state / hashlib.sha256(ref.encode()).hexdigest()


def docker_stub():
    """Record process-boundary arguments and implement only the fixture's CLI."""
    argv = sys.argv[1:]
    route = None
    context = None
    args = argv
    if args[:1] == ["--host"]:
        route = args[1]
        args = args[2:]
    elif args[:1] == ["--context"]:
        context = args[1]
        route = f"context:{context}"
        args = args[2:]
    invoked = Path(shutil.which(sys.argv[0]) or sys.argv[0]).resolve()
    base = invoked.parents[1]
    default_state = base / "docker-state"
    if route and "/" in route:
        # One recording directory per bound socket; the launcher's Compose env is minimal.
        default_state = base / f"docker-state-{Path(route).stem}"
    elif context:
        for candidate in sorted(base.glob("docker-state-*")):
            settings_file = candidate / "settings.json"
            if settings_file.is_file() and json.loads(settings_file.read_text()).get("STUB_CONTEXT") == context:
                default_state = candidate
                break
    state = Path(os.environ.get("STUB_STATE") or default_state)
    settings = state / "settings.json"
    if settings.is_file():
        # The launcher hands Compose a minimal environment; stub settings stay reachable.
        for key, value in json.loads(settings.read_text()).items():
            os.environ.setdefault(key, value)

    def client_state():
        config_dir = Path(os.environ.get("DOCKER_CONFIG", ""))
        instances = config_dir / "buildx" / "instances"
        return {"docker_config": str(config_dir),
                "instances": sorted(item.name for item in instances.iterdir()) if instances.is_dir() else []}

    def record(kind, **evidence):
        line = json.dumps(dict(kind=kind, argv=argv, route=route, **evidence)) + "\n"
        with (state / "calls.jsonl").open("ab", buffering=0) as log:
            log.write(line.encode())

    if args[:2] == ["context", "show"]:
        record("context")
        print(os.environ.get("STUB_CONTEXT", "default"))
    elif args[:2] == ["context", "inspect"]:
        record("context")
        endpoint = os.environ.get("STUB_ENDPOINT", "unix:///var/run/docker.sock")
        count_path = state / "context-inspect-count"
        count = int(count_path.read_text()) + 1 if count_path.exists() else 1
        count_path.write_text(str(count))
        if count > 1:
            endpoint = os.environ.get("STUB_CONTEXT_RETARGET_ENDPOINT", endpoint)
        print(endpoint if option(args, "--format", "-f") else json.dumps([
            {"Name": args[2], "Endpoints": {"docker": {"Host": endpoint}}},
        ]))
    elif args[0] in {"info", "version", "--version"}:
        record("info" if args[0] == "info" else "version")
        if args[0] == "info" and "STUB_FAIL_INFO" in os.environ:
            return 1
        if args[0] == "info" and option(args, "--format", "-f"):
            count_path = state / "info-count"
            count = int(count_path.read_text()) + 1 if count_path.exists() else 1
            count_path.write_text(str(count))
            daemon_id = os.environ.get("STUB_DAEMON_ID", "fixture-daemon-id")
            if route and route.startswith("context:") and "STUB_CONTEXT_DAEMON_ID" in os.environ:
                daemon_id = os.environ["STUB_CONTEXT_DAEMON_ID"]
            if count > int(os.environ.get("STUB_AFTER_INFO_COUNT", "1")):
                daemon_id = os.environ.get("STUB_AFTER_INFO_DAEMON_ID", daemon_id)
            print(json.dumps({"ID": daemon_id,
                              "SecurityOptions": ["name=rootless"]}))
        else:
            print("fixture-docker" if args[0] == "info" else "Docker version 27.0.0")
    elif args[:2] == ["buildx", "inspect"]:
        record("buildx", **client_state())
        name = os.environ.get("STUB_BUILDER_NAME", "default")
        driver = os.environ.get("STUB_BUILDER_DRIVER", "docker")
        endpoint = os.environ.get("STUB_BUILDER_ENDPOINT", "default")
        status_field = os.environ.get("STUB_BUILDER_STATUS", "running")
        print(f"""Name:   {name}
Driver: {driver}

Nodes:
Name:               default
Endpoint:           {endpoint}
Status:             {status_field}
BuildKit version:   v0.27.1
Platforms:          linux/amd64
Devices:
 Name:                  example.com/accelerator=0
 Automatically allowed: false
GC Policy rule#0:
 All:           false
 Filters:       type==source.local
 Keep Duration: 48h0m0s
GC Policy rule#1:
 All:            true
 Max Used Space: 20GiB""")
    elif args[:2] == ["image", "ls"]:
        record("inventory")
        if "STUB_FAIL_INVENTORY" in os.environ:
            return 1
        ref = option(args, "--filter").removeprefix("reference=")
        if image_key(state, ref).is_file():
            print(ref)
    elif args[:2] == ["image", "inspect"] or args[0] == "inspect":
        operands = iter(args[2:] if args[0] == "image" else args[1:])
        refs = []
        for arg in operands:
            if arg in {"--format", "-f"}:
                next(operands)
            elif not arg.startswith("-"):
                refs.append(arg)
        ref, = refs
        record("inspect", ref=ref)
        if "STUB_FAIL_INSPECT" in os.environ:
            print("Error response from daemon: unexpected inspection failure", file=sys.stderr)
            return 1
        key = image_key(state, ref)
        if not key.is_file():
            print(f"No such image: {ref}", file=sys.stderr)
            return 1
        image = key.read_text()
        print(image if option(args, "--format", "-f") else json.dumps([{"Id": image}]))
    elif args[0] == "build" or args[:2] == ["image", "build"]:
        require(option(args, "--builder") == os.environ.get("STUB_BUILDER_NAME", "default"),
                "build did not pin the verified builder")
        context = Path(args[-1]).resolve()
        require(context.parent == Path("/tmp") and context.name.startswith("dev-tools-build-"),
                f"build context outside the disposable temporary directory: {context}")
        dockerfile = Path(option(args, "--file", "-f", default=context / "Dockerfile"))
        tag = option(args, "--tag", "-t")
        ignore = Path(f"{dockerfile}.dockerignore")
        if not ignore.is_file():
            ignore = context / ".dockerignore"
        # The fixture uses a Dockerfile with no COPY and a deny-all context rule.
        deny_all = ignore.is_file() and ignore.read_text().split() == ["**"]
        inputs = [] if deny_all else sorted(
            str(path.relative_to(context)) for path in context.rglob("*") if path.is_file()
        )
        record("build", tag=tag, context=str(context), inputs=inputs,
               dockerfile=dockerfile.read_text(), **client_state())
        if "STUB_SLOW_BUILD" in os.environ:
            (state / "building").touch()
            time.sleep(1)
        if "STUB_FAIL_BUILD" in os.environ:
            print(BUILD_FAILURE, file=sys.stderr)
            return 41
        image = "sha256:" + hashlib.sha256(os.urandom(16)).hexdigest()
        image_key(state, image).write_text(image)
        image_key(state, tag).write_text(image)
        iidfile = option(args, "--iidfile")
        if iidfile:
            Path(iidfile).write_text(image + "\n")
        record("built", tag=tag, image=image)
        print(image)
    elif args[0] == "tag" or args[:2] == ["image", "tag"]:
        source, target = args[-2:]
        record("tag", source=source, target=target)
        image_key(state, target).write_text(image_key(state, source).read_text())
    elif args[0] == "compose":
        if args[1:] in (["version"], ["version", "--short"]):
            require(route == os.environ["STUB_ENDPOINT"], "Compose did not pin the bound endpoint")
            record("version")
            print("2.30.0")
            return 0
        compose_path = Path(option(args, "-f", "--file"))
        verb_at = args.index(str(compose_path)) + 1
        # The planned fixture uses global options before the Compose verb.
        while args[verb_at] in {"-p", "--project-name", "--env-file"}:
            verb_at += 2
        verb = args[verb_at]
        context_route = f"context:{os.environ.get('STUB_CONTEXT', 'default')}"
        require(route in {os.environ["STUB_ENDPOINT"], context_route}, "Compose did not pin the bound endpoint")
        require(route != context_route or verb == "build", "Compose pinned the context for a non-build verb")
        if verb == "config":
            record("config", compose_argv=args, parse="before")
        compose = read_json(compose_path)
        if verb == "config":
            # Compose resolves the model: project name, resource names, implicit default network.
            project = option(args, "-p", "--project-name")
            compose["name"] = project
            services = compose["services"]
            for kind in ("networks", "volumes"):
                for key, resource in compose.get(kind, {}).items():
                    resource.setdefault("name", f"{project}_{key}")
            joined = {key for service in services.values() for key in (service.get("networks") or {})}
            if "default" in joined:
                compose.setdefault("networks", {}).setdefault("default", {})
            base = compose_path.parent
            for service in services.values():
                build = service.get("build")
                if isinstance(build, dict):
                    build["context"] = str((base / build.get("context", ".")).resolve())
                    build["dockerfile"] = str(
                        (Path(build["context"]) / build.get("dockerfile", "Dockerfile")).resolve())
        tools = compose["services"].get("tools")
        if tools:
            for field in ("image", "user"):
                match = re.fullmatch(r"\$\{(\w+):\?[^}]+}", tools[field])
                tools[field] = os.environ.get(match[1], "") if match else tools[field]
        record(verb, compose_argv=args, tools=tools or {}, tail=args[verb_at + 1:])
        if verb == "config":
            print(json.dumps(compose))
        elif verb == "run":
            if not image_key(state, tools["image"]).is_file():
                return 125
            if active := os.environ.get("STUB_RETAG"):
                # Simulate the mutable active tag changing after a step acquires its image.
                image_key(state, active).write_text(os.environ["STUB_REPLACEMENT"])
            return int(os.environ.get("STUB_NATIVE_EXIT", "0"))
        elif verb not in {"up", "down"}:
            return 125
    else:
        record("unexpected")
        print(f"Unexpected Docker call: {argv!r}", file=sys.stderr)
        return 125
    return 0


def bind(source, target, *, read_only=False):
    return {"type": "bind", "source": str(source), "target": target,
            "read_only": read_only, "bind": {"create_host_path": False}}


class Fixture:
    def __init__(self, root, name="sample project"):
        self.project = root / name
        self.install = self.project / "dev"
        self.launcher = self.install / "dev.sh"
        self.helpers = self.install / "helpers"
        self.app = self.project / "sources" / "amber engine"
        self.other = self.project / "third party" / "quartz"
        self.cache = self.project / ".local" / "dev-cache"
        self.caller = root / "unrelated caller"
        socket_name = hashlib.sha256(name.encode()).hexdigest()[:4]
        self.state = root / f"docker-state-d-{socket_name}"
        self.socket_path = root / f"d-{socket_name}.s"
        self.retarget_socket_path = root / f"r-{socket_name}.s"
        bin_dir = root / "bin"
        for path in (self.helpers, self.app / "module one", self.other / "module two",
                     self.cache, self.caller, self.state, bin_dir, root / "home"):
            path.mkdir(parents=True, exist_ok=True)
        self.socket = socket.socket(socket.AF_UNIX)
        self.socket.bind(str(self.socket_path))
        self.socket.listen(256)
        self.retarget_socket = socket.socket(socket.AF_UNIX)
        self.retarget_socket.bind(str(self.retarget_socket_path))
        self.retarget_socket.listen(256)
        self.context = "fixture-team"
        self.builder = "fixture-team"
        self.endpoint = f"unix://{self.socket_path}"
        self.retarget_endpoint = f"unix://{self.retarget_socket_path}"
        self.env = {
            "PATH": str(bin_dir), "HOME": str(root / "home"), "LANG": "C",
            "TMPDIR": "/tmp", "STUB_STATE": str(self.state), "STUB_CONTEXT": "fixture-team",
            "STUB_ENDPOINT": self.endpoint, "STUB_DAEMON_ID": "fixture-daemon-id",
            "STUB_BUILDER_NAME": "fixture-team", "STUB_BUILDER_ENDPOINT": self.endpoint,
        }
        write_json(self.state / "settings.json",
                   {key: value for key, value in self.env.items() if key.startswith("STUB_")})
        # Deliberately omit host Docker, Java and Node from the launcher PATH.
        for name in ("bash", "sh", "python3", "dirname", "realpath", "readlink", "git",
                     "id", "mkdir", "sha256sum", "flock", "mktemp", "rm"):
            command = shutil.which(name)
            if command and not (bin_dir / name).exists():
                (bin_dir / name).symlink_to(command)
        stub = bin_dir / "docker"
        stub.write_text(f"#!{sys.executable}\nfrom runpy import run_path\n"
                        f"raise SystemExit(run_path({str(Path(__file__).resolve())!r})"
                        "['docker_stub']())\n")
        stub.chmod(0o755)
        self.dockerfile = self.install / "Dockerfile"
        self.dockerfile.write_text("FROM scratch\nLABEL purpose=fixture\n")
        (self.install / "Dockerfile.dockerignore").write_text("**\n")
        (self.caller / "Dockerfile").write_text("FROM scratch\nLABEL purpose=decoy\n")
        self.protected = {
            self.app / "Makefile": "build:\n\ttrue\n",
            self.app / "package-lock.json": '{"fixture": true}\n',
            self.cache / "marker": "existing cache\n",
            self.project / ".local" / "service-data": "existing service state\n",
            self.install / ".env": "DEV_TOOLS_IMAGE=unrelated-image\n",
            self.install / "secret.txt": "synthetic secret\n",
        }
        for path, contents in self.protected.items():
            path.write_text(contents)
        self.app_step = {"checkout": "app", "workdir": "module one"}
        self.other_step = {"checkout": "other", "workdir": "module two"}
        self.config = {
            "checkouts": {"app": {"host_path": str(self.app), "mount": "/workspace"}},
            "commands": {
                "build": [dict(self.app_step, argv=["make", "build"])],
                "check": [dict(self.app_step, argv=["make", "check"])],
                "test": [dict(self.app_step, argv=["python3", "-m", "unittest"])],
                "test-selected": [dict(self.app_step, argv=["mvn", "-Dtest={selector}", "test"])],
            },
            "cache_dir": str(self.cache),
            "services": [],
            "engine": {
                "context": "fixture-team",
                "endpoint": self.endpoint,
                "daemon_id": "fixture-daemon-id",
                "rootless": True,
                "builder": "fixture-team",
            },
        }
        self.compose = self.install / "compose.yaml"
        self.config_path = self.install / "dev.json"
        self.configure()

    def configure(self):
        write_json(self.config_path, self.config)
        self.volumes = [bind(item["host_path"], item["mount"])
                        for item in self.config["checkouts"].values()] + [
            bind(self.helpers, "/opt/project-dev", read_only=True),
            bind(self.cache, "/opt/project-cache"),
        ]
        # JSON is valid YAML and keeps the recording stub dependency-free.
        write_json(self.compose, {"services": {
            "tools": {"image": "${DEV_TOOLS_IMAGE:?Run dev.sh}",
                      "user": "${DEV_TOOLS_USER:?Run dev.sh}",
                      "environment": {"HOME": "/opt/project-cache"}, "entrypoint": [],
                      "volumes": self.volumes},
            "db": {"image": "fixture-db", "depends_on": ["db-init"]},
            "db-init": {"image": "fixture-init"},
            "unrelated": {"image": "fixture-unrelated"},
        }})

    def install_package(self):
        for source, target in (("dev.sh", self.launcher),
                               ("dev-runner.py", self.helpers / "dev-runner.py"),
                               ("run-in-tools.sh", self.helpers / "run-in-tools.sh")):
            path = ROOT / "scripts" / source
            require(path.is_file(), f"missing installed component scripts/{source}")
            shutil.copy2(path, target)

    def invoke(self, *args, **environment):
        return subprocess.run([BASH, self.launcher, *args], cwd=self.caller,
                              env=self.env | environment, timeout=15, text=True,
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT)

    def calls(self, *kinds):
        log = self.state / "calls.jsonl"
        calls = [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []
        return [call for call in calls if call["kind"] in kinds] if kinds else calls

    def clear_calls(self):
        (self.state / "calls.jsonl").unlink(missing_ok=True)
        (self.state / "info-count").unlink(missing_ok=True)
        (self.state / "context-inspect-count").unlink(missing_ok=True)

    def compose_prefix(self, project):
        return ["compose", "--env-file", "/dev/null", "-p", project, "-f", str(self.compose)]


def require(condition, problem):
    if not condition:
        raise AssertionError(problem)


def equal(actual, expected, description):
    require(actual == expected, f"{description}: expected {expected!r}, got {actual!r}")


def status(result, expected, description):
    output = "\n".join(text.strip() for text in (result.stdout, result.stderr) if text)
    equal(result.returncode, expected, f"{description} ({output})")


def bound_argv(fixture, argv):
    return argv[:2] == ["--context", fixture.context] and argv[2:3] in (["build"], ["buildx"], ["info"])


def operations(fixture):
    calls = fixture.calls()
    for call in calls:
        if call["kind"] != "context":
            expected = f"context:{fixture.context}" if bound_argv(fixture, call["argv"]) else fixture.endpoint
            equal(call["route"], expected, f"bound route for {call['kind']}")
    return [call["kind"] for call in calls if call["kind"] not in PROBES | {"config"}]


def verify_run(fixture, call, project, workdir, argv, image):
    equal(call["route"], fixture.endpoint, "Compose run bound endpoint")
    equal(call["compose_argv"], fixture.compose_prefix(project) + [
        "run", "--rm", "--no-deps", "--pull", "never", "-T", "-w", workdir,
        "tools", "/bin/sh", "/opt/project-dev/run-in-tools.sh", *argv,
    ], "Compose run argv")
    tools = call["tools"]
    equal(tools["image"], image, "immutable image ID passed to Compose")
    expected_user = "0:0" if fixture.config["engine"]["rootless"] else f"{os.getuid()}:{os.getgid()}"
    equal(tools["user"], expected_user, "numeric container user")
    equal(tools["volumes"], fixture.volumes, "scoped long binds")
    equal(tools["environment"]["HOME"], "/opt/project-cache", "writable container home")
    for key in ("privileged", "ports", "volumes_from"):
        require(not tools.get(key), f"unsafe tools option: {key}")


def verify_build(fixture, call, *, refresh):
    equal(call["route"], f"context:{fixture.context}", "Docker build bound endpoint")
    equal(call["dockerfile"], fixture.dockerfile.read_text(), "installed Dockerfile")
    require(set(call["inputs"]) <= {"Dockerfile", "Dockerfile.dockerignore", ".dockerignore"},
            f"non-build inputs sent to Docker: {call['inputs']!r}")
    require(call["tag"], "Docker build has no tag")
    for flag in ("--pull", "--no-cache"):
        equal(flag in call["argv"], refresh, f"Docker build flag {flag}")


def first_run(fixture, **environment):
    status(fixture.invoke("build", **environment), 0, "first build from unrelated cwd")
    kinds = operations(fixture)
    require(kinds[:3] == ["inspect", "build", "built"] and kinds[-1:] == ["run"]
            and set(kinds[3:-1]) <= {"inspect"}, f"unexpected cold dispatch: {kinds!r}")
    build, = fixture.calls("build")
    built, = fixture.calls("built")
    run, = fixture.calls("run")
    verify_build(fixture, build, refresh=False)
    equal(fixture.calls("inspect")[0]["ref"], build["tag"], "first inspected active tag")
    project = option(run["argv"], "-p")
    require(project and re.fullmatch(r"[a-z0-9][a-z0-9_-]*", project),
            f"invalid Compose project identity: {project!r}")
    verify_run(fixture, run, project, "/workspace/module one", ["make", "build"], built["image"])
    return project, build["tag"], built["image"]


def reject(fixture, args, description, **environment):
    fixture.clear_calls()
    result = fixture.invoke(*args, **environment)
    require(result.returncode != 0, f"accepted {description}: {result.stdout}")
    equal(operations(fixture), [], f"Docker side effects for {description}")


def check_bound_preflight(fixture):
    fixture.config["engine"] = {
        "context": "fixture-team",
        "endpoint": fixture.endpoint,
        "daemon_id": "fixture-daemon-id",
        "rootless": True,
        "builder": "fixture-team",
    }
    fixture.configure()
    fixture.clear_calls()
    result = fixture.invoke("preflight")
    status(result, 0, "bound preflight")
    equal(operations(fixture), [], "bound preflight must not mutate Docker state")
    context, = fixture.calls("context")
    equal(context["argv"], ["context", "inspect", "fixture-team", "--format",
                              "{{.Endpoints.docker.Host}}"], "binding context readback")
    info, = fixture.calls("info")
    equal(info["route"], fixture.endpoint, "bound daemon identity route")

    fixture.clear_calls()
    result = fixture.invoke("preflight", STUB_ENDPOINT=fixture.retarget_endpoint)
    require(result.returncode != 0, "retargeted Context accepted")
    equal(operations(fixture), [], "retargeted Context must fail before mutation")


def check_test_services(fixture):
    fixture.config["services"] = ["db"]
    fixture.config["test_services"] = {
        "test": {"services": ["db", "db-init"], "readiness_timeout_seconds": 5},
    }
    fixture.configure()
    fixture.clear_calls()
    status(fixture.invoke("test"), 0, "test dependencies")
    up, = fixture.calls("up")
    down, = fixture.calls("down")
    equal(option(up["compose_argv"], "-p", "--project-name"),
          option(down["compose_argv"], "-p", "--project-name"), "run-scoped cleanup project")
    equal(up["tail"][-2:], ["db", "db-init"], "declared test dependencies")

    for native_exit, expected in (("23", 23), ("0", 2)):
        fixture.clear_calls()
        result = fixture.invoke("test", STUB_NATIVE_EXIT=native_exit,
                                STUB_AFTER_INFO_DAEMON_ID="different-daemon",
                                STUB_AFTER_INFO_COUNT="2")
        status(result, expected, f"cleanup identity mismatch after workload {native_exit}")
        require("cleanup unverified" in result.stdout and "run " in result.stdout,
                f"identity mismatch must report run ID: {result.stdout!r}")
        equal(fixture.calls("down"), [], "unverified cleanup must not tear down resources")


def check_staged_install(fixture):
    installer = ROOT / "scripts" / "install.py"
    require(installer.is_file(), "installer absent: scripts/install.py")
    fixture.config["engine"] = {
        "context": "fixture-team",
        "endpoint": fixture.endpoint,
        "daemon_id": "fixture-daemon-id",
        "rootless": True,
        "builder": "fixture-team",
    }
    shutil.rmtree(fixture.install)
    engine_file = fixture.project / "engine.json"
    write_json(engine_file, fixture.config["engine"])
    command = [sys.executable, "-B", installer, "--project", fixture.project, "--engine", engine_file]
    fixture.clear_calls()
    result = subprocess.run(command, cwd=fixture.caller, env=fixture.env, text=True,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=15)
    status(result, 0, "starter install")
    installed = read_json(fixture.install / "dev.json")
    equal(installed["engine"], fixture.config["engine"], "starter engine binding")
    equal(installed["checkouts"], {}, "starter checkouts")
    equal(installed["commands"], {}, "starter commands")
    equal(installed["services"], [], "starter services")
    for source, target in (("dev.sh", "dev.sh"), ("dev-runner.py", "helpers/dev-runner.py"),
                           ("run-in-tools.sh", "helpers/run-in-tools.sh")):
        equal((fixture.install / target).read_bytes(), (ROOT / "scripts" / source).read_bytes(),
              f"installed launcher bytes for {target}")
    require("toolchain.md#package-test" in (fixture.install / "AGENTS.md").read_text(),
            "installed guide must link its local package-test procedure")
    fixture.clear_calls()
    result = fixture.invoke("build")
    require(result.returncode != 0 and "not configured" in result.stdout,
            f"starter build must stop before Docker: {result.stdout!r}")
    equal(fixture.calls(), [], "starter build must not invoke Docker")
    for verb in ("test-package-preflight", "test-package"):
        result = fixture.invoke(verb)
        status(result, 2, f"unconfigured {verb}")
        require("package test not configured" in result.stdout, result.stdout)
    equal(fixture.calls(), [], "unconfigured package verbs must not invoke Docker")

    replacement = fixture.config["engine"] | {"context": "fixture-team-2", "endpoint": fixture.retarget_endpoint,
                                                "builder": "fixture-team-2"}
    replacement_file = fixture.project / "replacement-engine.json"
    write_json(replacement_file, replacement)
    before = fixture.project / "before-update.json"
    write_json(before, {"engine": fixture.config["engine"], "files": {
        "dev.json": sha256_file(fixture.install / "dev.json"),
    }})
    fixture.clear_calls()
    result = subprocess.run([sys.executable, "-B", installer, "--project", fixture.project,
                             "--engine", replacement_file, "--before", before], cwd=fixture.caller,
                            env=fixture.env | {"STUB_ENDPOINT": fixture.retarget_endpoint}, text=True,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=15)
    status(result, 0, "approved binding update")
    equal(read_json(fixture.install / "dev.json")["engine"], replacement, "updated engine binding")
    fixture.config["engine"] = replacement

    rendered = fixture.project / "rendered"
    rendered.mkdir()
    for name in ("dev.json", "Dockerfile", "Dockerfile.dockerignore", "compose.yaml"):
        shutil.copy2(fixture.install / name, rendered / name)
    (rendered / "compose.yaml").write_text("{broken JSON")
    before = fixture.project / "before.json"
    write_json(before, {"engine": replacement, "files": {
        "dev.json": sha256_file(fixture.install / "dev.json"),
        "compose.yaml": sha256_file(fixture.install / "compose.yaml"),
    }})
    prior = {path: path.read_bytes() for path in (fixture.install / "dev.json", fixture.install / "compose.yaml")}
    fixture.clear_calls()
    result = subprocess.run([*command, "--rendered", rendered, "--before", before], cwd=fixture.caller,
                            env=fixture.env, text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            timeout=15)
    require(result.returncode != 0, "invalid staged Compose published")
    require("dev-environment install:" in result.stdout
            and "changed installer file requires approved digest" not in result.stdout,
            f"invalid staged Compose did not reach staged preflight: {result.stdout!r}")
    require("Expecting property name" in result.stdout and fixture.calls("config"),
            f"invalid staged Compose did not reach recorded Compose parsing: {result.stdout!r}")
    equal({path: path.read_bytes() for path in prior}, prior, "failed staged install must preserve prior files")


def check_dispatch(fixture, project, active, image):
    prepare = ["corepack", "pnpm", "install", "--frozen-lockfile"]
    e2e = ["corepack", "pnpm", "exec", "playwright", "test"]
    fixture.config["commands"].update({
        "test-e2e": [dict(fixture.app_step, argv=prepare), dict(fixture.app_step, argv=e2e)],
        "test-e2e-selected": [
            dict(fixture.app_step, argv=prepare),
            dict(fixture.app_step, argv=[*e2e, "--grep={selector}"]),
        ],
    })
    fixture.configure()
    fixture.clear_calls()
    help_result = fixture.invoke("help")
    status(help_result, 0, "help")
    require("test-e2e-selected SELECTOR" in help_result.stdout, "help must show the E2E selector")
    equal(fixture.calls(), [], "Docker calls for help")
    missing = fixture.invoke("test-e2e-selected")
    status(missing, 2, "missing E2E selection")
    require("test-e2e-selected expects one nonempty selector" in missing.stdout, missing.stdout)
    equal(fixture.calls(), [], "Docker calls for missing E2E selection")
    for args in (("bogus",), ("start",), ("check", "extra"), ("update", "extra"),
                 ("test-selected",), ("test-selected", "one", "two"), ("test-selected", ""),
                 ("test-e2e", "extra"), ("test-e2e-selected", ""),
                 ("test-e2e-selected", "one", "two"), ("test-e2e-selected", "--list")):
        reject(fixture, args, repr(args))

    selector = r"checkout-flow\.spec\.ts"
    title = "checkout flow ready$"
    for args, argv in ((("test-e2e",), e2e),
                       (("test-e2e-selected", selector), [*e2e, f"--grep={selector}"]),
                       (("test-e2e-selected", title), [*e2e, f"--grep={title}"])):
        fixture.clear_calls()
        status(fixture.invoke(*args), 0, f"E2E dispatch for {args}")
        equal(operations(fixture), ["inspect", "run", "run"], "E2E preparation and dispatch")
        first, second = fixture.calls("run")
        verify_run(fixture, first, project, "/workspace/module one", prepare, image)
        verify_run(fixture, second, project, "/workspace/module one", argv, image)

    fixture.clear_calls()
    failed = fixture.invoke("test-e2e-selected", selector, STUB_NATIVE_EXIT="23")
    status(failed, 23, "failed E2E preparation")
    equal(operations(fixture), ["inspect", "run"], "failed preparation stops E2E")
    run, = fixture.calls("run")
    verify_run(fixture, run, project, "/workspace/module one", prepare, image)

    for selector in ("Class#method", "Class#method; $(touch should-not-exist) *"):
        fixture.clear_calls()
        status(fixture.invoke("test-selected", selector), 0, "native selector")
        equal(operations(fixture), ["inspect", "run"], "image reuse on selected test")
        inspect, = fixture.calls("inspect")
        equal(inspect["ref"], active, "cached active tag")
        run, = fixture.calls("run")
        verify_run(fixture, run, project, "/workspace/module one",
                   ["mvn", f"-Dtest={selector}", "test"], image)
    require(not (fixture.caller / "should-not-exist").exists(), "selector evaluated as shell text")

    fixture.config["commands"]["test-selected"][0]["argv"] = ["python3", "-m", "unittest", "{selector}"]
    fixture.config["checkouts"]["other"] = {"host_path": str(fixture.other), "mount": "/quartz"}
    spaced = ["printf", "%s", "a b", "$(touch should-not-exist)", "one;two", "", "*"]
    fixture.config["commands"]["check"].append(dict(fixture.other_step, argv=spaced))
    fixture.configure()
    fixture.clear_calls()
    selector = "test_probe.Probe.test_pass"
    status(fixture.invoke("test-selected", selector), 0, "whole-argument selector")
    run, = fixture.calls("run")
    verify_run(fixture, run, project, "/workspace/module one", ["python3", "-m", "unittest", selector], image)

    fixture.clear_calls()
    status(fixture.invoke("test"), 0, "native test")
    run, = fixture.calls("run")
    verify_run(fixture, run, project, "/workspace/module one", ["python3", "-m", "unittest"], image)

    replacement = "sha256:" + "f" * 64
    image_key(fixture.state, replacement).write_text(replacement)
    fixture.clear_calls()
    status(fixture.invoke("check", STUB_RETAG=active, STUB_REPLACEMENT=replacement), 0, "ordered check")
    equal(operations(fixture), ["inspect", "run", "run"], "ordered dispatch with one acquisition")
    first, second = fixture.calls("run")
    verify_run(fixture, first, project, "/workspace/module one", ["make", "check"], image)
    verify_run(fixture, second, project, "/quartz/module two", spaced, image)
    image_key(fixture.state, active).write_text(image)

    fixture.clear_calls()
    status(fixture.invoke("check", STUB_NATIVE_EXIT="23"), 23, "native failure")
    equal(operations(fixture), ["inspect", "run"], "native failure stops subsequent steps")
    run, = fixture.calls("run")
    verify_run(fixture, run, project, "/workspace/module one", ["make", "check"], image)

    fixture.config["services"] = ["db"]
    fixture.configure()
    fixture.clear_calls()
    status(fixture.invoke("start"), 0, "configured service start")
    up, = fixture.calls("up")
    equal(up["route"], fixture.endpoint, "service start bound endpoint")
    equal(up["compose_argv"][:len(fixture.compose_prefix(project))], fixture.compose_prefix(project),
          "service start Compose scope")
    equal([arg for arg in up["tail"] if not arg.startswith("-")], ["db"], "requested services")
    require(set(operations(fixture)) <= {"inspect", "up"}, "unexpected service startup side effects")
    compose = read_json(fixture.compose)
    compose["services"]["db-init"]["depends_on"] = ["tools"]
    write_json(fixture.compose, compose)
    reject(fixture, ("start",), "service dependency on tools")
    fixture.configure()
    fixture.clear_calls()
    status(fixture.invoke("check"), 0, "ordinary check with services configured")
    equal(operations(fixture), ["inspect", "run", "run"], "ordinary check starts no services")


def check_validation(fixture):
    good = fixture.config
    (fixture.app / "escape").symlink_to(fixture.other, target_is_directory=True)
    (fixture.project / "alias").symlink_to(fixture.app, target_is_directory=True)
    for description, keys, value in (
        ("relative checkout", ("checkouts", "app", "host_path"), "sources/amber engine"),
        ("noncanonical checkout", ("checkouts", "app", "host_path"), str(fixture.project / "alias")),
        ("missing checkout mount", ("checkouts", "app", "host_path"), str(fixture.project / "absent")),
        ("relative container mount", ("checkouts", "app", "mount"), "workspace"),
        ("root container mount", ("checkouts", "app", "mount"), "/"),
        ("noncanonical container mount", ("checkouts", "app", "mount"), "/x/../workspace"),
        ("duplicate container mount", ("checkouts", "other", "mount"), "/workspace"),
        ("reserved helper mount", ("checkouts", "other", "mount"), "/opt/project-dev"),
        ("reserved cache mount", ("checkouts", "other", "mount"), "/opt/project-cache"),
        ("nested checkout mount", ("checkouts", "other", "mount"), "/workspace/vendor"),
        ("cache in checkout", ("cache_dir",), str(fixture.app / "module one")),
        ("cache outside project", ("cache_dir",), str(fixture.caller)),
        ("invalid service allowlist", ("services",), "db"),
        ("empty step list", ("commands", "check"), []),
        ("shell command", ("commands", "check"), "make check"),
        ("unknown checkout in later step", ("commands", "check", 1, "checkout"), "missing"),
        ("absolute workdir", ("commands", "check", 1, "workdir"), str(fixture.other)),
        ("missing workdir", ("commands", "check", 1, "workdir"), "absent"),
        ("escaping workdir", ("commands", "check", 1, "workdir"), ".."),
        ("symlink escape", ("commands", "check", 0, "workdir"), "escape"),
        ("empty command argv", ("commands", "check", 1, "argv"), []),
        ("empty executable", ("commands", "check", 1, "argv"), ["", "check"]),
        ("non-string argv", ("commands", "check", 1, "argv"), ["make", 1]),
        ("NUL in argv", ("commands", "check", 1, "argv"), ["make", "bad\0arg"]),
    ):
        config = deepcopy(good)
        parent = config
        for key in keys[:-1]:
            parent = parent[key]
        parent[keys[-1]] = value
        write_json(fixture.config_path, config)
        reject(fixture, ("check",), description)

    for argv in (["mvn"], ["mvn", "{selector}", "-Dtest={selector}"],
                 ["mvn", "{selector}/suffix"], ["mvn", "{selector}{selector}"]):
        config = deepcopy(good)
        config["commands"]["test-selected"][0]["argv"] = argv
        write_json(fixture.config_path, config)
        reject(fixture, ("test-selected", "Class#method"), f"invalid selector mapping {argv!r}")

    for argv in (["playwright", "test"], ["playwright-{selector}", "test"],
                 ["playwright", "{selector}", "{selector}"], ["playwright", "{selector}/suffix"]):
        config = deepcopy(good)
        config["commands"]["test-e2e-selected"][-1]["argv"] = argv
        write_json(fixture.config_path, config)
        reject(fixture, ("test-e2e-selected", "spec.ts"), f"invalid E2E selector mapping {argv!r}")

    fixture.config_path.write_text("{broken JSON")
    reject(fixture, ("check",), "malformed dev.json")
    fixture.config_path.unlink()
    reject(fixture, ("check",), "missing dev.json")
    config = deepcopy(good)
    del config["checkouts"]["app"]["mount"]
    write_json(fixture.config_path, config)
    reject(fixture, ("check",), "missing checkout mount mapping")
    fixture.configure()
    fixture.compose.rename(fixture.install / "compose.backup")
    reject(fixture, ("check",), "missing compose.yaml")
    (fixture.install / "compose.backup").rename(fixture.compose)
    compose = read_json(fixture.compose)
    compose["services"]["tools"]["volumes"][0]["source"] = str(fixture.caller)
    write_json(fixture.compose, compose)
    reject(fixture, ("check",), "Compose checkout bind disagrees with dev.json")
    fixture.configure()
    reject(fixture, ("check",), "remote Docker host override", DOCKER_HOST="tcp://fixture.invalid:2375")
    reject(fixture, ("check",), "remote Docker context endpoint", STUB_ENDPOINT="tcp://fixture.invalid:2375")


def package_reference():
    """The reference Compose, normalised to the model Compose emits."""
    dockerfile = {"context": ".", "dockerfile": "deploy/prototype/frontend.Dockerfile"}
    return {
        "services": {
            "frontend": {
                "image": "ukespeiseplan-prototype:0.1.0-synthetic",
                "build": dict(dockerfile),
                "restart": "unless-stopped",
                "cap_drop": ["ALL"],
                "security_opt": ["no-new-privileges:true"],
                "labels": {"traefik.enable": "false"},
                "networks": {"default": None, "api": None},
                "ports": [{"target": 8000, "published": 18765, "host_ip": "127.0.0.1",
                           "protocol": "tcp", "mode": "ingress"}],
                "pull_policy": "never",
                "healthcheck": {"test": ["CMD", "true"], "interval": "1s", "timeout": "1s", "retries": 5},
            },
            "backend": {
                "image": "ukespeiseplan-prototype:0.1.0-synthetic-backend",
                "build": {"context": ".", "dockerfile": "deploy/prototype/backend.Dockerfile"},
                "restart": "unless-stopped",
                "cap_drop": ["ALL"],
                "security_opt": ["no-new-privileges:true"],
                "tmpfs": ["/tmp"],
                "networks": {"api": None, "db": None},
                "depends_on": {"db": {"condition": "service_healthy"}},
                "pull_policy": "never",
            },
            "db": {
                "image": "postgres:16-alpine@sha256:" + "0" * 64,
                "networks": {"db": None},
                "volumes": [{"type": "volume", "source": "data", "target": "/var/lib/postgresql/data"}],
                "healthcheck": {"test": ["CMD", "true"], "interval": "1s", "timeout": "1s", "retries": 5},
                "pull_policy": "never",
            },
        },
        "networks": {"api": {"internal": True}, "db": {"internal": True}},
        "volumes": {"data": {}},
    }


def check_package_models(fixture):
    source = fixture.project / "package source"
    (source / "deploy" / "prototype").mkdir(parents=True, exist_ok=True)
    for name in ("frontend", "backend"):
        (source / "deploy" / "prototype" / f"{name}.Dockerfile").write_text("FROM scratch\n")
    (source / "smoke.sh").write_text("#!/bin/sh\nexit 0\n")
    (source / "smoke.sh").chmod(0o755)
    git = ["git", "-c", "user.name=fixture", "-c", "user.email=fixture@example.invalid",
           "-c", "commit.gpgsign=false", "-C", str(source)]

    def commit():
        subprocess.run(git + ["add", "--all"], check=True, timeout=30, capture_output=True)
        staged = subprocess.run(git + ["diff", "--cached", "--quiet"], timeout=30, capture_output=True)
        if staged.returncode:
            result = subprocess.run(git + ["commit", "--quiet", "-m", "fixture"], timeout=30,
                                    capture_output=True, text=True)
            require(result.returncode == 0, f"fixture commit failed: {result.stderr.strip()}")
        return subprocess.check_output(git + ["rev-parse", "HEAD"], text=True, timeout=30).strip()

    subprocess.run(git + ["init", "--quiet"], check=True, timeout=30, capture_output=True)
    write_json(source / "compose.json", package_reference())
    revision = commit()
    config = fixture.config
    config["checkouts"]["package"] = {"host_path": str(source), "mount": "/package"}
    config["package_test"] = {"checkout": "package", "revision": revision, "compose": "compose.json",
                              "smoke_argv": ["smoke.sh"], "timeout_seconds": 30}

    def case(description, model, expected, message):
        write_json(source / "compose.json", model)
        config["package_test"]["revision"] = commit()
        fixture.configure()
        result = fixture.invoke("test-package-preflight")
        if expected == 0:
            status(result, 0, description)
            require(message in result.stdout, f"{description}: {result.stdout!r}")
        else:
            status(result, 2, description)
            require(message in result.stdout or message in result.stderr, f"{description}: {result.stdout!r}")
        return result

    case("firefly shape", package_reference(), 0, "Package test preflight passed")
    for description, mutate in (
        ("external network", lambda model: model["networks"]["api"].update({"external": True})),
        ("foreign network name", lambda model: model["networks"]["api"].update({"name": "other_api"})),
        ("ipam subnet", lambda model: model["networks"]["api"].update(
            {"ipam": {"config": [{"subnet": "10.9.0.0/24"}]}})),
    ):
        model = package_reference()
        mutate(model)
        case(description, model, 2, "must be a run-owned local resource")
    model = package_reference()
    model["networks"]["default"] = {"internal": True}
    case("internal default", model, 2, "the default network must not be internal")
    model = package_reference()
    model["services"]["frontend"]["networks"] = {"api": None}
    case("port on internal-only networks", model, 2,
         "published port on internal-only networks cannot be reached")
    model = package_reference()
    del model["networks"]["api"]
    model["services"]["frontend"].pop("ports")
    case("undeclared attachment", model, 2, "network api is not declared by this run")

    fixture.config["checkouts"].pop("package")
    fixture.config.pop("package_test")
    fixture.configure()


def check_test_model_networks(fixture):
    fixture.config["services"] = ["dependency"]
    fixture.config["test_services"] = {"test": {"services": ["dependency"], "readiness_timeout_seconds": 5}}
    fixture.configure()
    compose = read_json(fixture.compose)
    compose.setdefault("networks", {})["api"] = {}
    compose["services"]["dependency"] = {"image": "fixture-dependency", "networks": {"api": None}}
    write_json(fixture.compose, compose)
    status(fixture.invoke("preflight"), 0, "widened test_model")
    compose["services"]["dependency"]["ports"] = [{"target": 8000, "published": 18765}]
    write_json(fixture.compose, compose)
    result = fixture.invoke("preflight")
    status(result, 2, "ports outside the package model")
    require("unsupported isolated runtime fields: ['ports']" in result.stdout, result.stdout)
    compose["services"].pop("dependency")
    compose.pop("networks")
    write_json(fixture.compose, compose)
    fixture.config["services"] = []
    fixture.config.pop("test_services")
    fixture.configure()


def check_engine_binding(fixture):
    instances = Path(fixture.env["HOME"]) / ".docker" / "buildx" / "instances"
    instances.mkdir(parents=True, exist_ok=True)
    seeded = instances / fixture.builder
    write_json(seeded, {"Name": fixture.builder, "Driver": "docker",
                        "Nodes": [{"Name": fixture.builder, "Endpoint": fixture.endpoint}]})
    original = seeded.read_bytes()
    fixture.clear_calls()
    status(fixture.invoke("update"), 0, "cold engine build")
    calls = fixture.calls()
    build, = [call for call in calls if call["kind"] == "build"]
    equal(build["argv"][:2], ["--context", fixture.context], "cold-engine build prefix")
    require(not any(call["argv"][:1] == ["--host"] and call["argv"][2:3] == ["build"] for call in calls),
            "build must not use --host")
    for call in calls:
        if call["kind"] in {"build", "buildx"}:
            equal(call["instances"], [], f"synthesis recurrence in {call['kind']}")
            equal(call["docker_config"], build["docker_config"], f"private client for {call['kind']}")
    equal(seeded.read_bytes(), original, "seeded user instance file rewritten")
    context_calls = [index for index, call in enumerate(calls)
                     if call["kind"] == "info" and call["argv"][:2] == ["--context", fixture.context]]
    require(context_calls, "context-side verify missing before the build")
    require(context_calls[0] < calls.index(build), "context-side verify must precede the build")
    equal(calls[context_calls[0]]["route"], f"context:{fixture.context}", "context-side verify route")

    for description, environment, message in (
        ("stopped builder node", {"STUB_BUILDER_STATUS": "stopped"},
         "expected an explicit single-node docker-driver builder"),
        ("foreign context daemon", {"STUB_CONTEXT_DAEMON_ID": "other-daemon"},
         "engine daemon identity or rootless type changed"),
    ):
        fixture.clear_calls()
        failed = fixture.invoke("update", **environment)
        require(failed.returncode != 0 and message in failed.stdout, f"{description}: {failed.stdout!r}")
        equal(len(fixture.calls("buildx")), 1, f"{description}: builder inspected once")
        equal(fixture.calls("build"), [], f"{description}: build must not run")


def check_refresh(fixture, project, active, image):
    fixture.clear_calls()
    before = {path: path.read_bytes() for path in fixture.protected}
    status(fixture.invoke("update"), 0, "successful refresh")
    equal([kind for kind in operations(fixture) if kind != "inspect"], ["build", "built", "tag"],
          "refresh builds before promotion and starts no containers")
    build, = fixture.calls("build")
    built, = fixture.calls("built")
    tag, = fixture.calls("tag")
    verify_build(fixture, build, refresh=True)
    require(build["tag"] != active, "refresh built directly under the active tag")
    equal(tag["target"], active, "promotion to existing active tag without Dockerfile change")
    require(tag["source"] in {built["tag"], built["image"]}, "promotion did not use candidate image")
    equal(image_key(fixture.state, active).read_text(), built["image"], "promoted image ID")
    replacement = built["image"]
    require(replacement != image, "fixture did not distinguish the two image IDs")

    fixture.clear_calls()
    status(fixture.invoke("build"), 0, "ordinary use of refreshed image")
    equal(operations(fixture), ["inspect", "run"], "refreshed image reuse")
    run, = fixture.calls("run")
    verify_run(fixture, run, project, "/workspace/module one", ["make", "build"], replacement)

    fixture.clear_calls()
    failed = fixture.invoke("update", STUB_FAIL_BUILD="1")
    require(failed.returncode != 0 and re.search(r"\b(build|pull|rebuild)\b", failed.stdout, re.I),
            f"failed update did not report its stage: exit {failed.returncode}, {failed.stdout!r}")
    equal([kind for kind in operations(fixture) if kind != "inspect"], ["build"], "failed update side effects")
    failed_build, = fixture.calls("build")
    verify_build(fixture, failed_build, refresh=True)
    require(failed_build["tag"] not in {active, build["tag"]}, "candidate tag was reused")
    equal(image_key(fixture.state, active).read_text(), replacement, "active tag after failed update")
    equal({path: path.read_bytes() for path in before}, before, "persistent files after both update attempts")

    fixture.clear_calls()
    status(fixture.invoke("build"), 0, "ordinary run after failed update")
    equal(operations(fixture), ["inspect", "run"], "reuse without rebuilding after failed update")
    run, = fixture.calls("run")
    verify_run(fixture, run, project, "/workspace/module one", ["make", "build"], replacement)


def overlapping_build(fixture, second_verb):
    fixture.clear_calls()
    building = fixture.state / "building"
    building.unlink(missing_ok=True)
    with ThreadPoolExecutor(max_workers=2) as executor:
        first = executor.submit(fixture.invoke, "build", STUB_SLOW_BUILD="1")
        deadline = time.monotonic() + 10
        while not building.exists() and not first.done() and time.monotonic() < deadline:
            time.sleep(0.01)
        require(building.exists(), "first overlapping build never reached Docker")
        concurrent = executor.submit(fixture.invoke, second_verb)
        status(first.result(), 0, "first concurrent run")
        status(concurrent.result(), 0, f"concurrent {second_verb}")


def check_image_isolation(fixture, first_project, first_active):
    fixture.clear_calls()
    second = Fixture(fixture.project.parent, "second install")
    second.install_package()
    project, active, _ = first_run(second)
    require(project != first_project, "two installs shared a Compose project ID")
    require(active != first_active, "two installs with identical Dockerfiles shared an active tag")

    second.dockerfile.write_text(second.dockerfile.read_text() + "LABEL revision=2\n")
    second.clear_calls()
    project_after, active_after, _ = first_run(second)
    equal(project_after, project, "Compose project with a new Dockerfile hash")
    require(active_after not in {active, first_active}, "Dockerfile change reused an existing active tag")

    second.dockerfile.write_text(second.dockerfile.read_text() + "LABEL revision=3\n")
    second.clear_calls()
    failed = second.invoke("build", STUB_FAIL_BUILD="1")
    require(failed.returncode != 0, "cold image build failure returned success")
    equal(operations(second), ["inspect", "build"], "cold build failure must prevent launch")

    overlapping_build(second, "build")
    equal(len(second.calls("build")), 1, "concurrent cache misses must share one build")
    built, = second.calls("built")
    equal([call["tools"]["image"] for call in second.calls("run")], [built["image"]] * 2,
          "concurrent runs used the same built image")

    second.dockerfile.write_text(second.dockerfile.read_text() + "LABEL revision=4\n")
    overlapping_build(second, "update")
    stages = second.calls("build", "built", "tag")
    equal([call["kind"] for call in stages], ["build", "built", "build", "built", "tag"],
          "cache miss and refresh must share a build lock")
    equal(stages[-1]["target"], stages[0]["tag"], "concurrent promotion targets the current active tag")


def check_container_helper(fixture):
    argv = ["a b", "Class#method", "$(touch should-not-exist)", "", "*"]
    result = subprocess.run([
        "/bin/sh", fixture.helpers / "run-in-tools.sh", sys.executable, "-c",
        "import json, sys; print(json.dumps(sys.argv[1:])); sys.exit(23)", *argv,
    ], cwd=fixture.caller, env=fixture.env, text=True, stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT, timeout=5)
    status(result, 23, "container helper native exit")
    equal(json.loads(result.stdout), argv, "container helper exact argv")


def contract():
    with TemporaryDirectory(prefix="dev environment smoke ") as directory:
        fixture = Fixture(Path(directory).resolve())
        probe = subprocess.run(["docker", "context", "show"], cwd=fixture.caller, env=fixture.env,
                               capture_output=True, text=True, timeout=5)
        require(probe.returncode == 0 and probe.stdout.strip() == "fixture-team" and fixture.calls("context"),
                f"recording Docker fixture failed: {probe.stderr}")
        fixture.clear_calls()
        require((ROOT / "scripts" / "dev.sh").is_file(),
                "launcher absent: scripts/dev.sh (recording Docker fixture ready)")
        fixture.install_package()
        check_bound_preflight(fixture)
        check_staged_install(Fixture(Path(directory).resolve(), "installer project"))
        reject(fixture, ("build",), "daemon failure", STUB_FAIL_INFO="1")
        fixture.clear_calls()
        failed = fixture.invoke("build", STUB_FAIL_INVENTORY="1")
        require(failed.returncode != 0, "cache miss accepted with failed image inventory")
        equal(operations(fixture), ["inspect"], "failed inventory must prevent builds")
        for field, value in (
            ("NAME", "other"),
            ("DRIVER", "remote"),
            ("ENDPOINT", "tcp://fixture.invalid:2375"),
        ):
            fixture.clear_calls()
            failed = fixture.invoke("build", **{f"STUB_BUILDER_{field}": value})
            description = f"builder {field.lower()} {value!r}"
            require(failed.returncode != 0, f"cache miss accepted with {description}")
            equal(len(fixture.calls("buildx")), 1, f"inspect reached for {description}")
            equal(operations(fixture), ["inspect"], f"{description} must prevent builds")
        fixture.clear_calls()
        project, active, image = first_run(
            fixture, STUB_CONTEXT_RETARGET_ENDPOINT=fixture.retarget_endpoint)
        equal(len(fixture.calls("context")), 1, "workload must not resolve the Context again")
        for verb in ("build", "update"):
            fixture.clear_calls()
            failed = fixture.invoke(verb, STUB_FAIL_INSPECT="1")
            require(failed.returncode != 0, f"{verb}: image inspection error returned success")
            equal(operations(fixture), ["inspect"], f"{verb}: image inspection error must prevent builds")
        check_container_helper(fixture)
        check_dispatch(fixture, project, active, image)
        check_test_services(fixture)
        check_validation(fixture)
        check_package_models(fixture)
        check_test_model_networks(fixture)
        check_engine_binding(fixture)
        check_refresh(fixture, project, active, image)
        check_image_isolation(fixture, project, active)


def record_real_docker(docker=None, log_path=None):
    """Record real argv and optionally supply a deliberately invalid candidate context."""
    args = sys.argv[1:]
    with open((log_path or os.environ["SMOKE_DOCKER_LOG"]), "a", encoding="utf-8") as log:
        log.write(json.dumps({"argv": args, "image": os.environ.get("DEV_TOOLS_IMAGE")}) + "\n")
    command = args[2:] if args[:1] in (["--host"], ["--context"]) else args
    if command[:1] == ["build"] and os.environ.get("SMOKE_BROKEN_CONTEXT"):
        require("candidate-" in option(command, "--tag", default="") and "--no-cache" in command,
                "failure injection must target a refresh candidate")
        print("Submitting deliberately invalid Dockerfile to the real builder", file=sys.stderr)
        args[-1] = os.environ["SMOKE_BROKEN_CONTEXT"]
    os.execv(docker or os.environ["SMOKE_REAL_DOCKER"], ["docker", *args])


def real_smoke(install, *, refresh):
    require(install.is_absolute() and install == install.resolve() and install.name == "dev",
            "--install must be the canonical absolute synthetic dev/ path")
    config = read_json(install / "dev.json")
    require(config.get("engine", {}).get("rootless") is True,
            "BLOCKED: synthetic install must be bound to the disposable Maker rootless engine")
    endpoint = config["engine"]["endpoint"]
    project = install.parent
    checkout = project / "sources" / "amber-engine"
    cache = Path(config["cache_dir"])
    require(project.name == "sample-project" and len(config["checkouts"]) == 1
            and next(iter(config["checkouts"].values())) == {"host_path": str(checkout), "mount": "/workspace"}
            and cache.resolve() == cache and cache.is_relative_to(project),
            "real modes require the synthetic sample-project layout in references/toolchain.md")
    require((checkout / "test_probe.py").is_file(), "missing native synthetic test_probe.py")
    guide = install / "AGENTS.md"
    link = f"[the dev guide]({os.path.relpath(guide, checkout)})"
    equal((checkout / "AGENTS.md").read_text().count(link), 1, "checkout guide pointer")
    check = shlex.join([str(install / "dev.sh"), "check"])
    require(f"`{check}`" in guide.read_text(), f"missing exact check invocation in {guide}: {check}")
    checkout_name, = config["checkouts"]
    equal(config["commands"]["test-selected"], [
        {"checkout": checkout_name, "workdir": ".",
         "argv": ["python3", "-m", "unittest", "{selector}"]},
    ], "synthetic native selector mapping")
    for source, target in (("dev.sh", "dev.sh"), ("dev-runner.py", "helpers/dev-runner.py"),
                           ("run-in-tools.sh", "helpers/run-in-tools.sh")):
        equal((install / target).read_bytes(), (ROOT / "scripts" / source).read_bytes(),
              f"installed package bytes for {target}")
    real_docker = shutil.which("docker")
    require(real_docker, "Docker CLI unavailable")
    identity = "dev-" + hashlib.sha256(os.fsencode(install)).hexdigest()[:24]
    active = f"{identity}-tools:{hashlib.sha256((install / 'Dockerfile').read_bytes()).hexdigest()}"

    with TemporaryDirectory(prefix="dev-environment real caller ") as directory:
        caller = Path(directory).resolve()
        wrapper = caller / "docker"
        wrapper.write_text(f"#!{sys.executable}\nfrom runpy import run_path\n"
                           f"run_path({str(Path(__file__).resolve())!r})['record_real_docker']()\n")
        wrapper.chmod(0o755)
        log = caller / "docker.jsonl"
        env = os.environ | {"PATH": str(caller) + os.pathsep + os.environ.get("PATH", ""),
                            "SMOKE_REAL_DOCKER": str(Path(real_docker).resolve()), "SMOKE_DOCKER_LOG": str(log),
                            "SMOKE_BROKEN_CONTEXT": ""}

        def launch(*args, **overrides):
            log.unlink(missing_ok=True)
            result = subprocess.run([str(install / "dev.sh"), *args], cwd=caller, env=env | overrides,
                                    capture_output=True, text=True, timeout=900)
            calls = [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []
            require(all(call["argv"][:2] == ["--host", endpoint]
                        or call["argv"][:2] == ["--context", config["engine"]["context"]]
                        and call["argv"][2:3] in (["build"], ["buildx"], ["compose"], ["info"])
                        or call["argv"][:3] == ["context", "inspect", config["engine"]["context"]]
                        for call in calls), "launcher used a Docker target outside the bound endpoint")
            return result, calls

        def ordinary(*args):
            result, calls = launch(*args)
            status(result, 0, f"native {args[0]}")
            runs = [call for call in calls if "compose" in call["argv"] and "run" in call["argv"]]
            require(runs and all(re.fullmatch(r"sha256:[a-f0-9]{64}", call["image"] or "") for call in runs),
                    "ordinary command did not use an immutable image ID")
            require(not any(call["argv"][2:3] == ["build"] for call in calls), "ordinary command rebuilt")
            ids = {item["image"] for item in runs}
            require(len(ids) == 1, "native steps used different tool images")
            return ids.pop()

        def image_id():
            return subprocess.check_output(
                [real_docker, "--host", endpoint, "image", "inspect", "--format", "{{.Id}}", active],
                cwd=caller, env=env, text=True, timeout=15).strip()

        preflight, calls = launch("preflight")
        if preflight.returncode:
            require(any(call["argv"][2:3] == ["compose"] for call in calls),
                    f"BLOCKED: bound engine preflight failed: {preflight.stderr.strip()}")
            status(preflight, 0, "real Compose preflight")
        require(not any(call["argv"][2:3] == ["build"] or call["argv"][2:3] == ["compose"]
                        and {"build", "run", "up", "down"}.intersection(call["argv"]) for call in calls),
                "real preflight changed engine state")
        print(f"install={install} caller={caller}")
        if refresh:
            files = [checkout / "Makefile", cache / "dev-smoke-marker", install / "Dockerfile"]
            files += [checkout / name for name in ("pyproject.toml", "requirements.txt", "package.json",
                                                   "package-lock.json", "uv.lock", "poetry.lock")
                      if (checkout / name).is_file()]
            service_state = project / ".local" / "service-data"
            if service_state.is_file():
                files.append(service_state)
            before = {path: path.read_bytes() for path in files}
            selector = ("test-selected", "test_probe.Probe.test_pass")
            prior = ordinary(*selector)
            equal(image_id(), prior, "active image before refresh")
            result, calls = launch("update")
            builds = [call["argv"] for call in calls if call["argv"][2:3] == ["build"]]
            print(f"refresh build argv={json.dumps(builds)}")
            status(result, 0, "real refresh")
            build, = builds
            require({"--pull", "--no-cache"} <= set(build) and option(build, "--tag") != active,
                    "real update did not request a fresh candidate build")
            replacement = image_id()
            equal(ordinary(*selector), replacement, "native run on refreshed image")
            broken = caller / "broken"
            broken.mkdir()
            (broken / "Dockerfile").write_text("INVALID_INSTRUCTION fail-refresh-probe\n")
            failed, calls = launch("update", SMOKE_BROKEN_CONTEXT=str(broken))
            print(f"invalid candidate exit={failed.returncode}")
            require(failed.returncode != 0 and "Submitting deliberately invalid Dockerfile" in failed.stderr
                    and "unknown instruction" in failed.stderr.lower(),
                    f"real candidate failure was not observed: {failed.stderr}")
            require(not any(call["argv"][2:4] == ["image", "tag"] for call in calls),
                    "failed candidate reached promotion")
            equal(image_id(), replacement, "active image after failed refresh")
            equal(ordinary(*selector), replacement, "native run after failed refresh")
            equal({path: path.read_bytes() for path in before}, before, "state after real refresh attempts")
        else:
            result, calls = launch("build")
            builds = [call["argv"] for call in calls if call["argv"][2:3] == ["build"]]
            print(f"cold build argv={json.dumps(builds)}")
            status(result, 0, "real first build")
            equal(len(builds), 1, "fresh synthetic install must build once")
            equal((checkout / "build-output").read_text(), "fixture\n", "normal native build output")
            require(os.access(checkout / "build-output", os.W_OK), "native build output is not writable by the owner")
            image = image_id()
            equal(ordinary("test"), image, "existing native tests")
            equal(ordinary("test-selected", "test_probe.Probe.test_pass"), image, "existing native selector")

            token = "dev_smoke_" + uuid4().hex
            module = checkout / f"test_{token}.py"
            generated = checkout / token
            marker = cache / token
            failure = checkout / ".dev-smoke-check-fail"
            require(not failure.exists() and not failure.is_symlink(), "stale check-failure marker")
            with module.open("x") as probe:
                probe.write(f"""import unittest
from pathlib import Path

class Probe(unittest.TestCase):
    def test_write(self):
        self.assertTrue(Path('/opt/project-dev/run-in-tools.sh').is_file())
        Path({token!r}).write_text('fixture')
        (Path.home() / {token!r}).write_text('fixture')

    def test_reuse(self):
        self.assertEqual((Path.home() / {token!r}).read_text(), 'fixture')
""")
            failure_created = False
            try:
                equal(ordinary("test-selected", f"{module.stem}.Probe.test_write"), image, "untracked native test")
                equal(ordinary("test-selected", f"{module.stem}.Probe.test_reuse"), image, "persistent cache")
                owner = subprocess.check_output(["stat", "-c", "%u:%g", "--", str(generated)],
                                                text=True, timeout=5).strip()
                equal(owner, f"{os.getuid()}:{os.getgid()}", "native output ownership")
                with failure.open("x"):
                    failure_created = True
                failed, _ = launch("check")
                status(failed, 2, "deliberate native make check failure")
            finally:
                for path in (module, generated, marker):
                    path.unlink(missing_ok=True)
                if failure_created:
                    failure.unlink(missing_ok=True)
            equal(ordinary("check"), image, "native check recovery")
        remaining = subprocess.check_output(
            [real_docker, "--host", endpoint, "ps", "-a", "--quiet", "--filter",
             f"label=com.docker.compose.project={identity}", "--filter", "label=com.docker.compose.oneoff=True"],
            cwd=caller, env=env, text=True, timeout=15)
        require(not remaining.strip(), "disposable tool containers remain")
        print(f"active={active} image={image_id()}")


def package_smoke(install):
    from http.client import HTTPConnection
    import signal

    require(install.is_absolute() and install == install.resolve() and install.name == "dev",
            "--install must be the canonical absolute synthetic dev/ path")
    path = install / "dev.json"
    compose = install / "compose.yaml"
    original_config, original_compose = path.read_bytes(), compose.read_bytes()
    config = json.loads(original_config)
    require(not config["checkouts"] and not config["commands"] and "package_test" not in config,
            "package mode starts from the starter install in tests/smoke.md")
    require(config.get("engine", {}).get("rootless") is True,
            "BLOCKED: package fixture needs the disposable Maker rootless engine")
    engine = config["engine"]
    require(shutil.which("git"), "BLOCKED: package fixture requires Git")
    require(shutil.which("curl", path="/usr/local/bin:/usr/bin:/bin"),
            "BLOCKED: package smoke script requires curl on its explicit PATH")
    checkout = install.parent / "sources" / "sample-app"
    require((checkout / ".git").is_dir(), "prepare the committed sample-app fixture in tests/smoke.md")
    revision = subprocess.check_output(["git", "-C", str(checkout), "rev-parse", "--verify", "HEAD"],
                                       text=True, timeout=10).strip()
    smoke = checkout / "smoke.sh"
    original_smoke = smoke.read_bytes()
    launcher = install / "dev.sh"
    shipped = {"dev.sh": "dev.sh", "helpers/dev-runner.py": "dev-runner.py",
               "helpers/run-in-tools.sh": "run-in-tools.sh"}
    bytes_before = {target: (install / target).read_bytes() for target in shipped}
    for target, source in shipped.items():
        equal(bytes_before[target], (ROOT / "scripts" / source).read_bytes(), f"installed bytes for {target}")
    guide = (install / "AGENTS.md").read_text()
    require("## Add a package test later" in guide and (install / "toolchain.md").is_file()
            and "toolchain.md#package-test" in guide, "generated guide has no installed package procedure")
    for verb in ("test-package-preflight", "test-package"):
        require(shlex.join([str(launcher), verb]) in guide, f"generated guide lacks absolute {verb} invocation")
    real_docker = shutil.which("docker")
    require(real_docker, "BLOCKED: Docker CLI unavailable")
    docker = [str(Path(real_docker).resolve()), "--host", engine["endpoint"]]
    port = 18765

    def host_answers():
        for _ in range(50):
            try:
                conn = HTTPConnection("127.0.0.1", port, timeout=5)
                conn.request("GET", "/")
                answer = conn.getresponse()
                return (answer.status, answer.read()) == (200, b"")
            except OSError:
                time.sleep(0.1)
        return False

    def host_closed():
        for _ in range(50):
            try:
                HTTPConnection("127.0.0.1", port, timeout=5).connect()
            except OSError:
                return True
            time.sleep(0.1)
        return False

    with TemporaryDirectory(prefix="dev-package-smoke-") as directory:
        caller = Path(directory).resolve()
        log = caller / "docker.jsonl"
        wrapper = caller / "docker"
        wrapper.write_text(f"#!{sys.executable}\nfrom runpy import run_path\n"
                           f"run_path({str(Path(__file__).resolve())!r})['record_real_docker']"
                           f"({docker[0]!r}, {str(log)!r})\n")
        wrapper.chmod(0o755)
        env = os.environ | {"PATH": str(caller) + os.pathsep + os.environ.get("PATH", "")}

        def calls():
            recent = [json.loads(line)["argv"] for line in log.read_text().splitlines()] if log.exists() else []
            require(all(argv[:2] == ["--host", engine["endpoint"]]
                        or argv[:2] == ["--context", engine["context"]]
                        and argv[2:3] in (["build"], ["buildx"], ["compose"], ["info"])
                        or argv[:3] == ["context", "inspect", engine["context"]] for argv in recent),
                    "recorded real calls used an unexpected engine")
            return recent

        def invoke(verb):
            log.unlink(missing_ok=True)
            result = subprocess.run([launcher, verb], env=env, cwd=caller,
                                    capture_output=True, text=True, timeout=600)
            calls()
            return result

        def engine_query(*args):
            return subprocess.check_output([*docker, *args], cwd=caller, text=True, timeout=20).strip()

        def run_id(text):
            project, = set(re.findall(r"dev\.sh: run (dev-(?:package|[a-f0-9]{24}-test)-[a-f0-9]{32})", text))
            return project

        def resources(project, kind, service=None):
            filters = ["--filter", f"label=com.docker.compose.project={project}"]
            if service:
                filters += ["--filter", f"label=com.docker.compose.service={service}"]
            return engine_query(*kind, *filters, "--quiet")

        def verify_clean(project):
            for kind in (("ps", "--all"), ("network", "ls"), ("volume", "ls"), ("image", "ls")):
                equal(resources(project, kind), "", f"run-owned {kind[0]} resources after teardown")

        def verify_package_routes(project):
            for verb in ("build", "up"):
                argv, = [argv for argv in calls() if argv[2:3] == ["compose"] and verb in argv
                         and option(argv, "-p") == project]
                manifest = Path(option(argv, "-f"))
                require(manifest.name == "compose.yaml" and manifest.parent != checkout,
                        f"package {verb} did not use the archived original manifest")
                equal(option(argv, "--builder"), None, f"package {verb} builder")
                if verb == "build":
                    require("--context" in argv, "package build must select the bound context")
                equal(argv[:2], ["--context", engine["context"]] if verb == "build"
                      else ["--host", engine["endpoint"]], f"package {verb} engine prefix")

        status(invoke("preflight"), 0, "bound starter preflight")
        result = invoke("test-package-preflight")
        status(result, 2, "starter package preflight")
        require("package test not configured" in result.stderr and not calls(),
                "starter package preflight touched Docker before late activation")
        result = invoke("test-package")
        status(result, 2, "starter package run")
        require("package test not configured" in result.stderr and not calls(),
                "starter package run touched Docker before late activation")
        config["checkouts"]["app"] = {"host_path": str(checkout), "mount": "/workspace"}
        spec = {"checkout": "app", "revision": "0" * len(revision), "compose": "compose.yaml",
                "smoke_argv": ["smoke.sh"], "timeout_seconds": 30, "test_env_file": "test.env"}
        config["package_test"] = spec
        sentinel = "dev-package-sentinel-" + uuid4().hex
        sentinel_live = False
        try:
            write_json(path, config)
            invalid = invoke("test-package-preflight")
            status(invalid, 2, "nonexistent candidate")
            require("package_test.revision" in invalid.stderr and not calls(), "missing revision reached Docker")
            spec["revision"] = revision
            write_json(path, config)
            preflight = invoke("test-package-preflight")
            if preflight.returncode and "package test infrastructure:" in preflight.stderr:
                raise OSError(f"BLOCKED: package preflight failed: {preflight.stderr.strip()}")
            status(preflight, 0, "real package preflight")
            require(not any(argv[2:3] == ["build"] or argv[2:3] == ["compose"]
                            and {"build", "up", "run", "down"}.intersection(argv) for argv in calls()),
                    "package preflight mutated Docker")
            engine_query("volume", "create", "--label", "dev-environment.smoke=sentinel", sentinel)
            sentinel_live = True
            baseline = engine_query("volume", "inspect", sentinel)
            smoke.write_text("#!/bin/sh\nexit 99\n")
            passed = invoke("test-package")
            status(passed, 0, "archive smoke despite dirty worktree")
            project = run_id(passed.stderr)
            verify_package_routes(project)
            verify_clean(project)
            spec["smoke_argv"] = ["smoke.sh", "fail"]
            write_json(path, config)
            failed = invoke("test-package")
            status(failed, 23, "fixed package smoke failure")
            verify_clean(run_id(failed.stderr))
            spec["smoke_argv"] = ["smoke.sh", "hold"]
            write_json(path, config)
            output = caller / "signal.log"
            log.unlink(missing_ok=True)
            with output.open("wb") as stream:
                child = subprocess.Popen([launcher, "test-package"], cwd=caller, env=env,
                                         stdout=stream, stderr=subprocess.STDOUT)
                try:
                    deadline = time.monotonic() + 240
                    while "SMOKE_CLIENT_READY" not in output.read_text() and child.poll() is None:
                        require(time.monotonic() < deadline, "timed out waiting for the archived smoke client")
                        time.sleep(0.1)
                    observed = output.read_text()
                    require("SMOKE_CLIENT_READY" in observed and child.poll() is None, observed)
                    project = run_id(observed)
                    container, = resources(project, ("ps",), "frontend").splitlines()
                    binding = {"8000/tcp": [{"HostIp": "127.0.0.1", "HostPort": str(port)}]}
                    declared = json.loads(engine_query("inspect", "--format",
                                                       "{{json .HostConfig.PortBindings}}", container))
                    equal(declared, binding, "declared host binding on the package container")
                    effective = json.loads(engine_query("inspect", "--format",
                                                        "{{json .NetworkSettings.Ports}}", container))
                    equal({key: value for key, value in effective.items() if value}, binding,
                          "effective host binding on the package container")
                    require(host_answers(), "declared host port does not answer during the run")
                    child.send_signal(signal.SIGTERM)
                    equal(child.wait(timeout=90), 143, "package SIGTERM exit")
                finally:
                    if child.poll() is None:
                        child.terminate()
                        child.wait(timeout=90)
            verify_clean(project)
            equal(engine_query("volume", "inspect", sentinel), baseline, "unrelated engine sentinel")
            require(host_closed(), "declared host port still bound after teardown")

            # Register the same checkout for one native test with a declared service.
            config["commands"]["test"] = [{"checkout": "app", "workdir": ".",
                                           "argv": ["/bin/sh", "-ec",
                                                    'test "$(wget -qO- http://dependency:8080/)" = synthetic']}]
            config["test_services"] = {"test": {"services": ["dependency"], "readiness_timeout_seconds": 20}}
            write_json(path, config)
            model = json.loads(original_compose)
            model["services"]["tools"]["volumes"].append(bind(checkout, "/workspace"))
            model["services"]["dependency"] = {
                "image": "busybox:1.37",
                "command": ["/bin/sh", "-ec", "mkdir -p /www; echo synthetic > /www/index.html; exec httpd -f -p 8080 -h /www"],
                "healthcheck": {"test": ["CMD", "wget", "-qO-", "http://127.0.0.1:8080/"],
                                "interval": "1s", "timeout": "1s", "retries": 10},
            }
            write_json(compose, model)
            dependencies = invoke("test")
            status(dependencies, 0, "native test with one disposable dependency")
            verify_clean(run_id(dependencies.stderr))
            equal(engine_query("volume", "inspect", sentinel), baseline, "sentinel after native test")
        finally:
            path.write_bytes(original_config)
            compose.write_bytes(original_compose)
            smoke.write_bytes(original_smoke)
            if sentinel_live:
                status(invoke("preflight"), 0, "bound preflight before removing synthetic sentinel")
                engine_query("volume", "rm", sentinel)
        equal({target: (install / target).read_bytes() for target in shipped}, bytes_before,
              "installed launcher bytes after late activation")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_mutually_exclusive_group(required=True)
    modes.add_argument("--contract", action="store_true", help="use only the Docker recording fixture")
    modes.add_argument("--docker", action="store_true", help="run the native workflow on a real synthetic install")
    modes.add_argument("--update", action="store_true", help="run real successful and failing candidate builds")
    modes.add_argument("--package", action="store_true", help="run the private archived package fixture")
    parser.add_argument("--install", type=Path, help="canonical absolute path to the synthetic dev/ install")
    args = parser.parse_args()
    if args.contract == (args.install is not None):
        parser.error("--install is required for real modes and forbidden with --contract")
    try:
        if args.contract:
            contract()
        elif args.package:
            package_smoke(args.install)
        else:
            real_smoke(args.install, refresh=args.update)
    except (AssertionError, OSError, ValueError, KeyError, subprocess.SubprocessError) as error:
        message = str(error)
        print(message if message.startswith("BLOCKED:") else f"FAIL: {message}", file=sys.stderr)
        return 1
    name = 'contract' if args.contract else 'real package' if args.package else 'real update' if args.update else 'real Docker'
    print(f"PASS: dev-environment {name}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
