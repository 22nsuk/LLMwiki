#!/usr/bin/env python3
from __future__ import annotations

import argparse
import hashlib
import re
import sys
from collections import Counter
from pathlib import Path
from typing import Any

if __package__ in (None, ""):  # pragma: no cover - direct script fallback
    sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
    from ops.scripts.core.artifact_freshness_runtime import (
        build_canonical_report_envelope,
    )
    from ops.scripts.core.artifact_io_runtime import (
        SchemaBackedReportWriteRequest,
        write_schema_backed_report,
    )
    from ops.scripts.core.frontmatter_runtime import (
        UnreadableFrontmatterError,
        frontmatter_text,
        read_page_frontmatter,
    )
    from ops.scripts.core.output_runtime import display_path
    from ops.scripts.core.policy_runtime import load_policy, report_path
    from ops.scripts.core.runtime_context import RuntimeContext
    from ops.scripts.eval.wiki_page_runtime import section_body
    from ops.scripts.registry.raw_intake_absorption_runtime import (
        absorption_audit,
        absorption_content_inputs,
        corpus_page_paths,
    )
    from ops.scripts.registry.raw_intake_input_runtime import (
        IntakeFile,
        IntakeMatrixError,
        intake_content_inputs,
        load_intake_matrix_snapshot,
        read_intake_inputs,
    )
else:
    from ops.scripts.core.artifact_freshness_runtime import (
        build_canonical_report_envelope,
    )
    from ops.scripts.core.artifact_io_runtime import (
        SchemaBackedReportWriteRequest,
        write_schema_backed_report,
    )
    from ops.scripts.core.frontmatter_runtime import (
        UnreadableFrontmatterError,
        frontmatter_text,
        read_page_frontmatter,
    )
    from ops.scripts.core.output_runtime import display_path
    from ops.scripts.core.policy_runtime import load_policy, report_path
    from ops.scripts.core.runtime_context import RuntimeContext
    from ops.scripts.eval.wiki_page_runtime import section_body
    from ops.scripts.registry.raw_intake_absorption_runtime import (
        absorption_audit,
        absorption_content_inputs,
        corpus_page_paths,
    )
    from ops.scripts.registry.raw_intake_input_runtime import (
        IntakeFile,
        IntakeMatrixError,
        intake_content_inputs,
        load_intake_matrix_snapshot,
        read_intake_inputs,
    )



DEFAULT_MATRIX = (
    "runs/run-20260422-raw-intake-registration-and-promotion/"
    "absorption/raw-intake-absorption-matrix-2026-04-22.json"
)
DEFAULT_OUT = "tmp/raw-intake-route-proposal-report.json"
PRODUCER = "ops.scripts.raw_intake_route_proposal"
SCHEMA_PATH = "ops/schemas/raw-intake-route-proposal-report.schema.json"
SOURCE_COMMAND = "python -m ops.scripts.raw_intake_route_proposal"
ALLOWED_ACTIONS = (
    "update_existing_source",
    "refresh_existing_synthesis",
    "create_new_synthesis_family",
    "keep_source_only_seed",
    "discard_from_active_routes",
)
REVIEWED_ROUTE_STATUSES = ("approved", "reviewed")
CONFIDENCE_LEVELS = ("high", "medium", "low")
ROUTE_AUDIT_REVIEW_TERMS = ("access", "power", "price", "won")
ROUTE_AUDIT_TERM_PATTERNS = {
    term: re.compile(rf"(?<![a-z0-9]){re.escape(term)}(?![a-z0-9])")
    for term in ROUTE_AUDIT_REVIEW_TERMS
}
ROUTE_AUDIT_SOURCE_FIELDS = (
    "title",
    "current_domain",
)
SOURCE_URL_RE = re.compile(r"https?://[^\s`)<>\]}]+")
SOURCE_PAGE_IDENTITY_CHECKS = {
    "matrix_title_matches_source_page_title",
    "matrix_raw_path_matches_source_page_raw_path",
    "raw_source_url_matches_source_page_url",
}


def _resolved_input_path(vault: Path, path: str | Path) -> Path:
    resolved = Path(path)
    if resolved.is_absolute():
        return resolved
    return (vault / resolved).resolve()


def _string_value(entry: dict[str, Any], key: str) -> str:
    value = entry.get(key)
    return str(value).strip() if value is not None else ""


def _route_basis(entry: dict[str, Any]) -> dict[str, str]:
    return {
        "current_topic_family": _string_value(entry, "current_topic_family"),
        "current_domain": _string_value(entry, "current_domain"),
        "title": _string_value(entry, "title"),
        "raw_path": _string_value(entry, "raw_path"),
        "source_page": _string_value(entry, "source_page"),
    }


def _page_frontmatter(text: str) -> tuple[dict[str, Any], str]:
    """Return the page's metadata and, when its header cannot be read, the reason."""
    try:
        return read_page_frontmatter(text)[0], ""
    except UnreadableFrontmatterError as exc:
        return {}, str(exc)


def _source_page_title(text: str) -> str:
    title = (section_body(text, "Title") or "").strip()
    return title.splitlines()[0].strip() if title else ""


def _source_page_raw_path(text: str) -> str:
    frontmatter, problem = _page_frontmatter(text)
    if problem:
        return ""
    raw_path = frontmatter_text(frontmatter, "raw_path")
    if raw_path:
        return raw_path
    source = section_body(text, "Source") or ""
    for value in re.findall(r"`([^`]+)`", source):
        if value.startswith("raw/"):
            return value.strip()
    return ""


def _source_page_url(text: str) -> str:
    source = section_body(text, "Source") or ""
    match = SOURCE_URL_RE.search(source)
    return match.group(0).strip() if match else ""


def _normalize_identity_value(value: str) -> str:
    text = value.replace('\\"', '"').replace("\\'", "'").replace("\\", "")
    for quote in ("'", '"', "“", "”", "‘", "’"):
        text = text.replace(quote, "")
    return " ".join(text.split()).strip().casefold()


def _identity_check(name: str, expected: str, observed: str) -> dict[str, str]:
    expected_text = str(expected or "").strip()
    observed_text = str(observed or "").strip()
    if not expected_text or not observed_text:
        return {
            "name": name,
            "status": "skipped",
            "expected": expected_text,
            "observed": observed_text,
        }
    return {
        "name": name,
        "status": (
            "pass"
            if _normalize_identity_value(expected_text) == _normalize_identity_value(observed_text)
            else "fail"
        ),
        "expected": expected_text,
        "observed": observed_text,
    }


def _identity_audit(inputs: dict[str, IntakeFile], entry: dict[str, Any]) -> dict[str, Any]:
    matrix_title = _string_value(entry, "title")
    matrix_raw_path = _string_value(entry, "raw_path")
    matrix_source_url = _string_value(entry, "source_url")

    raw = inputs[matrix_raw_path]
    raw_text = raw.text
    source_text = inputs[_string_value(entry, "source_page")].text
    raw_frontmatter, raw_problem = _page_frontmatter(raw_text)
    source_problem = _page_frontmatter(source_text)[1]
    raw_title = frontmatter_text(raw_frontmatter, "title")
    raw_source_url = frontmatter_text(raw_frontmatter, "source")
    source_title = _source_page_title(source_text) if source_text else ""
    source_raw_path = _source_page_raw_path(source_text) if source_text else ""
    source_url = _source_page_url(source_text) if source_text else ""

    checks = [
        _identity_check("matrix_title_matches_raw_title", matrix_title, raw_title),
        _identity_check("matrix_title_matches_source_page_title", matrix_title, source_title),
        _identity_check(
            "matrix_raw_path_matches_source_page_raw_path",
            matrix_raw_path,
            source_raw_path,
        ),
        _identity_check("matrix_source_url_matches_raw_source_url", matrix_source_url, raw_source_url),
        _identity_check("raw_source_url_matches_source_page_url", raw_source_url, source_url),
    ]
    if raw.status != "present":
        checks.append({
            "name": "raw_file_readable",
            "status": "fail",
            "expected": "present",
            "observed": raw.status,
        })
    for name, problem in (
        ("raw_frontmatter_readable", raw_problem),
        ("source_page_frontmatter_readable", source_problem),
    ):
        if problem:
            checks.append({"name": name, "status": "fail", "expected": "readable", "observed": problem})
    statuses = {check["status"] for check in checks}
    source_page_blocked = any(
        check["name"] in SOURCE_PAGE_IDENTITY_CHECKS
        and check["status"] == "skipped"
        and bool(check["expected"])
        for check in checks
    )
    if "fail" in statuses or ("pass" in statuses and source_page_blocked):
        status = "fail"
    elif "pass" in statuses:
        status = "pass"
    else:
        status = "skipped"
    return {"status": status, "checks": checks}


def _route_key(entry: dict[str, Any]) -> str:
    basis = _route_basis(entry)
    route_material = "\n".join(f"{key}={basis[key]}" for key in sorted(basis))
    return hashlib.sha256(route_material.encode("utf-8")).hexdigest()[:16]


def _string_list_value(entry: dict[str, Any], key: str) -> list[str]:
    value = entry.get(key)
    if isinstance(value, list):
        return [str(item).strip() for item in value if str(item).strip()]
    if isinstance(value, str):
        return [part.strip() for part in re.split(r"[,;\n]+", value) if part.strip()]
    return []


def _route_term_evidence(entry: dict[str, Any]) -> list[dict[str, Any]]:
    evidence: list[dict[str, Any]] = []
    for term, pattern in ROUTE_AUDIT_TERM_PATTERNS.items():
        fields = [
            field
            for field in ROUTE_AUDIT_SOURCE_FIELDS
            if pattern.search(_string_value(entry, field).lower())
        ]
        if fields:
            evidence.append(
                {
                    "term": term,
                    "fields": fields,
                    "match_kind": "token_boundary",
                }
            )
    return evidence


def _route_audit(
    entry: dict[str, Any],
    *,
    action: str,
    target: str,
    confidence: str,
) -> dict[str, Any]:
    match_evidence = _route_term_evidence(entry)
    evidence_terms = [str(item["term"]) for item in match_evidence]
    matched_terms = sorted(
        dict.fromkeys([*_string_list_value(entry, "matched_terms"), *evidence_terms])
    )
    matched_rule = _string_value(entry, "matched_rule")
    if not matched_rule:
        matched_rule = (
            "broad_term_review"
            if match_evidence
            else f"matrix_route:{action or 'missing_action'}"
        )
    manual_override_reason = _string_value(entry, "manual_override_reason")
    review_reasons: list[str] = []

    if match_evidence:
        review_reasons.append("broad_route_term_match")
        if not manual_override_reason:
            review_reasons.append("manual_override_reason_missing")

    if manual_override_reason:
        audit_status = "manual_override_recorded"
    elif match_evidence:
        audit_status = "review_required"
    else:
        audit_status = "clear"

    return {
        "candidate_route": {
            "proposed_action": action,
            "target": target,
            "confidence": confidence,
        },
        "matched_rule": matched_rule,
        "matched_terms": matched_terms,
        "match_evidence": match_evidence,
        "manual_override_reason": manual_override_reason,
        "audit_status": audit_status,
        "review_reasons": review_reasons,
    }


def _proposal_for_entry(
    entry: dict[str, Any], *, inputs: dict[str, IntakeFile], absorption: dict[str, Any], mode: str,
) -> dict[str, Any]:
    action = _string_value(entry, "proposed_action")
    target = _string_value(entry, "target")
    rationale = _string_value(entry, "rationale")
    confidence = _string_value(entry, "confidence")
    review_status = _string_value(entry, "review_status")
    issues: list[str] = []
    review_reasons: list[str] = []

    if action not in ALLOWED_ACTIONS:
        issues.append("unknown_proposed_action")
    if not target:
        issues.append("missing_target")
    if not rationale:
        issues.append("missing_rationale")
    if confidence not in CONFIDENCE_LEVELS:
        issues.append("unknown_confidence")
    if review_status not in REVIEWED_ROUTE_STATUSES:
        issues.append("unreviewed_route_assignment")
        review_reasons.append("route assignment has not been reviewed or approved")
    if confidence == "low":
        review_reasons.append("low confidence route assignment requires explicit review")
    if action == "keep_source_only_seed":
        review_reasons.append("source-only seed posture requires future absorption review")

    identity_audit = _identity_audit(inputs, entry)
    if identity_audit["status"] == "fail":
        issues.append("identity_mismatch")

    route_status = "fail" if issues else "pass"
    review_gate = "satisfied" if route_status == "pass" else "required"
    closeout_status = "not_checked"
    if mode == "absorption_closeout":
        if action != "discard_from_active_routes":
            source_raw_path = _source_page_raw_path(inputs[_string_value(entry, "source_page")].text)
            if not source_raw_path or source_raw_path != _string_value(entry, "raw_path"):
                issues.append("source_raw_path_not_bound")
        if absorption["status"] == "fail":
            issues.append("absorption_incomplete")
        closeout_status = "fail" if issues else "pass"

    return {
        "registry_id": _string_value(entry, "registry_id"),
        "source_page": _string_value(entry, "source_page"),
        "raw_path": _string_value(entry, "raw_path"),
        "route_key": _route_key(entry),
        "route_basis": _route_basis(entry),
        "proposed_action": action,
        "target": target,
        "confidence": confidence,
        "review_status": review_status,
        "route_audit": _route_audit(
            entry,
            action=action,
            target=target,
            confidence=confidence,
        ),
        "identity_audit": identity_audit,
        "review_gate": review_gate,
        "route_status": route_status,
        "absorption_audit": absorption,
        "closeout_status": closeout_status,
        "issues": issues,
        "review_reasons": review_reasons,
    }


def build_report(
    vault: Path,
    *,
    matrix_path: str | Path = DEFAULT_MATRIX,
    mode: str = "route_proposal",
    context: RuntimeContext | None = None,
) -> dict[str, Any]:
    if mode not in {"route_proposal", "absorption_closeout"}:
        raise ValueError(f"unsupported raw intake mode: {mode}")
    policy, resolved_policy_path = load_policy(vault)
    runtime_context = context or RuntimeContext.from_policy(policy)
    generated_at = runtime_context.isoformat_z()
    resolved_matrix_path = _resolved_input_path(vault, matrix_path)
    matrix, matrix_text = load_intake_matrix_snapshot(resolved_matrix_path)
    entries = matrix["matrix"]
    inputs = read_intake_inputs(vault, entries)
    page_paths = corpus_page_paths(vault) if mode == "absorption_closeout" else {}
    audits = [
        absorption_audit(vault, entry, inputs, page_paths)
        if mode == "absorption_closeout"
        else {"status": "not_checked", "target_page": "", "checks": []}
        for entry in entries
    ]
    proposals = [
        _proposal_for_entry(entry, inputs=inputs, absorption=audit, mode=mode)
        for entry, audit in zip(entries, audits, strict=True)
    ]
    blocking = [
        {
            "registry_id": proposal["registry_id"],
            "source_page": proposal["source_page"],
            "issues": proposal["issues"],
        }
        for proposal in proposals
        if proposal["issues"]
    ]
    review_gate_counts = Counter(proposal["review_gate"] for proposal in proposals)
    closeout_counts = Counter(proposal["closeout_status"] for proposal in proposals)
    audit_status_counts = Counter(
        proposal["route_audit"]["audit_status"] for proposal in proposals
    )
    identity_status_counts = Counter(
        proposal["identity_audit"]["status"] for proposal in proposals
    )
    status = "fail" if blocking else "pass"

    return {
        **build_canonical_report_envelope(
            vault,
            generated_at=generated_at,
            artifact_kind="raw_intake_route_proposal_report",
            producer=PRODUCER,
            source_command=SOURCE_COMMAND,
            resolved_policy_path=resolved_policy_path,
            schema_path=SCHEMA_PATH,
            source_paths=[
                "ops/scripts/registry/raw_intake_route_proposal.py",
                "ops/scripts/registry/raw_intake_input_runtime.py",
                "ops/scripts/registry/raw_intake_absorption_runtime.py",
                "ops/scripts/core/frontmatter_runtime.py",
                "ops/scripts/core/yaml_runtime.py",
            ],
            text_inputs={
                "matrix": matrix_text,
                "mode": mode, **intake_content_inputs(entries, inputs),
                **(absorption_content_inputs(audits, inputs, page_paths) if mode == "absorption_closeout" else {}),
            },
        ),
        "schema_version": 2,
        "vault": report_path(vault, vault),
        "mode": mode,
        "status": status,
        "matrix": {
            "path": report_path(vault, resolved_matrix_path),
            "scope": str(matrix.get("scope", "")).strip(),
            "declared_source_count": int(matrix.get("source_count", 0) or 0),
            "entry_count": len(proposals),
        },
        "policy": {
            "path": report_path(vault, resolved_policy_path),
            "version": policy.get("version"),
        },
        "allowed_actions": list(ALLOWED_ACTIONS),
        "reviewed_route_statuses": list(REVIEWED_ROUTE_STATUSES),
        "summary": {
            "entry_count": len(proposals),
            "blocking_issue_count": len(blocking),
            "review_required_count": int(review_gate_counts.get("required", 0)),
            "review_satisfied_count": int(review_gate_counts.get("satisfied", 0)),
            "closeout_pass_count": int(closeout_counts.get("pass", 0)),
            "closeout_fail_count": int(closeout_counts.get("fail", 0)),
            "closeout_not_checked_count": int(closeout_counts.get("not_checked", 0)),
            "absorption_pass_count": sum(audit["status"] == "pass" for audit in audits),
            "absorption_not_applicable_count": sum(audit["status"] == "not_applicable" for audit in audits),
            "audit_clear_count": int(audit_status_counts.get("clear", 0)),
            "audit_review_required_count": int(
                audit_status_counts.get("review_required", 0)
            ),
            "audit_manual_override_count": int(
                audit_status_counts.get("manual_override_recorded", 0)
            ),
            "identity_pass_count": int(identity_status_counts.get("pass", 0)),
            "identity_fail_count": int(identity_status_counts.get("fail", 0)),
            "identity_skipped_count": int(identity_status_counts.get("skipped", 0)),
        },
        "blocking_issues": blocking,
        "proposals": proposals,
    }


def write_report(vault: Path, report: dict[str, Any], out_path: str | None = None) -> Path:
    return write_schema_backed_report(
        SchemaBackedReportWriteRequest(
            vault=vault,
            payload=report,
            schema_path=SCHEMA_PATH,
            out_path=out_path,
            default_relative_path=DEFAULT_OUT,
            context="raw intake route proposal schema validation failed",
            trailing_newline=True,
        )
    )


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Build a deterministic raw-intake route proposal and absorption closeout gate.",
    )
    parser.add_argument("--vault", default=".")
    parser.add_argument("--matrix", default=DEFAULT_MATRIX)
    parser.add_argument("--out", default=DEFAULT_OUT)
    parser.add_argument(
        "--mode",
        choices=("route_proposal", "absorption_closeout"),
        default="route_proposal",
    )
    parser.add_argument("--fail-on-fail", action="store_true")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    vault = Path(args.vault).resolve()
    try:
        report = build_report(vault, matrix_path=args.matrix, mode=args.mode)
    except IntakeMatrixError as exc:
        print(f"intake matrix admission failed: {exc}", file=sys.stderr)
        return 2
    path = write_report(vault, report, args.out)
    print(display_path(vault, path))
    if args.fail_on_fail and report["status"] == "fail":
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
