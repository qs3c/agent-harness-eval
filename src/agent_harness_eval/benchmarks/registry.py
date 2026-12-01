"""Small explicit registry, not arbitrary imports from user configuration."""

from .harbor_tasks import HarborTasks


def resolve(benchmark, *, batch=None):
    from .paw import PawBench
    from .swe import SWE
    from .tau import TauBench

    selected = benchmark.plugin
    if selected is None:
        dataset = benchmark.dataset.name.lower() if benchmark.dataset else ""
        bench_id = benchmark.id.lower()
        declared_swe_batch = batch and (batch.prepare_swe or batch.official_regrade)
        if declared_swe_batch or "swe-bench" in dataset or all((path / "swe-provenance.json").is_file() for path in benchmark.tasks):
            selected = "swe"
        elif "tau-bench" in dataset or bench_id.startswith("tau") or all((path / "tau-provenance.json").is_file() for path in benchmark.tasks):
            selected = "tau-bench"
        elif "pawbench" in dataset or "paw-bench" in dataset or bench_id.startswith("paw") or all((path / "paw-provenance.json").is_file() for path in benchmark.tasks):
            selected = "paw-bench"
        else:
            selected = "harbor-tasks"
    return {
        "harbor-tasks": HarborTasks,
        "controls": HarborTasks,
        "swe": SWE,
        "tau-bench": TauBench,
        "paw-bench": PawBench,
    }[selected]()
