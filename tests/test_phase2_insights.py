"""Tests for Phase 2 comparison insights, RSI issue pool, and on-demand AI attribution."""

import io
import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from agent_harness_eval.console import Console
from agent_harness_eval.guardian.evidence import write
from agent_harness_eval.measurement.insights import (
    build_insights,
    classify_trial,
    generate_ai_attribution,
)
from agent_harness_eval.model_pool import ModelInput, ModelPool
from agent_harness_eval.web import create_app


def _make_comparison_run(root: Path, run_name: str = "phase2-run"):
    run_dir = root / "artifacts" / run_name
    tasks = ["task-both", "task-gap-nopatch", "task-gap-tool", "task-timeout", "task-crash"]
    experiment = {
        "name": run_name,
        "agents": [
            {"id": "my-agent", "implementation": "nop", "version": "1"},
            {"id": "baseline-a", "implementation": "oracle", "version": "1"},
        ],
        "attempts": 1,
        "model": {"mode": "live", "name": "deepseek-chat"},
        "benchmark": {
            "id": "swe-sample",
            "primary_metric": "reward",
            "score_kind": "resolved",
            "tasks": [str(root / "tasks" / t) for t in tasks],
        },
        "cpus": 1,
        "memory_mb": 1024,
        "timeout_seconds": 60,
        "concurrency": 1,
        "setup_timeout_seconds": 60,
    }
    write(
        run_dir / "manifest.json",
        {
            "experiment": experiment,
            "tasks": {t: {"sha256": f"hash-{t}"} for t in tasks},
        },
    )

    def add_trial(agent, task, *, reward=None, exc=None, seconds=10.0, in_tok=100, out_tok=50, patch=None, events=None):
        trial_name = f"{task}__{agent}__01"
        tdir = run_dir / "jobs" / agent / trial_name
        result = {
            "task_name": task,
            "started_at": "2026-11-01T00:00:00Z",
            "finished_at": "2026-11-01T00:00:10Z",
            "exception_info": exc,
            "verifier_result": {"rewards": {"reward": reward}} if reward is not None else {},
            "agent_execution": {
                "started_at": "2026-11-01T00:00:00Z",
                "finished_at": f"2026-11-01T00:00:{int(seconds):02d}Z",
            },
            "agent_result": {
                "n_input_tokens": in_tok,
                "n_output_tokens": out_tok,
                "cost_usd": None,
            },
        }
        write(tdir / "result.json", result)
        if patch is not None:
            (tdir / "verifier").mkdir(parents=True, exist_ok=True)
            (tdir / "verifier/model.patch").write_text(patch, encoding="utf-8")
        if events is not None:
            (tdir / "agent").mkdir(parents=True, exist_ok=True)
            (tdir / "agent/events.jsonl").write_text(events, encoding="utf-8")

    # Both pass
    add_trial("my-agent", "task-both", reward=1, seconds=12, in_tok=200, out_tok=80)
    add_trial("baseline-a", "task-both", reward=1, seconds=8, in_tok=150, out_tok=60)

    # Baseline passes, my-agent fails with empty patch (no_patch)
    add_trial("my-agent", "task-gap-nopatch", reward=0, seconds=15, in_tok=300, out_tok=90, patch="   \n")
    add_trial("baseline-a", "task-gap-nopatch", reward=1, seconds=10, in_tok=180, out_tok=70, patch="diff --git a/x b/x\n")

    # Baseline passes, my-agent fails with tool error
    add_trial(
        "my-agent",
        "task-gap-tool",
        reward=0,
        seconds=20,
        in_tok=400,
        out_tok=100,
        patch="diff --git a/x b/x\n",
        events='{"type":"tool_result","is_error":true,"message":"command failed"}\n',
    )
    add_trial("baseline-a", "task-gap-tool", reward=1, seconds=9, in_tok=160, out_tok=60)

    # my-agent times out, baseline fails verification
    add_trial(
        "my-agent",
        "task-timeout",
        reward=None,
        exc={"exception_type": "AgentTimeoutError", "exception_message": "Agent timed out after 60s"},
        seconds=59,
        in_tok=None,
        out_tok=None,
    )
    add_trial("baseline-a", "task-timeout", reward=0, seconds=11, in_tok=170, out_tok=50, patch="diff --git a/x b/x\n")

    # my-agent crashes, baseline unscored
    add_trial(
        "my-agent",
        "task-crash",
        reward=None,
        exc={"exception_type": "RuntimeError", "exception_message": "container exited 137"},
        seconds=5,
        in_tok=50,
        out_tok=10,
    )
    add_trial("baseline-a", "task-crash", reward=None, seconds=7, in_tok=100, out_tok=40)

    return run_dir


def test_deterministic_failure_classification_quadrants_and_issue_pool(tmp_path):
    _make_comparison_run(tmp_path)
    console = Console(tmp_path, allow_live=False)
    runs = console.runs()
    assert len(runs) == 1
    run_id = runs[0]["id"]

    data = console.comparison(run_id)
    insights = data["insights"]

    # Failure distribution covers all 5 categories + unscored without turning unknowns into 0
    my_dist = insights["failure_distribution"]["my-agent"]
    assert my_dist["passed"] == 1
    assert my_dist["categories"]["no_patch"] == 1
    assert my_dist["categories"]["tool_error"] == 1
    assert my_dist["categories"]["timeout"] == 1
    assert my_dist["categories"]["crash"] == 1
    assert my_dist["categories"]["verification_failed"] == 0

    base_dist = insights["failure_distribution"]["baseline-a"]
    assert base_dist["passed"] == 3
    assert base_dist["categories"]["verification_failed"] == 1
    assert base_dist["categories"]["unscored"] == 1

    # Four quadrants for default pair (my-agent vs baseline-a)
    quads = insights["default_quadrants"]
    assert quads["counts"]["both_pass"] == 1
    assert quads["counts"]["right_only"] == 2
    assert set(quads["tasks"]["right_only"]) == {"task-gap-nopatch", "task-gap-tool"}
    assert quads["counts"]["incomplete"] == 2  # task-timeout (my-agent err) & task-crash (both unscored/err)

    # Efficiency keeps unknown totals as None (never zeroed)
    my_eff = insights["efficiency"]["my-agent"]
    assert my_eff["input_tokens"]["total"] is None
    assert my_eff["input_tokens"]["known"] == 950
    assert my_eff["input_tokens"]["recorded"] == 4
    assert my_eff["cost_usd"]["total"] is None
    assert my_eff["cost_usd"]["known"] is None

    # Issue pool automatically surfaces both categories without spending model tokens
    pool = insights["issue_pool"]
    assert pool["counts"]["execution_errors"] == 2
    assert {e["task"] for e in pool["execution_errors"]} == {"task-timeout", "task-crash"}
    assert pool["counts"]["baseline_only_passes"] == 2
    assert {g["task"] for g in pool["baseline_only_passes"]} == {"task-gap-nopatch", "task-gap-tool"}
    assert all(g["agent"] == "my-agent" and g["baseline_agents"] == ["baseline-a"] for g in pool["baseline_only_passes"])


def test_ai_attribution_requires_confirmation_and_live_mode(tmp_path):
    _make_comparison_run(tmp_path)
    app = create_app(tmp_path, allow_live=False)
    client = TestClient(app, base_url="http://127.0.0.1")
    run_id = client.get("/api/runs").json()["runs"][0]["id"]

    # Without confirmation
    r1 = client.post(
        f"/api/runs/{run_id}/comparison/insights-summary",
        json={"left_agent": "my-agent", "right_agent": "baseline-a", "confirm_model_call": False},
    )
    assert r1.status_code == 422
    assert "confirm_model_call" in r1.json()["detail"]

    # Confirmed, but allow_live=False
    r2 = client.post(
        f"/api/runs/{run_id}/comparison/insights-summary",
        json={"left_agent": "my-agent", "right_agent": "baseline-a", "confirm_model_call": True},
    )
    assert r2.status_code == 422
    assert "--allow-live" in r2.json()["detail"]


def test_ai_attribution_binds_evidence_refs_and_rejects_hallucinations(tmp_path):
    _make_comparison_run(tmp_path)
    pool = ModelPool(tmp_path)
    saved = pool.save(ModelInput(label="Diag", name="deepseek-chat", api_key="sk-secret-key-123"))
    pool.bind({"diagnosis": saved["models"][0]["id"]})

    console = Console(tmp_path, allow_live=True)
    run_id = console.runs()[0]["id"]
    comp = console.comparison(run_id)
    valid_tid = comp["tasks"]["task-gap-nopatch"]["my-agent"]["trials"][0]["id"]

    class FakeResp(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    # 1. Valid response with real trial_id and a hallucinated ref (hallucinated ref is filtered out)
    def ok_opener(req, timeout=45):
        payload = {
            "choices": [
                {
                    "message": {
                        "content": json.dumps(
                            {
                                "summary": "my-agent 在 2 道题上落后于 baseline-a，主要表现为空补丁与工具报错。",
                                "hypotheses": [
                                    {
                                        "title": "未生成有效补丁",
                                        "explanation": "在 task-gap-nopatch 中输出了空补丁，导致验证未通过。",
                                        "evidence_refs": [valid_tid, "nonexistent-ref-999"],
                                    }
                                ],
                                "limitations": "仅覆盖本次 5 题样本。",
                            },
                            ensure_ascii=False,
                        )
                    }
                }
            ]
        }
        return FakeResp(json.dumps(payload).encode("utf-8"))

    result = generate_ai_attribution(
        console,
        run_id,
        left_agent="my-agent",
        right_agent="baseline-a",
        confirm_model_call=True,
        opener=ok_opener,
    )
    assert result["read_only"] is True
    assert "sk-secret-key-123" not in json.dumps(result)
    assert len(result["hypotheses"]) == 1
    assert result["hypotheses"][0]["evidence_refs"] == [valid_tid]
    assert result["hypotheses"][0]["evidence_links"][0]["task"] == "task-gap-nopatch"

    # 2. All-hallucinated refs must be rejected
    def bad_opener(req, timeout=45):
        payload = {
            "choices": [
                {
                    "message": {
                        "content": json.dumps(
                            {
                                "summary": "猜测失败原因",
                                "hypotheses": [
                                    {
                                        "title": "编造证据",
                                        "explanation": "引用了不存在的编号",
                                        "evidence_refs": ["fake-trial-id"],
                                    }
                                ],
                            },
                            ensure_ascii=False,
                        )
                    }
                }
            ]
        }
        return FakeResp(json.dumps(payload).encode("utf-8"))

    with pytest.raises(ValueError, match="证据编号"):
        generate_ai_attribution(
            console,
            run_id,
            left_agent="my-agent",
            right_agent="baseline-a",
            confirm_model_call=True,
            opener=bad_opener,
        )
