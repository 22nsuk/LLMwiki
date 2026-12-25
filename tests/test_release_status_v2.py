from __future__ import annotations

import json
from pathlib import Path

import pytest

from ops.scripts.core.release_authority_state_runtime import (
    release_authority_reports_verified,
)
from ops.scripts.release.release_status_v2 import (
    decide_legacy_strict_clean_sealed_status,
    decide_sealed_release_status,
    release_status_v2_payload,
    release_status_v2_view,
    release_status_v2_view_with_readiness_fallback,
)

pytestmark = [
    pytest.mark.public,
    pytest.mark.release_sealing,
    pytest.mark.default_test_boundary,
]

REPO_ROOT = Path(__file__).resolve().parents[1]
CONSUMER_INVENTORY_PATH = (
    REPO_ROOT / "ops" / "policies" / "release-status-v2-consumers.json"
)


def test_status_v2_payload_separates_legacy_authority_and_seal_axes() -> None:
    payload = release_status_v2_payload(
        status="fail",
        release_authority_status="clean_pass",
        semantic_release_status="clean_pass",
        sealed_release_status="unsealed_distribution_not_provided",
        release_authority_vocabulary={
            "authority_reason_ids": [],
            "sealed_reason_ids": [
                "sealed_release_not_clean_pass",
                "distribution_package_not_materialized",
            ],
            "blocker_reason_ids": [
                "sealed_release_not_clean_pass",
                "distribution_package_not_materialized",
            ],
        },
    )

    assert payload["schema_version"] == 2
    assert payload["migration_readiness_status"] == "active"
    assert payload["compatibility_status_value"] == "fail"
    assert payload["status_classification"] == "semantic_clean_unsealed"
    assert payload["status_axes"] == {
        "release_authority_status": "clean_pass",
        "semantic_release_status": "clean_pass",
        "sealed_release_status": "unsealed_distribution_not_provided",
    }
    assert payload["blocker_reason_ids"] == [
        "sealed_release_not_clean_pass",
        "distribution_package_not_materialized",
    ]


def test_status_v2_payload_can_demote_source_closeout_distribution_binding() -> None:
    payload = release_status_v2_payload(
        status="pass",
        release_authority_status="clean_pass",
        semantic_release_status="clean_pass",
        sealed_release_status="unsealed_distribution_not_provided",
        release_authority_vocabulary={
            "authority_reason_ids": [],
            "sealed_reason_ids": ["distribution_package_not_materialized"],
            "blocker_reason_ids": ["distribution_package_not_materialized"],
        },
        sealed_status_field="source_closeout_distribution_binding_status",
        proposed_top_level_status_replacement="source_closeout_distribution_binding_status",
        recommended_consumer_fields=[
            "release_authority_status",
            "source_closeout_distribution_binding_status",
            "release_authority_vocabulary.blocker_reason_ids",
        ],
        extra_status_axes={
            "pre_distribution_package_binding_status": "not_materialized_by_summary",
            "source_closeout_distribution_binding_status": "unsealed_distribution_not_provided",
        },
    )

    assert payload["status_axes"]["sealed_release_status"] == "unsealed_distribution_not_provided"
    assert (
        payload["status_axes"]["pre_distribution_package_binding_status"]
        == "not_materialized_by_summary"
    )
    assert (
        payload["status_axes"]["source_closeout_distribution_binding_status"]
        == "unsealed_distribution_not_provided"
    )
    assert payload["sealed_status_field"] == "source_closeout_distribution_binding_status"
    assert payload["proposed_top_level_status_replacement"] == (
        "source_closeout_distribution_binding_status"
    )
    assert "sealed_release_status" not in payload["recommended_consumer_fields"]


def test_status_v2_view_prefers_v2_axes_and_reports_legacy_fallbacks() -> None:
    view = release_status_v2_view(
        {
            "status": "fail",
            "release_authority_status": "blocked",
            "semantic_release_status": "blocked",
            "sealed_release_status": "unsealed_release_blocked",
            "release_authority_vocabulary": {
                "blocker_reason_ids": ["legacy_reason_should_not_win"]
            },
            "status_v2": {
                "schema_version": 2,
                "compatibility_status_value": "pass",
                "status_axes": {
                    "release_authority_status": "clean_pass",
                    "semantic_release_status": "clean_pass",
                    "sealed_release_status": "sealed_clean_pass",
                },
                "blocker_reason_ids": [],
            },
        }
    )

    assert view["status_v2_available"] is True
    assert view["compatibility_status_value"] == "pass"
    assert view["release_authority_status"] == "clean_pass"
    assert view["semantic_release_status"] == "clean_pass"
    assert view["sealed_release_status"] == "sealed_clean_pass"
    assert view["blocker_reason_ids"] == []
    assert view["used_legacy_fallback_fields"] == []


def test_status_v2_view_keeps_legacy_fallback_explicit() -> None:
    view = release_status_v2_view(
        {
            "status": "fail",
            "release_authority_status": "conditional_pass",
            "semantic_release_status": "conditional_pass",
            "sealed_release_status": "sealed_conditional_pass",
        }
    )

    assert view["status_v2_available"] is False
    assert view["compatibility_status_value"] == "fail"
    assert view["release_authority_status"] == "conditional_pass"
    assert view["sealed_release_status"] == "sealed_conditional_pass"
    assert view["used_legacy_fallback_fields"] == [
        "release_authority_status",
        "sealed_release_status",
        "semantic_release_status",
        "status",
    ]


def test_status_v2_view_can_use_readiness_state_as_declared_transition_fallback() -> None:
    view = release_status_v2_view_with_readiness_fallback(
        {
            "status": "pass",
            "release_readiness_state": "conditional_pass",
        }
    )

    assert view["release_authority_status"] == "conditional_pass"
    assert view["semantic_release_status"] == "conditional_pass"
    assert view["sealed_release_status"] == "unknown"
    assert "release_readiness_state" in view["used_legacy_fallback_fields"]


def test_release_status_decisions_are_small_pure_functions() -> None:
    sealed = decide_sealed_release_status(
        batch_integrity_status="pass",
        distribution_unsealed_status="",
        clean_release_ready=True,
        machine_release_allowed=True,
        release_readiness_state="clean_pass",
    )

    assert sealed == "sealed_clean_pass"
    assert (
        decide_legacy_strict_clean_sealed_status(
            all_required_present=True,
            all_required_current=True,
            clean_release_ready=True,
            machine_release_allowed=True,
            sealed_release_status=sealed,
        )
        == "pass"
    )


def test_release_status_v2_consumer_inventory_is_actionable() -> None:
    inventory = json.loads(CONSUMER_INVENTORY_PATH.read_text(encoding="utf-8"))

    assert inventory["status_contract"]["active_status_field"] == "status_v2"
    assert inventory["status_contract"]["legacy_top_level_status_field"] == "status"
    consumers = inventory["consumers"]
    assert consumers
    assert any(
        consumer["migration_status"] == "v2_primary_with_legacy_fallback"
        for consumer in consumers
    )
    for consumer in consumers:
        assert (REPO_ROOT / consumer["path"]).is_file()
        assert consumer["required_fields"]
        if consumer["migration_status"] == "v2_primary_with_legacy_fallback":
            assert consumer["status_v2_helper"] in {
                "release_status_v2_view",
                "release_status_v2_view_with_readiness_fallback",
            }
            assert all(
                field.startswith("status_v2.")
                for field in consumer["required_fields"]
            )
            source = (REPO_ROOT / consumer["path"]).read_text(encoding="utf-8")
            assert "release_status_v2_view" in source


def test_inventory_records_that_report_verification_requires_legacy_pass() -> None:
    closeout = {
        "status": "pass",
        "summary": {"live_make_check_status": "pass"},
        "status_v2": release_status_v2_payload(
            status="pass",
            release_authority_status="clean_pass",
            semantic_release_status="clean_pass",
            sealed_release_status="sealed_clean_pass",
            release_authority_vocabulary={},
        ),
    }

    assert release_authority_reports_verified(closeout=closeout, dashboard={})
    # A complete status_v2 does not make up for the top-level status.
    for legacy in ({"status": "fail"}, {"status": None}):
        assert not release_authority_reports_verified(
            closeout={**closeout, **legacy}, dashboard={}
        )

    inventory = json.loads(CONSUMER_INVENTORY_PATH.read_text(encoding="utf-8"))
    declared = {
        consumer["path"]: consumer["legacy_status_allowed"]
        for consumer in inventory["consumers"]
    }
    assert (
        declared["ops/scripts/release/external_report_release_verification_runtime.py"]
        == "top_level_pass_required"
    )


def test_compatibility_status_consumers_are_declared_in_inventory() -> None:
    inventory = json.loads(CONSUMER_INVENTORY_PATH.read_text(encoding="utf-8"))
    inventoried_paths = {consumer["path"] for consumer in inventory["consumers"]}
    consumer_paths = sorted(
        path.relative_to(REPO_ROOT).as_posix()
        for path in (REPO_ROOT / "ops" / "scripts").rglob("*.py")
        if path.name != "release_status_v2.py"
        and '["compatibility_status_value"]' in path.read_text(encoding="utf-8")
    )

    assert consumer_paths
    assert set(consumer_paths) <= inventoried_paths
