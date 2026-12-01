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
from ..provenance import validate_tree, write_json
from .safety import now, read_json, safe_file

DATED_TEMPLATE_RE = re.compile(r"-\d{8}$")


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
    if benchmark_id.startswith("swe"):
        return "SWE-bench"
    if benchmark_id.startswith("terminal-bench"):
        return "Terminal-Bench"
    if benchmark_id.startswith("tau"):
        return "TAU-bench"
    if benchmark_id.startswith("paw"):
        return "PawBench"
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
    releases: list[str] | None = Field(default=None, min_length=1, max_length=8)
    sample_count: int | None = Field(default=None, ge=1, le=500)
    sample_seed: int = 0
    preflight_digest: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    model_mode: Literal["offline", "mock", "live"] | None = None
    official_regrade: bool | None = None


def list_templates(console):
    rows = []
    for path in sorted((console.root / "experiments").glob("*.json")):
        data = read_json(console.root / "experiments", path)
        if not data:
            continue
        try:
            exp = Experiment.model_validate(data)
        except ValueError:
            continue
        error = None
        try:
            load(path)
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
        rows.append(
            {
                "id": path.stem,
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


def prepare_submission(console, data, *, authorization=True):
    if isinstance(data, dict) and "releases" in data and not data["releases"]:
        raise ValueError("至少选择一个已构建 Agent 版本；首次使用请先接入或安装 Agent")
    request = Submission.model_validate(data)
    if console.blocked:
        raise ValueError(console.blocked)
    path = safe_file(
        console.root / "experiments",
        console.root / "experiments" / (request.template + ".json"),
    )
    exp = load(path, validate_agent_artifacts=False) if request.releases else load(path)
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
