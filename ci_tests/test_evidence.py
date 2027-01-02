"""Exercise the deployed evidence adapter: only literal successful proof skips work."""
# Reads the evidence step of the workflow and the per-lane input inventory.
# gv:test-dependency: .github/workflows/ci.yml
# gv:test-dependency: .github/ci-lanes.json
# gv:test-dependency: .github/test-lanes.json

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import yaml
from ci_esta.resources import source_root

ROOT = Path(__file__).resolve().parents[1]
SELECTION_KEYS = ("library", "integration", "typecheck", "wheel")


class EvidenceMatrixTests(unittest.TestCase):
    def evidence_step(self):
        workflow = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text())
        return workflow, next(
            step for step in workflow["jobs"]["select-tests"]["steps"] if step.get("id") == "evidence"
        )

    def scope_outputs(self, lanes, outcome, plan):
        _, step = self.evidence_step()
        self.assertIn("ci-esta/actions/resolve-lane-evidence@", step["uses"])
        self.assertEqual(step["with"]["selection"], "${{ steps.policy.outputs.admitted }}")
        self.assertEqual(step["with"]["selection-outcome"], "${{ steps.select.outcome }}")
        self.assertEqual(step["with"]["lanes-config"], ".github/ci-lanes.json")
        self.assertEqual(str(step["with"]["reuse-after-merge"]).lower(), "true")
        action = source_root() / "actions/resolve-lane-evidence"
        deployed = yaml.safe_load((action / "action.yml").read_text())["runs"]["steps"][0]["with"]["script"]
        script = """
const outputs = {};
const core = {setOutput: (key, value) => outputs[key] = value};
const AsyncFunction = Object.getPrototypeOf(async function(){}).constructor;
new AsyncFunction('core','require','process',process.env.ACTION_SCRIPT)(core,require,process)
.then(() => console.log(JSON.stringify(outputs))).catch(error => { console.error(error); process.exit(1); });
"""
        with tempfile.TemporaryDirectory() as directory:
            if plan is not None:
                (Path(directory) / step["with"]["selection-report"]).write_text(
                    plan if isinstance(plan, str) else json.dumps(plan), encoding="utf-8"
                )
            result = subprocess.run(
                ["node", "-e", script],
                cwd=directory,
                env={
                    **os.environ,
                    "SELECTION": lanes,
                    "SELECTION_OUTCOME": outcome,
                    "SELECTION_KEYS": step["with"]["selection-keys"],
                    "SELECTION_REPORT": str(Path(directory) / step["with"]["selection-report"]),
                    "EVIDENCE_LANES": step["with"]["lanes"],
                    "LANE_KEYS": step["with"]["lane-keys"],
                    "PLANNED_LANES": lanes,
                    "EVIDENCE_LANES_CONFIG": step["with"]["lanes-config"],
                    "GITHUB_ACTION_PATH": str(action),
                    "ALLOW_REUSE": "false",
                    "ACTION_SCRIPT": deployed,
                },
                capture_output=True,
                text=True,
                check=True,
            )
        outputs = json.loads(result.stdout)
        self.assertEqual(outputs["receipt"], "")
        return {**json.loads(outputs["selection"]), **outputs}

    def test_fallback_or_unverifiable_plans_cannot_reuse_or_issue_receipts(self):
        lanes = dict.fromkeys(SELECTION_KEYS, True)
        normal = {"lanes": lanes, "reason": "global CI/dependency input"}
        for plan, reusable in (
            (normal, True),
            ({**normal, "reason": "full-suite fallback: missing history"}, False),
            ({**normal, "reason": "explicit full-suite checkpoint"}, False),
            ({**normal, "reason": ""}, False),
            ({"lanes": lanes}, False),
            ({**normal, "lanes": {**lanes, "library": False}}, False),
            (None, False),
            ("broken JSON", False),
        ):
            with self.subTest(plan=plan):
                outputs = self.scope_outputs(json.dumps(lanes), "success", plan)
                self.assertEqual(outputs["reusable"], reusable)
        for raw in ("{}", "null", '{"library":"true","integration":true,"typecheck":true,"wheel":true}'):
            with self.subTest(raw=raw):
                self.assertFalse(self.scope_outputs(raw, "success", normal)["reusable"])

    def test_execution_scope_distinguishes_partial_validation_from_full_fallback(self):
        all_true = dict.fromkeys(SELECTION_KEYS, True)
        all_false = dict.fromkeys(SELECTION_KEYS, False)
        for lanes, outcome, expected in (
            (json.dumps(all_true), "success", all_true),
            (json.dumps({**all_false, "library": True}), "success", {**all_false, "library": True}),
            (json.dumps({**all_false, "integration": True}), "success", {**all_false, "integration": True}),
            (json.dumps({**all_false, "wheel": True}), "success", {**all_false, "wheel": True}),
            (json.dumps(all_false), "success", all_false),
            (
                '{"library":"false","integration":null,"typecheck":true,"wheel":false}',
                "success",
                {**all_true, "wheel": False},
            ),
            (json.dumps(all_false), "failure", all_true),
            ("{}", "success", all_true),
            ("null", "success", all_true),
            ("invalid", "success", all_true),
        ):
            with self.subTest(lanes=lanes, outcome=outcome):
                outputs = self.scope_outputs(lanes, outcome, None)
                self.assertEqual({key: outputs[key] for key in SELECTION_KEYS}, expected)
                self.assertEqual(json.loads(outputs["context"]), expected)

    def test_only_fully_proven_lanes_leave_admitted_lanes(self):
        workflow, step = self.evidence_step()
        self.assertEqual(
            workflow["jobs"]["select-tests"]["outputs"]["lanes"],
            "${{ steps.evidence.outputs.admitted-lanes || steps.policy.outputs.admitted || '{}' }}",
        )
        self.assertEqual(
            workflow["jobs"]["select-tests"]["outputs"]["receipts"],
            "${{ steps.evidence.outputs.receipts || '{}' }}",
        )
        planned = dict.fromkeys(SELECTION_KEYS, True)
        script = """
const {admittedLanes} = require(process.env.SHARED_SELECTION);
console.log(JSON.stringify(admittedLanes(
  process.env.PLANNED_LANES,
  process.env.LANE_KEYS,
  process.env.REUSED,
  process.env.EVIDENCE_LANES,
)));
"""
        for proof, expected in (
            ({}, planned),
            ({"locked": True}, planned),
            ({"minimum": True}, planned),
            ({"locked": True, "minimum": True}, {**planned, "integration": False}),
            (
                {"locked": True, "minimum": True, "package_export": True},
                {**planned, "library": False, "integration": False},
            ),
            ({"typecheck": True}, {**planned, "typecheck": False}),
            ({"build": True}, {**planned, "wheel": False}),
            (
                {"locked": True, "minimum": True, "package_export": True, "typecheck": True, "build": True},
                dict.fromkeys(SELECTION_KEYS, False),
            ),
            ({"locked": "true", "minimum": 1, "package_export": True, "typecheck": None, "build": False}, planned),
        ):
            with self.subTest(proof=proof):
                result = subprocess.run(
                    ["node", "-e", script],
                    env={
                        **os.environ,
                        "PLANNED_LANES": json.dumps(planned),
                        "LANE_KEYS": step["with"]["lane-keys"],
                        "REUSED": json.dumps(proof),
                        "EVIDENCE_LANES": step["with"]["lanes"],
                        "SHARED_SELECTION": str(source_root() / "actions/resolve-lane-evidence/selection.cjs"),
                    },
                    capture_output=True,
                    text=True,
                    check=True,
                )
                self.assertEqual(json.loads(result.stdout), expected)

    def test_ci_lanes_config_resolves_per_lane_identities(self):
        _, step = self.evidence_step()
        config_rel = step["with"]["lanes-config"]
        config_text = (ROOT / config_rel).read_text(encoding="utf-8")
        tree_lines = subprocess.check_output(["git", "ls-tree", "-r", "HEAD"], cwd=ROOT, text=True).splitlines()
        entries = []
        seen_paths = set()
        for line in tree_lines:
            meta, path = line.split("\t", 1)
            mode, kind, sha = meta.split(" ")
            if kind != "blob":
                continue
            entries.append({"path": path, "mode": mode, "sha": sha})
            seen_paths.add(path)
        if config_rel not in seen_paths:
            entries.append({"path": config_rel, "mode": "100644", "sha": "0" * 40})
        helper = source_root() / "actions/resolve-lane-evidence/per_lane_inputs.py"
        payload = {
            "entries": entries,
            "config_text": config_text,
            "lane_keys": list(json.loads(step["with"]["lanes"])),
            "planner_lane_keys": json.loads(step["with"]["lane-keys"]),
            "input_paths": [],
            "lanes_config": config_rel,
            "lane_input_paths": "",
            "normalized_blobs": {},
        }
        result = subprocess.run(
            [sys.executable, "-I", str(helper), "resolve-tree"],
            input=json.dumps(payload),
            capture_output=True,
            text=True,
            check=True,
        )
        resolved = json.loads(result.stdout)
        self.assertEqual(resolved["status"], "ok", resolved)
        self.assertEqual(resolved["failures"], {}, resolved)
        self.assertEqual(set(resolved["identities"]), set(json.loads(step["with"]["lanes"])))

        ci_lanes = json.loads(config_text)
        global_inputs = set(ci_lanes.get("global_inputs", []))
        self.assertLessEqual({".github/workflows/ci.yml", config_rel, ".github/test-lanes.json"}, global_inputs)
        test_lanes = json.loads((ROOT / ".github/test-lanes.json").read_text(encoding="utf-8"))
        pyrefly_rule = next(rule for rule in test_lanes["rules"] if rule["name"] == "pyrefly")
        self.assertLessEqual(set(pyrefly_rule["when"]), set(ci_lanes["lanes"]["typecheck"]["inputs"]))
