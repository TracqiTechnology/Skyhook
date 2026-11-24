"""The MCP server's limits are configuration, not constants."""
import io
import os
import subprocess
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from skyhook.cli import main
from skyhook.config import default_config, load_config
from skyhook import mcp_server


def _env(**extra):
    environ = {k: v for k, v in os.environ.items() if k not in ("MAX_MCP_OUTPUT_TOKENS", "SKYHOOK_MCP_MAX_CHARS")}
    environ.update(extra)
    return patch.dict(os.environ, environ, clear=True)


class McpConfigTests(unittest.TestCase):
    def tearDown(self):
        mcp_server.set_result_budget(None)

    def test_defaults(self):
        cfg = default_config()
        self.assertEqual(cfg.mcp.max_result_chars, 8000)
        self.assertEqual(cfg.mcp.refresh_seconds, 10.0)

    def test_limits_are_read_from_the_repo_config(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / ".skyhook").mkdir()
            (root / ".skyhook" / "config.yaml").write_text(
                "version: 1\nmcp:\n  maxResultChars: 3000\n  refreshSeconds: 2.5\n", encoding="utf-8"
            )
            cfg = load_config(root)
            self.assertEqual(cfg.mcp.max_result_chars, 3000)
            self.assertEqual(cfg.mcp.refresh_seconds, 2.5)

    def test_the_configured_budget_applies(self):
        mcp_server.set_result_budget(3000)
        with _env():
            self.assertEqual(mcp_server.result_budget(), 3000)

    def test_a_client_cap_still_bounds_a_larger_configured_budget(self):
        # A result over the client's cap is not delivered, whatever the config says.
        mcp_server.set_result_budget(40000)
        with _env(MAX_MCP_OUTPUT_TOKENS="5000"):
            self.assertEqual(mcp_server.result_budget(), 8000)
        with _env():
            self.assertEqual(mcp_server.result_budget(), 40000)

    def test_the_environment_override_wins(self):
        mcp_server.set_result_budget(3000)
        with _env(SKYHOOK_MCP_MAX_CHARS="500", MAX_MCP_OUTPUT_TOKENS="5000"):
            self.assertEqual(mcp_server.result_budget(), 500)

    def test_skyhook_mcp_serves_with_the_configured_limits(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            subprocess.run(["git", "init"], cwd=root, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            (root / ".skyhook").mkdir()
            (root / ".skyhook" / "config.yaml").write_text(
                "version: 1\nmcp:\n  maxResultChars: 3000\n  refreshSeconds: 2\n", encoding="utf-8"
            )
            seen = {}

            def fake_serve(graph, **kwargs):
                seen.update(kwargs)

            with patch("skyhook.mcp_server.serve", fake_serve), redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                self.assertEqual(main(["mcp", "--repo", str(root)]), 0)
            self.assertEqual(seen["refresh_interval"], 2.0)
            self.assertEqual(seen["max_result_chars"], 3000)


if __name__ == "__main__":
    unittest.main()
