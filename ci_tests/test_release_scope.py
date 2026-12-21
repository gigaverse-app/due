"""Verify Release Please simple-profile scope classification and native validation-gate waivers."""
# Reads workflow definitions and Release Please configuration directly.
# gv:test-dependency: .github/workflows/ci.yml
# gv:test-dependency: .github/workflows/widget-store.yml
# gv:test-dependency: .github/workflows/release.yaml
# gv:test-dependency: .github/workflows/package.yml
# gv:test-dependency: release-please-config.json

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import yaml
from ci_esta.resources import source_root
from ci_esta.testing.workflow_policy import (
    assert_no_cancel_immune_jobs,
    assert_no_implicit_success_on_skipped_ancestors,
    assert_pr_triggers_ignore_base_branch,
    assert_release_scope_wiring,
)

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / ".github/workflows"
EXPECTED_CI_ESTA_SHA = "86e758f844aca4e59820647fc6dda106f7b3dd53"
EXPECTED_RELEASE_BRANCH = "release-please--branches--main--components--django-due"
EXPECTED_OVERRIDE_LABELS = ("test:full", "test:deep", "test:affected-deep", "test:affected_deep")
REPO_OWNER = "gigaverse-app"
REPO_NAME = "due"
REPO_FULL_NAME = f"{REPO_OWNER}/{REPO_NAME}"
REPO_ID = 123456
PR_NUMBER = 232

PR_232_BASE_MANIFEST = '{".":"0.15.0"}\n'
PR_232_HEAD_MANIFEST = '{".":"1.0.0"}\n'
PR_232_BASE_CHANGELOG = (
    "# Changelog\n\n## [0.15.0](https://github.com/gigaverse-app/due/compare/v0.14.3...v0.15.0) (2026-12-04)\n"
)
PR_232_HEAD_CHANGELOG = (
    "# Changelog\n\n"
    "## [1.0.0](https://github.com/gigaverse-app/due/compare/v0.15.0...v1.0.0) (2026-12-04)\n\n\n"
    "### Features\n\n"
    "* **testing:** adopt pytest-obligation 1.x ([#229](https://github.com/gigaverse-app/due/issues/229))\n\n"
    "## [0.15.0](https://github.com/gigaverse-app/due/compare/v0.14.3...v0.15.0) (2026-12-04)\n"
)


def _git(repo: Path, *args: str) -> str:
    return subprocess.check_output(["git", *args], cwd=repo, text=True).strip()


def _make_pr_merge_repo(
    repo: Path,
    *,
    head_manifest: str = PR_232_HEAD_MANIFEST,
    head_changelog: str = PR_232_HEAD_CHANGELOG,
    extra_file: tuple[str, str] | None = None,
) -> tuple[str, str, str]:
    """Build a real Git repo with an exact two-parent PR merge commit [merge, base, pr_head]."""
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "ci@example.invalid")
    _git(repo, "config", "user.name", "CI release-scope test")
    (repo / ".release-please-manifest.json").write_text(PR_232_BASE_MANIFEST, encoding="utf-8", newline="\n")
    (repo / "CHANGELOG.md").write_text(PR_232_BASE_CHANGELOG, encoding="utf-8", newline="\n")
    (repo / "package/src/due").mkdir(parents=True, exist_ok=True)
    (repo / "package/src/due/__init__.py").write_text('"""Due package."""\n', encoding="utf-8", newline="\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "base")
    base_sha = _git(repo, "rev-parse", "HEAD")

    _git(repo, "checkout", "-qb", "pr-head")
    (repo / ".release-please-manifest.json").write_text(head_manifest, encoding="utf-8", newline="\n")
    (repo / "CHANGELOG.md").write_text(head_changelog, encoding="utf-8", newline="\n")
    if extra_file is not None:
        rel_path, content = extra_file
        target = repo / rel_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8", newline="\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "pr change")
    pr_head_sha = _git(repo, "rev-parse", "HEAD")

    _git(repo, "checkout", "-q", "main")
    _git(repo, "merge", "-q", "--no-ff", "--no-commit", "pr-head")
    _git(repo, "commit", "-qm", f"Merge {pr_head_sha} into {base_sha}")
    merge_sha = _git(repo, "rev-parse", "HEAD")
    return base_sha, pr_head_sha, merge_sha


def _build_pr_fixtures(
    base_sha: str,
    pr_head_sha: str,
    merge_sha: str,
    *,
    event_name: str = "pull_request",
    head_ref: str = EXPECTED_RELEASE_BRANCH,
    base_ref: str = "main",
    head_repo: str = REPO_FULL_NAME,
    head_repo_id: int = REPO_ID,
    payload_labels: tuple[str, ...] = ("autorelease: pending",),
    live_labels: tuple[str, ...] | None = None,
    event_label: str | None = None,
    branch_tip_sha: str | None = None,
    api_error: str | None = None,
) -> tuple[dict[str, object], dict[str, object]]:
    effective_live_labels = payload_labels if live_labels is None else live_labels
    pr_payload: dict[str, object] = {
        "number": PR_NUMBER,
        "state": "open",
        "merged": False,
        "mergeable": True,
        "merge_commit_sha": merge_sha,
        "base": {
            "ref": base_ref,
            "sha": base_sha,
            "repo": {"id": REPO_ID, "full_name": REPO_FULL_NAME, "default_branch": "main"},
        },
        "head": {
            "ref": head_ref,
            "sha": pr_head_sha,
            "repo": {"id": head_repo_id, "full_name": head_repo},
        },
        "labels": [{"name": name} for name in payload_labels],
    }
    payload: dict[str, object] = {
        "pull_request": pr_payload,
        "repository": {"default_branch": "main"},
    }
    if event_label is not None:
        payload["label"] = {"name": event_label}
    context: dict[str, object] = {
        "eventName": event_name,
        "ref": f"refs/pull/{PR_NUMBER}/merge",
        "sha": merge_sha,
        "repo": {"owner": REPO_OWNER, "repo": REPO_NAME},
        "payload": payload,
    }
    live_pr = {**pr_payload, "labels": [{"name": name} for name in effective_live_labels]}
    live: dict[str, object] = {
        "pull": live_pr,
        "branch": {"commit": {"sha": branch_tip_sha or base_sha}},
        "apiError": api_error,
    }
    return context, live


def _run_release_scope_action(
    repo: Path,
    *,
    profile: str,
    branch: str,
    override_labels: str,
    override_label_prefixes: str,
    sha: str,
    attempt: str,
    context: dict[str, object],
    live: dict[str, object],
) -> dict[str, str]:
    """Execute the real actions/release-scope composite script against a local Git checkout."""
    action_dir = source_root() / "actions/release-scope"
    action_doc = yaml.safe_load((action_dir / "action.yml").read_text(encoding="utf-8"))
    step_script = action_doc["runs"]["steps"][0]["with"]["script"]
    harness = r"""
const live = JSON.parse(process.env.LIVE_FIXTURE);
const context = JSON.parse(process.env.CONTEXT_FIXTURE);
const outputs = {};
const core = {
  info: () => {},
  warning: () => {},
  setOutput: (k, v) => { outputs[k] = String(v); },
};
const github = {
  rest: {
    pulls: {
      get: async () => {
        if (live.apiError === 'pulls.get') throw new Error('simulated pulls.get 500');
        return { data: live.pull };
      },
    },
    repos: {
      getBranch: async () => {
        if (live.apiError === 'repos.getBranch') throw new Error('simulated getBranch 500');
        return { data: live.branch };
      },
    },
  },
};
const AsyncFunction = Object.getPrototypeOf(async function(){}).constructor;
new AsyncFunction('github', 'context', 'core', 'require', 'process', process.env.ACTION_SCRIPT)(
  github, context, core, require, process
).then(() => {
  console.log(JSON.stringify(outputs));
}).catch((err) => {
  console.error(err);
  process.exit(1);
});
"""
    python_dir = str(Path(sys.executable).parent)
    env = {
        **os.environ,
        "PATH": python_dir + os.pathsep + os.environ.get("PATH", ""),
        "GITHUB_ACTION_PATH": str(action_dir),
        "GITHUB_RUN_ATTEMPT": attempt,
        "RELEASE_SCOPE_PROFILE": profile,
        "RELEASE_SCOPE_BRANCH": branch,
        "RELEASE_SCOPE_SHA": sha,
        "RELEASE_SCOPE_OVERRIDE_LABELS": override_labels,
        "RELEASE_SCOPE_OVERRIDE_LABEL_PREFIXES": override_label_prefixes,
        "CONTEXT_FIXTURE": json.dumps(context),
        "LIVE_FIXTURE": json.dumps(live),
        "ACTION_SCRIPT": step_script,
    }
    completed = subprocess.run(
        ["node", "-e", harness],
        cwd=repo,
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    return json.loads(completed.stdout)


def _run_validation_gate_action(
    needs: dict[str, dict[str, str]],
    *,
    summary_path: Path,
    required: str = "",
    planner: str = "select-tests",
    lanes: str = "{}",
    lane_jobs: str = "{}",
    release_job: str = "",
    release_only: str = "false",
    release_waive: str = "[]",
) -> dict[str, object]:
    """Execute the real actions/validation-gate composite script."""
    action_dir = source_root() / "actions/validation-gate"
    action_doc = yaml.safe_load((action_dir / "action.yml").read_text(encoding="utf-8"))
    step_script = action_doc["runs"]["steps"][0]["with"]["script"]
    harness = r"""
const calls = { failed: [], info: [], outputs: {} };
const core = {
  setFailed: (msg) => calls.failed.push(msg),
  info: (msg) => calls.info.push(msg),
  setOutput: (k, v) => { calls.outputs[k] = String(v); },
};
const AsyncFunction = Object.getPrototypeOf(async function(){}).constructor;
new AsyncFunction('core', 'require', 'process', process.env.ACTION_SCRIPT)(core, require, process)
  .then(() => console.log(JSON.stringify(calls)))
  .catch((err) => { console.error(err); process.exit(1); });
"""
    env = {
        **os.environ,
        "GITHUB_ACTION_PATH": str(action_dir),
        "GITHUB_STEP_SUMMARY": str(summary_path),
        "ACTION_SCRIPT": step_script,
        "VALIDATION_NEEDS": json.dumps(needs),
        "VALIDATION_REQUIRED": required,
        "VALIDATION_PLANNER": planner,
        "VALIDATION_LANES": lanes,
        "VALIDATION_LANE_JOBS": lane_jobs,
        "VALIDATION_RELEASE_JOB": release_job,
        "VALIDATION_RELEASE_ONLY": release_only,
        "VALIDATION_RELEASE_WAIVE": release_waive,
    }
    completed = subprocess.run(
        ["node", "-e", harness],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    result = json.loads(completed.stdout)
    result["summary"] = summary_path.read_text(encoding="utf-8") if summary_path.exists() else ""
    return result


class ReleaseScopeContractTests(unittest.TestCase):
    @staticmethod
    def _workflow(name: str) -> dict[str, object]:
        return yaml.safe_load((WORKFLOWS / name).read_text(encoding="utf-8"))

    def test_workflow_policy_invariants_hold_across_all_workflows(self) -> None:
        """INVARIANT: Every workflow satisfies release-scope wiring, skipped-ancestor, cancellation, and stacked-PR rules."""
        assert_release_scope_wiring(WORKFLOWS)
        assert_no_implicit_success_on_skipped_ancestors(WORKFLOWS)
        assert_no_cancel_immune_jobs(WORKFLOWS)
        assert_pr_triggers_ignore_base_branch(WORKFLOWS)

    def test_release_scope_and_gate_pins_match_release_please_config(self) -> None:
        """INVARIANT: Workflows pin CI-esta to the exact reviewed SHA and configure simple profile + actual branch + overrides."""
        rp_config = json.loads((ROOT / "release-please-config.json").read_text(encoding="utf-8"))
        root_pkg = rp_config["packages"]["."]
        self.assertEqual(root_pkg["release-type"], "simple")
        expected_branch = f"release-please--branches--main--components--{root_pkg['package-name']}"
        self.assertEqual(expected_branch, EXPECTED_RELEASE_BRANCH)

        for workflow_name in ("ci.yml", "widget-store.yml"):
            doc = self._workflow(workflow_name)
            select_steps = doc["jobs"]["select-tests"]["steps"]
            release_step = next(step for step in select_steps if step.get("id") == "release")
            self.assertEqual(
                release_step["uses"],
                f"gigaverse-app/ci-esta/actions/release-scope@{EXPECTED_CI_ESTA_SHA}",
            )
            self.assertEqual(release_step["with"]["profile"], "simple")
            self.assertEqual(release_step["with"]["branch"], EXPECTED_RELEASE_BRANCH)
            configured_overrides = [
                line.strip() for line in release_step["with"].get("override-labels", "").splitlines() if line.strip()
            ]
            self.assertEqual(tuple(configured_overrides), EXPECTED_OVERRIDE_LABELS)
            # Only pull_request on the exact release branch invokes release-scope; push/schedule/dispatch stay unaffected.
            self.assertIn("github.event_name == 'pull_request'", release_step["if"])
            self.assertIn(EXPECTED_RELEASE_BRANCH, release_step["if"])

            for job_id, job in doc["jobs"].items():
                for step in job.get("steps", []):
                    uses = step.get("uses", "")
                    if uses.startswith("gigaverse-app/ci-esta/actions/"):
                        self.assertTrue(
                            uses.endswith(f"@{EXPECTED_CI_ESTA_SHA}"),
                            f"{workflow_name}:{job_id} uses unpinned CI-esta action {uses}",
                        )

        # Preserve publish/tag main-CI integrity workflows and existing third-party hashes untouched.
        for untouched in ("release.yaml", "package.yml"):
            text = (WORKFLOWS / untouched).read_text(encoding="utf-8")
            self.assertNotIn("release-scope", text)
            self.assertIn(
                "actions/workflows/ci.yml/runs?branch=main&event=push&status=success&head_sha=$source_sha", text
            )

        widget_text = (WORKFLOWS / "widget-store.yml").read_text(encoding="utf-8")
        self.assertIn("ref: ddaf50e71fa8e19364d9c70b5d87a9c8203af152", widget_text)
        self.assertIn("ref: af25fdccb7b180a0832ca17e382ad4b395e00410", widget_text)

    def test_pr_232_replay_verifies_release_scope_and_passes_all_native_waiver_gates(self) -> None:
        """INVARIANT (I1, I2): Strict PR #232 simple transition verifies release-only='true' and waives only listed skipped jobs."""
        ci_doc = self._workflow("ci.yml")
        widget_doc = self._workflow("widget-store.yml")
        release_inputs = next(
            step["with"] for step in ci_doc["jobs"]["select-tests"]["steps"] if step.get("id") == "release"
        )
        test_gate_with = next(
            step["with"] for step in ci_doc["jobs"]["test-gates"]["steps"] if step.get("id") == "gate"
        )
        val_gate_with = next(
            step["with"] for step in ci_doc["jobs"]["validation-gate"]["steps"] if step.get("id") == "gate"
        )
        cmp_gate_with = next(
            step["with"] for step in widget_doc["jobs"]["comparison-gate"]["steps"] if step.get("id") == "gate"
        )

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            base_sha, pr_head_sha, merge_sha = _make_pr_merge_repo(root / "repo")
            context, live = _build_pr_fixtures(base_sha, pr_head_sha, merge_sha)

            scope_outputs = _run_release_scope_action(
                root / "repo",
                profile=release_inputs["profile"],
                branch=release_inputs["branch"],
                override_labels=release_inputs.get("override-labels", ""),
                override_label_prefixes=release_inputs.get("override-label-prefixes", ""),
                sha=merge_sha,
                attempt="1",
                context=context,
                live=live,
            )
            self.assertEqual(scope_outputs, {"release-only": "true", "version": "1.0.0"})

            # 1. ci.yml test-gates waives skipped package-export and tests.
            test_gate = _run_validation_gate_action(
                {
                    "select-tests": {"result": "success"},
                    "package-export": {"result": "skipped"},
                    "tests": {"result": "skipped"},
                },
                summary_path=root / "test-gates-summary.md",
                required='{"select-tests":true,"package-export":true,"tests":true}',
                release_job=test_gate_with["release-job"],
                release_only=scope_outputs["release-only"],
                release_waive=test_gate_with["release-waive"],
            )
            self.assertEqual(test_gate["failed"], [])
            self.assertEqual(test_gate["outputs"], {"release-only": "true"})
            self.assertIn("- Waived skipped jobs: `package-export`, `tests`", test_gate["summary"])

            # 2. ci.yml validation-gate waives skipped typecheck and build while keeping ci-contracts, lint, test-gates mandatory.
            val_gate = _run_validation_gate_action(
                {
                    "ci-contracts": {"result": "success"},
                    "select-tests": {"result": "success"},
                    "lint": {"result": "success"},
                    "typecheck": {"result": "skipped"},
                    "test-gates": {"result": "success"},
                    "build": {"result": "skipped"},
                },
                summary_path=root / "validation-gate-summary.md",
                planner="select-tests",
                lanes="{}",
                lane_jobs=val_gate_with["lane-jobs"],
                release_job=val_gate_with["release-job"],
                release_only=scope_outputs["release-only"],
                release_waive=val_gate_with["release-waive"],
            )
            self.assertEqual(val_gate["failed"], [])
            self.assertEqual(val_gate["outputs"], {"release-only": "true"})
            self.assertIn("- Waived skipped jobs: `build`, `typecheck`", val_gate["summary"])
            self.assertIn("do not prove test or scan execution", val_gate["summary"])

            # 3. widget-store.yml comparison-gate waives skipped compare.
            cmp_gate = _run_validation_gate_action(
                {
                    "select-tests": {"result": "success"},
                    "compare": {"result": "skipped"},
                },
                summary_path=root / "comparison-gate-summary.md",
                required='{"select-tests":true,"compare":true}',
                release_job=cmp_gate_with["release-job"],
                release_only=scope_outputs["release-only"],
                release_waive=cmp_gate_with["release-waive"],
            )
            self.assertEqual(cmp_gate["failed"], [])
            self.assertEqual(cmp_gate["outputs"], {"release-only": "true"})
            self.assertIn("- Waived skipped jobs: `compare`", cmp_gate["summary"])

    def test_ordinary_source_changes_and_fail_closed_controls_block_release_waiver(self) -> None:
        """INVARIANT (I1, I2): Ordinary source edits, override labels, reruns, forks, stale bases, and API errors never waive."""
        ci_doc = self._workflow("ci.yml")
        release_inputs = next(
            step["with"] for step in ci_doc["jobs"]["select-tests"]["steps"] if step.get("id") == "release"
        )
        val_gate_with = next(
            step["with"] for step in ci_doc["jobs"]["validation-gate"]["steps"] if step.get("id") == "gate"
        )

        controls = (
            (
                "extra-source-edit-on-release-branch",
                {"extra_file": ("package/src/due/__init__.py", "# edit\n")},
                {},
                "1",
            ),
            (
                "ordinary-feature-branch-source-pr",
                {
                    "head_manifest": PR_232_BASE_MANIFEST,
                    "head_changelog": PR_232_BASE_CHANGELOG,
                    "extra_file": ("package/src/due/__init__.py", "# edit\n"),
                },
                {"head_ref": "feat/ordinary-change"},
                "1",
            ),
            ("override-label-test-full", {}, {"payload_labels": ("autorelease: pending", "test:full")}, "1"),
            ("override-label-test-deep", {}, {"live_labels": ("autorelease: pending", "test:deep")}, "1"),
            ("override-label-event-affected-deep", {}, {"event_label": "test:affected-deep"}, "1"),
            ("override-label-test-affected-underscore", {}, {"payload_labels": ("test:affected_deep",)}, "1"),
            ("override-label-custom-test-prefix", {}, {"live_labels": ("test:smoke",)}, "1"),
            ("rerun-attempt-2", {}, {}, "2"),
            ("non-pr-push-event", {}, {"event_name": "push"}, "1"),
            ("fork-pr", {}, {"head_repo": "fork/due", "head_repo_id": 999999}, "1"),
            ("non-default-base-branch", {}, {"base_ref": "release-1.x"}, "1"),
            ("stale-default-branch-tip", {}, {"branch_tip_sha": "f" * 40}, "1"),
            ("github-api-failure", {}, {"api_error": "pulls.get"}, "1"),
        )

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for name, repo_kwargs, fixture_kwargs, attempt in controls:
                with self.subTest(control=name):
                    repo_dir = root / name
                    base_sha, pr_head_sha, merge_sha = _make_pr_merge_repo(repo_dir, **repo_kwargs)
                    context, live = _build_pr_fixtures(base_sha, pr_head_sha, merge_sha, **fixture_kwargs)
                    scope_outputs = _run_release_scope_action(
                        repo_dir,
                        profile=release_inputs["profile"],
                        branch=release_inputs["branch"],
                        override_labels=release_inputs.get("override-labels", ""),
                        override_label_prefixes=release_inputs.get("override-label-prefixes", ""),
                        sha=merge_sha,
                        attempt=attempt,
                        context=context,
                        live=live,
                    )
                    self.assertEqual(scope_outputs, {"release-only": "false", "version": ""})

                    # Feeding release-only='false' into validation-gate fails closed if required lanes were skipped.
                    gate = _run_validation_gate_action(
                        {
                            "ci-contracts": {"result": "success"},
                            "select-tests": {"result": "success"},
                            "lint": {"result": "success"},
                            "typecheck": {"result": "skipped"},
                            "test-gates": {"result": "success"},
                            "build": {"result": "skipped"},
                        },
                        summary_path=root / f"{name}-summary.md",
                        planner="select-tests",
                        lanes="{}",
                        lane_jobs=val_gate_with["lane-jobs"],
                        release_job=val_gate_with["release-job"],
                        release_only=scope_outputs["release-only"],
                        release_waive=val_gate_with["release-waive"],
                    )
                    self.assertEqual(gate["outputs"], {"release-only": "false"})
                    self.assertEqual(len(gate["failed"]), 1)
                    self.assertIn("build was skipped but is required", gate["failed"][0])
                    self.assertIn("typecheck was skipped but is required", gate["failed"][0])

    def test_validation_gates_never_waive_unlisted_or_failed_prerequisites(self) -> None:
        """INVARIANT (I2): Even with release-only='true', failed/cancelled waived jobs and skipped mandatory jobs fail closed."""
        ci_doc = self._workflow("ci.yml")
        val_gate_with = next(
            step["with"] for step in ci_doc["jobs"]["validation-gate"]["steps"] if step.get("id") == "gate"
        )
        test_gate_with = next(
            step["with"] for step in ci_doc["jobs"]["test-gates"]["steps"] if step.get("id") == "gate"
        )

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for label, needs, expected in (
                (
                    "mandatory-lint-skipped",
                    {
                        "ci-contracts": {"result": "success"},
                        "select-tests": {"result": "success"},
                        "lint": {"result": "skipped"},
                        "typecheck": {"result": "skipped"},
                        "test-gates": {"result": "success"},
                        "build": {"result": "skipped"},
                    },
                    "lint was skipped but is required",
                ),
                (
                    "mandatory-ci-contracts-failed",
                    {
                        "ci-contracts": {"result": "failure"},
                        "select-tests": {"result": "success"},
                        "lint": {"result": "success"},
                        "typecheck": {"result": "skipped"},
                        "test-gates": {"result": "success"},
                        "build": {"result": "skipped"},
                    },
                    "ci-contracts failed",
                ),
                (
                    "waived-build-failed",
                    {
                        "ci-contracts": {"result": "success"},
                        "select-tests": {"result": "success"},
                        "lint": {"result": "success"},
                        "typecheck": {"result": "skipped"},
                        "test-gates": {"result": "success"},
                        "build": {"result": "failure"},
                    },
                    "build failed",
                ),
                (
                    "classifier-failed",
                    {
                        "ci-contracts": {"result": "success"},
                        "select-tests": {"result": "failure"},
                        "lint": {"result": "success"},
                        "typecheck": {"result": "skipped"},
                        "test-gates": {"result": "success"},
                        "build": {"result": "skipped"},
                    },
                    "select-tests failed",
                ),
            ):
                with self.subTest(case=label):
                    gate = _run_validation_gate_action(
                        needs,
                        summary_path=root / f"{label}.md",
                        planner="select-tests",
                        lanes="{}",
                        lane_jobs=val_gate_with["lane-jobs"],
                        release_job=val_gate_with["release-job"],
                        release_only="true",
                        release_waive=val_gate_with["release-waive"],
                    )
                    self.assertEqual(gate["outputs"], {"release-only": "false"})
                    self.assertEqual(len(gate["failed"]), 1)
                    self.assertIn(expected, gate["failed"][0])

            # Waived test job cancelled in test-gates still fails closed.
            cancelled_tests = _run_validation_gate_action(
                {
                    "select-tests": {"result": "success"},
                    "package-export": {"result": "skipped"},
                    "tests": {"result": "cancelled"},
                },
                summary_path=root / "cancelled-tests.md",
                required='{"select-tests":true,"package-export":true,"tests":true}',
                release_job=test_gate_with["release-job"],
                release_only="true",
                release_waive=test_gate_with["release-waive"],
            )
            self.assertEqual(cancelled_tests["outputs"], {"release-only": "false"})
            self.assertEqual(len(cancelled_tests["failed"]), 1)
            self.assertIn("tests was cancelled", cancelled_tests["failed"][0])

            # widget-store.yml comparison-gate never waives failed/cancelled compare or failed select-tests.
            widget_doc = self._workflow("widget-store.yml")
            cmp_gate_with = next(
                step["with"] for step in widget_doc["jobs"]["comparison-gate"]["steps"] if step.get("id") == "gate"
            )
            for label, needs, expected in (
                (
                    "compare-failed",
                    {"select-tests": {"result": "success"}, "compare": {"result": "failure"}},
                    "compare failed",
                ),
                (
                    "widget-planner-failed",
                    {"select-tests": {"result": "failure"}, "compare": {"result": "skipped"}},
                    "select-tests failed",
                ),
            ):
                with self.subTest(case=label):
                    cmp_gate = _run_validation_gate_action(
                        needs,
                        summary_path=root / f"{label}.md",
                        required='{"select-tests":true,"compare":true}',
                        release_job=cmp_gate_with["release-job"],
                        release_only="true",
                        release_waive=cmp_gate_with["release-waive"],
                    )
                    self.assertEqual(cmp_gate["outputs"], {"release-only": "false"})
                    self.assertEqual(len(cmp_gate["failed"]), 1)
                    self.assertIn(expected, cmp_gate["failed"][0])

    def test_ordinary_docs_only_skips_pass_without_activating_release_waiver(self) -> None:
        """INVARIANT (I2): Normal non-release lane skips pass with release-only='false' and no waiver summary."""
        ci_doc = self._workflow("ci.yml")
        widget_doc = self._workflow("widget-store.yml")
        test_gate_with = next(
            step["with"] for step in ci_doc["jobs"]["test-gates"]["steps"] if step.get("id") == "gate"
        )
        val_gate_with = next(
            step["with"] for step in ci_doc["jobs"]["validation-gate"]["steps"] if step.get("id") == "gate"
        )
        cmp_gate_with = next(
            step["with"] for step in widget_doc["jobs"]["comparison-gate"]["steps"] if step.get("id") == "gate"
        )

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            val_gate = _run_validation_gate_action(
                {
                    "ci-contracts": {"result": "success"},
                    "select-tests": {"result": "success"},
                    "lint": {"result": "success"},
                    "typecheck": {"result": "skipped"},
                    "test-gates": {"result": "success"},
                    "build": {"result": "skipped"},
                },
                summary_path=root / "docs-val.md",
                planner="select-tests",
                lanes='{"typecheck":false,"wheel":false}',
                lane_jobs=val_gate_with["lane-jobs"],
                release_job=val_gate_with["release-job"],
                release_only="false",
                release_waive=val_gate_with["release-waive"],
            )
            self.assertEqual(val_gate["failed"], [])
            self.assertEqual(val_gate["outputs"], {"release-only": "false"})
            self.assertEqual(val_gate["summary"], "")

            test_gate = _run_validation_gate_action(
                {
                    "select-tests": {"result": "success"},
                    "package-export": {"result": "skipped"},
                    "tests": {"result": "skipped"},
                },
                summary_path=root / "docs-test.md",
                required='{"select-tests":true,"package-export":false,"tests":false}',
                release_job=test_gate_with["release-job"],
                release_only="false",
                release_waive=test_gate_with["release-waive"],
            )
            self.assertEqual(test_gate["failed"], [])
            self.assertEqual(test_gate["outputs"], {"release-only": "false"})
            self.assertEqual(test_gate["summary"], "")

            cmp_gate = _run_validation_gate_action(
                {
                    "select-tests": {"result": "success"},
                    "compare": {"result": "skipped"},
                },
                summary_path=root / "docs-cmp.md",
                required='{"select-tests":true,"compare":false}',
                release_job=cmp_gate_with["release-job"],
                release_only="false",
                release_waive=cmp_gate_with["release-waive"],
            )
            self.assertEqual(cmp_gate["failed"], [])
            self.assertEqual(cmp_gate["outputs"], {"release-only": "false"})
            self.assertEqual(cmp_gate["summary"], "")


if __name__ == "__main__":
    unittest.main()
