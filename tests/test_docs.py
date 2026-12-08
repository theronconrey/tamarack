# SPDX-License-Identifier: GPL-3.0-or-later
"""The documents name nothing that is gone from the tree.

CLAUDE.md, CONTRIBUTING.md, the README and docs/ are read before a change,
by people and by coding agents, and an agent follows a stale note more
faithfully than a person would. When code moves and a document doesn't, the
document sends the next reader after something that is no longer there.

Checked, for every `token` in backticks outside code fences:

1. a path into the repository (``src/…``, ``tests/…``, ``data/…``, ``docs/…``,
   ``selinux/…``, ``plans/…``, ``.github/…``, a top-level file): it exists;
2. a bare ``name.py``: a file of that name exists in the package or the tests;
3. ``tamarack.module`` and ``tamarack.module.name``, or ``module.name`` where
   ``module`` is one of the package's modules: the module exists and the
   name occurs in it;
4. an ``UPPER_CASE`` constant: the name occurs somewhere in the tree.

The check finds names, not meanings: a document can name only things that
exist and still be wrong. A name it cannot resolve but that is right goes in
``ALLOWED`` below, with a comment saying why.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
PACKAGE = ROOT / "src" / "tamarack"
DOCUMENTS = sorted(
    [ROOT / "CLAUDE.md", ROOT / "CONTRIBUTING.md", ROOT / "README.md", *ROOT.glob("docs/**/*.md")]
)
# Where a constant may live.
TREE = ("src", "tests", "data", "selinux", "plans", "tamarack.spec", ".github", "pyproject.toml")
PATH_PREFIXES = ("src/", "tests/", "data/", "docs/", "selinux/", "plans/", ".github/")
TOP_LEVEL = re.compile(r"[A-Za-z0-9_.-]+\.(md|toml|spec|rpmlintrc|fmf|yaml|yml)")
MODULE_FILE = re.compile(r"[a-z_][a-z0-9_]*\.py")
DOTTED = re.compile(r"[A-Za-z_][A-Za-z0-9_]*(\.[A-Za-z_][A-Za-z0-9_]*)+")
CONSTANT = re.compile(r"[A-Z][A-Z0-9]+(_[A-Z0-9]+)+")
TOKEN = re.compile(r"`([^`\n]+)`")

# Names the check can't find in the tree but that are right where they are used.
ALLOWED: frozenset[str] = frozenset()


def _tokens(document: Path) -> list[tuple[int, str]]:
    found = []
    fenced = False
    for number, line in enumerate(document.read_text(encoding="utf-8").splitlines(), start=1):
        if line.lstrip().startswith("```"):
            fenced = not fenced
            continue
        if not fenced:
            found += [(number, token) for token in TOKEN.findall(line)]
    return found


def _tree_text() -> str:
    parts = []
    for name in TREE:
        path = ROOT / name
        files = [path] if path.is_file() else sorted(p for p in path.rglob("*") if p.is_file())
        for file in files:
            if file.resolve() == Path(__file__).resolve() or "__pycache__" in file.parts:
                continue
            parts.append(file.read_text(encoding="utf-8", errors="replace"))
    return "\n".join(parts)


def _has_word(text: str, word: str) -> bool:
    return re.search(rf"(?<![A-Za-z0-9_]){re.escape(word)}(?![A-Za-z0-9_])", text) is not None


def problem(token: str, tree: str) -> str:
    """Why ``token`` is stale, or "" if it is fine or not something we check."""
    if token in ALLOWED:
        return ""
    # A call or an index: check the name in front of it.
    name = re.split(r"[(\[ ]", token, maxsplit=1)[0].rstrip(":,.")
    if not name:
        return ""
    if name.startswith(PATH_PREFIXES) or ("/" not in name and TOP_LEVEL.fullmatch(name)):
        if any(c in name for c in "*<>{}$…") or name.endswith("/"):
            return ""  # a pattern or a directory in prose, not one path
        return "" if (ROOT / name).exists() else "no such path"
    if MODULE_FILE.fullmatch(name):
        hits = [*PACKAGE.rglob(name), *(ROOT / "tests").rglob(name)]
        return "" if hits else "no such file in src/tamarack or tests"
    if DOTTED.fullmatch(name):
        parts = name.split(".")
        if parts[0] == "tamarack":
            parts = parts[1:]
        module = PACKAGE / f"{parts[0]}.py"
        if not module.is_file():
            return ""  # another library's name, or not a module of ours
        text = module.read_text(encoding="utf-8")
        for part in parts[1:]:
            if not _has_word(text, part):
                return f"`{part}` is not in src/tamarack/{parts[0]}.py"
        return ""
    if CONSTANT.fullmatch(name):
        return "" if _has_word(tree, name) else "not found in the tree"
    return ""


def stale_references() -> list[str]:
    tree = _tree_text()
    found = []
    for document in DOCUMENTS:
        for number, token in _tokens(document):
            why = problem(token, tree)
            if why:
                found.append(f"{document.relative_to(ROOT)}:{number}: `{token}`: {why}")
    return found


def test_documents_name_nothing_that_is_gone() -> None:
    stale = stale_references()
    assert not stale, (
        "stale references: fix the document, or, if the name is right and the check "
        "can't see it, add it to ALLOWED in tests/test_docs.py\n" + "\n".join(stale)
    )


@pytest.mark.parametrize(
    ("token", "stale"),
    [
        ("src/tamarack/engine.py", False),
        ("src/tamarack/no_such_module.py", True),
        ("engine.py", False),
        ("no_such_module.py", True),
        ("tamarack.runner", False),
        ("tamarack.runner.no_such_name", True),
        ("engine.validate_device_path", False),
        ("engine.no_such_function()", True),
        ("os.path.join", False),  # not ours: not checked
        ("MAX_PLANS", False),
        ("NO_SUCH_CONSTANT_ANYWHERE", True),
        ("README.md", False),
        ("NO_SUCH_FILE.md", True),
        ("tests/golden/", False),  # a directory in prose
        ("/etc/tamarack/engine.conf", False),  # a path on the machine, not in the repository
    ],
)
def test_the_check_itself(token: str, stale: bool) -> None:
    assert bool(problem(token, _tree_text())) is stale
