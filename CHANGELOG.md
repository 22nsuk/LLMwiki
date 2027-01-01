# Changelog

## Unreleased

- Raw registry parsing rejects a `####` heading that is not exactly one registry
  ID instead of skipping the entry under it, and shard discovery rejects a file
  under the shard root that holds registry entries but is not a readable shard.
  So is a shard whose frontmatter stands behind blank lines or characters that
  show nothing, such as a byte order mark, whatever its entries look like.
  A file that opens that way with a block the frontmatter parser cannot read is
  rejected as well, shard or not, as the parser rejects it without them.
  Indented under an open entry, such a line is rejected too instead of being
  read as a YAML comment, which let the fields under it replace that entry's
  values. Text of a block string is not affected.
- Raw Markdown normalization preserves article text around cookie notices, YAML
  value types and leading code indentation. Intake reports fingerprint the exact
  matrix bytes they evaluated.
- Raw Markdown normalization leaves a file unchanged and reports
  `unreadable_frontmatter` when its frontmatter block cannot be read, instead of
  adding a second block above it. A day/month-ambiguous numeric `published` or
  `created` value is kept as recorded and reported as `ambiguous_date`.
- Raw Markdown normalization cleans a capture the same way under markdown-it-py
  4.3 and 4.4. Version 4.4 keeps a line of, say, a no-break space as text, which
  left cookie notices, blob URLs and transport headers in the paragraph beside
  it. Lines of other whitespace that looks blank, such as U+0085, had that effect
  under 4.3 too, and so had any such line above or between transport headers. An
  opening tag such as `<code @x>` now protects what it quotes. One named in an
  attribute of another tag no longer does, and a `<script>` or comment named
  there no longer hides the text after it from the source-quality lead. That lead
  leaves out a script or style also when CommonMark does not accept its tag. A
  tag or comment in the text of a closed `<textarea>` or `<title>` counts for
  neither.
- A YAML mapping that merges a list of mappings takes a key from the first of
  them that has it, whatever the PyYAML version. 6.0.4 takes the last one for
  ordinary keys, 6.0.5 for a key or base that the mappings share, and a raw
  Markdown rewrite saved that value.
- Mechanism assessment again scores changes to `promotion_gate`, `wiki_lint`
  and `wiki_eval` as interface changes. The list named paths that do not exist,
  so these changes scored 20 points lower and could be routed one subagent rung
  lower than intended.
- Goal session selection honors later changes to promotion history. Pytest
  collection and evidence reuse share the selected launcher and its runtime options.
- Every command reads a page's frontmatter by one rule. The intake route
  proposal, absorption closeout, promotion scaffold and substance remediation
  had patterns of their own: some took `title:`, `source:` or `raw_path:` lines
  from the body, or from a header that is not valid YAML, for metadata. They and
  the source-quality report now name a page whose header cannot be read. Raw
  Markdown normalization accepts spaces after a `---` delimiter, as lint does,
  instead of reporting `unreadable_frontmatter`. An indented `---` no longer
  opens or closes a header anywhere; a page whose first line is a `---` after one
  to three spaces is refused. One page with invalid YAML in its header no longer
  stops lint and evaluation of the whole vault; lint reports it as
  `invalid_frontmatter`. A field with a value of another type, such as a list for
  `source_type` or a list that holds itself, is reported as well and stops
  neither. A `## Source` comment in a header is no longer taken for
  a section of the page, neither when sections are read nor when they are
  rewritten. Shard discovery names the file whose header cannot be read.
- Raw intake promotion rejects page stems that contain path separators, and
  `render` refuses to replace an existing wiki page unless a refresh declares it
  as `target_stem` or `--overwrite-existing` is passed. The check uses the path
  the page is saved to, and two pages that resolve to one path, or to paths
  that differ only in letter case, are rejected on every filesystem. A new page
  is staged and then published in one step, a hard link: a file that appears
  after the check is not replaced, and a save that fails leaves no file behind.
  On a filesystem without hard links `render` writes no new page and says so;
  `--overwrite-existing` still writes there, by replacing.
- Raw registry parsing rejects an entry that gives a field more than once,
  instead of keeping the last value and dropping the others without a word.
- Removed code that no Make target, console script, tool or CI job uses: unused
  re-exports and functions, two runtime modules, the one-off alias import
  codemod, which has no flat import left to rewrite, and the Make aliases
  `test-serial`, `test-parallel`, `test-slow-serial`, `test-integration-serial`
  and `test-integration-heavy-serial`. Every other module CLI is unchanged.
- `make raw-intake-route-proposal`, `make raw-intake-source-quality` and
  `make raw-intake-absorption-closeout` no longer fall back to the matrix of one
  April batch. Give `RAW_INTAKE_ABSORPTION_MATRIX`, or `--matrix` when running
  the module; without it the command stops before it checks anything.
- `make review-surface-manifest` writes its reviewer inventory to
  `tmp/review-scope.md`. `docs/REVIEW_SCOPE.md`, a June copy that held the size
  of the private vault, is no longer tracked. `output_contract` is gone from the
  companion JSON.
- The external report action matrix recommends only Make targets that exist, and
  the queue-unblock proposal for `mutation_proposal_runtime` names the test files
  that hold its tests instead of one that ran none.
- The macOS profile of the raw registry matrix is no longer a required check,
  because GitHub often has no runner for it. The evidence bundle passes without
  the macOS report. A macOS report that exists and fails still fails it.
- A test names every module under `ops/scripts` that no command starts and no
  other file imports, unless the test gives a reason for keeping it. The
  admission check for a `rationale` is gone: the generator writes one for every
  module, so it always passed.

## 2026-11 — Raw intake admission and capture review

- Raw intake commands reject a malformed absorption matrix, with exit code 2 and
  no report, before they read any source instead of dropping the rows they
  cannot use.
- Route proposal reports (version 2) separate route review from reflection:
  `absorption_closeout` passes only when the source page is bound to its raw file
  and the concept or synthesis page visibly links back to it. A version 1
  `closeout_status: pass` established route review only.
- Source-trace reports (version 2) mark external URLs as `external_unverified`
  instead of `present`.
- Source quality picks the first cleaned paragraph that meets
  `--min-raw-lead-chars`, so a short caption or introduction no longer hides the
  article text after it.
- Raw captures without article text, with an automatic summary only, with a
  second article, or with a title that does not match their text are listed for
  review by normalization, `make lint` and source quality. Photo credits, rights
  notices and transport headers are not taken for article text.
- `make lint` compares the `source pages` count declared in `wiki/index.md` with
  the source pages in the vault.
- An empty `Decision / takeaway` section no longer passes the decision check of
  `make eval`, and title comparisons use the page's `Title` section when it has
  one.

## 2026-10 — Git-based distribution

- Retired project publication to PyPI, including the publisher Action and its
  pin catalog, Dependabot, and workflow test contracts. This supersedes the
  earlier PyPI Trusted Publishing follow-up.
- Added the `Private :: Do Not Upload` package classifier to prevent accidental
  uploads while retaining direct wheel installation.
- Kept Git checkouts and verified source archives as the distribution paths,
  with Python package builds, attestations, dependency security, and full-vault
  release evidence checks retained.

## 2026-07 — Source-derived sync convergence

- Added `make sync-derived` and `make sync-derived-check` as the single operator
  entrypoints for tracked source-derived projections, and moved CI's fast-tier
  stale projection check to the new aggregate.
- Added registry-derived pytest marker registration and converted the
  `schema_static_smoke` selector pack to a non-persistent marker-owned pack.
- Added a non-writing `make-target-inventory-check` lane and wired it into
  `sync-derived-check` for write/check parity on Make inventory diagnostics.
- Converted the `release_closeout_regression` selector pack to a function-marker
  owned pack, removing another hand-maintained selector list.
- Converted the curated `fast_smoke` precheck to a marker-owned pack and removed
  stale compatibility-alias deselects so the generated selector stays pure `-m`.
- Converted the default `make test` boundary pack to the
  `default_test_boundary` marker so the boundary chain no longer carries a
  duplicated explicit selector list.
- Converted the remaining projected explicit selector packs
  `runtime_hotspot_smoke`, `report_contract_core`, and `release_sealing_core`
  to marker-owned packs, preserving nodeid parity with their prior selector
  lists, and keeping the `release_sealing_core` node IDs co-marked with
  `release_sealing` for compatibility.
- Removed the obsolete explicit-selector fallback from the generated selector
  projection path, so `PACK_VARIABLES` can only expose marker-owned pytest
  packs; the remaining explicit packs are release/source-package wrapper lanes.
- Reduced script lifecycle policy drift by deriving module paths from
  `canonical_module`, keeping legacy `path` schema-compatible but no longer
  storing it in the policy registry.
- Added `make script-module-surfaces` and `make script-module-surfaces-check`
  to derive stable import exports and direct-entrypoint flags from source while
  keeping module `role` as the manually curated contract field.
- Removed the low-use optional codebase-memory-mcp sidecar targets, export
  helper, template, and docs while retaining local `.codebase-memory` public
  leak protection.
- Wired CLI surface inventory coverage into anti-slop admission so
  `make-target-inventory-check` and `sync-derived-check` fail when pyproject,
  Make, or direct fallback script surfaces are missing lifecycle policy entries.

## 2026-06 — Runtime decomposition, release evidence, and public mirror hygiene

- Continued the runtime-codehealth-hardening sprint: extracted readiness remediation,
  dashboard status, closeout render/envelope, and mutation proposal helpers while
  keeping façade contracts and golden digests stable.
- Hardened artifact freshness stale routing, source-identity ownership, and Sigstore
  verification paths; tightened release CI evidence and supply-chain closeout gates.
- Decoupled external-report action matrix finality binding and stabilized release
  readiness status lanes, auto-improve maintenance empty-queue handling, and
  envelope maintenance action plans.
- Added compatibility alias deprecation tracking extensions and refreshed related
  schema fixtures and tests.
- Included `CHANGELOG.md` in the public export allowlist so public mirror history
  stays aligned with doc-graph `ROOT_DOCS`.

## CycloneDX / OpenVEX SBOM draft surface

- Added `uv.lock` dependency edge parsing to the repo-native supply-chain provenance report.
- Added CycloneDX 1.6 JSON SBOM generation with `make cyclonedx-sbom` and `ops/reports/cyclonedx-bom.json`.
- Added SBOM readiness gate reporting with `make sbom-readiness-check` and `ops/reports/sbom-readiness-gate-report.json`.
- Added OpenVEX draft shell generation with `make openvex-draft` and `ops/reports/openvex-draft.json`.
- Documented the SPDX parallel emitter decision as deferred until CycloneDX graph and OpenVEX applicability semantics stabilize.
- Kept in-toto/SLSA provenance, Sigstore bundle, PyPI Trusted Publishing attestations, and default release hard-gate promotion as follow-up hardening.

## SBOM/export mapping audit surface

- Added `ops/scripts/sbom_export_mapping.py` and `ops/schemas/sbom-export-mapping.schema.json`.
- Added `make sbom-export-mapping` to generate `ops/reports/sbom-export-mapping.json`.
- Added `uv.lock` to the public export surface and generated public `.gitignore` contract.
- Hardened release manifest and public export file enumeration so symlinked files are excluded.
- Excluded the local `review/` patch workspace from release manifest inventory.
- Added focused tests for SBOM/export mapping and manifest/export symlink safety.

## Docs update: provenance gate / repo-native provenance

- README에 `make supply-chain-check`, `make provenance-check`, `make release-provenance-clean` 사용 경로를 추가했습니다.
- README에 `run-artifact-fingerprint.json`의 `repo_provenance_snapshot` 설명을 추가했습니다.
- README와 `ops/README.md`에 `ci_install_proof` / `lock_evidence` 경계, gate report 경로, optional strict target 운영 계약을 반영했습니다.
- `ops/README.md`에 generator(`supply_chain_provenance.py`)와 evaluator(`supply_chain_gate_runtime.py`) 분리 구조를 문서화했습니다.

## Supply-chain / Provenance patch bundle

Included changes:

- Added structured `ci_install_proof` and `lock_evidence` to repo-level supply-chain provenance.
- Added strict evaluator `ops/scripts/supply_chain_gate_runtime.py` and its schema.
- Added Make targets `supply-chain-check`, `provenance-check`, and `release-provenance-clean`.
- Added a dedicated CI job for the supply-chain gate on Python 3.12.
- Extended run artifact fingerprint with `repo_provenance_snapshot`.
- Updated schema fixtures and tests to keep generator/gate/fingerprint contracts aligned.

Important corrections relative to the candidate patch:

- Fixed the gate to inspect `exists` and `parser_status.status` instead of a non-existent `inputs[*].status` field.
- Normalized CI install command capture so the proof records the actual pip command text rather than YAML prefixes.
- Added dependency installation to the new CI job before invoking `make supply-chain-check`.
- Kept `release-clean` unchanged and introduced `release-provenance-clean` separately to preserve existing release-smoke contracts.
