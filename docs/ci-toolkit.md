# CI selection, caching and critical paths

This repository uses pytest-selective to decide which complete validation lanes
are affected. Routing regressions follow their declared execution inputs;
metadata checks always run. An aggregate
`Validation gate` checks every prerequisite directly—including `package-export`
and `tests` alongside `test-gates`—and accepts a skipped runtime lane only when
the planner explicitly returned boolean `false` for its inputs (either because
the lane was unaffected or because `resolve-lane-evidence` proved matching
per-lane receipts from `.github/ci-lanes.json`).

The completed-run CI-esta observer (`observe-ci.yml`) tracks both `requested`
and `completed` events under a shared per-branch concurrency group, posting the
live PR sticky for `CI` (`Validation gate`) and keeping `Widget Store comparison`
reports in its job summary and artifacts. Its separate job cannot delay
validation. The report distinguishes execution time from delays after
prerequisites; those delays are not all runner queue time.

Database and broker tests in `ci.yml` start runner-local native PostgreSQL 17
(`setup-native-postgres@v1`) and native Redis instead of Docker service
containers, measure runner CPU via `measure-runner-cpu@v1`, and re-run
previously failed test files first on pull requests via
`resolve-previous-failures@v1` before executing the complete conformance suites.
CI workflow/action linting uses `collect-ci-changes@v1` and `lint-ci-code@v1`,
and `.github/workflows/weekly-checkpoint.yml` dispatches complete weekly
validation checkpoints.

Ordinary environment setup uses the shared exact `.venv` cache. The key includes
Python, platform, workspace manifests and install groups. Restores are checked
and followed by locked synchronization; unusable environments are rebuilt.
Specialized upstream application setup remains in its owning lane. Cache and
selection results are separate measurements, not interchangeable savings.

First-attempt PR pushes supersede earlier work on that PR. Main, manual runs and
explicit reruns retain independent concurrency groups. The selector owns the
`full: auto` policy: ordinary PRs and main pushes are selective; manual runs,
reruns and `test:full` run complete lanes. Set `full: 'true'` to force a checkpoint
or `full: 'false'` for a deliberate selective experiment. Required conformance validators and
package-only compatibility checks remain attached to their lanes.

The unconditional CI job runs `ci-esta check-workflow` against this workflow and
lane configuration, so renamed lanes or omitted metadata prerequisites cannot
silently change what the aggregate gate means.

For adoption in another repository, follow CI-esta's
[staged checklist](https://github.com/gigaverse-app/ci-esta/blob/main/docs/tutorials/adoption-checklist.md),
[optimization guide](https://github.com/gigaverse-app/ci-esta/blob/main/docs/ci-optimization.md),
[cache tutorial](https://github.com/gigaverse-app/ci-esta/blob/main/docs/environment-cache.md),
[selected-gate contract](https://github.com/gigaverse-app/ci-esta/blob/main/docs/selected-gates.md)
and [critical-path guide](https://github.com/gigaverse-app/ci-esta/blob/main/docs/critical-path.md).
Compare matched successful runs, record cold/warm cache states, and retain raw
run identities before making a numerical performance claim.


## Learn from the tests that ran

The primary test lane retains JUnit and per-file timing hints using CI-esta's
shared `learn-test-timings` action. Artifacts are separate for each dependency,
Python or OS variant. Due records the integration suite; obligation records its
framework-free core matrix. Existing conformance and coverage checks remain.

Download a successful artifact and use `ci-esta-pytest plan --durations
.ci-test-durations.json --test-root tests --shards 4 --exact-files --output-dir
splits`, substituting this project's actual test roots. Unknown files remain in
the plan. These hints affect scheduling only and cannot grant a passing result.
Follow the [timing feedback tutorial](https://github.com/gigaverse-app/ci-esta/blob/main/docs/learned-test-timings.md)
for execution, empty shards and per-service isolation. Compare the existing
parallel strategy before adding hosted runners.


## Keep collection policy explicit

The selector now fingerprints every committed pytest configuration, including
nested package and demo configurations. The real-Git routing regressions prove
that changed or newly added collection policy forces every lane. Review those
settings before refreshing the fingerprints; a fallback is a reason to inspect
the policy, not to remove the guard.

## Report impact and avoid label-only reruns

The observer uses CI-esta's impact-first report: execution/selection evidence is
visible before timing diagnostics, and the Gantt stays collapsed. Historical
benchmark pairs can be declared with exact run/attempt/head references through
`impact-comparisons-json`; CI-esta obtains their durations from GitHub. Follow the
[measured-impact recipe](https://github.com/gigaverse-app/ci-esta/blob/main/docs/measured-impact.md).
Never turn the fraction of files or lanes skipped into a measured time saving.

Ordinary label edits no longer launch the CI validation workflows. Add `test:full`
before the next code update to force full validation, or use an explicit rerun
or manual dispatch for immediate full execution. Source updates, main pushes,
manual checkpoints and all required gates retain their existing coverage.
The Python graph remains owned by pytest-selective; Bun reporting requires no
Python selector and does not belong in this repository's runtime.
