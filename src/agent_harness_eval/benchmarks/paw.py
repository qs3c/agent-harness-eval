"""PawBench plugin: pinned agentscope-ai/PawBench task materialization, isolation, and native verifier."""

from __future__ import annotations

import copy
import json
import os
import random
import re
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from ..config import Experiment, load
from ..provenance import digest, tree_manifest, write_json
from .harbor_tasks import HarborTasks

PAWBENCH_REPO = "https://github.com/agentscope-ai/PawBench"
PINNED_REVISION = "0f794a8bb6c27aa9ee4091b2691fa30e4ed9cc8f"
DEFAULT_DATASET = "pawbench-v1.0"
SUPPORTED_GRADING_TYPES = frozenset({"automated", "llm_judge", "hybrid"})
COMMIT_RE = re.compile(r"^[a-fA-F0-9]{40}(?:[a-fA-F0-9]{24})?$")
TASK_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")
SECTION_RE = re.compile(r"^##\s+(.+?)\s*$", re.MULTILINE)
PYTHON_BLOCK_RE = re.compile(r"```python\s*\n(.*?)\n```", re.DOTALL)


def pinned_revision(revision: str | None) -> str:
    if not revision or not COMMIT_RE.fullmatch(revision):
        raise ValueError(
            f"PawBench 必须固定到 40/64 位 Git commit SHA（例如 {PINNED_REVISION}），不能使用 main/latest/head 等可变引用"
        )
    return revision.lower()


@dataclass(frozen=True)
class PawTaskSpec:
    task_id: str
    name: str
    category: str
    grading_type: str
    timeout_seconds: int
    prompt: str
    expected_behavior: str = ""
    grading_criteria: list[str] = field(default_factory=list)
    automated_checks: str | None = None
    llm_judge_rubric: str | None = None
    grading_weights: dict[str, float] | None = None
    workspace_files: list[dict[str, str]] = field(default_factory=list)
    labels: dict[str, Any] = field(default_factory=dict)
    source_file: Path | None = None


def _split_frontmatter(text: str) -> tuple[dict[str, Any], str]:
    if not text.startswith("---"):
        raise ValueError("PawBench 任务文件缺少 YAML front-matter")
    parts = text.split("---", 2)
    if len(parts) < 3:
        raise ValueError("PawBench 任务文件 YAML front-matter 未闭合")
    meta = yaml.safe_load(parts[1])
    if not isinstance(meta, dict):
        raise ValueError("PawBench 任务 front-matter 必须为映射对象")
    return meta, parts[2]


def _extract_sections(body: str) -> dict[str, str]:
    matches = list(SECTION_RE.finditer(body))
    sections: dict[str, str] = {}
    for index, match in enumerate(matches):
        title = match.group(1).strip().lower()
        start = match.end()
        end = matches[index + 1].start() if index + 1 < len(matches) else len(body)
        sections[title] = body[start:end].strip()
    return sections


def parse_paw_markdown(path: Path) -> PawTaskSpec:
    """Parse an upstream agentscope-ai/PawBench Markdown task file."""
    path = Path(path)
    text = path.read_text(encoding="utf-8")
    meta, body = _split_frontmatter(text)
    sections = _extract_sections(body)

    task_id = str(meta.get("id") or "").strip()
    if not task_id or not TASK_NAME_RE.fullmatch(task_id):
        raise ValueError(f"无效的 PawBench 任务 ID：{task_id!r} ({path.name})")
    grading_type = str(meta.get("grading_type") or "automated").strip()
    if grading_type not in SUPPORTED_GRADING_TYPES:
        raise ValueError(f"不支持的 PawBench grading_type：{grading_type} ({task_id})")
    prompt = sections.get("prompt", "").strip()
    if not prompt:
        raise ValueError(f"PawBench 任务缺少 ## Prompt：{task_id}")

    criteria_raw = sections.get("grading criteria", "")
    criteria = [
        line.strip().lstrip("-*").strip().removeprefix("[ ]").removeprefix("[x]").strip()
        for line in criteria_raw.splitlines()
        if line.strip().startswith(("-", "*"))
    ]

    automated_section = sections.get("automated checks", "")
    automated_checks = None
    if automated_section:
        block = PYTHON_BLOCK_RE.search(automated_section)
        automated_checks = block.group(1).strip() if block else automated_section.strip()

    if grading_type in {"automated", "hybrid"} and not automated_checks:
        raise ValueError(f"PawBench {grading_type} 任务缺少 ## Automated Checks 代码：{task_id}")

    weights = meta.get("grading_weights")
    if weights is not None:
        if not isinstance(weights, dict):
            raise ValueError(f"grading_weights 格式无效：{task_id}")
        weights = {str(k): float(v) for k, v in weights.items()}

    workspace_files = []
    for item in meta.get("workspace_files") or []:
        if not isinstance(item, dict) or not item.get("source") or not item.get("dest"):
            raise ValueError(f"workspace_files 条目无效：{task_id}")
        workspace_files.append({"source": str(item["source"]), "dest": str(item["dest"])})

    return PawTaskSpec(
        task_id=task_id,
        name=str(meta.get("name") or task_id),
        category=str(meta.get("category") or "general"),
        grading_type=grading_type,
        timeout_seconds=int(meta.get("timeout_seconds") or 600),
        prompt=prompt,
        expected_behavior=sections.get("expected behavior", ""),
        grading_criteria=criteria,
        automated_checks=automated_checks,
        llm_judge_rubric=sections.get("llm judge rubric") or None,
        grading_weights=weights,
        workspace_files=workspace_files,
        labels=meta.get("labels") if isinstance(meta.get("labels"), dict) else {},
        source_file=path,
    )


def _safe_relative(base: Path, rel: str) -> Path:
    candidate = (base / rel).resolve()
    resolved_base = base.resolve()
    if not candidate.is_relative_to(resolved_base):
        raise ValueError(f"检测到非法路径越界：{rel}")
    return candidate


def _paw_verifier_script() -> str:
    return """#!/usr/bin/env bash
set -euo pipefail
mkdir -p /logs/verifier
python3 - <<'PY'
import importlib.util, json
from pathlib import Path

meta = json.loads(Path("/tests/paw_task.json").read_text(encoding="utf-8"))
checks_path = Path("/tests/paw_checks.py")
transcript_path = Path("/logs/agent/transcript.json")
transcript = json.loads(transcript_path.read_text(encoding="utf-8")) if transcript_path.is_file() else []
workspace = "/workspace"

automated_checks = None
automated_score = None
if checks_path.is_file():
    spec = importlib.util.spec_from_file_location("paw_checks", checks_path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    raw = mod.grade(transcript, workspace)
    if not isinstance(raw, dict) or not raw:
        raise SystemExit(2)
    automated_checks = {str(k): max(0.0, min(1.0, float(v))) for k, v in raw.items()}
    automated_score = sum(automated_checks.values()) / len(automated_checks)

grading_type = meta["grading_type"]
report = {
    "task_id": meta["task_id"],
    "grading_type": grading_type,
    "automated_checks": automated_checks,
    "automated_score": automated_score,
    "llm_judge_status": "not_required" if grading_type == "automated" else "not_run",
    "llm_judge_score": None,
}
if grading_type == "automated" and automated_score is not None:
    report["scored"] = True
    report["reward"] = automated_score
    Path("/logs/verifier/paw-grade.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    Path("/logs/verifier/reward.txt").write_text(f"{automated_score}\\n", encoding="utf-8")
else:
    # Missing LLM judge score is never silently zeroed or treated as passed.
    report["scored"] = False
    report["reward"] = None
    Path("/logs/verifier/paw-grade.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    raise SystemExit(2)
PY
"""


def run_native_verifier(
    task_dir: Path,
    workspace_path: Path,
    transcript: list[dict[str, Any]] | None = None,
    *,
    llm_judge_score: float | None = None,
    timeout_sec: int = 60,
) -> dict:
    """Execute a materialized PawBench task's native automated verifier in an isolated subprocess."""
    task_dir = Path(task_dir)
    workspace_path = Path(workspace_path)
    meta = json.loads((task_dir / "tests/paw_task.json").read_text(encoding="utf-8"))
    grading_type = meta["grading_type"]
    checks_path = task_dir / "tests/paw_checks.py"

    automated_checks = None
    automated_score = None
    if checks_path.is_file():
        runner = (
            "import importlib.util, json, sys\n"
            "spec = importlib.util.spec_from_file_location('paw_checks', sys.argv[1])\n"
            "mod = importlib.util.module_from_spec(spec)\n"
            "spec.loader.exec_module(mod)\n"
            "transcript = json.loads(sys.stdin.read())\n"
            "result = mod.grade(transcript, sys.argv[2])\n"
            "print(json.dumps(result))\n"
        )
        clean_env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "PYTHONNOUSERSITE": "1"}
        proc = subprocess.run(
            [sys.executable, "-I", "-c", runner, str(checks_path.resolve()), str(workspace_path.resolve())],
            input=json.dumps(transcript or []),
            text=True,
            capture_output=True,
            timeout=timeout_sec,
            env=clean_env,
            check=False,
        )
        if proc.returncode != 0:
            return {
                "task_id": meta["task_id"],
                "grading_type": grading_type,
                "scored": False,
                "reward": None,
                "error": (proc.stderr or proc.stdout or f"exit {proc.returncode}").strip(),
                "automated_checks": None,
                "automated_score": None,
                "llm_judge_status": "not_run" if grading_type != "automated" else "not_required",
            }
        raw = json.loads(proc.stdout)
        if not isinstance(raw, dict) or not raw:
            raise ValueError("PawBench automated verifier 必须返回非空指标字典")
        automated_checks = {str(k): max(0.0, min(1.0, float(v))) for k, v in raw.items()}
        automated_score = sum(automated_checks.values()) / len(automated_checks)

    if llm_judge_score is not None:
        llm_judge_score = max(0.0, min(1.0, float(llm_judge_score)))

    if grading_type == "automated":
        scored = automated_score is not None
        reward = automated_score
        judge_status = "not_required"
    elif grading_type == "hybrid":
        weights = meta.get("grading_weights") or {"automated": 0.5, "llm_judge": 0.5}
        w_auto = float(weights.get("automated", 0.5))
        w_judge = float(weights.get("llm_judge", 0.5))
        if automated_score is not None and llm_judge_score is not None:
            total_w = w_auto + w_judge
            reward = (w_auto * automated_score + w_judge * llm_judge_score) / total_w if total_w > 0 else None
            scored = reward is not None
            judge_status = "completed"
        else:
            # Never fabricate a combined score when LLM judge was not executed.
            reward = None
            scored = False
            judge_status = "not_run" if llm_judge_score is None else "completed"
    else:  # llm_judge
        if llm_judge_score is not None:
            reward = llm_judge_score
            scored = True
            judge_status = "completed"
        else:
            reward = None
            scored = False
            judge_status = "not_run"

    return {
        "task_id": meta["task_id"],
        "grading_type": grading_type,
        "scored": scored,
        "reward": reward,
        "automated_checks": automated_checks,
        "automated_score": automated_score,
        "llm_judge_status": judge_status,
        "llm_judge_score": llm_judge_score,
    }


def materialize_paw_task(
    spec: PawTaskSpec,
    dataset_root: Path,
    destination: Path,
    *,
    revision: str = PINNED_REVISION,
    dataset_name: str = DEFAULT_DATASET,
    network_mode: str = "no-network",
) -> Path:
    """Materialize a parsed PawBench task into an immutable Harbor task directory."""
    revision = pinned_revision(revision)
    task_dir = Path(destination) / spec.task_id
    if task_dir.exists():
        raise FileExistsError(f"目标任务目录已存在：{task_dir}")
    (task_dir / "environment").mkdir(parents=True, exist_ok=False)
    (task_dir / "tests").mkdir(parents=True, exist_ok=False)

    # Instruction contains ONLY the user-facing prompt; expected behavior & grading stay in tests/.
    (task_dir / "instruction.md").write_text(
        f"# PawBench — {spec.name}\n\n{spec.prompt}\n",
        encoding="utf-8",
    )

    asset_hashes: dict[str, str] = {}
    copy_lines = []
    if spec.workspace_files:
        fixtures_dir = task_dir / "environment/fixtures"
        fixtures_dir.mkdir(parents=True, exist_ok=True)
        for item in spec.workspace_files:
            src = _safe_relative(dataset_root, item["source"])
            if src.is_symlink() or not src.is_file():
                raise ValueError(f"PawBench 资产文件不存在或为符号链接：{item['source']}")
            dest_rel = Path(item["dest"])
            if dest_rel.is_absolute() or ".." in dest_rel.parts:
                raise ValueError(f"PawBench 资产目标路径非法：{item['dest']}")
            staged = _safe_relative(fixtures_dir, item["dest"])
            staged.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(src, staged)
            asset_hashes[item["dest"]] = digest(staged)
            copy_lines.append(f"COPY fixtures/{dest_rel.as_posix()} /workspace/{dest_rel.as_posix()}")

    dockerfile_lines = ["FROM python:3.12-slim", "WORKDIR /workspace", *copy_lines, ""]
    (task_dir / "environment/Dockerfile").write_text("\n".join(dockerfile_lines), encoding="utf-8")

    (task_dir / "task.toml").write_text(
        "\n".join(
            [
                'version = "1.0"',
                "",
                "[metadata]",
                'benchmark = "paw-bench"',
                f'dataset = "{dataset_name}"',
                f'task_id = "{spec.task_id}"',
                f'category = "{spec.category}"',
                f'grading_type = "{spec.grading_type}"',
                "",
                "[agent]",
                f"timeout_sec = {int(spec.timeout_seconds)}",
                f'network_mode = "{network_mode}"',
                "",
                "[verifier]",
                "timeout_sec = 180",
                "",
                "[environment]",
                "cpus = 2",
                "memory_mb = 4096",
                "storage_mb = 8192",
                "",
            ]
        ),
        encoding="utf-8",
    )

    write_json(
        task_dir / "tests/paw_task.json",
        {
            "task_id": spec.task_id,
            "name": spec.name,
            "category": spec.category,
            "grading_type": spec.grading_type,
            "grading_weights": spec.grading_weights,
            "grading_criteria": spec.grading_criteria,
            "expected_behavior": spec.expected_behavior,
            "llm_judge_rubric": spec.llm_judge_rubric,
            "labels": spec.labels,
        },
    )
    checks_sha256 = None
    if spec.automated_checks:
        checks_path = task_dir / "tests/paw_checks.py"
        checks_path.write_text(spec.automated_checks + "\n", encoding="utf-8")
        checks_sha256 = digest(checks_path)

    test_sh = task_dir / "tests/test.sh"
    test_sh.write_text(_paw_verifier_script(), encoding="utf-8")
    test_sh.chmod(0o755)

    write_json(
        task_dir / "paw-provenance.json",
        {
            "benchmark": "paw-bench",
            "repository": PAWBENCH_REPO,
            "revision": revision,
            "dataset": dataset_name,
            "task_id": spec.task_id,
            "grading_type": spec.grading_type,
            "source_sha256": digest(spec.source_file) if spec.source_file and spec.source_file.is_file() else None,
            "checks_sha256": checks_sha256,
            "verifier_sha256": digest(test_sh),
            "asset_hashes": asset_hashes,
        },
    )
    return task_dir


def prepare_from_source(
    source_root: Path,
    destination: Path,
    template: Experiment,
    *,
    revision: str = PINNED_REVISION,
    dataset_name: str = DEFAULT_DATASET,
    config_output: Path | None = None,
    names: list[str] | None = None,
    count: int | None = None,
    seed: int = 20261017,
    automated_only: bool = False,
) -> dict:
    """Materialize pinned PawBench tasks from a checked-out agentscope-ai/PawBench repository."""
    revision = pinned_revision(revision)
    source_root = Path(source_root).resolve()
    dataset_root = source_root / "data" / dataset_name
    tasks_dir = dataset_root / "tasks"
    if not tasks_dir.is_dir():
        raise FileNotFoundError(f"未找到 PawBench 任务目录：{tasks_dir}")

    destination = Path(destination).resolve()
    config_output = (config_output or destination / "experiment.json").resolve()
    if destination.exists() or config_output.exists():
        raise FileExistsError("目标已存在；请选择新目录和配置路径，禁止覆盖已有实验输入")
    if count is not None and (type(count) is not int or count < 1):
        raise ValueError("count 必须为正整数")
    if names and count is not None:
        raise ValueError("names 与 count 不能同时使用")

    parsed: dict[str, PawTaskSpec] = {}
    excluded: dict[str, str] = {}
    for md_file in sorted(tasks_dir.glob("*.md")):
        spec = parse_paw_markdown(md_file)
        if spec.task_id in parsed:
            raise ValueError(f"PawBench 任务 ID 重复：{spec.task_id}")
        if automated_only and spec.grading_type != "automated":
            excluded[spec.task_id] = f"grading_type={spec.grading_type}；显式 automated_only 筛选"
            continue
        parsed[spec.task_id] = spec

    if not parsed:
        raise ValueError("筛选后没有可用的 PawBench 任务")

    if names:
        missing = set(names) - parsed.keys()
        if missing:
            raise ValueError("不存在以下 PawBench 任务：" + ", ".join(sorted(missing)))
        chosen = sorted(set(names))
    elif count is not None:
        if count > len(parsed):
            raise ValueError("count 超过可用 PawBench 任务数")
        chosen = sorted(random.Random(seed).sample(sorted(parsed), count))
    else:
        chosen = sorted(parsed)

    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".paw-bench-", dir=destination.parent) as tmp:
        stage = Path(tmp) / "dataset"
        stage.mkdir()
        records = {}
        for tid in chosen:
            task_dir = materialize_paw_task(
                parsed[tid],
                dataset_root,
                stage,
                revision=revision,
                dataset_name=dataset_name,
                network_mode="no-network" if template.model.mode == "mock" else "public",
            )
            inv = tree_manifest(task_dir)
            records[tid] = {
                "sha256": inv["sha256"],
                "files": inv["files"],
                "grading_type": parsed[tid].grading_type,
                "category": parsed[tid].category,
            }

        selection = {
            "schema_version": 1,
            "benchmark": "paw-bench",
            "repository": PAWBENCH_REPO,
            "revision": revision,
            "dataset": dataset_name,
            "seed": seed,
            "automated_only": automated_only,
            "upstream_task_count": len(parsed) + len(excluded),
            "selected_task_count": len(chosen),
            "full_dataset": len(chosen) == len(parsed) + len(excluded),
            "excluded": excluded,
            "tasks": records,
        }
        write_json(stage / "selection.json", selection)

        exp_data = template.model_dump(mode="json")
        exp_data["name"] = f"paw-bench-{dataset_name.replace('.', '-')}-{revision[:8]}"
        exp_data["benchmark"] = {
            "id": "paw-bench",
            "plugin": "paw-bench",
            "tasks": [str(destination / tid) for tid in chosen],
            "requires": ["filesystem", "shell"],
            "primary_metric": "reward",
            "score_kind": "metric",
            "dataset": {
                "name": f"agentscope-ai/PawBench:{dataset_name}",
                "revision": revision,
                "split": "test",
            },
            "evaluation": {
                "name": "PawBench native verifier",
                "version": revision[:12],
                "environment": "Harbor Docker; isolated native automated checks in tests/paw_checks.py",
            },
        }
        exp_data["cpus"] = exp_data["memory_mb"] = exp_data["timeout_seconds"] = None
        if exp_data.get("batch") is not None:
            exp_data["batch"]["prepare_swe"] = False
            exp_data["batch"]["official_regrade"] = False

        validation = copy.deepcopy(exp_data)
        validation["benchmark"]["tasks"] = [str(stage / tid) for tid in chosen]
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
        "revision": revision,
        "dataset_name": dataset_name,
        "selected": len(chosen),
        "upstream": len(parsed) + len(excluded),
        "full_dataset": selection["full_dataset"],
    }


class PawBench(HarborTasks):
    id = "paw-bench"
    supported = frozenset({"filesystem", "shell", "tool-calling"})

    def validate(self, benchmark):
        super().validate(benchmark)
        if benchmark.dataset and benchmark.dataset.revision:
            pinned_revision(benchmark.dataset.revision)

    def collect(self, output):
        return super().collect(output)
