from __future__ import annotations

import shlex

from ops.scripts.core.make_target_inventory import (
    build_report as build_make_target_report,
)
from ops.scripts.release.external_report_action_catalog import (
    ACTION_CATALOG,
    ALL_EVIDENCE_OR_PLANNED_ACTION_IDS,
    IMPLEMENTED_ARTIFACT_ACTIONS,
    ROADMAP_SOURCE_ONLY_ACTION_IDS,
    SOURCE_REVISION_RELEASE_AUTHORITY_REPORTS,
    SPRINT_PRIORITIES,
)
from tests.minimal_vault_runtime import REPO_ROOT


def test_action_catalog_has_unique_ids_and_required_fields() -> None:
    action_ids = [str(action.get("action_id", "")) for action in ACTION_CATALOG]

    assert action_ids
    assert len(action_ids) == len(set(action_ids))
    for action in ACTION_CATALOG:
        assert str(action.get("action_id", "")).strip()
        assert str(action.get("priority", "")).strip()
        assert str(action.get("theme", "")).strip()
        assert isinstance(action.get("patterns"), list)
        assert isinstance(action.get("evidence_paths"), list)
        assert str(action.get("recommended_target", "")).strip()


def test_catalog_policy_sets_reference_catalog_actions_or_known_artifacts() -> None:
    action_ids = {str(action["action_id"]) for action in ACTION_CATALOG}

    assert action_ids >= ROADMAP_SOURCE_ONLY_ACTION_IDS
    assert action_ids >= ALL_EVIDENCE_OR_PLANNED_ACTION_IDS
    assert set(IMPLEMENTED_ARTIFACT_ACTIONS) <= action_ids
    assert set(SPRINT_PRIORITIES) <= action_ids
    assert all(path.startswith("ops/reports/") for path in SOURCE_REVISION_RELEASE_AUTHORITY_REPORTS)


def test_active_report_followup_catalog_actions_are_present() -> None:
    action_ids = {str(action["action_id"]) for action in ACTION_CATALOG}

    assert {
        "codex_exec_dependency_preflight_trust_boundary",
        "bootstrap_dev_install_hardening",
        "release_manifest_path_classification",
        "maintainability_hotspot_refactor_backlog",
    } <= action_ids


def test_catalog_recommends_only_make_targets_that_exist() -> None:
    existing = {item["name"] for item in build_make_target_report(REPO_ROOT)["targets"]}

    for action in ACTION_CATALOG:
        words = shlex.split(str(action["recommended_target"]))
        targets = [word for word in words if word != "make" and "=" not in word]
        assert targets, action["action_id"]
        assert set(targets) <= existing, action["action_id"]
