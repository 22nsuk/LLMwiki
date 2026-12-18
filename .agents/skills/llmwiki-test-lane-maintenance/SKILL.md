---
name: llmwiki-test-lane-maintenance
description: Review or change LLMwiki pytest lane definitions, changed-path minimums, Make selectors, CI and release routing, dependency planning, or static-gate splits. Use when the lane contract itself is in scope, including coverage and cost trade-offs.
---

# LLMwiki Test Lane Maintenance

For review only, compare the affected contracts and report drift without editing or regenerating tracked files. Use `make sync-derived-check` when projection freshness matters. Inspect Make recipes for output paths and isolate generated evidence if the review requires a clean tree. Apply the editing steps only to authorized changes.

## Read the Authorities

1. `AGENTS.md` and any applicable local supplement.
2. `docs/development.md` for the public testing contract.
3. `ops/test-lane-registry.json` and its schema for canonical lane and changed-path data.
4. The owning Make, workflow, helper, and test files named by the requested change.

Discover selectors and commands from the registry and do not copy a complete selector inventory into this skill.

## Change the Contract

1. Identify which selectors, routing rules, or cost limits change.
2. Map every affected owner before editing. A lane change commonly spans the registry, generated Make projection, workflow routing, planner expectations, documentation, and focused contract tests.
3. Edit canonical sources first. Never hand-edit generated selector projections as if they were authoritative.
4. Update directly affected tests and documentation in the same change. Preserve public/private boundaries and deterministic behavior.
5. Remove superseded selectors, commands, or assertions when the new contract makes them obsolete.

## Validate Proportionally

Choose checks within the requested scope. Start with `.venv/bin/python -m pytest` for focused pytest files.

- For authorized changes to derived inputs or public prefixes, run `make sync-derived` and inspect the resulting diff.
- Use Git discovery only when the working diff represents the task. Otherwise set `WORKFLOW_DEPENDENCY_PLANNER_CHANGED_FILES_MANIFEST` to a task-owned JSON file containing repository-relative paths, for example `{"changed_files": [{"path": "mk/test.mk"}]}`. The manifest replaces Git discovery. Use the same input for planning and execution.
- Inspect `selected_change_paths`, unknown paths, and selected commands in the planner output. Use `make changed-path-minimum-plan` for planning alone. Run `make changed-path-minimum-test` for execution. It replans, deduplicates commands, and stops at the first failure. Check what actually ran, including skips for deleted selectors.
- Run `make workflow-dependency-planner-check` when changed-path or dependency-planning semantics change.
- Run `make test-report-contract-core` when lane or report-contract semantics change.
- Run `make public-check` when the public boundary or export behavior changes.
- Finish with the broader repository gates required by `AGENTS.md` and the task scope.

If a validation command is absent or renamed, inspect the registry and Makefiles instead of guessing or preserving a stale command here.

## Guardrails

- Keep selector discovery registry-backed and schema-validated.
- Keep lane definitions in the registry and reference them from CI and release workflows.
- Record exact focused pytest commands in duration estimates when the changed-path planner needs to schedule them.
- Preserve cost-aware split boundaries and explain any deliberate coverage reduction.
- Do not rely on private corpus or live run artifacts for public lane tests.
- Keep generated artifacts reproducible and free of local absolute paths.

## Report Results

Separate the changed-path minimum from checks of the lane contract itself. State which paths and commands were selected, what ran, and which registry, projection, routing, or coverage guarantees were verified. A plan or an empty selection provides no evidence that tests ran. A passing minimum alone establishes neither contract parity nor release readiness.

For failed, skipped, blocked, or unrun checks, identify the cause, the remaining coverage gap, and the smallest next check. In a review, distinguish findings from optional cleanup. For changes, claim completion only when affected sources, projections, routing, tests, and documentation agree and the required gates pass.
