import io
import json
import subprocess
from urllib.error import HTTPError, URLError

import pytest
from fastapi.testclient import TestClient

from agent_harness_eval.console import Console
from agent_harness_eval.console.submission import classify_template, list_templates
from agent_harness_eval.integrations.checkout import preflight_source
from agent_harness_eval.integrations.sources import repository
from agent_harness_eval.model_pool import ModelInput, ModelPool
from agent_harness_eval.platform_agents.runtime import (
    perform as perform_runtime,
    prepare_runtime,
    queue_prepare_runtime,
    runtime_status,
)
from agent_harness_eval.web import create_app


def _git(path, *args):
    return subprocess.check_output(["git", "-C", str(path), *args], text=True).strip()


def _init_repo(path):
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", "-b", "main", str(path)], check=True)
    (path / "agent.py").write_text("print('ok')\n", encoding="utf-8")
    _git(path, "add", ".")
    _git(path, "-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-qm", "init")
    return _git(path, "rev-parse", "HEAD")


class _FakeResponse:
    def __init__(self, status: int, body: dict):
        self.status = status
        self._body = json.dumps(body).encode("utf-8")

    def read(self, _limit=-1):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def test_platform_runtime_prepare_status_and_idempotent_queue(tmp_path):
    dockerfile = tmp_path / "integrations/rsi/Dockerfile"
    dockerfile.parent.mkdir(parents=True, exist_ok=True)
    dockerfile.write_text("FROM scratch\n", encoding="utf-8")

    before = runtime_status(tmp_path)
    assert before["ready"] is False
    assert before["dockerfile_present"] is True
    assert before["active_job"] is None

    first_job = queue_prepare_runtime(tmp_path)
    second_job = queue_prepare_runtime(tmp_path)
    assert first_job["kind"] == "platform-runtime"
    assert second_job["id"] == first_job["id"]
    assert runtime_status(tmp_path)["active_job"]["id"] == first_job["id"]

    with pytest.raises(ValueError, match="Manager ownership"):
        perform_runtime(tmp_path, first_job["id"])

    calls = []
    record = prepare_runtime(
        tmp_path,
        runner=lambda argv, check=True: calls.append(argv),
        output_runner=lambda argv, text=True: "sha256:" + "a" * 64 + "\n",
    )
    assert record == {"schema_version": 1, "image": "sha256:" + "a" * 64}
    assert calls and calls[0][:3] == ["docker", "build", "-t"]
    after = runtime_status(tmp_path)
    assert after["ready"] is True
    assert after["image"] == "sha256:" + "a" * 64


def test_runtime_prepare_and_executors_api(tmp_path):
    dockerfile = tmp_path / "integrations/rsi/Dockerfile"
    dockerfile.parent.mkdir(parents=True, exist_ok=True)
    dockerfile.write_text("FROM scratch\n", encoding="utf-8")

    client = TestClient(create_app(tmp_path), base_url="http://localhost")
    headers = {"Origin": "http://localhost"}

    exec_before = client.get("/api/integrations/executors")
    assert exec_before.status_code == 200
    assert exec_before.json()["runtime"]["ready"] is False

    queued = client.post("/api/integrations/runtime/prepare", headers=headers, json={})
    assert queued.status_code == 202, queued.text
    payload = queued.json()
    assert payload["job"]["kind"] == "platform-runtime"
    assert payload["runtime"]["active_job"]["id"] == payload["job"]["id"]


def test_model_probe_success_errors_redaction_and_reset(tmp_path):
    pool = ModelPool(tmp_path)
    saved = pool.save(ModelInput(label="DeepSeek", name="deepseek-chat", api_key="sk-secret-value-123"))
    model_id = saved["models"][0]["id"]

    # Successful minimal probe
    ok_result = pool.probe(
        model_id,
        opener=lambda req, timeout=15: _FakeResponse(200, {"id": "cmpl-1", "choices": [{"message": {"content": "hi"}}]}),
    )
    assert ok_result["probe"]["ok"] is True
    assert ok_result["probe"]["category"] == "ok"
    assert ok_result["models"][0]["last_probe"]["ok"] is True
    assert "sk-secret-value-123" not in json.dumps(ok_result)

    # Editing only label preserves last_probe
    pool.save(ModelInput(label="DeepSeek Renamed", name="deepseek-chat"), model_id)
    assert pool.public()["models"][0]["last_probe"]["ok"] is True

    # Editing model name clears stale last_probe
    pool.save(ModelInput(label="DeepSeek Renamed", name="deepseek-reasoner"), model_id)
    assert "last_probe" not in pool.public()["models"][0]

    # Auth error (401)
    def raise_401(req, timeout=15):
        raise HTTPError(req.full_url, 401, "Unauthorized", {}, io.BytesIO(b"bad key"))

    auth_res = pool.probe(model_id, opener=raise_401)
    assert auth_res["probe"]["ok"] is False
    assert auth_res["probe"]["category"] == "auth_error"
    assert "API Key" in auth_res["probe"]["message"]

    # Network error redacts any leaked secret
    def raise_net(req, timeout=15):
        raise URLError("proxy failed for sk-secret-value-123")

    net_res = pool.probe(model_id, opener=raise_net)
    assert net_res["probe"]["ok"] is False
    assert net_res["probe"]["category"] == "network_error"
    assert "sk-secret-value-123" not in net_res["probe"]["message"]
    assert "[REDACTED]" in net_res["probe"]["message"]


def test_model_probe_api_endpoint(tmp_path, monkeypatch):
    pool = ModelPool(tmp_path)
    model_id = pool.save(ModelInput(label="Fixture", name="fixed", api_key="sk-test-api"))["models"][0]["id"]
    monkeypatch.setattr(
        "agent_harness_eval.model_pool.urlopen",
        lambda req, timeout=15: _FakeResponse(200, {"choices": [{"text": "ok"}]}),
    )
    client = TestClient(create_app(tmp_path), base_url="http://localhost")
    resp = client.post(f"/api/models/{model_id}/probe", headers={"Origin": "http://localhost"}, json={})
    assert resp.status_code == 200, resp.text
    assert resp.json()["probe"]["ok"] is True


def test_repository_supports_github_gitee_gitlab_and_rejects_unsafe():
    assert repository("https://github.com/Owner/Repo") == "https://github.com/owner/repo.git"
    assert repository("https://gitee.com/Org/My-Agent.git") == "https://gitee.com/org/my-agent.git"
    assert repository("https://gitlab.com/group/subgroup/agent") == "https://gitlab.com/group/subgroup/agent.git"
    with pytest.raises(ValueError, match="凭据"):
        repository("https://token@github.com/owner/repo")
    with pytest.raises(ValueError, match="GitHub"):
        repository("https://example.invalid/owner/repo")


def test_preflight_remote_classifications():
    # Reachable Gitee repo
    ok = preflight_source(
        "https://gitee.com/example/agent",
        "main",
        runner=lambda argv, **kw: subprocess.CompletedProcess(argv, 0, stdout="a" * 40 + "\trefs/heads/main\n", stderr=""),
    )
    assert ok["ok"] is True
    assert ok["source_type"] == "gitee"
    assert ok["resolved_sha"] == "a" * 40

    # Private repo auth failure
    auth = preflight_source(
        "https://github.com/example/private-agent",
        "main",
        runner=lambda argv, **kw: subprocess.CompletedProcess(argv, 128, stdout="", stderr="fatal: could not read Username for 'https://github.com': terminal prompts disabled"),
    )
    assert auth["ok"] is False
    assert auth["category"] == "auth_required"
    assert any("私有仓库" in tip for tip in auth["suggestions"])

    # Network timeout
    def timeout_runner(argv, **kw):
        raise subprocess.TimeoutExpired(argv, 15)

    net = preflight_source("https://github.com/example/agent", "main", runner=timeout_runner)
    assert net["ok"] is False
    assert net["category"] == "network_error"
    assert any("Gitee" in tip for tip in net["suggestions"])

    # Ref not found (exit code 2 with empty stderr)
    missing_ref = preflight_source(
        "https://gitlab.com/org/agent",
        "nonexistent",
        runner=lambda argv, **kw: subprocess.CompletedProcess(argv, 2, stdout="", stderr=""),
    )
    assert missing_ref["ok"] is False
    assert missing_ref["category"] == "ref_not_found"

    # SSH URL
    ssh = preflight_source("git@github.com:example/agent.git")
    assert ssh["ok"] is False
    assert ssh["category"] == "ssh_not_supported"


def test_preflight_local_paths_and_api_readonly(tmp_path):
    # Relative path
    rel = preflight_source("relative/agent")
    assert rel["ok"] is False and rel["category"] == "invalid_local_path"

    # Non-existent path
    missing = preflight_source(str(tmp_path / "does-not-exist"))
    assert missing["ok"] is False and missing["category"] == "path_not_found"

    # Non-git directory
    plain = tmp_path / "plain-dir"
    plain.mkdir()
    non_git = preflight_source(str(plain))
    assert non_git["ok"] is False and non_git["category"] == "not_git_repo"
    assert any("git init" in tip for tip in non_git["suggestions"])

    # Valid git repo + dirty warning + missing ref
    repo = tmp_path / "local-agent"
    sha = _init_repo(repo)
    clean = preflight_source(str(repo), "main")
    assert clean["ok"] is True
    assert clean["resolved_sha"] == sha
    assert clean["warnings"] == []

    (repo / "dirty.txt").write_text("uncommitted\n", encoding="utf-8")
    dirty = preflight_source(str(repo), "main")
    assert dirty["ok"] is True
    assert len(dirty["warnings"]) == 1

    bad_ref = preflight_source(str(repo), "develop")
    assert bad_ref["ok"] is False
    assert bad_ref["category"] == "ref_not_found"
    assert any("main" in tip for tip in bad_ref["suggestions"])

    # API endpoint is read-only (does not create .workspace)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    client = TestClient(create_app(workspace), base_url="http://localhost")
    resp = client.post("/api/integrations/preflight", headers={"Origin": "http://localhost"}, json={"repository": str(repo), "ref": "main"})
    assert resp.status_code == 200
    assert resp.json()["ok"] is True
    assert not (workspace / ".workspace").exists()


def test_template_classification_hides_controls_and_dated_legacy(tmp_path):
    assert classify_template("controls", "file-smoke")["tier"] == "self_check"
    assert classify_template("controls", "file-smoke")["hidden_by_default"] is True
    assert classify_template("swe-four-agent-new-30-20261017", "swe-verified")["tier"] == "legacy"
    assert classify_template("swe-four-agent-new-30-20261017", "swe-verified")["hidden_by_default"] is True
    assert classify_template("terminal-bench-four-agent-cpu30", "terminal-bench")["tier"] == "benchmark"
    assert classify_template("terminal-bench-four-agent-cpu30", "terminal-bench")["hidden_by_default"] is False

    # Verify dual-source template listing in an isolated data directory (builtin + user overrides)
    user_exp = tmp_path / "experiments"
    user_exp.mkdir()
    sample = {
        "name": "legacy-dated",
        "agents": [{"id": "nop", "implementation": "nop", "version": "harbor-0.24.0"}],
        "benchmark": {"id": "web-smoke", "tasks": ["../tasks/placeholder"]},
    }
    (user_exp / "four-agent-live-smoke-20261017.json").write_text(json.dumps(sample))
    bench_sample = {
        **sample,
        "name": "tb-custom",
        "benchmark": {"id": "terminal-bench", "tasks": ["../tasks/placeholder"]},
    }
    (user_exp / "terminal-bench-custom.json").write_text(json.dumps(bench_sample))

    rows = {row["id"]: row for row in list_templates(Console(tmp_path))}
    assert rows["controls"]["origin"] == "builtin"
    assert rows["controls"]["tier"] == "self_check"
    assert rows["controls"]["hidden_by_default"] is True
    assert rows["four-agent-live-smoke-20261017"]["origin"] == "user"
    assert rows["four-agent-live-smoke-20261017"]["tier"] == "legacy"
    assert rows["four-agent-live-smoke-20261017"]["hidden_by_default"] is True
    assert rows["terminal-bench-custom"]["origin"] == "user"
    assert rows["terminal-bench-custom"]["tier"] == "benchmark"
    assert rows["terminal-bench-custom"]["hidden_by_default"] is False
