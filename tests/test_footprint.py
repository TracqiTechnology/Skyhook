"""`skyhook route --wide` and `skyhook impact`'s alsoChange: the files a large change touches."""
import io
import json
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

from skyhook import grammars
from skyhook.cli import _hook_store, main
from skyhook.config import load_config
from skyhook.footprint import co_changed, next_files, reaching_files
from skyhook.workspace import generated_map


try:
    import mcp  # noqa: F401

    _HAS_MCP = sys.version_info >= (3, 10)
except ImportError:
    _HAS_MCP = False


def _has_python():
    return grammars.get_language("Python", "") is not None


def _git(root: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=root, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def _commit(root: Path, files, message: str) -> None:
    """Write each ``{path: text}`` and commit them together."""
    for path, text in files.items():
        target = root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
    _git(root, "add", *files)
    _git(root, "commit", "-q", "-m", message)


def _touch(root: Path, paths, message: str) -> None:
    """Append a comment to each path and commit them together."""
    files = {p: (root / p).read_text(encoding="utf-8") + f"# {message}\n" for p in paths}
    _commit(root, files, message)


def _repo(root: Path) -> None:
    """A ledger app whose history couples ledger.py with export.py, and a palette
    used by 45 screens, more files than a route lists."""
    _git(root, "init", "-q")
    _git(root, "config", "user.email", "t@example.com")
    _git(root, "config", "user.name", "t")
    screens = {
        f"app/screens/screen_{n:02d}.py": (
            "from app.theme.palette import accent_colour\n\n\n"
            f"def render_screen_{n:02d}(canvas):\n"
            f"    # paint the screen header in the palette accent colour\n"
            f"    return canvas.fill(accent_colour('screen {n:02d} header'))\n"
        )
        for n in range(45)
    }
    _commit(root, {
        "README.md": "# Ledger\n",
        "app/__init__.py": "",
        "app/theme/__init__.py": "",
        "app/theme/palette.py": "def accent_colour(role):\n    # palette accent colour for a role\n    return '#E8A80E'\n",
        "app/screens/__init__.py": "",
        **screens,
        "app/ledger.py": "def post_entry(book, entry):\n    return book.append(entry)\n",
        "app/export.py": "def export_rows(book):\n    return list(book)\n",
        "app/audit.py": "from app.ledger import post_entry\n\n\ndef audit(book, entry):\n    return post_entry(book, entry)\n",
        "app/unrelated.py": "def ping():\n    return 1\n",
    }, "init")
    for n in range(3):
        _touch(root, ["app/ledger.py", "app/export.py"], f"ledger and export {n}")
    _touch(root, ["app/ledger.py", "app/unrelated.py"], "ledger and unrelated")
    # A sweep touches everything at once: it says nothing about what goes together.
    _touch(root, ["app/ledger.py", *screens], "sweep")
    with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
        assert main(["graph", "build", "--repo", str(root)]) == 0


@unittest.skipUnless(_has_python(), "python grammar not installed")
class FootprintTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        cls.root = Path(cls._tmp.name).resolve()
        _repo(cls.root)

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()

    def setUp(self):
        _git(self.root, "checkout", "-q", "--", ".")

    def _store(self):
        return _hook_store(self.root)

    def test_files_that_change_together_rank_by_how_often(self):
        store = self._store()
        try:
            ranked = co_changed(store, self.root, ["app/ledger.py"])
        finally:
            store.close()
        self.assertEqual(ranked[:2], ["app/export.py", "app/unrelated.py"])

    def test_a_sweep_commit_is_not_a_coupling(self):
        store = self._store()
        try:
            ranked = co_changed(store, self.root, ["app/ledger.py"])
        finally:
            store.close()
        self.assertFalse([p for p in ranked if p.startswith("app/screens/")], ranked)

    def test_files_whose_code_calls_into_the_seeds_are_reached(self):
        store = self._store()
        try:
            reached = reaching_files(store, ["app/ledger.py"])
        finally:
            store.close()
        self.assertIn("app/audit.py", reached)
        self.assertNotIn("app/ledger.py", reached)

    def test_next_files_leave_out_what_already_changed(self):
        store = self._store()
        try:
            ranked = next_files(store, self.root, ["app/ledger.py"])
        finally:
            store.close()
        self.assertNotIn("app/ledger.py", ranked)
        self.assertEqual(set(ranked[:2]), {"app/export.py", "app/audit.py"})

    def _route(self, *extra):
        out = io.StringIO()
        with redirect_stdout(out), redirect_stderr(io.StringIO()):
            rc = main(["route", "--repo", str(self.root), "--task",
                       "Restyle every screen header with the new palette accent colour", "--format", "json", *extra])
        self.assertEqual(rc, 0)
        return json.loads(out.getvalue())

    def test_a_wide_route_lists_past_twenty_files(self):
        route = self._route("--wide")
        screens = [p for p in route["footprint"]["files"] if p.startswith("app/screens/screen_")]
        self.assertEqual(len(screens), 45)
        self.assertLessEqual(len(route["likelyEditTargets"]), 20)

    def test_a_wide_route_takes_a_file_count(self):
        self.assertEqual(len(self._route("--wide", "25")["footprint"]["files"]), 25)

    def test_a_route_without_wide_has_no_footprint(self):
        self.assertNotIn("footprint", self._route())

    def test_impact_lists_the_files_that_usually_change_with_the_diff(self):
        path = self.root / "app" / "ledger.py"
        path.write_text(path.read_text(encoding="utf-8").replace("append(entry)", "append(dict(entry))"), encoding="utf-8")
        out = io.StringIO()
        with redirect_stdout(out), redirect_stderr(io.StringIO()):
            self.assertEqual(main(["impact", "--repo", str(self.root), "--json"]), 0)
        also = json.loads(out.getvalue())["alsoChange"]
        self.assertIn("app/export.py", also[:2])
        self.assertNotIn("app/ledger.py", also)

    def test_impact_text_names_them(self):
        path = self.root / "app" / "ledger.py"
        path.write_text(path.read_text(encoding="utf-8").replace("append(entry)", "append(dict(entry))"), encoding="utf-8")
        out = io.StringIO()
        with redirect_stdout(out), redirect_stderr(io.StringIO()):
            self.assertEqual(main(["impact", "--repo", str(self.root)]), 0)
        text = out.getvalue()
        self.assertIn("Files that usually change with these:", text)
        self.assertIn("  - app/export.py", text.split("Files that usually change with these:")[1])


    def _mcp(self, tool, arguments):
        import asyncio

        from skyhook.mcp_server import build_server

        data = generated_map(self.root, load_config(self.root, None), self.root / ".skyhook" / "graph.db")  # as `skyhook mcp` does
        store = self._store()
        server = build_server(store, map_data=data, repo_root=str(self.root))

        async def run():
            res = await server.call_tool(tool, arguments)
            content = res[0] if isinstance(res, tuple) else res
            return json.loads(content[0].text)

        try:
            return asyncio.run(run())
        finally:
            store.close()

    @unittest.skipUnless(_HAS_MCP, "mcp extra not installed / py<3.10")
    def test_the_mcp_route_lists_the_footprint_when_asked(self):
        task = "Restyle every screen header with the new palette accent colour"
        self.assertNotIn("footprint", self._mcp("route", {"task": task}))
        files = self._mcp("route", {"task": task, "wide": True})["footprint"]
        self.assertGreater(len([p for p in files if p.startswith("app/screens/screen_")]), 20)

    @unittest.skipUnless(_HAS_MCP, "mcp extra not installed / py<3.10")
    def test_the_mcp_impact_lists_what_usually_changes_with_the_diff(self):
        path = self.root / "app" / "ledger.py"
        path.write_text(path.read_text(encoding="utf-8").replace("append(entry)", "append(dict(entry))"), encoding="utf-8")
        self.assertIn("app/export.py", self._mcp("impact", {})["alsoChange"][:2])



@unittest.skipUnless(grammars.get_language("Kotlin", "") is not None, "kotlin grammar not installed")
class KotlinImportTests(unittest.TestCase):
    def test_a_file_importing_any_name_from_a_changed_files_package_is_reached(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            _git(root, "init", "-q")
            _git(root, "config", "user.email", "t@example.com")
            _git(root, "config", "user.name", "t")
            _commit(root, {
                "src/ui/theme/Colors.kt": "package ui.theme\n\nval Amber = 0xE8A80E\n\nfun accent(): Int = Amber\n",
                "src/ui/screens/Logger.kt": (
                    "package ui.screens\n\nimport ui.theme.Amber\n\nclass Logger {\n    val tint = Amber\n}\n"
                ),
                "src/ui/screens/Plain.kt": "package ui.screens\n\nclass Plain {\n    val tint = 1\n}\n",
            }, "init")
            with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                self.assertEqual(main(["graph", "build", "--repo", str(root)]), 0)
            store = _hook_store(root)
            try:
                reached = reaching_files(store, ["src/ui/theme/Colors.kt"])
            finally:
                store.close()
            self.assertEqual(reached, ["src/ui/screens/Logger.kt"])


if __name__ == "__main__":
    unittest.main()
