#!/usr/bin/env python3
"""Dispatch a trusted dev installation to its local Docker Engine."""

import fcntl
from contextlib import ExitStack
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shlex
import shutil
import signal
import socket
import stat
import struct
import subprocess
import sys
import tarfile
from tempfile import TemporaryDirectory
from uuid import uuid4


HELPERS = PurePosixPath("/opt/project-dev")
CACHE = PurePosixPath("/opt/project-cache")
SELECTOR = "{selector}"
SELECTED_COMMANDS = {"test-selected", "test-e2e-selected"}
BUILTINS = ("help", "preflight", "build", "check", "test", "start", "update",
            "test-package-preflight", "test-package")
BASE_COMMANDS = {"build", "check", "test"}
PACKAGE_COMMANDS = {"test-package", "test-package-preflight"}
ENGINE_FIELDS = {"context", "endpoint", "daemon_id", "rootless", "builder"}
DOCKER_OVERRIDES = {"DOCKER_HOST", "DOCKER_CONTEXT", "DOCKER_CONFIG", "DOCKER_CERT_PATH",
                    "DOCKER_TLS", "DOCKER_TLS_VERIFY", "BUILDX_CONFIG", "BUILDX_BUILDER",
                    "BUILDKIT_HOST", "DOCKER_BUILDKIT", "DOCKER_API_VERSION", "DOCKER_CUSTOM_HEADERS",
                    "BUILDX_BAKE_FILE", "BUILDX_BAKE_FILE_SEPARATOR"}
IMAGE_ID = re.compile(r"sha256:[0-9a-f]{64}")


class Invalid(ValueError):
    pass


def require(condition, message):
    if not condition:
        raise Invalid(message)


def valid_string(value):
    return isinstance(value, str) and "\0" not in value and not re.search(r"[\ud800-\udfff]", value)


def valid_name(value):
    return valid_string(value) and re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*", value)


def directory(value, label):
    require(valid_string(value), f"{label} must be a canonical absolute directory")
    path = Path(value)
    require(path.is_absolute() and str(path.resolve(strict=True)) == value and path.is_dir(),
            f"{label} must be a canonical absolute directory: {value}")
    return path


def overlaps(first, second):
    return first.is_relative_to(second) or second.is_relative_to(first)


def installed_file(install, relative):
    path = install / relative
    require(path.is_file() and path.resolve() == path, f"expected regular installed file: {path}")
    return path


def read_config(install, target):
    config = json.loads(installed_file(install, "dev.json").read_text(encoding="utf-8"))
    require(isinstance(config, dict), "dev.json must be an object")
    checkouts = config.get("checkouts")
    require(isinstance(checkouts, dict), "checkouts must be an object")
    directory(str(install / "helpers"), "helpers")
    cache = directory(config.get("cache_dir"), "cache_dir")
    require(os.access(cache, os.W_OK | os.X_OK), f"cache_dir is not writable: {cache}")
    require(cache != install.parent and cache.is_relative_to(install.parent)
            and not overlaps(cache, install) and not overlaps(cache, target),
            "cache_dir must be project-local and outside dev/")
    mounts = {HELPERS: (target / "helpers", True), CACHE: (cache, False)}
    checkout_paths = {}
    for name, item in checkouts.items():
        require(valid_name(name) and isinstance(item, dict), f"invalid checkout: {name!r}")
        host = directory(item.get("host_path"), f"checkout {name} host_path")
        value = item.get("mount")
        require(valid_string(value) and value.startswith("/") and not value.startswith("//"),
                f"checkout {name} mount must be absolute")
        mount = PurePosixPath(value)
        require(mount != PurePosixPath("/") and str(mount) == value and ".." not in mount.parts,
                f"checkout {name} mount must be canonical: {value}")
        require(not any(overlaps(mount, target) for target in mounts),
                f"overlapping container mount: {value}")
        require(not overlaps(host, install) and not overlaps(host, target) and not overlaps(host, cache),
                f"overlapping host mount: {host}")
        mounts[mount] = (host, False)
        checkout_paths[name] = (host, mount)
    if len(checkouts) == 1:
        require(PurePosixPath("/workspace") in mounts, "a single checkout must mount at /workspace")

    services = config.get("services")
    require(isinstance(services, list) and all(valid_name(name) and name != "tools" for name in services)
            and len(set(services)) == len(services), "services must list distinct development service names")
    commands = config.get("commands")
    require(isinstance(commands, dict), "commands must be an object")
    dispatch = {}
    for verb, steps in commands.items():
        require(valid_name(verb) and (verb not in BUILTINS or verb in BASE_COMMANDS)
                and isinstance(steps, list) and steps,
                f"invalid command mapping: {verb!r}")
        dispatch[verb] = []
        selector_count = 0
        for index, step in enumerate(steps, 1):
            label = f"commands.{verb} step {index}"
            require(isinstance(step, dict), f"{label} must be an object")
            name, relative, argv = (step.get(key) for key in ("checkout", "workdir", "argv"))
            require(isinstance(name, str) and name in checkout_paths, f"{label}: unknown checkout")
            host, mount = checkout_paths[name]
            require(valid_string(relative) and relative and not Path(relative).is_absolute(),
                    f"{label}: workdir must be relative")
            workdir = (host / relative).resolve(strict=True)
            require(workdir.is_dir() and workdir.is_relative_to(host),
                    f"{label}: workdir must be a directory inside {host}")
            require(isinstance(argv, list) and argv and all(valid_string(arg) for arg in argv) and argv[0],
                    f"{label}: argv must be a string array with a nonempty executable")
            require(verb != "test-e2e-selected" or SELECTOR not in argv[0],
                    f"{label}: {SELECTOR} is not allowed in the executable")
            for arg in argv:
                count = arg.count(SELECTOR)
                require(not count or count == 1 and arg.endswith(SELECTOR),
                        f"{label}: {SELECTOR} must occur once at the end of an argument")
                selector_count += count
            dispatch[verb].append((str(mount / workdir.relative_to(host)), argv))
        expected = int(verb in SELECTED_COMMANDS)
        require(selector_count == expected, f"{verb}: expected {expected} {SELECTOR} token(s)")
    test_services = config.get("test_services", {})
    require(isinstance(test_services, dict), "test_services must be an object")
    for verb, spec in test_services.items():
        require(verb in dispatch and (verb == "test" or verb.startswith("test-")),
                f"test_services.{verb}: expected a configured test verb")
        require(isinstance(spec, dict) and set(spec) == {"services", "readiness_timeout_seconds"},
                f"test_services.{verb}: expected services and readiness_timeout_seconds")
        names, timeout = spec["services"], spec["readiness_timeout_seconds"]
        require(isinstance(names, list) and names and all(valid_name(name) and name != "tools" for name in names)
                and len(set(names)) == len(names), f"test_services.{verb}.services must list distinct dependencies")
        require(type(timeout) is int and 1 <= timeout <= 300,
                f"test_services.{verb}.readiness_timeout_seconds must be an integer from 1 to 300")
    return config, dispatch, services, mounts, checkout_paths, test_services


def output(argv, **kwargs):
    return subprocess.check_output(argv, text=True, **kwargs).strip()


def check_overrides():
    require(not (present := sorted(DOCKER_OVERRIDES & os.environ.keys())),
            f"unset Docker target overrides: {', '.join(present)}")


def socket_path(endpoint):
    require(valid_string(endpoint) and endpoint.startswith("unix:///") and not endpoint.startswith("unix:////"),
            f"engine.endpoint requires an absolute local Unix socket: {endpoint!r}")
    path = Path(endpoint.removeprefix("unix://")).resolve(strict=True)
    require(stat.S_ISSOCK(path.stat().st_mode), f"engine.endpoint is not a Unix socket: {path}")
    return path


def context_endpoint(context):
    require(valid_name(context), f"invalid engine.context: {context!r}")
    endpoint = output(["docker", "context", "inspect", context, "--format", "{{.Endpoints.docker.Host}}"],
                      timeout=15)
    return f"unix://{socket_path(endpoint)}"


def daemon_info(command, **kwargs):
    info = json.loads(output(command + ["info", "--format", "{{json .}}"], timeout=15, **kwargs))
    require(isinstance(info, dict) and valid_string(info.get("ID")) and info["ID"].strip(),
            "Docker daemon reported an empty ID")
    options = info.get("SecurityOptions") or []
    require(isinstance(options, list) and all(isinstance(item, str) for item in options),
            "Docker daemon reported invalid SecurityOptions")
    return info["ID"], any(item.split(",")[0] == "name=rootless" for item in options)


def peer_credentials(path):
    with socket.socket(socket.AF_UNIX) as connection:
        connection.settimeout(5)
        connection.connect(str(path))
        return struct.unpack("3i", connection.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))


class Engine:
    def __init__(self, value, *, resolved=None):
        check_overrides()
        require(isinstance(value, dict) and set(value) == ENGINE_FIELDS,
                "engine must specify context, endpoint, daemon_id, rootless and builder")
        self.context, self.endpoint, self.daemon_id, self.rootless, self.builder = (
            value[key] for key in ("context", "endpoint", "daemon_id", "rootless", "builder"))
        require(valid_name(self.context) and valid_name(self.builder)
                and valid_string(self.daemon_id) and self.daemon_id.strip() and type(self.rootless) is bool,
                "invalid engine context, builder, daemon_id or rootless value")
        endpoint = resolved if resolved is not None else context_endpoint(self.context)
        require(endpoint == self.endpoint,
                f"engine.context {self.context!r} resolved to {endpoint!r}, expected {self.endpoint!r}")
        self.socket = socket_path(self.endpoint)
        require(self.endpoint == f"unix://{self.socket}", "engine.endpoint must use its canonical socket path")
        self.command = ["docker", "--host", self.endpoint]
        self.inode = self.socket_identity()
        if self.rootless:
            pid, uid, _ = peer_credentials(self.socket)
            require(pid > 0 and uid == os.geteuid(), "rootless daemon must belong to the launcher account")
        self.verify()

    def socket_identity(self):
        require(socket_path(self.endpoint) == self.socket, "engine socket path changed")
        metadata = self.socket.stat()
        require(not self.rootless or metadata.st_uid == os.geteuid(),
                "rootless engine socket must belong to the launcher account")
        return metadata.st_dev, metadata.st_ino

    def verify(self, prefix=(), **kwargs):
        require(self.inode == self.socket_identity(), "engine socket identity changed")
        require(daemon_info([*prefix, *self.command], **kwargs) == (self.daemon_id, self.rootless),
                "engine daemon identity or rootless type changed")

    def check_owners(self, mounts):
        for path, read_only in mounts.values():
            require(not self.socket.is_relative_to(path), f"tools bind would expose the Docker socket: {path}")
            if self.rootless and not read_only:
                require(path.stat().st_uid == os.geteuid() and os.access(path, os.W_OK | os.X_OK),
                        f"rootless launcher account must own and be able to write {path}")

    def builder_env(self, path, env, *, credentials=True):
        # Buildx can resolve a node through the Context store even with --host.
        original = Path.home() / ".docker"
        config = original / "config.json"
        if credentials and config.is_file():
            saved = json.loads(config.read_text())
            saved.pop("currentContext", None)
            private_config = path / "config.json"
            private_config.write_text(json.dumps(saved))
            private_config.chmod(0o600)
        if (original / "cli-plugins").is_dir():
            (path / "cli-plugins").symlink_to(original / "cli-plugins")
        if self.context != "default":
            metadata = path / "contexts" / "meta" / hashlib.sha256(self.context.encode()).hexdigest()
            metadata.mkdir(parents=True)
            (metadata / "meta.json").write_text(json.dumps({
                "Name": self.context, "Endpoints": {"docker": {"Host": self.endpoint}},
            }))
        instance = original / "buildx" / "instances" / self.builder
        destination = path / "buildx" / "instances" / self.builder
        if instance.is_file():
            groups = json.loads(instance.read_text())
            nodes = groups.get("Nodes")
            require(groups.get("Name") == self.builder and groups.get("Driver") == "docker" and not groups.get("Dynamic")
                    and isinstance(nodes, list) and len(nodes) == 1
                    and nodes[0].get("Endpoint") in {self.context, self.endpoint}
                    and not any(nodes[0].get(key) for key in ("DriverOpts", "Files", "Flags")),
                    "expected an explicit single-node docker-driver builder on the bound endpoint")
            nodes[0]["Endpoint"] = self.endpoint
            destination.parent.mkdir(parents=True)
            destination.write_text(json.dumps(groups))
        else:
            require(self.builder == self.context, "engine.builder is not the selected context's builder")
        env = env | {"DOCKER_CONFIG": str(path)}
        self.check_builder(env)
        if not destination.exists():
            # Buildx build requires its active Context to match for virtual builders.
            # Use the verified node as an explicit private instance with a literal socket.
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_text(json.dumps({
                "Name": self.builder, "Driver": "docker",
                "Nodes": [{"Name": self.builder, "Endpoint": self.endpoint}],
            }))
        return env

    def check_builder(self, env):
        result = output(self.command + ["buildx", "inspect", self.builder], env=env, timeout=30)
        sections = re.split(r"^Nodes:[ \t]*$", result, flags=re.M)
        fields = re.compile(r"^(Name|Driver|Endpoint):[ \t]*(.*?)[ \t]*$", re.M)
        require(len(sections) == 2 and not re.search(r"^Error:", result, flags=re.M)
                and fields.findall(sections[0]) == [("Name", self.builder), ("Driver", "docker")]
                and len(nodes := fields.findall(sections[1])) == 2 and nodes[0][0] == "Name"
                and nodes[1][0] == "Endpoint" and nodes[1][1] in {self.context, self.endpoint},
                "expected an explicit single-node docker-driver builder on the bound endpoint")


def validate_compose(compose, env, mounts, start, *, resolve_env=True):
    flags = [] if resolve_env else ["--no-env-resolution"]
    config = json.loads(output(compose + ["config", "--format", "json", *flags], env=env, timeout=30))
    services = config["services"]
    tools = services.get("tools", {})
    require(tools.get("image") == env["DEV_TOOLS_IMAGE"] and tools.get("user") == env["DEV_TOOLS_USER"],
            "Compose tools must use DEV_TOOLS_IMAGE and DEV_TOOLS_USER")
    require(tools.get("environment", {}).get("HOME") == str(CACHE), f"Compose tools HOME must be {CACHE}")
    unsafe = ("build", "container_name", "entrypoint", "privileged", "ports", "volumes_from", "use_api_socket",
              "devices", "device_cgroup_rules", "cap_add", "network_mode", "ipc", "pid", "links")
    require(not any(tools.get(key) for key in unsafe), "Compose tools contains unsupported runtime options")
    volumes = tools.get("volumes", [])
    require(len(volumes) == len(mounts), "Compose tools must bind exactly the configured directories")
    expected = {str(target): (str(source), read_only) for target, (source, read_only) in mounts.items()}
    for volume in volumes:
        target = volume.get("target")
        require(volume.get("type") == "bind" and volume.get("bind", {}).get("create_host_path", False) is False
                and expected.pop(target, None) == (volume.get("source"), volume.get("read_only", False)),
                f"Compose tools bind differs from dev.json or enables host-path creation: {target}")
    if start:
        pending = list(start)
        seen = set()
        while pending:
            name = pending.pop()
            if name in seen:
                continue
            require(name != "tools" and name in services, f"invalid development service dependency: {name}")
            service = services[name]
            require(not service.get("container_name"), f"{name}: use the Compose project-scoped container name")
            deps = service.get("depends_on", {})
            for field in ("network_mode", "ipc", "pid"):
                mode = service.get(field, "")
                require(not mode.startswith("container:"), f"{name}: {field} references an external container")
                if mode.startswith("service:"):
                    target = mode.removeprefix("service:")
                    require(target in deps, f"{name}: declare {target} in depends_on")
            for field in ("links", "volumes_from"):
                for entry in service.get(field, []):
                    require(entry.split(":")[0] in deps, f"{name}: declare {entry} in depends_on")
            pending.extend(deps)
            seen.add(name)
    return config


def validate_isolated(model, project, names, *, package, root=None):
    require(model.get("name", project) == project, "isolated Compose project name differs")
    require(set(model) <= {"name", "services", "networks", "volumes", "version"},
            "isolated Compose model contains unsupported resources or extensions")
    require(set(model.get("networks", {})) <= {"default"}, "isolated runs require a project default network")
    for kind, driver in (("networks", "bridge"), ("volumes", "local")):
        for key, resource in model.get(kind, {}).items():
            require(set(resource) <= {"name", "driver", "external"} and not resource.get("external")
                    and resource.get("name", f"{project}_{key}") == f"{project}_{key}"
                    and resource.get("driver", driver) == driver,
                    f"{kind}.{key} must be a run-owned local resource")
    ordinary = {"image", "command", "entrypoint", "environment", "healthcheck", "working_dir",
                "user", "volumes", "networks", "depends_on", "expose", "init", "read_only",
                "stop_grace_period", "stop_signal", "pull_policy", "platform"}
    for name in names:
        service = model["services"][name]
        fields = ordinary | ({"build", "ports"} if package else set())
        require(set(service) <= fields, f"{name}: unsupported isolated runtime fields: {sorted(set(service) - fields)}")
        require(set(service.get("depends_on", {})) <= set(names),
                f"{name}: all dependencies must be explicitly declared for this run")
        networks = service.get("networks", {})
        require(set(networks) <= {"default"} and not any(networks.values()),
                f"{name}: unsupported isolated network configuration")
        require(all(isinstance(value, str) for value in service.get("environment", {}).values()),
                f"{name}: isolated environment must have explicit synthetic values")
        require(service.get("pull_policy", "never") == "never",
                f"{name}: isolated runs use locally available image inputs")
        require(not service.get("image") or not service.get("build"),
                f"{name}: omit image when building a run-owned image")
        if image := service.get("image"):
            require(re.fullmatch(r"[a-z0-9][a-zA-Z0-9_./:@-]*", image)
                    and not re.fullmatch(r"(sha256:)?[0-9a-f]{12,64}", image),
                    f"{name}: use a named local image input")
        if build := service.get("build"):
            require(set(build) <= {"context", "dockerfile", "args"},
                    f"{name}: unsupported isolated build inputs")
            context = Path(build["context"]).resolve(strict=True)
            require(context.is_dir() and context.is_relative_to(root),
                    f"{name}: build.context must be inside the archived candidate")
            dockerfile = (context / build.get("dockerfile", "Dockerfile")).resolve(strict=True)
            require(dockerfile.is_file() and dockerfile.is_relative_to(root),
                    f"{name}: build.dockerfile must be inside the archived candidate")
            require(all(isinstance(value, str) for value in build.get("args", {}).values()),
                    f"{name}: build.args must be explicit")
        for volume in service.get("volumes", []):
            require(volume.get("type") == "volume" and volume.get("source") in model.get("volumes", {})
                    and not set(volume) - {"type", "source", "target", "read_only", "volume"}
                    and not volume.get("volume"),
                    f"{name}: isolated runs support only run-owned named volumes")
        for port in service.get("ports", []):
            require(port.get("host_ip", "0.0.0.0") in {"0.0.0.0", "127.0.0.1"}
                    and port.get("protocol", "tcp") == "tcp"
                    and port.get("mode", "ingress") in {"host", "ingress"}
                    and str(port.get("published", "")).isdigit()
                    and 1 <= int(port["published"]) <= 65535
                    and type(port.get("target")) is int and 1 <= port["target"] <= 65535
                    and not set(port) - {"name", "target", "published", "host_ip", "protocol", "mode", "app_protocol"},
                    f"{name}: use a fixed TCP binding on IPv4 wildcard or loopback inside the private namespace")
    if not package:
        tools = model["services"]["tools"]
        allowed = {"image", "user", "entrypoint", "environment", "volumes", "networks"}
        require(set(tools) <= allowed and set(tools.get("networks", {})) <= {"default"}
                and not any(tools.get("networks", {}).values()),
                "isolated tools must use the run default network and approved binds")


def test_model(config, names):
    services = {name: config["services"][name] for name in ("tools", *names)}
    volumes = {volume.get("source") for name in names for volume in services[name].get("volumes", [])
               if volume.get("type") == "volume"}
    return {
        "name": config["name"],
        "services": services,
        "networks": {key: value for key, value in config.get("networks", {}).items() if key == "default"},
        "volumes": {key: value for key, value in config.get("volumes", {}).items() if key in volumes},
    }


def compose_literals(value):
    if isinstance(value, dict):
        return {key: compose_literals(item) for key, item in value.items()}
    if isinstance(value, list):
        return [compose_literals(item) for item in value]
    return value.replace("$", "$$") if isinstance(value, str) else value


def inspect_image(engine, ref, *, missing_ok=False):
    args = engine.command + ["image", "inspect", "--format", "{{.Id}}", ref]
    result = subprocess.run(args, text=True, capture_output=True)
    if result.returncode == 0:
        image = result.stdout.strip()
        require(IMAGE_ID.fullmatch(image), f"invalid Docker image ID for {ref}: {image!r}")
        return image
    missing = {f"No such image: {ref}", f"Error response from daemon: No such image: {ref}",
               f"Error: No such image: {ref}"}
    if missing_ok and result.returncode == 1 and result.stderr.strip() in missing:
        inventory = output(engine.command + ["image", "ls", "--filter", f"reference={ref}",
                                     "--format", "{{.Repository}}:{{.Tag}}"])
        if not inventory:
            return None
    raise Invalid(f"image inspection failed for {ref}: {result.stderr.strip()}")


def build_image(engine, dockerfile, tag, refresh, lock):
    with TemporaryDirectory(prefix="dev-tools-build-") as temp, TemporaryDirectory(prefix="dev-builder-") as builder:
        context = Path(temp)
        env = engine.builder_env(Path(builder), os.environ)
        (context / "Dockerfile").write_bytes(dockerfile)
        (context / "Dockerfile.dockerignore").write_text("**\n")
        args = engine.command + ["build", "--builder", engine.builder, "--tag", tag]
        if refresh:
            args += ["--pull", "--no-cache"]
        engine.verify()
        subprocess.run(args + [str(context)], check=True, pass_fds=(lock,), env=env)
    return inspect_image(engine, tag)


def acquire_image(engine, install, project, refresh):
    # Lock the canonical directory inode, independent of checkout and cache configuration.
    lock = os.open(install, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX)
        dockerfile = installed_file(install, "Dockerfile").read_bytes()
        active = f"{project}-tools:{hashlib.sha256(dockerfile).hexdigest()}"
        image = inspect_image(engine, active, missing_ok=True)
        if refresh:
            candidate = f"{project}-tools:candidate-{uuid4().hex}"
            image = build_image(engine, dockerfile, candidate, True, lock)
            engine.verify()
            subprocess.run(engine.command + ["image", "tag", image, active], check=True, pass_fds=(lock,))
        elif image is None:
            image = build_image(engine, dockerfile, active, False, lock)
        return image
    finally:
        os.close(lock)


def exit_status(status):
    return status if status >= 0 else 128 - status


class RunInterrupted(BaseException):
    def __init__(self, number):
        self.status = 128 + number


def interrupt(number, frame):
    raise RunInterrupted(number)


def run_process(argv, *, timeout=None, **kwargs):
    with subprocess.Popen(argv, start_new_session=True, **kwargs) as child:
        try:
            return exit_status(child.wait(timeout=timeout))
        except (RunInterrupted, subprocess.TimeoutExpired) as error:
            try:
                # The CLI (or smoke client) can have children in the same process group.
                os.killpg(child.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            child.wait()
            if isinstance(error, subprocess.TimeoutExpired):
                print(f"{argv[0]} timed out after {timeout} seconds", file=sys.stderr)
                return 124
            raise


def scoped_run(run_id, verify, workload, teardown):
    print(f"dev.sh: run {run_id}", file=sys.stderr, flush=True)
    handlers = {sig: signal.signal(sig, interrupt) for sig in (signal.SIGINT, signal.SIGTERM)}
    status, cleanup_status = 2, 0
    try:
        try:
            status = workload()
        except RunInterrupted as error:
            status = error.status
        except subprocess.CalledProcessError as error:
            status = exit_status(error.returncode)
            print(f"dev.sh: {error}", file=sys.stderr)
        finally:
            for sig in handlers:
                signal.signal(sig, signal.SIG_IGN)
            try:
                verify()
            except (ValueError, OSError, subprocess.SubprocessError) as error:
                print(f"dev.sh: run {run_id}: cleanup unverified: {error}", file=sys.stderr)
                cleanup_status = 2
            else:
                try:
                    cleanup_status = teardown()
                except (ValueError, OSError, subprocess.SubprocessError) as error:
                    print(f"dev.sh: run {run_id}: {error}", file=sys.stderr)
                    cleanup_status = 2
                if cleanup_status:
                    print(f"dev.sh: run {run_id}: cleanup failed (exit {cleanup_status})", file=sys.stderr)
                else:
                    print(f"dev.sh: run {run_id}: cleanup complete", file=sys.stderr)
    finally:
        for sig, previous in handlers.items():
            signal.signal(sig, previous)
    if cleanup_status:
        outcome = f"failed (exit {status})" if status else "succeeded"
        print(f"dev.sh: run {run_id}: workload {outcome}", file=sys.stderr)
    return status or (2 if cleanup_status else 0)


def compose_command(engine, project, manifest, env_file="/dev/null", *, project_dir=None):
    argv = engine.command + ["compose", "--env-file", str(env_file), "-p", project]
    if project_dir:
        argv += ["--project-directory", str(project_dir)]
    return argv + ["-f", str(manifest)]


def compose_env():
    return {key: value for key, value in os.environ.items() if not key.startswith("COMPOSE_")}


def socket_peer(path, executable):
    pid, uid, _ = peer_credentials(path)
    process = Path(f"/proc/{pid}")
    require(pid > 0 and uid == os.geteuid() and Path(os.readlink(process / "exe")).name == executable,
            f"{path}: expected a live {executable} owned by the launcher account")
    return process


def process_ancestors(process):
    ancestors = set()
    while process.name not in {"0", "1"}:
        status = (process / "status").read_text().splitlines()
        pid, = (line.split()[1] for line in status if line.startswith("PPid:"))
        require(pid.isdecimal() and pid not in ancestors, "could not verify process ancestry")
        ancestors.add(pid)
        process = Path("/proc") / pid
    return ancestors


def private_namespace(engine, stack):
    require(engine.rootless, "package test requires the bound private rootless engine")
    state = engine.socket.parent / "rootlesskit"
    api = state / "api.sock"
    require(api.resolve() == api and state.stat().st_uid == os.geteuid()
            and state.stat().st_mode & 0o077 == 0,
            f"package test requires private RootlessKit state at {state}")
    parent = socket_peer(api, "rootlesskit")
    flags = (parent / "cmdline").read_bytes().decode().split("\0")[1:]
    expected = {"--state-dir": str(state), "--net": "slirp4netns",
                "--port-driver": "none", "--disable-host-loopback": None}
    for key, value in expected.items():
        matches = [(index, arg) for index, arg in enumerate(flags) if arg == key or arg.startswith(key + "=")]
        require(len(matches) == 1, f"package test requires one RootlessKit {key} flag")
        index, arg = matches[0]
        effective = arg.partition("=")[2] if "=" in arg else next(iter(flags[index + 1:]), None)
        require(arg == key if value is None else value == effective, f"package test requires RootlessKit {key} readback")
    require(not any(arg.startswith(("-p", "--publish", "--detach-netns")) for arg in flags),
            "package test requires RootlessKit without parent port publishing or detached network")
    info = json.loads(output(["rootlessctl", "--socket", str(api), "info", "--json"], timeout=10))
    require(info.get("stateDir") == str(state) and info.get("networkDriver", {}).get("driver") == "slirp4netns"
            and (info.get("portDriver") or {}).get("driver") in {None, "none"},
            "package test could not verify the private RootlessKit API capability")
    pid = info["childPID"]
    require(type(pid) is int and pid > 0 and (state / "child_pid").read_text().strip() == str(pid),
            "RootlessKit child PID readback disagrees")
    child = Path(f"/proc/{pid}")
    daemon = socket_peer(engine.socket, "dockerd")
    require(daemon == child or child.name in process_ancestors(daemon),
            "bound dockerd is outside the verified RootlessKit process tree")
    require(parent.name in process_ancestors(child), "RootlessKit API PID is outside its parent process tree")
    fds = []
    prefix = ["nsenter", "--no-fork"]
    for name in ("user", "net"):
        fd = os.open(child / "ns" / name, os.O_RDONLY)
        stack.callback(os.close, fd)
        fds.append(fd)
        ns = os.fstat(fd)
        identity = ns.st_dev, ns.st_ino
        physical = (Path("/proc/self/ns") / name).stat()
        bound = (daemon / "ns" / name).stat()
        require(identity != (physical.st_dev, physical.st_ino) and identity == (bound.st_dev, bound.st_ino),
                f"bound dockerd is outside the verified private {name} namespace")
        prefix.append(f"--{name}=/proc/self/fd/{fd}")
    engine.verify(prefix, pass_fds=fds)
    return prefix, fds


def package_settings(spec, checkouts):
    fields = {"checkout", "revision", "compose", "smoke_argv", "timeout_seconds"}
    require(isinstance(spec, dict) and fields <= spec.keys() <= fields | {"test_env_file"},
            "package_test requires checkout, revision, compose, smoke_argv and timeout_seconds")
    key = spec["checkout"]
    require(valid_string(key) and key in checkouts,
            f"package_test.checkout {key!r}: choose a key in dev.json checkouts "
            f"({', '.join(sorted(checkouts)) or 'none; register the Git root first'})")
    checkout = checkouts[key][0]
    require(checkout.stat().st_uid == os.geteuid(), f"package_test.checkout must belong to the launcher: {checkout}")
    git_env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    git = ["git", "--no-replace-objects", "-C", str(checkout)]
    lookup = shlex.join(git + ["rev-parse", "--verify", "HEAD"])
    revise = f"package_test.revision {spec['revision']!r}: select a full commit ID using `{lookup}`"
    toplevel = subprocess.run(git + ["rev-parse", "--show-toplevel"], env=git_env, capture_output=True, text=True)
    require(toplevel.returncode == 0 and toplevel.stdout.strip() == str(checkout),
            f"package_test.checkout {key!r}: set host_path to the root reported by "
            f"`{shlex.join(git + ['rev-parse', '--show-toplevel'])}`")
    revision = spec["revision"]
    require(valid_string(revision) and re.fullmatch(r"[a-f0-9]{40}|[a-f0-9]{64}", revision), revise)
    result = subprocess.run(git + ["rev-parse", "--verify", f"{revision}^{{commit}}"],
                            env=git_env, capture_output=True, text=True)
    require(result.returncode == 0 and result.stdout.strip() == revision, revise)
    argv = spec["smoke_argv"]
    require(isinstance(argv, list) and argv and all(valid_string(part) for part in argv),
            "package_test.smoke_argv must specify an executable candidate-relative script and literal arguments")
    require(type(spec["timeout_seconds"]) is int and 1 <= spec["timeout_seconds"] <= 900,
            "package_test.timeout_seconds must be an integer from 1 to 900")
    return git, git_env


def path_parts(value):
    require(valid_string(value) and value, f"invalid relative path: {value!r}")
    path = PurePosixPath(value)
    require(not path.is_absolute() and ".." not in path.parts and path.parts and str(path) == value,
            f"invalid relative path: {value!r}")
    return path


def materialize(root, git, env, revision):
    tar_path = root.parent / "candidate.tar"
    with tar_path.open("wb") as stream:
        subprocess.run(git + ["archive", "--format=tar", revision], env=env, stdout=stream, check=True)
    with tarfile.open(tar_path, "r:") as archive:
        seen = set()
        for member in archive:
            relative = path_parts(member.name)
            require(relative not in seen and (member.isdir() or member.isreg()),
                    f"archive contains a duplicate or unsupported path: {member.name!r}")
            seen.add(relative)
            target = root / relative
            if member.isdir():
                target.mkdir(parents=True, exist_ok=True)
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                with archive.extractfile(member) as source, target.open("xb") as dest:
                    shutil.copyfileobj(source, dest)
                target.chmod(0o755 if member.mode & 0o100 else 0o644)


def candidate_file(root, field, value, git, revision):
    lookup = shlex.join(git + ["ls-tree", "-r", "--name-only", revision])
    try:
        path = root / path_parts(value)
        if path.is_file() and path.resolve() == path:
            return path
    except Invalid:
        pass
    raise Invalid(f"package_test.{field} {value!r}: choose a candidate-relative file from `{lookup}`")


def script_environment(script, env_file):
    path = "/usr/local/bin:/usr/bin:/bin"
    with script.open("rb") as stream:
        shebang = stream.readline(257)
    require(os.access(script, os.X_OK) and shebang.startswith(b"#!") and len(shebang) <= 256
            and b"\r" not in shebang and b"\0" not in shebang
            and shebang.endswith(b"\n"), f"smoke_argv[0] needs a committed executable script with a shebang: {script.name}")
    parts = shebang[2:].decode().split()
    require(parts and Path(parts[0]).is_absolute() and shutil.which(parts[0]),
            f"smoke interpreter unavailable: {shebang!r}")
    if parts[0] in {"/usr/bin/env", "/bin/env"}:
        require(len(parts) == 2 and valid_name(parts[1]) and shutil.which(parts[1], path=path),
                f"smoke interpreter unavailable or unsupported env shebang: {shebang!r}")
    else:
        require(len(parts) <= 2, f"unsupported smoke shebang: {shebang!r}")
    env = {"PATH": path, "LANG": "C", "LC_ALL": "C"}
    if env_file:
        for line in env_file.read_text().splitlines():
            if not line or line.startswith("#"):
                continue
            setting = re.fullmatch(r"(TEST_[A-Z0-9_]+)=([a-zA-Z0-9_./:@+-]*)", line)
            require(setting and setting[1] not in env,
                    "package_test.test_env_file requires unique literal TEST_ keys (KEY=value)")
            env[setting[1]] = setting[2]
    return env


def validate_package_source(manifest, env):
    # Compose resolves includes and extends before emitting its normalized model.
    content = manifest.read_text()
    try:
        model = json.loads(content)
    except json.JSONDecodeError:
        try:
            import yaml
        except ImportError as error:
            raise Invalid("YAML package Compose requires installed PyYAML; JSON Compose also works") from error
        try:
            model = yaml.safe_load(content)
        except yaml.YAMLError as error:
            raise Invalid(f"invalid candidate Compose YAML: {error}") from error
    require(isinstance(model, dict) and isinstance(model.get("services"), dict)
            and set(model) <= {"version", "name", "services", "networks", "volumes"},
            "candidate Compose requires local services, with optional run-owned networks and volumes")
    forbidden = {"include", "extends", "env_file", "label_file", "secrets", "configs", "develop", "provider"}
    pending = [model]
    seen = set()
    while pending:
        item = pending.pop()
        if isinstance(item, (dict, list)):
            require(id(item) not in seen, "candidate Compose cannot use recursive or shared YAML aliases")
            seen.add(id(item))
            if isinstance(item, dict):
                require(not forbidden.intersection(item), "candidate Compose references unsupported external inputs")
                pending.extend(item.values())
            else:
                pending.extend(item)
        elif isinstance(item, str):
            references = re.findall(r"\$(?:\{)?([A-Za-z_][A-Za-z0-9_]*)", item.replace("$$", ""))
            require(all(key.startswith("TEST_") and key in env for key in references),
                    "candidate Compose interpolation may reference only explicit synthetic TEST_ settings")


def package_workflow(config, checkouts, verb):
    spec = config["package_test"]
    git, git_env = package_settings(spec, checkouts)
    revision = spec["revision"]
    with ExitStack() as stack:
        temp = Path(stack.enter_context(TemporaryDirectory(prefix="dev-package-"))).resolve()
        root = temp / "candidate"
        root.mkdir()
        materialize(root, git, git_env, revision)
        manifest = candidate_file(root, "compose", spec["compose"], git, revision)
        script = candidate_file(root, "smoke_argv[0]", spec["smoke_argv"][0], git, revision)
        env_file = candidate_file(root, "test_env_file", spec["test_env_file"], git, revision) \
            if "test_env_file" in spec else None
        smoke_env = script_environment(script, env_file)
        validate_package_source(manifest, smoke_env)
        try:
            for tool in ("rootlessctl", "nsenter", "setpriv"):
                require(shutil.which(tool), f"package test requires {tool}")
            engine = Engine(config.get("engine"))
            namespace, fds = private_namespace(engine, stack)
        except (ValueError, OSError, KeyError, subprocess.SubprocessError) as error:
            raise Invalid(f"package test infrastructure: {error}") from error
        run_id = "dev-package-" + uuid4().hex
        compose = compose_command(engine, run_id, manifest, env_file or "/dev/null")
        client = temp / "docker"
        client.mkdir(mode=0o700)
        plugins = Path.home() / ".docker" / "cli-plugins"
        if plugins.is_dir():
            (client / "cli-plugins").symlink_to(plugins)
        env = {"PATH": os.environ.get("PATH", os.defpath), "DOCKER_CONFIG": str(client)}
        model = json.loads(output(compose + ["config", "--no-env-resolution", "--format", "json"],
                                  env=env, timeout=30))
        names = list(model["services"])
        require(names, "candidate Compose must define at least one service")
        validate_isolated(model, run_id, names, package=True, root=root)
        build_env = None
        if any(service.get("build") for service in model["services"].values()):
            builder = temp / "builder"
            builder.mkdir(mode=0o700)
            build_env = engine.builder_env(builder, env, credentials=False)
        # Prove namespace entry and privilege drop without invoking candidate code.
        client_prefix = namespace + ["setpriv", "--bounding-set=-all", "--inh-caps=-all",
                                     "--ambient-caps=-all", "--no-new-privs", "--"]
        try:
            subprocess.run(client_prefix + ["/bin/true"], pass_fds=fds, check=True, timeout=10)
        except (OSError, subprocess.SubprocessError) as error:
            raise Invalid(f"package test infrastructure: cannot enter private namespace and drop capabilities: {error}") from error
        if verb == "test-package-preflight":
            print("Package test preflight passed")
            return 0

        # Teardown uses the admitted resource names, independent of changes by the candidate client.
        cleanup = temp / "cleanup.json"
        image_models = {name: {"build": "."} if service.get("build") else {"image": service["image"]}
                        for name, service in model["services"].items()}
        cleanup_model = {"services": image_models, "networks": model.get("networks", {}),
                         "volumes": model.get("volumes", {})}
        cleanup_bytes = json.dumps(cleanup_model)
        cleanup_command = compose_command(engine, run_id, cleanup)
        verify = lambda: engine.verify(namespace, pass_fds=fds)
        verify()

        def workload():
            if build_env is not None:
                status = run_process(compose + ["build", "--builder", engine.builder], env=build_env)
                if status:
                    return status
            status = run_process(compose + ["up", "-d", "--no-build", "--pull", "never",
                                            "--wait", "--wait-timeout", str(spec["timeout_seconds"])], env=env)
            if status:
                return status
            # Close the inherited namespace descriptors before exec of the candidate script.
            close_fds = "import os,sys\nfor fd in sys.argv[1:3]: os.close(int(fd))\nos.execv(sys.argv[3], sys.argv[3:])"
            return run_process(client_prefix + [sys.executable, "-I", "-B", "-c", close_fds,
                                                *map(str, fds), str(script), *spec["smoke_argv"][1:]],
                               env=smoke_env, cwd=root, pass_fds=fds, timeout=spec["timeout_seconds"])

        def teardown():
            cleanup.write_text(cleanup_bytes)
            return run_process(cleanup_command + ["down", "--volumes", "--remove-orphans",
                                                  "--rmi", "local", "--timeout", "10"], env=env, timeout=60)

        return scoped_run(run_id, verify, workload, teardown)


def native_steps(compose, env, steps, operands, call):
    for workdir, argv in steps:
        if operands:
            argv = [arg.replace(SELECTOR, operands[0]) for arg in argv]
            require(argv[0], "selector produced an empty executable")
        status = call(compose + ["run", "--rm", "--no-deps", "--pull", "never", "-T",
                                 "-w", workdir, "tools", "/bin/sh",
                                 str(HELPERS / "run-in-tools.sh"), *argv], env=env)
        if status:
            return exit_status(status)
    return 0


def main(install, args):
    verb, *operands = args or ["help"]
    target = install
    if verb == "preflight" and (stage_target := os.environ.get("DEV_PREFLIGHT_TARGET")):
        target = Path(stage_target)
        require(target == install.parent / "dev" and target.resolve() == target,
                "DEV_PREFLIGHT_TARGET must identify the final project dev/ directory")
    config, dispatch, services, mounts, checkouts, test_services = read_config(install, target)
    verbs = [*BUILTINS, *(item for item in dispatch if item not in BUILTINS)]
    require(valid_name(verb), f"unsupported command: {verb}")
    selected = verb in SELECTED_COMMANDS
    require(len(operands) == int(selected) and all(operands),
            f"{verb} expects {'one nonempty selector' if selected else 'no arguments'}")
    require(verb != "test-e2e-selected" or not operands[0].startswith("-"),
            f"{verb} expects a selection, not an option")
    if verb == "help":
        print("Usage: dev.sh {" + "|".join(f"{item} SELECTOR" if item in SELECTED_COMMANDS else item
                                           for item in verbs) + "}")
        print("build/check/test and project workflows require commands; start requires services.")
        print("test-package and test-package-preflight require package_test.")
        return 0
    if verb in PACKAGE_COMMANDS:
        require("package_test" in config, "package test not configured")
        return package_workflow(config, checkouts, verb)
    if verb == "start":
        require(services, "start requires configured services")
    elif verb not in {"preflight", "update"}:
        require(verb in dispatch, f"{verb} is not configured in commands")
    for path in ("Dockerfile", "compose.yaml", "helpers/run-in-tools.sh"):
        installed_file(install, path)
    engine = Engine(config.get("engine"))
    engine.check_owners(mounts)
    project = "dev-" + hashlib.sha256(os.fsencode(target)).hexdigest()[:24]
    manifest = install / "compose.yaml"
    compose = compose_command(engine, project, manifest, project_dir=target if target != install else None)
    env = compose_env()
    # Compose config interpolates tools even when only a development service is requested.
    env.update(DEV_TOOLS_IMAGE=f"{project}-tools:config-only",
               DEV_TOOLS_USER="0:0" if engine.rootless else f"{os.getuid()}:{os.getgid()}")
    model = validate_compose(compose, env, mounts, services if verb in {"start", "preflight"} else [])
    for name, spec in test_services.items():
        require(all(item in model["services"] for item in spec["services"]),
                f"test_services.{name}.services must name services in the dev Compose model")
        model.setdefault("name", project)
        validate_isolated(test_model(model, spec["services"]), project, spec["services"], package=False)
    if verb == "preflight":
        print("Preflight passed")
        return 0
    if verb == "start":
        engine.verify()
        return exit_status(subprocess.call(compose + ["up", "-d", "--no-build", "--", *services], env=env))
    spec = test_services.get(verb)
    if spec:
        run_id = f"{project}-test-{uuid4().hex}"
        compose = compose_command(engine, run_id, manifest)
        isolated = validate_compose(compose, env, mounts, [], resolve_env=False)
        isolated.setdefault("name", run_id)
        isolated = test_model(isolated, spec["services"])
        validate_isolated(isolated, run_id, spec["services"], package=False)
    image = acquire_image(engine, install, project, verb == "update")
    if verb == "update":
        print(f"Active tools image: {image}")
        return 0
    env["DEV_TOOLS_IMAGE"] = image
    engine.verify()
    if not spec:
        return native_steps(compose, env, dispatch[verb], operands, subprocess.call)

    with TemporaryDirectory(prefix="dev-test-compose-") as directory:
        run_manifest = Path(directory) / "compose.json"
        isolated["services"]["tools"]["image"] = image
        run_manifest.write_text(json.dumps(compose_literals(isolated)))
        compose = compose_command(engine, run_id, run_manifest)

        def workload():
            wait = spec["readiness_timeout_seconds"]
            status = run_process(compose + ["up", "-d", "--no-build", "--pull", "never", "--wait", "--wait-timeout",
                                            str(wait), "--", *spec["services"]], env=env)
            return status or native_steps(compose, env, dispatch[verb], operands, run_process)

        return scoped_run(run_id, engine.verify, workload,
                          lambda: run_process(compose + ["down", "--volumes", "--remove-orphans", "--timeout", "10"],
                                              env=env, timeout=60))


if __name__ == "__main__":
    try:
        sys.exit(main(Path(sys.argv[1]).resolve(strict=True), sys.argv[2:]))
    except subprocess.CalledProcessError as error:
        print(f"dev.sh: {error}", file=sys.stderr)
        sys.exit(error.returncode if error.returncode > 0 else 128 - error.returncode)
    except (ValueError, OSError, KeyError, RuntimeError, TypeError, AttributeError,
            subprocess.TimeoutExpired, tarfile.TarError) as error:
        print(f"dev.sh: {error}", file=sys.stderr)
        sys.exit(2)
    except KeyboardInterrupt:
        sys.exit(130)
