"""Transfer a verified source ZIP and a fixed, public subset of release evidence."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import stat
import tempfile
import zipfile
from pathlib import Path
from typing import Any

from ops.scripts.core.artifact_io_runtime import read_json_object
from ops.scripts.core.execution_lane_guard import build_result
from ops.scripts.core.schema_runtime import (
    load_schema_with_vault_override,
    validate_or_raise,
)
from ops.scripts.core.source_revision_runtime import resolve_source_revision
from ops.scripts.core.source_tree_fingerprint_runtime import (
    release_source_tree_fingerprint,
)
from ops.scripts.eval.wiki_manifest import (
    ARCHIVE_SELF_DESCRIPTION_PATH,
    build_manifest,
    sha256_file,
)
from ops.scripts.release import (
    release_live_artifact_attestation as live,
    release_sealed_run_manifest as sealed,
)
from ops.scripts.release.external_report_reference_manifest import (
    DEFAULT_OUT as DEFAULT_EXTERNAL,
)
from ops.scripts.release.release_run_manifest import (
    DEFAULT_DISTRIBUTION_ZIP,
    DEFAULT_SOURCE_PACKAGE_SMOKE,
)
from ops.scripts.release.release_smoke import _verify_release_archive
from ops.scripts.release.release_status_v2 import release_status_v2_view

SCHEMA = "ops/schemas/release-handoff.schema.json"
SOURCE = "live-source.zip"
RECEIPT = "release-handoff.json"
FINALITY = "ops/reports/release-closeout-finality-attestation.json"
POST_SEAL = "build/release/release-post-seal-attestation.json"
OPERATOR = "ops/operator/operator-release-summary.json"
AUDIT = "build/release/private-audit-pack.zip"
REPORTS = {
    "closeout": live.DEFAULT_CLOSEOUT_SUMMARY,
    "batch": live.DEFAULT_BATCH_MANIFEST,
    "self_check": live.DEFAULT_SELF_CHECK,
    "finality": FINALITY,
    "post_seal": POST_SEAL,
    "operator": OPERATOR,
}
# Sealed validation and the receipt reader use canonical vault-relative inputs.
HANDOFF_PATHS = {
    **REPORTS,
    "source_zip": DEFAULT_DISTRIBUTION_ZIP,
    "smoke": DEFAULT_SOURCE_PACKAGE_SMOKE,
    "run": sealed.DEFAULT_RUN_MANIFEST,
    "sealed": sealed.DEFAULT_OUT,
    "sealed_post_seal": sealed.DEFAULT_POST_SEAL_ATTESTATION,
    "external": DEFAULT_EXTERNAL,
}


def _load_reports(vault: Path, revision: str) -> dict[str, dict[str, Any]]:
    reports = {}
    for key, name in REPORTS.items():
        report = read_json_object(vault / name)
        schema = f"ops/schemas/{Path(name).stem}.schema.json"
        validate_or_raise(report, load_schema_with_vault_override(vault, schema), context=name)
        if report["source_revision"] != revision:
            raise ValueError(f"stale handoff input: {name}")
        reports[key] = report
    if any(report["source_tree_fingerprint"] != reports["batch"]["source_tree_fingerprint"] for report in reports.values()):
        raise ValueError("handoff reports belong to different source trees")
    return reports


def _receipt(vault: Path, revision: str, source: Path) -> dict[str, Any]:
    reports = _load_reports(vault, revision)
    batch = reports["batch"]
    axes = release_status_v2_view(batch)
    seal = reports["post_seal"]
    finality = reports["finality"]
    digests = {key: sha256_file(vault / path) for key, path in REPORTS.items()}
    source_sha = sha256_file(source)
    audit = live._audit_pack_manifest(vault, AUDIT)
    evidence = batch["audit_materialization"]["evidence_set_digest"]
    if (
        seal["verification"]["status"] != "pass"
        or seal["bindings"]["source_zip_sha256"] != source_sha
        or seal["bindings"]["release_closeout_batch_manifest_sha256"] != digests["batch"]
        or seal["bindings"]["release_evidence_closeout_self_check_sha256"] != digests["self_check"]
        or seal["bindings"]["operator_release_summary_sha256"] != digests["operator"]
        or finality["batch_manifest"]["raw_digest"] != digests["batch"]
        or finality["self_check"]["raw_digest"] != digests["self_check"]
        or audit["source_zip_sha256"] != source_sha
        or audit["evidence_set_digest"] != evidence
    ):
        raise ValueError("release evidence bindings disagree")
    return {
        "$schema": SCHEMA,
        "schema_version": 1,
        "source_revision": revision,
        "source_tree_fingerprint": batch["source_tree_fingerprint"],
        "source_zip_sha256": source_sha,
        "private_digests": {**digests, "audit": sha256_file(vault / AUDIT)},
        "finality_status": finality["finality_status"],
        "post_seal_status": seal["status"],
        "generated_at": seal["generated_at"],
        "closeout": {
            "machine_release_allowed": reports["closeout"]["machine_release_allowed"],
            "clean_release_ready": reports["closeout"]["clean_release_ready"],
            "source_tree_fingerprint": reports["closeout"]["source_tree_fingerprint"],
        },
        "batch": {
            "batch_integrity_status": batch["batch_integrity_status"],
            "release_authority_status": axes["release_authority_status"],
            "semantic_release_status": axes["semantic_release_status"],
            "sealed_release_status": axes["sealed_release_status"],
            "distribution_package": {"sha256": batch["distribution_package"]["sha256"]},
            "external_source_zip_bound": {"sha256": batch["external_source_zip_bound"]["sha256"]},
            "audit_materialization": {"evidence_set_digest": evidence},
            "source_tree_fingerprint": batch["source_tree_fingerprint"],
        },
        "self_check": {
            "status": reports["self_check"]["status"]["result"],
            "source_tree_fingerprint": reports["self_check"]["source_tree_fingerprint"],
        },
    }


def _verify_source(vault: Path, source: Path, revision: str, fingerprint: str) -> None:
    metadata = live._source_zip_release_metadata(source)
    root = metadata["archive_root_name"]
    if (
        metadata["source_revision"] != revision
        or metadata["source_tree_fingerprint"] != fingerprint
        or not re.fullmatch(r"[A-Za-z0-9_-][A-Za-z0-9._-]*", root)
    ):
        raise ValueError("source ZIP revision, fingerprint or root mismatch")
    _verify_release_archive(source, root)
    manifest = build_manifest(vault, vault / "ops/manifest.json")
    expected = {f"{root}/{row['path']}": row for row in manifest["files"]}
    with zipfile.ZipFile(source) as archive:
        names = [*expected, f"{root}/{ARCHIVE_SELF_DESCRIPTION_PATH}"]
        if sorted(archive.namelist()) != sorted(names):
            raise ValueError("source ZIP inventory differs from checkout")
        for member in archive.infolist():
            if stat.S_ISLNK(member.external_attr >> 16):
                raise ValueError("source ZIP contains a symlink")
            row = expected.get(member.filename)
            if row and (
                member.file_size != row["size_bytes"]
                or hashlib.sha256(archive.read(member)).hexdigest() != row["sha256"]
            ):
                raise ValueError("source ZIP bytes differ from checkout")


def verify(vault: Path, receipt: dict[str, Any], source: Path, revision: str) -> None:
    validate_or_raise(receipt, load_schema_with_vault_override(vault, SCHEMA), context=RECEIPT)
    fingerprint = release_source_tree_fingerprint(vault)
    digest = sha256_file(source)
    if (
        revision != resolve_source_revision(vault).revision
        or receipt["source_revision"] != revision
        or any(receipt[key]["source_tree_fingerprint"] != fingerprint for key in ("batch", "closeout", "self_check"))
        or receipt["source_tree_fingerprint"] != fingerprint
        or receipt["source_zip_sha256"] != digest
        or receipt["batch"]["distribution_package"]["sha256"] != digest
        or receipt["batch"]["external_source_zip_bound"]["sha256"] != digest
    ):
        raise ValueError("handoff does not match checkout or source ZIP")
    _verify_source(vault, source, revision, fingerprint)


def pack(vault: Path, source_zip: str = DEFAULT_DISTRIBUTION_ZIP) -> Path:
    if build_result(vault, target="release-distribution-zip")["detected_lane"] != "full_vault":
        raise ValueError("release handoff creation requires a full vault")
    revision = resolve_source_revision(vault).revision
    source = vault / source_zip
    receipt = _receipt(vault, revision, source)
    destination = vault / "build/release" / f"release-handoff-{revision}.zip"
    with tempfile.TemporaryDirectory(dir=destination.parent) as tmp:
        candidate = Path(tmp) / destination.name
        snapshot = Path(tmp) / SOURCE
        snapshot.write_bytes(source.read_bytes())
        verify(vault, receipt, snapshot, revision)
        with zipfile.ZipFile(candidate, "w") as archive:
            archive.writestr(SOURCE, snapshot.read_bytes())
            archive.writestr(RECEIPT, json.dumps(receipt, sort_keys=True))
        candidate.replace(destination)
    return destination


def unpack(vault: Path, path: Path, revision: str, approved_sha256: str) -> None:
    if not path.is_file() or sha256_file(path) != approved_sha256:
        raise ValueError("missing handoff or unapproved SHA-256")
    destination = vault / "build/release/verified"
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=destination.parent) as tmp:
        stage = Path(tmp) / "verified"
        stage.mkdir()
        with zipfile.ZipFile(path) as archive:
            if sorted(archive.namelist()) != sorted([SOURCE, RECEIPT]):
                raise ValueError("unexpected handoff inventory")
            receipt = json.loads(archive.read(RECEIPT))
            source = stage / SOURCE
            source.write_bytes(archive.read(SOURCE))
        verify(vault, receipt, source, revision)
        audit = {
            "source_of_truth": RECEIPT,
            "source_zip": {"sha256": receipt["source_zip_sha256"], "path": SOURCE, "status": "materialized"},
            "evidence_set_digest": receipt["batch"]["audit_materialization"]["evidence_set_digest"],
            "packed_entry_count": 1,
        }
        with zipfile.ZipFile(stage / "release-evidence-bundle.zip", "w") as bundle:
            bundle.writestr(RECEIPT, json.dumps(receipt, sort_keys=True))
            bundle.writestr(live.AUDIT_PACK_MANIFEST, json.dumps(audit, sort_keys=True))
        for key in ("closeout", "batch", "self_check"):
            projection = {
                **receipt[key],
                "artifact_kind": f"release_handoff_{key}",
                "producer": "ops.scripts.release.release_handoff",
                "source_revision": revision,
                "generated_at": receipt["generated_at"],
            }
            (stage / f"{key}.json").write_text(json.dumps(projection, sort_keys=True), encoding="utf-8")
        stage.rename(destination)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    layout = commands.add_parser("check-layout")
    layout.add_argument("--vault", type=Path, required=True)
    for key in HANDOFF_PATHS:
        layout.add_argument("--" + key.replace("_", "-"), required=True)
    produce = commands.add_parser("pack")
    produce.add_argument("--vault", type=Path, default=Path.cwd())
    produce.add_argument("--source-zip", default=DEFAULT_DISTRIBUTION_ZIP)
    consume = commands.add_parser("unpack")
    consume.add_argument("--handoff", required=True, type=Path)
    consume.add_argument("--revision", required=True)
    consume.add_argument("--sha256", required=True)
    args = parser.parse_args()
    if args.command == "unpack":
        unpack(Path.cwd(), args.handoff, args.revision, args.sha256)
        return
    vault = args.vault.resolve()
    if vault != Path.cwd():
        parser.error("release-handoff requires VAULT to be the working directory. Run make -C <vault> release-handoff")
    if args.command == "check-layout":
        for key, expected in HANDOFF_PATHS.items():
            if getattr(args, key) != expected:
                parser.error(f"release-handoff requires the canonical {key} path {expected}")
    else:
        path = pack(vault, args.source_zip)
        print(f"{sha256_file(path)}  {path.relative_to(vault)}")


if __name__ == "__main__":
    main()
