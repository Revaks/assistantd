"""Annotations are evaluated where they are written up to Python 3.13, and lazily only from 3.14 on.

So a method named like a builtin (`ReminderRepo.list`) breaks every later annotation of its class
that uses that builtin: the package then does not even import on 3.12 and 3.13, the versions it
promises to support. This module evaluates every annotation of every class the way those versions
do, on whichever version runs the tests.
"""

import __future__
import ast
import importlib
import pkgutil
import pathlib

import assistantd


class BoundEarlier:
    """Stands for a method or an attribute bound earlier in the class body: a name that is not the builtin."""


SHADOWING_ERRORS = (TypeError, AttributeError)


def names_bound_by(statement: ast.stmt) -> list[str]:
    """The names a class-body statement binds."""
    if isinstance(statement, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
        return [statement.name]
    if isinstance(statement, ast.Assign):
        return [target.id for target in statement.targets if isinstance(target, ast.Name)]
    if isinstance(statement, ast.AnnAssign) and isinstance(statement.target, ast.Name):
        return [statement.target.id]
    return []


def annotation_expressions(function: ast.FunctionDef | ast.AsyncFunctionDef) -> list[ast.expr]:
    arguments = function.args
    parameters = [*arguments.posonlyargs, *arguments.args, *arguments.kwonlyargs]
    optional = [item for item in (arguments.vararg, arguments.kwarg) if item is not None]
    return [expression for expression in
            [*(parameter.annotation for parameter in parameters),
             *(item.annotation for item in optional), function.returns]
            if expression is not None]


def annotations_broken_on_python_312(source: str, module_name: str, module_globals: dict) -> list[str]:
    """What creating the classes of this source raises where annotations are not deferred."""
    if module_globals.get("annotations") is __future__.annotations:
        return []          # deferred by the module itself: nothing is evaluated eagerly anywhere
    errors = []
    for cls in (node for node in ast.walk(ast.parse(source)) if isinstance(node, ast.ClassDef)):
        bound: dict[str, object] = {}
        for statement in cls.body:
            if isinstance(statement, (ast.FunctionDef, ast.AsyncFunctionDef)):
                for expression in annotation_expressions(statement):
                    code = compile(ast.Expression(expression), module_name, "eval")
                    try:
                        eval(code, dict(module_globals), bound)      # the package's own source
                    except SHADOWING_ERRORS as exc:
                        errors.append(f"{module_name}.{cls.name}.{statement.name}: {exc}")
            for name in names_bound_by(statement):
                bound[name] = BoundEarlier()
    return errors


def test_no_annotation_depends_on_a_name_its_own_class_shadows():
    broken = {}
    for info in pkgutil.walk_packages(assistantd.__path__, "assistantd."):
        module = importlib.import_module(info.name)
        source = pathlib.Path(module.__file__).read_text()
        errors = annotations_broken_on_python_312(source, module.__name__, dict(module.__dict__))
        if errors:
            broken[module.__name__] = errors
    assert broken == {}


def test_the_check_itself_spots_the_pattern():
    repo = ("class Repo:\n"
            "    def list(self) -> list[int]: return []\n"
            "    def due(self) -> list[int]: return []\n")
    assert annotations_broken_on_python_312(repo, "example", {}) == [
        "example.Repo.due: 'BoundEarlier' object is not subscriptable"]
    deferred = {"annotations": __future__.annotations}
    assert annotations_broken_on_python_312(repo, "example", deferred) == []
