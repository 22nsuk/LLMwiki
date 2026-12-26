# Anti-slop admission

New gates, reports, schemas, and Make targets must pass a five-field admission
review before they become operator-facing or release-blocking surfaces.

## Five-field admission rule

Every proposed surface must declare:

1. **Purpose** — what operator or maintainer question it answers in one sentence.
2. **Evidence contract** — which inputs, schemas, and producer modules are canonical.
3. **Gate effect** — the strongest `gate_effect` the surface may emit; use
   `ops/scripts/core/gate_effect_vocabulary.py` (`none`, `advisory`,
   `claim_blocker`, `operator_review_required`, `blocks_promotion`,
   `blocks_execution`).
4. **Retirement trigger** — the observable condition that makes the surface
   obsolete or demotable to advisory/backlog.
5. **Replacement path** — the Make target, script module, or existing report
   that should subsume the surface if it is retired.

Surfaces that cannot name all five fields stay in backlog until the contract is
complete.

## Code enforcement

`make make-target-inventory` writes the diagnostic Make inventory report, and
`make make-target-inventory-check` runs the same live contract without rewriting
that diagnostic. Both run `ops/scripts/core/anti_slop_admission_runtime.py`
against `ops/make-target-inventory-operator.json` and the script lifecycle
loader, which reads `ops/script-lifecycle-policy.json` when present and derives
the same policy from live source plus `ops/script-lifecycle-overrides.json`
otherwise:

- Operator inventory entries require `purpose` and `replacement`; each `target`
  must exist in the Makefile inventory.
- Every module under `ops/scripts` must be reached from an entry point: a Make
  recipe, a console script, a workflow or composite action step, or a file under
  `tools/`. Two things count, and nothing is inferred from other text: in a
  recipe or step, a command that is Python itself (`python -m <module>`, a file,
  or the imports in the code of `-c` or `python - <<`); in Python code, an import
  statement. Imports are followed through every Python file of the repository
  except tests, so a script at its root that a step runs leads on to what it
  imports. Which file an import finds depends on how Python was started, and is
  decided as Python does it: the folder of a script comes first, for `-m` and `-c`
  the working directory. Tests do not count.
- What is judged is the command that runs, not the text it is made of:
  - A recipe is followed to its final command for each target and each side of
    the Makefile conditions, with the variables that hold there. A variable that
    a condition tests may also be given on the command line; for any other, only
    what the Makefile sets is read. A test compares these commands with what GNU
    Make prints for every target and side. What only Make can answer, such as
    `$(if ...)`, stays unread, and a Makefile line that the check does not know
    is an error, not a guess.
  - A step runs in the shell and the directory that it, its job or its workflow
    sets. Only `sh`, `bash` and `python` are read. A PowerShell step, also the
    default on a Windows runner, counts for nothing. The runners of a job may
    come from a matrix that is written out in it; one that is computed is not
    known. An `if` is not read, so in a job that also runs elsewhere, name the
    shell of a step that is meant for Windows only. GitHub runs the workflows that lie directly in `.github/workflows`
    and a composite action's `action.yml`, so other YAML in these folders is not
    read.
  - The values of a shell array are words, not commands, and so are the lines of a
    here-document. Only a substitution among them runs, and none in a
    here-document with a quoted delimiter. The word behind a redirection is no
    argument of the command.
  - A module is started by name and a file by path. A name may be a registered
    import alias such as `ops.scripts.<stem>`; a file has to exist at its path.
- Every other module needs a reason under `kept_without_entry_point` in
  `ops/script-lifecycle-overrides.json`; what it imports is then covered too. That
  holds for a command run by hand, for a module that Python code starts by name,
  since a list such as `["-m", "ops.scripts.<module>"]` may be run or only
  printed, and for one started behind `env`, in `bash -c` or in the arguments of
  another program. The reason must go when an entry point reaches the module or
  the module is gone. The check does not see when it stops being true for another
  cause, nor whether a command or import that counts is ever reached.
- The `rationale` in the generated policy only names the sources an entry was
  derived from. It is not evidence that anything uses the module.
- `replacement` is required except when `lifecycle` is `public_cli`.
- Runnable script surfaces discovered from pyproject scripts, Make
  `python -m ops.scripts...` calls, or direct fallback markers must resolve to
  an `ops/scripts` file and have a lifecycle policy entry.
- `ops/script-lifecycle-policy.json` and `ops/script-module-surfaces.json` are
  generated by `make sync-derived`; manual lifecycle/replacement decisions
  and reasons for unused modules live in `ops/script-lifecycle-overrides.json`,
  and manual module roles live in `ops/script-module-surface-overrides.json`.
- New operator-facing surfaces should join an existing generator, managed block,
  or declarative spec when possible. Add a standalone static assertion only
  when it protects a structural invariant that is not already owned by
  `make sync-derived`, a focused generator test, or the release workflow order
  guard.
- `removal_ready: true` requires `remove_after`; expired `remove_after` dates fail
  admission.
- Schemas reference `gate_effect_vocabulary` via `$ref` rather than inline enums.

Regression coverage: `tests/test_anti_slop_admission_runtime.py` and
`tests/test_make_target_inventory.py`.

## Retirement rule

Retire or demote a surface when any of the following is true:

- A replacement path has shipped and the old surface duplicates it without
  adding independent evidence.
- The gate effect stayed `advisory` or `none` across three consecutive
  refresh cycles while still requiring operator attention.
- The schema or report never gained a focused test in `tests/` and is not
  referenced by `ops/test-lane-registry.json`, `ops/script-lifecycle-policy.json`,
  or a documented Make entrypoint.

Demoted axes and reports must record a `retirement_condition` field in their
output until removal is safe.

## Related contracts

- Gate vocabulary: `ops/scripts/core/gate_effect_vocabulary.py`
- Script lifecycle intent: `ops/script-lifecycle-policy.json`
- Make target inventory: `make make-target-inventory`,
  `make make-target-inventory-check`, and
  `ops/make-target-inventory-operator.json`
- Lane registry and derived projection alignment: `ops/test-lane-registry.json`
  and `make sync-derived-check`
- Source edit closeout: update the human-owned source or override, run
  `make sync-derived` when tracked projections are affected, then run the
  focused owner test before broad `make test`
- Review scope manifest: `docs/REVIEW_SCOPE.md` is the tracked canonical
  reviewer inventory; `tmp/review-surface-manifest.json` is an intentionally
  ephemeral navigation aid from `make review-surface-manifest` and must not be
  promoted to `ops/reports/`.
