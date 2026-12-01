"""Deterministic comparison insights, RSI issue pool, and on-demand AI attribution."""

from __future__ import annotations

import json
import re
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from ..comparison import numeric

FAILURE_LABELS = {
    "timeout": "超时",
    "crash": "异常崩溃",
    "tool_error": "工具报错",
    "no_patch": "无补丁",
    "verification_failed": "验证未过",
    "unscored": "未评分 / 待评分",
    "passed": "已通过",
}

FAILURE_ORDER = (
    "crash",
    "timeout",
    "tool_error",
    "no_patch",
    "verification_failed",
    "unscored",
)

_TIMEOUT_TOKENS = (
    "timeout",
    "timed out",
    "deadline exceeded",
    "time limit",
    "agenttimeouterror",
    "verifiertimeouterror",
)


def _safe_child(root: Path | None, relative: str | None) -> Path | None:
    if root is None or not relative:
        return None
    try:
        candidate = root / relative
        if candidate.is_symlink():
            return None
        resolved_root = root.resolve()
        resolved = candidate.resolve()
        if not resolved.is_relative_to(resolved_root):
            return None
        return resolved
    except OSError:
        return None


def _exception_text(exc) -> str:
    if isinstance(exc, dict):
        parts = [
            str(exc.get("exception_type") or ""),
            str(exc.get("exception_message") or ""),
            str(exc.get("message") or ""),
        ]
        return " · ".join(part.strip() for part in parts if part and part.strip())
    return str(exc or "").strip()


def _detect_disk_signals(output: Path | None, row: dict) -> tuple[bool, bool, str]:
    """Read bounded read-only trial artifacts to distinguish no_patch vs tool_error."""
    result_path = _safe_child(output, row.get("result"))
    if result_path is None:
        return False, False, ""
    trial_dir = result_path.parent
    patch_path = _safe_child(output, str((trial_dir / "verifier/model.patch").relative_to(output.resolve()))) if trial_dir.resolve().is_relative_to(output.resolve()) else None
    patch_empty = False
    if patch_path and patch_path.is_file():
        try:
            patch_empty = not patch_path.read_text(encoding="utf-8", errors="replace").strip()
        except OSError:
            patch_empty = False

    tool_error = False
    tool_hint = ""
    for rel in ("agent/events.jsonl", "agent/trajectory.json", "agent/driver.log"):
        candidate = trial_dir / rel
        if candidate.is_symlink() or not candidate.is_file():
            continue
        try:
            if not candidate.resolve().is_relative_to(output.resolve()):
                continue
            raw = candidate.read_bytes()[:262144].decode("utf-8", errors="replace")
        except OSError:
            continue
        lower = raw.lower()
        if (
            '"is_error": true' in lower
            or '"is_error":true' in lower
            or '"tool_error"' in lower
            or '"error_type": "tool' in lower
            or '"status": "tool_error"' in lower
            or "tool execution failed" in lower
            or "command failed with exit code" in lower
        ):
            tool_error = True
            tool_hint = f"在 {rel} 中检测到工具调用错误"
            break
    return patch_empty, tool_error, tool_hint


def classify_trial(row: dict, metric: str, score_kind: str, output: Path | None = None) -> dict:
    """Deterministically classify a trial outcome without mutating raw observations."""
    exc = row.get("exception")
    if exc is not None:
        text = _exception_text(exc)
        lower = text.lower()
        if any(token in lower for token in _TIMEOUT_TOKENS):
            return {
                "category": "timeout",
                "label": FAILURE_LABELS["timeout"],
                "reason": text[:240] or "执行超时",
            }
        return {
            "category": "crash",
            "label": FAILURE_LABELS["crash"],
            "reason": text[:240] or "执行过程抛出异常",
        }

    value = (row.get("metrics") or {}).get(metric)
    valid_score = numeric(value) and (score_kind != "resolved" or value in (0, 1))
    if not valid_score:
        return {
            "category": "unscored",
            "label": FAILURE_LABELS["unscored"],
            "reason": "缺少有效评分，未计为成功或失败",
        }

    if (score_kind == "resolved" and value == 1) or (score_kind != "resolved" and value > 0):
        return {
            "category": "passed",
            "label": FAILURE_LABELS["passed"],
            "reason": "已通过评分验证",
        }

    # Explicit trial fields (also convenient for unit tests) or bounded disk inspection
    patch_empty = bool(row.get("patch_empty"))
    tool_error = bool(row.get("tool_errors"))
    tool_hint = str(row.get("tool_error_reason") or "")
    if not patch_empty and not tool_error and output is not None:
        disk_patch_empty, disk_tool_error, disk_hint = _detect_disk_signals(output, row)
        patch_empty = patch_empty or disk_patch_empty
        tool_error = tool_error or disk_tool_error
        tool_hint = tool_hint or disk_hint

    if patch_empty:
        return {
            "category": "no_patch",
            "label": FAILURE_LABELS["no_patch"],
            "reason": "未产出有效代码补丁（model.patch 为空）",
        }
    if tool_error:
        return {
            "category": "tool_error",
            "label": FAILURE_LABELS["tool_error"],
            "reason": tool_hint[:240] or "执行轨迹中存在工具调用报错",
        }
    return {
        "category": "verification_failed",
        "label": FAILURE_LABELS["verification_failed"],
        "reason": f"评分器未通过（{metric}={value}）",
    }


def compute_quadrants(tasks_matrix: dict, left: str, right: str, score_kind: str, attempts: int) -> dict:
    """Compute win/loss/tie four-quadrant breakdown for a pair of agents."""
    binary = score_kind == "resolved" and attempts == 1
    buckets: dict[str, list[str]] = {
        "both_pass": [],
        "left_only": [],
        "right_only": [],
        "both_fail": [],
        "incomplete": [],
    }
    for task, agents in tasks_matrix.items():
        a = agents.get(left) or {}
        b = agents.get(right) or {}
        sa, sb = a.get("score"), b.get("score")
        if sa is None or sb is None:
            buckets["incomplete"].append(task)
        elif binary:
            if sa == 1 and sb == 1:
                buckets["both_pass"].append(task)
            elif sa == 1 and sb != 1:
                buckets["left_only"].append(task)
            elif sa != 1 and sb == 1:
                buckets["right_only"].append(task)
            else:
                buckets["both_fail"].append(task)
        else:
            if sa > sb:
                buckets["left_only"].append(task)
            elif sa < sb:
                buckets["right_only"].append(task)
            elif sa > 0:
                buckets["both_pass"].append(task)
            else:
                buckets["both_fail"].append(task)
    return {
        "left": left,
        "right": right,
        "binary": binary,
        "counts": {k: len(v) for k, v in buckets.items()},
        "tasks": buckets,
    }


def build_efficiency(agents_summary: dict) -> dict:
    """Build per-agent efficiency view without ever turning unknown values into zero."""
    result = {}
    for agent_id, summary in agents_summary.items():
        usage = summary.get("usage") or {}
        metrics = {}
        for field in ("agent_seconds", "input_tokens", "output_tokens", "cost_usd"):
            item = usage.get(field) or {}
            known = item.get("known")
            recorded = item.get("recorded") or 0
            expected = item.get("expected") or 0
            avg = (known / recorded) if (numeric(known) and recorded > 0) else None
            metrics[field] = {
                "total": item.get("total"),
                "known": known,
                "recorded": recorded,
                "expected": expected,
                "avg_per_recorded": round(avg, 4) if avg is not None else None,
                "complete": item.get("total") is not None,
            }
        result[agent_id] = metrics
    return result


def build_issue_pool(experiment: dict, trials: list[dict], summary: dict, trial_diagnostics: dict) -> dict:
    """Automatically surface actionable failure items without spending any model tokens."""
    agents = [a["id"] for a in experiment["agents"]]
    tasks_matrix = summary.get("tasks") or {}
    score_kind = summary.get("score_kind", "metric")
    attempts = summary.get("attempts", 1)

    execution_errors = []
    for row in trials:
        if row.get("exception") is None:
            continue
        tid = row.get("id") or f"{row.get('agent')}:{row.get('trial')}"
        diag = trial_diagnostics.get(tid) or {
            "category": "crash",
            "label": FAILURE_LABELS["crash"],
            "reason": _exception_text(row.get("exception"))[:240],
        }
        execution_errors.append(
            {
                "key": f"err:{row.get('agent')}:{row.get('trial') or tid}",
                "kind": "execution_error",
                "kind_label": "执行异常失败",
                "agent": row.get("agent"),
                "task": row.get("task"),
                "trial": row.get("trial"),
                "trial_id": row.get("id"),
                "trials": [row.get("trial")] if row.get("trial") else [],
                "failure_category": diag["category"],
                "failure_label": diag["label"],
                "reason": diag["reason"],
                "baseline_agents": [],
            }
        )

    baseline_only_passes = []
    if len(agents) >= 2:
        for task, cells in tasks_matrix.items():
            for target in agents:
                target_cell = cells.get(target) or {}
                target_score = target_cell.get("score")
                target_failed = (
                    (score_kind == "resolved" and target_score is not None and target_score < 1)
                    or (score_kind != "resolved" and target_score is not None and target_score <= 0)
                    or bool(target_cell.get("errors"))
                )
                if not target_failed:
                    continue
                winners = []
                for peer in agents:
                    if peer == target:
                        continue
                    peer_cell = cells.get(peer) or {}
                    peer_score = peer_cell.get("score")
                    if peer_score is None:
                        continue
                    if score_kind == "resolved" and attempts == 1:
                        if peer_score == 1:
                            winners.append(peer)
                    elif target_score is not None and peer_score > target_score:
                        winners.append(peer)
                    elif target_score is None and peer_score > 0:
                        winners.append(peer)
                if not winners:
                    continue
                target_trials = target_cell.get("trials") or []
                failing_trials = [
                    t for t in target_trials
                    if t.get("exception") is not None
                    or (t.get("metrics") or {}).get(summary.get("primary_metric")) != 1
                ] or target_trials
                trial_names = [t["trial"] for t in failing_trials if t.get("trial")]
                first_id = failing_trials[0].get("id") if failing_trials else None
                diag = trial_diagnostics.get(first_id) if first_id else None
                baseline_only_passes.append(
                    {
                        "key": f"gap:{target}:{task}",
                        "kind": "baseline_only_pass",
                        "kind_label": "对比基线做对但当前 Agent 单独做错",
                        "agent": target,
                        "task": task,
                        "trial": trial_names[0] if trial_names else None,
                        "trial_id": first_id,
                        "trials": trial_names,
                        "failure_category": diag["category"] if diag else "verification_failed",
                        "failure_label": diag["label"] if diag else FAILURE_LABELS["verification_failed"],
                        "reason": (
                            f"基线 {', '.join(winners)} 通过，{target} 未通过"
                            + (f"（{diag['reason']}）" if diag and diag.get("reason") else "")
                        ),
                        "baseline_agents": winners,
                    }
                )

    return {
        "execution_errors": execution_errors,
        "baseline_only_passes": baseline_only_passes,
        "counts": {
            "execution_errors": len(execution_errors),
            "baseline_only_passes": len(baseline_only_passes),
            "total": len(execution_errors) + len(baseline_only_passes),
        },
    }


def build_insights(experiment: dict, trials: list[dict], summary: dict, output: Path | None = None) -> dict:
    """Compute all deterministic Phase 2 comparison insights (read-only)."""
    metric = summary["primary_metric"]
    score_kind = summary["score_kind"]
    attempts = summary["attempts"]
    agents = [a["id"] for a in experiment["agents"]]

    trial_diagnostics = {}
    per_agent_counts = {agent: Counter() for agent in agents}
    for row in trials:
        agent = row.get("agent")
        if agent not in per_agent_counts:
            continue
        diag = classify_trial(row, metric, score_kind, output=output)
        tid = row.get("id") or f"{agent}:{row.get('trial')}"
        trial_diagnostics[tid] = {
            **diag,
            "agent": agent,
            "task": row.get("task"),
            "trial": row.get("trial"),
            "trial_id": row.get("id"),
        }
        per_agent_counts[agent][diag["category"]] += 1

    failure_distribution = {}
    for agent in agents:
        counts = per_agent_counts[agent]
        failure_distribution[agent] = {
            "categories": {cat: counts.get(cat, 0) for cat in FAILURE_ORDER},
            "passed": counts.get("passed", 0),
            "total_failed": sum(counts.get(cat, 0) for cat in FAILURE_ORDER if cat != "unscored"),
            "unscored": counts.get("unscored", 0),
            "labels": FAILURE_LABELS,
        }

    default_quadrants = (
        compute_quadrants(summary["tasks"], agents[0], agents[1], score_kind, attempts)
        if len(agents) >= 2
        else None
    )

    return {
        "failure_distribution": failure_distribution,
        "failure_labels": FAILURE_LABELS,
        "failure_order": list(FAILURE_ORDER),
        "default_quadrants": default_quadrants,
        "efficiency": build_efficiency(summary["agents"]),
        "issue_pool": build_issue_pool(experiment, trials, summary, trial_diagnostics),
        "trial_diagnostics": trial_diagnostics,
    }


def _strip_json_fences(text: str) -> str:
    cleaned = (text or "").strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```[a-zA-Z0-9_-]*\s*", "", cleaned)
        cleaned = re.sub(r"\s*```$", "", cleaned)
    return cleaned.strip()


def _resolve_insights_model(pool, model_id: str | None = None) -> tuple[dict, str]:
    pool.migrate()
    data = pool._read()
    entry = None
    if model_id:
        entry = next((m for m in data["models"] if m["id"] == model_id), None)
    else:
        for scene in ("diagnosis", "experiment", "improvement"):
            bound_id = data["bindings"].get(scene)
            if bound_id:
                entry = next((m for m in data["models"] if m["id"] == bound_id and m.get("key_ref")), None)
                if entry:
                    break
        if entry is None:
            entry = next((m for m in data["models"] if m.get("key_ref")), None)
    if not entry or not entry.get("key_ref"):
        raise ValueError("尚未配置可用模型或 API Key，请先在「模型设置」中添加并绑定诊断模型。")
    api_key = pool.credential(entry["key_ref"])
    return entry, api_key


def generate_ai_attribution(
    console,
    run_id: str,
    *,
    left_agent: str,
    right_agent: str | None = None,
    confirm_model_call: bool = False,
    model_id: str | None = None,
    opener=None,
    timeout: int = 45,
) -> dict:
    """Generate an on-demand, read-only Chinese attribution summary bound to trial evidence refs."""
    from ..console.safety import redact

    if not confirm_model_call:
        raise ValueError("生成 AI 归因摘要需要显式确认本次模型调用（confirm_model_call=true）。")
    if not console.allow_live:
        raise ValueError("当前服务未开启 --allow-live，无法发起真实模型归因调用。")

    comparison = console.comparison(run_id)
    agents = list(comparison["agents"].keys())
    if left_agent not in comparison["agents"]:
        raise ValueError(f"实验不包含 Agent：{left_agent}")
    if right_agent is not None:
        if right_agent not in comparison["agents"]:
            raise ValueError(f"实验不包含对比基线：{right_agent}")
        if right_agent == left_agent:
            raise ValueError("请选择两个不同的 Agent 进行对比归因。")

    insights = comparison.get("insights") or {}
    quadrants = (
        compute_quadrants(
            comparison["tasks"],
            left_agent,
            right_agent,
            comparison["score_kind"],
            comparison["attempts"],
        )
        if right_agent
        else None
    )

    # Collect bounded evidence samples with authoritative trial IDs / trial names.
    trial_index: dict[str, dict] = {}
    samples = []
    trial_diagnostics = insights.get("trial_diagnostics") or {}
    for tid, info in trial_diagnostics.items():
        if right_agent and info["agent"] not in {left_agent, right_agent}:
            continue
        if not right_agent and info["agent"] != left_agent:
            continue
        link_entry = {
            "trial_id": info.get("trial_id") or tid,
            "trial": info.get("trial") or tid,
            "task": info.get("task"),
            "agent": info.get("agent"),
            "failure_category": info.get("category"),
            "failure_label": info.get("label"),
        }
        trial_index[link_entry["trial_id"]] = link_entry
        if link_entry["trial"]:
            trial_index[link_entry["trial"]] = link_entry
        if info.get("category") != "passed":
            samples.append(
                {
                    "evidence_ref": link_entry["trial_id"],
                    "trial": link_entry["trial"],
                    "task": link_entry["task"],
                    "agent": link_entry["agent"],
                    "failure_category": info.get("category"),
                    "failure_label": info.get("label"),
                    "reason": info.get("reason", "")[:240],
                }
            )

    if not trial_index:
        raise ValueError("当前所选 Agent 尚无已落盘的尝试记录，无法生成归因摘要。")

    samples = samples[:24]
    prompt_context = {
        "run_id": run_id,
        "left_agent": left_agent,
        "right_agent": right_agent,
        "task_count": comparison["task_count"],
        "score_kind": comparison["score_kind"],
        "quadrants": quadrants["counts"] if quadrants else None,
        "left_only_tasks": quadrants["tasks"]["left_only"][:10] if quadrants else [],
        "right_only_tasks": quadrants["tasks"]["right_only"][:10] if quadrants else [],
        "failure_distribution": {
            name: insights.get("failure_distribution", {}).get(name, {}).get("categories")
            for name in ([left_agent, right_agent] if right_agent else [left_agent])
        },
        "failure_samples": samples,
        "valid_evidence_refs": sorted({s["evidence_ref"] for s in samples} or set(trial_index.keys()))[:40],
    }

    entry, api_key = _resolve_insights_model(console.models, model_id=model_id)
    base = entry["api_base"].rstrip("/")
    endpoint = base + "/chat/completions" if base.endswith("/v1") else base + "/v1/chat/completions"

    system_prompt = (
        "你是 Agent Harness 评测归因助手。请严格依据提供的对比统计与失败样本证据，用中文输出简洁、克制的差距归因摘要。\n"
        "硬性要求：\n"
        "1. 只返回严格 JSON，不要包含额外说明文字。\n"
        "2. JSON 结构必须为：{\"summary\": \"中文差距总结\", \"hypotheses\": [{\"title\": \"假设标题\", \"explanation\": \"中文说明\", \"evidence_refs\": [\"来自 valid_evidence_refs 的编号\"]}], \"limitations\": \"证据范围与局限说明\"}。\n"
        "3. 每条假设必须引用至少一个来自 valid_evidence_refs 的真实证据编号，严禁编造编号或夸大未观察到的结论。"
    )
    payload = json.dumps(
        {
            "model": entry["name"],
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": json.dumps(prompt_context, ensure_ascii=False)},
            ],
            "temperature": 0.2,
            "max_tokens": 1200,
        },
        ensure_ascii=False,
    ).encode("utf-8")

    request = Request(
        endpoint,
        data=payload,
        method="POST",
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        },
    )
    http_open = opener or urlopen
    try:
        with http_open(request, timeout=timeout) as response:
            raw_body = response.read(65536).decode("utf-8", errors="replace")
    except HTTPError as exc:
        raise ValueError(f"模型服务返回 HTTP {exc.code}，请检查模型配置与余额后重试。") from None
    except (URLError, TimeoutError, OSError) as exc:
        reason = getattr(exc, "reason", exc)
        raise ValueError(f"无法连接模型服务（{reason}），请检查网络或接口配置。") from None

    try:
        parsed_resp = json.loads(raw_body)
        content = parsed_resp["choices"][0]["message"]["content"]
        parsed = json.loads(_strip_json_fences(content))
    except (ValueError, KeyError, IndexError, TypeError):
        raise ValueError("模型未返回可解析的结构化 JSON 归因结果，请重试。") from None

    if not isinstance(parsed, dict) or not isinstance(parsed.get("summary"), str) or not parsed["summary"].strip():
        raise ValueError("AI 归因结果缺少有效的中文差距总结。")

    raw_hypotheses = parsed.get("hypotheses")
    if not isinstance(raw_hypotheses, list) or not raw_hypotheses:
        raise ValueError("AI 归因结果缺少绑定证据的原因假设。")

    validated_hypotheses = []
    all_links = {}
    for item in raw_hypotheses[:8]:
        if not isinstance(item, dict):
            continue
        title = str(item.get("title") or "").strip()
        explanation = str(item.get("explanation") or "").strip()
        refs = item.get("evidence_refs") or []
        if not title or not explanation or not isinstance(refs, list):
            continue
        valid_refs = []
        links = []
        for ref in refs:
            key = str(ref).strip()
            if key in trial_index and key not in valid_refs:
                valid_refs.append(key)
                link = trial_index[key]
                links.append(link)
                all_links[link["trial_id"]] = link
        if not valid_refs:
            continue
        validated_hypotheses.append(
            {
                "title": console.models.redact(redact(title)),
                "explanation": console.models.redact(redact(explanation)),
                "evidence_refs": valid_refs,
                "evidence_links": links,
            }
        )

    if not validated_hypotheses:
        raise ValueError("AI 归因假设未绑定任何本次实验的有效 trial / trace 证据编号，已拒绝展示。")

    limitations = str(parsed.get("limitations") or "仅基于本次实验已落盘的对比统计与失败样本生成，不替代原始日志与评分器输出。").strip()
    return {
        "read_only": True,
        "run_id": run_id,
        "left_agent": left_agent,
        "right_agent": right_agent,
        "model": entry["name"],
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "summary": console.models.redact(redact(parsed["summary"].strip())),
        "hypotheses": validated_hypotheses,
        "limitations": console.models.redact(redact(limitations)),
        "evidence_links": list(all_links.values()),
        "disclaimer": "AI 归因摘要为只读派生视图，仅供参考；原始日志、模型请求与评分器输出为唯一权威证据。",
    }
