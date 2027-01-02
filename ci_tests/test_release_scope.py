"""Check Due's routing against the shared classifier and gate contracts."""

# gv:test-dependency: .github/workflows/ci.yml
# gv:test-dependency: .github/workflows/widget-store.yml
# gv:test-dependency: release-please-config.json

import json
import unittest
from pathlib import Path

import yaml
from ci_esta.testing.gha_expressions import evaluate_value
from ci_esta.testing.workflow_helpers import find_step, gate_requires, job_admitted
from ci_esta.testing.workflow_policy import (
    assert_no_cancel_immune_jobs,
    assert_no_implicit_success_on_skipped_ancestors,
    assert_pr_triggers_ignore_base_branch,
    assert_release_scope_wiring,
)

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / ".github/workflows"
GATES = {
    "ci.yml": {
        "test-gates": {"package-export", "tests"},
        "validation-gate": {"typecheck", "package-export", "tests", "build"},
    },
    "widget-store.yml": {"comparison-gate": {"compare"}},
}


class ReleaseScopeTests(unittest.TestCase):
    def test_both_planners_classify_the_configured_release_branch(self):
        assert_no_cancel_immune_jobs(WORKFLOWS)
        assert_no_implicit_success_on_skipped_ancestors(WORKFLOWS)
        assert_pr_triggers_ignore_base_branch(WORKFLOWS)
        assert_release_scope_wiring(WORKFLOWS)
        package = json.loads((ROOT / "release-please-config.json").read_text())["packages"]["."]
        branch = f"release-please--branches--main--components--{package['package-name']}"
        self.assertEqual(package["release-type"], "simple")
        for path in GATES:
            planner = yaml.safe_load((WORKFLOWS / path).read_text())["jobs"]["select-tests"]
            release = find_step(planner["steps"], "release")
            self.assertEqual(release["with"], {"profile": "simple", "branch": branch})
            self.assertTrue(job_admitted(release, {"github": {"event_name": "pull_request", "head_ref": branch}}))

    def test_only_verified_metadata_bypasses_planning_and_waives_skips(self):
        github = {"event_name": "pull_request", "event": {"action": "synchronize", "pull_request": {"labels": []}}}
        for path, gates in GATES.items():
            jobs = yaml.safe_load((WORKFLOWS / path).read_text())["jobs"]
            planner = jobs["select-tests"]
            for flag in ("true", "false", ""):
                verified = flag == "true"
                steps = {"release": {"outputs": {"release-only": flag}}}
                if not verified:
                    lanes = dict.fromkeys(("typecheck", "library", "integration", "wheel", "widget_comparison"), True)
                    steps["policy"] = {"outputs": {"profile": "affected", "admitted": json.dumps(lanes)}}
                ctx = {"github": github, "steps": steps}
                for name in ("select", "policy", "evidence"):
                    self.assertEqual(job_admitted(find_step(planner["steps"], name), ctx), not verified, (path, name))
                outputs = {k: evaluate_value(v, ctx) for k, v in planner["outputs"].items()}
                if verified:
                    self.assertFalse(outputs["receipt"])
                for gate, eligible in gates.items():
                    needs = {job: {"result": "success"} for job in jobs[gate]["needs"]}
                    needs["select-tests"]["outputs"] = outputs
                    context = {"needs": needs, "github": github}
                    self.assertTrue(job_admitted(jobs[gate], context))
                    for job in jobs[gate]["needs"]:
                        skipped = verified and job in eligible
                        if job in eligible:
                            self.assertEqual(job_admitted(jobs[job], context), not skipped, (path, job))
                        for result in ("skipped", "failure", "cancelled"):
                            needs[job]["result"] = result
                            self.assertEqual(
                                gate_requires(jobs, job, context, gate=gate),
                                not (skipped and result == "skipped"),
                                (path, gate, job, flag, result),
                            )
                        needs[job]["result"] = "success"
