"""Which of the tests that were to run have passed, from the JUnit XML reports they left.

A run with one failure says nothing against the tests that passed in it. Those needn't run again on
the same code, so the next run is given the names of the others.

``affected/passed`` runs this file by itself, with whatever ``python3`` there is: it uses nothing of
Skyhook's.
"""
from __future__ import annotations

import json
import os
import re
import sys
import xml.etree.ElementTree as ElementTree
from pathlib import Path
from typing import Dict, Iterable, Iterator, List, Mapping, Sequence, Set

_SKIPPED = {".git", ".gradle", "node_modules", ".venv"}


def find(places: Iterable[str], since: float = 0) -> List[Path]:
    """The XML files among these files and folders that were written after ``since``."""
    found: List[Path] = []
    for place in places:
        if os.path.isfile(place):
            found.append(Path(place))
        for folder, inside, names in os.walk(place):
            inside[:] = [name for name in inside if name not in _SKIPPED]
            found += [Path(folder, name) for name in names if name.endswith(".xml")]
    return sorted({path for path in found if path.stat().st_mtime >= since})


def _names(called: str) -> Iterator[str]:
    """A name in a report, and those of what it is in: ``a.BTest$Inner`` is in ``a.BTest``."""
    yield called
    for match in reversed(list(re.finditer(r"[.$]", called))):
        yield called[: match.start()]


def not_passed(tests: Mapping[str, Mapping[str, int]], reports: Iterable[Path]) -> List[str]:
    """Those of ``tests`` that the reports don't show to have passed: one failed, or nothing says that
    they all ran. Each comes with what a report names for it, and how many tests that has at least: a
    crash can leave a report of the first few. All of them if what failed is none of theirs, or a
    report can't be read."""
    owner = {name for names in tests.values() for name in names}
    good: Dict[str, Set[str]] = {}
    bad: Set[str] = set()
    for path in reports:
        try:
            cases = list(ElementTree.parse(path).getroot().iter("testcase"))
        except (ElementTree.ParseError, OSError):
            return sorted(tests)
        for case in cases:
            called = case.get("classname") or case.get("name") or ""
            name = next((n for n in _names(called) if n in owner), "")
            if case.find("failure") is None and case.find("error") is None:
                good.setdefault(name, set()).add(f"{called} {case.get('name')}")
            elif name:
                bad.add(name)
            else:
                return sorted(tests)
    return sorted(test for test, names in tests.items()
                  if not names or any(n in bad or len(good.get(n, ())) < max(least, 1) for n, least in names.items()))


def main(argv: Sequence[str]) -> int:
    """``reports.py PLANNED PLACE...``: prints the tests in the file PLANNED (``--expect``) that have not passed."""
    planned: Dict[str, Dict[str, int]] = json.loads(Path(argv[0]).read_text(encoding="utf-8"))
    print("\n".join(not_passed(planned, find(argv[1:]))))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
