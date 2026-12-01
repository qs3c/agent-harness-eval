"""Read-model views, comparisons, logs, and regrading controls for the console."""

import fcntl
import hashlib
import json
import math
from pathlib import Path

from ..config import Experiment
from ..report import duration, summarize, task_key
from .safety import now, read_json, read_manifest, redact, safe_file, usable_report


def collect_evidence(console, row):
    from ..guardian.evidence import incident_summary
    from ..usage_view import trial_usage

    path = safe_file(console.artifacts, Path(row["path"]))
    manifest = read_manifest(path)
    report = read_json(path, path / "report.json")
    if not usable_report(report):
        report = None
    completed = 0
    trials = []
    for result in sorted(path.glob("jobs/*/*/result.json")):
        value = read_json(path, result)
        if value and value.get("finished_at") and value.get("task_name"):
            completed += 1
            verifier = value.get("verifier_result") or {}
            if not isinstance(verifier, dict):
                verifier = {}
            metrics = verifier.get("rewards") or {}
            if not isinstance(metrics, dict) or any(
                not isinstance(v, (int, float)) or not math.isfinite(v)
                for v in metrics.values()
            ):
                metrics = {}
            usage = value.get("agent_result") or {}
            if not isinstance(usage, dict):
                usage = {}
            trials.append(
                {
                    "id": hashlib.sha256(
                        str(result.relative_to(path)).encode()
                    ).hexdigest()[:20],
                    "trial": result.parent.name,
                    "result": str(result.relative_to(path)),
                    "agent": result.parent.parent.name,
                    "task": task_key(value),
                    "exception": value.get("exception_info"),
                    "metrics": metrics,
                    "agent_seconds": duration(value.get("agent_execution") or {}),
                    "input_tokens": usage.get("n_input_tokens"),
                    "output_tokens": usage.get("n_output_tokens"),
                    "usage_evidence": trial_usage(result.parent, usage),
                    "cost_usd": usage.get("cost_usd"),
                    "guardian": incident_summary(result.parent),
                }
            )
    if report:
        evidence = {(t["agent"], t["trial"]): t["usage_evidence"] for t in trials}
        for trial in report.get("trials", []):
            trial["usage_evidence"] = evidence.get(
                (trial.get("agent"), trial.get("trial")), {}
            )
    return manifest, report, completed, trials


def report_state(report, expected):
    if not report or report.get("report_errors"):
        return "incomplete"
    agents = report.get("agents", {})
    try:
        if sum(a["recorded"] for a in agents.values()) != expected or any(
            a["missing"] for a in agents.values()
        ):
            return "incomplete"
        if any(a["errors"] or a["scored"] != a["expected"] for a in agents.values()):
            return "failed"
    except (KeyError, TypeError):
        return "incomplete"
    return "completed"


def build_detail(console, run_id):
    row = console.row(run_id)
    exp = json.loads(row["config"])
    expected = len(exp["agents"]) * len(exp["benchmark"]["tasks"]) * exp["attempts"]
    manifest, report, completed, trials = console.evidence(row)
    if row["historical"]:
        row["status"] = console.report_state(report, expected)
    else:
        from ..operations.projections import console_job_state

        authoritative = console_job_state(console.root, run_id)
        if authoritative is not None:
            job_status, job_error = authoritative
            if job_status in {"paused", "pausing", "cancelled"}:
                row["status"] = job_status
            elif job_status == "queued" and row["status"] == "paused":
                row["status"] = "queued"
            elif job_status in {"failed", "interrupted"} and row["status"] in {
                "queued",
                "running",
                "pausing",
                "paused",
            }:
                row["status"] = job_status
                if job_error and not row["error"]:
                    row["error"] = job_error
    batch_state = read_json(Path(row["path"]), Path(row["path"]) / "batch-state.json")
    if (
        row["historical"]
        and batch_state
        and batch_state.get("phase") in {"preparing", "running", "regrading", "cleaning"}
    ):
        runner = batch_state.get("runner", {})
        try:
            process = Path("/proc") / str(int(runner["pid"]))
            start = (process / "stat").read_text().rsplit(")", 1)[1].split()[19]
            command = (
                (process / "cmdline").read_bytes().decode(errors="replace").split("\0")
            )
            output = None
            for index, argument in enumerate(command):
                if argument == "--output":
                    output = command[index + 1]
                elif argument.startswith("--output="):
                    output = argument.removeprefix("--output=")
            # Shared artifacts can be reached through a console's symlink.
            # Compare the actual output directory, not a cmdline substring.
            output_path = Path(output) if output else None
            if output_path is not None and not output_path.is_absolute():
                output_path = (process / "cwd").resolve() / output_path
            row["status"] = (
                "running"
                if start == runner["start_ticks"]
                and output_path is not None
                and output_path.resolve() == Path(row["path"]).resolve()
                else "interrupted"
            )
        except (OSError, ValueError, KeyError, IndexError):
            row["status"] = "interrupted"
    from ..trace_view import decorate

    if row["status"] == "running":
        report = summarize(
            {
                "experiment": exp,
                "tasks": (manifest or {}).get("tasks", {}),
                "evidence_kind": (manifest or {}).get("evidence_kind", ""),
            },
            trials,
        )
        report["live"] = True

    summaries = (report or {}).get("agents", {}).values()
    execution_summary = {
        "finished": (
            row["status"] in {"completed", "failed"}
            and completed == expected
            and console.report_state(report, expected) in {"completed", "failed"}
        ),
        "errors": sum(a["errors"] for a in summaries) if report else None,
        "unscored": (
            max(0, expected - sum(a["scored"] for a in summaries)) if report else None
        ),
    }

    detail = decorate(
        console.root,
        {
            "id": row["id"],
            "name": exp["name"],
            "status": row["status"],
            "created": row["created"],
            "updated": row["updated"],
            "historical": bool(row["historical"]),
            "directory": Path(row["path"]).name,
            "mode": exp["model"]["mode"],
            "benchmark": exp["benchmark"]["id"],
            "dataset": exp["benchmark"].get("dataset"),
            "agents": [a["id"] for a in exp["agents"]],
            "expected": expected,
            "completed": completed,
            "execution_summary": execution_summary,
            "error": row["error"],
            "experiment": exp,
            "batch_state": batch_state,
            "official_regrading": (
                console.regrading_view(Path(row["path"]), batch_state)
                if exp["benchmark"].get("score_kind") == "resolved"
                else None
            ),
            "report": report,
            "trials": trials,
            "task_hashes": {
                k: v.get("sha256")
                for k, v in (manifest or {}).get("tasks", {}).items()
                if isinstance(v, dict)
            },
            "grading": "Harbor 内置评分；不代表官方 SWE 独立复评",
            "trajectory_note": "ATIF 为末次上下文与终态视图，原始事件为完整诊断依据",
        },
    )
    from ..measurement.results import results

    detail["measurement"] = results(
        Path(row["path"]),
        exp,
        detail["trials"],
        row["status"],
        exp["benchmark"].get("score_kind", "metric"),
    )
    if detail["measurement"]["source"] == "official_swe":
        detail["grading"] = "官方 SWE 独立复评为主结果；Harbor 内置评分单独保留"
    detail["states"] = detail["measurement"]["states"]
    return detail


def build_regrading_view(output, state):
    from ..batching import official_regrade_enabled
    from ..regrading import jobs

    queued = jobs(output)
    exp = (read_manifest(output) or {}).get("experiment", {})
    parsed = Experiment.model_validate(exp) if exp else None
    enabled = official_regrade_enabled(parsed, output) if parsed else False
    per_task = len(exp.get("agents", [])) * exp.get("attempts", 1)
    batches = []
    for batch in (state or {}).get("batches", []):
        number = batch["number"]
        progress = read_json(
            output, output / "batches" / f"{number:03d}" / "official/progress.json"
        )
        legacy = read_json(
            output, output / "batches" / f"{number:03d}" / "official/status.json"
        )
        status = batch.get("official_regrade", {}).get("status", "pending")
        if not enabled and status == "pending":
            status = "disabled"
        if legacy and legacy.get("errors"):
            status = "failed"
        if progress:
            status = (
                "completed" if progress["completed"] == progress["total"] else "failed"
            )
        job = queued.get(number)
        if job and (job["status"] in {"queued", "running"} or status != "completed"):
            # Current validated results supersede an older failed task.
            status = job["status"]
        batches.append(
            {
                "number": number,
                "status": status,
                "job": job,
                "progress": progress,
                "eligible": batch["phase"] in {"completed", "failed"},
                "task_count": len(batch["tasks"]),
                "expected_units": len(batch["tasks"]) * per_task,
            }
        )
    return {
        "concurrency": 2,
        "enabled": enabled,
        "supported": bool(parsed and parsed.batch and parsed.batch.prepare_swe),
        "batches": batches,
    }


def set_official_regrading_policy(console, run_id, enabled):
    from ..guardian.evidence import write

    row = console.row(run_id)
    exp = Experiment.model_validate(json.loads(row["config"]))
    if not exp.batch or not exp.batch.prepare_swe:
        raise ValueError("官方 SWE 复评开关仅适用于分批 SWE 实验")
    if type(enabled) is not bool:
        raise ValueError("enabled 必须为布尔值")
    output = safe_file(console.artifacts, Path(row["path"]))
    if not output.is_dir():
        raise ValueError("运行尚未初始化，请在创建实验时设置复评开关")
    folder = output / "operations"
    folder.mkdir(exist_ok=True)
    policy = safe_file(output, folder / "official-regrading.json")
    with (folder / ".policy.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        record = {
            "schema_version": 1,
            "enabled": enabled,
            "time": now(),
            "reason": "用户切换自动官方复评；保留冻结配置及已有评分证据",
        }
        # Append the decision first; the atomic policy file controls subsequent batches.
        history = safe_file(output, folder / "official-regrading-history.jsonl")
        with history.open("a") as log:
            log.write(json.dumps(record, ensure_ascii=False) + "\n")
        write(policy, record)
    return record


def submit_batch_regrading(console, run_id, number):
    from ..operations.commands import Commands
    from ..regrading import enqueue

    row = console.row(run_id)
    output = safe_file(console.artifacts, Path(row["path"]))
    state = read_json(output, output / "batch-state.json")
    if not state or not any(b["number"] == number for b in state.get("batches", [])):
        raise ValueError("批次不存在")
    manifest = read_manifest(output)
    if not manifest or manifest["experiment"]["benchmark"]["score_kind"] != "resolved":
        raise ValueError("仅支持 SWE 官方复评")
    batch = next(b for b in state["batches"] if b["number"] == number)
    if batch["phase"] not in {"completed", "failed"}:
        raise ValueError("该批次尚未结束作答")
    job = enqueue(output, number)
    if state.get("phase") in {"completed", "failed", "interrupted"}:
        Commands(console.root).submit(
            "grade", {"grade_id": job["id"]}, key="grade:" + job["id"]
        )
    return job


def list_runs(console):
    console.import_history()
    with console.connect() as db:
        ids = [r[0] for r in db.execute("SELECT id FROM runs ORDER BY created DESC")]
    result = []
    for run_id in ids:
        try:
            row = console.detail(run_id)
            result.append(
                {
                    k: v
                    for k, v in row.items()
                    if k not in ("experiment", "report", "task_hashes", "trials", "measurement")
                }
            )
        except (ValueError, OSError):
            continue
    return result


def read_run_logs(console, run_id):
    row = console.row(run_id)
    if row["historical"]:
        return (
            "历史运行未保存控制台执行日志。原始证据目录：artifacts/"
            + Path(row["path"]).name
        )
    path = safe_file(console.state, console.state / "logs" / (run_id + ".log"))
    try:
        with path.open("rb") as stream:
            stream.seek(max(0, path.stat().st_size - 32768))
            return (
                console.models.redact(
                    redact(stream.read(32768).decode(errors="replace"))
                )
                or "评测进程正在运行，尚无标准输出。任务进度以已落盘结果为准。"
            )
    except FileNotFoundError:
        return "等待执行日志…"


def build_comparison(console, run_id):
    detail = console.detail(run_id)
    benchmark = detail["experiment"]["benchmark"]
    root = safe_file(console.artifacts, Path(console.row(run_id)["path"]))
    task_names = [Path(t).name for t in benchmark["tasks"]]
    # Historical configs predate score_kind. Only frozen SWE evidence identifies them.
    provenance = [
        read_json(root, root / "tasks" / t / "swe-provenance.json") for t in task_names
    ]
    kind = benchmark.get("score_kind", "metric")
    original = (read_manifest(root) or {}).get("experiment", {}).get("benchmark", {})
    if (
        "score_kind" not in original
        and benchmark["primary_metric"] == "reward"
        and all(p and p.get("instance_id") for p in provenance)
    ):
        kind = "resolved"
    data = detail["measurement"]
    if data["source"] == "harbor":
        # Keep the explicit legacy metric inference for non-official datasets.
        if data.get("score_kind") != kind:
            data["score_kind"] = kind
            from ..measurement.insights import build_insights

            data["insights"] = build_insights(
                detail["experiment"], detail["trials"], data, output=root
            )
    data.update(
        allow_live=console.allow_live,
        run={
            k: detail[k]
            for k in ("id", "name", "status", "mode", "grading", "reviews")
        },
        benchmark={
            "id": benchmark["id"],
            "dataset": benchmark.get("dataset"),
            "evaluation": benchmark.get("evaluation"),
            "task_hashes": detail["task_hashes"],
        },
    )
    return data


def compare_runs(console, left, right):
    a, b = console.detail(left), console.detail(right)
    from ..measurement.comparability import differences

    reasons = differences(a["measurement"], b["measurement"])
    for field, label in [
        ("dataset", "数据集版本 / split"),
        ("evaluation", "评分器 / 环境版本"),
        ("score_kind", "评分口径"),
    ]:
        va, vb = (r["experiment"]["benchmark"].get(field) for r in (a, b))
        if va != vb:
            reasons.append(label + " 不一致")
    datasets = [r["experiment"]["benchmark"].get("dataset") for r in (a, b)]
    if any(d and (not d.get("revision") or not d.get("split")) for d in datasets):
        reasons.append("数据集修订或 split 未记录")
    elif any(not d for d in datasets) and any(
        read_json(
            console.artifacts,
            console.artifacts
            / r["directory"]
            / "tasks"
            / Path(t).name
            / "swe-provenance.json",
        )
        for r in (a, b)
        for t in r["experiment"]["benchmark"]["tasks"]
    ):
        reasons.append("历史 SWE 数据集名称 / 修订 / split 未记录")
    for field, label in [
        ("benchmark", "Benchmark"),
        ("task_hashes", "任务内容哈希"),
    ]:
        if not a[field] or a[field] != b[field]:
            reasons.append(label + " 不一致或缺失")
    for field, label in [
        ("model", "模型配置"),
        ("attempts", "重复次数"),
        ("cpus", "CPU"),
        ("memory_mb", "内存"),
        ("timeout_seconds", "超时"),
        ("concurrency", "并发"),
        ("setup_timeout_seconds", "准备超时"),
    ]:
        if a["experiment"][field] != b["experiment"][field]:
            reasons.append(label + " 不一致")
    if a["experiment"].get("guardian") != b["experiment"].get("guardian"):
        reasons.append("实验守护策略不一致")
    if any(
        t.get("guardian", {}).get("assisted") for r in (a, b) for t in r["trials"]
    ):
        reasons.append("存在外部辅助尝试，不能作为纯自主成绩直接配对")
    if (
        a["experiment"]["benchmark"]["primary_metric"]
        != b["experiment"]["benchmark"]["primary_metric"]
    ):
        reasons.append("主指标不一致")
    if not a["report"] or not b["report"]:
        reasons.append("缺少结果报告")
    if a["status"] != "completed" or b["status"] != "completed":
        reasons.append("存在未完成或异常运行，不能直接配对")
    return {
        "left": a,
        "right": b,
        "compatible": not reasons,
        "differences": reasons,
    }
