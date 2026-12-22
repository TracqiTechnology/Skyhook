"""Skyhook sends nothing anywhere: no command opens a network connection, whatever keys the shell has."""
import ast
import io
import os
import socket
import subprocess
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

import skyhook
from skyhook.cli import main

KEYS = {"OPENAI_API_KEY": "sk-test", "SKYHOOK_API_KEY": "sk-test", "OPENAI_BASE_URL": "http://127.0.0.1:9/v1"}
NETWORK_MODULES = {"urllib.request", "http.client", "http", "socket", "ssl", "requests", "httpx", "aiohttp", "openai"}


def _run(*args):
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        code = main(list(args))
    return code, out.getvalue() + err.getvalue()


def _repo(parent: str) -> Path:
    root = Path(parent)
    subprocess.run(["git", "init"], cwd=root, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    (root / "README.md").write_text("# Demo\n\nBilling service.\n", encoding="utf-8")
    (root / "billing.py").write_text("def retry():\n    return charge()\n\n\ndef charge():\n    return 1\n", encoding="utf-8")
    return root


class OfflineTests(unittest.TestCase):
    def _init(self, root: Path, *extra: str):
        opened = AssertionError("skyhook init opened a network connection")
        with mock.patch.dict(os.environ, KEYS), mock.patch.object(socket, "create_connection", side_effect=opened) as connect:
            code, output = _run("init", "--repo", str(root), *extra)
        connect.assert_not_called()
        return code, output

    def test_init_with_api_keys_in_the_shell_sends_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = _repo(tmp)
            code, output = self._init(root)
            self.assertEqual(code, 0, output)
            self.assertTrue((root / ".skyhook" / "map.json").is_file())

    def test_a_config_that_still_names_a_provider_sends_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = _repo(tmp)
            (root / ".skyhook").mkdir()
            (root / ".skyhook" / "config.yaml").write_text(
                "version: 1\nmodel:\n  provider: openai\n  model: some-model\nscan:\n  maxFiles: 42\n", encoding="utf-8"
            )
            code, output = self._init(root)
            self.assertEqual(code, 0, output)

    def test_provider_static_still_works_and_gives_the_same_map(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = _repo(tmp)
            maps = []
            for extra in ((), ("--provider", "static")):
                code, output = self._init(root, *extra)
                self.assertEqual(code, 0, output)
                maps.append((root / ".skyhook" / "map.json").read_text(encoding="utf-8"))
            self.assertEqual(maps[0], maps[1])

    def test_asking_for_a_model_is_refused_and_writes_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = _repo(tmp)
            code, output = self._init(root, "--provider", "openai")
            self.assertNotEqual(code, 0)
            self.assertIn("no longer calls a model", output)
            self.assertFalse((root / ".skyhook" / "map.json").exists())

    def test_no_module_imports_a_network_client(self):
        found = []
        for path in sorted(Path(skyhook.__file__).parent.rglob("*.py")):
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
                names = []
                if isinstance(node, ast.Import):
                    names = [alias.name for alias in node.names]
                elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
                    names = [node.module] + [f"{node.module}.{alias.name}" for alias in node.names]
                found += [f"{path.name}: {name}" for name in names if name in NETWORK_MODULES]
        self.assertEqual(found, [])


if __name__ == "__main__":
    unittest.main()
