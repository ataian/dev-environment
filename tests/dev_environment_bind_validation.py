#!/usr/bin/env python3
"""Exercise tools bind validation without a Compose engine."""

import importlib.util
import json
from pathlib import Path, PurePosixPath
import unittest
from unittest.mock import patch


RUNNER_PATH = Path(__file__).resolve().parents[1] / "scripts/dev-runner.py"
SPEC = importlib.util.spec_from_file_location("dev_runner", RUNNER_PATH)
runner = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(runner)


class BindValidation(unittest.TestCase):
    def validate(self, **bind_options):
        target = PurePosixPath("/workspace")
        source = Path("/fixture/checkout")
        volume = {"type": "bind", "source": str(source), "target": str(target), **bind_options}
        config = {"services": {"tools": {"volumes": [volume]}}}
        compose = ["docker", "compose"]
        env = {}

        def compose_output(argv, *, env, timeout):
            self.assertEqual(argv, compose + ["config", "--format", "json"])
            return json.dumps(config)

        with patch.object(runner, "output", side_effect=compose_output):
            runner.validate_compose(compose, env, {target: (source, False)})

    def test_explicit_false_passes(self):
        self.validate(bind={"create_host_path": False})

    def test_missing_bind_raises_invalid(self):
        with self.assertRaises(runner.Invalid) as error:
            self.validate()
        self.assertEqual(
            str(error.exception),
            "Compose tools bind differs from dev.json or enables host-path creation: /workspace",
        )


if __name__ == "__main__":
    unittest.main()
