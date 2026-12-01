"""End-to-end verification for Comparable certification: network isolation + path coverage."""

import http.client
import json
import shutil
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from agent_harness_eval.integrations.builder import build
from agent_harness_eval.integrations.conformance import check
from agent_harness_eval.integrations.schema import Recipe
from agent_harness_eval.integrations.store import Releases
from agent_harness_eval.policies.assurance import assess
from agent_harness_eval.policies.model import REQUIRED_PATHS, build_coverage, freeze, verify_usage
from agent_harness_eval.policies.network import probe_enforcement, verify_enforcement
from agent_harness_eval.resources.policy_model import handler as policy_handler
from agent_harness_eval.resources.policy_runtime import normalize
from test_integration_recipe import fixture_recipe
from test_release_build import fake_build, repository


def _model_profile():
    return {
        "name": "shared-model",
        "mode": "mock",
        "max_tokens": 128,
        "policy": {
            "parameters": {"temperature": 0, "top_p": 1},
            "protocols": ["openai-chat"],
            "budget": {"max_requests": 20},
        },
    }


def _write_verified_trial_evidence(agent_dir, policy, *, paths=REQUIRED_PATHS, default_routes=None, egress_blocked=True):
    agent_dir.mkdir(parents=True, exist_ok=True)
    default_routes = [] if default_routes is None else default_routes
    enforcement = {
        "schema_version": 1,
        "policy_digest": policy.digest,
        "default_routes": default_routes,
        "external_egress_blocked": egress_blocked,
        "relay_reachable": True,
        "network_enforced": (default_routes == [] and egress_blocked),
        "probed_at": 1700000000.0,
    }
    (agent_dir / "network-enforcement.json").write_text(json.dumps(enforcement))

    body = normalize(
        {"model": "shared-model", "messages": [{"role": "user", "content": "hi"}]},
        policy.model_dump(mode="json"),
        "openai-chat",
    )
    rows = [
        json.dumps(
            {
                "role": policy.role,
                "policy_digest": policy.digest,
                "protocol": "openai-chat",
                "coverage_path": path,
                "native_body": body,
                "body": body,
            }
        )
        for path in sorted(paths)
    ]
    (agent_dir / "policy-requests.jsonl").write_text("\n".join(rows) + ("\n" if rows else ""))
    coverage = build_coverage(agent_dir, policy)
    report = verify_usage(
        policy,
        {
            "requests": [json.loads(line) for line in rows],
            "coverage": coverage,
            "cost_usd": 0.0,
        },
    )
    (agent_dir / "model-policy-report.json").write_text(json.dumps(report))
    return report


def test_network_probe_and_verifier_reject_default_route_or_tampered_digest(tmp_path):
    route_none = tmp_path / "route-none"
    route_none.write_text("Iface\tDestination\tGateway\tFlags\nlo\t00000000\t00000000\t0001\n")
    route_eth0 = tmp_path / "route-eth0"
    route_eth0.write_text("Iface\tDestination\tGateway\tFlags\neth0\t00000000\t010011AC\t0003\n")

    class QuietHandler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), QuietHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        # Unreachable probe target simulates egress blocked
        isolated = probe_enforcement(
            "digest-a",
            relay_host="127.0.0.1",
            relay_port=port,
            probe_targets=(("127.0.0.1", 1),),
            proc_route=route_none,
        )
        assert isolated["network_enforced"] is True
        assert verify_enforcement(isolated, "digest-a") is True
        assert verify_enforcement(isolated, "digest-b") is False

        with_gateway = probe_enforcement(
            "digest-a",
            relay_host="127.0.0.1",
            relay_port=port,
            probe_targets=(("127.0.0.1", 1),),
            proc_route=route_eth0,
        )
        assert with_gateway["network_enforced"] is False
        assert with_gateway["default_routes"] == ["eth0"]
        assert verify_enforcement(with_gateway, "digest-a") is False

        # Self-declared network_enforced=True with a non-empty default_routes is rejected
        forged = {**with_gateway, "network_enforced": True}
        assert verify_enforcement(forged, "digest-a") is False
    finally:
        server.shutdown()
        server.server_close()


def test_policy_relay_records_coverage_paths_without_altering_role_or_budget(tmp_path):
    policy = freeze(_model_profile(), "agent")

    class FakeUpstream:
        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                _ = self.rfile.read(length)
                payload = json.dumps({"ok": True}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, *args):
                pass

    cls = policy_handler(FakeUpstream, policy.model_dump(mode="json"), policy.digest, tmp_path)
    server = ThreadingHTTPServer(("127.0.0.1", 0), cls)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        for header_val in ("primary", "subagent", "compression", "fallback", "untrusted-path"):
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            conn.request(
                "POST",
                "/v1/chat/completions",
                body=json.dumps({"model": "other", "messages": []}),
                headers={
                    "Content-Type": "application/json",
                    "X-Harness-Coverage-Path": header_val,
                },
            )
            resp = conn.getresponse()
            assert resp.status == 200
            resp.read()
            conn.close()
    finally:
        server.shutdown()
        server.server_close()

    rows = [json.loads(line) for line in (tmp_path / "policy-requests.jsonl").read_text().splitlines()]
    assert [row["coverage_path"] for row in rows] == [
        "primary",
        "subagent",
        "compression",
        "fallback",
        "primary",
    ]
    assert all(row["role"] == "agent" and row["policy_digest"] == policy.digest for row in rows)


def test_assurance_certifies_comparable_only_when_all_raw_evidence_passes(tmp_path):
    model = _model_profile()
    policy = freeze(model, "agent")
    exp = {
        "model": model,
        "agents": [{"id": "agent-a"}],
        "benchmark": {"tasks": ["t1", "t2"]},
        "attempts": 1,
    }

    # Complete verified evidence on both tasks -> comparable=True
    _write_verified_trial_evidence(tmp_path / "jobs/agent-a/t1/agent", policy)
    _write_verified_trial_evidence(tmp_path / "jobs/agent-a/t2/agent", policy)
    ok = assess(tmp_path, exp)
    assert ok["comparable"] is True
    assert ok["agents"]["agent-a"]["comparable"] is True
    assert ok["agents"]["agent-a"]["reasons"] == []

    # Missing one coverage path on t2 -> comparable=False
    _write_verified_trial_evidence(
        tmp_path / "jobs/agent-a/t2/agent", policy, paths={"primary", "subagent", "compression"}
    )
    partial = assess(tmp_path, exp)
    assert partial["comparable"] is False
    assert partial["agents"]["agent-a"]["comparable"] is False
    assert any("路径覆盖不完整" in r for r in partial["agents"]["agent-a"]["reasons"])

    # Restore paths but break network isolation on t2 -> comparable=False
    _write_verified_trial_evidence(
        tmp_path / "jobs/agent-a/t2/agent", policy, default_routes=["eth0"]
    )
    leaked = assess(tmp_path, exp)
    assert leaked["comparable"] is False
    assert any("网络旁路" in r for r in leaked["agents"]["agent-a"]["reasons"])


def test_conformance_earns_comparable_only_with_verified_policy_and_network_evidence(tmp_path):
    source = repository(tmp_path)
    output = tmp_path / "built"
    receipt = build(
        Recipe.model_validate(fixture_recipe()),
        source,
        output,
        recipe_directory=tmp_path,
        executor=fake_build,
    )
    catalog = Releases(tmp_path)
    release = catalog.add(output)
    model = _model_profile()
    policy = freeze(model, "agent")

    run = tmp_path / "run"
    run.mkdir()
    (run / "manifest.json").write_text(
        json.dumps(
            {
                "experiment": {
                    "model": model,
                    "agents": [catalog.agent(receipt["release_id"])],
                    "benchmark": {"tasks": ["a", "b"]},
                    "attempts": 1,
                }
            }
        )
    )
    for task in ("a", "b"):
        trial = run / "jobs/fixture" / task
        agent_dir = trial / "agent"
        agent_dir.mkdir(parents=True)
        (trial / "result.json").write_text(
            json.dumps({"task_name": task, "finished_at": "now", "exception_info": None})
        )
        shutil.copy2(release / "provenance.json", agent_dir / "provenance.json")
        (agent_dir / "agent-result.json").write_text(
            json.dumps({"schema_version": 1, "status": "completed"})
        )
        (agent_dir / "events.jsonl").write_text(
            "\n".join(
                json.dumps({"type": kind})
                for kind in ("model_request", "tool_call", "tool_result")
            )
            + "\n"
        )
        _write_verified_trial_evidence(agent_dir, policy)

    certified = check(release, run)
    assert certified["levels"]["runnable"]["passed"] is True
    assert certified["levels"]["diagnosable"]["passed"] is True
    assert certified["levels"]["comparable"]["passed"] is True
    assert certified["levels"]["comparable"]["reasons"] == []
    assert "jobs/fixture/a/agent/network-enforcement.json" in certified["evidence"]
    assert "jobs/fixture/a/agent/policy-requests.jsonl" in certified["evidence"]
