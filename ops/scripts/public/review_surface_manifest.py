#!/usr/bin/env python3
"""Generate the full-vault review surface manifest and scope doc.

Both outputs count the files of the vault they are run in, so they stay under
``tmp/``: a tracked copy would be out of date after the next change and would put
the size of a private vault into the repository.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

if __package__ in (None, ""):  # pragma: no cover - direct script fallback
    sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
    from ops.scripts.core.output_runtime import write_output_text
    from ops.scripts.core.policy_runtime import load_policy, report_path
    from ops.scripts.core.runtime_context import RuntimeContext
    from ops.scripts.eval.wiki_page_runtime import discover_pages
else:
    from ops.scripts.core.output_runtime import write_output_text
    from ops.scripts.core.policy_runtime import load_policy, report_path
    from ops.scripts.core.runtime_context import RuntimeContext
    from ops.scripts.eval.wiki_page_runtime import discover_pages

DEFAULT_JSON_OUT = "tmp/review-surface-manifest.json"
DEFAULT_MD_OUT = "tmp/review-scope.md"
PRODUCER = "ops.scripts.public.review_surface_manifest"
SURFACE_ROOTS = ("wiki", "system", "raw", "runs", "ops", "docs")


class ReviewSurfaceOutputContractError(ValueError):
    """Raised when an output would leave ``tmp/`` or could replace the other one."""


def review_surface_output_paths(vault: Path, *, json_out: str, md_out: str) -> tuple[Path, Path]:
    """Return the files to write, after checking where they really are."""

    def path_under_tmp(label: str, suffix: str, out: str) -> Path:
        # The name is taken as the system has it. Another spelling of it, with a
        # letter in its other Unicode form for example, can be another file.
        path = (vault / out).resolve()
        if vault.resolve() / "tmp" not in path.parents:
            raise ReviewSurfaceOutputContractError(
                f"review surface {label} must stay under tmp/, not {out!r}: "
                "it counts the files of the vault it was run in"
            )
        # Which names mean one file is up to the file system: some ignore case,
        # some the Unicode form of a letter. With suffixes of their own the two
        # outputs are two files on every one of them.
        if path.suffix.lower() != suffix:
            raise ReviewSurfaceOutputContractError(
                f"review surface {label} must be a {suffix} file, not {out!r}: "
                "the JSON and the markdown must not replace each other"
            )
        return path

    return path_under_tmp("JSON", ".json", json_out), path_under_tmp("markdown", ".md", md_out)


def _count_paths(vault: Path, relative_prefix: str) -> tuple[int, int]:
    root = vault / relative_prefix
    if not root.exists():
        return 0, 0
    files = [path for path in root.rglob("*") if path.is_file()]
    return len(files), sum(path.stat().st_size for path in files)


def _wiki_page_counts(vault: Path) -> dict[str, int]:
    pages, duplicates = discover_pages(vault)
    counts: dict[str, int] = {"total": len(pages), "duplicate_stems": len(duplicates)}
    for prefix in ("source--", "concept--", "synthesis--"):
        counts[prefix] = sum(1 for stem in pages if stem.startswith(prefix))
    return counts


def _raw_registry_status(vault: Path) -> dict[str, Any]:
    registry_path = vault / "ops/raw-registry.json"
    if not registry_path.is_file():
        return {"status": "missing", "entry_count": 0}
    try:
        registry = json.loads(registry_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {"status": "invalid", "entry_count": 0}
    entries = registry.get("entries", [])
    entry_count = len(entries) if isinstance(entries, list) else 0
    return {"status": "present", "entry_count": entry_count}


def build_manifest(vault: Path, *, context: RuntimeContext | None = None) -> dict[str, Any]:
    policy, resolved_policy_path = load_policy(vault)
    runtime_context = context or RuntimeContext.from_policy(policy)
    surfaces: dict[str, Any] = {}
    for root in SURFACE_ROOTS:
        file_count, total_bytes = _count_paths(vault, root)
        surfaces[root] = {"file_count": file_count, "total_bytes": total_bytes}
    wiki_counts = _wiki_page_counts(vault)
    raw_status = _raw_registry_status(vault)
    recommended_commands = [
        "make check",
        "make lint",
        "make eval",
        "make public-check",
        "make review-surface-manifest",
        "make release-evidence-converge",
    ]
    if raw_status["status"] == "present":
        recommended_commands.insert(3, "make registry-preflight-check")
    return {
        "artifact_kind": "review_surface_manifest",
        "generated_at": runtime_context.isoformat_z(),
        "producer": PRODUCER,
        "vault": report_path(vault, vault),
        "policy": {
            "path": report_path(vault, resolved_policy_path),
            "version": policy.get("version"),
        },
        "status": "pass",
        "surfaces": surfaces,
        "wiki_page_counts": wiki_counts,
        "raw_registry": raw_status,
        "recommended_commands": recommended_commands,
    }


def render_markdown(manifest: dict[str, Any]) -> str:
    lines = [
        "# Review Scope",
        "",
        "Counts of the vault this was generated in, for reviewer orientation.",
        "Regenerate with `make review-surface-manifest`; do not track this file.",
        "",
        f"Generated at: `{manifest['generated_at']}`",
        "",
        "## Surface counts",
        "",
        "| Surface | Files | Bytes |",
        "| --- | ---: | ---: |",
    ]
    for name, payload in sorted(manifest["surfaces"].items()):
        lines.append(
            f"| `{name}/` | {payload['file_count']} | {payload['total_bytes']} |"
        )
    wiki = manifest["wiki_page_counts"]
    lines.extend(
        [
            "",
            "## Wiki page families",
            "",
            f"- total pages: {wiki['total']}",
            f"- duplicate stems: {wiki['duplicate_stems']}",
            f"- source pages: {wiki.get('source--', 0)}",
            f"- concept pages: {wiki.get('concept--', 0)}",
            f"- synthesis pages: {wiki.get('synthesis--', 0)}",
            "",
            "## Raw registry",
            "",
            f"- status: `{manifest['raw_registry']['status']}`",
            f"- entries: {manifest['raw_registry']['entry_count']}",
            "",
            "## Recommended commands",
            "",
        ]
    )
    for command in manifest["recommended_commands"]:
        lines.append(f"- `{command}`")
    lines.append("")
    return "\n".join(lines)


def write_outputs(vault: Path, manifest: dict[str, Any], *, json_out: str, md_out: str) -> tuple[Path, Path]:
    json_path, md_path = review_surface_output_paths(vault, json_out=json_out, md_out=md_out)
    json_path.parent.mkdir(parents=True, exist_ok=True)
    md_path.parent.mkdir(parents=True, exist_ok=True)
    write_output_text(json_path, json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True) + "\n")
    write_output_text(md_path, render_markdown(manifest))
    return json_path, md_path


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Generate review surface manifest and scope doc.")
    parser.add_argument("--vault", default=".")
    parser.add_argument("--json-out", default=DEFAULT_JSON_OUT)
    parser.add_argument("--md-out", default=DEFAULT_MD_OUT)
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    vault = Path(args.vault).resolve()
    manifest = build_manifest(vault)
    json_path, md_path = write_outputs(vault, manifest, json_out=args.json_out, md_out=args.md_out)
    for path in (json_path, md_path):
        print(path.relative_to(vault).as_posix())  # As it was written, in no other spelling.
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
