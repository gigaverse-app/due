"""Run demo workers against the active integration test database."""

from functools import partial

from package.tests.harness.processes import run_child as run_test_child

run_child = partial(run_test_child, settings="examples.settings")
