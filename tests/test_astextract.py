import time
import unittest
from unittest import mock

from skyhook import grammars, kotlin
from skyhook.astextract import extract_file


def _has(lang):
    return grammars.get_language(lang, "") is not None


@unittest.skipUnless(_has("Python"), "python grammar not installed")
class GrammarQueryCacheTests(unittest.TestCase):
    def test_reuses_compiled_query_for_same_language_and_source(self):
        first = grammars.compile_query("Python", "(module) @root")
        repeated = grammars.compile_query("Python", "(module) @root")
        different = grammars.compile_query("Python", "(module) @file")

        self.assertIsNotNone(first)
        self.assertIs(first, repeated)
        self.assertIsNot(first, different)


@unittest.skipUnless(_has("Python"), "python grammar not installed")
class AstExtractPythonTests(unittest.TestCase):
    SRC = b"import os\nfrom a.b import c\ndef foo(x):\n    return bar(x)\nclass A:\n    def run(self):\n        return foo(1)\n"

    def test_defs_with_scope_and_method(self):
        fa = extract_file("m.py", "Python", self.SRC)
        self.assertTrue(fa.parsed)
        names = {(d.name, d.structural_kind, d.scope) for d in fa.defs}
        self.assertIn(("foo", "function", None), names)
        self.assertIn(("A", "class", None), names)
        self.assertIn(("run", "method", "A"), names)

    def test_calls_and_imports(self):
        fa = extract_file("m.py", "Python", self.SRC)
        callees = {c.callee_name for c in fa.calls}
        self.assertIn("bar", callees)
        self.assertIn("foo", callees)
        self.assertIn("os", [i.target for i in fa.imports])
        self.assertIn("a.b", [i.target for i in fa.imports])
        # call enclosing scope
        bar_call = next(c for c in fa.calls if c.callee_name == "bar")
        self.assertEqual(bar_call.enclosing, "foo")


@unittest.skipUnless(_has("Swift"), "swift grammar not installed")
class AstExtractSwiftTests(unittest.TestCase):
    def test_swift_class_method_call(self):
        src = b"import UIKit\nclass FooView {\n    func render() { bar() }\n}\nfunc bar() {}\n"
        fa = extract_file("F.swift", "Swift", src)
        names = {(d.name, d.structural_kind, d.scope) for d in fa.defs}
        self.assertIn(("FooView", "class", None), names)
        self.assertIn(("render", "method", "FooView"), names)
        self.assertIn("UIKit", [i.target for i in fa.imports])
        self.assertIn("bar", {c.callee_name for c in fa.calls})


@unittest.skipUnless(_has("Kotlin"), "kotlin grammar not installed")
class KotlinTheGrammarRejectsTests(unittest.TestCase):
    """Valid Kotlin that ends in a parse error, and took the whole class with it."""

    def defs(self, body):
        source = "package shop\n\nclass Till(val open: Int) {\n" + body + "\n    private fun count(tag: String) = 1\n}\n\nfun top() = 2\n"
        found = extract_file("Till.kt", "Kotlin", source.encode())
        self.assertIn(("count", "Till", "method", source[:source.index("fun count")].count("\n") + 1),
                      [(d.name, d.scope, d.structural_kind, d.start_line) for d in found.defs], body)
        self.assertIn(("top", None), [(d.name, d.scope) for d in found.defs], body)
        return found

    def test_a_modifier_used_as_a_name(self):
        found = self.defs("    fun one(x: Int) {\n        val open = Page()\n        open.close(1)\n        open(2)\n        internal = x\n        run { public -> x }\n    }")
        self.assertEqual([(c.callee_name, c.qualifier) for c in found.calls if c.kind == "call" and c.callee_name in ("close", "open")], [("close", "open"), ("open", None)])
        self.assertEqual([d.signature for d in found.defs if d.name == "one"], ["fun one(x: Int) {"])

    def test_set_and_get_called_below_a_property(self):
        found = self.defs("    fun one() {\n        val seen = Seen()\n        set(page(1), 2)\n        val next = seen\n        get(next)\n    }")
        self.assertEqual([c.callee_name for c in found.calls if c.callee_name in ("set", "get")], ["set", "get"])

    def test_a_class_body_that_ends_on_its_members_line(self):
        found = self.defs("    val a = object : Clock { override fun now() = 5 }\n    class Tray { fun pull() { count(\"}\") } }\n    interface Lid { fun lift(): Int }")
        self.assertEqual({(d.name, d.scope) for d in found.defs if d.name in ("pull", "lift")}, {("pull", "Tray"), ("lift", "Lid")})

    def test_the_accessors_of_a_property_are_left_as_they_are(self):
        self.defs("    var a: Int = 1\n        get() = field + 1\n        set(value) { field = value }\n    var b = 2\n        private set\n    fun two() { open.close() }")

    def called(self, body):
        return [(c.callee_name, c.qualifier, c.enclosing, c.line - 3) for c in self.defs(body).calls if c.kind == "call"]

    def test_a_modifier_that_ends_its_line(self):
        self.assertIn(("next", None, "one", 6), self.called(
            "    fun one(kind: String): String? {\n        val text = when (kind) {\n            \"inline\" -> inline\n"
            "            else -> value\n        }\n        next(text)\n    }"))

    def test_a_suspending_lambda(self):
        calls = self.called("    fun one(): suspend () -> Unit {\n        val seed = first()\n        return if (seed) suspend {\n            restore(seed)\n        } else suspend { skip() }\n    }")
        self.assertLessEqual({("first", None, "one", 2), ("suspend", None, "one", 3), ("restore", None, "one", 4), ("skip", None, "one", 5)}, set(calls))

    def test_where_as_a_name(self):
        found = self.defs("    fun one() {\n        val where = parts()\n        where += \"EXISTS (SELECT 1)\"\n        where.add(last())\n        join(where)\n    }\n"
                          "    fun <T> two(item: T) where T : Page, T : Cloneable { page(item) }")
        self.assertEqual([(c.callee_name, c.qualifier, c.enclosing) for c in found.calls if c.kind == "call"],
                         [("parts", None, "one"), ("add", "where", "one"), ("last", None, "one"), ("join", None, "one"), ("page", None, "two")])

    def test_a_second_catch_on_its_own_line(self):
        for name, catch in (("below", "\n        catch (e: Late) { retry() } // once\n        catch (e: Lost) { drop() }\n        finally { close() }"),
                            ("after the brace", " catch (e: Late) { retry() }\n        /* or else */\n        catch(e: Lost) { drop() }\n        finally { close() }")):
            with self.subTest(name):
                calls = self.called("    fun one() {\n        try { load() }" + catch + "\n        next()\n    }")
                self.assertEqual([c[0] for c in calls], ["load", "retry", "drop", "close", "next"])
                self.assertEqual({c[2] for c in calls}, {"one"})
                self.assertEqual([c[3] for c in calls], [2, 3, 4, 5, 6] if name == "below" else [2, 2, 4, 5, 6])

    def test_a_second_catch_at_the_start_of_its_line(self):
        source = b"fun load() = try { fetch() }\ncatch (e: Late) { retry() }\ncatch (e: Lost) { drop() }\n\nfun next() = pull()\n"
        found = extract_file("Load.kt", "Kotlin", source)
        self.assertEqual([(d.name, d.start_line) for d in found.defs], [("load", 1), ("next", 5)])
        self.assertEqual([(c.callee_name, c.line, c.enclosing) for c in found.calls if c.kind == "call"],
                         [("fetch", 1, "load"), ("retry", 2, "load"), ("drop", 3, "load"), ("pull", 5, "next")])

    def test_an_accessor_after_a_semicolon(self):
        found = self.defs("    var peak = level(); private set\n    var next: Int = 1; get() = field + step(); set(v) { field = v }\n    fun one() { val a = 1; set(a) }")
        self.assertEqual([d.name for d in found.defs if d.structural_kind == "field"], ["open", "peak", "next"])
        self.assertLessEqual({"level", "step", "set"}, {c.callee_name for c in found.calls if c.kind == "call"})

    def test_a_loop_that_is_all_an_if_does(self):
        for loop in ("for (car in cars) car.go(lap, 1)", "for ((id, car) in cars) car.go(id, 1)", "for(car: Car in cars) car.go(lap, 1)", "while (more(lap)) car.go(lap, 1)"):
            for before in ("if (ready(a) < 1) ", "if(ready(a))", "if (ready(a)) stop() else "):
                with self.subTest(before + loop):
                    calls = self.called("    fun one(a: Int) {\n        " + before + loop + "\n        next()\n    }")
                    self.assertIn(("go", "car", "one", 2), calls)
                    self.assertIn(("ready", None, "one", 2), calls)
                    self.assertIn(("next", None, "one", 3), calls)

    def test_a_guard_on_a_when_branch(self):
        calls = self.called("    fun one(o: Outcome) {\n        when (o) {\n            is Outcome.Failed if o.retried(1) -> warn(o)\n            is Outcome.Late -> wait(o)\n            else if ready() -> go(o)\n            else -> stop(o)\n        }\n    }")
        self.assertEqual([(c[0], c[3]) for c in calls], [("retried", 3), ("warn", 3), ("wait", 4), ("ready", 5), ("go", 5), ("stop", 6)])

    def test_a_class_body_on_one_line_below_its_constructor(self):
        found = self.defs("    data class Slot(\n        val at: Int? = first(1),\n        val by: Int? = null,\n    ) { val mine: Boolean get() = at != null && by != null && at == by }")
        self.assertEqual([(d.name, d.scope) for d in found.defs if d.scope == "Slot"], [("at", "Slot"), ("by", "Slot"), ("mine", "Slot")])

    def test_strings_and_comments_are_no_code(self):
        found = self.defs("    // open.close()\n    fun one() { fetch(\"open.close()\"); open.close(\"class A { b }\") }")
        self.assertEqual([c.callee_name for c in found.calls if c.callee_name in ("close", "fetch")], ["fetch", "close"])

    def test_nothing_the_grammar_did_find_is_lost(self):
        broken = "\nfun odd(x: Any) = x as? (\n"
        for body in ("object Empty {\n    }\n\n    fun rows() { check(tally() == 1) }",
                     "object Empty {\n        // nothing yet\n    }\n    fun rows() = tally()",
                     "var a: Map<String, (Int) -> Unit> = mapOf()\n        set(v: Map<String, (Int) -> Unit>) { field = v }\n    fun rows() = tally()",
                     "enum class E {\n        A, B;\n    }\n    fun rows() = tally()",
                     "fun rows() = tally()\n    val s = object : X { val f = { x: Int -> x } }"):
            with self.subTest(body):
                source = ("class Rows {\n    " + body + "\n}\n" + broken).encode()
                with mock.patch("skyhook.kotlin.repaired", lambda source: source):
                    first = extract_file("Rows.kt", "Kotlin", source)
                found = extract_file("Rows.kt", "Kotlin", source)
                self.assertLessEqual({d.name for d in first.defs}, {d.name for d in found.defs})
                self.assertLessEqual({(c.callee_name, c.line) for c in first.calls}, {(c.callee_name, c.line) for c in found.calls})
                self.assertEqual([found.defs[c.enclosing_index].name for c in found.calls if c.callee_name == "tally"], ["rows"])

    def test_a_name_in_backticks_is_kept(self):
        found = self.defs("    fun `the values stay open, then close`() { open.close() }")
        self.assertIn("`the values stay open, then close`", [d.name for d in found.defs])

    def test_a_large_file_takes_no_longer_than_its_size(self):
        began = time.monotonic()
        for source in (b"class " * 20000, b"class A {\n" * 4400, b"class A { " * 2000 + b"}" * 2000, b"class A(" * 9000,
                       b"if (a) for (b in c) d(b)\n" * 4000, b"for (a " * 9000, b"a if " * 20000, b"} " * 20000 + b"\n" * 20000,
                       b"where a " * 9000, b"; private " * 9000):
            kotlin.repaired(source)
        self.assertLess(time.monotonic() - began, 3)


class LongChainTests(unittest.TestCase):
    @unittest.skipUnless(_has("Python"), "python grammar not installed")
    def test_a_long_chain_of_calls_takes_no_longer_than_its_length(self):
        def seconds(count):
            source = ("x = b" + ".a(1)" * count + "\n").encode()
            began = time.perf_counter()
            self.assertEqual(len([c for c in extract_file("a.py", "Python", source).calls if c.kind == "call"]), count)
            return time.perf_counter() - began
        self.assertLess(seconds(1000), 2)


class ValueTests(unittest.TestCase):
    """A function passed on without a call is an edge; a variable passed on is none."""

    def names(self, language, ext, source, kind="value"):
        if not _has(language):
            self.skipTest(f"no {language} grammar")
        return sorted({(c.qualifier + "." if c.qualifier else "") + c.callee_name + " in " + str(c.enclosing)
                       for c in extract_file("a" + ext, language, source.encode()).calls if c.kind == kind})

    def test_python(self):
        self.assertEqual(self.names("Python", ".py", """
@deco
def load(xs, n=default):
    f = other.parse
    for i in xs:
        run(i, n, f, key=parse)
    with opened() as h:
        run([h], {"a": handler}, (lambda k: run(k)))
    return Thread(target=self.work)
"""), ["deco in load", "default in load", "handler in load", "other.parse in load", "parse in load", "self.work in load"])

    def test_typescript(self):
        self.assertEqual(self.names("TypeScript", ".tsx", """
const save = () => 1
function Load({ a, b: c }: P, n?: number) {
  const f = parse
  xs.map(p => run(p, f, a, c, n))
  on({ x: handler, short })
  return <B onClick={save} onBlur={this.blur} n={n} />
}
"""), ["handler in Load", "parse in Load", "save in Load", "short in Load", "this.blur in Load"])

    def test_javascript(self):
        self.assertEqual(self.names("JavaScript", ".js", "function load(xs, n) {\n  run(xs, n)\n  return xs.map(parse)\n}\nmodule.exports = { load }\n"),
                         ["load in None", "parse in load"])

    def test_go(self):
        self.assertEqual(self.names("Go", ".go", """package a
func (s *Server) Load(xs []int, n int) F {
	http.HandleFunc("/x", s.rows)
	f := parse
	for i := range xs { run(i, n, f) }
	o := Options{Run: work}
	return finish
}
"""), ["finish in Load", "parse in Load", "s.rows in Load", "work in Load"])

    def test_swift(self):
        self.assertEqual(self.names("Swift", ".swift", """
func load(_ xs: [Int], by n: Int) -> F {
    let f = parse
    guard let p = q else { return finish }
    xs.map { k in run(k, f, p, n) }
    run(action: save, perform: self.work)
    return xs.isEmpty ? first : second
}
"""), ["finish in load", "first in load", "parse in load", "save in load", "second in load", "self.work in load"])

    def test_those_with_a_sign_of_their_own_are_calls(self):
        self.assertLessEqual({"parse in load", "this.save in load", "Till.pull in load"},
                             set(self.names("Kotlin", ".kt", "class A {\n    fun load(xs: List<Int>) {\n        xs.map(::parse)\n        run(this::save, Till::pull)\n    }\n}\n", "call")))
        self.assertLessEqual({"Till in load", "this.save in load", "Till.pull in load"},
                             set(self.names("Java", ".java", "class A { void load(X xs) { xs.map(this::save); xs.map(Till::pull); xs.map(Till::new); } }", "call")))
        self.assertLessEqual({"parse in load", "Till.pull in load", "__MODULE__.save in load"},
                             set(self.names("Elixir", ".ex", "defmodule A do\n  def load(xs) do\n    Enum.map(xs, &parse/1)\n    run(&Till.pull/1, &__MODULE__.save/1)\n  end\nend\n", "call")))


class PrivateTests(unittest.TestCase):
    def private(self, language, ext, source):
        if not _has(language):
            self.skipTest(f"no {language} grammar")
        return {d.name for d in extract_file("a" + ext, language, source.encode()).defs if d.private}

    def test_what_only_its_file_can_use(self):
        self.assertEqual(self.private("Kotlin", ".kt", """
            class Till {
                @Suppress("x") private suspend fun <T> tally() = 1
                @Deprecated("use shown() (private API)")
                fun one() = 1
                @Test
                // was private before
                fun two() = 2
            }
            private class Tray { fun three() = 3 }
        """), {"tally", "Tray"})
        self.assertEqual(self.private("Java", ".java", """
            class Till {
                @Deprecated(since = "x") private static int tally() { return 1; }
                @Deprecated(since = "(1) private") public static int one() { return 1; }
                public /* not private */ static int two() { return 1; }
            }
        """), {"tally"})
        self.assertEqual(self.private("Swift", ".swift", """
            class Till {
                fileprivate func tally() -> Int { 1 }
                private struct Tray {}
                @available(*, deprecated, message: "use shown() (private API)") func one() -> Int { 1 }
                private(set) var two = 2
            }
        """), {"tally", "Tray"})

    def test_what_another_file_can_still_use(self):
        self.assertEqual(self.private("Go", ".go", "package k\n\nfunc (private *Key) Sign() int { return 1 }\n"), set())
        self.assertEqual(self.private("TypeScript", ".ts", "export class Page { private go() { return 1; } }\n"), set())
        self.assertEqual(self.private("Elixir", ".ex", """
            defmodule Rows do
              defmacro __using__(_) do
                quote do
                  defp quoted(x), do: x
                end
              end
              defp tally(x) when x > 1, do: x
            end
        """), {"tally"})


class AstExtractBreadthTests(unittest.TestCase):
    """Each language: a def, a call, and an import extract (grammar-guarded)."""

    CASES = {
        "Java": ("F.java", b"package a;\nimport b.C;\nclass Foo { int run(int x){ return baz(x); } }\n",
                 "Foo", "baz", "b.C"),
        "JavaScript": ("a.js", b"import {x} from 'react';\nfunction foo(a){ return bar(a); }\n",
                       "foo", "bar", "react"),
        "TypeScript": ("a.ts", b"import React from 'react';\nfunction foo(a:number){ return bar(a); }\n",
                       "foo", "bar", "react"),
        "Go": ("m.go", b'package main\nimport "fmt"\nfunc foo() { bar() }\n', "foo", "bar", "fmt"),
        "Elixir": ("m.ex", b"defmodule Foo do\n  alias A.B\n  def run(x), do: baz(x)\nend\n",
                   "Foo", "baz", "A.B"),
        "Kotlin": ("V.kt", b"package a\nimport b.C\nfun baz(x: Int) = x\nfun run(x: Int) = baz(x)\n",
                   "run", "baz", "b.C"),
    }

    def test_each_language(self):
        for lang, (path, src, want_def, want_call, want_import) in self.CASES.items():
            with self.subTest(language=lang):
                if not _has(lang):
                    self.skipTest(f"{lang} grammar not installed")
                fa = extract_file(path, lang, src)
                self.assertTrue(fa.parsed, f"{lang} should parse")
                self.assertIn(want_def, {d.name for d in fa.defs}, f"{lang} def")
                self.assertIn(want_call, {c.callee_name for c in fa.calls}, f"{lang} call")
                self.assertIn(want_import, {i.target for i in fa.imports}, f"{lang} import")


@unittest.skipUnless(_has("Kotlin"), "kotlin grammar not installed")
class AstExtractKotlinEnrichmentTests(unittest.TestCase):
    SRC = (
        b"package com.acme.app\n"
        b"import com.acme.engine.Engine\n"
        b"class Car(private val engine: Engine) {\n"
        b"    companion object {\n"
        b"        fun create(): Car = Car(Engine())\n"
        b"    }\n"
        b"    fun drive() {\n"
        b"        engine.start()\n"
        b"        this.stop()\n"
        b"        engine.parts.oil.check()\n"
        b"        obj?.method()\n"
        b"        Telemetry.log(\"x\")\n"
        b"        listOf(1).map { it + 1 }.sum()\n"
        b"    }\n"
        b"    fun stop() {}\n"
        b"}\n"
    )

    def test_package_and_member_call_qualifiers(self):
        fa = extract_file("Car.kt", "Kotlin", self.SRC)
        self.assertEqual(fa.package, "com.acme.app")
        calls = {(c.callee_name, c.qualifier) for c in fa.calls}
        self.assertIn(("start", "engine"), calls)          # member call
        self.assertIn(("stop", "this"), calls)             # this-call
        self.assertIn(("check", "engine.parts.oil"), calls)  # dotted chain
        self.assertIn(("log", "Telemetry"), calls)         # object/qualified call
        self.assertIn(("Car", None), calls)                # constructor (bare)

    def test_negated_call_is_extracted(self):
        # `!foo()` parses as (call_expression (unary_expression ! (identifier)))
        # in tree-sitter-kotlin 1.1 — the operator binds inside the call.
        src = b"fun start(): Boolean {\n    if (!initializeProtocol()) return false\n    return true\n}\nfun initializeProtocol(): Boolean = true\n"
        fa = extract_file("C.kt", "Kotlin", src)
        self.assertIn("initializeProtocol", {c.callee_name for c in fa.calls})

    def test_a_call_with_one_type_argument(self):
        # The grammar reads `make<Repo> { }` as `(make < Repo) > { }`.
        for written, name, qualifier, types in (
                ("make<Repo> { name -> read(name) }", "make", None, {"Repo"}),
                ("make<Repo>(read(1))", "make", None, {"Repo"}),
                ("make<shop.Repo>(seed)", "make", None, {"Repo"}),
                ("json.decode<Repo>(seed)", "decode", "json", {"Repo"}),
                ("json.decode<shop.Repo>(read(1)).open()", "decode", "json", {"Repo"}),
                ("!has<Repo>(read(1)) && ready", "has", None, {"Repo"}),
                ("seed + make<Repo> { it }", "make", None, {"Repo"}),
                ("seed + make<Repo>(seed)", "make", None, {"Repo"}),
                ("seed ?: json.decode<Repo>(seed)", "decode", "json", {"Repo"}),
                ("seed in json.decode<Repo>(seed)", "decode", "json", {"Repo"}),
                ("seed in json.decode<Repo, Page>(seed)", "decode", "json", {"Repo", "Page"}),
                ("seed to make<Repo>(seed)", "make", None, {"Repo"}),
                ("seed to make<Repo> { it }", "make", None, {"Repo"}),
                ("seed..json.decode<Repo>(seed)", "decode", "json", {"Repo"}),
                ("make<List<Repo>>(read(1))", "make", None, {"List", "Repo"}),
                ("make<Repo, Page>(read(1))", "make", None, {"Repo", "Page"}),
                ("make<Repo>()", "make", None, {"Repo"})):
            with self.subTest(written):
                found = extract_file("Shop.kt", "Kotlin", f"fun one(seed: Int) {{\n    val made = {written}\n}}\n".encode())
                self.assertEqual([(c.callee_name, c.qualifier, c.enclosing, c.line) for c in found.calls if c.kind == "call" and c.callee_name == name],
                                 [(name, qualifier, "one", 2)])
                self.assertLessEqual(types, {c.callee_name for c in found.calls if c.kind == "ref"})

    def test_two_comparisons_are_no_call(self):
        found = extract_file("Shop.kt", "Kotlin", b"fun one(low: Int, high: Int) = low < high && high > (low + 1) || (low < 1) == (high > 2)\n")
        self.assertEqual([c.callee_name for c in found.calls if c.kind == "call"], [])

    def test_a_lambda_chain_is_a_receiver_without_a_name(self):
        fa = extract_file("Car.kt", "Kotlin", self.SRC)
        sum_call = next(c for c in fa.calls if c.callee_name == "sum")
        self.assertEqual(sum_call.qualifier, "")  # `listOf(1).map {...}`: not None, which is a call on nothing

    def test_unnamed_companion_member_scopes_to_class(self):
        fa = extract_file("Car.kt", "Kotlin", self.SRC)
        create = next(d for d in fa.defs if d.name == "create")
        self.assertEqual(create.scope, "Car")  # companion untagged -> class scope


class AstExtractEnrichmentBreadthTests(unittest.TestCase):
    """Qualifier + package + constructor extraction per language (grammar-guarded)."""

    def test_java_constructor_package_and_qualifier(self):
        if not _has("Java"):
            self.skipTest("java grammar not installed")
        src = (
            b"package com.acme;\nimport com.acme.util.Log;\n"
            b"class Svc {\n    Svc() {}\n"
            b"    void run() { helper(); Log.d(\"x\"); new Svc(); }\n"
            b"    void helper() {}\n}\n"
        )
        fa = extract_file("Svc.java", "Java", src)
        self.assertEqual(fa.package, "com.acme")
        calls = {(c.callee_name, c.qualifier) for c in fa.calls}
        self.assertIn(("helper", None), calls)
        self.assertIn(("d", "Log"), calls)
        self.assertIn(("Svc", None), calls)  # new Svc()
        self.assertIn(("Svc", "method"), {(d.name, d.structural_kind) for d in fa.defs})

    def test_swift_member_call_qualifier(self):
        if not _has("Swift"):
            self.skipTest("swift grammar not installed")
        src = b"class Car {\n    func drive() { engine.start(); stop() }\n    func stop() {}\n}\n"
        fa = extract_file("Car.swift", "Swift", src)
        calls = {(c.callee_name, c.qualifier) for c in fa.calls}
        self.assertIn(("start", "engine"), calls)
        self.assertIn(("stop", None), calls)

    def test_python_qualifier_capture(self):
        if not _has("Python"):
            self.skipTest("python grammar not installed")
        src = b"import os\nclass A:\n    def run(self):\n        self.helper()\n        os.path.join('a')\n"
        fa = extract_file("m.py", "Python", src)
        calls = {(c.callee_name, c.qualifier) for c in fa.calls}
        self.assertIn(("helper", "self"), calls)
        self.assertIn(("join", "os.path"), calls)

    def test_go_package_and_selector_qualifier(self):
        if not _has("Go"):
            self.skipTest("go grammar not installed")
        src = b'package main\nimport "fmt"\nfunc run() { fmt.Println("x") }\n'
        fa = extract_file("main.go", "Go", src)
        self.assertEqual(fa.package, "main")
        self.assertIn(("Println", "fmt"), {(c.callee_name, c.qualifier) for c in fa.calls})

    def test_typescript_new_expression_and_qualifier(self):
        if not _has("TypeScript"):
            self.skipTest("typescript grammar not installed")
        src = b"class Svc {\n    run() { this.helper(); const x = new Svc(); }\n    helper() {}\n}\n"
        fa = extract_file("svc.ts", "TypeScript", src)
        calls = {(c.callee_name, c.qualifier) for c in fa.calls}
        self.assertIn(("helper", "this"), calls)
        self.assertIn(("Svc", None), calls)  # new Svc()


class AstExtractDegradeTests(unittest.TestCase):
    def test_unsupported_language_is_empty(self):
        fa = extract_file("x.rb", "Ruby", b"def foo; end")
        self.assertTrue(fa.empty())


if __name__ == "__main__":
    unittest.main()
