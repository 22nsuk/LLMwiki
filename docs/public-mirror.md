# Public Mirror

The public mirror is a self-contained code/ops view of the repository. It must
be useful without private corpus files, live run directories, or external
review material.

For a side-by-side comparison of the full local vault, public export, and
release source ZIP, see [repository-surfaces.md](repository-surfaces.md). This
document owns the public mirror/export lane only.

## Included Surface

Exports require separate source and output trees. Equal paths, ancestor or
descendant relationships, and aliases resolving to those relationships are
rejected before writes. A complete export is staged beside the destination;
copy failures preserve the previous export, and failed replacement restores it.
`--no-clean` retains existing extra files without following destination symlinks.
Concurrent users of an explicit output directory must acquire its export lock;
the small sibling lock file remains so processes cannot lock different inodes.

The source of truth is `ops/scripts/public/public_surface_policy.py`.
The public mirror `.gitignore` is generated into
`ops/templates/public-mirror.gitignore`; the repository root `.gitignore` is
full-vault hygiene only and must not be treated as public export policy.
Because the generated public mirror template opens allowlisted prefixes after a
deny-by-default rule, it re-ignores policy-excluded segments, nested local
environments, bytecode, cache, coverage, editor, and OS state inside those
prefixes. The same exclusions apply to the clean review ZIP. They cover
nested tool state such as `.obsidian/`, build output in `build/`, `dist/`
and `*.egg-info/`, scratch files in `tmp/`, and pytest logs, XML and text
output. A normal source file such as `docs/build-notes.md` remains eligible.
Do not mirror that generated block back into the repository root
`.gitignore` without a separate full-vault Git hygiene contract change.

The public mirror includes:

- `docs/`
- `ops/`, excluding private inventory files and generated evidence reports
- `tests/`
- `tools/`
- `mk/`
- `.agents/skills/`
- `.codex/agents/`
- `.github/`
- root public documents and development configuration

The public mirror excludes:

- `raw/`
- `wiki/`
- `system/`
- `runs/`
- `external-reports/`
- `ops/operator/`
- `ops/reports/`
- `tmp/`
- private inventory files such as `ops/manifest.json` and `ops/raw-registry.json`
- `ops/policies/wiki-maintainer-policy.local.yaml` and its atomic-write staging files

## Local Corpus Settings

Keep the tracked `ops/policies/wiki-maintainer-policy.yaml` public-safe.
Full vaults can store their corpus-specific additions in the ignored
`ops/policies/wiki-maintainer-policy.local.yaml`. The default policy loader
automatically applies this file, including when the default policy path is
passed explicitly. A different explicit policy path remains self-contained.
Only a confirmed missing file is optional: permission failures and other read
errors propagate from policy loading and default-policy fingerprint generation.

The local file uses `schema_version: 1` and an `overrides` mapping, validated by
`ops/schemas/local-corpus-policy.schema.json`. Only special-page section rules,
special-page frontmatter rules, raw-registry shard pages, and shard-to-corpus
assignments can be overridden. Mappings merge recursively, `null` removes a
mapping entry, and lists replace the corresponding public list. The complete
effective policy still passes the normal schema and safety checks. Unrelated
public runtime and routing updates continue to apply.

`make raw-registry-shard-policy-sync-write` writes these differences to the
local file without rewriting the tracked default policy. With an explicit
custom `--policy` destination, the CLI continues to write that destination.
For an existing locally edited policy, retain its loaded policy object, restore
the public base, and use `write_local_corpus_policy(vault, effective_policy)`
to produce the local overlay; it rejects changes outside the four corpus
surfaces. Verify `load_policy(vault)` equals the retained effective policy.

### Migrating an existing full vault to the public base without private shard names

Treat the removal of previously tracked shard names as a policy migration, not
as permission to change the requirements to match today's Markdown. The sync
writer discovers current shard frontmatter and headings; a subsequent passing
sync check does not prove that the previous required sections were preserved.
Pause vault writers and registry export/release operations until the migration
and its checks finish. Back up the effective policy, tracked base, any local
overlay, and the complete verified registry export privately before updating
the public base. Do not commit or publish these backups or their contents.

From the old full-vault revision, run
`make raw-registry-shard-policy-sync-check`. Resolve existing drift separately
before migration; do not use the sync writer to erase unexplained drift.
Confirm `.venv/bin/python -m ops.scripts.registry.raw_registry_export --vault . --check`
passes against the complete existing default export before changing the base.
For automation that uses `--check-out`, choose a report path separate from the
checked export (the policy default or `--out`). The check rejects aliases of
that export before writing a report. If the export path cannot be established,
omit `--check-out` to get check diagnostics on stdout.
If an export must first be regenerated, do that only with the verified old
policy. Save the validated effective policy and rollback inputs in a private
temporary directory (Bash example, from the vault root). Stop if the backup command fails; do not update the base
until all backup files have been saved:

```bash
MIGRATION_DIR="$(mktemp -d)" || exit 1
export MIGRATION_DIR
.venv/bin/python - <<'PY'
import hashlib
import os
from pathlib import Path

import yaml

from ops.scripts.core.artifact_io_runtime import resolve_schema_backed_report_output_path
from ops.scripts.core.policy_runtime import (
    DEFAULT_POLICY_PATH,
    load_policy,
    read_local_corpus_policy_bytes,
)

vault = Path.cwd()
backup = Path(os.environ["MIGRATION_DIR"])
effective, _ = load_policy(vault)
(backup / "effective.yaml").write_text(
    yaml.safe_dump(effective, allow_unicode=True, sort_keys=False), encoding="utf-8"
)
(backup / "base.yaml").write_bytes((vault / DEFAULT_POLICY_PATH).read_bytes())
local_bytes = read_local_corpus_policy_bytes(vault)
if local_bytes is not None:
    (backup / "overlay.yaml").write_bytes(local_bytes)
export_path = resolve_schema_backed_report_output_path(
    vault, None, default_relative_path=effective["registry_contract"]["raw_registry_export"]
)
export_bytes = export_path.read_bytes()
(backup / "raw-registry.json").write_bytes(export_bytes)
(backup / "raw-registry.sha256").write_text(
    hashlib.sha256(export_bytes).hexdigest() + "\n", encoding="ascii"
)
PY
```

Update to the new public revision using the normal repository workflow, keeping
the backup directory and any existing overlay. With writers still paused,
restore the saved effective policy onto the new base. This migration permits
only the removal of redundant generic-review exemptions; their effective set
must remain identical. The existing writer rejects other non-corpus changes,
so unexpected concurrent public or local policy changes require separate
review rather than being silently discarded. Run from the updated vault root,
in the same shell:

```bash
.venv/bin/python - <<'PY' &&
import copy
import hashlib
import os
from pathlib import Path

from ops.scripts.core.artifact_io_runtime import resolve_schema_backed_report_output_path
from ops.scripts.core.policy_runtime import (
    DEFAULT_POLICY_PATH,
    load_policy,
    read_local_corpus_policy_bytes,
    write_local_corpus_policy,
)
from ops.scripts.core.registry_pass_support_runtime import registry_review_exempt_paths
from ops.scripts.core.yaml_runtime import parse_simple_yaml

vault = Path.cwd()
backup = Path(os.environ["MIGRATION_DIR"])
old = parse_simple_yaml((backup / "effective.yaml").read_text(encoding="utf-8"))
saved_export = (backup / "raw-registry.json").read_bytes()
saved_digest = (backup / "raw-registry.sha256").read_text(encoding="ascii").strip()
if hashlib.sha256(saved_export).hexdigest() != saved_digest:
    raise SystemExit("Registry export backup digest mismatch; stop and review.")
export_path = resolve_schema_backed_report_output_path(
    vault, None, default_relative_path=old["registry_contract"]["raw_registry_export"]
)
if export_path.read_bytes() != saved_export:
    raise SystemExit("Registry export changed since backup; stop and review.")
overlay_backup = backup / "overlay.yaml"
original_overlay = overlay_backup.read_bytes() if overlay_backup.exists() else None
if read_local_corpus_policy_bytes(vault) != original_overlay:
    raise SystemExit("Local overlay changed since backup; stop and review.")
base = parse_simple_yaml((vault / DEFAULT_POLICY_PATH).read_text(encoding="utf-8"))
expected = copy.deepcopy(old)
key = "exempt_from_generic_review_candidates"
expected["system_refactor_policy"][key] = base["system_refactor_policy"][key]

def exemptions(policy):
    return set(policy["system_refactor_policy"][key]) | registry_review_exempt_paths(
        policy["registry_contract"]
    )

if exemptions(old) != exemptions(expected):
    raise SystemExit("Effective review exemptions changed; stop and review.")
write_local_corpus_policy(vault, expected)
if load_policy(vault)[0] != expected:
    raise SystemExit("Effective policy mismatch; stop and restore the private backup.")
PY
make raw-registry-shard-policy-sync-check && \
  .venv/bin/python -m ops.scripts.registry.raw_registry_export --vault . --check
```

Run the checks in order, stopping on any nonzero exit. The export check uses
the byte-verified pre-migration complete export; do not replace it merely to
make the check pass. Investigate any differences in the effective policy or
registry entries first. Only then resume ordinary export and policy-bound
report regeneration, and run the applicable full-vault validation. If migration
fails, keep writers paused and use the normal local recovery workflow to
restore the old revision, original overlay bytes (or original absence), and
the original export from the private backup. Verify the saved SHA-256 before
restoring the export and verify the restored bytes before resuming writers.
Retain the backup until validation succeeds.

Registry export generation and its check-only comparison reject discovered
shards missing from the selected effective policy, including a stale or
missing default overlay and an incomplete explicit custom policy. They also
check the selected destination's previous export: a recorded, vault-relative
`entry_pages` path that remains on disk but is omitted by the policy prevents
replacement or certification, even if the page no longer has identifying
frontmatter. Restore the effective policy and metadata rather than editing
the stored export to bypass the guard. Removing the shard file does not
authorize loss of its entries: both generation and check-only comparison
reject any previously exported registry ID missing from the new candidate,
even if the entry count is unchanged. Registry IDs are unique; moving a
registration between shards or correcting its storage path without changing
its ID does not require retirement approval. A reviewed shard retirement
must move or otherwise account for its registrations, remove the retired
page from the active tree, synchronize policy, and verify the inventory.

For intentional registration removal, the operator must retain the previous
export bytes privately, review the exact removed IDs against the underlying
raw/source inventory, and record the decision and reason privately. With
writers paused, use the direct export CLI's repeatable `--retire-registry-id`
option and `--previous-export-sha256` (SHA-256 of the reviewed existing export
at the selected destination). Both are required: the IDs must match the
complete missing-ID set exactly and the digest must match the previous bytes.
Neither a stale approval nor an extra or duplicate ID is accepted. Approval
is write-only, not a check bypass; it does not delete raw files or change
policy. The existing discovery and shard-membership guards still apply.
After the write, run the ordinary export and full-vault inventory checks
without approval flags. The approval arguments acknowledge a reviewed
registration change; they do not independently prove source disposal or
authorize deletion of source data.

Discovery rejects a page marked `page_type: registry-shard` with an absent or
incorrect `special_role` rather than silently omitting it, including during
policy synchronization. An existing export with unreadable JSON, missing
entry-page history or ambiguous/invalid registration IDs or counts is not a
safe replacement baseline: preserve it and restore a verified backup, or
perform a separately reviewed recovery from the complete canonical registry
before reinitializing. A first export cannot infer completely unmarked shards
from nonexistent historical evidence; the checks protect the selected
destination, not all possible alternate outputs. The guards do not rewrite
policy or inventory, and the public mirror without corpus surfaces retains
its not-applicable check. They are not a replacement for full-vault drift,
frontmatter, inventory or freshness checks.

Canonical report input fingerprints include `local_corpus_policy` whenever the
default policy has a local overlay. The `policy` fingerprint binds both files,
and cached test summaries and collection manifests are invalidated when the
overlay is created, changed, or removed. Derived test summaries preserve the
parent's policy fingerprints, including the base policy binding when no overlay
exists, so they follow the same invalidation lifecycle as direct summaries.
Collection digests carry their overlay dependency into direct summaries even
when collection and execution use different policies. Direct, aggregate,
reused, and derived summaries share one dependency-composition rule: preserve
every input's recorded state instead of fingerprinting today's overlay again.
Manifest writes, loads, revision rebinding, and subset derivation use the same
portable collection identity. A derived summary records the selected collection's
policy dependency in its digest as well as retaining all parent dependencies in
the summary envelope. This allows same-tree revision reuse to preserve both
scopes through subsequent reuse and aggregation without running pytest again.

Before invoking the test command, the runner captures the selected policy's
fingerprints and any inherited overlay dependency, including when
`--collect-nodeids` is omitted. It compares these inputs with the completed
report and checks that the overlay remains readable and unchanged. A mismatch
aborts before replacing the canonical summary; normal, failed, timed-out, and
interrupted executions share this boundary. Independent custom-policy runs
remain unaffected by changes to an unrelated default overlay.

Summaries record `missing` for confirmed absence, `independent` when every input is
independent, and `unknown` for incomplete or conflicting dependencies; unknown
evidence cannot be reused. This binding survives nested aggregation and subset derivation even with a custom output
policy; evidence composed entirely from independent custom policies stays
independent. Subset derivation treats legacy omitted absence and explicit
`missing` as the same input state, while preserving collection dependencies.
Older custom-policy summaries that reference a collection manifest or were
aggregated, reused, or derived without a recorded overlay state require
regeneration. Their own policy scope cannot establish their inputs' independence.
Legacy collection manifests can still be loaded to obtain a bound digest.
Older derived summaries with an unbound collection digest require regeneration
from the full-suite evidence and selection manifest before revision rebinding.
Standalone custom-policy summaries and historical snapshots retain their
existing behavior. Older readers may reject bound collection digests or the
explicit `independent` state; regenerate composed evidence with the reader's matching producer after rollback.
Only a confirmed file absence satisfies this dependency. Directories and other
overlay read errors invalidate dependent evidence, including legacy reports
that omit the absence fingerprint; independent custom-policy evidence is unaffected.
An unreadable or invalid policy referenced by cached test evidence makes the
cache unusable. `--reuse-if-current` executes with the requested valid policy;
`--reuse-only` fails without running tests or writing replacement evidence.
The shared artifact freshness scan also marks policy-bound live canonical reports stale
when the overlay is created, changed, or removed, including reports generated
before overlays were supported. It records
`input_fingerprint_mismatch:local_corpus_policy` and requires the report owner
to regenerate the evidence. Explicit custom policies stay independent of the
default overlay; archived reports and historical run snapshots retain their
existing lifecycle treatment. Release closeout routes policy mismatches in
release-owned reports through its existing freshness review gate. Closeout and
external-report lifecycle readers reject a cached freshness aggregate whose
local policy inputs have changed until it is regenerated. Freshness aggregates
always record the scanned vault's `local_corpus_policy` fingerprint, using
`missing` when the overlay is absent, even with an explicit custom scan policy:
the scan also evaluates default-policy reports. Older custom-policy aggregates
without this binding require regeneration; direct custom-policy reports retain
their independence from the default overlay. Environment-only
diagnostics without effective-policy inputs remain independent of the overlay.
Public source fingerprints, Git tracking, public exports, wheels, and sdists
exclude the local file.
Default and full public-check summaries use the same local-policy currentness
check before reuse. Creating, changing, removing, or failing to read the overlay
rejects reuse even when public source, command configuration, and history are
unchanged. `--reuse-only` leaves the stored report untouched and exits nonzero;
`make release-public-current` refreshes the default report through its existing
current-or-refresh path. An unchanged overlay, including confirmed absence,
still permits reuse. The inner exported pytest cache remains corpus-free.
Full and sparse candidate workspaces retain the overlay whenever they copy the
default policy, so local validation uses the same effective corpus settings.
Both modes materialize readable overlay symlinks as regular files, retaining
their bytes and permissions without letting candidate writes reach the source.
Sparse preparation copies each selected file once, including overlaps between
directory and file selectors, so read-only policies need no second write.
Sparse preparation propagates overlay read failures instead of silently
omitting the settings; other sparse entries keep their existing symlink rules.
Tests and examples must use synthetic corpus names; never copy an operator's local inventory into
public fixtures or documentation.

The full-vault root `.gitignore` applies the same ownership boundary within
`.agents/`: operator-local siblings are ignored while `.agents/skills/**`
remains trackable. This keeps local agent state out of dirty-worktree planning
without deleting repository-owned workflow skills.

`external-reports/` is excluded as a whole. In the full local vault, root
external reports are active local-only intake, while
`external-reports/report-reference-manifest.json` and
`external-reports/archive/` are local-only retained evidence rather than a
Git/public source of truth. The public mirror only receives sanitized,
schema-backed summaries such as the external report action matrix.

## Generated Evidence

`ops/reports/` and `ops/operator/` are generated evidence surfaces, not public
source. They are excluded from public export as whole directories and ignored in
the full-vault root `.gitignore` the same way `external-reports/` is. Existing
local evidence should be preserved on disk, but any tracked entries under these
surfaces should be removed from the index with `git rm --cached`.

If a generated report needs to influence public behavior, promote the rule,
schema, fixture, or test that produces the behavior. Do not add a durable report
allowlist exception back into the public mirror.

## Commands

```bash
make help
make sync-derived
make public-export
make public-check
```

`public-check` uses a fresh disposable export directory for every invocation.
An explicit `PUBLIC_OUT`/`--public-out` is retained and locked through export,
validation, and final source/export identity checks. A competing exporter fails
before replacement. If source contents, exported inputs, or scanned Git refs
change during validation, the check fails without publishing a passing report.
Test-summary caches are atomic and keyed by source root, source contents, and
check configuration. Reusing a summary for an explicit retained output also
checks that output's current manifest and file contents under the lock.
Both checks inspect the physical output tree, including paths the source export
filter excludes. Private corpus/local-policy additions, unexpected files or
directories, and symlinks (including dangling links and links inside caches)
invalidate the result. Only root Ruff, mypy, pytest, and Hypothesis caches and
Python `__pycache__` directories under exported packages are allowed as extra
content; cache entries must be regular files or directories. Empty parent
directories left by the temporary pytest summary are also allowed. A stale
retained output is rebuilt by the normal refresh path; reuse-only checks fail
without modifying the saved summary.
`make public-export` still writes a retained mirror to
the default system temporary location, overridable with `PUBLIC_EXPORT_OUT`
or the existing `PUBLIC_OUT` override.

Use `make help` for the compact operator index and
`make sync-derived-check` in check-only contexts. The aggregate includes public
policy template sync; use `make sync-public-policy` or
`make sync-public-policy-check` only when debugging that public-specific slice.
These public policy targets sync or check `ops/templates/public-mirror.gitignore`,
not the full-vault root `.gitignore`. Use `make public-check-all` when the
exported tree should run all tests rather than only the public marker tier. The
default and selectorless lanes retain independent canonical summaries at
`ops/reports/public-check-summary.json` and
`ops/reports/public-check-summary-full.json`, respectively, so one checkpoint
cannot replace the other's evidence.

Each summary keeps two boundary claims separate. `public_export` and
`summary.export_git_metadata_absence_status` describe only the materialized
bundle, including whether its output directory contains `.git` metadata.
`source_history_scan` independently inspects paths reachable from all source
repository refs plus `HEAD` using the canonical public-surface exclusion policy.
Git replacement-object semantics are disabled for both traversal and object-size
resolution, so a local `refs/replace/*` entry cannot mask the original history.
Ambient Git variables that can redirect the repository, refs, object store,
shallow boundary, graft file, or namespace are removed from scanner subprocesses.
The raw traversal forces `--ignore-submodules=none`, so repository or global
diff configuration cannot hide an excluded gitlink path.
Refs that peel directly to trees are expanded with `git ls-tree`, covering
path-bearing objects that `git log --all` silently ignores.
An active legacy `.git/info/grafts` file makes the evaluation
`insufficient_history` rather than allowing a pass, because Git still applies
grafted ancestry even when replacement objects are disabled.
Its counts cover distinct reachable leaf-object/path pairs, including every
alias of a shared object, while `violation_bytes` counts each violating leaf
object once.
Its `evaluation_status` (`evaluated`, `insufficient_history`, or
`not_requested`) is distinct from its predicate `status` (`pass`, `fail`, or
`unknown`); a shallow or incomplete repository can never establish a pass.
Summary reuse recomputes a full history-state fingerprint over the sorted
object/path records and evaluation outcome; matching ref tips alone cannot keep
a cached pass current after reachable objects become unavailable.
The scan is diagnostic for public-check execution status but is the only
history predicate used by external-report lifecycle reconciliation. Lifecycle
promotion also recomputes the current history scan and requires its full-pass
fingerprint to match the stored predicate; stale embedded pass fields are not
release evidence.

History remediation is not a public-check writer action. Rewriting refs requires
separate human approval after sensitivity classification, backups, and an
impact plan covering branches, tags, pull-request refs, forks, force-push, and
fresh-clone cutover. Completion requires a full-ref scan and a fresh clone to
both report zero forbidden history paths; do not weaken or skip the scanner to
manufacture that result.

General lane-selection guidance lives in [development.md](development.md).
