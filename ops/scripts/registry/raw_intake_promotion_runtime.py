from __future__ import annotations

from pathlib import Path

from .raw_intake_promotion_bridge_runtime import suggest_bridge_sources_for_family
from .raw_intake_promotion_scaffold_runtime import scaffold_profile_bundle
from .raw_intake_promotion_shared_runtime import (
    EVIDENCE_MAP_COLUMNS,
    _combined_source_stems,
    _dedupe,
    _evidence_map_rows,
    _quote,
    _string_list,
)
from .raw_intake_promotion_validation_runtime import (
    validate_profile_bundle,
    validate_profile_bundle_data,
)

__all__ = [
    "render_concept_page",
    "render_family_pages",
    "render_refresh_synthesis_page",
    "render_synthesis_page",
    "scaffold_profile_bundle",
    "suggest_bridge_sources_for_family",
    "validate_profile_bundle",
]


def render_family_pages(
    payload: dict,
    *,
    vault: Path | None = None,
    overwrite_existing: bool = False,
) -> dict[str, str]:
    report = validate_profile_bundle_data(payload, vault=vault)
    if report["status"] == "fail":
        raise ValueError(f"profile bundle validation failed: {report['errors']}")

    rendered: dict[str, str] = {}
    declared_refresh_targets: set[str] = set()
    for family in payload.get("families", []):
        assert isinstance(family, dict)
        synthesis = family["synthesis"]
        concept = family["concept"]
        rendered[f"wiki/{synthesis['stem']}.md"] = render_synthesis_page(family)
        rendered[f"wiki/{concept['stem']}.md"] = render_concept_page(family)
    for refresh in payload.get("refreshes", []):
        assert isinstance(refresh, dict)
        synthesis = refresh["synthesis"]
        relative_path = f"wiki/{synthesis['stem']}.md"
        rendered[relative_path] = render_refresh_synthesis_page(refresh)
        if synthesis["stem"] == refresh["target_stem"]:
            declared_refresh_targets.add(relative_path)

    if vault is not None and not overwrite_existing:
        # A refresh may replace the page it names as target_stem. Every other
        # rendered page is new, so an existing file there is not ours to replace.
        existing = sorted(
            relative_path
            for relative_path in rendered
            if relative_path not in declared_refresh_targets and (vault / relative_path).exists()
        )
        if existing:
            raise ValueError(
                "render would overwrite existing pages that no refresh declares as target_stem: "
                f"{existing}; review them, then rerun render with --overwrite-existing to replace them"
            )
    return rendered


def _table_cell(value: str) -> str:
    return value.replace("\n", "<br>").replace("|", "\\|")


def _append_evidence_map(lines: list[str], synthesis: dict) -> None:
    rows = _evidence_map_rows(synthesis.get("evidence_map"))
    legacy_items = _string_list(synthesis.get("evidence_map"))
    if not rows and not legacy_items:
        return

    lines.extend(["", "## Evidence map"])
    if rows:
        labels = [label for _key, label in EVIDENCE_MAP_COLUMNS]
        keys = [key for key, _label in EVIDENCE_MAP_COLUMNS]
        lines.append("| " + " | ".join(labels) + " |")
        lines.append("| " + " | ".join("---" for _ in labels) + " |")
        for row in rows:
            lines.append("| " + " | ".join(_table_cell(row.get(key, "")) for key in keys) + " |")
        return

    for item in legacy_items:
        lines.append(f"- {item}")


def _append_optional_frontmatter_string(lines: list[str], concept: dict, field: str) -> None:
    value = concept.get(field)
    if isinstance(value, str) and value.strip():
        lines.append(f"{field}: {_quote(value.strip())}")


def _append_optional_frontmatter_string_list(lines: list[str], concept: dict, field: str) -> None:
    values = _string_list(concept.get(field))
    if not values:
        return
    lines.append(f"{field}:")
    for value in values:
        lines.append(f"  - {_quote(value)}")


def render_synthesis_page(family: dict) -> str:
    synthesis = family["synthesis"]
    concept = family["concept"]
    stem = synthesis["stem"]
    combined_sources = _combined_source_stems(synthesis)
    related_pages = _dedupe(
        [
            "index",
            concept["stem"],
            *_string_list(synthesis.get("related_pages")),
            *combined_sources,
        ]
    )
    analysis_blocks = synthesis.get("analysis_blocks", [])

    lines = [
        "---",
        f"title: {_quote(synthesis['title'])}",
        'page_type: "synthesis"',
        'corpus: "wiki"',
        f"source_count: {len(combined_sources)}",
        f"created: {_quote(synthesis['created'])}",
        "aliases:",
        f"  - {_quote(stem)}",
        "tags:",
        '  - "corpus/wiki"',
        '  - "type/synthesis"',
        "---",
        "",
        f"# {stem}",
        "",
        "## Question",
        synthesis["question"].strip(),
        "",
        "## Short answer",
        synthesis["short_answer"].strip(),
        "",
        "## Evidence considered",
    ]
    for source_stem in combined_sources:
        lines.append(f"- [[{source_stem}]]")
    _append_evidence_map(lines, synthesis)
    lines.extend(["", "## Analysis"])
    for block in analysis_blocks:
        lines.extend(
            [
                f"### {block['heading'].strip()}",
                block["body"].strip(),
                "",
            ]
        )
    lines.append("## What this synthesis excludes")
    for paragraph in _string_list(synthesis.get("what_this_synthesis_excludes")):
        lines.extend([paragraph, ""])
    lines.append("## Tensions / contradictions")
    for paragraph in _string_list(synthesis.get("tensions_and_contradictions")):
        lines.extend([paragraph, ""])
    lines.append("## Implications for future ingest")
    for paragraph in _string_list(synthesis.get("implications_for_future_ingest")):
        lines.extend([paragraph, ""])
    lines.extend(
        [
            "## Decision / takeaway",
            synthesis["decision_or_takeaway"].strip(),
            "",
            "## Follow-up questions",
        ]
    )
    for question in _string_list(synthesis.get("follow_up_questions")):
        lines.append(f"- {question}")
    placement_notes = _string_list(synthesis.get("wiki_placement_note"))
    integration_note = synthesis.get("integration_note")
    if isinstance(integration_note, str) and integration_note.strip():
        stripped_note = integration_note.strip()
        if stripped_note not in placement_notes:
            placement_notes.append(stripped_note)
    if placement_notes:
        lines.extend(["", "## Wiki placement note"])
        for paragraph in placement_notes:
            lines.extend([paragraph, ""])
    lines.extend(["", "## Related pages"])
    for page in related_pages:
        if page and page != "__placeholder__":
            lines.append(f"- [[{page}]]")
    lines.extend(["", "## Source trace"])
    for item in _string_list(synthesis.get("source_trace")):
        lines.append(f"- `{item}`")
    return "\n".join(lines).rstrip() + "\n"


def render_refresh_synthesis_page(refresh: dict) -> str:
    synthesis = refresh["synthesis"]
    concept_stem = ""
    for page in _string_list(synthesis.get("related_pages")):
        if page.startswith("concept--"):
            concept_stem = page
            break
    return render_synthesis_page(
        {
            "synthesis": synthesis,
            "concept": {"stem": concept_stem or "__placeholder__"},
        }
    )


def render_concept_page(family: dict) -> str:
    synthesis = family["synthesis"]
    concept = family["concept"]
    stem = concept["stem"]
    related_pages = _dedupe(
        [
            "index",
            synthesis["stem"],
            *_string_list(concept.get("related_pages")),
            *_string_list(concept.get("focus_source_stems")),
            *_string_list(concept.get("bridge_source_stems")),
        ]
    )

    lines = [
        "---",
        f"title: {_quote(concept['title'])}",
        'page_type: "concept"',
        'corpus: "wiki"',
        "canonical: true",
        f"created: {_quote(concept['created'])}",
    ]
    for field in ("topic_area", "topic_subarea", "primary_lens", "concept_role"):
        _append_optional_frontmatter_string(lines, concept, field)
    _append_optional_frontmatter_string_list(lines, concept, "jurisdiction_scope")
    lines.extend(
        [
            "aliases:",
            f"  - {_quote(stem)}",
            "tags:",
            '  - "corpus/wiki"',
            '  - "type/concept"',
            "---",
            "",
            f"# {stem}",
            "",
            "## Summary",
            concept["summary"].strip(),
            "",
            "## Why it matters here",
            concept["why_it_matters_here"].strip(),
            "",
            "## Main body",
        ]
    )
    for block in concept.get("main_body_blocks", []):
        lines.extend(
            [
                f"### {block['heading'].strip()}",
                block["body"].strip(),
                "",
            ]
        )
    lines.append("## Scope boundaries")
    for paragraph in _string_list(concept.get("scope_boundaries")):
        lines.extend([paragraph, ""])
    lines.append("## Examples and non-examples")
    for paragraph in _string_list(concept.get("examples_and_non_examples")):
        lines.extend([paragraph, ""])
    lines.append("## How to reuse this concept")
    for paragraph in _string_list(concept.get("how_to_reuse_this_concept")):
        lines.extend([paragraph, ""])
    route_map = _string_list(concept.get("route_map_for_future_ingest"))
    if route_map:
        lines.append("## Route map for future ingest")
        for paragraph in route_map:
            lines.extend([paragraph, ""])
    signals = _string_list(concept.get("signals_for_future_ingest"))
    if signals:
        lines.append("## Signals for future ingest")
        for paragraph in signals:
            lines.extend([paragraph, ""])
    lines.extend(["## Related pages"])
    for page in related_pages:
        lines.append(f"- [[{page}]]")
    lines.extend(["", "## Open questions"])
    for question in _string_list(concept.get("open_questions")):
        lines.append(f"- {question}")
    lines.extend(["", "## Source trace"])
    for item in _string_list(concept.get("source_trace")):
        lines.append(f"- `{item}`")
    return "\n".join(lines).rstrip() + "\n"
