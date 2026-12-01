"""Independent Comparable certification from raw policy-relay and network evidence."""

import json
from pathlib import Path

from ..traces import read_lines
from .model import build_coverage, freeze, verify_usage


def assess(output, experiment):
    root = Path(output).resolve()
    expected = len(experiment["benchmark"]["tasks"]) * experiment["attempts"]
    model = experiment.get("model", {})
    policy = freeze(model) if model.get("policy") else None
    agents = {}
    for agent in experiment["agents"]:
        reasons, reports, verified_reports = set(), [], []
        for path in sorted((root / "jobs" / agent["id"]).glob("*/agent/model-policy-report.json")):
            if path.is_symlink() or not path.resolve().is_relative_to(root):
                reasons.add("策略证据路径越界")
                continue
            try:
                report = json.loads(path.read_text())
                if policy is None or report["policy_digest"] != policy.digest:
                    raise ValueError("Policy mismatch")
                reports.append(report)
                reasons.update(report["reasons"])
            except (OSError, ValueError, KeyError):
                reasons.add("策略证据缺失或不匹配")
                continue

            # Never trust a self-reported passed=True flag in model-policy-report.json;
            # independently re-verify raw policy-requests.jsonl and network-enforcement.json.
            agent_dir = path.parent
            requests_path = agent_dir / "policy-requests.jsonl"
            if requests_path.is_symlink() or (
                requests_path.exists() and not requests_path.resolve().is_relative_to(root)
            ):
                reasons.add("策略证据路径越界")
                continue
            raw_requests = read_lines(requests_path) if requests_path.is_file() else []
            coverage = build_coverage(agent_dir, policy)
            independent = verify_usage(
                policy,
                {
                    "requests": raw_requests,
                    "coverage": coverage,
                    "cost_usd": report.get("cost_usd"),
                },
            )
            verified_reports.append(independent)
            if not independent["passed"]:
                reasons.update(independent["reasons"])
                reasons.add("完整子模型路径与网络旁路覆盖尚未认证")

        if not policy:
            reasons.add("历史或兼容路径未启用冻结模型策略")
        if len(reports) != expected:
            reasons.add("模型策略证据尚未覆盖全部计划尝试")
        if expected == 0 or len(verified_reports) != expected or not all(
            item["passed"] for item in verified_reports
        ):
            reasons.add("完整子模型路径与网络旁路覆盖尚未认证")

        observed_consistent = len(reports) == expected and expected > 0 and all(
            report.get("observed_consistent") is True for report in reports
        )
        agent_comparable = (
            policy is not None
            and expected > 0
            and len(reports) == expected
            and len(verified_reports) == expected
            and all(item["passed"] for item in verified_reports)
            and not reasons
        )
        agents[agent["id"]] = {
            "comparable": agent_comparable,
            "observed_consistent": observed_consistent,
            "expected": expected,
            "recorded": len(reports),
            "reasons": sorted(reasons),
        }

    overall_comparable = bool(agents) and all(
        item["comparable"] for item in agents.values()
    )
    scope = (
        "已通过平台独立核验：冻结模型策略、无旁路网络隔离与全部角色/子路径中继覆盖均完整"
        if overall_comparable
        else "成绩可作描述性对照；配置一致和已观察调用一致不等于完整公平性认证"
    )
    return {
        "comparable": overall_comparable,
        "policy_digest": policy.digest if policy else None,
        "agents": agents,
        "scope": scope,
    }
