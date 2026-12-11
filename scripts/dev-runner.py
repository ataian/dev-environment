#!/usr/bin/env python3
"""Dispatch a trusted dev installation using its configured Docker engine."""

import fcntl
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import subprocess
import sys
from tempfile import TemporaryDirectory
from uuid import uuid4


HELPERS = PurePosixPath("/opt/project-dev")
CACHE = PurePosixPath("/opt/project-cache")
SELECTOR = "{selector}"
SELECTED_COMMANDS = {"test-selected", "test-e2e-selected"}
BUILTINS = ("help", "preflight", "build", "check", "test", "start", "stop", "update")
BASE_COMMANDS = {"build", "check", "test"}
IMAGE_ID = re.compile(r"sha256:[0-9a-f]{64}")
ENGINE_FIELDS = {"context", "endpoint", "daemon_id", "rootless", "builder"}
ENGINE_OVERRIDES = {"DOCKER_CONTEXT", "DOCKER_HOST", "DOCKER_TLS", "DOCKER_TLS_VERIFY", "DOCKER_CERT_PATH",
                    "BUILDX_CONFIG", "BUILDX_BUILDER", "BUILDKIT_HOST", "DOCKER_BUILDKIT",
                    "DOCKER_API_VERSION"}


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
    selected_verbs = SELECTED_COMMANDS.copy()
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
        require(selector_count <= 1, f"{verb}: {SELECTOR} must occur once across its steps")
        require(verb not in SELECTED_COMMANDS or selector_count == 1,
                f"{verb}: expected one {SELECTOR} token")
        if selector_count:
            selected_verbs.add(verb)
    engine = engine_binding(config["engine"]) if "engine" in config else None
    return dispatch, selected_verbs, services, mounts, engine


def output(argv, **kwargs):
    return subprocess.check_output(argv, text=True, **kwargs).strip()


def engine_binding(value):
    require(isinstance(value, dict) and set(value) == ENGINE_FIELDS,
            "engine must specify context, endpoint, daemon_id, rootless and builder")
    require(valid_name(value["context"]) and valid_name(value["builder"])
            and valid_string(value["daemon_id"]) and value["daemon_id"].strip()
            and type(value["rootless"]) is bool, "invalid engine context, builder, daemon_id or rootless value")
    validate_endpoint(value["endpoint"])
    return value


def validate_endpoint(endpoint):
    require(valid_string(endpoint) and endpoint.startswith("unix:///"),
            "engine.endpoint must be a canonical absolute Unix socket")
    socket_path = endpoint.removeprefix("unix://")
    path = PurePosixPath(socket_path)
    require(str(path) == socket_path and path.anchor == "/" and len(path.parts) > 1 and ".." not in path.parts,
            "engine.endpoint must be a canonical absolute Unix socket")


def engine_client(context):
    require(valid_name(context), f"invalid engine.context: {context!r}")
    env = {key: value for key, value in os.environ.items() if key not in ENGINE_OVERRIDES}
    return ["docker", "--context", context], env


def context_endpoint(context, docker, env):
    return output(docker + ["context", "inspect", context, "--format", "{{.Endpoints.docker.Host}}"],
                  env=env, timeout=15)


def rootless_engine(options):
    require(isinstance(options, list) and all(isinstance(item, str) for item in options),
            "Docker daemon reported invalid SecurityOptions")
    return any(item.split(",")[0] == "name=rootless" for item in options)


def daemon_info(docker, env):
    info = json.loads(output(docker + ["info", "--format", "{{json .}}"], env=env, timeout=15))
    require(isinstance(info, dict) and valid_string(info.get("ID")) and info["ID"].strip(),
            "Docker daemon reported an empty ID")
    options = info.get("SecurityOptions")
    return info["ID"], rootless_engine([] if options is None else options)


def verify_engine(engine, docker, env):
    endpoint = context_endpoint(engine["context"], docker, env)
    require(endpoint == engine["endpoint"], f"engine.context resolved to {endpoint!r}, expected {engine['endpoint']!r}")
    daemon_id, rootless = daemon_info(docker, env)
    require(daemon_id == engine["daemon_id"], "engine daemon identity changed")
    require(rootless == engine["rootless"], "engine rootless type changed")
    result = output(docker + ["buildx", "inspect", engine["builder"]], env=env, timeout=30)
    sections = re.split(r"^Nodes:[ \t]*$", result, flags=re.M)
    fields = re.compile(r"^(Name|Driver|Endpoint):[ \t]*(.*?)[ \t]*$", re.M)
    require(len(sections) == 2 and not re.search(r"^Error:", result, flags=re.M)
            and fields.findall(sections[0]) == [("Name", engine["builder"]), ("Driver", "docker")]
            and len(nodes := fields.findall(sections[1])) == 2 and nodes[0][0] == "Name"
            and nodes[1][0] == "Endpoint" and nodes[1][1] in {engine["context"], engine["endpoint"]}
            and re.findall(r"^Status:[ \t]*(.*?)[ \t]*$", sections[1], re.M) == ["running"],
            "expected a single-node docker-driver builder on the bound endpoint")


def tools_user(docker, env, engine):
    if engine is None:
        options = json.loads(output(docker + ["info", "--format", "{{json .SecurityOptions}}"], env=env, timeout=15))
        rootless = any(item.split(",")[0] == "name=rootless" for item in options or [])
    else:
        verify_engine(engine, docker, env)
        rootless = engine["rootless"]
    return "0:0" if rootless else f"{os.getuid()}:{os.getgid()}"


def validate_compose(compose, env, mounts):
    config = json.loads(output(compose + ["config", "--format", "json"], env=env, timeout=30))
    tools = config.get("services", {}).get("tools")
    require(tools is not None, "Compose must define a tools service")
    volumes = tools.get("volumes", [])
    require(len(volumes) == len(mounts), "Compose tools must bind exactly the configured directories")
    expected = {str(target): (str(source), read_only) for target, (source, read_only) in mounts.items()}
    for volume in volumes:
        target = volume.get("target")
        require(volume.get("type") == "bind" and volume.get("bind", {}).get("create_host_path") is False
                and expected.pop(target, None) == (volume.get("source"), volume.get("read_only", False)),
                f"Compose tools bind differs from dev.json or enables host-path creation: {target}")


def inspect_image(docker, env, ref, *, missing_ok=False):
    args = docker + ["image", "inspect", "--format", "{{.Id}}", ref]
    result = subprocess.run(args, env=env, text=True, capture_output=True)
    if result.returncode == 0:
        image = result.stdout.strip()
        require(IMAGE_ID.fullmatch(image), f"invalid Docker image ID for {ref}: {image!r}")
        return image
    missing = {f"No such image: {ref}", f"Error response from daemon: No such image: {ref}",
               f"Error: No such image: {ref}"}
    if missing_ok and result.returncode == 1 and result.stderr.strip() in missing:
        return None
    raise Invalid(f"image inspection failed for {ref}: {result.stderr.strip()}")


def build_image(docker, env, builder, dockerfile, tag, refresh, lock):
    with TemporaryDirectory(prefix="dev-tools-build-") as temp:
        context = Path(temp)
        (context / "Dockerfile").write_bytes(dockerfile)
        (context / "Dockerfile.dockerignore").write_text("**\n")
        args = docker + ["build", "--tag", tag]
        if builder is not None:
            args += ["--builder", builder]
        if refresh:
            args += ["--pull", "--no-cache"]
        subprocess.run(args + [str(context)], check=True, pass_fds=(lock,), env=env)
    return inspect_image(docker, env, tag)


def acquire_image(docker, env, builder, install, project, refresh):
    # Lock the canonical directory inode, independent of checkout and cache configuration.
    lock = os.open(install, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX)
        dockerfile = installed_file(install, "Dockerfile").read_bytes()
        active = f"{project}-tools:{hashlib.sha256(dockerfile).hexdigest()}"
        image = inspect_image(docker, env, active, missing_ok=True)
        if refresh:
            previous = image
            candidate = f"{project}-tools:candidate-{uuid4().hex}"
            image = build_image(docker, env, builder, dockerfile, candidate, True, lock)
            subprocess.run(docker + ["image", "tag", image, active], check=True, pass_fds=(lock,), env=env)
            subprocess.run(docker + ["image", "rm", "--no-prune", candidate],
                           stdout=subprocess.DEVNULL, pass_fds=(lock,), env=env)
            if previous is not None and previous != image:
                subprocess.run(docker + ["image", "rm", "--no-prune", previous],
                               stdout=subprocess.DEVNULL, pass_fds=(lock,), env=env)
        elif image is None:
            image = build_image(docker, env, builder, dockerfile, active, False, lock)
        return image
    finally:
        os.close(lock)


def exit_status(status):
    return status if status >= 0 else 128 - status


def compose_command(docker, project, manifest, env_file="/dev/null", *, project_dir=None):
    argv = docker + ["compose", "--env-file", str(env_file), "-p", project]
    if project_dir:
        argv += ["--project-directory", str(project_dir)]
    return argv + ["-f", str(manifest)]


def compose_env(env):
    return {key: value for key, value in env.items() if not key.startswith("COMPOSE_")}


def native_steps(compose, env, steps, operands):
    for workdir, argv in steps:
        if operands:
            argv = [arg.replace(SELECTOR, operands[0]) for arg in argv]
            require(argv[0], "selector produced an empty executable")
        status = subprocess.call(compose + ["run", "--rm", "--no-deps", "--pull", "never", "-T",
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
    dispatch, selected_verbs, services, mounts, engine = read_config(install, target)
    verbs = [*BUILTINS, *(item for item in dispatch if item not in BUILTINS)]
    require(valid_name(verb), f"unsupported command: {verb}")
    selected = verb in selected_verbs
    require(len(operands) == int(selected) and all(operands),
            f"{verb} expects {'one nonempty selector' if selected else 'no arguments'}")
    require(verb != "test-e2e-selected" or not operands[0].startswith("-"),
            f"{verb} expects a selection, not an option")
    if verb == "help":
        print("Usage: dev.sh {" + "|".join(f"{item} SELECTOR" if item in selected_verbs else item
                                           for item in verbs) + "}")
        print("build/check/test and project workflows require commands; start and stop require services.")
        return 0
    if verb in {"start", "stop"}:
        require(services, f"{verb} requires configured services")
    elif verb not in {"preflight", "update"}:
        require(verb in dispatch, f"{verb} is not configured in commands")
    for path in ("Dockerfile", "compose.yaml", "helpers/run-in-tools.sh"):
        installed_file(install, path)
    project = "dev-" + hashlib.sha256(os.fsencode(target)).hexdigest()[:24]
    manifest = install / "compose.yaml"
    docker, docker_env = engine_client(engine["context"]) if engine is not None else (["docker"], os.environ)
    env = compose_env(docker_env)
    builder = engine["builder"] if engine is not None else None
    if builder is not None:
        env["BUILDX_BUILDER"] = builder  # Compose can build a service during up.
    compose = compose_command(docker, project, manifest, project_dir=target if target != install else None)
    # Compose config interpolates tools even when only a development service is requested.
    env.update(DEV_TOOLS_IMAGE=f"{project}-tools:config-only", DEV_TOOLS_USER=tools_user(docker, docker_env, engine))
    validate_compose(compose, env, mounts)
    if verb == "preflight":
        print("Preflight passed")
        return 0
    if verb == "start":
        return exit_status(subprocess.call(compose + ["up", "-d", "--remove-orphans", "--", *services], env=env))
    if verb == "stop":
        return exit_status(subprocess.call(compose + ["down", "--remove-orphans"], env=env))
    image = acquire_image(docker, docker_env, builder, install, project, verb == "update")
    if verb == "update":
        print(f"Active tools image: {image}")
        return 0
    env["DEV_TOOLS_IMAGE"] = image
    return native_steps(compose, env, dispatch[verb], operands)


if __name__ == "__main__":
    try:
        sys.exit(main(Path(sys.argv[1]).resolve(strict=True), sys.argv[2:]))
    except subprocess.CalledProcessError as error:
        print(f"dev.sh: {error}", file=sys.stderr)
        sys.exit(error.returncode if error.returncode > 0 else 128 - error.returncode)
    except (ValueError, OSError, KeyError, RuntimeError, TypeError, AttributeError,
            subprocess.TimeoutExpired) as error:
        print(f"dev.sh: {error}", file=sys.stderr)
        sys.exit(2)
    except KeyboardInterrupt:
        sys.exit(130)
