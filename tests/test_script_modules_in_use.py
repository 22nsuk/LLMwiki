"""Every module under ops/scripts is started by a command or imported by another file."""

from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

from ops.scripts._compatibility_alias_policy import discover_flat_reexport_targets
from ops.scripts.public.export_public_repo import iter_public_files
from tests.minimal_vault_runtime import REPO_ROOT

pytestmark = pytest.mark.public

COMMAND_RE = re.compile(r"-m\s+(ops\.scripts(?:\.\w+)+)|(ops\.scripts(?:\.\w+)+):\w+")

# No command and no import leads to these. Take a line out with its module, or
# when something starts to use the module.
KEPT = {
    "ops.scripts.core.backfill_historical_bootstrap_reports": "run by hand, once per vault",
    "ops.scripts.core.executor": "started by name from auto_improve_execution_runtime",
    "ops.scripts.core.public_mirror_boundary_runtime": "evidence named in external_report_action_catalog",
    "ops.scripts.core.select_subagent_rung": "run by the parent agent, see AGENTS.md",
    "ops.scripts.core.source_slug_curation": "run by hand to rename source pages",
    "ops.scripts.core.stale_report_resolution_runtime": "states a rule of docs/repository-surfaces.md",
    "ops.scripts.eval.wiki_eval_coverage": "run by hand to list policy gaps",
    "ops.scripts.mechanism.set_mechanism_run_history": "run by hand, see the maintainer policy",
    "ops.scripts.public.public_surface_snapshot": "evidence named in external_report_action_catalog",
    "ops.scripts.registry.raw_intake_promotion": "run by hand, see docs/ops-runtime.md",
    "ops.scripts.registry.raw_markdown_normalize": "run by hand, see docs/ops-runtime.md",
    "ops.scripts.registry.source_substance_cohort_remediate": "run by hand to repair source pages",
    "ops.scripts.release.release_remote_sync_governance": "only tests/test_release_run_manifest.py uses it",
    "ops.scripts.test.ci_tier_lane_bridge": "evidence named in external_report_action_catalog",
    "ops.scripts.test.pytest_evidence_observer": "loaded into pytest by test_execution_command_runtime",
}


def _imported(root: Path, name: str) -> set[str]:
    package = Path(name).parent.parts
    names: set[str] = set()
    for node in ast.walk(ast.parse((root / name).read_bytes())):
        if isinstance(node, ast.Import):
            names |= {alias.name for alias in node.names}
        elif isinstance(node, ast.ImportFrom):
            parents = package[: len(package) + 1 - node.level] if node.level else ()
            base = ".".join([*parents, *filter(None, [node.module])])
            names |= {base, *(f"{base}.{alias.name}" for alias in node.names)}
    return names


def _unused(root: Path) -> set[str]:
    # The files that the export takes, so no virtual environment or cache.
    files = iter_public_files(root)
    commands = [
        name
        for name in files
        if name in {"Makefile", "pyproject.toml"}
        or name.endswith(".mk")
        or (name.startswith(".github/") and name.endswith((".yml", ".yaml")))
    ]
    python = [
        name
        for name in files
        if name.startswith(("ops/scripts/", "tools/")) and name.endswith(".py")
    ]
    used = {
        module
        for name in commands
        for match in COMMAND_RE.findall((root / name).read_text(encoding="utf-8"))
        for module in match
    }
    for name in python:
        used |= _imported(root, name)
    used |= {
        target.canonical_module
        for target in discover_flat_reexport_targets(root / "ops" / "scripts").values()
        if target.alias_name in used
    }
    modules = {
        name.removesuffix(".py").replace("/", ".")
        for name in python
        if name.startswith("ops/scripts/") and not name.endswith("/__init__.py")
    }
    return modules - used


def test_every_script_module_is_used_or_kept_for_a_reason() -> None:
    assert _unused(REPO_ROOT) == set(KEPT)
