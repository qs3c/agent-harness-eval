"""End-to-end tests for Phase 2 direct-to-RSI flow and dual-mode delivery (local branch & remote PR)."""

import asyncio
import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from test_rsi import create, git, operate
from test_rsi import setup as rsi_setup

from agent_harness_eval.guardian.evidence import write
from agent_harness_eval.rsi import publication
from agent_harness_eval.rsi.store import Store
from agent_harness_eval.web import create_app
from test_phase2_insights import _make_comparison_run

setup = rsi_setup


def test_e2e_comparison_issue_pool_to_local_branch_delivery(tmp_path):
    """E2E Path 1: comparison insights -> freeze issue pool -> validate candidate -> local source branch delivery."""
    # 1. Create a local source repo (no remote origin)
    source = tmp_path / "local-agent-repo"
    source.mkdir()
    git(source, "init", "-b", "main")
    git(source, "config", "user.name", "Dev")
    git(source, "config", "user.email", "dev@local")
    (source / "agent.py").write_text("VALUE = 0\n", encoding="utf-8")
    git(source, "add", "agent.py")
    git(source, "commit", "-m", "initial")
    original_head = git(source, "rev-parse", "HEAD")

    # 2. Create a comparison run with failing trials for my-agent
    _make_comparison_run(tmp_path, "e2e-local-run")

    # 3. Configure local RSI profile (no github_repository -> auto local_branch mode)
    adapter = tmp_path / "fix_adapter.py"
    adapter.write_text(
        """
import json, pathlib, sys
ctx = json.loads(sys.stdin.read())
ws = pathlib.Path(ctx["workspace"])
(ws / "agent.py").write_text("VALUE = 1\\n", encoding="utf-8")
idx = json.loads((pathlib.Path(ctx["evidence_directory"]) / "index.json").read_text())
ref = next(i["id"] for i in idx if i.get("file"))
pathlib.Path(ctx["result_path"]).write_text(json.dumps({
    "title": "修复空补丁问题",
    "title_en": "Fix empty patch issue",
    "topic": "补丁生成逻辑缺失导致空补丁",
    "summary": "修复 agent.py 中的返回值",
    "evidence_refs": [ref],
    "hypotheses": ["空补丁由默认值错误引起"],
    "changes": "将 VALUE 从 0 更新为 1",
    "limitations": "仅验证了本地单元测试",
    "summary_en": "Fix return value in agent.py",
    "changes_en": "Update VALUE from 0 to 1",
    "limitations_en": "Validated with local unit test only",
}, ensure_ascii=False), encoding="utf-8")
""",
        encoding="utf-8",
    )
    import sys

    write(
        tmp_path / "rsi-profiles/my-agent.json",
        {
            "repository": str(source),
            "parent_ref": "main",
            "adapter": {"argv": [sys.executable, str(adapter)], "version": "test-1"},
            "checks": [{"argv": [sys.executable, "-B", "-c", "import agent; assert agent.VALUE == 1"]}],
        },
    )

    # 4. Walk the Web API: comparison -> issue pool -> create RSI case -> create candidate
    app = create_app(tmp_path, allow_live=False)
    client = TestClient(app, base_url="http://127.0.0.1")
    run_id = client.get("/api/runs").json()["runs"][0]["id"]
    comp = client.get(f"/api/runs/{run_id}/comparison").json()
    gap_item = next(
        i for i in comp["insights"]["issue_pool"]["baseline_only_passes"]
        if i["task"] == "task-gap-nopatch"
    )

    case_resp = client.post(
        "/api/rsi/cases",
        json={"run_id": run_id, "agent": gap_item["agent"], "trials": gap_item["trials"]},
    )
    assert case_resp.status_code == 201
    case_id = case_resp.json()["id"]

    cand_resp = client.post(
        "/api/rsi/candidates",
        json={"case_id": case_id, "profile": "my-agent"},
    )
    assert cand_resp.status_code == 201
    cand = cand_resp.json()
    assert cand["delivery_mode"] == "local_branch"
    assert cand["can_publish"] is True

    # 5. Run improve & validate in isolated workspace, then deliver to local branch
    store = Store(tmp_path)
    record = store.get("candidates", cand["id"])
    record, imp_action = operate(store, record, "improve")
    assert imp_action["status"] == "completed"
    assert record["phase"] == "validated"

    # Dirty working tree in local source repo must be rejected before creating any branch!
    (source / "agent.py").write_text("VALUE = 999 # uncommitted user edit\n", encoding="utf-8")
    record, dirty_action = operate(store, record, "publish")
    assert dirty_action["status"] == "failed"
    assert "未提交改动" in dirty_action["error"]
    assert git(source, "rev-parse", "HEAD") == original_head

    # Restore clean working tree and deliver
    (source / "agent.py").write_text("VALUE = 0\n", encoding="utf-8")
    record, pub_action = operate(store, record, "publish")
    assert pub_action["status"] == "completed"
    expected_branch = f"rsi/fix-{record['id'][:12]}"
    assert record["local_delivery"]["branch"] == expected_branch
    assert record["local_delivery"]["commit"] == record["commit"]
    assert git(source, "rev-parse", f"refs/heads/{expected_branch}") == record["commit"]
    # User's current branch and worktree remain completely untouched
    assert git(source, "rev-parse", "--abbrev-ref", "HEAD") == "main"
    assert git(source, "rev-parse", "HEAD") == original_head
    assert (source / "agent.py").read_text(encoding="utf-8") == "VALUE = 0\n"

    # Idempotent retry succeeds cleanly
    record, retry_action = operate(store, record, "publish")
    assert retry_action["status"] == "completed"
    assert record["local_delivery"]["created"] is False

    # Candidate detail API exposes local_delivery and patch diff
    detail = client.get(f"/api/rsi/candidates/{record['id']}").json()
    assert detail["local_delivery"]["branch"] == expected_branch
    assert "VALUE = 1" in detail["patch"]


def test_github_cli_missing_degrades_to_manual_pr_guide(setup, monkeypatch):
    """When gh CLI is missing on host, push branch and produce a clear manual PR guide."""
    store, _, source, _, profile = setup
    git(source, "remote", "add", "origin", "https://github.com/example/fixture.git")
    profile["github_repository"] = "example/fixture"
    write(store.project / "rsi-profiles/fixture.json", profile)
    candidate, _ = operate(store, create(setup))

    calls = []

    async def fake_checked(command, *args, **kwargs):
        calls.append(command.argv)
        return {"returncode": 0, "stdout": ""}

    monkeypatch.setattr(publication, "checked", fake_checked)
    monkeypatch.setattr(publication, "cli_available", lambda binary: False)

    candidate, action = operate(store, candidate, "publish")
    assert action["status"] == "completed"
    assert candidate["pr_state"] == "manual_required"
    assert candidate["pr_manual_guide"]["platform"] == "github"
    assert "https://github.com/example/fixture/compare/" in candidate["pr_manual_guide"]["create_pr_url"]
    assert len(calls) == 1 and calls[0][0] == "git" and "push" in calls[0]


def test_gitee_and_gitlab_adapters_push_branch_and_emit_manual_guide(setup, monkeypatch):
    """Gitee & GitLab sources push validated branch and return actionable manual PR/MR guidance."""
    store, _, source, _, profile = setup
    git(source, "remote", "add", "origin", "https://gitee.com/team/agent-repo.git")
    profile["hosting_platform"] = "gitee"
    profile["remote_repository"] = "team/agent-repo"
    write(store.project / "rsi-profiles/fixture.json", profile)
    candidate, _ = operate(store, create(setup))

    calls = []

    async def fake_checked(command, *args, **kwargs):
        calls.append(command.argv)
        return {"returncode": 0, "stdout": ""}

    monkeypatch.setattr(publication, "checked", fake_checked)
    candidate, action = operate(store, candidate, "publish")
    assert action["status"] == "completed"
    assert candidate["delivery_mode"] == "remote_pr"
    assert candidate["pr_state"] == "manual_required"
    guide = candidate["pr_manual_guide"]
    assert guide["platform"] == "gitee"
    assert guide["create_pr_url"].startswith("https://gitee.com/team/agent-repo/pull/new/")
    assert len(calls) == 1 and calls[0][0] == "git" and "push" in calls[0]
