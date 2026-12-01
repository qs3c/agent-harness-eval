"""Phase 4 tests for TAU-bench plugin, user_simulator role freezing & budget metering, and frozen sampling."""

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import pytest

from agent_harness_eval.benchmarks.commands import dispatch
from agent_harness_eval.benchmarks.registry import resolve
from agent_harness_eval.benchmarks.selection import select
from agent_harness_eval.benchmarks.tau import (
    PINNED_REVISION,
    TauBench,
    canonical_state_hash,
    freeze_user_simulator,
    materialize_tau_task,
    meter_user_simulator,
    pinned_revision,
    prepare_from_specs,
    score_episode,
)
from agent_harness_eval.config import Benchmark, load
from agent_harness_eval.policies.experiment import fingerprint
from agent_harness_eval.policies.model import ModelPolicy
from agent_harness_eval.resources.policy_model import handler


def _sample_specs():
    return [
        {
            "task_id": f"retail_task_{i:02d}",
            "user_id": f"user_{i}",
            "instruction": f"Cancel order #W{1000 + i} and confirm refund amount.",
            "actions": [{"name": "cancel_pending_order", "kwargs": {"order_id": f"#W{1000 + i}"}}],
            "outputs": [f"#W{1000 + i}", "refund"],
            "expected_db_state": {"orders": {f"#W{1000 + i}": {"status": "cancelled"}}},
        }
        for i in range(1, 5)
    ]


def _sim_profile(max_requests=4):
    return {
        "mode": "mock",
        "name": "user-sim-model",
        "api_base": "https://api.example.invalid/v1",
        "api_key_env": "SIM_API_KEY",
        "max_tokens": 256,
        "context_window": 4096,
        "policy": {
            "parameters": {"temperature": 0, "seed": 42},
            "protocols": ["openai-chat"],
            "budget": {"max_requests": max_requests},
        },
    }


def test_tau_plugin_contract_and_registry_resolution(tmp_path):
    tasks_root = tmp_path / "tau-tasks"
    task_paths = [
        materialize_tau_task(spec, tasks_root, domain="retail", revision=PINNED_REVISION)
        for spec in _sample_specs()[:2]
    ]
    # Auto-detect via tau-provenance.json and explicit plugin="tau-bench".
    bench_auto = Benchmark(
        id="tau-bench-retail",
        tasks=task_paths,
        requires={"filesystem", "shell", "tool-calling", "simulated-user"},
        dataset={"name": "sierra-research/tau-bench:retail", "revision": PINNED_REVISION, "split": "test"},
    )
    plugin = resolve(bench_auto)
    assert isinstance(plugin, TauBench)
    assert plugin.id == "tau-bench"
    rev = plugin.resolve(bench_auto)
    assert rev.benchmark_id == "tau-bench-retail"
    assert rev.task_ids == ("retail_task_01", "retail_task_02")
    assert len(rev.task_hashes) == 2

    # Mutable revision rejected.
    bad_bench = Benchmark(
        id="tau-bench-retail",
        plugin="tau-bench",
        tasks=task_paths,
        dataset={"name": "sierra-research/tau-bench:retail", "revision": "main", "split": "test"},
    )
    with pytest.raises(ValueError, match="Git commit SHA"):
        resolve(bad_bench).resolve(bad_bench)

    # CLI benchmark list includes tau-bench.
    listed = dispatch(SimpleNamespace(action="list"))
    assert any(row["id"] == "tau-bench" for row in listed)


def test_tau_scoring_deterministic_and_missing_not_passed():
    spec = _sample_specs()[0]
    expected_hash = canonical_state_hash(spec["expected_db_state"])

    passed = score_episode(
        spec,
        {
            "final_db_hash": expected_hash,
            "messages": [{"role": "assistant", "content": "Order #W1001 cancelled with full refund."}],
            "actions": spec["actions"],
            "turns": 4,
        },
    )
    assert passed["scored"] is True
    assert passed["reward"] == 1.0
    assert passed["db_match"] is True
    assert passed["outputs_match"] is True

    wrong_db = score_episode(
        spec,
        {
            "final_db_state": {"orders": {"#W1001": {"status": "pending"}}},
            "final_response": "Order #W1001 refund processed.",
        },
    )
    assert wrong_db["scored"] is True
    assert wrong_db["reward"] == 0.0
    assert wrong_db["db_match"] is False

    missing_out = score_episode(
        spec,
        {
            "final_db_hash": expected_hash,
            "final_response": "Done.",
        },
    )
    assert missing_out["scored"] is True
    assert missing_out["reward"] == 0.0
    assert missing_out["outputs_match"] is False
    assert missing_out["missing_outputs"] == ["#W1001", "refund"]

    missing_ep = score_episode(spec, None)
    assert missing_ep["scored"] is False
    assert missing_ep["reward"] is None


def test_user_simulator_role_freezing_and_trusted_relay_budget_metering(tmp_path):
    frozen = freeze_user_simulator(_sim_profile(max_requests=2))
    assert frozen["role"] == "user_simulator"
    assert frozen["max_requests"] == 2
    assert frozen["digest"] == freeze_user_simulator(_sim_profile(max_requests=2))["digest"]

    bad_profile = _sim_profile(max_requests=2)
    bad_profile["policy"]["budget"]["hard_cost_usd"] = 1.0
    with pytest.raises(ValueError, match="美元硬上限"):
        freeze_user_simulator(bad_profile)

    policy = ModelPolicy.model_validate(frozen["policy"])
    captured = []

    class Upstream(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            captured.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"{}")

    server = ThreadingHTTPServer(
        ("127.0.0.1", 0),
        handler(SimpleNamespace(Handler=Upstream), frozen["policy"], frozen["digest"], tmp_path),
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        for _ in range(2):
            with urlopen(
                Request(
                    f"http://127.0.0.1:{server.server_port}/v1/chat/completions",
                    json.dumps({"model": "override-attempt", "messages": [{"role": "user", "content": "hi"}]}).encode(),
                ),
                timeout=5,
            ) as resp:
                resp.read()
        with pytest.raises(HTTPError) as exc:
            urlopen(
                Request(
                    f"http://127.0.0.1:{server.server_port}/v1/chat/completions",
                    json.dumps({"messages": []}).encode(),
                ),
                timeout=5,
            )
        assert exc.value.code == 429
    finally:
        server.shutdown()
        server.server_close()
        thread.join()

    assert len(captured) == 2
    assert all(body["model"] == "user-sim-model" and body["temperature"] == 0 for body in captured)

    metered = meter_user_simulator(tmp_path, policy)
    assert metered["role"] == "user_simulator"
    assert metered["policy_digest"] == frozen["digest"]
    assert metered["requests"] == 2
    assert metered["reserved_requests"] == 2
    assert metered["budget_exhausted"] is True
    assert metered["remaining_requests"] == 0
    assert metered["policy_consistent"] is True
    # Raw relay logs without token usage keep token totals as None (never fabricated 0).
    assert metered["total_tokens"] is None


def test_tau_frozen_sampling_reproducibility_and_fingerprint(tmp_path):
    template = load(Path("experiments/controls.json"))
    out1 = tmp_path / "tau-run-1"
    out2 = tmp_path / "tau-run-2"
    r1 = prepare_from_specs(
        _sample_specs(),
        out1,
        template,
        domain="retail",
        revision=PINNED_REVISION,
        user_simulator_profile=_sim_profile(max_requests=12),
        count=2,
        seed=99,
    )
    r2 = prepare_from_specs(
        _sample_specs(),
        out2,
        template,
        domain="retail",
        revision=PINNED_REVISION,
        user_simulator_profile=_sim_profile(max_requests=12),
        count=2,
        seed=99,
    )
    assert r1["user_simulator_policy_digest"] == r2["user_simulator_policy_digest"]
    exp1 = load(Path(r1["config"]))
    exp2 = load(Path(r2["config"]))
    assert [p.name for p in exp1.benchmark.tasks] == [p.name for p in exp2.benchmark.tasks]
    assert exp1.user_simulator is not None
    assert exp1.user_simulator.policy.budget.max_requests == 12

    # Hidden ground truth must not leak into instruction.md.
    instr = (exp1.benchmark.tasks[0] / "instruction.md").read_text(encoding="utf-8")
    assert "expected_db_hash" not in instr
    assert "cancel_pending_order" not in instr

    # Frozen selection materialization via BenchmarkPlugin.materialize is deterministic.
    plugin = resolve(exp1.benchmark)
    sel = select(exp1.benchmark.tasks, count=1, seed=7, dataset=exp1.benchmark.dataset.model_dump())
    mat1 = plugin.materialize(exp1.benchmark.tasks, sel, tmp_path / "mat1")
    mat2 = plugin.materialize(exp1.benchmark.tasks, sel, tmp_path / "mat2")
    assert [p.name for p in mat1] == [p.name for p in mat2]

    # Experiment fingerprint captures user_simulator policy digest.
    fp = fingerprint(exp1.model_dump(mode="json"))
    assert fp["user_simulator_policy_digest"] == r1["user_simulator_policy_digest"]
