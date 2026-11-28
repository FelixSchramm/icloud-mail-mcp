"""Every function in ``server.py`` documents all parameters in reST.

ruff's D417 only understands Google and NumPy style, so this test checks
the ``:param name:`` lines itself.
"""

import ast
from pathlib import Path

import pytest

SOURCE = Path(__file__).resolve().parent.parent / "server.py"
SKIP_PARAMS = {"self", "cls"}


def functions():
    """Collect all function definitions in ``server.py``.

    :return: List of ``(qualified_name, node)``.
    """
    tree = ast.parse(SOURCE.read_text(encoding="utf-8"))
    found = []

    def visit(node, prefix=""):
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                found.append((prefix + child.name, child))
                visit(child, prefix + child.name + ".")
            elif isinstance(child, ast.ClassDef):
                visit(child, prefix + child.name + ".")

    visit(tree)
    return found


def params(node):
    """List documented-worthy parameter names of a function.

    :param node: Function AST node.
    :return: Parameter names without ``self``/``cls``.
    """
    a = node.args
    names = [x.arg for x in a.posonlyargs + a.args + a.kwonlyargs]
    if a.vararg:
        names.append(a.vararg.arg)
    if a.kwarg:
        names.append(a.kwarg.arg)
    return [n for n in names if n not in SKIP_PARAMS]


def is_nested(name):
    """Tell whether a function is defined inside another function.

    :param name: Qualified name from :func:`functions`.
    :return: ``True`` for closures such as decorator wrappers.
    """
    parts = name.split(".")
    return len(parts) > 1 and parts[-2][0].islower()


CASES = [(n, f) for n, f in functions() if not is_nested(n)]


@pytest.mark.parametrize(("name", "node"), CASES, ids=[n for n, _ in CASES])
def test_function_has_rest_docstring(name, node):
    """Docstring exists and has a ``:param x:`` line per parameter.

    :param name: Qualified function name.
    :param node: Function AST node.
    """
    doc = ast.get_docstring(node)
    assert doc, f"{name} has no docstring"
    missing = [p for p in params(node) if f":param {p}:" not in doc]
    assert not missing, f"{name}: missing :param for {missing}"
