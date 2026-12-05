#!/usr/bin/env python3
"""Exercise one disposable dev-environment install with real Docker."""

import hashlib
from http.client import HTTPConnection, HTTPException
import json
import os
from pathlib import Path
import re
import shlex
import socket
import subprocess
import sys
from tempfile import TemporaryDirectory
import time


ROOT = Path(__file__).resolve().parents[1]


def run(*argv, cwd, expected=0, capture_stdout=False):
    command = [str(arg) for arg in argv]
    print(f"$ {shlex.join(command)}", flush=True)
    result = subprocess.run(command, cwd=cwd, text=True,
                            stdout=subprocess.PIPE if capture_stdout else None)
    status = result.returncode
    print(f"exit {status}", flush=True)
    if status != expected:
        raise RuntimeError(f"{shlex.join(command)}: expected exit {expected}, got {status}")
    return result.stdout


def render(project, checkout, staging):
    checkout.mkdir(parents=True)
    staging.mkdir()
    run("git", "init", "-q", cwd=checkout)
    (checkout / "Makefile").write_text(
        ".PHONY: build check\nbuild:\n\tprintf 'built\\n' > build.out\n"
        "check:\n\tgrep -qx built build.out\n"
    )
    (checkout / "test_probe.py").write_text(
        "from pathlib import Path\nimport unittest\n\n\n"
        "class Probe(unittest.TestCase):\n"
        "    def test_build_output(self):\n"
        "        self.assertEqual(Path('build.out').read_text(), 'built\\n')\n"
    )
    base = "FROM python:3.12-slim\n"
    (checkout / "Dockerfile").write_text(base + 'CMD ["python3", "-m", "http.server", "8000"]\n')
    (staging / "Dockerfile").write_text(
        base + "RUN apt-get update && apt-get install -y --no-install-recommends make"
        " && rm -rf /var/lib/apt/lists/*\n"
    )
    (staging / "Dockerfile.dockerignore").write_text("**\n")
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
    cache = project / ".local/dev-cache"
    config = {
        "checkouts": {"app": {"host_path": str(checkout), "mount": "/workspace"}},
        "commands": {
            name: [{"checkout": "app", "workdir": ".", "argv": argv}]
            for name, argv in (
                ("build", ["make", "build"]),
                ("check", ["make", "check"]),
                ("test", ["python3", "-m", "unittest"]),
                ("test-selected", ["python3", "-c", "import json, sys; print(json.dumps(sys.argv[1:]))",
                                   "before", "--select={selector}", "after"]),
            )
        },
        "cache_dir": str(cache),
        "services": ["app"],
    }
    (staging / "dev.json").write_text(json.dumps(config, indent=2) + "\n")
    template, = re.findall(r"^```yaml\n(.*?)^```$", (ROOT / "references/toolchain.md").read_text(),
                           re.MULTILINE | re.DOTALL)
    compose = (template.replace("/abs/project/sources/app", str(checkout))
               .replace("/abs/project/dev/helpers", str(project / "dev/helpers"))
               .replace("/abs/project/.local/dev-cache", str(cache))
               .replace("127.0.0.1:8080:8000", f"127.0.0.1:{port}:8000"))
    (staging / "compose.yaml").write_text(compose)
    return port


def request_port(port):
    url = f"http://127.0.0.1:{port}/"
    for attempt in range(20):
        connection = HTTPConnection("127.0.0.1", port, timeout=1)
        try:
            connection.request("GET", "/")
            with connection.getresponse() as response:
                if response.status != 200:
                    raise RuntimeError(f"GET {url}: HTTP {response.status}")
                print(f"GET {url}: HTTP {response.status}", flush=True)
            return
        except (OSError, HTTPException) as error:
            if attempt == 19:
                raise RuntimeError(f"GET {url} failed after 20 attempts: {error}") from error
        finally:
            connection.close()
        time.sleep(0.25)


def smoke(project):
    checkout = project / "sources/app"
    staging = project / "render"
    port = render(project, checkout, staging)
    install = project / "dev"
    launcher = install / "dev.sh"
    install_command = (sys.executable, "-B", ROOT / "scripts/install.py",
                       "--project", project, "--rendered", staging)
    run(*install_command, cwd=project)
    files = ("dev.json", "compose.yaml", "Dockerfile", "Dockerfile.dockerignore", "dev.sh",
             "helpers/dev-runner.py", "helpers/run-in-tools.sh", "toolchain.md", "AGENTS.md")
    paths = [*(install / name for name in files), checkout / "AGENTS.md"]
    before = {path: path.read_bytes() for path in paths}
    run(*install_command, cwd=project)
    for path, content in before.items():
        if path.read_bytes() != content:
            raise RuntimeError(f"re-install changed {path}")
    print("Re-install bytes unchanged", flush=True)
    run(launcher, "preflight", cwd=checkout)

    identity = "dev-" + hashlib.sha256(os.fsencode(install)).hexdigest()[:24]
    tag = hashlib.sha256(before[install / "Dockerfile"]).hexdigest()
    try:
        try:
            for verb in ("build", "check", "test"):
                run(launcher, verb, cwd=checkout)
            selectors = ("unit", "two words")
            actual_argv = []
            for selector in selectors:
                stdout = run(launcher, "test-selected", selector, cwd=checkout, capture_stdout=True)
                received = json.loads(stdout)
                print(f"Native argv for {selector!r}: {received!r}", flush=True)
                actual_argv.append(received)
            expected_argv = [["before", f"--select={selector}", "after"] for selector in selectors]
            if actual_argv != expected_argv:
                raise RuntimeError(f"test-selected native argv: expected {expected_argv!r}, got {actual_argv!r}")
            build_output = checkout / "build.out"
            if build_output.stat().st_uid != os.getuid() or not os.access(build_output, os.W_OK):
                raise RuntimeError(f"build output is not owned and writable by the caller: {build_output}")
            print(f"Build output owned and writable by UID {os.getuid()}", flush=True)
            run(launcher, "start", cwd=checkout)
            request_port(port)
        finally:
            run(launcher, "stop", cwd=checkout)
        run(launcher, "nosuchverb", cwd=checkout, expected=2)
    finally:
        for image in (f"{identity}-tools:{tag}", f"{identity}-app"):
            listing = subprocess.check_output(
                ["docker", "image", "ls", "--filter", f"reference={image}", "--format", "{{.ID}}"], text=True
            )
            if listing.strip():
                run("docker", "image", "rm", image, cwd=project)


if __name__ == "__main__":
    with TemporaryDirectory(prefix="dev-environment-smoke-") as directory:
        smoke(Path(directory).resolve())
