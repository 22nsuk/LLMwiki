#!/usr/bin/env python3
from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path
from typing import Any

if __package__ in (None, ""):  # pragma: no cover - direct script fallback
    sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
    from ops.scripts.core.artifact_io_runtime import (
        SchemaBackedReportWriteRequest,
        resolve_schema_backed_report_output_path,
        write_schema_backed_report,
    )
    from ops.scripts.core.output_runtime import (
        display_path,
        resolve_repo_output_path,
        write_output_text,
    )
    from ops.scripts.core.policy_runtime import load_policy
    from ops.scripts.core.registry_exceptions_runtime import RawRegistryRuntimeError
    from ops.scripts.core.schema_constants_runtime import (
        RAW_REGISTRY_EXPORT_SCHEMA_PATH,
    )
    from ops.scripts.registry.raw_registry_runtime import (
        build_raw_registry_export,
        enrich_registry_entries_with_inventory,
        load_exported_registry_enrichment,
        parse_raw_registry_pages,
        registry_entry_page_paths,
        registry_summary_page_path,
    )
    from ops.scripts.registry.raw_registry_shard_policy_sync import (
        discover_raw_registry_shards,
    )
else:
    from ops.scripts.core.artifact_io_runtime import (
        SchemaBackedReportWriteRequest,
        resolve_schema_backed_report_output_path,
        write_schema_backed_report,
    )
    from ops.scripts.core.output_runtime import (
        display_path,
        resolve_repo_output_path,
        write_output_text,
    )
    from ops.scripts.core.policy_runtime import load_policy
    from ops.scripts.core.registry_exceptions_runtime import RawRegistryRuntimeError
    from ops.scripts.core.schema_constants_runtime import (
        RAW_REGISTRY_EXPORT_SCHEMA_PATH,
    )

    from .raw_registry_runtime import (
        build_raw_registry_export,
        enrich_registry_entries_with_inventory,
        load_exported_registry_enrichment,
        parse_raw_registry_pages,
        registry_entry_page_paths,
        registry_summary_page_path,
    )
    from .raw_registry_shard_policy_sync import discover_raw_registry_shards

DEFAULT_POLICY = "ops/policies/wiki-maintainer-policy.yaml"


def _serialized_export(payload: dict[str, Any]) -> str:
    return json.dumps(payload, ensure_ascii=False, indent=2)


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _load_stored_export(path: Path) -> tuple[dict[str, Any], str, bytes]:
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return {}, "missing", b""
    except OSError:
        return {}, "read_error", b""
    try:
        payload = json.loads(raw.decode("utf-8"))
    except json.JSONDecodeError:
        return {}, "decode_error", raw
    except UnicodeError:
        return {}, "read_error", raw
    if not isinstance(payload, dict):
        return {}, "type_error", raw
    return payload, "ok", raw


def _require_previously_exported_shards(
    vault: Path, previous: dict[str, Any], entry_pages: list[Path],
) -> None:
    recorded_pages = previous.get("entry_pages")
    if not isinstance(recorded_pages, list):
        raise ValueError("previous raw registry export has no usable entry_pages list")

    selected = {page.relative_to(vault) for page in entry_pages}
    vault_root = vault.resolve()
    omitted: set[Path] = set()
    for recorded in recorded_pages:
        if not isinstance(recorded, str):
            raise ValueError("previous raw registry export has an invalid entry_pages path")
        relative = Path(recorded)
        # Stored exports are derived data, not authority to inspect arbitrary
        # paths. Only consider vault-relative paths in the exported format.
        if not relative.parts or relative.anchor or ".." in relative.parts:
            raise ValueError("previous raw registry export has a non-relative entry_pages path")
        if relative in selected:
            continue
        candidate = vault / relative
        if not candidate.parent.resolve().is_relative_to(vault_root):
            raise ValueError(f"previous export shard parent escapes vault: {relative.as_posix()}")
        try:
            candidate.lstat()
        except FileNotFoundError:
            continue
        omitted.add(relative)

    if omitted:
        pages = ", ".join(sorted(path.as_posix() for path in omitted))
        raise ValueError(
            f"raw registry policy omits previously exported shard page(s) still present: {pages}; "
            "restore the effective policy or complete the reviewed shard retirement before exporting"
        )


def _registration_ids(export: dict[str, Any], *, label: str) -> set[str]:
    entries = export.get("entries")
    count = export.get("entry_count")
    if (
        not isinstance(entries, list)
        or not isinstance(count, int)
        or isinstance(count, bool)
        or count != len(entries)
    ):
        raise ValueError(f"{label} raw registry export has an inconsistent entries list")
    ids: set[str] = set()
    for entry in entries:
        registry_id = entry.get("registry_id") if isinstance(entry, dict) else None
        if not isinstance(registry_id, str) or not registry_id.strip() or registry_id in ids:
            raise ValueError(f"{label} raw registry export has a missing or duplicate registry_id")
        ids.add(registry_id)
    return ids


def _require_registration_continuity(
    previous: dict[str, Any],
    candidate: dict[str, Any],
    previous_bytes: bytes,
    *,
    retired_registry_ids: tuple[str, ...],
    previous_export_sha256: str | None,
) -> None:
    # registry_id is globally unique under the registry policy. A shard move
    # or storage-path correction retaining that identity is not a retirement.
    current_ids = _registration_ids(candidate, label="candidate")
    if not previous_bytes:
        if retired_registry_ids or previous_export_sha256 is not None:
            raise ValueError("registry retirement requires an existing valid export")
        return

    missing = _registration_ids(previous, label="previous") - current_ids
    if retired_registry_ids or previous_export_sha256 is not None:
        if not retired_registry_ids or previous_export_sha256 != hashlib.sha256(previous_bytes).hexdigest():
            raise ValueError("registry retirement requires exact IDs and matching previous export SHA-256")
        approved = set(retired_registry_ids)
        if len(approved) != len(retired_registry_ids) or approved != missing:
            raise ValueError("approved registry retirement IDs must exactly match omitted registry IDs")
    elif missing:
        raise ValueError(
            "raw registry export omits previously exported registry IDs: "
            f"{', '.join(sorted(missing))}; restore registrations or explicitly review retirement"
        )


def build_current_raw_registry_export(
    vault: Path,
    policy_path: str | None = None,
    *,
    out_path: str | Path | None = None,
    retired_registry_ids: tuple[str, ...] = (),
    previous_export_sha256: str | None = None,
) -> tuple[dict[str, Any], Path]:
    policy, _ = load_policy(vault, policy_path or DEFAULT_POLICY)
    registry_contract = policy["registry_contract"]
    summary_page = registry_summary_page_path(vault, registry_contract)
    entry_pages = registry_entry_page_paths(vault, registry_contract)
    destination = resolve_schema_backed_report_output_path(
        vault,
        out_path,
        default_relative_path=registry_contract["raw_registry_export"],
    )
    # Do not discard the only available history when it is unreadable.
    previous, status, previous_bytes = _load_stored_export(destination)
    if status not in {"ok", "missing"}:
        raise ValueError(f"previous raw registry export is unusable ({status}); restore or review its backup")
    if status == "ok":
        _require_previously_exported_shards(vault, previous, entry_pages)

    # A valid but incomplete effective policy must not certify or overwrite a
    # registry export. Use the same discovery rules as the shard sync command.
    discovered_paths = {shard["path"] for shard in discover_raw_registry_shards(vault)}
    missing = discovered_paths - set(registry_contract["raw_registry_shard_pages"])
    if missing:
        raise ValueError(
            f"raw registry policy omits {len(missing)} discovered shard page(s); "
            "run raw-registry-shard-policy-sync-check and restore the effective policy before exporting"
        )

    entries = enrich_registry_entries_with_inventory(
        vault,
        parse_raw_registry_pages(entry_pages),
        exported_enrichment=load_exported_registry_enrichment(destination),
    )
    export = build_raw_registry_export(
        entries,
        summary_page.relative_to(vault).as_posix(),
        [page.relative_to(vault).as_posix() for page in entry_pages],
    )
    _require_registration_continuity(
        previous,
        export,
        previous_bytes,
        retired_registry_ids=retired_registry_ids,
        previous_export_sha256=previous_export_sha256,
    )
    return export, destination


def raw_registry_export_check(
    vault: Path,
    policy_path: str | None = None,
    *,
    out_path: str | Path | None = None,
) -> dict[str, Any]:
    if not any((vault / surface).exists() for surface in ("raw", "wiki", "system")):
        return {
            "status": "pass",
            "check_status": "not_applicable",
            "path": "",
            "reason": "corpus registry surfaces are absent",
        }

    try:
        candidate_export, destination = build_current_raw_registry_export(
            vault,
            policy_path,
            out_path=out_path,
        )
    except (KeyError, OSError, UnicodeError, ValueError, RawRegistryRuntimeError) as exc:
        return {
            "status": "fail",
            "check_status": "candidate_unavailable",
            "path": "",
            "reason": f"{exc.__class__.__name__}: {exc}",
        }

    stored_text = ""
    stored_load_status = "missing"
    if destination.exists():
        try:
            stored_text = destination.read_text(encoding="utf-8")
            stored_load_status = "ok"
        except (OSError, UnicodeError):
            stored_load_status = "read_error"

    candidate_text = _serialized_export(candidate_export)
    stored_payload, parsed_status, _ = _load_stored_export(destination)
    if stored_load_status == "ok" and parsed_status != "ok":
        stored_load_status = parsed_status

    if stored_load_status == "ok" and stored_text == candidate_text:
        check_status = "match"
    elif stored_load_status == "ok" and stored_payload == candidate_export:
        check_status = "format_mismatch"
    else:
        check_status = stored_load_status if stored_load_status != "ok" else "mismatch"

    stored_entries = stored_payload.get("entries") if isinstance(stored_payload, dict) else []
    return {
        "status": "pass" if check_status == "match" else "fail",
        "check_status": check_status,
        "path": display_path(vault, destination),
        "candidate": {
            "entry_count": int(candidate_export.get("entry_count", 0)),
            "sha256": _sha256_text(candidate_text),
        },
        "stored": {
            "load_status": stored_load_status,
            "entry_count": len(stored_entries) if isinstance(stored_entries, list) else None,
            "sha256": _sha256_text(stored_text) if stored_text else "",
        },
    }


def _check_report_aliases_export(export_path: Path, report_path: Path) -> bool:
    if report_path.resolve() == export_path:
        return True
    try:
        return report_path.samefile(export_path)
    except FileNotFoundError:
        return False


def write_raw_registry_export_check_report(
    vault: Path,
    report: dict[str, Any],
    out_path: str | Path,
) -> Path:
    destination = vault / out_path if not Path(out_path).is_absolute() else Path(out_path)
    return write_output_text(destination, json.dumps(report, ensure_ascii=False, indent=2))


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--vault", default=".")
    ap.add_argument("--policy", default=DEFAULT_POLICY)
    ap.add_argument("--out")
    ap.add_argument("--check", action="store_true")
    ap.add_argument(
        "--check-out",
        help="Write the check report to a path distinct from the checked raw registry export.",
    )
    ap.add_argument(
        "--retire-registry-id", action="append", default=[],
        help="Explicitly reviewed omitted registry ID; repeat for each approved retirement (write only).",
    )
    ap.add_argument(
        "--previous-export-sha256",
        help="SHA-256 of the exact reviewed existing export; required with --retire-registry-id.",
    )
    args = ap.parse_args(argv)
    if args.check and (args.retire_registry_id or args.previous_export_sha256 is not None):
        ap.error("registry retirement approval is write-only")

    vault = Path(args.vault)
    if args.check:
        out_path: str | Path | None = args.out
        if args.check_out:
            try:
                if not out_path:
                    policy, _ = load_policy(vault, args.policy or DEFAULT_POLICY)
                    out_path = policy["registry_contract"]["raw_registry_export"]
                # Resolve the selected export even for failed or not-applicable
                # checks, and use that same destination for the check itself.
                out_path = resolve_repo_output_path(vault, out_path)
                if _check_report_aliases_export(out_path, vault / args.check_out):
                    ap.error("--check-out must not refer to the checked raw registry export")
            except (KeyError, OSError, RuntimeError, ValueError) as exc:
                ap.error(f"cannot validate --check-out against the checked export: {exc}")
        report = raw_registry_export_check(vault, args.policy, out_path=out_path)
        if args.check_out:
            destination = write_raw_registry_export_check_report(vault, report, args.check_out)
            print(display_path(vault, destination))
        else:
            print(json.dumps(report, ensure_ascii=False, indent=2))
        raise SystemExit(0 if report["status"] == "pass" else 1)

    export, destination = build_current_raw_registry_export(
        vault,
        args.policy,
        out_path=args.out,
        retired_registry_ids=tuple(args.retire_registry_id),
        previous_export_sha256=args.previous_export_sha256,
    )
    destination = write_schema_backed_report(
        SchemaBackedReportWriteRequest(
            vault=vault,
            payload=export,
            schema_path=RAW_REGISTRY_EXPORT_SCHEMA_PATH,
            out_path=destination,
            default_relative_path=destination.relative_to(vault.resolve()).as_posix(),
            context="raw registry export schema validation failed",
            trailing_newline=False,
        )
    )
    print(display_path(vault, destination))


if __name__ == "__main__":
    main()
