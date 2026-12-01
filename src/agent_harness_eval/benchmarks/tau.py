"""TAU-bench plugin: multi-turn tool-calling tasks with frozen user_simulator policy and budget metering."""

from __future__ import annotations

import copy
import hashlib
import json
import random
import re
import shlex
import shutil
import tempfile
from pathlib import Path
from typing import Any

from ..config import Experiment, load
from ..policies.budget import Budget
from ..policies.model import ModelPolicy, freeze as freeze_model_policy
from ..provenance import digest, tree_manifest, write_json
from ..traces import read_lines
from .harbor_tasks import HarborTasks

TAUBENCH_REPO = "https://github.com/sierra-research/tau-bench"
PINNED_REVISION = "59a200c6d575d595120f1cb70fea53cef0632f6b"
SUPPORTED_DOMAINS = frozenset({"retail", "airline"})
COMMIT_RE = re.compile(r"^[a-fA-F0-9]{40}(?:[a-fA-F0-9]{24})?$")
TASK_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")


def pinned_revision(revision: str | None) -> str:
    if not revision or not COMMIT_RE.fullmatch(revision):
        raise ValueError(
            "TAU-bench 必须固定到 40/64 位 Git commit SHA，不能使用 latest/main/head 等可变引用"
        )
    return revision.lower()


def canonical_state_hash(state: Any) -> str:
    payload = json.dumps(
        state,
        sort_keys=True,
        ensure_ascii=True,
        separators=(",", ":"),
        allow_nan=False,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def freeze_user_simulator(profile: dict | Any, *, max_requests: int = 64) -> dict:
    """Freeze a user_simulator ModelPolicy with an explicit bounded request budget."""
    raw = (
        profile.model_dump(mode="json")
        if hasattr(profile, "model_dump")
        else json.loads(json.dumps(profile))
    )
    policy_cfg = dict(raw.get("policy") or {})
    budget_cfg = dict(policy_cfg.get("budget") or {})
    if "max_requests" not in budget_cfg:
        budget_cfg["max_requests"] = max_requests
    # Validate budget rules (e.g., hard_cost_usd rejection, positive max_requests).
    Budget.model_validate(budget_cfg)
    policy_cfg["budget"] = budget_cfg
    raw["policy"] = policy_cfg
    policy: ModelPolicy = freeze_model_policy(raw, role="user_simulator")
    return {
        "role": policy.role,
        "policy": policy.model_dump(mode="json"),
        "digest": policy.digest,
        "max_requests": policy.settings.budget.max_requests,
    }


def meter_user_simulator(logs_dir: Path | str, policy: ModelPolicy) -> dict:
    """Meter user_simulator model calls and request budget from trusted relay logs."""
    if policy.role != "user_simulator":
        raise ValueError("Expected a frozen ModelPolicy with role='user_simulator'")
    logs = Path(logs_dir)
    requests_path = logs / "policy-requests.jsonl"
    reservations_path = logs / "policy-reservations.jsonl"

    matched_requests = 0
    mismatched_requests = 0
    reserved_requests = 0
    prompt_tokens = 0
    completion_tokens = 0
    total_tokens = 0
    usage_observed = 0
    usage_missing = 0

    if requests_path.is_file() and not requests_path.is_symlink():
        for row in read_lines(requests_path):
            if row.get("role") != "user_simulator":
                continue
            if row.get("policy_digest") != policy.digest:
                mismatched_requests += 1
                continue
            matched_requests += 1
            usage = row.get("usage")
            if isinstance(usage, dict) and (
                isinstance(usage.get("prompt_tokens"), int)
                or isinstance(usage.get("completion_tokens"), int)
            ):
                usage_observed += 1
                p_tok = usage.get("prompt_tokens")
                c_tok = usage.get("completion_tokens")
                if isinstance(p_tok, int):
                    prompt_tokens += p_tok
                if isinstance(c_tok, int):
                    completion_tokens += c_tok
                t_tok = usage.get("total_tokens")
                if isinstance(t_tok, int):
                    total_tokens += t_tok
                elif isinstance(p_tok, int) and isinstance(c_tok, int):
                    total_tokens += p_tok + c_tok
            else:
                usage_missing += 1

    if reservations_path.is_file() and not reservations_path.is_symlink():
        for row in read_lines(reservations_path):
            if row.get("role") == "user_simulator" and row.get("policy_digest") == policy.digest:
                reserved_requests += 1

    max_requests = policy.settings.budget.max_requests
    effective_count = max(matched_requests, reserved_requests)
    # Never fabricate zero tokens when usage was not observed in raw logs.
    tokens_complete = usage_observed > 0 and usage_missing == 0
    return {
        "role": "user_simulator",
        "policy_digest": policy.digest,
        "max_requests": max_requests,
        "requests": matched_requests,
        "reserved_requests": reserved_requests,
        "mismatched_requests": mismatched_requests,
        "budget_exhausted": effective_count >= max_requests,
        "remaining_requests": max(0, max_requests - effective_count),
        "usage_observed_requests": usage_observed,
        "usage_missing_requests": usage_missing,
        "prompt_tokens": prompt_tokens if tokens_complete else None,
        "completion_tokens": completion_tokens if tokens_complete else None,
        "total_tokens": total_tokens if tokens_complete else None,
        "policy_consistent": mismatched_requests == 0,
    }


def score_episode(task_spec: dict, episode: dict | None) -> dict:
    """Standard TAU-bench deterministic evaluation: final DB state hash + required outputs."""
    if not isinstance(episode, dict):
        return {
            "scored": False,
            "reward": None,
            "reason": "missing_episode_artifact",
            "db_match": None,
            "outputs_match": None,
            "missing_outputs": None,
        }
    if episode.get("error"):
        return {
            "scored": False,
            "reward": None,
            "reason": str(episode["error"]),
            "db_match": None,
            "outputs_match": None,
            "missing_outputs": None,
        }

    expected_hash = task_spec.get("expected_db_hash")
    if expected_hash is None and "expected_db_state" in task_spec:
        expected_hash = canonical_state_hash(task_spec["expected_db_state"])
    actual_hash = episode.get("final_db_hash")
    if actual_hash is None and "final_db_state" in episode:
        actual_hash = canonical_state_hash(episode["final_db_state"])

    if expected_hash is None or actual_hash is None:
        return {
            "scored": False,
            "reward": None,
            "reason": "missing_db_state_hash",
            "db_match": None,
            "outputs_match": None,
            "missing_outputs": None,
        }

    db_match = actual_hash == expected_hash
    required_outputs = [str(item) for item in task_spec.get("outputs", [])]
    messages = episode.get("messages") or []
    assistant_text = "\n".join(
        str(msg.get("content") or "")
        for msg in messages
        if isinstance(msg, dict) and msg.get("role") == "assistant"
    )
    if not assistant_text and isinstance(episode.get("final_response"), str):
        assistant_text = episode["final_response"]

    normalized_text = assistant_text.lower().replace(",", "")
    missing_outputs = [
        expected
        for expected in required_outputs
        if expected.lower().replace(",", "") not in normalized_text
    ]
    outputs_match = len(missing_outputs) == 0
    reward = 1.0 if (db_match and outputs_match) else 0.0
    return {
        "scored": True,
        "reward": reward,
        "db_match": db_match,
        "expected_db_hash": expected_hash,
        "actual_db_hash": actual_hash,
        "outputs_match": outputs_match,
        "missing_outputs": missing_outputs,
        "turns": episode.get("turns"),
        "action_count": len(episode.get("actions") or []),
    }


def _tau_verifier_script() -> str:
    return """#!/usr/bin/env bash
set -euo pipefail
mkdir -p /logs/verifier
python3 - <<'PY'
import hashlib, json
from pathlib import Path

task_spec = json.loads(Path("/tests/tau_task.json").read_text(encoding="utf-8"))
episode_path = Path("/logs/agent/tau-episode.json")
if not episode_path.is_file():
    episode_path = Path("/workspace/tau-episode.json")

def canonical_hash(state):
    return hashlib.sha256(
        json.dumps(state, sort_keys=True, ensure_ascii=True, separators=(",", ":"), allow_nan=False).encode("utf-8")
    ).hexdigest()

if not episode_path.is_file():
    report = {"scored": False, "reward": None, "reason": "missing_episode_artifact"}
    Path("/logs/verifier/tau-grade.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    raise SystemExit(2)

episode = json.loads(episode_path.read_text(encoding="utf-8"))
expected_hash = task_spec.get("expected_db_hash")
if expected_hash is None and "expected_db_state" in task_spec:
    expected_hash = canonical_hash(task_spec["expected_db_state"])
actual_hash = episode.get("final_db_hash")
if actual_hash is None and "final_db_state" in episode:
    actual_hash = canonical_hash(episode["final_db_state"])

if expected_hash is None or actual_hash is None:
    report = {"scored": False, "reward": None, "reason": "missing_db_state_hash"}
    Path("/logs/verifier/tau-grade.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    raise SystemExit(2)

db_match = actual_hash == expected_hash
messages = episode.get("messages") or []
assistant_text = "\\n".join(
    str(m.get("content") or "") for m in messages if isinstance(m, dict) and m.get("role") == "assistant"
)
if not assistant_text and isinstance(episode.get("final_response"), str):
    assistant_text = episode["final_response"]
normalized = assistant_text.lower().replace(",", "")
missing = [o for o in task_spec.get("outputs", []) if str(o).lower().replace(",", "") not in normalized]
outputs_match = not missing
reward = 1.0 if (db_match and outputs_match) else 0.0
report = {
    "scored": True,
    "reward": reward,
    "db_match": db_match,
    "expected_db_hash": expected_hash,
    "actual_db_hash": actual_hash,
    "outputs_match": outputs_match,
    "missing_outputs": missing,
}
Path("/logs/verifier/tau-grade.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
Path("/logs/verifier/reward.txt").write_text(f"{reward}\\n", encoding="utf-8")
PY
"""


def materialize_tau_task(
    task_spec: dict,
    destination: Path,
    *,
    domain: str,
    revision: str = PINNED_REVISION,
    timeout_sec: int = 600,
    network_mode: str = "no-network",
) -> Path:
    """Materialize a TAU-bench task spec into an immutable Harbor task directory."""
    if domain not in SUPPORTED_DOMAINS:
        raise ValueError(f"不支持的 TAU-bench 领域：{domain}；可选：{', '.join(sorted(SUPPORTED_DOMAINS))}")
    revision = pinned_revision(revision)
    task_id = str(task_spec.get("task_id") or "").strip()
    if not task_id or not TASK_NAME_RE.fullmatch(task_id):
        raise ValueError(f"无效的 TAU-bench 任务 ID：{task_id!r}")
    instruction = str(task_spec.get("instruction") or "").strip()
    if not instruction:
        raise ValueError(f"TAU-bench 任务缺少 instruction：{task_id}")

    task_dir = Path(destination) / task_id
    if task_dir.exists():
        raise FileExistsError(f"目标任务目录已存在：{task_dir}")
    (task_dir / "environment").mkdir(parents=True, exist_ok=False)
    (task_dir / "tests").mkdir(parents=True, exist_ok=False)

    # Only the user-visible task prompt is written to instruction.md.
    # Ground-truth actions, expected DB hash, and outputs remain hidden under tests/.
    (task_dir / "instruction.md").write_text(
        f"# TAU-bench ({domain}) — {task_id}\n\n{instruction}\n",
        encoding="utf-8",
    )
    (task_dir / "environment/Dockerfile").write_text(
        "FROM python:3.12-slim\nWORKDIR /workspace\n",
        encoding="utf-8",
    )
    (task_dir / "task.toml").write_text(
        "\n".join(
            [
                'version = "1.0"',
                "",
                "[metadata]",
                f'benchmark = "tau-bench"',
                f'domain = "{domain}"',
                f'task_id = "{task_id}"',
                "",
                "[agent]",
                f"timeout_sec = {int(timeout_sec)}",
                f'network_mode = "{network_mode}"',
                "",
                "[verifier]",
                "timeout_sec = 120",
                "",
                "[environment]",
                "cpus = 2",
                "memory_mb = 2048",
                "storage_mb = 4096",
                "",
            ]
        ),
        encoding="utf-8",
    )

    hidden_spec = {
        "task_id": task_id,
        "domain": domain,
        "user_id": task_spec.get("user_id"),
        "actions": task_spec.get("actions", []),
        "outputs": task_spec.get("outputs", []),
        "expected_db_hash": task_spec.get("expected_db_hash")
        or (
            canonical_state_hash(task_spec["expected_db_state"])
            if "expected_db_state" in task_spec
            else None
        ),
    }
    write_json(task_dir / "tests/tau_task.json", hidden_spec)
    test_sh = task_dir / "tests/test.sh"
    test_sh.write_text(_tau_verifier_script(), encoding="utf-8")
    test_sh.chmod(0o755)

    write_json(
        task_dir / "tau-provenance.json",
        {
            "benchmark": "tau-bench",
            "repository": TAUBENCH_REPO,
            "revision": revision,
            "domain": domain,
            "task_id": task_id,
            "task_spec_sha256": digest(task_dir / "tests/tau_task.json"),
            "verifier_sha256": digest(test_sh),
        },
    )
    return task_dir


def prepare_from_specs(
    task_specs: list[dict],
    destination: Path,
    template: Experiment,
    *,
    domain: str = "retail",
    revision: str = PINNED_REVISION,
    user_simulator_profile: dict | None = None,
    user_simulator_max_requests: int = 64,
    config_output: Path | None = None,
    count: int | None = None,
    seed: int = 20261017,
) -> dict:
    """Materialize a pinned TAU-bench subset with frozen user_simulator role & experiment.json."""
    revision = pinned_revision(revision)
    if domain not in SUPPORTED_DOMAINS:
        raise ValueError(f"不支持的 TAU-bench 领域：{domain}")
    if not task_specs:
        raise ValueError("TAU-bench 任务列表为空")
    destination = Path(destination).resolve()
    config_output = (config_output or destination / "experiment.json").resolve()
    if destination.exists() or config_output.exists():
        raise FileExistsError("目标已存在；请选择新目录和配置路径，禁止覆盖已有实验输入")
    if count is not None and (type(count) is not int or count < 1):
        raise ValueError("count 必须为正整数")

    by_id = {}
    for spec in task_specs:
        tid = str(spec.get("task_id") or "").strip()
        if not tid or not TASK_NAME_RE.fullmatch(tid):
            raise ValueError(f"无效任务 ID：{tid!r}")
        if tid in by_id:
            raise ValueError(f"任务 ID 重复：{tid}")
        by_id[tid] = spec

    candidates = sorted(by_id)
    if count is not None:
        if count > len(candidates):
            raise ValueError("count 超过可选任务数")
        candidates = sorted(random.Random(seed).sample(candidates, count))

    frozen_sim = None
    if user_simulator_profile is not None:
        frozen_sim = freeze_user_simulator(
            user_simulator_profile, max_requests=user_simulator_max_requests
        )

    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".tau-bench-", dir=destination.parent) as tmp:
        stage = Path(tmp) / "dataset"
        stage.mkdir()
        records = {}
        for tid in candidates:
            task_dir = materialize_tau_task(
                by_id[tid],
                stage,
                domain=domain,
                revision=revision,
                network_mode="no-network" if template.model.mode == "mock" else "public",
            )
            inv = tree_manifest(task_dir)
            records[tid] = {"sha256": inv["sha256"], "files": inv["files"]}

        selection = {
            "schema_version": 1,
            "benchmark": "tau-bench",
            "repository": TAUBENCH_REPO,
            "revision": revision,
            "domain": domain,
            "seed": seed,
            "upstream_task_count": len(by_id),
            "selected_task_count": len(candidates),
            "full_dataset": len(candidates) == len(by_id),
            "user_simulator_policy_digest": frozen_sim["digest"] if frozen_sim else None,
            "user_simulator_max_requests": frozen_sim["max_requests"] if frozen_sim else None,
            "tasks": records,
        }
        write_json(stage / "selection.json", selection)

        exp_data = template.model_dump(mode="json")
        exp_data["name"] = f"tau-bench-{domain}-{revision[:8]}"
        exp_data["benchmark"] = {
            "id": f"tau-bench-{domain}",
            "plugin": "tau-bench",
            "tasks": [str(destination / tid) for tid in candidates],
            "requires": ["filesystem", "shell"],
            "primary_metric": "reward",
            "score_kind": "resolved",
            "dataset": {
                "name": f"sierra-research/tau-bench:{domain}",
                "revision": revision,
                "split": "test",
            },
            "evaluation": {
                "name": "TAU-bench deterministic DB state & output verifier",
                "version": revision[:12],
                "environment": "Harbor Docker; hidden verifier in tests/; user_simulator role isolated & budgeted",
            },
        }
        if user_simulator_profile is not None:
            sim_model = copy.deepcopy(user_simulator_profile)
            sim_model.setdefault("policy", {})
            sim_model["policy"].setdefault("budget", {})
            sim_model["policy"]["budget"].setdefault("max_requests", user_simulator_max_requests)
            exp_data["user_simulator"] = sim_model
        if exp_data.get("batch") is not None:
            exp_data["batch"]["prepare_swe"] = False
            exp_data["batch"]["official_regrade"] = False

        validation = copy.deepcopy(exp_data)
        validation["benchmark"]["tasks"] = [str(stage / tid) for tid in candidates]
        write_json(Path(tmp) / "validate.json", validation)
        load(Path(tmp) / "validate.json", validate_agent_artifacts=False)

        config_output.parent.mkdir(parents=True, exist_ok=True)
        if config_output == destination / "experiment.json":
            write_json(stage / "experiment.json", exp_data)
            stage.rename(destination)
        else:
            with config_output.open("x", encoding="utf-8") as handle:
                try:
                    stage.rename(destination)
                    handle.write(json.dumps(exp_data, ensure_ascii=False, indent=2) + "\n")
                except BaseException:
                    config_output.unlink()
                    raise

    return {
        "dataset": str(destination),
        "config": str(config_output),
        "domain": domain,
        "revision": revision,
        "selected": len(candidates),
        "upstream": len(by_id),
        "user_simulator_policy_digest": frozen_sim["digest"] if frozen_sim else None,
    }


class TauBench(HarborTasks):
    id = "tau-bench"
    supported = frozenset({"filesystem", "shell", "tool-calling", "simulated-user"})

    def validate(self, benchmark):
        super().validate(benchmark)
        if benchmark.dataset and benchmark.dataset.revision:
            pinned_revision(benchmark.dataset.revision)

    def collect(self, output):
        return super().collect(output)
