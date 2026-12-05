#!/usr/bin/env python3
"""Stage and publish a dev-environment install."""

import argparse
import fcntl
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
    def invocation(verb, steps):
        command = launcher_line(install, verb)
        if any(RUNNER["SELECTOR"] in arg for step in steps for arg in step["argv"]):
            return f"- Use the documented native selector with {command}."
        return "- " + command

    text = prior.decode() if prior else "# Development environment\n"
    lines = [GUIDE_BEGIN, "", "## Launcher commands", ""]
    lines.extend(["- " + launcher_line(install, "help"),
                  "- " + launcher_line(install, "preflight"),
                  "- " + launcher_line(install, "update")])
    for verb in ("build", "check", "test", "start", "stop"):
        lines.append(invocation(verb, config["commands"].get(verb, [])) +
                     ("" if (config["services"] if verb in {"start", "stop"} else verb in config["commands"])
                      else " (requires project configuration)"))
    for verb, steps in config["commands"].items():
        if verb not in {"build", "check", "test"}:
            lines.append(invocation(verb, steps))
    lines.extend(["", "## Checkouts", ""])
    if config["checkouts"]:
        for name, item in config["checkouts"].items():
            lines.append(f"- Checkout {code_span(name)} at {code_span(item['host_path'])}.")
    else:
        lines.append("Register the first Git root under a chosen `checkouts` key. "
                     "Use its canonical absolute `host_path` and mount it at `/workspace`. "
                     "Add the matching source bind to `compose.yaml` before using native commands.")
    lines.extend(["", GUIDE_END])
    block = "\n".join(lines)
    if GUIDE_BEGIN in text or GUIDE_END in text:
        require(text.count(GUIDE_BEGIN) == text.count(GUIDE_END) == 1
                and text.index(GUIDE_BEGIN) < text.index(GUIDE_END), "malformed generated guide markers")
        return text[:text.index(GUIDE_BEGIN)] + block + text[text.index(GUIDE_END) + len(GUIDE_END):]
    ending = "\n" if text.endswith("\n") else "\n\n"
    return text + ending + block + "\n"


def pointer(install, checkout, current):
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
                and b"\n" not in previous[len(prefix):-len(suffix)],
                f"unrecognized development guide pointer at {checkout / 'AGENTS.md'}")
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
    rendered = canonical(args.rendered) if args.rendered else None
    current = record(install / "dev.json")
    require(current is not None or not install.exists(), f"existing {install} has no dev.json; inspect before upgrading")
    starter = dict(cache_dir=str(project / ".local/dev-cache"), checkouts={}, commands={}, services=[])
    rendered_config = record(rendered / "dev.json") if rendered else None
    require(not rendered or rendered_config is not None, f"missing rendered dev.json: {rendered}")
    requested = json.loads(rendered_config[0]) if rendered_config else starter
    require(isinstance(requested, dict), "rendered dev.json must be an object")
    config = json.loads(current[0]) if current else requested
    require(isinstance(config, dict), "dev.json must be an object")
    commands = config.get("commands")
    require(isinstance(commands, dict), "commands must be an object")
    for key in ("engine", "package_test", "test_services"):
        config.pop(key, None)
    if current:
        if rendered:
            rendered_commands = requested.get("commands", {})
            require(isinstance(rendered_commands, dict), "rendered commands must be an object")
            for verb, steps in rendered_commands.items():
                if verb in commands and commands[verb] != steps:
                    print(f"dev-environment install: conflicting commands.{verb}; keeping installed mapping",
                          file=sys.stderr)
                else:
                    commands[verb] = steps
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
            if initial:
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
            payload = pointer(install, checkout, initial)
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
        for target, payload in pointers.items():
            require(target.read_bytes() == payload and (install / "AGENTS.md").is_file(),
                    f"installed checkout guide pointer readback differs: {target}")
        subprocess.run([str(install / "dev.sh"), "help"], cwd=project, check=True, env=env)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project", required=True, type=Path)
    parser.add_argument("--rendered", type=Path, help="canonical directory containing project render files")
    args = parser.parse_args()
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
