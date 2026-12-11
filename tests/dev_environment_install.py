#!/usr/bin/env python3
"""Exercise approved installer updates with launcher subprocesses mocked."""

import importlib.util
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("installer", ROOT / "scripts/install.py")
installer = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(installer)


class ApprovedInstall(unittest.TestCase):
    def test_reinstall_after_editing_bound_config(self):
        with TemporaryDirectory(dir=ROOT) as temp, patch.object(installer.subprocess, "run") as run:
            project = Path(temp).resolve()
            checkout = project / "checkout"
            checkout.mkdir()
            rendered = project / "rendered"
            rendered.mkdir()
            binding = project / "binding.json"
            config = {
                "cache_dir": str(project / "cache"),
                "checkouts": {"app": {"host_path": str(checkout), "mount": "/workspace"}},
                "commands": {},
                "services": [],
            }
            engine = dict(context="team", builder="team-buildx", endpoint="unix:///fixture/docker.sock",
                          daemon_id="team-daemon", rootless=True)
            binding.write_text(json.dumps(engine))
            (rendered / "dev.json").write_text(json.dumps(config))
            install = project / "dev"
            guide = install / "AGENTS.md"
            before = project / "before.json"

            def invoke(*args):
                argv = ["install.py", "--project", str(project), "--engine", str(binding), *args]
                with patch.object(installer.sys, "argv", argv):
                    installer.main()

            def approve():
                files = {}
                for name in installer.MANAGED:
                    if (state := installer.record(install / name)) is not None:
                        files[name] = dict(sha256=installer.digest(state[0]), mode=state[1])
                before.write_text(json.dumps(dict(engine=engine, files=files, pointers={})))

            invoke("--rendered", str(rendered))
            initial_guide = guide.read_bytes()
            prefix, suffix = b"# Local setup\r\n\r\n", b"\r\nLocal notes at EOF."
            local_guide = prefix + initial_guide + suffix
            config = json.loads((install / "dev.json").read_bytes())
            config["commands"]["inspect-app"] = [dict(checkout="app", workdir=".", argv=["true"])]
            edited = (json.dumps(config, indent=2) + "\n").encode()
            (install / "dev.json").write_bytes(edited)
            (install / "Dockerfile").chmod(0o640)
            update = ("--before", str(before))
            render = ("--rendered", str(rendered))
            approve()
            guide.write_bytes(local_guide)
            run.reset_mock()
            with self.assertRaisesRegex(ValueError, "AGENTS.md digest differs from the approved before-state"):
                invoke(*update)
            run.assert_not_called()
            self.assertEqual(guide.read_bytes(), local_guide)

            guide.write_bytes(local_guide.replace(installer.GUIDE_END.encode(), b""))
            approve()
            with self.assertRaisesRegex(ValueError, "malformed generated guide markers"):
                invoke(*update)
            run.assert_not_called()
            guide.write_bytes(local_guide)
            approve()

            with self.subTest("refresh guide from edited config"):
                invoke(*update)
                refreshed = guide.read_bytes()
                start = refreshed.index(installer.GUIDE_BEGIN.encode())
                end = refreshed.index(installer.GUIDE_END.encode()) + len(installer.GUIDE_END)
                self.assertIn(b" inspect-app`", refreshed[start:end])
                self.assertEqual(refreshed[:start], local_guide.split(installer.GUIDE_BEGIN.encode())[0])
                self.assertEqual(refreshed[end:], local_guide.split(installer.GUIDE_END.encode())[1])
                self.assertEqual((install / "dev.json").read_bytes(), edited)

            replacements = {"Dockerfile": b"FROM busybox:1.37\n# Updated\n",
                            "compose.yaml": (install / "compose.yaml").read_bytes() + b"# Updated\n"}
            for name, payload in replacements.items():
                (rendered / name).write_bytes(payload)
            ignored = installer.record(install / "Dockerfile.dockerignore")
            helper = install / "helpers/local.sh"
            helper.write_bytes(b"# Installed helper\n")
            helper_before = installer.record(helper)
            approve()
            with self.subTest("replace explicitly supplied managed files"):
                invoke(*update, *render)
                for name, payload in replacements.items():
                    self.assertEqual((install / name).read_bytes(), payload)
                self.assertEqual(installer.record(install / "Dockerfile")[1], 0o640)
                self.assertEqual(installer.record(install / "Dockerfile.dockerignore"), ignored)
                self.assertEqual(installer.record(helper), helper_before)
            for name in replacements:
                (rendered / name).unlink()

            approve()
            run.reset_mock()
            (rendered / "AGENTS.md").write_bytes(b"# Divergent notes\n" + guide.read_bytes())
            with self.assertRaisesRegex(ValueError, "reconcile rendered changes to AGENTS.md"):
                invoke(*update, *render)
            (rendered / "AGENTS.md").unlink()
            (rendered / "helpers").mkdir()
            (rendered / "helpers/local.sh").write_bytes(b"# Divergent helper\n")
            with self.assertRaisesRegex(ValueError, "reconcile rendered changes to helpers/local.sh"):
                invoke(*update, *render)
            run.assert_not_called()
            self.assertEqual(installer.record(helper), helper_before)


if __name__ == "__main__":
    unittest.main()
