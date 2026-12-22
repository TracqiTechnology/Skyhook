import json
import tempfile
import unittest
from pathlib import Path

from skyhook import wire


class WireHelperTests(unittest.TestCase):
    def test_marked_block_create_update_idempotent_preserves_surroundings(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "CLAUDE.md"
            self.assertEqual(wire.upsert_marked_block(p, "hello"), "created")
            self.assertIn("skyhook:start", p.read_text())
            self.assertIn("hello", p.read_text())
            self.assertEqual(wire.upsert_marked_block(p, "hello"), "unchanged")

            # user content around the block must survive an update
            p.write_text("# My project\n\n" + p.read_text() + "\ntrailing note\n")
            self.assertEqual(wire.upsert_marked_block(p, "world"), "updated")
            txt = p.read_text()
            self.assertIn("# My project", txt)
            self.assertIn("trailing note", txt)
            self.assertIn("world", txt)
            self.assertNotIn("hello", txt)
            self.assertEqual(txt.count("skyhook:start"), 1)

    def test_output_is_already_prettier_formatted(self):
        # Repos that run `prettier --check .` in CI failed on wire's output: Prettier
        # inlines short arrays and puts blank lines inside the HTML-comment markers.
        # Re-running wire on Prettier-formatted files must also leave them unchanged.
        with tempfile.TemporaryDirectory() as tmp:
            mcp = Path(tmp) / ".mcp.json"
            wire.merge_json_mcp(mcp, wire.portable_server())
            self.assertEqual(
                mcp.read_text(),
                '{\n  "mcpServers": {\n    "skyhook": {\n      "command": "skyhook",\n'
                '      "args": ["mcp"],\n      "alwaysLoad": true\n    }\n  }\n}\n',
            )
            md = Path(tmp) / "CLAUDE.md"
            md.write_text("# Project\n")
            wire.upsert_marked_block(md, "Use the graph.")
            self.assertEqual(
                md.read_text(),
                "# Project\n\n<!-- skyhook:start -->\n\nUse the graph.\n\n<!-- skyhook:end -->\n",
            )
            self.assertEqual(wire.upsert_marked_block(md, "Use the graph."), "unchanged")

    def test_toml_tagged_blocks_coexist_and_preserve_existing(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / "config.toml"
            cfg.write_text('[mcp_servers.other]\ncommand = "x"\n')
            wire.upsert_marked_block(cfg, "[mcp_servers.skyhook-a]\n", "toml", tag="a")
            wire.upsert_marked_block(cfg, "[mcp_servers.skyhook-b]\n", "toml", tag="b")
            txt = cfg.read_text()
            self.assertIn("mcp_servers.other", txt)
            self.assertIn("skyhook-a", txt)
            self.assertIn("skyhook-b", txt)
            self.assertEqual(txt.count("# skyhook:start:a"), 1)
            self.assertEqual(txt.count("# skyhook:start:b"), 1)

    def test_merge_json_preserves_other_servers_and_is_idempotent(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / ".mcp.json"
            p.write_text(json.dumps({"mcpServers": {"other": {"command": "x"}}}))
            srv = {"command": "skyhook", "args": ["mcp"], "alwaysLoad": True}
            self.assertEqual(wire.merge_json_mcp(p, srv), "updated")
            data = json.loads(p.read_text())
            self.assertIn("other", data["mcpServers"])
            self.assertIs(data["mcpServers"]["skyhook"]["alwaysLoad"], True)
            self.assertEqual(wire.merge_json_mcp(p, srv), "unchanged")


class WirePlanTests(unittest.TestCase):
    def test_build_plan_writes_all_three_agents(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "myrepo"
            repo.mkdir()
            home = root / "home"
            home.mkdir()
            codex = home / ".codex" / "config.toml"
            for action in wire.build_plan(repo, ["claude", "codex", "cursor"], home=home, codex_config=codex, mcp=True):
                action.run()

            # Claude Code
            mcp = json.loads((repo / ".mcp.json").read_text())
            self.assertEqual(mcp["mcpServers"]["skyhook"]["command"], "skyhook")
            self.assertIs(mcp["mcpServers"]["skyhook"]["alwaysLoad"], True)
            self.assertEqual(mcp["mcpServers"]["skyhook"]["args"], ["mcp"])
            self.assertIn("skyhook:start", (repo / "CLAUDE.md").read_text())

            # Cursor (plain server, no alwaysLoad; owns a rule file)
            cmcp = json.loads((repo / ".cursor" / "mcp.json").read_text())
            self.assertIn("skyhook", cmcp["mcpServers"])
            self.assertNotIn("alwaysLoad", cmcp["mcpServers"]["skyhook"])
            self.assertIn("alwaysApply: true", (repo / ".cursor" / "rules" / "skyhook.mdc").read_text())

            # Codex: per-repo-named server in the (global) config, protocol in project AGENTS.md
            ctxt = codex.read_text()
            self.assertIn("mcp_servers.skyhook-myrepo", ctxt)
            self.assertIn("skyhook:start:myrepo", ctxt)
            self.assertIn("skyhook:start", (repo / "AGENTS.md").read_text())

    def test_claude_gets_the_stop_hook_once_and_keeps_other_hooks(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            settings = repo / ".claude" / "settings.json"
            settings.parent.mkdir()
            other = {"type": "command", "command": "lint-on-stop"}
            settings.write_text(json.dumps({"permissions": {"allow": ["Bash(ls)"]}, "hooks": {"Stop": [{"hooks": [other]}]}}))
            for _ in range(2):
                for action in wire.build_plan(repo, ["claude"], home=repo):
                    action.run()
            data = json.loads(settings.read_text())
            commands = [h["command"] for entry in data["hooks"]["Stop"] for h in entry["hooks"]]
            self.assertEqual(commands, ["lint-on-stop", "skyhook hook stop"])
            prompt = [h["command"] for entry in data["hooks"]["UserPromptSubmit"] for h in entry["hooks"]]
            self.assertEqual(prompt, ["skyhook hook prompt"])
            self.assertEqual(data["permissions"], {"allow": ["Bash(ls)"]})

    def test_claude_defaults_to_hooks_without_an_mcp_server(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            for action in wire.build_plan(repo, ["claude"], home=repo):
                action.run()
            self.assertFalse((repo / ".mcp.json").exists())
            claude_md = (repo / "CLAUDE.md").read_text()
            self.assertIn("Skyhook route", claude_md)
            self.assertNotIn("`route` tool", claude_md)

    def test_claude_registration_is_the_same_in_every_checkout(self):
        # .mcp.json is committed, so every clone and worktree of the repo reads the
        # same file. It must not name the checkout it happened to be generated in.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home"
            home.mkdir()
            written = []
            for checkout in ("Projects/shop", "worktrees/shop/task-0050d279"):
                repo = root / checkout
                repo.mkdir(parents=True)
                for action in wire.build_plan(repo, ["claude"], home=home, mcp=True):
                    action.run()
                text = (repo / ".mcp.json").read_text()
                self.assertNotIn(str(repo.resolve()), text)
                written.append(text)
            self.assertEqual(written[0], written[1])

    def test_codex_per_repo_servers_coexist(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home"
            home.mkdir()
            codex = home / ".codex" / "config.toml"
            for name in ("alpha", "beta"):
                r = root / name
                r.mkdir()
                for action in wire.build_plan(r, ["codex"], home=home, codex_config=codex, mcp=True):
                    action.run()
            ctxt = codex.read_text()
            self.assertIn("mcp_servers.skyhook-alpha", ctxt)
            self.assertIn("mcp_servers.skyhook-beta", ctxt)

    def test_codex_defaults_to_project_hooks_and_writes_nothing_global(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "myrepo"
            repo.mkdir()
            home = root / "home"
            codex = home / ".codex" / "config.toml"
            hooks = repo / ".codex" / "hooks.json"
            hooks.parent.mkdir()
            other = {"type": "command", "command": "notify-on-stop", "timeout": 1}
            hooks.write_text(json.dumps({"hooks": {"Stop": [{"hooks": [other]}]}}))
            plan = wire.build_plan(repo, ["codex"], home=home, codex_config=codex)
            self.assertFalse(any(action.global_ for action in plan))
            for _ in range(2):
                for action in plan:
                    action.run()
            self.assertFalse(codex.exists())
            data = json.loads(hooks.read_text())
            stop = [h["command"] for entry in data["hooks"]["Stop"] for h in entry["hooks"]]
            prompt = [h["command"] for entry in data["hooks"]["UserPromptSubmit"] for h in entry["hooks"]]
            self.assertEqual(stop, ["notify-on-stop", "skyhook hook stop"])
            self.assertEqual(prompt, ["skyhook hook prompt"])
            agents_md = (repo / "AGENTS.md").read_text()
            self.assertIn("Skyhook route", agents_md)
            self.assertNotIn("`route` tool", agents_md)

    def test_codex_with_mcp_also_registers_the_server(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "myrepo"
            repo.mkdir()
            codex = root / "home" / ".codex" / "config.toml"
            for action in wire.build_plan(repo, ["codex"], home=root / "home", codex_config=codex, mcp=True):
                action.run()
            self.assertIn("mcp_servers.skyhook-myrepo", codex.read_text())
            self.assertIn("`route` tool", (repo / "AGENTS.md").read_text())
            self.assertTrue((repo / ".codex" / "hooks.json").exists())

    def test_cli_dry_run_writes_nothing(self):
        from skyhook.cli import main

        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            self.assertEqual(main(["wire", "--repo", str(repo), "--agent", "claude", "--dry-run"]), 0)
            self.assertFalse((repo / ".mcp.json").exists())
            self.assertFalse((repo / "CLAUDE.md").exists())


if __name__ == "__main__":
    unittest.main()
