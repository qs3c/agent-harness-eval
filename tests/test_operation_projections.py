"""Verify direct submission to Commands and authoritative status projection."""

import json

from agent_harness_eval.console import Console
from agent_harness_eval.operations.commands import Commands
from agent_harness_eval.workspace.models import identity


def test_console_detail_reflects_authoritative_commands_control_state(tmp_path):
    (tmp_path / "experiments").mkdir()
    task = tmp_path / "tasks/demo"
    task.mkdir(parents=True)
    (task / "task.toml").write_text('schema_version = "1.4"\n')
    (tmp_path / "experiments/controls.json").write_text(
        json.dumps(
            {
                "name": "controls",
                "benchmark": {"id": "controls", "tasks": [str(task)], "primary_metric": "reward"},
                "agents": [{"id": "oracle", "implementation": "agent_harness_eval.agents.control:Oracle", "version": "1"}],
                "model": {"mode": "offline", "name": "none"},
            }
        )
    )
    console = Console(tmp_path)
    detail = console.submit({"template": "controls"})
    job_id = identity({"operation_key": "console:" + detail["id"]})
    commands = Commands(tmp_path)
    assert commands.query(job_id)["status"] == "queued"

    # Pause via Commands directly without running Manager.project()
    commands.control(job_id, "pause")
    assert console.detail(detail["id"])["status"] == "paused"

    # Resume back to queued
    commands.control(job_id, "resume")
    assert console.detail(detail["id"])["status"] == "queued"

    # Cancel via Commands directly
    commands.control(job_id, "cancel")
    assert console.detail(detail["id"])["status"] == "cancelled"


def test_regrading_submission_directly_registers_grade_command(tmp_path):
    (tmp_path / "experiments").mkdir()
    task = tmp_path / "tasks/demo"
    task.mkdir(parents=True)
    (task / "task.toml").write_text('schema_version = "1.4"\n')
    (tmp_path / "experiments/swe.json").write_text(
        json.dumps(
            {
                "name": "swe-demo",
                "benchmark": {
                    "id": "swe",
                    "tasks": [str(task)],
                    "primary_metric": "reward",
                    "score_kind": "resolved",
                },
                "agents": [{"id": "oracle", "implementation": "agent_harness_eval.agents.control:Oracle", "version": "1"}],
                "model": {"mode": "offline", "name": "none"},
            }
        )
    )
    console = Console(tmp_path)
    detail = console.submit({"template": "swe"})
    output = tmp_path / "artifacts" / detail["directory"]
    output.mkdir(parents=True)
    (output / "manifest.json").write_text(
        json.dumps({"experiment": detail["experiment"], "tasks": {}})
    )
    (output / "batch-state.json").write_text(
        json.dumps({"phase": "completed", "batches": [{"number": 1, "phase": "completed", "tasks": ["demo"]}]})
    )

    grade_job = console.submit_regrading(detail["id"], 1)
    commands = Commands(tmp_path)
    op_id = identity({"operation_key": "grade:" + grade_job["id"]})
    assert commands.query(op_id)["kind"] == "grade"
    assert commands.query(op_id)["payload"]["grade_id"] == grade_job["id"]


def test_rsi_enqueue_directly_registers_rsi_command(tmp_path):
    from agent_harness_eval.rsi.store import Store

    store = Store(tmp_path)
    cand_id = "a" * 32
    candidate_dir = store.path("candidates", cand_id)
    candidate_dir.mkdir(parents=True)
    (candidate_dir / "record.json").write_text(
        json.dumps({"id": cand_id, "phase": "created", "created_at": "2026-10-28T00:00:00Z"})
    )

    action = store.enqueue(cand_id, "improve")
    commands = Commands(tmp_path)
    op_id = identity({"operation_key": "rsi:" + action["id"]})
    assert commands.query(op_id)["kind"] == "rsi"
    assert commands.query(op_id)["payload"]["action_id"] == action["id"]
