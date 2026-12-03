"""Template discovery, submission validation, and input freezing for the console."""

import json
import os
import re
import shutil
import uuid
from pathlib import Path
from typing import Literal

from pydantic import Field

from ..config import Experiment, Strict, load
from ..paths import builtin_assets_dir
from ..provenance import validate_tree, write_json
from .safety import now, read_json, safe_file

DATED_TEMPLATE_RE = re.compile(r"-\d{8}$")


BENCHMARK_CATALOG = (
    {
        "id": "swe-bench",
        "name": "SWE-bench",
        "plugin": "swe",
        "summary": "代码仓库级真实 Issue 缺陷修复，支持 Harbor 容器执行与官方复评。",
        "capability_tags": ["代码修复", "仓库级调试", "补丁验证"],
        "default_sample_count": 10,
        "resource_estimate": {
            "cpus": 2,
            "memory_mb": 4096,
            "disk_gib_per_task": 2.0,
            "minutes_per_task": 8,
            "note": "参考预估，实际受仓库镜像大小与测试集耗时影响",
        },
        "source_repo": "princeton-nlp/SWE-bench_Verified",
        "pinned_revision": None,
        "supports_user_simulator": False,
        "prepare_hint": "使用 swe-instrument / 分批模板准备本地 SWE-bench 任务目录",
    },
    {
        "id": "terminal-bench",
        "name": "Terminal-Bench",
        "plugin": "harbor-tasks",
        "summary": "Linux 终端命令、系统排错与脚本自动化评测，保留上游逐题 verifier。",
        "capability_tags": ["终端操作", "系统排错", "脚本自动化"],
        "default_sample_count": 10,
        "resource_estimate": {
            "cpus": 2,
            "memory_mb": 4096,
            "disk_gib_per_task": 1.5,
            "minutes_per_task": 5,
            "note": "参考预估，CPU 子集按各题 task.toml 限额执行",
        },
        "source_repo": "terminal-bench@2.0",
        "pinned_revision": "2.0",
        "supports_user_simulator": False,
        "prepare_hint": "uv run agent-harness-eval terminal-bench-prepare --dataset terminal-bench@2.0 --cpu-only ...",
    },
    {
        "id": "tau-bench",
        "name": "TAU-bench",
        "plugin": "tau-bench",
        "summary": "多轮用户交互与领域工具调用基准（retail / airline），打通 user_simulator 角色冻结与请求预算计量。",
        "capability_tags": ["多轮交互", "工具调用", "用户模拟"],
        "default_sample_count": 10,
        "resource_estimate": {
            "cpus": 2,
            "memory_mb": 2048,
            "disk_gib_per_task": 0.5,
            "minutes_per_task": 4,
            "note": "参考预估，含 Agent 与 user_simulator 双向模型调用",
        },
        "source_repo": "https://github.com/sierra-research/tau-bench",
        "pinned_revision": "59a200c6d575d595120f1cb70fea53cef0632f6b",
        "supports_user_simulator": True,
        "prepare_hint": "通过 benchmarks.tau.prepare_from_specs 物化固定修订版 TAU-bench 题集",
    },
    {
        "id": "paw-bench",
        "name": "PawBench",
        "plugin": "paw-bench",
        "summary": "综合 Agentic 工作流、文件/多模态处理与长程规划基准，锁定 agentscope-ai/PawBench 修订版本与原生 verifier。",
        "capability_tags": ["综合规划", "Agentic 工作流", "工具调用"],
        "default_sample_count": 10,
        "resource_estimate": {
            "cpus": 2,
            "memory_mb": 4096,
            "disk_gib_per_task": 1.0,
            "minutes_per_task": 6,
            "note": "参考预估，混合评分题需显式启用判分模型后方计入总分",
        },
        "source_repo": "https://github.com/agentscope-ai/PawBench",
        "pinned_revision": "0f794a8bb6c27aa9ee4091b2691fa30e4ed9cc8f",
        "supports_user_simulator": False,
        "prepare_hint": "通过 benchmarks.paw.prepare_from_source 从锁定 commit 物化 PawBench 题集",
    },
)
BENCHMARK_BY_ID = {entry["id"]: entry for entry in BENCHMARK_CATALOG}


def benchmark_key(benchmark_id: str) -> str | None:
    lower = (benchmark_id or "").lower()
    if lower.startswith("swe"):
        return "swe-bench"
    if lower.startswith("terminal-bench"):
        return "terminal-bench"
    if lower.startswith("tau"):
        return "tau-bench"
    if lower.startswith("paw"):
        return "paw-bench"
    return None


def classify_template(template_id: str, benchmark_id: str):
    if benchmark_id == "file-smoke":
        tier = "self_check"
        label = "接入自检 (controls)"
    elif DATED_TEMPLATE_RE.search(template_id):
        tier = "legacy"
        label = _benchmark_label(benchmark_id)
    else:
        tier = "benchmark"
        label = _benchmark_label(benchmark_id)
    return {
        "tier": tier,
        "benchmark_label": label,
        "hidden_by_default": tier != "benchmark",
    }


def _benchmark_label(benchmark_id: str) -> str:
    if benchmark_id == "file-smoke":
        return "接入自检 (controls)"
    key = benchmark_key(benchmark_id)
    if key and key in BENCHMARK_BY_ID:
        return BENCHMARK_BY_ID[key]["name"]
    return benchmark_id


class Submission(Strict):
    template: str = Field(pattern=r"^[a-zA-Z0-9_-]+$")
    name: str | None = Field(
        default=None, pattern=r"^[a-z0-9][a-z0-9_-]*$", max_length=80
    )
    agents: list[str] | None = Field(default=None, min_length=1)
    tasks: list[str] | None = Field(default=None, min_length=1)
    attempts: int | None = Field(default=None, ge=1, le=100)
    concurrency: int | None = Field(default=None, ge=1, le=16)
    timeout_seconds: int | None = Field(default=None, ge=1, le=86400)
    cpus: int | None = Field(default=None, ge=1, le=64)
    memory_mb: int | None = Field(default=None, ge=256, le=131072)
    confirm_unbounded: bool = False
    model_id: str | None = Field(default=None, pattern=r"^[0-9a-f]{32}$")
    guardian_model_id: str | None = Field(default=None, pattern=r"^[0-9a-f]{32}$")
    user_simulator_model_id: str | None = Field(default=None, pattern=r"^[0-9a-f]{32}$")
    user_simulator_max_requests: int | None = Field(default=None, ge=1, le=1000)
    releases: list[str] | None = Field(default=None, min_length=1, max_length=8)
    sample_count: int | None = Field(default=None, ge=1, le=500)
    sample_seed: int = 0
    preflight_digest: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    model_mode: Literal["offline", "mock", "live"] | None = None
    official_regrade: bool | None = None


def _template_sources(console):
    """Merge read-only built-in templates with user templates in DATA_DIR/experiments."""
    entries = {}
    builtin_dir = builtin_assets_dir() / "experiments"
    if builtin_dir.is_dir():
        for path in sorted(builtin_dir.glob("*.json")):
            entries[path.stem] = (builtin_dir, path, "builtin")
    user_dir = console.root / "experiments"
    if user_dir.is_dir():
        for path in sorted(user_dir.glob("*.json")):
            entries[path.stem] = (user_dir, path, "user")
    return [entries[key] for key in sorted(entries)]


def _resolve_template_path(console, template_id: str) -> Path:
    user_dir = console.root / "experiments"
    user_candidate = user_dir / (template_id + ".json")
    if user_dir.is_dir() and (user_candidate.exists() or user_candidate.is_symlink()):
        return safe_file(user_dir, user_candidate)
    builtin_dir = builtin_assets_dir() / "experiments"
    builtin_candidate = builtin_dir / (template_id + ".json")
    if builtin_dir.is_dir() and builtin_candidate.is_file():
        return safe_file(builtin_dir, builtin_candidate)
    return safe_file(user_dir, user_candidate)


def list_templates(console):
    rows = []
    for base_dir, path, origin in _template_sources(console):
        data = read_json(base_dir, path)
        if not data:
            continue
        try:
            exp = Experiment.model_validate(data)
        except ValueError:
            continue
        error = None
        try:
            load(path, data_dir=console.root)
        except (ValueError, OSError) as exc:
            error = str(exc)
        if exp.model.mode == "live" and not console.allow_live:
            error = "真实模型执行未开启：启动服务时需指定 --allow-live"
        elif exp.model.mode == "live" and not os.environ.get(exp.model.api_key_env):
            try:
                console.models.resolve("experiment")
            except ValueError:
                if not any(
                    m["has_api_key"] for m in console.models.public()["models"]
                ):
                    error = "请在模型设置中添加实验 Agent 模型"
        bkey = benchmark_key(exp.benchmark.id)
        catalog_meta = BENCHMARK_BY_ID.get(bkey) if bkey else None
        task_count = len(exp.benchmark.tasks)
        default_sample = (
            min(catalog_meta["default_sample_count"], task_count)
            if catalog_meta and task_count
            else min(2, task_count) if task_count else 1
        )
        rows.append(
            {
                "id": path.stem,
                "origin": origin,
                "name": exp.name,
                "mode": exp.model.mode,
                "model": exp.model.name,
                "guardian_mode": exp.guardian.mode if exp.guardian else None,
                "official_regrade": exp.batch.official_regrade
                if exp.batch and exp.batch.prepare_swe
                else None,
                "agents": [a.id for a in exp.agents],
                "tasks": [p.name for p in exp.benchmark.tasks],
                "benchmark": exp.benchmark.id,
                "benchmark_key": bkey,
                "plugin": exp.benchmark.plugin,
                "capability_tags": list(catalog_meta["capability_tags"]) if catalog_meta else [],
                "default_sample_count": default_sample,
                "resource_estimate": dict(catalog_meta["resource_estimate"]) if catalog_meta else None,
                "supports_user_simulator": bool(
                    (catalog_meta and catalog_meta["supports_user_simulator"])
                    or exp.benchmark.plugin == "tau-bench"
                    or exp.user_simulator is not None
                ),
                **classify_template(path.stem, exp.benchmark.id),
                "dataset": exp.benchmark.dataset.model_dump()
                if exp.benchmark.dataset
                else None,
                "available": error is None,
                "error": error,
                "defaults": {
                    k: getattr(exp, k)
                    for k in (
                        "attempts",
                        "concurrency",
                        "timeout_seconds",
                        "cpus",
                        "memory_mb",
                    )
                },
            }
        )
    return rows


def benchmark_catalog(console, templates=None):
    """Build structured catalog cards for the 4 built-in benchmarks."""
    rows = templates if templates is not None else list_templates(console)
    cards = []
    for entry in BENCHMARK_CATALOG:
        matched = [
            row
            for row in rows
            if row.get("benchmark_key") == entry["id"] and row.get("tier") == "benchmark"
        ]
        ready_templates = [row for row in matched if row.get("available")]
        preferred = ready_templates[0] if ready_templates else (matched[0] if matched else None)
        task_count = len(preferred["tasks"]) if preferred else 0
        default_sample = (
            min(entry["default_sample_count"], task_count)
            if task_count > 0
            else entry["default_sample_count"]
        )
        cards.append(
            {
                **entry,
                "ready": bool(ready_templates),
                "has_template": bool(matched),
                "default_template_id": preferred["id"] if preferred else None,
                "task_count": task_count,
                "default_sample_count": default_sample,
                "templates": [
                    {
                        "id": row["id"],
                        "name": row["name"],
                        "task_count": len(row["tasks"]),
                        "mode": row["mode"],
                        "available": row["available"],
                        "error": row["error"],
                    }
                    for row in matched
                ],
            }
        )
    return cards


def prepare_submission(console, data, *, authorization=True):
    if isinstance(data, dict) and "releases" in data and not data["releases"]:
        raise ValueError("至少选择一个已构建 Agent 版本；首次使用请先接入或安装 Agent")
    request = Submission.model_validate(data)
    if console.blocked:
        raise ValueError(console.blocked)
    path = _resolve_template_path(console, request.template)
    exp = (
        load(path, validate_agent_artifacts=False, data_dir=console.root)
        if request.releases
        else load(path, data_dir=console.root)
    )
    if request.model_mode:
        if not request.releases:
            raise ValueError("显式切换模型模式需要选择已构建 Release")
        exp.model.mode = request.model_mode
    if request.releases:
        from ..config import Agent
        from ..integrations.store import Releases

        if len(set(request.releases)) != len(request.releases):
            raise ValueError("不能重复选择同一 Release")
        catalog = Releases(console.root)
        exp.agents = [
            Agent.model_validate(catalog.agent(release)) for release in request.releases
        ]
        for release in request.releases:
            if (catalog.directory / release / "disabled.json").exists():
                raise ValueError("所选 Release 已停用")
    if exp.model.mode != "live" and request.model_id:
        raise ValueError("离线和模拟实验不能切换为真实模型")
    if exp.model.mode == "live" and (
        request.model_id or console.models.public()["bindings"].get("experiment")
    ):
        exp.model = type(exp.model).model_validate(
            {
                **console.models.resolve("experiment", request.model_id),
                "search_review": exp.model.search_review,
            }
        )
    if request.guardian_model_id and (
        not exp.guardian or exp.guardian.mode != "assist"
    ):
        raise ValueError("仅自主介入模式使用守护模型；模型选择不会自动启用介入")
    if (
        exp.guardian
        and exp.guardian.mode == "assist"
        and (
            request.guardian_model_id
            or console.models.public()["bindings"].get("guardian")
        )
    ):
        exp.guardian.model = console.models.resolve(
            "guardian", request.guardian_model_id
        )
        exp.guardian.command = []
        exp.guardian.version = "model-pool-driver/v2"
    if (
        exp.guardian
        and exp.guardian.model
        and exp.guardian.mode == "assist"
        and (not console.allow_live or authorization and not request.confirm_unbounded)
    ):
        raise ValueError("守护模型运行需要开启 --allow-live 并确认费用")
    supports_user_sim = (
        exp.benchmark.plugin == "tau-bench"
        or benchmark_key(exp.benchmark.id) == "tau-bench"
        or exp.user_simulator is not None
    )
    if (request.user_simulator_model_id or request.user_simulator_max_requests is not None) and not supports_user_sim:
        raise ValueError("仅支持用户模拟器的 Benchmark（如 TAU-bench）可配置 user_simulator 模型或预算")
    if request.user_simulator_model_id and exp.model.mode != "live":
        raise ValueError("离线和模拟实验不能切换为真实用户模拟器模型")
    if supports_user_sim:
        sim_cap = request.user_simulator_max_requests or (
            exp.user_simulator.policy.budget.max_requests
            if exp.user_simulator and exp.user_simulator.policy
            else 64
        )
        if exp.model.mode == "live" and (
            request.user_simulator_model_id
            or console.models.public()["bindings"].get("user_simulator")
        ):
            resolved_sim = console.models.resolve(
                "user_simulator", request.user_simulator_model_id
            )
            sim_policy = dict(resolved_sim.get("policy") or {})
            sim_policy["budget"] = {"max_requests": sim_cap}
            exp.user_simulator = type(exp.model).model_validate(
                {**resolved_sim, "policy": sim_policy}
            )
        elif request.user_simulator_max_requests is not None:
            base_sim = (
                exp.user_simulator.model_dump(mode="json")
                if exp.user_simulator is not None
                else exp.model.model_dump(mode="json")
            )
            sim_policy = dict(base_sim.get("policy") or {})
            sim_policy["budget"] = {"max_requests": sim_cap}
            base_sim["policy"] = sim_policy
            exp.user_simulator = type(exp.model).model_validate(base_sim)
    if exp.user_simulator is not None and exp.user_simulator.mode == "live":
        if not console.allow_live or authorization and not request.confirm_unbounded:
            raise ValueError("真实用户模拟器运行需要服务开启 --allow-live 并确认费用")
        if not (
            console.models.environment(exp.user_simulator.model_dump()).get(
                exp.user_simulator.api_key_env
            )
            or os.environ.get(exp.user_simulator.api_key_env)
        ):
            raise ValueError("服务环境中缺少用户模拟器模型凭据")
    if exp.model.mode == "live":
        if not console.allow_live or authorization and not request.confirm_unbounded:
            raise ValueError(
                "真实运行需要服务开启 --allow-live，并明确确认不设费用上限"
            )
        if not (
            console.models.environment(exp.model.model_dump()).get(
                exp.model.api_key_env
            )
            or os.environ.get(exp.model.api_key_env)
        ):
            raise ValueError("服务环境中缺少模型凭据")
    config = exp.model_dump(mode="json")
    if request.official_regrade is not None:
        if not exp.batch or not exp.batch.prepare_swe:
            raise ValueError("官方 SWE 复评开关仅适用于分批 SWE 实验")
        config["batch"]["official_regrade"] = request.official_regrade
    for field in (
        "name",
        "attempts",
        "concurrency",
        "timeout_seconds",
        "cpus",
        "memory_mb",
    ):
        if getattr(request, field) is not None:
            config[field] = getattr(request, field)
    for field, choices, key in [
        ("agents", config["agents"], lambda a: a["id"]),
        ("tasks", config["benchmark"]["tasks"], lambda t: Path(t).name),
    ]:
        selected = getattr(request, field)
        if selected is not None:
            if len(selected) != len(set(selected)) or not set(selected) <= {
                key(c) for c in choices
            }:
                raise ValueError(f"{field} 必须是模板中的不重复选项")
            values = [c for c in choices if key(c) in selected]
            if field == "agents":
                config[field] = values
            else:
                config["benchmark"]["tasks"] = values
    selection = None
    if request.sample_count:
        from ..benchmarks.selection import select

        selection = select(
            config["benchmark"]["tasks"],
            count=request.sample_count,
            seed=request.sample_seed,
            dataset=config["benchmark"].get("dataset"),
        )
        paths = {Path(path).name: path for path in config["benchmark"]["tasks"]}
        config["benchmark"]["tasks"] = [paths[name] for name in selection["task_ids"]]
    Experiment.model_validate(config)
    if request.releases:
        from ..local_flow import validate_agents

        validate_agents(config)
    return config, selection


def freeze_and_submit(console, data):
    config, selection = console.prepare(data)
    request = Submission.model_validate(data)
    if request.preflight_digest:
        from ..local_flow import preflight

        if preflight(console, config, selection)["digest"] != request.preflight_digest:
            raise ValueError("预检后模型、任务或 Agent 产物已改变，请重新预检")
    run_id = uuid.uuid4().hex
    frozen = console.state / "inputs" / run_id
    frozen.mkdir()
    try:
        from ..freezing import freeze_selection, freeze_tree

        freeze_selection(config["benchmark"]["tasks"], frozen / "tasks")
        if selection:
            write_json(frozen / "tasks/selection.json", selection)
        else:
            parents = {Path(task).parent for task in config["benchmark"]["tasks"]}
            if len(parents) == 1:
                original_selection = next(iter(parents)) / "selection.json"
                if original_selection.is_file():
                    safe_file(next(iter(parents)), original_selection)
                    shutil.copyfile(original_selection, frozen / "tasks/selection.json")
        for i, task in enumerate(config["benchmark"]["tasks"]):
            source = Path(task)
            validate_tree(source)  # Reject symlinks before copying executable inputs.
            target = frozen / "tasks" / source.name
            freeze_tree(source, target, frozen / "shared-runtime")
            config["benchmark"]["tasks"][i] = str(target)
        for agent in config["agents"]:
            for key in ("binary", "bundle", "provenance"):
                if key in agent["kwargs"]:
                    source = Path(agent["kwargs"][key])
                    target = frozen / "agents" / agent["id"] / source.name
                    target.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copyfile(source, target)
                    if key == "provenance":
                        identity = json.loads(source.read_text())
                        directory = identity.get("changes_directory")
                        if directory:
                            if Path(directory).name != directory or directory in {".", ".."}:
                                raise ValueError("Invalid provenance changes directory")
                            changes = source.parent / directory
                            if changes.is_symlink():
                                raise ValueError("Provenance symlinks are not supported")
                            validate_tree(changes)
                            shutil.copytree(changes, target.parent / directory)
                    agent["kwargs"][key] = str(target)
        write_json(frozen / "config.json", config)
        with console.connect() as db:
            stamp = now()
            db.execute(
                "INSERT INTO runs VALUES (?,?,?,?,?,?,0,NULL,NULL)",
                (
                    run_id,
                    str(console.artifacts / ("web-" + run_id)),
                    json.dumps(config),
                    "queued",
                    stamp,
                    stamp,
                ),
            )
    except Exception:
        shutil.rmtree(frozen)
        raise
    from ..operations.submission import submit_console

    submit_console(console, console.row(run_id))
    return console.detail(run_id)
