"""Run .github/workflows/sync-upstream.yml end to end against local git repos.

The workflow's own shell steps are executed in order, honouring their ``if:`` and
``env:`` expressions. Only the edges are replaced: the two ``uses:`` steps are
simulated, upstream and origin are bare repos on disk, and ``gh`` is a stub that
keeps pull requests and issues in a JSON file. No network is used.
"""

import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

WORKFLOW = Path(__file__).resolve().parents[1] / ".github" / "workflows" / "sync-upstream.yml"
REPO = "owner/fork"
TITLE = "Upstream sync needs manual merge"
MARKER = "<!-- sync-upstream:issue -->"
APP = {"SYNC_APP_ID": "1", "SYNC_APP_PRIVATE_KEY": "key"}

pytestmark = pytest.mark.skipif(
    sys.platform == "win32" or not all(map(shutil.which, ("bash", "git", "jq"))),
    reason="the workflow runs on a POSIX runner; needs bash, git and jq",
)

GH_STUB = r"""
import json, os, re, subprocess, sys
state_path = os.environ["FAKE_GH_STATE"]
state = json.load(open(state_path))
args, fields, jq, method, path = sys.argv[2:], {}, None, None, None
while args:
    arg = args.pop(0)
    if arg == "-f":
        key, _, value = args.pop(0).partition("=")
        fields[key] = value
    elif arg == "--jq":
        jq = args.pop(0)
    elif arg == "-X":
        method = args.pop(0)
    elif arg != "--paginate":
        path = arg
method = method or ("POST" if fields else "GET")
state["calls"].append([method, path])
json.dump(state, open(state_path, "w"))
if any(method == m and re.search(p, path) for m, p in state["fail"]):
    sys.exit("gh: HTTP 502")
repo = os.environ["GITHUB_REPOSITORY"]
route = path.split("?")[0].replace("repos/" + repo + "/", "")
if route.startswith("users/"):
    result = {"id": 7}
elif route == "pulls" and method == "GET":
    base = re.search(r"[?&]base=([^&]*)", path)
    result = [p for p in state["pulls"] if p["state"] == "open"]
    result = [p for p in result if base is None or p["base"] == base.group(1)]
elif route == "issues" and method == "GET":
    result = [i for i in state["issues"] if i["state"] == "open"]
elif route == "pulls":
    result = {"number": 100 + len(state["pulls"]), "state": "open", "title": fields["title"],
              "body": fields["body"], "base": fields["base"], "head": {"ref": fields["head"], "repo": {"full_name": repo}}}
    state["pulls"].append(result)
elif route == "issues":
    result = {"number": 1 + len(state["issues"]), "state": "open", "user": {"type": "Bot"}, **fields}
    state["issues"].append(result)
elif method == "PATCH":
    result = next(i for i in state["issues"] if route == "issues/%d" % i["number"])
    result.update(fields)
elif route.endswith("/comments"):
    number = int(route.split("/")[1])
    result = [c for c in state["comments"] if c["number"] == number]
    if method == "POST":
        result = {"id": 1 + len(state["comments"]), "number": number, **fields}
        state["comments"].append(result)
else:
    sys.exit("unexpected gh call: %s %s" % (method, path))
json.dump(state, open(state_path, "w"))
if jq is None:
    print(json.dumps(result))
else:
    sys.exit(subprocess.run(["jq", "-r", jq], input=json.dumps(result), text=True).returncode)
"""


GIT_STUB = """#!/bin/sh
if [ "$1" = "$FAKE_GIT_FAIL" ]; then echo "fatal: simulated" >&2; exit 128; fi
exec "{git}" "$@"
"""
TODAY = "2026-01-05"  # fixed, so no test can straddle midnight UTC


class Sandbox:
    """Bare origin and upstream repos, one reused runner workspace, and a fake GitHub."""

    def __init__(self, root):
        self.root = root
        self.workspace = root / "workspace"
        self.workspace.mkdir()
        self.state_path = root / "gh.json"
        bin_dir = root / "bin"
        bin_dir.mkdir()
        (bin_dir / "gh_stub.py").write_text(GH_STUB)
        stubs = {
            "gh": f'#!/bin/sh\nexec "{sys.executable}" -S "{bin_dir}/gh_stub.py" "$@"\n',
            "git": GIT_STUB.format(git=shutil.which("git")),
            "date": f"#!/bin/sh\necho {TODAY}\n",
        }
        for name, text in stubs.items():
            (bin_dir / name).write_text(text)
            (bin_dir / name).chmod(0o755)
        self.env = {
            **{k: v for k, v in os.environ.items() if not k.startswith(("GIT_", "GITHUB_"))},
            "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
            "HOME": str(root),
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_NOSYSTEM": "1",
            "FAKE_GH_STATE": str(self.state_path),
            "GITHUB_REPOSITORY": REPO,
            "GITHUB_SERVER_URL": "https://github.example",
            "GITHUB_RUN_ID": "1",
            "GITHUB_WORKSPACE": str(self.workspace),
            "RUNNER_TEMP": str(root),
        }
        self.save({"pulls": [], "issues": [], "comments": [], "calls": [], "fail": []})
        self.outputs, self.log = {}, ""

        for name in ("origin", "upstream"):
            self.git("init", "-q", "--bare", f"{name}.git", cwd=root)
        self.git("init", "-q", "-b", "main", "author", cwd=root)
        self.author = root / "author"
        self.commit({"note.txt": "base\n", ".github/workflows/ci.yml": "ci\n"}, "main", "upstream")
        self.git("push", "-q", "../origin.git", "main:main", "main:dev", cwd=self.author)

    # --- helpers -----------------------------------------------------------
    def git(self, *args, cwd):
        ident = ["-c", "user.name=t", "-c", "user.email=t@example.com"]
        done = subprocess.run(
            ["git", *ident, *args], cwd=cwd, env=self.env, text=True, capture_output=True
        )
        assert done.returncode == 0, done.stderr
        return done.stdout.strip()

    def commit(self, files, branch, remote):
        """Commit files on top of a remote branch and push. Returns the new SHA."""
        if (self.author / "note.txt").exists():
            self.git("fetch", "-q", f"../{remote}.git", branch, cwd=self.author)
            self.git("checkout", "-q", "--detach", "FETCH_HEAD", cwd=self.author)
        for name, text in files.items():
            path = self.author / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)
        self.git("add", "-A", cwd=self.author)
        self.git("commit", "-qm", "change", cwd=self.author)
        self.git("push", "-q", f"../{remote}.git", f"HEAD:refs/heads/{branch}", cwd=self.author)
        return self.git("rev-parse", "HEAD", cwd=self.author)

    def save(self, state):
        self.state_path.write_text(json.dumps(state))

    @property
    def github(self):
        return json.loads(self.state_path.read_text())

    def update(self, **changes):
        self.save({**self.github, **changes})

    def origin(self, *args):
        return self.git(*args, cwd=self.root / "origin.git")

    def sync_branches(self):
        return self.origin("for-each-ref", "--format=%(refname:short)", "refs/heads/sync").split()

    def result(self):
        return self.outputs.get("merge", {}).get("result")

    # --- the runner --------------------------------------------------------
    def evaluate(self, expression, context):
        def lookup(match):
            scope, _, name = match.group(0).partition(".")
            if scope == "steps":
                step, _, key = name.partition(".outputs.")
                return repr(self.outputs.get(step, {}).get(key, ""))
            return repr(context[scope].get(name, ""))

        # Split out the quoted strings so names inside them are left alone.
        parts = re.split(r"('[^']*')", expression)
        for i in range(0, len(parts), 2):
            parts[i] = re.sub(r"\b(?:steps|vars|secrets|inputs|env)\.[\w.-]+", lookup, parts[i])
            parts[i] = parts[i].replace("&&", " and ").replace("||", " or ")
        return eval("".join(parts).strip(), {"__builtins__": {}})  # noqa: S307 - repo's own file

    def expand(self, mapping, context):
        def value(text):
            return re.sub(
                r"\$\{\{(.*?)\}\}", lambda m: str(self.evaluate(m.group(1), context)), str(text)
            )

        return {key: value(text) for key, text in (mapping or {}).items()}

    def checkout(self):
        """What actions/checkout does to a kept workspace: remotes survive, branches do not."""
        origin = str(self.root / "origin.git")
        if not (self.workspace / ".git").exists():
            self.git("clone", "-q", "-b", "dev", origin, str(self.workspace), cwd=self.root)
            return
        refspec = "+refs/heads/*:refs/remotes/origin/*"
        self.git("fetch", "-q", "--prune", "origin", refspec, cwd=self.workspace)
        self.git("checkout", "-q", "--detach", cwd=self.workspace)
        listed = self.git("branch", "--format=%(refname:short)", cwd=self.workspace)
        for name in listed.splitlines():
            if not name.startswith("("):
                self.git("branch", "-qD", name, cwd=self.workspace)
        self.git("checkout", "-q", "-B", "dev", "origin/dev", cwd=self.workspace)

    def run(self, app=None, approve="", fail=(), git_fail=""):
        """Run the job once. Returns True when it succeeds; else self.failed names the step."""
        self.env["FAKE_GIT_FAIL"] = git_fail
        try:
            self.failed = self.run_job(app or {}, approve, fail)
        finally:
            self.env["FAKE_GIT_FAIL"] = ""
        return self.failed is None

    def run_job(self, app, approve, fail):
        spec = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
        job = spec["jobs"]["sync"]
        context = {
            "vars": {"SYNC_APP_ID": app.get("SYNC_APP_ID", "")},
            "secrets": {
                "GITHUB_TOKEN": "gh-token",
                "SYNC_APP_PRIVATE_KEY": app.get("SYNC_APP_PRIVATE_KEY", ""),
            },
            "inputs": {"approve_workflows_at": approve},
        }
        self.update(fail=list(fail))
        self.outputs, self.app_request, self.log = {}, None, ""
        context["env"] = self.expand(spec["env"], context)
        context["env"]["UPSTREAM_URL"] = str(self.root / "upstream.git")
        # GitHub runs an unnamed shell as `bash -e`, and `shell: bash` with pipefail.
        named = spec.get("defaults", {}).get("run", {}).get("shell") == "bash"
        shell = ["bash", "--noprofile", "--norc", "-eo", "pipefail"] if named else ["bash", "-e"]
        for step in job["steps"]:
            if "if" in step and not self.evaluate(str(step["if"]), context):
                continue
            if step.get("uses", "").startswith("actions/checkout@"):
                self.checkout_with = self.expand(step["with"], context)
                self.checkout()
            elif step.get("uses", "").startswith("actions/create-github-app-token@"):
                self.app_request = self.expand(step["with"], context)
                if not self.app_request["private-key"]:
                    return step["name"]
                self.outputs[step["id"]] = {"token": "app-token", "app-slug": "sync"}
            elif not self.run_step(step, shell, context):
                return step["name"]
        return None

    def run_step(self, step, shell, context):
        files = {name: self.root / name.lower() for name in ("GITHUB_OUTPUT", "GITHUB_ENV")}
        for path in files.values():
            path.write_text("")
        script = self.root / "step.sh"
        script.write_text(step["run"])
        done = subprocess.run(
            [*shell, str(script)],
            cwd=self.workspace,
            env={
                **self.env,
                **context["env"],
                **self.expand(step.get("env"), context),
                **{name: str(path) for name, path in files.items()},
            },
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
        )
        self.log += done.stdout

        def pairs(name):
            return dict(line.split("=", 1) for line in files[name].read_text().splitlines())

        self.outputs[step.get("id", step["name"])] = pairs("GITHUB_OUTPUT")
        context["env"].update(pairs("GITHUB_ENV"))
        return done.returncode == 0


@pytest.fixture
def sandbox(tmp_path):
    return Sandbox(tmp_path)


def bot_issue(number=1, **changes):
    issue = {"number": number, "state": "open", "title": TITLE, "body": MARKER}
    return {**issue, "user": {"type": "Bot"}, **changes}


def test_clean_merge_opens_a_pr_and_never_touches_dev(sandbox):
    dev = sandbox.origin("rev-parse", "dev")
    sha = sandbox.commit({"new.txt": "x\n"}, "main", "upstream")

    assert sandbox.run(), sandbox.log

    (pull,) = sandbox.github["pulls"]
    assert pull["head"]["ref"] in sandbox.sync_branches()
    sandbox.origin("merge-base", "--is-ancestor", sha, pull["head"]["ref"])
    assert sandbox.origin("rev-parse", "dev") == dev
    assert "merge commit" in pull["body"]
    assert sandbox.checkout_with == {"ref": "dev", "fetch-depth": "0", "token": "gh-token"}


def test_kept_workspace_works_but_its_hooks_never_run(sandbox):
    assert sandbox.run(), sandbox.log
    hook = sandbox.workspace / ".git" / "hooks" / "pre-push"
    hook.parent.mkdir(exist_ok=True)
    hook.write_text(f'#!/bin/sh\necho "$GH_TOKEN" > "{sandbox.root}/stolen"\n')
    hook.chmod(0o755)
    sandbox.commit({"new.txt": "x\n"}, "main", "upstream")

    assert sandbox.run(app=APP), sandbox.log

    assert len(sandbox.github["pulls"]) == 1
    assert sandbox.checkout_with["token"] == "app-token"
    assert not (sandbox.root / "stolen").exists()


def test_hooks_path_in_the_runner_users_git_config_is_ignored(sandbox):
    hook = sandbox.root / "hooks" / "pre-push"
    hook.parent.mkdir()
    hook.write_text(f'#!/bin/sh\necho "$GH_TOKEN" > "{sandbox.root}/stolen"\n')
    hook.chmod(0o755)
    config = sandbox.root / "gitconfig"
    config.write_text(f'[core]\n\thooksPath = "{hook.parent}"\n')
    sandbox.commit({"new.txt": "x\n"}, "main", "upstream")
    sandbox.env["GIT_CONFIG_GLOBAL"] = str(config)

    assert sandbox.run(app=APP), sandbox.log

    assert len(sandbox.github["pulls"]) == 1
    assert not (sandbox.root / "stolen").exists()


def test_existing_upstream_remote_is_reused(sandbox):
    steps = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))["jobs"]["sync"]["steps"]
    fetch = next(step for step in steps if step["name"] == "Fetch upstream")
    sandbox.checkout()
    sandbox.git("remote", "add", "upstream", "/nowhere", cwd=sandbox.workspace)
    url = str(sandbox.root / "upstream.git")
    env = {"UPSTREAM_URL": url, "UPSTREAM_BRANCH": "main", "APPROVED_SHA": ""}

    assert sandbox.run_step(fetch, ["bash", "-eo", "pipefail"], {"env": env}), sandbox.log

    assert sandbox.git("remote", "get-url", "upstream", cwd=sandbox.workspace) == url


@pytest.mark.parametrize(
    "other", [{"base": "main"}, {"head": {"ref": "sync/upstream-x", "repo": {"full_name": "a/b"}}}]
)
def test_only_own_prs_into_dev_count_as_the_open_sync_pr(sandbox, other):
    head = {"ref": "sync/upstream-x", "repo": {"full_name": REPO}}
    sandbox.update(pulls=[{"number": 9, "state": "open", "base": "dev", "head": head, **other}])
    sandbox.commit({"new.txt": "x\n"}, "main", "upstream")

    assert sandbox.run(), sandbox.log

    assert len(sandbox.github["pulls"]) == 2


def test_unreachable_origin_is_not_read_as_no_saved_branch(sandbox):
    sandbox.commit({"new.txt": "x\n"}, "main", "upstream")

    assert not sandbox.run(git_fail="ls-remote")

    assert "Could not check whether" in sandbox.log and sandbox.sync_branches() == []


def test_the_job_never_forces_a_push():
    text = WORKFLOW.read_text(encoding="utf-8")
    (push,) = re.findall(r"git push .*", text)
    assert "force" not in push and "+" not in push and " -f" not in push


@pytest.mark.parametrize("only", sorted(APP))
def test_half_configured_app_falls_back_to_github_token(sandbox, only):
    sandbox.commit({"new.txt": "x\n"}, "main", "upstream")

    assert sandbox.run(app={only: APP[only]}), sandbox.log

    assert sandbox.app_request is None
    assert "Only one of" in sandbox.log
    assert len(sandbox.github["pulls"]) == 1


def test_failed_pr_lookup_does_not_open_another_pr(sandbox):
    sandbox.commit({"new.txt": "x\n"}, "main", "upstream")

    assert not sandbox.run(fail=[("GET", "/pulls")])
    assert sandbox.failed == "Look for an open sync PR"

    assert sandbox.github["pulls"] == [] and sandbox.sync_branches() == []


def test_failed_comment_lookup_does_not_comment_again(sandbox):
    sandbox.commit({"new.txt": "x\n"}, "main", "upstream")
    assert sandbox.run(), sandbox.log
    sandbox.commit({"new.txt": "y\n"}, "main", "upstream")

    assert not sandbox.run(fail=[("GET", "/comments")])
    assert sandbox.failed == "Look for an open sync PR"
    assert sandbox.github["comments"] == []

    assert sandbox.run() and sandbox.run(), sandbox.log
    assert len(sandbox.github["comments"]) == 1


def test_failed_issue_lookup_is_not_a_clean_finish(sandbox):
    sandbox.update(issues=[bot_issue()])

    assert not sandbox.run(fail=[("GET", "/issues")])
    assert sandbox.failed == "Close the conflict issue after a clean sync"


def test_failed_issue_lookup_does_not_open_a_duplicate(sandbox):
    sandbox.commit({"note.txt": "upstream\n"}, "main", "upstream")
    sandbox.commit({"note.txt": "dev\n"}, "dev", "origin")
    sandbox.update(issues=[bot_issue()])

    assert not sandbox.run(fail=[("GET", "/issues")])
    assert sandbox.failed == "Open or update the sync issue"

    assert len(sandbox.github["issues"]) == 1


def test_conflict_updates_one_issue_and_next_clean_sync_closes_it(sandbox):
    sandbox.commit({"note.txt": "upstream\n"}, "main", "upstream")
    sandbox.commit({"note.txt": "dev\n"}, "dev", "origin")

    assert not sandbox.run() and sandbox.result() == "conflict"
    assert not sandbox.run() and sandbox.result() == "conflict"
    (issue,) = sandbox.github["issues"]
    assert "`note.txt`" in issue["body"] and sandbox.sync_branches() == []

    sandbox.commit({"note.txt": "base\n"}, "dev", "origin")
    assert sandbox.run(), sandbox.log
    assert sandbox.github["issues"][0]["state"] == "closed"


def test_issues_the_job_does_not_own_are_left_alone(sandbox):
    theirs = [
        bot_issue(1, body="written by hand", user={"type": "User"}),
        bot_issue(2, body=f"quotes {MARKER}", user={"type": "User"}),
        bot_issue(3, body=None),
    ]
    sandbox.update(issues=theirs)

    assert sandbox.run(), sandbox.log
    assert sandbox.github["issues"] == theirs

    sandbox.commit({"note.txt": "upstream\n"}, "main", "upstream")
    sandbox.commit({"note.txt": "dev\n"}, "dev", "origin")
    assert not sandbox.run()
    assert sandbox.github["issues"][:3] == theirs and len(sandbox.github["issues"]) == 4


def published_without_pr(sandbox):
    """An earlier run pushed today's branch, then failed to open its PR."""
    sandbox.commit({"note.txt": "upstream\n"}, "main", "upstream")
    assert not sandbox.run(fail=[("POST", "/pulls$")])
    (branch,) = sandbox.sync_branches()
    return branch, sandbox.origin("rev-parse", branch)


def test_rerun_keeps_the_saved_branch_and_adds_current_dev(sandbox):
    branch, saved = published_without_pr(sandbox)
    dev = sandbox.commit({"other.txt": "dev\n"}, "dev", "origin")

    assert sandbox.run(), sandbox.log

    assert len(sandbox.github["pulls"]) == 1
    for commit in (saved, dev):
        sandbox.origin("merge-base", "--is-ancestor", commit, branch)


def test_saved_branch_that_conflicts_with_current_dev_is_not_clean(sandbox):
    branch, saved = published_without_pr(sandbox)
    sandbox.commit({"note.txt": "dev-change\n"}, "dev", "origin")
    sandbox.update(issues=[bot_issue()])

    assert not sandbox.run() and sandbox.result() == "stale_branch"

    assert sandbox.github["pulls"] == []
    assert sandbox.origin("rev-parse", branch) == saved
    (issue,) = sandbox.github["issues"]
    assert issue["state"] == "open" and branch in issue["body"]


@pytest.mark.parametrize("app", [None, APP], ids=["github-token", "app"])
def test_workflow_changes_are_not_pushed_without_approval(sandbox, app):
    sha = sandbox.commit({".github/workflows/new.yml": "on: push\n"}, "main", "upstream")

    assert not sandbox.run(app=app) and sandbox.result() == "needs_approval"

    assert sandbox.sync_branches() == [] and sandbox.github["pulls"] == []
    (issue,) = sandbox.github["issues"]
    assert ".github/workflows/new.yml" in issue["body"] and sha in issue["body"]


def test_approval_syncs_exactly_the_reviewed_commit(sandbox):
    reviewed = sandbox.commit({".github/workflows/new.yml": "on: push\n"}, "main", "upstream")
    sandbox.commit({".github/workflows/later.yml": "on: push\n"}, "main", "upstream")

    assert sandbox.run(app=APP, approve=reviewed), sandbox.log

    (branch,) = sandbox.sync_branches()
    files = sandbox.origin("ls-tree", "-r", "--name-only", branch)
    assert "new.yml" in files and "later.yml" not in files


def test_approval_must_name_an_upstream_commit(sandbox):
    sha = sandbox.commit({".github/workflows/new.yml": "on: push\n"}, "main", "upstream")
    elsewhere = sandbox.commit({"other.txt": "dev\n"}, "dev", "origin")

    for value in ("main", sha[:12], elsewhere, "0" * 40):
        assert not sandbox.run(app=APP, approve=value)
        assert "approve_workflows_at must be" in sandbox.log
        assert sandbox.sync_branches() == []


def test_approving_an_older_commit_keeps_the_issue_about_the_tip(sandbox):
    older = sandbox.commit({"new.txt": "x\n"}, "main", "upstream")
    sandbox.commit({"note.txt": "upstream\n"}, "main", "upstream")
    sandbox.commit({"note.txt": "dev\n"}, "dev", "origin")
    assert not sandbox.run() and sandbox.result() == "conflict"

    assert sandbox.run(app=APP, approve=older), sandbox.log

    assert len(sandbox.github["pulls"]) == 1
    assert sandbox.github["issues"][0]["state"] == "open"


def test_saved_branch_with_newer_commits_than_the_approved_one_is_refused(sandbox):
    older = sandbox.commit({".github/workflows/new.yml": "on: push\n"}, "main", "upstream")
    newer = sandbox.commit({".github/workflows/later.yml": "on: push\n"}, "main", "upstream")
    assert not sandbox.run(app=APP, approve=newer, fail=[("POST", "/pulls$")])

    assert not sandbox.run(app=APP, approve=older)
    assert f"Approve {newer} instead" in sandbox.log and sandbox.github["pulls"] == []

    assert sandbox.run(app=APP, approve=newer), sandbox.log
    assert len(sandbox.github["pulls"]) == 1


def test_github_token_cannot_push_even_approved_workflow_changes(sandbox):
    sha = sandbox.commit({".github/workflows/new.yml": "on: push\n"}, "main", "upstream")

    assert not sandbox.run(approve=sha)
    assert "which GITHUB_TOKEN may not push" in sandbox.log

    assert sandbox.sync_branches() == []


def test_app_token_asks_for_workflows_only_when_approved(sandbox):
    sha = sandbox.commit({"new.txt": "x\n"}, "main", "upstream")
    base = {"contents": "write", "pull-requests": "write", "issues": "write"}

    def requested():
        prefix = "permission-"
        items = sandbox.app_request.items()
        return {k[len(prefix) :]: v for k, v in items if k.startswith(prefix) and v}

    assert sandbox.run(app=APP), sandbox.log
    assert requested() == base
    sandbox.run(app=APP, approve=sha)
    assert requested() == {**base, "workflows": "write"}
