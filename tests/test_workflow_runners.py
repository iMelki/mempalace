"""CI runs only on the self-hosted Linux runner, and skips outside forks' pull requests."""

from pathlib import Path

import pytest
import yaml

WORKFLOWS = Path(__file__).resolve().parents[1] / ".github" / "workflows"
RUNNER = ["self-hosted", "linux", "mempalace"]
SAME_REPO = "github.event.pull_request.head.repo.full_name == github.repository"
# Compared whole, because a loosened condition could still contain SAME_REPO.
FORK_GUARDS = {
    f"github.event_name != 'pull_request' || {SAME_REPO}",
    f"github.event_name != 'pull_request' || (github.head_ref != 'dev' && {SAME_REPO})",
}
# Outsiders can set off other events (comments, reviews), which need their own thought.
TRIGGERS = {"push", "pull_request", "schedule", "workflow_dispatch"}

JOBS = [
    pytest.param(spec, job, id=f"{path.name}:{name}")
    for path in sorted([*WORKFLOWS.glob("*.yml"), *WORKFLOWS.glob("*.yaml")])
    for spec in [yaml.safe_load(path.read_text(encoding="utf-8"))]
    for name, job in spec["jobs"].items()
]


def triggers(spec):
    on = spec.get("on", spec.get(True))  # YAML 1.1 reads a bare `on` key as true
    return {on} if isinstance(on, str) else set(on)


def test_workflows_are_found():
    assert JOBS


@pytest.mark.parametrize("spec, job", JOBS)
def test_job_runs_on_the_self_hosted_linux_runner(spec, job):
    assert job.get("runs-on") == RUNNER


@pytest.mark.parametrize("spec, job", JOBS)
def test_pull_request_job_skips_outside_forks(spec, job):
    assert triggers(spec) <= TRIGGERS
    if "pull_request" in triggers(spec):
        assert job.get("if") in FORK_GUARDS
