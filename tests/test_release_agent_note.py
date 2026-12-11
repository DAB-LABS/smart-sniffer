"""The release notes' agent block (v1.3.1): "Update your agents" only when
the agent changed since the previous v* tag (.github/scripts/agent-changed.sh
and the release workflow's step that uses it), on a scratch git repo."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

yaml = pytest.importorskip("yaml")

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / ".github" / "scripts" / "agent-changed.sh"
WORKFLOW = ROOT / ".github" / "workflows" / "release.yml"

pytestmark = pytest.mark.skipif(not (shutil.which("git") and shutil.which("bash")), reason="needs git and bash")


def _git(repo, *args):
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid"}
    return subprocess.run(["git", "-c", "commit.gpgsign=false", "-c", "tag.gpgsign=false", *args],
                          cwd=repo, env=env, check=True, capture_output=True, text=True).stdout


def _commit(repo, path, text, tag=None, annotated=False):
    f = repo / path
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(text)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", f"change {path}")
    if tag:
        _git(repo, "tag", *(["-a", "-m", tag] if annotated else []), tag)


@pytest.fixture
def repo(tmp_path):
    r = tmp_path / "r"
    r.mkdir()
    _git(r, "init", "-q")
    _commit(r, "agent/main.go", "v1", tag="v1.0.0")
    _commit(r, "custom_components/x.py", "a", tag="v1.1.0")               # integration only
    _commit(r, "agent/main.go", "v2", tag="v1.2.0")                       # agent changed
    _commit(r, "install.sh", "new")
    _commit(r, "README.md", "x", tag="v1.3.0", annotated=True)            # installer changed
    _commit(r, "install.ps1", "rc", tag="v1.4.0-rc1")
    _commit(r, "custom_components/x.py", "b", tag="v1.4.0")               # changed since v1.3.0
    _commit(r, "custom_components/x.py", "c", tag="v1.4.1")
    _git(r, "tag", "v1.4.1-again")                                         # a second tag, same commit
    return r


def _mode(repo, tag):
    out = subprocess.run(["bash", str(SCRIPT), tag], cwd=repo, check=True, capture_output=True, text=True)
    return out.stdout.strip(), out.stderr.strip()


@pytest.mark.parametrize(("tag", "mode", "prev"), [
    ("v1.0.0", "update", "none"),           # the first tag
    ("v1.1.0", "unchanged", "v1.0.0"),
    ("v1.2.0", "update", "v1.1.0"),
    ("v1.3.0", "update", "v1.2.0"),          # install.sh counts; an annotated tag works
    ("v1.4.0-rc1", "update", "v1.3.0"),
    ("v1.4.0", "update", "v1.3.0"),          # a release skips its own rc
    ("v1.4.1", "unchanged", "v1.4.0"),       # never its own commit's other tag
])
def test_previous_tag_and_mode(repo, tag, mode, prev):
    out, err = _mode(repo, tag)
    assert out == mode
    assert err == f"previous tag: {prev}"


def _step():
    steps = yaml.safe_load(WORKFLOW.read_text())["jobs"]["publish"]["steps"]
    return next(s for s in steps if s.get("id") == "agent")


def _block(repo, tag, tmp_path):
    out = tmp_path / f"out-{tag}"
    script = repo / ".github" / "scripts"
    script.mkdir(parents=True, exist_ok=True)
    shutil.copy(SCRIPT, script / SCRIPT.name)
    env = {**os.environ, "GITHUB_REF_NAME": tag, "GITHUB_OUTPUT": str(out), "REPO": "DAB-LABS/smart-sniffer"}
    subprocess.run(["bash", "-e", "-c", _step()["run"]], cwd=repo, env=env, check=True, capture_output=True)
    text = out.read_text()
    assert text.startswith("BLOCK<<AGENT_EOF\n") and text.endswith("AGENT_EOF\n")
    return text[len("BLOCK<<AGENT_EOF\n"):-len("AGENT_EOF\n")]


def test_the_workflow_step_writes_each_block(repo, tmp_path):
    cmd = "curl -sSL https://raw.githubusercontent.com/DAB-LABS/smart-sniffer/main/install.sh | sudo bash"
    same = _block(repo, "v1.4.1", tmp_path)
    assert same == "### Agents\nThe agent is unchanged in this release. No update needed.\n"
    assert "curl" not in same
    changed = _block(repo, "v1.2.0", tmp_path)
    assert changed.startswith("### Update your agents\n**Already have agents running?**")
    assert f"```bash\n{cmd}\n```\n" in changed and "press Enter to upgrade in place" in changed
    assert _block(repo, "v1.0.0", tmp_path) == changed


def test_the_release_body_uses_the_block_and_checks_out_the_history():
    steps = yaml.safe_load(WORKFLOW.read_text())["jobs"]["publish"]["steps"]
    checkout = next(s for s in steps if s.get("name") == "Checkout")
    assert checkout["with"]["fetch-depth"] == 0
    body = next(s for s in steps if s.get("name") == "Create GitHub Release")["with"]["body"]
    assert "${{ steps.agent.outputs.BLOCK }}" in body
    assert "Update your agents" not in body
    names = [s.get("name") for s in steps]
    assert names.index("Agent note for this release") < names.index("Create GitHub Release")


# ── v1.4.0: a tag waits for the owner before anything is published ──────────


def test_only_the_publish_job_writes_and_it_waits_for_the_owner():
    workflow = yaml.safe_load(WORKFLOW.read_text())
    assert workflow["permissions"] == {"contents": "read"}
    jobs = workflow["jobs"]
    assert set(jobs) == {"build", "publish"}
    publish = jobs["publish"]
    assert publish["environment"] == "release"
    assert publish["needs"] == "build"
    assert publish["permissions"] == {"contents": "write"}
    build = jobs["build"]
    assert "environment" not in build and "permissions" not in build
    # Vet, lint and the build run before any approval; publishing after it.
    names = [s.get("name") for s in build["steps"]]
    assert {"Vet Go", "Lint Python", "Build all platforms", "Generate checksums"} <= set(names)
    steps = publish["steps"]
    assert [s.get("name") for s in steps].index("Check them against their checksums") < \
        [s.get("name") for s in steps].index("Create GitHub Release")
    upload = next(s for s in build["steps"] if "upload-artifact" in str(s.get("uses")))
    download = next(s for s in steps if "download-artifact" in str(s.get("uses")))
    assert upload["with"]["name"] == download["with"]["name"]


def test_branch_and_pr_checks_never_wait_for_approval():
    for name in ("tests.yml", "validate.yml"):
        workflow = yaml.safe_load((WORKFLOW.parent / name).read_text())
        for job in workflow["jobs"].values():
            assert "environment" not in job, name


def test_every_action_in_the_release_is_pinned_by_commit():
    import re

    text = WORKFLOW.read_text()
    uses = re.findall(r"uses: (\S+)(.*)$", text, re.MULTILINE)
    assert uses
    for ref, comment in uses:
        assert re.fullmatch(r"[\w.-]+/[\w.-]+@[0-9a-f]{40}", ref), ref
        assert re.match(r" # v\d+\.\d+\.\d+", comment), (ref, comment)
