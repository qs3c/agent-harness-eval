"""Phase 4 tests for structured Benchmark Catalog API and TAU-bench / PawBench console submission."""

import json
from pathlib import Path

from fastapi.testclient import TestClient

from agent_harness_eval.benchmarks.paw import DEFAULT_DATASET, prepare_from_source
from agent_harness_eval.benchmarks.tau import PINNED_REVISION as TAU_REV
from agent_harness_eval.benchmarks.tau import prepare_from_specs
from agent_harness_eval.config import load
from agent_harness_eval.web import create_app


def _setup_workspace(tmp_path: Path):
    root = tmp_path / "ws"
    (root / "experiments").mkdir(parents=True)
    template = load(Path("experiments/controls.json"))

    # Materialize TAU-bench template
    tau_specs = [
        {
            "task_id": f"retail_{i:02d}",
            "instruction": f"Resolve retail order #{i}.",
            "actions": [],
            "outputs": [f"#{i}"],
            "expected_db_state": {"id": i},
        }
        for i in range(1, 5)
    ]
    prepare_from_specs(
        tau_specs,
        root / "datasets/tau-retail",
        template,
        domain="retail",
        revision=TAU_REV,
        config_output=root / "experiments/tau-bench-retail.json",
    )

    # Materialize PawBench template
    paw_src = tmp_path / "paw-upstream"
    tasks_dir = paw_src / "data" / DEFAULT_DATASET / "tasks"
    tasks_dir.mkdir(parents=True)
    for i in range(1, 4):
        (tasks_dir / f"T00{i}_task.md").write_text(
            f"""---
id: T00{i}_task
name: Paw Task {i}
category: workflow
grading_type: automated
timeout_seconds: 300
---
## Prompt

Write output/result_{i}.txt.

## Automated Checks

```python
from pathlib import Path

def grade(transcript, workspace_path):
    return {{"ok": 1.0 if (Path(workspace_path) / "output/result_{i}.txt").is_file() else 0.0}}
```
""",
            encoding="utf-8",
        )
    prepare_from_source(
        paw_src,
        root / "datasets/paw-v1",
        template,
        config_output=root / "experiments/paw-bench-v1.json",
    )
    return root


def test_benchmark_catalog_lists_all_four_benchmarks_with_metadata_and_readiness(tmp_path):
    root = _setup_workspace(tmp_path)
    app = create_app(root, allow_live=False)
    client = TestClient(app, base_url="http://127.0.0.1:8765")

    res_bench = client.get("/api/benchmarks")
    assert res_bench.status_code == 200
    cards = res_bench.json()["benchmarks"]
    assert [c["id"] for c in cards] == ["swe-bench", "terminal-bench", "tau-bench", "paw-bench"]

    by_id = {c["id"]: c for c in cards}
    assert by_id["tau-bench"]["ready"] is True
    assert by_id["tau-bench"]["default_template_id"] == "tau-bench-retail"
    assert by_id["tau-bench"]["task_count"] == 4
    assert by_id["tau-bench"]["default_sample_count"] == 4  # clamped from 10 to 4
    assert by_id["tau-bench"]["supports_user_simulator"] is True
    assert "多轮交互" in by_id["tau-bench"]["capability_tags"]
    assert by_id["tau-bench"]["resource_estimate"]["minutes_per_task"] > 0

    assert by_id["paw-bench"]["ready"] is True
    assert by_id["paw-bench"]["default_template_id"] == "paw-bench-v1"
    assert by_id["paw-bench"]["task_count"] == 3
    assert by_id["paw-bench"]["default_sample_count"] == 3
    assert "综合规划" in by_id["paw-bench"]["capability_tags"]

    # SWE-bench and Terminal-Bench still appear in catalog with ready=False when not materialized locally.
    assert by_id["swe-bench"]["ready"] is False
    assert by_id["terminal-bench"]["ready"] is False

    # /api/templates also returns benchmarks alongside enriched template rows.
    res_tpl = client.get("/api/templates")
    assert res_tpl.status_code == 200
    body = res_tpl.json()
    assert len(body["benchmarks"]) == 4
    tpl_by_id = {t["id"]: t for t in body["templates"]}
    assert tpl_by_id["tau-bench-retail"]["supports_user_simulator"] is True
    assert tpl_by_id["paw-bench-v1"]["benchmark_key"] == "paw-bench"


def test_console_submission_freezes_tau_user_simulator_budget_and_paw_sampling(tmp_path, monkeypatch):
    root = _setup_workspace(tmp_path)
    app = create_app(root, allow_live=False)
    monkeypatch.setattr("agent_harness_eval.operations.submission.submit_console", lambda console, row: None)
    client = TestClient(app, base_url="http://127.0.0.1:8765")

    # Submit TAU-bench with frozen sample_count + user_simulator_max_requests.
    tau_res = client.post(
        "/api/runs",
        json={
            "template": "tau-bench-retail",
            "name": "tau-sample-run",
            "sample_count": 2,
            "sample_seed": 42,
            "user_simulator_max_requests": 24,
        },
    )
    assert tau_res.status_code == 201, tau_res.text
    tau_detail = tau_res.json()
    assert len(tau_detail["experiment"]["benchmark"]["tasks"]) == 2
    assert tau_detail["experiment"]["user_simulator"]["policy"]["budget"]["max_requests"] == 24

    # Re-submit with same seed -> identical sampled tasks.
    tau_res2 = client.post(
        "/api/runs",
        json={
            "template": "tau-bench-retail",
            "name": "tau-sample-run-2",
            "sample_count": 2,
            "sample_seed": 42,
            "user_simulator_max_requests": 24,
        },
    )
    assert tau_res2.status_code == 201
    t1 = [Path(p).name for p in tau_detail["experiment"]["benchmark"]["tasks"]]
    t2 = [Path(p).name for p in tau_res2.json()["experiment"]["benchmark"]["tasks"]]
    assert t1 == t2

    # Submit PawBench with frozen sample_count.
    paw_res = client.post(
        "/api/runs",
        json={
            "template": "paw-bench-v1",
            "name": "paw-sample-run",
            "sample_count": 2,
            "sample_seed": 11,
        },
    )
    assert paw_res.status_code == 201, paw_res.text
    paw_detail = paw_res.json()
    assert paw_detail["experiment"]["benchmark"]["plugin"] == "paw-bench"
    assert len(paw_detail["experiment"]["benchmark"]["tasks"]) == 2

    # Reject user_simulator options on non-TAU benchmark.
    bad_res = client.post(
        "/api/runs",
        json={
            "template": "paw-bench-v1",
            "name": "paw-bad-sim",
            "user_simulator_max_requests": 10,
        },
    )
    assert bad_res.status_code == 422
    assert "TAU-bench" in bad_res.json()["detail"]
