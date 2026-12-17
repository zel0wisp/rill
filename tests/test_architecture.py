"""Architecture boundary, single-version, and product-hygiene tests for Rill."""
from __future__ import annotations

import ast
import re
from pathlib import Path

import rill
from rill._version import __version__

SRC_ROOT = Path(__file__).resolve().parents[1] / "src" / "rill"
REPO_ROOT = Path(__file__).resolve().parents[1]

_FORBIDDEN_BY_LAYER: dict[str, tuple[str, ...]] = {
    "core": ("rill.policies", "rill.packs", "rill.extensions", "rill.workbench", "fastapi", "uvicorn", "starlette"),
    "runtime": ("rill.policies", "rill.packs", "rill.extensions", "rill.workbench", "fastapi", "uvicorn", "starlette"),
    "config": ("rill.policies", "rill.packs", "rill.extensions", "rill.workbench", "fastapi", "uvicorn", "starlette"),
    "extensions": ("rill.policies", "rill.packs", "rill.workbench", "fastapi", "uvicorn", "starlette"),
    "policies": ("rill.packs", "rill.workbench", "fastapi", "uvicorn", "starlette"),
    "packs": ("rill.workbench", "fastapi", "uvicorn", "starlette"),
    "service": ("rill.workbench", "fastapi", "uvicorn", "starlette"),
}

_DOMAIN_LEAK_RE = re.compile(r"packs\.security\.tools|subagent_cli|ohctf", re.IGNORECASE)


def _imported_modules(path: Path) -> list[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    found: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                found.append(alias.name)
        elif isinstance(node, ast.ImportFrom) and node.module:
            found.append(node.module)
    return found


def test_single_version_source_and_pyproject_extras() -> None:
    assert rill.__version__ == __version__
    pyproject = (REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8")
    assert 'name = "rill-agent"' in pyproject
    assert 'rill = "rill.cli:main"' in pyproject
    assert 'dynamic = ["version"]' in pyproject
    assert 'attr = "rill._version.__version__"' in pyproject
    assert 'mcp = [' in pyproject
    assert 'ui = [' in pyproject
    assert "ohctf" not in pyproject.lower()


def test_three_layer_ast_boundaries() -> None:
    violations: list[str] = []
    checked = 0
    for layer, forbidden in _FORBIDDEN_BY_LAYER.items():
        layer_dir = SRC_ROOT / layer
        assert layer_dir.is_dir(), f"Missing layer dir: {layer_dir}"
        for py_file in sorted(layer_dir.rglob("*.py")):
            checked += 1
            for mod in _imported_modules(py_file):
                if any(mod == bad or mod.startswith(bad + ".") for bad in forbidden):
                    rel = py_file.relative_to(SRC_ROOT).as_posix()
                    violations.append(f"{rel} imports forbidden {mod}")
    assert checked >= 20
    assert violations == [], f"Architecture boundary violations: {violations}"


def test_runtime_agent_has_zero_domain_regex_leaks() -> None:
    agent_text = (SRC_ROOT / "runtime" / "agent.py").read_text(encoding="utf-8")
    matches = _DOMAIN_LEAK_RE.findall(agent_text)
    assert matches == [], f"Domain leaks found in runtime/agent.py: {matches}"


def test_product_package_free_of_legacy_and_contest_residue() -> None:
    assert not (SRC_ROOT / "eval").exists()
    assert not (SRC_ROOT / "integrations").exists()
    assert not (SRC_ROOT / "modules").exists()
    for py_file in sorted(SRC_ROOT.rglob("*.py")):
        text = py_file.read_text(encoding="utf-8").lower()
        assert "ohctf" not in text, f"Contest residue in {py_file}"
        assert "radix" not in text, f"Legacy package reference in {py_file}"
