#!/usr/bin/env python3
"""Stage and publish an explicitly bound dev-environment install."""

import argparse
import fcntl
import hashlib
import json
import os
from pathlib import Path
import runpy
import shlex
import shutil
import stat
import subprocess
import sys
from tempfile import TemporaryDirectory
from urllib.parse import quote


SOURCE = Path(__file__).resolve().parent
RUNNER = runpy.run_path(str(SOURCE / "dev-runner.py"))
SCRIPTS = {
    "dev.sh": "dev.sh",
    "helpers/dev-runner.py": "dev-runner.py",
    "helpers/run-in-tools.sh": "run-in-tools.sh",
}
RENDERED = ("Dockerfile", "Dockerfile.dockerignore", "compose.yaml")
GUIDE_BEGIN = "<!-- dev-environment: guide begin -->"
GUIDE_END = "<!-- dev-environment: guide end -->"


def require(condition, message):
    if not condition:
        raise ValueError(message)


def canonical(path, *, allow_missing=False):
    require(path.is_absolute() and path.resolve() == path
            and (path.is_dir() or allow_missing and not path.exists()), f"expected canonical directory: {path}")
    return path


def record(path):
    if not path.exists() and not path.is_symlink():
        return None
    require(path.resolve() == path and path.is_file(), f"expected regular file: {path}")
    stat_info = path.stat()
    return path.read_bytes(), stat.S_IMODE(stat_info.st_mode), stat_info.st_dev, stat_info.st_ino


def fingerprint(state):
    return hashlib.sha256(state[0]).hexdigest() if state else None


def read_engine(args):
    RUNNER["check_overrides"]()
    if args.engine:
        return read_input(args.engine)
    require(args.context and args.builder, "standalone install requires both --context and --builder")
    endpoint = RUNNER["context_endpoint"](args.context)
    daemon_id, rootless = RUNNER["daemon_info"](["docker", "--host", endpoint])
    binding = dict(context=args.context, endpoint=endpoint, daemon_id=daemon_id,
                   rootless=rootless, builder=args.builder)
    engine = RUNNER["Engine"](binding, resolved=endpoint)
    with TemporaryDirectory(prefix="dev-install-builder-") as builder:
        engine.builder_env(Path(builder), os.environ)
    return binding


def read_input(path):
    source = record(Path(os.path.abspath(path)))
    require(source is not None, f"missing input: {path}")
    return json.loads(source[0])


def merge_config(requested, current, binding, before, maker):
    if current is None:
        return requested | {"engine": binding}
    existing = json.loads(current[0])
    prior = existing.get("engine")
    if "engine" in existing and prior != binding:
        require(maker and before and "engine" in before and before["engine"] == prior,
                "existing engine differs from the selected engine or the approved Maker before-state")
    if before and "engine" in before:
        require(before["engine"] == prior, "existing engine differs from the approved before-state")
    commands = existing["commands"].copy()
    for name, steps in requested.get("commands", {}).items():
        require(name not in commands or commands[name] == steps, f"conflicting commands.{name}")
        commands[name] = steps
    return existing | {"commands": commands, "engine": binding}


def starter_compose(install, config):
    def bind(source, target, read_only=False):
        return dict(type="bind", source=str(source).replace("$", "$$"), target=target.replace("$", "$$"),
                    read_only=read_only,
                    bind={"create_host_path": False})

    mounts = [bind(install / "helpers", "/opt/project-dev", True),
              bind(config["cache_dir"], "/opt/project-cache")]
    mounts.extend(bind(item["host_path"], item["mount"]) for item in config["checkouts"].values())
    return json.dumps({"services": {"tools": {
        "image": "${DEV_TOOLS_IMAGE:?Run dev.sh}", "user": "${DEV_TOOLS_USER:?Run dev.sh}",
        "entrypoint": [], "environment": {"HOME": "/opt/project-cache"}, "volumes": mounts,
    }}}, indent=2) + "\n"


def launcher_line(install, *args):
    command = shlex.join([str(install / "dev.sh"), *args])
    require(command.splitlines() == [command], "launcher invocation must render on one line")
    return code_span(command)


def code_span(value):
    delimiter = "`"
    while delimiter in value:
        delimiter += "`"
    padding = " " if "`" in value else ""
    return f"{delimiter}{padding}{value}{padding}{delimiter}"


def guide(install, config, prior):
    text = prior.decode() if prior else "# Development environment\n"
    lines = [GUIDE_BEGIN, "", "## Launcher commands", ""]
    lines.extend(["- " + launcher_line(install, "help"),
                  "- " + launcher_line(install, "preflight"),
                  "- " + launcher_line(install, "update")])
    for verb in ("build", "check", "test", "start"):
        lines.append("- " + launcher_line(install, verb) +
                     ("" if (config["services"] if verb == "start" else verb in config["commands"])
                      else " (requires project configuration)"))
    for verb in config["commands"]:
        if verb in {"build", "check", "test"}:
            continue
        if verb in RUNNER["SELECTED_COMMANDS"]:
            lines.append(f"- Use the documented native selector with {launcher_line(install, verb)}.")
        else:
            lines.append("- " + launcher_line(install, verb))
    lines.extend(["", "## Add a package test later", ""])
    if config["checkouts"]:
        for name, item in config["checkouts"].items():
            lines.append(f"- Checkout {code_span(name)} at {code_span(item['host_path'])}.")
    else:
        lines.append("Register the first Git root under a chosen `checkouts` key. "
                     "Use its canonical absolute `host_path` and mount it at `/workspace`. "
                     "Add the matching source bind to `compose.yaml` before using native commands.")
    lines.extend(["", "Follow [the package test example](toolchain.md#package-test). "
                  "Record your chosen commit ID in `dev.json` using `git rev-parse --verify HEAD` "
                  "from the correct checkout. Use the resulting ID for your candidate.",
                  "", "- " + launcher_line(install, "test-package-preflight"),
                  "- " + launcher_line(install, "test-package"), "", GUIDE_END])
    block = "\n".join(lines)
    if GUIDE_BEGIN in text or GUIDE_END in text:
        require(text.count(GUIDE_BEGIN) == text.count(GUIDE_END) == 1
                and text.index(GUIDE_BEGIN) < text.index(GUIDE_END), "malformed generated guide markers")
        return text[:text.index(GUIDE_BEGIN)] + block + text[text.index(GUIDE_END) + len(GUIDE_END):]
    ending = "\n" if text.endswith("\n") else "\n\n"
    return text + ending + block + "\n"


def pointer(install, checkout, current, before):
    link = quote(os.path.relpath(install / "AGENTS.md", checkout))
    begin, end = b"<!-- dev-environment: begin -->", b"<!-- dev-environment: end -->"
    prefix = begin + b"\nFor containerized builds, checks and tests, read [the dev guide]("
    suffix = b").\n" + end
    block = prefix + link.encode() + suffix
    existing = current[0] if current else b""
    if begin in existing or end in existing:
        require(existing.count(begin) == existing.count(end) == 1
                and existing.index(begin) < existing.index(end),
                f"unrecognized development guide pointer at {checkout / 'AGENTS.md'}")
        start, stop = existing.index(begin), existing.index(end) + len(end)
        previous = existing[start:stop]
        if block == previous:
            return existing
        require(previous.startswith(prefix) and previous.endswith(suffix)
                and b"\n" not in previous[len(prefix):-len(suffix)]
                and before.get(str(checkout / "AGENTS.md")) == fingerprint(current),
                f"changed development guide pointer requires its approved prior digest: {checkout / 'AGENTS.md'}")
        return existing[:start] + block + existing[stop:]
    require(b"dev/AGENTS.md" not in existing, f"competing development guide pointer at {checkout / 'AGENTS.md'}")
    return existing + (b"\n" if existing and not existing.endswith(b"\n") else b"") + block + b"\n"


def publish(changes):
    for target, _, initial in changes:
        require(record(target) == initial, f"destination changed while staging: {target}")
    applied = []
    directories = []
    try:
        for target, staged, initial in changes:
            missing = []
            parent = target.parent
            while not parent.exists():
                missing.append(parent)
                parent = parent.parent
            for directory in reversed(missing):
                directory.mkdir()
                directories.append(directory)
            require(record(target) == initial, f"destination changed before publish: {target}")
            # A checkout can live on another filesystem. Rename from its own directory.
            with TemporaryDirectory(prefix=".dev-publish-", dir=target.parent) as temp:
                local = Path(temp) / "new"
                shutil.copy2(staged, local)
                os.replace(local, target)
            applied.append((target, initial))
    except BaseException:
        for target, initial in reversed(applied):
            if initial is None:
                target.unlink()
            else:
                with TemporaryDirectory(prefix=".dev-restore-", dir=target.parent) as temp:
                    local = Path(temp) / "old"
                    local.write_bytes(initial[0])
                    local.chmod(initial[1])
                    os.replace(local, target)
        for directory in reversed(directories):
            directory.rmdir()
        raise


def install_project(args, project):
    install = canonical(project / "dev", allow_missing=True)
    canonical(install / "helpers", allow_missing=True)
    before = read_input(args.before) if args.before else {}
    require(isinstance(before, dict) and set(before) <= {"engine", "files", "pointers"}
            and all(isinstance(before.get(key, {}), dict) for key in ("files", "pointers")),
            "--before requires an approved engine and file digest map")
    rendered = canonical(args.rendered) if args.rendered else None
    current = record(install / "dev.json")
    require(current is not None or not install.exists(), f"existing {install} has no dev.json; inspect before upgrading")
    starter = dict(cache_dir=str(project / ".local/dev-cache"), checkouts={}, commands={}, services=[])
    requested = json.loads(record(rendered / "dev.json")[0]) if rendered else starter
    binding = read_engine(args)
    config = merge_config(requested, current, binding, before, bool(args.engine))
    cache = canonical(Path(config["cache_dir"]), allow_missing=True)
    require(cache.is_relative_to(project) and cache != project and not cache.is_relative_to(install)
            and not install.is_relative_to(cache), "cache_dir must be project-local and outside dev/")
    for item in config["checkouts"].values():
        checkout = canonical(Path(item["host_path"]))
        require(not checkout.is_relative_to(cache) and not cache.is_relative_to(checkout),
                f"checkout overlaps cache: {checkout}")
    with TemporaryDirectory(prefix=".dev-stage-", dir=project) as temp:
        stage = Path(temp)
        changes = []

        def plan(relative, payload, mode=0o644):
            target = install / relative
            require(target.parent.resolve() == target.parent, f"symlink in destination: {target}")
            initial = record(target)
            if initial and initial[:2] != (payload, mode):
                require(before.get("files", {}).get(relative) == fingerprint(initial),
                        f"changed installer file requires approved digest: {target}")
                mode = initial[1]
            staged = stage / relative
            staged.parent.mkdir(parents=True, exist_ok=True)
            staged.write_bytes(payload)
            staged.chmod(mode)
            if initial is None or initial[:2] != (payload, mode):
                changes.append((target, staged, initial))

        for relative, source in SCRIPTS.items():
            source_path = SOURCE / source
            plan(relative, source_path.read_bytes(), stat.S_IMODE(source_path.stat().st_mode))
        configured = json.dumps(config, indent=2) + "\n"
        if current and json.loads(current[0]) == config:
            configured = current[0].decode()
        plan("dev.json", configured.encode())
        defaults = ("FROM busybox:1.37\nENTRYPOINT []\n", "**\n", starter_compose(install, config))
        for relative, default in zip(RENDERED, defaults):
            initial = record(install / relative)
            supplied = record(rendered / relative) if rendered else None
            if supplied or initial:
                payload, mode, *_ = supplied or initial
                plan(relative, payload, mode)
            else:
                plan(relative, default.encode())
        if rendered and (rendered / "helpers").exists():
            canonical(rendered / "helpers")
            for helper in sorted((rendered / "helpers").rglob("*")):
                if helper.is_dir() and not helper.is_symlink():
                    continue
                relative = str(helper.relative_to(rendered))
                require(relative not in SCRIPTS, f"rendered helper conflicts with shipped file: {relative}")
                payload, mode, *_ = record(helper)
                plan(relative, payload, mode)
        source_guide = record(rendered / "AGENTS.md") if rendered else None
        existing_guide = record(install / "AGENTS.md")
        guide_source = source_guide or existing_guide
        plan("AGENTS.md", guide(install, config, guide_source[0] if guide_source else None).encode())
        plan("toolchain.md", (SOURCE.parent / "references/toolchain.md").read_bytes())
        pointers = {}
        for item in config["checkouts"].values():
            checkout = Path(item["host_path"])
            if not (checkout / ".git").exists():
                continue
            target = checkout / "AGENTS.md"
            initial = record(target)
            payload = pointer(install, checkout, initial, before.get("pointers", {}))
            pointers[target] = payload
            if not initial or payload != initial[0]:
                staged = stage / f".pointer-{len(changes)}"
                staged.write_bytes(payload)
                if initial:
                    staged.chmod(initial[1])
                changes.append((target, staged, initial))
        cache_parents = []
        try:
            parent = cache
            while not parent.exists():
                cache_parents.append(parent)
                parent = parent.parent
            cache.mkdir(parents=True, exist_ok=True)
            env = os.environ | {"DEV_PREFLIGHT_TARGET": str(install), "PYTHONDONTWRITEBYTECODE": "1"}
            subprocess.run([str(stage / "dev.sh"), "preflight"], cwd=project, check=True, env=env)
            require(record(install / "dev.json") == current, "dev.json changed while staging")
            publish(changes)
        except BaseException:
            for directory in cache_parents:
                if directory.is_dir() and not any(directory.iterdir()):
                    directory.rmdir()
            raise
        for relative in SCRIPTS:
            require((install / relative).read_bytes() == (stage / relative).read_bytes(),
                    f"installed launcher readback differs: {relative}")
        require(json.loads((install / "dev.json").read_text())["engine"] == binding,
                "installed dev.json engine readback differs")
        for target, payload in pointers.items():
            require(target.read_bytes() == payload and (install / "AGENTS.md").is_file(),
                    f"installed checkout guide pointer readback differs: {target}")
        subprocess.run([str(install / "dev.sh"), "help"], cwd=project, check=True, env=env)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project", required=True, type=Path)
    choice = parser.add_mutually_exclusive_group(required=True)
    choice.add_argument("--engine", type=Path, help="explicit five-field Maker engine JSON")
    choice.add_argument("--context", help="explicit standalone Docker Context")
    parser.add_argument("--builder", help="explicit standalone Buildx builder")
    parser.add_argument("--rendered", type=Path, help="canonical directory containing project render files")
    parser.add_argument("--before", type=Path, help="approved engine and file-digest readback for upgrade")
    args = parser.parse_args()
    require(not (args.engine and args.builder), "use --builder only with --context")
    project = canonical(args.project)
    lock = os.open(project, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX)
        install_project(args, project)
    finally:
        os.close(lock)


if __name__ == "__main__":
    try:
        main()
    except (ValueError, KeyError, TypeError, OSError, subprocess.SubprocessError) as error:
        print(f"dev-environment install: {error}", file=sys.stderr)
        sys.exit(2)
