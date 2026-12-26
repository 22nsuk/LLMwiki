# Development Workflow

This page is the public developer path for the code/ops mirror.

## Setup

```bash
make help
make dev-install
make bootstrap-preflight
```

`make help` prints the compact operator index for setup, source checks,
report-contract, public mirror, mechanism, and release entrypoints.
`make dev-install` creates `.venv`, exports the frozen dev dependency set from
`uv.lock`, and installs that locked requirements file into the environment. The
export omits the project itself, then installs the local project separately as
editable with `--no-deps`, so local setup and CI both replay the same frozen
third-party dependency authority without losing editable source behavior.
The uv installer uses `--link-mode copy` so package files do not share writable
inodes with the host cache. Candidate validation rejects hard links; rerun
`make dev-install` to replace older environments created with uv's hardlink mode.
If an existing `.venv` is present, the install first moves it to `.venv.previous`
and creates the new environment directly at `.venv`, so generated console
scripts keep valid shebangs. Failed installs remove the partial `.venv` and
restore `.venv.previous`; successful installs remove the rollback copy and write
`.venv/.llmwiki-dev-ready` after the editable project install completes.
Local install replay uses `DEV_INSTALL_INDEX_URL`, which defaults to
`UV_CANONICAL_INDEX_URL` but can be overridden for a local package mirror
without changing the canonical lock-check policy.
Root `requirements.txt` and `requirements-dev.txt` are retired from the public
source surface. Historical or sample reports may still classify those paths as
optional compatibility evidence, but their absence must not be treated as a
canonical dependency failure. `make bootstrap-preflight` records a schema-backed
environment report when dependency or interpreter drift needs to be diagnosed.

`uv.lock` is the canonical dependency lockfile. When dependency inputs change,
refresh the lock intentionally; in review or check-only contexts, use
`make uv-lock-check` to verify the lockfile is current without rewriting it.
That target passes the repository canonical package index explicitly through
`UV_CANONICAL_INDEX_URL` and `UV_LOCK_CHECK_INDEX_FLAGS`.
Operator-facing lock freshness must mirror that check result directly: a failing
`make uv-lock-check` is a failing lock freshness state, not a pass with local
interpretation. Status views also report the ambient `uv lock --check` result
separately from the canonical-index check so local index configuration drift is
visible as environment normalization work instead of being mistaken for lockfile
staleness.

After building distributions, `python tools/verify_installed_wheel.py` installs
the exact wheel in a disposable virtualenv outside the checkout using hashed
runtime dependencies exported from `uv.lock`. It checks every declared console
script, installed-module locations, bundled schema fallback, and a synthetic
local policy overlay. Its JSON result binds success to the wheel's SHA-256.
CI runs this check after package build; release runs it before artifact binding.
Generated `ops/reports` and `ops/operator` modules are excluded from package
discovery. The wheel check also rejects policy-excluded members, including
residue from older build caches. If that check fails, build from a fresh public
export rather than publishing the cached distribution.

CI and release jobs share `.github/actions/setup-python-uv/action.yml` for
Python, uv, and frozen dependency installation. When enabled, pip and uv cache
downloads have a one-minute timeout per segment; an unavailable cache falls through to the same
locked install. Interpreter setup, lock validation, and installation failures
still fail the job. On Linux, the action also loads the packaged Bubblewrap
AppArmor profile and verifies the production sandbox launcher can import the
installed dependencies. See [candidate validation isolation](ops-runtime.md)
for the host requirements.

## Supported Test Entrypoints

`report-contract-closeout-precheck` stops if its target-list generator or any
listed Make target fails. Later targets and closeout evidence refresh do not
run after that failure; a successful final target cannot mask an earlier error.

Use Make targets for repository-owned test lanes. They apply the documented
virtualenv, plugin-autoload, bytecode/cache, marker, and xdist policy. Bare
`pytest` is unsupported. `.venv/bin/python -m pytest tests/...` is supported for
focused selectors and serial/isolation debugging; selectorless raw module pytest
belongs behind Make-owned lanes because it runs the full suite serially without
the repository lane policy.

Pytest selection, collection, deselection metadata, and entrypoint guidance use
one argument parser. Boolean options such as `--cache-clear` do not consume a
following test path; separated and attached `-k`/`-m`, ini overrides, JUnit
aliases, and the `--` delimiter retain their pytest meanings. Collection records
pytest item IDs directly. Distributed collection uses the requested xdist workers,
checks that their item lists agree, and shuts them down before scheduling tests.
Each collection process reads a private snapshot of pytest's cache. Collection
failures and stepwise resets leave the execution cache intact.
Selection filters, non-executing options,
and unrecognized options cannot establish full-suite scope.

A zero pytest exit code is insufficient when a requested collection or supplied
execution artifact contradicts the outcomes. Such summaries have `status=fail`,
return a nonzero summary CLI status, and cannot represent the full suite or be
reused as passing evidence. The report's `returncode` still records the child
exit code. Aggregation preserves these failures even if shard count differences
cancel, checks each artifact against its owning shard's counts, and rechecks
selected file digests before reusing an aggregate. Nested
aggregates retain the referenced shard reports for this revalidation. Reuse
checks read the current artifacts, including in `--reuse-only` mode; stale
artifacts trigger execution when allowed, or a nonzero status otherwise.
Intentionally unrequested collection remains `skipped`. Exact
collection-to-JUnit nodeid verification remains required by the release sidecar
and trusted-CI evidence paths.

When a request says "full pytest", choose the lane by intent:

| Intent | Command | Notes |
| --- | --- | --- |
| Developer full regression | `make test-all` | Runs all current pytest tests with the default parallel/cache policy and does not write canonical release evidence. |
| Exact serial reproduction or xdist isolation debugging | `make test-all-serial` or focused `.venv/bin/python -m pytest tests/...` | Use only when the serial behavior itself is the thing being investigated. |
| Release-grade full-suite evidence | `make test-execution-summary-full` | Runs the full-suite summary lane and records canonical release evidence. |
| Trusted-CI evidence ZIP | `make trusted-ci-evidence-bundle` | Packages an already-produced full summary, exact collection manifest, and JUnit into one deterministic ZIP; it does not run pytest. |
| Trusted-CI evidence import diagnostic | `make trusted-ci-evidence-import` | Verifies the ZIP attestation and embedded evidence against the current registry/revision/tree without promoting the summary. Requires authenticated `gh` attestation access. |
| Runnable release authority | `make release-run-ready` | Owns the runnable release stage, including full-suite evidence plus release smoke, public-check, package, and manifest authority. |

The registry-backed test lane inventory is recorded in
`ops/test-lane-registry.json`, reconciled against `mk/test.mk` and sibling
Makefiles, and summarized for operators by `make help`.
Repository maintenance of that contract is guided by
`.agents/skills/llmwiki-test-lane-maintenance/SKILL.md`. The skill discovers
selectors from the registry instead of freezing a duplicate selector list. Its
changed-path minimum runs through `make changed-path-minimum-test`; changes to
derived projections or public prefixes are completed with `make sync-derived`.
All packages under `.agents/skills/<skill-name>/` are auto-discovered by one
repository contract and each `SKILL.md` is a documentation-graph entrypoint.
Adding another package under the established prefix must not require a new
public-policy rule, per-skill fixture path, or documentation index link. A thin
role profile may point to a repo skill, but the workflow stays in the skill.
The focused repository-skill and subagent-profile contracts also validate the
shared documentation graph in-process, so nested Markdown cannot bypass
missing-link or orphan checks without adding another Make lane.
The same registry owns the expected trusted-CI repository, signer workflow,
runner, aggregate command, concrete collection suite and pytest command, and
Python/pytest environment. Import also requires an exact collection-to-JUnit
nodeid match, matching outcomes and subtest counts, and a passing zero
deselection lifecycle. Collection nodeids use relative POSIX file paths while
preserving pytest parameter IDs verbatim, including escaped characters and
Windows path values. Literal line breaks remain invalid.
This evidence remains diagnostic only: release CI emits
and attests the ZIP in separate jobs, the test-running job has no OIDC
permission, and a successful local import writes only
`tmp/trusted-ci-evidence-import-report.json`. It does not replace the local
full-suite, report-contract, public, or release-authority lanes and does not
copy imported evidence into `ops/reports/`.
Treat registry surfaces by ownership rather than by name alone: raw registry
state preserves full-vault source trace and ingest lifecycle, test-lane registry
state owns Make/CI/pytest lane semantics, and policy registries own runtime
validation authority.

Operator Make entrypoints are indexed in `ops/make-target-inventory-operator.json`
and surfaced through `make help`. High-signal targets include `make check`,
`make sync-derived`, `make sync-derived-check`, `make make-target-inventory-check`,
`make review-surface-manifest`, `make generated-artifact-runs-compress`, and
`make system-log-split`.
Implementation-only Make recipes use the `_internal-*` prefix and are excluded
from the operator inventory; public wrappers such as `make runtime-hotspot-goldens-check`
delegate to them. The [review scope manifest](REVIEW_SCOPE.md) is the tracked canonical reviewer inventory; the
companion JSON under `tmp/review-surface-manifest.json` is intentionally
ephemeral. [Anti-slop admission rules](anti-slop-admission.md) for new gates and reports
live in that document. `ops/script-output-surfaces.json` is
narrower: it is an AST-derived material output/fallback registry and should
track only scripts with `--out`/`*-out`, `resolve_output_path`,
`resolve_repo_output_path`, or an explicit direct-script fallback marker.
`ops/script-lifecycle-policy.json` and `ops/script-module-surfaces.json` are
tracked projections refreshed by `make sync-derived`. Their small override
files keep only the manual judgments: lifecycle/replacement guidance, and the
reason a module stays that no entry point reaches, in
`ops/script-lifecycle-overrides.json`, and module surface roles in
`ops/script-module-surface-overrides.json`. Legacy flat import re-exports are
retained separately in `ops/script-flat-import-aliases.json`, so changing script
lifecycle guidance does not create a new `ops.scripts.<stem>` import surface.
The generators derive console-script exposure from `pyproject.toml`, Make recipe
module references, material output/fallback surfaces, literal `__all__` exports,
and direct-entrypoint flags.

Goal-runtime Codex execution has a separate outer-tool contract: the operator
Codex CLI must resolve outside the repository `.venv`, while Python and pytest
inside the run should use the repository virtualenv. Document and diagnose
Codex CLI shadowing or missing `python`/`pytest`/`jsonschema` as local
environment setup issues before treating a mechanism proposal as failed.

`make fast-smoke` is the curated Subagent/developer precheck pytest slice. It is
intentionally smaller than lint/eval, integration-heavy generator smoke, and
full release smoke. `make runtime-hotspot-smoke` is the focused runtime
decomposition check for hotspot façade refactors before a broader batch gate.

Changes to the maintainer policy or the runtime golden baseline helper also
select the session façade and readiness payload golden checks through the test
lane registry. Compare canonical payloads against the base revision before
updating a golden digest; accept only differences explained by the intended
behavior change, and keep repeated-output equality assertions intact.

For ordinary source maintenance, use this loop: edit the source contract,
refresh tracked projections with `make sync-derived` when generated source
surfaces are affected, then run the focused test that owns the changed surface.
Use `make sync-derived-check` in review or CI contexts where files must not be
rewritten. Avoid adding a one-off sync-check or literal parity assertion when
the same currentness is already covered by the aggregate sync target,
`ops/policies/derived-surfaces.json`, a generator unit test, or a declarative
guard spec.

## Cost-Aware Test Use

Use the smallest authoritative lane that proves the change under review.
`make fast-smoke`, `make runtime-hotspot-smoke`, and focused
`.venv/bin/python -m pytest ...` commands are the default tight-loop checks.
`make test` / `make test-fast` are broader batch checks for ordinary Python
changes. `make test` chains the fast unit lane with `make test-boundary-contract-smoke`, a
curated public/report_contract slice that catches script bootstrap, lifecycle
inventory, and selector-registry drift before the full `make public-check` lane. `make test-all` is the non-release full regression lane and should be
treated as checkpoint-grade work.
The public exporter, public-surface policy, and public-check summary share a
registry-owned focused owner-test minimum; the full `make public-check` remains
the public-boundary closeout and is not duplicated into the tight feedback loop.
`make test-report-contract-core` is the preferred tight-loop report-contract
proof for schema, Make/CI, and generated artifact contract edits.
Changed-path handoff plans use
`make test-execution-summary-current-or-refresh` so the same selector either
reuses current evidence or promotes the summary consumed by release readiness.
Direct CI lane checks continue to use `make test-report-contract-core`.
`make test-report-contract-all` intentionally sweeps every `report_contract`
marker and is a checkpoint, release-style, or final contract proof, not the
default for every vertical slice. Report-contract, release-sealing, and
full-suite Make lanes use their own pytest flag variables so isolation fixes can
be applied without changing every recipe. Override those variables to
`$(PYTEST_SERIAL_FLAGS)` only when investigating a parallel-isolation failure.
Volatile counts and durations belong in the generated execution summaries,
JUnit XML, and logs, not in durable docs.

Before consolidating tests, compare their inputs, fixtures, assertions, and lane
selection. Identical bodies can cover different parametrized failures or run in
different required lanes. Transfer the required markers to the retained owner
and verify collection against the registry; keep valid controls and demonstrate
that the same scoped faults still fail. Measure execution cost separately from
collection/startup and distinguish a focused saving from whole-lane runtime.
Retain comparison evidence privately with the task. Such evidence does not
override the mechanism promotion gate's existing test-count checks; any policy
change needs its own explicit contract and validation.

Both `--junit-xml PATH` and `--junitxml PATH` (including `=PATH` forms)
are output options: their paths do not restrict collection, become test-target
fingerprints, or supply a focused selector for the pytest entrypoint guard.
The wrapped execution keeps the requested JUnit output; collect-only omits it.

### Managed execution and evidence eligibility

For release evidence and its reuse, use a trusted, managed environment: a
clean `make dev-install` environment or the CI locked dev installation,
using the requested Python/pytest launcher and its workers. The source tree
binds `uv.lock` and dependency inputs. The launcher and collection observations
below bind the observed runtime and selected tests; they do not attest every
installed non-plugin dependency, native library, external service, or arbitrary
environment variable read by test code. The supported-version
`toolchain_contract` is not proof of lock replay or installation integrity.
Bootstrap preflight checks dependency availability, not equality of all
installed package bytes to the lock.

Keep the locked installation and test-relevant external inputs unchanged
between execution and reuse. If packages, import origins, or other
outcome-relevant inputs outside the observed contract have changed or their
state is unknown, recreate the managed environment from the lock and run the
affected tests afresh. Do not use an unchanged lock or a passing fingerprint
check alone to certify a modified or unmanaged environment.

A test result may report its actual status and counts even when its recorded
toolchain is unavailable or not verifiable. Such a diagnostic result, including
a readable historical report, does not authorize release or reuse. Release
closeout requires both canonical test summaries to have an eligible recorded
toolchain: supported versions, an eligible version contract, and a nonempty,
non-`unavailable` fingerprint that recomputes from the saved environment under
the current fingerprint format. This is a persisted-evidence check, not a live
probe. Current reuse and revision rebind additionally require matching the
requested launcher, collection, source and relevant sidecars as described below.
See [Release Workflow](release.md) for the authority boundary.

Collection and execution use the selected pytest launcher, including Python
interpreter options such as `-O`. Summaries and collection manifests bind the
Python and pytest versions, interpreter options, effective Python optimization
level, effective bytecode-writing setting, Python warning options (including
`PYTHONWARNINGS`), and the plugin autoload setting. The launcher binds node IDs to
pytest's root relative to the vault. It fingerprints the config location and contents, configured `addopts`,
`PYTEST_ADDOPTS`, `PYTEST_PLUGINS`, expanded `@argument-files`, and the
plugins loaded through entry points, `-p`, and initial conftests (including
`pytest_plugins`), together with their distribution versions. Collection
uses the execution's selectors and plugins and records pytest's final item IDs
directly. Plugin fingerprints cover the registered module and package code,
including fixture helpers in editable installations, namespace packages, and
linked package directories. Directory aliases and cycles are bound by their
logical paths within the package. The fingerprints
also hash installed code listed by the owning distribution, including sibling
modules imported by single-file plugins. The execution also fingerprints the defining code of registered plugin objects
and modules loaded during collection, including fixtures loaded by a test
module's `pytest_plugins` declaration. Reuse repeats collection in the requested
launcher, including when the original collection registered no additional plugins.
For an editable distribution the launcher resolves and hashes the modules and
packages declared in its top-level metadata. If it cannot identify those
sources, the probe declines reuse.
The evidence observer is copied as a single private plugin into the selected
launcher. Its collection hook owns observation ordering and execution-only
fixture-plan publication; the collection selection context owns the temporary
pytest/pluggy dispatch override. Per-item evidence owns source digests and
shared-container identity for one collection, using an explicit target
inventory and fixture-plan recorder. Keep these boundaries when adapting
pytest internals; do not add a second selection or fingerprinting algorithm.
The collection fingerprint records startup registrations removed or replaced by
later hooks. Certification requires workers to agree on collected IDs, files, plugin registrations,
settings and per-item evidence. A disagreement preserves xdist's execution result and prevents reuse.
Launcher checks use the collection timeout and bind startup-hook arguments
after parsing and the repository's `LLMWIKI_HYPOTHESIS_MAX_EXAMPLES` setting.
The launcher fingerprint also includes an explicit `PYTHONHASHSEED` when Python honors it.
The controller and each worker fingerprint the effective initial options and ini
settings, including defaults supplied by plugins. Explicit selectors and reporting
paths remain independently verifiable across subset runs. The observer captures the parsed settings before command-line hooks run and
compares them with the settings before and after collection. This covers settings modified in place,
including required fixtures and doctest flags. An opaque plugin setting requires a
fresh run and makes the result ineligible for reuse. A hook that rewrites discovery
targets or filters, including `collect_imported_tests`, limits the report to the resulting subset. When a
`pytest_ignore_collect` hook or a scoped `collect_ignore` or `collect_ignore_glob`
rule excludes a path pytest would otherwise discover, the collection manifest
and execution report both describe a subset. A nonempty
`pytest_deselected` notification from the controller or a worker also limits
the run to a subset, as does removing an item in `pytest_collection_modifyitems`
without notifying pytest. Reordering alone does not limit coverage. If pytest enters its test loop in collect-only mode, the report records
its exit status and is ineligible for full-suite coverage or reuse. Collection records active pytest skip and xfail marks,
ordered per-test warning filters, and unittest skips and expected failures by node ID.
Each Python test's per-node record identifies the selected definition by file, line and
qualified name, including inherited methods defined in the collection file. Imported
definitions also add their source files to the collected targets. Each definition binds
its defaults and closure values, including those on the user test exposed by Hypothesis.
Ordinary wrapper chains also bind each wrapper's defining file, defaults and
closure values, even when the original test is in the same file. Only the
reference to the next fingerprinted wrapper or definition is exempt from
plain-data capture validation. An unreadable definition or opaque capture
requires fresh execution.
Each item's record binds its ordered fixture names, resolved scopes and the functions
pytest registered for those names, including overridden fixtures and `usefixtures`.
For doctests this includes the namespace fixture pytest requests during setup.
Each user fixture binds its implementation file's contents, including files imported
from outside the release tree. Unreadable implementations require fresh execution.
Fixture factories also bind plain captured values. Opaque captures and fixtures bound to an instance or class require fresh execution.
If a test requests a fixture outside its collected plan with `request.getfixturevalue()`,
the report records the execution outcome and requires a fresh run for verification.
For parametrized tests the per-node record also binds a digest of the collected values,
including nested plain lists, tuples and dictionaries, their direct or indirect fixture bindings, scopes, and fixture parameter indices. Each record tracks shared containers across parameters and fixture captures.
When several items share a mutable container, their records bind the group of items that can modify it.
Opaque parameters and duplicate node IDs require a fresh run.
Direct and aggregate reuse compare these records,
and derived subsets must agree for each selected test. Direct reuse rejects
non-passing evidence, incompatible recorded command data, and unavailable or
invalid recorded toolchain fingerprints before live pytest observation.
Aggregate reuse-only likewise rejects missing, invalid or intrinsically
ineligible summaries before collection. On early rejection, diagnostics report
only evaluated checks; a rejected result cannot be rebound to another revision.
A candidate that survives these checks still undergoes the full live checks.
Direct reuse checks the saved summary and referenced collection manifest
against their on-disk bytes after pytest collection. Deferred expressions or
opaque xfail matchers require fresh execution, as do conditional boolean marks without a string reason.
An unrestricted xfail matcher and an empty exception tuple have distinct fingerprints.
For distributed runs the launcher starts the configured xdist workers, reads
their runtime inputs, and shuts them down without collecting or executing test
items. The reported Python version and optimization level describe the workers.
The autoload environment value and CLI flag describe the controller. The report
certifies disabled plugin autoload only when it was disabled on the controller
and every worker. A controller/worker disagreement is reported as `custom`.
The real test controller and workers also report their launcher inputs, including the ordered Python
module search path before target-specific imports. Isolated launchers bind the paths Python actually uses. A mismatch
with the independent observation prevents certification. A timeout or other
failed pytest run without a final collection observation retains its diagnostic
report with an unavailable toolchain fingerprint.
When the registered plugins differ between collection and session finish, the report preserves
the actual exit status and counts and marks the toolchain unavailable for reuse.
Reuse requires a complete, consistent set of worker observations from the local
checkout. Worker configurations that require a proxy or synchronization into
another checkout run the original pytest command and produce a diagnostic result
with an unavailable toolchain fingerprint. Direct and
aggregate reuse compare the collected file hashes and the node IDs in collection
order. Manifests store that order and a sorted membership digest for JUnit
matching. Full reports, derived reports, and trusted CI imports also check the
observed order against the saved manifest. Regenerate older reports and
manifests together before requesting reuse. This covers implicit discovery, configured `testpaths`, `--pyargs` imports, doctests,
and nested `@argument-files`. Aggregation validates each shard and hashes the
same bytes. Explicit shard files or an explicit shard directory must match the saved aggregate’s
inputs, including repeated files. With no shard source specified, a reuse check verifies the recorded
references, including when rebinding to a new revision of the same tree. Aggregate checks
finish pytest collection before reading the source tree, shard list and referenced artifacts.
Creation and reuse both verify each referenced collection manifest against its recorded
file digest, including manifests below nested aggregates. The full-suite Make target
keeps the execution manifest in the shard directory and publishes a separate copy in
release staging. Same-tree revision refreshes update the published copy while retaining
the original shard evidence. For a direct CLI refresh, `--aggregate-collection-out` selects the
copy's destination. With no explicit destination, the new revision gets a sidecar under
`revisions/` beside the source manifest. A reusable pass requires the same source-tree fingerprint before execution and after verification.
If a plugin writes into the release tree, a limited run retains its diagnostic result with the
starting fingerprint and an unavailable toolchain. Generating full-suite proof requires a stable tree.
Rewritten reports and aggregates must match the tree of their original evidence. Shards with compatible launchers can use different selectors. The aggregate reports
limited coverage when any shard is limited. Collected file paths retain their filesystem spelling so aggregation can
reopen Unicode filenames and follow the current targets of symlinks. Reuse verifies those hashes through nested aggregates.
The fingerprint binds source-tree conftests by path and contents. Collection also
fingerprints nested conftests loaded from outside the release tree. Conftests
registering hooks retain their registration phase because it can affect execution.
The launcher and collection fingerprints include each registered project or plugin hook's
implementation file, including functions imported from outside the plugin package.
Hooks and fixtures share the same checks for readable implementation files and captured values.
Bound hook receivers and opaque captures, such as a callable held by a decorator, require fresh execution.
Subset derivation checks the selection manifest’s file hashes against the parent
execution and verifies that the selected tests retain their relative order in the
parent collection. A reordered subset needs its own execution. Collection uses
a private copy of the pytest cache, including dangling links and links back to ancestor directories. The actual
run owns JUnit, log files, Pastebin submissions and third-party result reporting.
Independent collection suppresses the JUnit writer and routes pytest file logging
to the null device, including paths set by configuration and session hooks.
If an imported module attempts an audited file mutation, process launch or
network operation during initialization, the probe stops before that operation.
The original test execution can still produce its result, and verification
requires a fresh run. These audit-event guards are not a security sandbox:
untrusted code, native extensions and other side effects require external isolation.
Only trusted test code and plugins should be used for independent collection.
Before an independent probe dispatches a hook, it checks the implementations that would run,
including wrappers, late registrations and plugin-defined hooks. Pytest, xdist, Hypothesis and
the observer have supported probe paths. To allow a custom hook that only reads inputs or
changes process-local settings, set `llmwiki_probe_safe = True` on its implementation.
This applies to collection callbacks such as `pytest_collect_file` and `pytest_generate_tests`
as well as startup callbacks from plugins selected through CLI, environment or ini options. Hooks that open result files or acquire external resources
belong to the real run. The declaration covers the hook and the code it calls.
Independent probes also skip third-party `pytest_runtestloop` implementations
and wrappers so they cannot overwrite the results when the loop exits.
Run the summary command without `--collect-nodeids` to record a fresh result
for this configuration. Reuse and independent manifests require a verifiable
collection. The release manifest accepts Python test node IDs (`.py::`).
Direct execution can also report text doctests. Reports
record the executing JUnit writer’s classname prefix with the XML artifact and how the selected writer encodes
brackets in file paths so later readers can match each XML case to its node ID.

Discovery overrides such as `-o python_files=...` produce subset evidence,
including when supplied through `addopts`. Clearing `addopts` also produces subset evidence
because it can remove configured collectors such as `--doctest-modules`. Disabling or limiting conftest loading
(`--noconftest` or `--confcutdir`) also limits the scope of the evidence. Blocking a plugin
with `-p no:NAME` can remove collectors and produces subset evidence. The
repository's cache isolation option `-p no:cacheprovider` preserves full-suite
scope. An explicitly selected config file
(`-c` or `--config-file`) also produces subset evidence. Unrecognized ini overrides produce
subset evidence because plugins can use them to narrow discovery. Last-failed and stepwise selections, as well as failed-first and new-first ordering,
depend on mutable pytest cache entries. These commands require fresh execution
and recheck the selected node IDs when consuming a saved manifest.

Subset derivation permits differences in positional test targets, marker and
keyword expressions, deselection, and supported output options. Plugin,
warning, and other execution options must agree with the parent run.
Equivalent Python paths can reuse the same evidence.

Before spending release-grade runtime, prefer the check/plan targets:
`make release-run-ready-check`, `make release-sealed-run-ready-check`,
`make release-sealed-run-ready-plan`, and
`make release-auto-promotion-ready-plan`. Run the corresponding refresh target
only when the check/plan shows stale authority that is relevant to the change.
`test-execution-summary-full`, and therefore `release-run-ready`, uses
`TEST_EXECUTION_SUMMARY_FULL_PYTEST_FLAGS` which defaults to the parallel
`PYTEST_FLAGS`; set it to `$(PYTEST_SERIAL_FLAGS)` only when debugging a
known parallel-isolation failure.
`release-test-current` checks schema samples first, then reuses current full
and report-contract summaries when their source-tree fingerprints still match,
so clean release runs do not replay the same expensive suite more than once.
To avoid source-tree fingerprint loops, stabilize mutation-prone generated and
check surfaces before refreshing expensive summaries. Finish code, docs,
generator, policy, and schema edits first; then run `make sync-derived` when
tracked source-derived projections declared in
`ops/policies/derived-surfaces.json` should be regenerated, or
`make sync-derived-check` in check-only contexts. Keep targeted
`generated-artifact-converge` work for release/report finality surfaces, then
run `make static`. `test-execution-summary-full` runs
`make full-pytest-generated-preflight` before the expensive full suite, so stale
schema samples, script output surfaces, and runtime hotspot golden digests fail
early with the owning repair target. After that point, do not edit source or
docs unless restarting this sequence. Refresh
`make test-execution-summary-current-or-refresh` last, and reserve
`make test-execution-summary-full-current-or-refresh` for
explicit full-proof lanes such as `make release-run-ready` or
`make release-source-ready-prepare`. Use
`make test-execution-summary-revision-rebind` and
`make test-execution-summary-full-revision-rebind` when a lightweight workflow
may reuse same-tree evidence, especially after the prepared tree has been
committed. Local aggregate reuse and revision rebinding probe the requested
pytest environment and the shard selectors before reusing a passing result.
An aggregate combining different selections can still report their outcomes,
but cannot satisfy a request to reuse a single selection. Pass the original pytest
command after `--` when checking an aggregate directly. The default probe uses
the summary interpreter with `-m pytest`. These checks run pytest collection under the execution flags to verify current files and
plugins. They leave test execution to the prepare phase. Use
`test-execution-summary-full-refresh-no-converge` only as the explicit fallback
when current full-suite evidence cannot be reused and generated-artifact
convergence must be deferred to a later release lane. The full-suite shard
wrapper emits an outer heartbeat by default (`suite`, shard label, elapsed
seconds, quiet seconds, timeout, and execution log path), so a quiet raw pytest
period should be treated as observable progress unless the heartbeat itself
stops. Use
`make release-converge-preflight` before committing, which refreshes
`generated-artifact-script-output` before report-contract evidence, then refresh
summaries last. This keeps
report/full summaries from becoming stale immediately after they are rebuilt.
Pytest subprocess probes disable cacheprovider and Make exports
`PYTHONDONTWRITEBYTECODE=1` to keep xdist workers and child collection checks
from writing shared repo-local cache artifacts. The broad `PYTEST_FLAGS`
default also includes `-p no:cacheprovider`.
For WSL-first local work, `make static` and strict-preview Make targets keep
Ruff `--preview` and mypy caches under `tmp/tool-cache/<platform>`; WSL resolves that
platform namespace to `wsl`, so it does not reuse root `.ruff_cache` or
`.mypy_cache` metadata that may have been produced from Windows paths.
Use `make local-cache-clean` to remove only ignored, regenerable local caches:
`.pytest_cache`, `.hypothesis`, root Ruff/mypy caches, `tmp/tool-cache`, and
source `__pycache__` / `*.pyc` / `*.pyo` under `ops`, `tests`, and `tools`.
The target intentionally leaves `.venv`, global uv caches, `ops/reports`,
`build/release`, `runs`, and corpus/private surfaces alone.
Use `make local-tool-state-clean` only when you explicitly want to remove
ignored local tool/editor state such as `.obsidian`, `.serena`, `.vscode`,
`.ouroboros`, and `.ouroboros_eval_artifact.md`. Repository-owned skills under
`.agents/skills/` are source and are never removed by this target.
Release manifests and source-tree fingerprints likewise retain that skill prefix
while excluding other `.agents/` tool state.
When the global uv cache itself is too large, use `make uv-cache-prune`; it
runs `uv cache prune` without `--force`, removing only unreachable uv cache
objects. Do not use `uv cache clean` as routine hygiene because it clears all uv
entries and can force broad re-downloads or Python/toolchain rehydration.
The shared Hypothesis profile defaults to 30 derandomized examples with the
example database disabled; set `LLMWIKI_HYPOTHESIS_MAX_EXAMPLES=100` for an
audit-strength property sweep.
If a full-vault `external-reports/` directory exists, refresh the reference
manifest and action matrix before broad report-contract sweeps so local-only
review intake drift does not obscure the code or schema result being checked.
Before archiving active reports, run or request an external-report action audit
that records per-report action matches, unmatched recommendation counts, and any
operator-only rationale; open archive-reconciliation observations intentionally
keep the corresponding actions active in the matrix.
`public-check-summary` records per-command heartbeat counts, quiet seconds,
timeout termination reason, signal sent, and final observed process state; use
those diagnostics before assuming a timed-out public pytest is still running.
Reuse-only public-check paths also compare the stored
`input_fingerprints.public_check_config` against the requested public export
directory, export boundary, public Python identity, pytest flags, and
ruff/mypy targets, plus the runner timeout and heartbeat settings. Default
`public-check` and selectorless `public-check-all` use separate canonical,
candidate, check, and reuse paths; currentness also binds the mode, source
command, and pytest selector identity. The
temporary pytest summary cache path is intentionally not part of that
fingerprint.
Public validation also records `input_fingerprints.public_export_source`, using
the exporter's complete source-file selection and file contents. This includes
generated public inputs such as `ops/script-output-surfaces.json` that the shared
release tree fingerprint deliberately excludes. Changes during validation reject
the result; changes before reuse invalidate both the summary and its pytest cache
key. The pytest cache is published only after the final input checks, so rejected
executions preserve any previous cache. Byte-identical regeneration preserves reuse.
During validation, pytest cache-key construction uses the release-tree and public
source identities already captured for that invocation. Independent cache-key
inspection still reads current sources. Both identities are recomputed after the
commands before publication; the cache-key format and drift checks are unchanged.
Older summaries without this
identity require a fresh public check; the shared release fingerprint retains its
existing meaning.
`input_fingerprints.public_python_toolchain` also binds a bounded live probe of
the requested Python launcher, interpreter, validation tools, and installed
package metadata. Missing interpreters, failed probes, or changed environments
invalidate reuse and the pytest cache key even when paths and lock bytes are
unchanged. Only the digest is stored; local installation paths stay out of the
report. Both probes run in the actual export directory under its output lock,
with the same environment defaults as the validation commands. The second probe
before publication rejects environment changes during validation. Legacy summaries
without the binding need fresh validation. This
identity detects environment replacement and metadata changes; it is not an
integrity scan of every installed package source file.
Each distribution's name and version share one parsed metadata object within a
probe. Raw metadata digests and independent validation-tool version/module
resolution remain unchanged; metadata is read again on every probe.
Launcher aliases of the same executable and effective environment share a
toolchain identity; virtualenv prefixes and wrapper executable identities still
distinguish different environments. Request-less diagnostics probe the current
interpreter in a reconstructed private export, so pass the original request when
checking a different interpreter or an explicitly retained export.
Explicit requests also retain their existing configuration identity checks.
Relative `PATH` and `PYTHONPATH` entries resolve from the export, not the caller's
directory or an unrelated probe directory. Bare Python launchers are resolved
once for command execution, preserving venv aliases. Export-local paths and
disposable workspace roots are normalized only in the fingerprint; the actual
environment and import resolution are unchanged. Every search-path entry is
included, also when `PYTHONSAFEPATH` suppresses the initial current-directory entry.
Exported launchers bind content and mode rather than copy-specific inodes, while
pre/post stat checks still reject replacement during a probe.
Reuse checks inspect retained exports without rewriting them, under the same
output lock; private exports are reconstructed from current public sources and
removed afterward. This adds one public export copy to private-summary reuse and
standalone cache-key inspection, so the probe can see exported modules and metadata.
When `--reuse-if-current` needs fresh validation after an environment or history
mismatch, the CLI keeps that private export and its lock for the validation commands.
It rechecks source and export contents before handoff and retains both validation
probes and the final drift checks. Failed probes or changed inputs discard the
prepared export; refresh then creates a fresh one. All invocation workspaces close
before a report is written or a successful reuse is announced.
`make public-check-summary-current-or-refresh` uses this single invocation with
`--promote-to`: only a newly executed, passing candidate is promoted through the
canonical artifact writer. A reuse hit leaves both candidate and canonical files
untouched; failed execution never promotes a candidate. The candidate `--out`
and `--promote-to` destination must be distinct repository paths. Explicit `PUBLIC_OUT`
continues to inspect retained output without rewriting it on reuse and rebuilds
it under its lock when validation is required.
Reuse diagnostics reject incompatible report metadata, missing required identities,
request configuration, or local policy before scanning source contents. Source
changes then reject reuse before export reconstruction, toolchain probing, and
history scanning. A failed export/toolchain check also skips the history scan.
The `not_current:` reason lists failures in the evaluated stages; deferred checks
and their current/expected values are omitted, never reported as passing. Request
configuration comparisons remain available on rejection. A reusable result still
requires all applicable checks, including source/export drift checks around the
live probe. Reuse-only checks do not rewrite the stored report.
Changed or unavailable exports and probe failures reject reuse. The fingerprint
revision changes, so prior reports and caches require fresh validation once.

Export traversal prunes excluded directories before descending, while preserving
explicit included-report exceptions and sorted inventories. Selected unreadable
directories fail validation; symlink directories are never followed. Final
source/output drift checks still run after validation.

When CI public-check fails, inspect the printed `failure_causes` and uploaded
`public-check-summary-*` candidate before rerunning the full lane. Keep release
authority failures separate: missing finality attestation or sealed evidence is
settled through the release evidence targets, not by softening CI upload steps.

## CI Tier Shape

CI splits registry-backed lanes into parallel jobs; see
`.github/workflows/ci.yml` and `ops/test-lane-registry.json` for the executable
shape. Docs should point to registry-backed Make targets rather than
hand-maintained pytest marker expressions.
The `report-contract` CI tier uses `make test-report-contract-core` on pull
requests to keep review latency bounded. The full `make test-report-contract-all`
sweep remains a checkpoint-grade lane for workflow dispatch, release branch
pushes, tag pushes, and the release workflow before release artifacts are built.
A test marked only `report_contract` would therefore skip every pull request.
Add `report_contract_core` unless another pull-request tier already selects it;
`tests/test_test_lane_registry_marker_filtering.py` fails for any test outside
all of them.

The CI report-contract job temporarily has a separate, larger budget and a
shorter test-step limit to leave time for diagnostic upload. The executable
limits live in `.github/workflows/ci.yml`; other test-tier budgets are unchanged.
The CI Make entrypoint validates workflow Action pins before running pytest,
so invalid pins do not consume the slow lane's budget. This headroom is for
diagnosing the slow lane, not a relaxation of test selection or exit status.
Revisit the budget after the test-module distribution changes are integrated
and representative runs show stable completion with sufficient margin. Direct CI checks set
`PYTEST_REPORT_CONTRACT_DIRECT_FLAGS` for verbose per-test progress, the 30
slowest durations, and a best-effort JUnit timing artifact under `tmp/`.
The default for direct Make checks remains `PYTEST_REPORT_CONTRACT_FLAGS`;
canonical report-contract and full-suite evidence commands keep their existing
flags. A hard cancellation may prevent JUnit finalization or upload; the
progress log remains the fallback. Timing artifacts are diagnostic, not
release evidence.

Keep file-based scheduling as the default. Distribute costly, independent
contract tests by responsibility before changing the global scheduler. For a
scheduler comparison, run the same revision and registry-backed selector
with identical launcher, worker count, cache policy and diagnostics, changing
only the direct scheduler from `loadfile` to `load`. Compare completed test
identities and outcomes, slow-test durations, job wall time and total runner
cost before changing a default. Do not keep an extra comparison job in the
normal CI matrix after the experiment.

Dependabot and other PR branches are checked through the `pull_request` event;
the CI `push` trigger is limited to release branches and tags so one PR SHA does
not spend two full CI waves. When a PR check run has empty job steps and its check-run
annotation says the job was not started because an Actions budget prevented
use, classify it as infrastructure/budget triage. Do not debug action pins,
test failures, or release evidence until the budget is available and a rerun or
rebase produces jobs that reach checkout.

GitHub Actions update groups are defined in
[`.github/dependabot.yml`](../.github/dependabot.yml). CI tooling and release
attestation use separate minor/patch groups; major upgrades receive individual
PRs. CodeQL has its own group for every update level so `init` and `analyze`
remain on the same version. Attestation updates need their own execution
evidence because pull-request CI does not run those paths. The
[Dependabot grouping reference](https://docs.github.com/en/code-security/reference/supply-chain-security/dependabot-options-reference#groups)
describes matching and the fallback to individual PRs.

The project does not publish to PyPI, so there is no publisher Action or
publisher update group. Python dependency updates and the canonical package
index remain in use; see [the distribution policy](release.md#distribution-policy).

Workflow YAML is the authority for Action SHA and version comments. Dependabot
updates it directly; there is no second version catalog to reconcile.
[`workflow_action_pin_catalog.py`](../ops/scripts/core/workflow_action_pin_catalog.py)
owns only allowed action/path pairs and version cohorts. `make static` validates
40-character SHA pins, version comments, and agreement within each cohort,
including CodeQL init/analyze. CI and release/security checkout cohorts remain
separate. Both `make workflow-action-pins-sync-check` and the retained
`make workflow-action-pins-sync` compatibility entrypoint validate without
rewriting workflows. Conflicting pins fail and require review; no value wins
implicitly. Run the focused workflow tests and required CI for updates.

Python dependency updates use Dependabot's native `uv` ecosystem so manifest
requirements and `uv.lock` are updated together, including the build/dev
setuptools requirements. Keep build requirements synchronized with their dev
counterparts and validate `make uv-lock-check`, package builds, and installed
wheel behavior. Native updater support is documented in the
[uv Dependabot integration guide](https://docs.astral.sh/uv/guides/integration/dependabot/).
The repository does not publish packages as part of these updates.

The shared Python/uv setup accepts `pip-cache: "false"` to install locked
dependencies without restoring the optional pip cache. The cross-environment
evidence bundle job uses this setting so pip-cache restore stalls cannot consume
its ten-minute budget. Other jobs retain pip caching, and all jobs still run
the same lock check, frozen export, and dependency installation.

## Change-Type Gates

Use the table as a minimum local closeout plan. For source-derived surfaces,
the write path is source edit -> `make sync-derived` -> focused owner test; the
check-only path replaces the write step with `make sync-derived-check`.

| Change type | Minimum local check | Extra check |
| --- | --- | --- |
| Docs only | focused doc/static test when one owns the edited surface | `make sync-derived-check` if tracked source-derived projections or public boundary templates may be stale |
| Python runtime | `make static` | focused `.venv/bin/python -m pytest ...`; finish with `make test` for shared runtime or lane-contract changes |
| Source-derived projection | `make sync-derived` | focused generator/contract pytest for the projection; use `make sync-derived-check` only in check-only contexts |
| CLI output/path surface | `make sync-derived` | focused script surface tests such as script output/lifecycle/module-surface contracts, then `make sync-derived-check` before committing |
| Make/CI changed-path minimum proof | `make static` + `make workflow-dependency-planner-check` | uses the current git diff only for a clean, single-task worktree; when unrelated changes already exist, set `WORKFLOW_DEPENDENCY_PLANNER_CHANGED_FILES_MANIFEST=<task-owned-manifest>` so the lane proves the current task instead of replaying every dirty path |
| Registry/Make/CI lane-contract proof | `make sync-derived` + focused generator/static pytest | `make test-report-contract-core` after lane selector, CI routing, governance, workflow-order, or report-contract semantics changed |
| Complexity ratchet / touched complexity gate | focused `.venv/bin/python -m pytest tests/test_complexity_ratchet_runtime.py tests/test_structural_complexity_budget_cli.py tests/test_makefile_static_gates.py` | Before and after structural edits, prefer `make function-budget-edit-check STRUCTURAL_COMPLEXITY_BUDGET_TARGETS="path/to/file.py"` (or `CHANGED_FILES_MANIFEST=<manifest>`); it refreshes function-budget proposals and then runs the touched complexity ratchet. Without touched inputs, `complexity-budget-touched-check` skips and the ratchet stays inactive |
| Dependency input | `make uv-lock-check` | `make static` after any intentional lock refresh |
| Schema/report contract | `make sync-derived` + focused schema/report pytest | `make test-report-contract-core` when report-contract semantics, lane selectors, or generated samples changed |
| Public export policy | `make sync-derived` | `make public-check` |
| Release evidence | `make changed-path-minimum-test`, then `make release-run-ready-plan-check` and `make release-run-ready-check` | The minimum executor deduplicates and runs only the registry-selected commands, stops on the first failure, and never substitutes for the final release checkpoint. Run `make release-evidence-converge` when generated report payloads are stale; run `make release-run-ready` from the committed tree before release; after a source-ready commit run `make release-post-commit-finalize` for check-only HEAD readback, or `make release-authority-settle` when staged authority manifests should be rewritten for unattended promotion |
| Sealed release evidence | `make release-sealed-run-ready-check` | `make release-sealed-run-ready`; its planner requires current passing run-ready and auto-promotion preseal evidence and reports the minimal next action |
| Auto-promotion evidence | `make release-auto-promotion-ready-check` | Run with `GOAL_RUN_ID=<goal-run-id>` when a run id is known or let `make release-auto-promotion-goal-run-id-guard` infer it from matching current verified `goal-run-status` and `goal-runtime-certificate` evidence; after stale generated evidence is converged, prefer `make release-authority-settle` to rewrite staged authority for unattended promotion, or run `make release-auto-promotion-preflight`, `make release-run-ready`, `make release-auto-promotion-preseal`, `make release-sealed-run-ready`, then `make release-auto-promotion-ready` when stepping through failures manually; preflight/preseal keep missing verified runtime evidence as final promotion blockers instead of creating runtime-trial evidence, preseal uses `make release-auto-promotion-safe-cleanup-cleanup-only`, and Stage 3 directly verifies the goal-runtime certificate while reusing the sealed operator summary generated by the sealed stage |
| Supply chain | `make supply-chain-check` | `make sbom-readiness-check` for SBOM readiness |

## Editing Discipline

- Prefer Make targets in docs; use `llm-wiki-*` only for lifecycle policy public CLIs.
- Use canonical package paths such as `ops.scripts.release.release_smoke` when a module path is needed.
- Keep flat `ops.scripts.<name>` references as compatibility notes only.
- If a contract changes, update the related docs, tests, schema, and policy in the same patch.
