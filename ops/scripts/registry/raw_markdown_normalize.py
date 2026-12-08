#!/usr/bin/env python3
from __future__ import annotations

import argparse
import base64
import datetime as dt
import json
import sys
from pathlib import Path
from typing import Any

if __package__ in (None, ""):  # pragma: no cover - direct script fallback
    sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
    from ops.scripts.core.output_runtime import resolve_output_path, write_output_text
    from ops.scripts.core.policy_runtime import load_policy, report_path
    from ops.scripts.core.runtime_context import RuntimeContext
    from ops.scripts.core.schema_constants_runtime import (
        RAW_MARKDOWN_NORMALIZATION_REPORT_SCHEMA_PATH,
    )
    from ops.scripts.registry.raw_markdown_runtime import (
        RawMarkdownNormalizationResult,
        iter_raw_markdown_paths,
        normalize_raw_markdown_file,
        raw_normalization_recovery_root,
        require_raw_recovery_clear,
        write_raw_markdown_updates,
    )
else:
    from ops.scripts.core.output_runtime import resolve_output_path, write_output_text
    from ops.scripts.core.policy_runtime import load_policy, report_path
    from ops.scripts.core.runtime_context import RuntimeContext
    from ops.scripts.core.schema_constants_runtime import (
        RAW_MARKDOWN_NORMALIZATION_REPORT_SCHEMA_PATH,
    )

    from .raw_markdown_runtime import (
        RawMarkdownNormalizationResult,
        iter_raw_markdown_paths,
        normalize_raw_markdown_file,
        raw_normalization_recovery_root,
        require_raw_recovery_clear,
        write_raw_markdown_updates,
    )


def _report_value(value: Any) -> Any:
    """Project typed YAML values into deterministic JSON report values."""
    if isinstance(value, dt.date):
        return value.isoformat()
    if isinstance(value, bytes):
        return base64.b64encode(value).decode("ascii")
    if isinstance(value, set):
        return sorted((_report_value(item) for item in value), key=json.dumps)
    if isinstance(value, (list, tuple)):
        return [_report_value(item) for item in value]
    if isinstance(value, dict):
        projected = {}
        for key, item in value.items():
            name = _report_value(key)
            # JSON object names are strings, including numeric, boolean and null keys.
            if not isinstance(name, str):
                name = json.dumps(name)
            if name in projected:
                raise ValueError(f"duplicate JSON key in YAML metadata: {name!r}")
            projected[name] = _report_value(item)
        return projected
    return value


def _require_safe_report_destination(
    vault: Path,
    destination: Path,
    file_plans: dict[tuple[int, int], tuple[Path, tuple[str, str]]],
) -> None:
    # Keep the selected-input guard even for explicit targets outside raw.
    try:
        destination_stat = destination.stat()
    except FileNotFoundError:
        destination_identity = None
    else:
        destination_identity = (destination_stat.st_dev, destination_stat.st_ino)
        if destination_identity in file_plans:
            source_path, _ = file_plans[destination_identity]
            raise ValueError(
                f"normalization report would overwrite a source file: {report_path(vault, source_path)}"
            )

    # Raw inventory includes non-Markdown files and files outside the selection.
    raw_root = vault / "raw"
    resolved_raw = raw_root.resolve()
    if (
        destination.resolve().is_relative_to(resolved_raw)
        or destination.parent.resolve().is_relative_to(resolved_raw)
    ):
        raise ValueError("normalization report cannot use the raw directory")

    if destination_identity is None:
        return
    # An existing report destination outside raw may still alias a raw file.
    # Inspect identities only; hashing the entire inventory is unnecessary.
    for raw_path in raw_root.rglob("*"):
        try:
            info = raw_path.stat()
        except FileNotFoundError:
            continue
        if (info.st_dev, info.st_ino) == destination_identity:
            raise ValueError(
                f"normalization report would overwrite a raw file: {report_path(vault, raw_path)}"
            )


def _normalize_with_report(
    vault: Path,
    target_path: Path,
    *,
    write: bool,
    policy_path: str | None = None,
    context: RuntimeContext | None = None,
    report_destination: Path | None = None,
) -> tuple[dict, str]:
    policy, resolved_policy_path = load_policy(vault, policy_path)
    runtime_context = context or RuntimeContext.from_policy(policy)
    recovery_root = raw_normalization_recovery_root(vault)
    if report_destination is not None and report_destination.resolve().is_relative_to(recovery_root):
        raise ValueError("normalization report cannot use a reserved recovery directory")
    if write:
        require_raw_recovery_clear(recovery_root)
    results = []
    pending_writes: list[tuple[Path, RawMarkdownNormalizationResult]] = []
    # Several directory entries can name the same writable file. Keep the
    # snapshot and proposed content for each inode until planning is complete.
    file_plans: dict[tuple[int, int], tuple[Path, tuple[str, str]]] = {}
    changed_count = 0
    manual_review_count = 0

    for path in iter_raw_markdown_paths(target_path):
        result = normalize_raw_markdown_file(vault, path)
        identity = result.source_identity
        hashes = (result.pre_sha256, result.post_sha256)
        if identity in file_plans:
            first_path, first_hashes = file_plans[identity]
            if first_hashes != hashes:
                raise ValueError(f"conflicting normalization for {first_path} and {path}")
        else:
            file_plans[identity] = path, hashes
            if result.changed:
                changed_count += 1
                if write:
                    pending_writes.append((path, result))
        if result.manual_review_required:
            manual_review_count += 1
        results.append(
            {
                "path": result.path,
                "changed": result.changed,
                "frontmatter_present_before": result.frontmatter_present_before,
                "pre_sha256": result.pre_sha256,
                "post_sha256": result.post_sha256,
                "metadata": _report_value(result.metadata),
                "removed_noise_classes": result.removed_noise_classes,
                "manual_review_required": result.manual_review_required,
                "manual_review_reasons": result.manual_review_reasons,
            }
        )

    # A report is a separate artifact, not a replacement for its input.
    # Check inode identity as well as ordinary paths, including aliases,
    # before any of the planned source writes or the report write.
    if report_destination is not None:
        _require_safe_report_destination(vault, report_destination, file_plans)

    mode = "write" if write else "report-only"
    report = {
        "$schema": RAW_MARKDOWN_NORMALIZATION_REPORT_SCHEMA_PATH,
        "vault": report_path(vault, vault),
        "generated_at": runtime_context.isoformat_z(),
        "policy": {
            "path": report_path(vault, resolved_policy_path),
            "version": policy.get("version"),
        },
        "mode": mode,
        "target_path": report_path(vault, target_path),
        "stats": {
            "file_count": len(results),
            "changed_count": changed_count,
            "manual_review_count": manual_review_count,
        },
        "results": results,
    }
    text = json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False)
    # The atomic text writer encodes as UTF-8. Reject lone surrogates before
    # committing any source in the batch.
    text.encode("utf-8")
    write_raw_markdown_updates(pending_writes)
    return report, text


def build_report(
    vault: Path, target_path: Path, *, write: bool, policy_path: str | None = None, context: RuntimeContext | None = None,
) -> dict:
    report, _ = _normalize_with_report(vault, target_path, write=write, policy_path=policy_path, context=context)
    return report


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--vault", default=".")
    ap.add_argument("--policy", default="ops/policies/wiki-maintainer-policy.yaml")
    ap.add_argument("--path", default="raw")
    ap.add_argument("--write", action="store_true")
    ap.add_argument("--report-out")
    args = ap.parse_args(argv)

    vault = Path(args.vault)
    target_path = resolve_output_path(vault, args.path, default_relative_path="raw")
    destination = resolve_output_path(vault, args.report_out) if args.report_out else None
    _, text = _normalize_with_report(
        vault, target_path, write=args.write, policy_path=args.policy, report_destination=destination,
    )
    if destination is not None:
        write_output_text(destination, text)
    else:
        print(text)


if __name__ == "__main__":
    main()
