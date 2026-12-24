"""SCIP indexes: the bindings a compiler's indexer gives the calls it covers (skyhook.scip)."""
import os
import shutil
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

from skyhook import grammars, scip
from skyhook.config import default_config, load_config
from skyhook.graphstore import GraphStore
from skyhook.resolve import resolve_calls
from skyhook.scanner import scan_repo

# Written by scip-python for the sources beside it (see its README).
FIXTURE = Path(__file__).parent / "fixtures" / "scip" / "shop"


def _has_python():
    return grammars.get_language("Python", "") is not None


# --- a protobuf writer for the shapes the real fixture does not show ----------------

def _varint(n: int) -> bytes:
    out = bytearray()
    while True:
        byte = n & 0x7F
        n >>= 7
        if n:
            out.append(byte | 0x80)
        else:
            out.append(byte)
            return bytes(out)


def _len(number: int, payload: bytes) -> bytes:
    return _varint(number << 3 | 2) + _varint(len(payload)) + payload


def _int(number: int, value: int) -> bytes:
    return _varint(number << 3) + _varint(value)


def _occurrence(symbol: str, line: int, definition: bool = False, shape: str = "packed") -> bytes:
    out = b""
    if shape == "packed":
        out += _len(1, b"".join(_varint(v) for v in (line, 4, 10)))
    elif shape == "unpacked":
        out += b"".join(_int(1, v) for v in (line, 4, 10))
    elif shape == "single":
        out += _len(8, (_int(1, line) if line else b"") + _int(2, 4) + _int(3, 10))
    elif shape == "multi":
        out += _len(9, (_int(1, line) if line else b"") + _int(2, 4) + _int(3, line + 2) + _int(4, 1))
    elif shape == "typed-over-deprecated":
        out += _len(1, b"".join(_varint(v) for v in (99, 4, 10))) + _len(8, _int(1, line) + _int(3, 10))
    out += _len(2, symbol.encode())
    if definition:
        out += _int(3, 1)
    return out


def _document(path: str, occurrences) -> bytes:
    return _len(1, path.encode()) + b"".join(_len(2, occ) for occ in occurrences)


def _index(project_root: str, documents) -> bytes:
    return _len(1, _len(3, project_root.encode())) + b"".join(_len(2, doc) for doc in documents)


def _sym(descriptors: str) -> str:
    return f"scip-python python shop 1.0.0 {descriptors}"


class SymbolNameTests(unittest.TestCase):
    def test_the_last_descriptor_names_the_symbol(self):
        cases = {
            "scip-python python shop 1.0.0 `shop.ledger`/Ledger#add().": "add",
            "scip-python python shop 1.0.0 `shop.ledger`/Ledger#": "Ledger",
            "scip-python python shop 1.0.0 `shop.cart`/Cart#items.": "items",
            "scip-typescript npm web 2.1.0 src/`api.ts`/fetchBills().": "fetchBills",
            "semanticdb maven . . com/acme/Billing#total(+1).": "total",
            "rust-analyzer cargo acme 0.1.0 macros/vec!": "vec",
            "scip-python python shop 1.0.0 `shop.cart`/__init__:": "__init__",
            "scip-java maven com.acme  billing 1.0 com/acme/`Odd``Name`#": "Odd`Name",
        }
        for symbol, name in cases.items():
            self.assertEqual(scip.symbol_name(symbol), name, symbol)

    def test_locals_and_parameters_have_no_name(self):
        for symbol in (
            "local 12",
            "scip-python python shop 1.0.0 `shop.checkout`/checkout().(customer)",
            "scip-typescript npm web 2.1.0 src/`list.ts`/first().[T]",
            "scip-python python shop",  # cut short: no descriptors
        ):
            self.assertIsNone(scip.symbol_name(symbol), symbol)


class ReadIndexTests(unittest.TestCase):
    def test_the_fixture_from_scip_python_decodes(self):
        root, documents = scip.read_index((FIXTURE / "index.scip").read_bytes())
        self.assertTrue(root.startswith("file:///"), root)
        docs = {path: (defs, refs) for path, defs, refs in documents}
        self.assertIn("shop/checkout.py", docs)
        defs, refs = docs["shop/ledger.py"]
        self.assertIn((_sym("`shop.ledger`/Ledger#add()."), 4), defs)
        _defs, refs = docs["shop/checkout.py"]
        self.assertIn((_sym("`shop.ledger`/Ledger#add()."), 5), refs)
        self.assertIn(("scip-python python python-stdlib 3.11 builtins/str#strip().", 6), refs)

    def test_every_range_encoding_gives_the_start_line(self):
        shapes = ("packed", "unpacked", "single", "multi", "typed-over-deprecated")
        data = _index("file:///ci/build/shop", [
            _document("shop/a.py", [_occurrence(_sym(f"a/f{n}()."), 7, shape=shape) for n, shape in enumerate(shapes)]
                      + [_occurrence(_sym("a/zero()."), 0, shape="single"), _occurrence("local 3", 2)]),
        ])
        root, [(path, defs, refs)] = scip.read_index(data)
        self.assertEqual((root, path, defs), ("file:///ci/build/shop", "shop/a.py", []))
        self.assertEqual(refs, [(_sym(f"a/f{n}()."), 7) for n in range(len(shapes))] + [(_sym("a/zero()."), 0)])

    def test_definitions_are_told_from_references_by_their_role(self):
        data = _index("", [_document("a.py", [_occurrence(_sym("a/f()."), 1, definition=True), _occurrence(_sym("a/f()."), 5)])])
        _root, [(_path, defs, refs)] = scip.read_index(data)
        self.assertEqual((defs, refs), ([(_sym("a/f()."), 1)], [(_sym("a/f()."), 5)]))

    def test_concatenated_indexes_read_as_one(self):
        one = _index("file:///a", [_document("a.py", [_occurrence(_sym("a/f()."), 1, definition=True)])])
        two = _index("file:///a", [_document("b.py", [_occurrence(_sym("a/f()."), 3)])])
        _root, documents = scip.read_index(one + two)
        self.assertEqual([path for path, _d, _r in documents], ["a.py", "b.py"])

    def test_long_values_and_fields_it_does_not_know_are_read_past(self):
        long_name = _sym("a/" + "averyverylongname" * 12 + "().")  # a length over 127: a two-byte varint
        fixed64, fixed32 = _varint(6 << 3 | 1) + bytes(8), _varint(7 << 3 | 5) + bytes(4)
        unknown = _int(21, 300) + _len(22, b"\x00" * 200)  # field numbers over 15: two-byte keys
        occurrence = fixed64 + _occurrence(long_name, 3000, shape="single") + fixed32 + unknown
        relation = _len(4, _len(1, _sym("a/Base#").encode()) + _int(3, 1) + fixed32 + _int(9, 1))
        info = _len(1, _sym("a/Impl#").encode()) + _len(3, b"docs " * 40) + fixed64 + relation
        document = (_len(1, b"a.py") + fixed32 + _len(2, occurrence) + unknown + _len(3, info)
                    + _len(2, _occurrence("local 7", 9)) + _len(2, _occurrence(_sym("a/g()."), -1 & 0xFFFFFFFFFFFFFFFF)))
        data = unknown + _len(1, fixed64 + _len(3, b"file:///ci/a") + unknown) + fixed32 + _len(2, document)
        relationships = []
        root, [(path, defs, refs)] = scip.read_index(data, relationships)
        self.assertEqual((root, path, defs, refs), ("file:///ci/a", "a.py", [], [(long_name, 3000)]))
        self.assertEqual(relationships, [(_sym("a/Impl#"), _sym("a/Base#"), False, "a.py")])

    def test_a_truncated_index_is_an_error(self):
        data = (FIXTURE / "index.scip").read_bytes()
        for cut in (len(data) // 2, len(data) - 1):
            with self.subTest(cut=cut), self.assertRaises(ValueError):
                scip.read_index(data[:cut])
        with self.assertRaises(ValueError):
            scip.read_index(_index("", [_document("a.py", [])]) + b"\x80")  # ends inside a varint

    def test_a_field_longer_than_the_message_it_is_in_is_an_error(self):
        # Each message's own length is right, and the bytes its field claims are there, in what
        # follows it: read as its own, they would bind a call to whatever they hold.
        def over(number, payload, claimed):
            return _varint(number << 3 | 2) + _varint(claimed) + payload

        good = _occurrence(_sym("a/f()."), 4, definition=True)
        follows = _len(2, good) * 8  # in the document, after the message that is wrong
        documents = _len(2, _document("b.py", [good])) * 4  # in the index, after the document
        cases = {
            "an occurrence's symbol": _len(2, _document("a.py", [over(2, b"scip-python", 60)]) + follows),
            "an occurrence's number": _len(2, _document("a.py", [_len(2, _sym("a/f().").encode()) + _varint(3 << 3)
                                                                 + b"\x81"]) + follows),
            "a range's field": _len(2, _document("a.py", [_len(8, over(1, b"x", 40)) + _len(2, _sym("a/f().").encode())])
                                    + follows),
            "a symbol's field": _len(2, _len(1, b"a.py") + _len(3, over(1, _sym("a/Impl#").encode(), 120)) + follows),
            "a relationship's field": _len(2, _len(1, b"a.py") + _len(3, _len(1, _sym("a/Impl#").encode())
                                                                      + _len(4, over(1, b"Base", 60) + _int(3, 1)))
                                           + follows),
            "a document's field": _len(2, _len(1, b"a.py") + over(2, good, 90)) + documents,
            "the metadata's field": _len(1, over(3, b"file", 70)) + documents,
            # What follows reads as more of the message that is wrong, and nothing else fails.
            "a range's number": _len(2, _document("a.py", [_len(8, _varint(1 << 3) + b"\x81")
                                                           + _len(2, _sym("a/f().").encode())]) + follows),
            "an occurrence's fixed number": _len(2, _document("a.py", [_len(2, _sym("a/f().").encode())
                                                                       + _varint(6 << 3 | 1) + bytes(3)]) + follows),
            "a symbol's fixed number": _len(2, _len(1, b"a.py") + _len(3, _len(1, _sym("a/Impl#").encode())
                                                                       + _varint(6 << 3 | 1) + bytes(3)) + follows),
            "a document's fixed number": _len(2, _len(1, b"a.py") + _len(2, good) + _varint(7 << 3 | 5) + bytes(2))
                                         + documents,
            "a document's occurrence, over the next document": _len(2, _len(1, b"a.py")
                                                                    + over(2, good, len(good) + len(documents) // 4))
                                                               + documents,
            "the index's fixed number": _index("", [_document("a.py", [good])]) + _varint(5 << 3 | 1) + bytes(3),
        }
        for name, data in cases.items():
            with self.subTest(name), self.assertRaises(ValueError):
                scip.read_index(data, [])


def _git_init(root: Path) -> None:
    subprocess.run(["git", "init"], cwd=root, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def _edge(store: GraphStore, callee: str, src: str):
    """``(resolution, target path)`` of the one call to ``callee`` in ``src``."""
    rows = store.conn.execute(
        "SELECT c.resolution, tf.path FROM calls c JOIN files sf ON c.src_file_id=sf.id "
        "LEFT JOIN symbols t ON c.resolved_symbol_id=t.id LEFT JOIN files tf ON t.file_id=tf.id "
        "WHERE c.callee_name=? AND sf.path=? AND c.kind='call'",
        (callee, src),
    ).fetchall()
    assert len(rows) == 1, rows
    return rows[0][0], rows[0][1]


@unittest.skipUnless(_has_python(), "python grammar not installed")
class BindingTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name).resolve() / "shop"
        shutil.copytree(FIXTURE, self.root)
        _git_init(self.root)
        self._index_written_after_the_sources()

    def tearDown(self):
        self._tmp.cleanup()

    def _index_written_after_the_sources(self) -> None:
        later = time.time() + 60
        os.utime(self.root / "index.scip", (later, later))

    def _store(self, scip_paths=("index.scip",)) -> GraphStore:
        store = GraphStore(":memory:")
        store.build(scan_repo(self.root, default_config()), full=True)
        resolve_calls(store, repo_root=self.root, scip=list(scip_paths))
        return store

    def test_a_typed_call_takes_the_index_binding(self):
        ladder = GraphStore(":memory:")
        ladder.build(scan_repo(self.root, default_config()), full=True)
        resolve_calls(ladder)
        # Cart.add and Ledger.add, both imported: by name alone it stays unresolved.
        self.assertEqual(_edge(ladder, "add", "shop/checkout.py"), (None, None))
        ladder.close()

        store = self._store()
        self.assertEqual(_edge(store, "add", "shop/checkout.py"), ("scip", "shop/ledger.py"))
        self.assertEqual(_edge(store, "total", "shop/checkout.py"), ("scip", "shop/cart.py"))
        callers = store.callers_of("add")
        self.assertEqual([(c["path"], c["resolution"], c["approximate"]) for c in callers],
                         [("shop/checkout.py", "scip", False)])
        store.close()

    def test_a_library_call_does_not_bind_to_a_repo_namesake(self):
        ladder = GraphStore(":memory:")
        ladder.build(scan_repo(self.root, default_config()), full=True)
        resolve_calls(ladder)
        # `customer.strip()` is str.strip; by name it lands in shop/text.py.
        self.assertEqual(_edge(ladder, "strip", "shop/checkout.py")[1], "shop/text.py")
        ladder.close()

        store = self._store()
        self.assertEqual(_edge(store, "strip", "shop/checkout.py"), (None, None))
        store.close()

    def test_no_index_leaves_the_ladder_alone(self):
        store = self._store(scip_paths=())
        self.assertEqual(_edge(store, "add", "shop/checkout.py"), (None, None))
        self.assertEqual(store.conn.execute("SELECT COUNT(*) FROM scip_refs").fetchone()[0], 0)
        store.close()

    def test_a_file_newer_than_the_index_is_left_to_the_ladder(self):
        later = time.time() + 120
        os.utime(self.root / "shop" / "checkout.py", (later, later))
        store = self._store()
        self.assertEqual(_edge(store, "add", "shop/checkout.py"), (None, None))
        self.assertEqual(_edge(store, "strip", "shop/checkout.py")[1], "shop/text.py")
        store.close()

    def test_an_unreadable_index_is_skipped(self):
        (self.root / "index.scip").write_bytes((FIXTURE / "index.scip").read_bytes()[:500])
        self._index_written_after_the_sources()
        store = self._store()
        self.assertEqual(_edge(store, "add", "shop/checkout.py"), (None, None))
        store.close()


@unittest.skipUnless(_has_python(), "python grammar not installed")
class WorkspaceTests(unittest.TestCase):
    """The index follows the working tree: read again when it changes, and a
    source file edited since it was written gets nothing from it."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name).resolve() / "shop"
        shutil.copytree(FIXTURE, self.root)
        _git_init(self.root)
        later = time.time() + 60
        os.utime(self.root / "index.scip", (later, later))

    def tearDown(self):
        self._tmp.cleanup()

    def _graph(self):
        from skyhook.workspace import ensure_graph

        cfg = load_config(self.root, None)
        db, _changed = ensure_graph(self.root, cfg, self.root / ".skyhook")
        return GraphStore(str(db), read_only=True)

    def test_an_edit_after_the_index_hands_that_file_back_to_the_ladder(self):
        store = self._graph()
        self.assertEqual(_edge(store, "add", "shop/checkout.py"), ("scip", "shop/ledger.py"))
        store.close()
        path = self.root / "shop" / "checkout.py"
        path.write_text("# Checkout.\n" + path.read_text(encoding="utf-8"), encoding="utf-8")
        store = self._graph()
        self.assertEqual(_edge(store, "add", "shop/checkout.py"), (None, None))
        self.assertEqual(_edge(store, "total", "shop/checkout.py")[0], "imported")
        store.close()

    def test_a_file_only_touched_keeps_its_bindings(self):
        store = self._graph()
        store.close()
        later = time.time() + 120
        os.utime(self.root / "shop" / "checkout.py", (later, later))
        (self.root / "shop" / "text.py").write_text('def strip(value):\n    return value.rstrip("$ ")\n', encoding="utf-8")
        store = self._graph()
        self.assertEqual(_edge(store, "add", "shop/checkout.py"), ("scip", "shop/ledger.py"))
        # text.py changed since the index: it no longer vouches that `strip` is not its own.
        self.assertEqual(_edge(store, "strip", "shop/checkout.py")[1], "shop/text.py")
        store.close()

    def test_a_new_index_is_read_without_a_source_change(self):
        index = self.root / "index.scip"
        saved = index.read_bytes()
        index.unlink()
        store = self._graph()
        self.assertEqual(_edge(store, "add", "shop/checkout.py"), (None, None))
        store.close()
        index.write_bytes(saved)
        later = time.time() + 60
        os.utime(index, (later, later))
        store = self._graph()
        self.assertEqual(_edge(store, "add", "shop/checkout.py"), ("scip", "shop/ledger.py"))
        store.close()


@unittest.skipUnless(_has_python(), "python grammar not installed")
class PackageIndexTests(unittest.TestCase):
    def test_documents_relative_to_the_package_the_indexer_ran_in(self):
        # Indexed in CI inside web/: the root names the CI machine, paths are web-relative.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            _git_init(root)
            src = root / "web" / "src"
            src.mkdir(parents=True)
            (src / "dates.py").write_text("def label(day):\n    return str(day)\n", encoding="utf-8")
            (src / "money.py").write_text("def label(cents):\n    return f'{cents / 100:.2f}'\n", encoding="utf-8")
            (src / "report.py").write_text("def row(entry):\n    return label(entry.cents)\n", encoding="utf-8")
            target = "scip-python python web 1.0.0 `src.money`/label()."
            (root / "web" / "index.scip").write_bytes(_index("file:///home/runner/work/acme/web", [
                _document("src/money.py", [_occurrence(target, 0, definition=True)]),
                _document("src/dates.py", [_occurrence("scip-python python web 1.0.0 `src.dates`/label().", 0, definition=True)]),
                _document("src/report.py", [_occurrence(target, 1)]),
            ]))
            later = time.time() + 60
            os.utime(root / "web" / "index.scip", (later, later))
            store = GraphStore(":memory:")
            store.build(scan_repo(root, default_config()), full=True)
            resolve_calls(store, repo_root=root, scip=["web/index.scip"])
            self.assertEqual(_edge(store, "label", "web/src/report.py"), ("scip", "web/src/money.py"))
            store.close()

    def test_two_definitions_named_on_one_line_bind_nothing(self):
        # `run(run)` with each `run` a different function: the index does not say which call is which.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            _git_init(root)
            (root / "jobs.py").write_text("def run(job):\n    return job\n", encoding="utf-8")
            (root / "tasks.py").write_text("def run(task):\n    return task\n", encoding="utf-8")
            (root / "main.py").write_text("def main():\n    return run(run)\n", encoding="utf-8")
            jobs, tasks = "scip-python python app 1 jobs/run().", "scip-python python app 1 tasks/run()."
            (root / "index.scip").write_bytes(_index("", [
                _document("jobs.py", [_occurrence(jobs, 0, definition=True)]),
                _document("tasks.py", [_occurrence(tasks, 0, definition=True)]),
                _document("main.py", [_occurrence(jobs, 1), _occurrence(tasks, 1)]),
            ]))
            later = time.time() + 60
            os.utime(root / "index.scip", (later, later))
            store = GraphStore(":memory:")
            store.build(scan_repo(root, default_config()), full=True)
            resolve_calls(store, repo_root=root, scip=["index.scip"])
            resolutions = {row[0] for row in store.conn.execute("SELECT resolution FROM calls WHERE callee_name='run'")}
            self.assertNotIn("scip", resolutions)
            store.close()


class ConfigTests(unittest.TestCase):
    def test_graph_scip_lists_index_paths(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.assertEqual(load_config(root, None).graph.scip, ["index.scip"])
            (root / ".skyhook").mkdir()
            (root / ".skyhook" / "config.yaml").write_text(
                "graph:\n  scip:\n    - web/index.scip\n    - api/index.scip\n", encoding="utf-8")
            self.assertEqual(load_config(root, None).graph.scip, ["web/index.scip", "api/index.scip"])
            (root / ".skyhook" / "config.yaml").write_text("graph:\n  scip: []\n", encoding="utf-8")
            self.assertEqual(load_config(root, None).graph.scip, [])



def _repo_with_index(tmp: str, files, documents, index_paths=("index.scip",), project_root=""):
    """A git repo of ``files`` and SCIP indexes written after them; ``documents``
    maps each index path to its documents."""
    root = Path(tmp).resolve()
    _git_init(root)
    for rel, text in files.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text, encoding="utf-8")
    later = time.time() + 60
    for rel in index_paths:
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_bytes(_index(project_root, documents[rel]))
        os.utime(root / rel, (later, later))
    return root


def _resolved(root: Path, index_paths=("index.scip",)) -> GraphStore:
    store = GraphStore(":memory:")
    store.build(scan_repo(root, default_config()), full=True)
    resolve_calls(store, repo_root=root, scip=list(index_paths))
    return store


@unittest.skipUnless(_has_python(), "python grammar not installed")
class SharedLineTests(unittest.TestCase):
    FILES = {
        "repo.py": "class Repo:\n    def save(self):\n        return 1\n",
        "other.py": "class Other:\n    def save(self):\n        return 2\n",
    }
    SAVE = "scip-python python app 1 repo/Repo#save()."

    def _calls(self, line: str, refs: int):
        with tempfile.TemporaryDirectory() as tmp:
            files = dict(self.FILES, **{"main.py": f"def main(repo, x):\n    {line}\n"})
            root = _repo_with_index(tmp, files, {"index.scip": [
                _document("repo.py", [_occurrence(self.SAVE, 1, definition=True)]),
                _document("main.py", [_occurrence(self.SAVE, 1) for _ in range(refs)]),
            ]})
            store = _resolved(root)
            rows = store.conn.execute(
                "SELECT c.resolution FROM calls c JOIN files f ON c.src_file_id=f.id "
                "WHERE f.path='main.py' AND c.callee_name='save'"
            ).fetchall()
            store.close()
            return [row[0] for row in rows]

    def test_a_call_with_no_reference_of_its_own_does_not_borrow_one(self):
        # The index saw `repo.save` only: `x` is untyped, so which call it means is unknown.
        self.assertNotIn("scip", self._calls("repo.save(); x.save()", refs=1))

    def test_one_reference_for_each_call_binds_them_all(self):
        self.assertEqual(self._calls("repo.save(); repo.save()", refs=2), ["scip", "scip"])


@unittest.skipUnless(_has_python(), "python grammar not installed")
class DuplicateDefinitionTests(unittest.TestCase):
    F = "scip-python python shop 1.0.0 `a`/f()."
    FILES = {
        "p1/a.py": "def f():\n    return 1\n",
        "p2/a.py": "def f():\n    return 2\n",
        "p2/b.py": "def g():\n    return f()\n",
        "p3/c.py": "def h():\n    return f()\n",
    }

    def _store(self, tmp, indexes):
        documents = {
            "p1/index.scip": [_document("a.py", [_occurrence(self.F, 0, definition=True)])],
            "p2/index.scip": [_document("a.py", [_occurrence(self.F, 0, definition=True)]),
                              _document("b.py", [_occurrence(self.F, 1)])],
            "p3/index.scip": [_document("c.py", [_occurrence(self.F, 1)])],
        }
        root = _repo_with_index(tmp, self.FILES, documents, index_paths=indexes, project_root="file:///ci/build")
        return _resolved(root, indexes)

    def test_a_symbol_two_indexes_define_binds_within_the_referring_index(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = self._store(tmp, ("p1/index.scip", "p2/index.scip"))
            self.assertEqual(_edge(store, "f", "p2/b.py"), ("scip", "p2/a.py"))
            store.close()

    def test_a_symbol_defined_in_two_other_indexes_binds_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = self._store(tmp, ("p1/index.scip", "p2/index.scip", "p3/index.scip"))
            self.assertNotEqual(_edge(store, "f", "p3/c.py")[0], "scip")
            store.close()


@unittest.skipUnless(_has_python(), "python grammar not installed")
class MovedIndexTests(unittest.TestCase):
    """An index copied from another checkout of the same commit, whose indexer ran in a
    package of that checkout: its root names the other checkout."""
    F = "scip-python python shop 1.0.0 `a`/f()."
    FILES = {
        "web/a.py": "def f():\n    return 1\n",
        "web/b.py": "def g():\n    return f()\n",
        "a.py": "def f():\n    return 2\n",
    }

    def test_the_package_it_ran_in_is_found_from_the_end_of_its_root(self):
        with tempfile.TemporaryDirectory() as tmp:
            documents = {"index.scip": [
                _document("a.py", [_occurrence(self.F, 0, definition=True)]),
                _document("b.py", [_occurrence(self.F, 1)]),
            ]}
            root = _repo_with_index(tmp, self.FILES, documents,
                                    project_root="file:///maps/shop/1a2b3c4d5e6f/tree/web")
            store = _resolved(root)
            self.assertEqual(_edge(store, "f", "web/b.py"), ("scip", "web/a.py"))
            store.close()

    def test_an_end_that_names_no_more_files_than_the_index_place_does_not_win(self):
        with tempfile.TemporaryDirectory() as tmp:
            files = dict(self.FILES, **{"b.py": "def g():\n    return f()\n"})
            documents = {"index.scip": [
                _document("a.py", [_occurrence(self.F, 0, definition=True)]),
                _document("b.py", [_occurrence(self.F, 1)]),
            ]}
            root = _repo_with_index(tmp, files, documents, project_root="file:///maps/shop/tree/web")
            store = _resolved(root)
            self.assertEqual(_edge(store, "f", "b.py"), ("scip", "a.py"))
            store.close()


@unittest.skipUnless(_has_python(), "python grammar not installed")
class BadIndexTests(unittest.TestCase):
    FILES = {
        "money.py": "def cents(value):\n    return int(value * 100)\n",
        "main.py": "def main(v):\n    return cents(v)\n",
    }
    CENTS = "scip-python python app 1 money/cents()."

    def test_an_out_of_range_line_is_skipped_and_the_rest_still_binds(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = _repo_with_index(tmp, self.FILES, {"index.scip": [
                _document("money.py", [_occurrence(self.CENTS, 0, definition=True)]),
                # A negative int32 is a ten-byte varint.
                _document("main.py", [_occurrence(self.CENTS, 2 ** 64 - 1), _occurrence(self.CENTS, 1)]),
            ]})
            store = _resolved(root)
            self.assertEqual(_edge(store, "cents", "main.py"), ("scip", "money.py"))
            store.close()

    def test_an_index_that_fails_to_read_leaves_the_ladder_and_is_not_read_again(self):
        from unittest import mock

        with tempfile.TemporaryDirectory() as tmp:
            root = _repo_with_index(tmp, self.FILES, {"index.scip": [
                _document("money.py", [_occurrence(self.CENTS, 0, definition=True)]),
                _document("main.py", [_occurrence(self.CENTS, 1)]),
            ]})
            store = GraphStore(":memory:")
            store.build(scan_repo(root, default_config()), full=True)
            with mock.patch.object(scip, "read_index", side_effect=RuntimeError("bad index")) as reader:
                resolve_calls(store, repo_root=root, scip=["index.scip"])
                self.assertEqual(_edge(store, "cents", "main.py")[0], "global")
                self.assertFalse(scip.changed(store, root, ["index.scip"]))
                resolve_calls(store, repo_root=root, scip=["index.scip"])
                self.assertEqual(reader.call_count, 1)
            store.close()


@unittest.skipUnless(_has_python(), "python grammar not installed")
class LateFileTests(unittest.TestCase):
    def test_a_file_the_index_covers_that_arrives_later_takes_its_bindings(self):
        from skyhook.workspace import ensure_graph

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve() / "shop"
            shutil.copytree(FIXTURE, root)
            _git_init(root)
            later = time.time() + 60
            os.utime(root / "index.scip", (later, later))
            ledger = root / "shop" / "ledger.py"
            saved = ledger.read_text(encoding="utf-8")
            ledger.unlink()
            cfg = load_config(root, None)
            ensure_graph(root, cfg, root / ".skyhook")
            # Restored as the index saw it (`git stash pop`, a branch switch back).
            ledger.write_text(saved, encoding="utf-8")
            db, _changed = ensure_graph(root, cfg, root / ".skyhook")
            store = GraphStore(str(db), read_only=True)
            self.assertEqual(_edge(store, "add", "shop/checkout.py"), ("scip", "shop/ledger.py"))
            store.close()

    def test_a_file_that_arrives_newer_than_the_index_is_left_to_the_ladder(self):
        from skyhook.workspace import ensure_graph

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve() / "shop"
            shutil.copytree(FIXTURE, root)
            _git_init(root)
            later = time.time() + 60
            os.utime(root / "index.scip", (later, later))
            ledger = root / "shop" / "ledger.py"
            saved = ledger.read_text(encoding="utf-8")
            ledger.unlink()
            cfg = load_config(root, None)
            ensure_graph(root, cfg, root / ".skyhook")
            ledger.write_text(saved.replace("len(self.entries)", "len(self.entries) - 1"), encoding="utf-8")
            newer = later + 60
            os.utime(ledger, (newer, newer))
            db, _changed = ensure_graph(root, cfg, root / ".skyhook")
            store = GraphStore(str(db), read_only=True)
            self.assertNotEqual(_edge(store, "add", "shop/checkout.py")[0], "scip")
            store.close()


if __name__ == "__main__":
    unittest.main()
