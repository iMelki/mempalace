"""CI runs only on the self-hosted Linux runner, and skips outside forks' pull requests."""

from pathlib import Path

import pytest
import yaml

WORKFLOWS = Path(__file__).resolve().parents[1] / ".github" / "workflows"
RUNNER = ["self-hosted", "linux", "mempalace"]
SAME_REPO = "github.event.pull_request.head.repo.full_name == github.repository"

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
    assert "pull_request_target" not in triggers(spec)
    if "pull_request" in triggers(spec):
        assert SAME_REPO in job.get("if", "")
