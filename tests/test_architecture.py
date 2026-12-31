"""Which part of the program may import which. A new module or package has to be given its place here."""
import ast
import sys
from pathlib import Path

import pytest

PACKAGE = Path(__file__).parent.parent / "pibox_voice"
BASE = {"config", "errors", "memory", "pcm", "status"}
ASSEMBLY = {"__main__", "app", "cli", "doctor"}  # the only ones that see everything
ALLOWED = {
    "device": BASE,
    "speech": BASE,
    "agent": BASE,
    "home": BASE,
    "reminders": BASE,  # it learns what to do when one is due from app
    "music": BASE | {"device"},
    "voice": BASE | {"music", "speech"},  # it knows the agent only as a Protocol and the outputs as watchers
    "tools": BASE | {"device", "music", "home", "reminders"},
} | dict.fromkeys(BASE, BASE)


def imported(source: str, package: list[str]) -> set[str]:
    """Absolute names of everything imported, inside functions too. `package` is where the module lives."""
    names = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            names |= {alias.name for alias in node.names}
        elif isinstance(node, ast.ImportFrom):
            prefix = package[:len(package) - node.level + 1] if node.level else []
            module = ".".join([*prefix, *filter(None, [node.module])])
            names |= {f"{module}.{alias.name}" for alias in node.names}
    return names


def parts(names: set[str]) -> set[str]:
    return {name.split(".")[1] for name in names if name.startswith("pibox_voice.")}


MODULES = {path.relative_to(PACKAGE): imported(path.read_text(), ["pibox_voice", *path.relative_to(PACKAGE).parts[:-1]])
           for path in sorted(PACKAGE.rglob("*.py"))}


@pytest.mark.parametrize("module", MODULES, ids=str)
def test_imports_go_only_down(module):
    part = module.with_suffix("").parts[0]
    if part in ASSEMBLY or part == "__init__":
        return
    assert part in ALLOWED, f"decide what {part} may import"
    extra = parts(MODULES[module]) - ALLOWED[part] - {part}
    assert not extra, f"{module} must not import {', '.join(sorted(extra))}"


def test_the_tool_server_knows_no_tool():
    names = MODULES[Path("tools/server.py")]
    assert {name for name in names if name.startswith("pibox_voice.")} == {
        "pibox_voice.errors.ToolError", "pibox_voice.tools.base.Photo", "pibox_voice.tools.base.ToolGroup"}


def test_settings_need_only_the_standard_library():
    """deploy/common.sh reads them with the system Python, before anything is installed."""
    for name in ("__init__.py", "config.py"):
        assert {item.split(".")[0] for item in MODULES[Path(name)]} <= sys.stdlib_module_names


def test_every_way_to_import_is_seen():
    source = ("import pibox_voice.a\nfrom . import b\nfrom .. import c\nfrom ..d.x import y\n"
              "def f():\n    from ..e import z")
    assert parts(imported(source, ["pibox_voice", "here"])) == {"a", "here", "c", "d", "e"}
