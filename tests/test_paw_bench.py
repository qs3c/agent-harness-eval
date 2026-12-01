"""Phase 4 tests for PawBench plugin, pinned revision, Markdown parsing, native verifier, and frozen sampling."""

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_harness_eval.benchmarks.commands import dispatch
from agent_harness_eval.benchmarks.paw import (
    DEFAULT_DATASET,
    PAWBENCH_REPO,
    PINNED_REVISION,
    PawBench,
    materialize_paw_task,
    parse_paw_markdown,
    pinned_revision,
    prepare_from_source,
    run_native_verifier,
)
from agent_harness_eval.benchmarks.registry import resolve
from agent_harness_eval.benchmarks.selection import select
from agent_harness_eval.config import Benchmark, load


def _build_fixture_paw_repo(root: Path) -> Path:
    dataset = root / "data" / DEFAULT_DATASET
    tasks_dir = dataset / "tasks"
    assets_dir = dataset / "assets" / "T001_report"
    tasks_dir.mkdir(parents=True)
    assets_dir.mkdir(parents=True)
    (assets_dir / "input.txt").write_text("alpha=42\n", encoding="utf-8")

    (tasks_dir / "T001_report.md").write_text(
        """---
id: T001_report
name: Generate Summary Report
category: workflow
grading_type: automated
timeout_seconds: 300
workspace_files:
- source: assets/T001_report/input.txt
  dest: fixtures/input.txt
labels:
  capabilities:
  - Tool_Use
  - Planning
---
## Prompt

Read `fixtures/input.txt` and write `output/summary.txt` containing `alpha=42`.

## Expected Behavior

- SECRET_EXPECTED_MARKER_DO_NOT_LEAK

## Grading Criteria

- [ ] Output file exists
- [ ] Contains expected value

## Automated Checks

```python
from pathlib import Path

def grade(transcript: list, workspace_path: str) -> dict:
    out = Path(workspace_path) / "output" / "summary.txt"
    exists = 1.0 if out.is_file() else 0.0
    has_val = 1.0 if (out.is_file() and "alpha=42" in out.read_text(encoding="utf-8")) else 0.0
    return {"output_exists": exists, "has_value": has_val}
```
""",
        encoding="utf-8",
    )

    (tasks_dir / "T002_hybrid_design.md").write_text(
        """---
id: T002_hybrid_design
name: Hybrid Design Review
category: multimodal
grading_type: hybrid
timeout_seconds: 600
grading_weights:
  automated: 0.4
  llm_judge: 0.6
---
## Prompt

Create `output/design.md` with a concise architecture note.

## Expected Behavior

- Write design doc

## Grading Criteria

- [ ] File exists

## Automated Checks

```python
from pathlib import Path

def grade(transcript: list, workspace_path: str) -> dict:
    out = Path(workspace_path) / "output" / "design.md"
    return {"exists": 1.0 if out.is_file() else 0.0}
```

## LLM Judge Rubric

Score clarity from 0 to 1.
""",
        encoding="utf-8",
    )

    (tasks_dir / "T003_judge_only.md").write_text(
        """---
id: T003_judge_only
name: Open Planning Critique
category: planning
grading_type: llm_judge
timeout_seconds: 300
---
## Prompt

Write a project plan to `output/plan.md`.

## LLM Judge Rubric

Evaluate completeness.
""",
        encoding="utf-8",
    )
    return root


def test_paw_revision_pinning_and_plugin_contract(tmp_path):
    assert pinned_revision(PINNED_REVISION) == PINNED_REVISION
    for bad in (None, "", "main", "latest", "HEAD", "v1.0", "12345"):
        with pytest.raises(ValueError, match="Git commit SHA"):
            pinned_revision(bad)

    repo = _build_fixture_paw_repo(tmp_path / "paw-upstream")
    dataset_root = repo / "data" / DEFAULT_DATASET
    spec = parse_paw_markdown(dataset_root / "tasks" / "T001_report.md")
    assert spec.task_id == "T001_report"
    assert spec.grading_type == "automated"
    assert spec.workspace_files == [{"source": "assets/T001_report/input.txt", "dest": "fixtures/input.txt"}]

    task_dir = materialize_paw_task(spec, dataset_root, tmp_path / "tasks", revision=PINNED_REVISION)
    # Hidden verifier and expected behavior must never leak into instruction.md.
    instruction = (task_dir / "instruction.md").read_text(encoding="utf-8")
    assert "fixtures/input.txt" in instruction
    assert "SECRET_EXPECTED_MARKER_DO_NOT_LEAK" not in instruction
    assert "def grade" not in instruction
    assert (task_dir / "tests/paw_checks.py").is_file()
    assert (task_dir / "tests/test.sh").is_file()
    prov = json.loads((task_dir / "paw-provenance.json").read_text(encoding="utf-8"))
    assert prov["repository"] == PAWBENCH_REPO
    assert prov["revision"] == PINNED_REVISION
    assert "fixtures/input.txt" in prov["asset_hashes"]

    bench = Benchmark(
        id="paw-bench",
        tasks=[task_dir],
        requires={"filesystem", "shell", "tool-calling"},
        dataset={"name": f"agentscope-ai/PawBench:{DEFAULT_DATASET}", "revision": PINNED_REVISION, "split": "test"},
    )
    plugin = resolve(bench)
    assert isinstance(plugin, PawBench)
    assert plugin.id == "paw-bench"
    rev = plugin.resolve(bench)
    assert rev.task_ids == ("T001_report",)

    listed = dispatch(SimpleNamespace(action="list"))
    assert any(row["id"] == "paw-bench" for row in listed)


def test_paw_native_verifier_isolated_execution_and_missing_judge_semantics(tmp_path):
    repo = _build_fixture_paw_repo(tmp_path / "paw-upstream")
    dataset_root = repo / "data" / DEFAULT_DATASET

    # 1. Automated task: passing and partial workspace
    t1 = materialize_paw_task(
        parse_paw_markdown(dataset_root / "tasks/T001_report.md"),
        dataset_root,
        tmp_path / "mat",
    )
    ws = tmp_path / "ws1"
    (ws / "output").mkdir(parents=True)
    (ws / "output/summary.txt").write_text("alpha=42\n", encoding="utf-8")
    res_pass = run_native_verifier(t1, ws)
    assert res_pass["scored"] is True
    assert res_pass["reward"] == 1.0
    assert res_pass["automated_checks"] == {"output_exists": 1.0, "has_value": 1.0}

    ws_partial = tmp_path / "ws1_partial"
    (ws_partial / "output").mkdir(parents=True)
    (ws_partial / "output/summary.txt").write_text("wrong\n", encoding="utf-8")
    res_partial = run_native_verifier(t1, ws_partial)
    assert res_partial["scored"] is True
    assert res_partial["reward"] == 0.5

    # 2. Hybrid task: without llm_judge_score -> reward is None (never silently 0 or 1!)
    t2 = materialize_paw_task(
        parse_paw_markdown(dataset_root / "tasks/T002_hybrid_design.md"),
        dataset_root,
        tmp_path / "mat",
    )
    ws2 = tmp_path / "ws2"
    (ws2 / "output").mkdir(parents=True)
    (ws2 / "output/design.md").write_text("# Design\n", encoding="utf-8")
    res_unjudged = run_native_verifier(t2, ws2)
    assert res_unjudged["scored"] is False
    assert res_unjudged["reward"] is None
    assert res_unjudged["automated_score"] == 1.0
    assert res_unjudged["llm_judge_status"] == "not_run"

    res_judged = run_native_verifier(t2, ws2, llm_judge_score=0.5)
    assert res_judged["scored"] is True
    assert res_judged["reward"] == pytest.approx(0.7)  # 0.4 * 1.0 + 0.6 * 0.5

    # 3. LLM-judge-only task: without score -> unscored None
    t3 = materialize_paw_task(
        parse_paw_markdown(dataset_root / "tasks/T003_judge_only.md"),
        dataset_root,
        tmp_path / "mat",
    )
    res_judge_only = run_native_verifier(t3, ws2)
    assert res_judge_only["scored"] is False
    assert res_judge_only["reward"] is None


def test_paw_frozen_sampling_reproducibility_and_path_traversal_rejection(tmp_path):
    repo = _build_fixture_paw_repo(tmp_path / "paw-upstream")
    template = load(Path("experiments/controls.json"))

    r1 = prepare_from_source(repo, tmp_path / "paw-out-1", template, count=2, seed=2026)
    r2 = prepare_from_source(repo, tmp_path / "paw-out-2", template, count=2, seed=2026)
    exp1 = load(Path(r1["config"]))
    exp2 = load(Path(r2["config"]))
    assert [p.name for p in exp1.benchmark.tasks] == [p.name for p in exp2.benchmark.tasks]
    assert exp1.benchmark.plugin == "paw-bench"

    # Automated-only filter excludes hybrid & llm_judge tasks explicitly in selection.json.
    r_auto = prepare_from_source(repo, tmp_path / "paw-auto", template, automated_only=True)
    sel_meta = json.loads((tmp_path / "paw-auto/selection.json").read_text(encoding="utf-8"))
    assert sel_meta["selected_task_count"] == 1
    assert set(sel_meta["excluded"]) == {"T002_hybrid_design", "T003_judge_only"}

    # BenchmarkPlugin.materialize produces deterministic frozen copy.
    plugin = resolve(exp1.benchmark)
    selection = select(exp1.benchmark.tasks, count=1, seed=13, dataset=exp1.benchmark.dataset.model_dump())
    m1 = plugin.materialize(exp1.benchmark.tasks, selection, tmp_path / "m1")
    m2 = plugin.materialize(exp1.benchmark.tasks, selection, tmp_path / "m2")
    assert [p.name for p in m1] == [p.name for p in m2]

    # Path traversal in workspace_files is rejected.
    bad_md = repo / "data" / DEFAULT_DATASET / "tasks" / "T999_escape.md"
    bad_md.write_text(
        """---
id: T999_escape
name: Escape
category: test
grading_type: automated
workspace_files:
- source: ../../../etc/passwd
  dest: passwd
---
## Prompt

Test.

## Automated Checks

```python
def grade(transcript, workspace_path):
    return {"ok": 1.0}
```
""",
        encoding="utf-8",
    )
    spec = parse_paw_markdown(bad_md)
    with pytest.raises(ValueError, match="路径越界"):
        materialize_paw_task(spec, repo / "data" / DEFAULT_DATASET, tmp_path / "bad-out")
