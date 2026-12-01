"""Platform runtime image preparation as a managed background operation."""

import json
import os
import subprocess
import time
from pathlib import Path
from uuid import uuid4

from .releases import runtime as read_runtime

PLATFORM_IMAGE = "agent-harness-eval/platform:1"
DOCKERFILE_REL = Path("integrations/rsi/Dockerfile")


def _dockerfile(root: Path) -> Path:
    candidate = root / DOCKERFILE_REL
    if candidate.is_file():
        return candidate
    repo_root = Path(__file__).resolve().parents[3]
    fallback = repo_root / DOCKERFILE_REL
    if fallback.is_file():
        return fallback
    return candidate


def prepare_runtime(root, *, runner=subprocess.run, output_runner=subprocess.check_output):
    """Build the generic platform container and atomically record its image ID."""
    root = Path(root).resolve()
    dockerfile = _dockerfile(root)
    if not dockerfile.is_file():
        raise ValueError(f"缺少通用平台容器构建文件：{dockerfile}")
    runner(
        [
            "docker",
            "build",
            "-t",
            PLATFORM_IMAGE,
            "-f",
            str(dockerfile),
            str(dockerfile.parent),
        ],
        check=True,
    )
    image = output_runner(
        ["docker", "image", "inspect", PLATFORM_IMAGE, "--format", "{{.Id}}"],
        text=True,
    ).strip()
    if not image.startswith("sha256:"):
        raise ValueError(f"无法读取通用平台容器镜像 ID：{image or '空输出'}")
    record = {"schema_version": 1, "image": image}
    cache = root / ".cache"
    cache.mkdir(parents=True, exist_ok=True)
    target = cache / "platform-runtime.json"
    temp = cache / f"platform-runtime-{uuid4().hex}.tmp"
    temp.write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")
    os.replace(temp, target)
    return record


def runtime_status(root):
    """Inspect current platform runtime readiness and any active preparation job."""
    from ..operations.commands import Commands, TERMINAL

    root = Path(root).resolve()
    record = read_runtime(root)
    dockerfile = _dockerfile(root)
    active_job = None
    last_job = None
    if (root / ".workspace/state.sqlite").exists():
        jobs = [j for j in Commands(root).list() if j["kind"] == "platform-runtime"]
        if jobs:
            last_job = jobs[-1]
            if last_job["status"] not in TERMINAL:
                active_job = last_job
    return {
        "ready": bool(record),
        "image": record.get("image"),
        "dockerfile_present": dockerfile.is_file(),
        "active_job": (
            {"id": active_job["id"], "status": active_job["status"], "error": active_job["error"]}
            if active_job
            else None
        ),
        "last_job": (
            {"id": last_job["id"], "status": last_job["status"], "error": last_job["error"]}
            if last_job
            else None
        ),
    }


def queue_prepare_runtime(root):
    """Queue a managed platform-runtime build job, reusing any active job."""
    from ..operations.commands import Commands, TERMINAL

    root = Path(root).resolve()
    dockerfile = _dockerfile(root)
    if not dockerfile.is_file():
        raise ValueError(f"缺少通用平台容器构建文件：{dockerfile}")
    commands = Commands(root)
    existing = [j for j in commands.list() if j["kind"] == "platform-runtime"]
    for job in reversed(existing):
        if job["status"] not in TERMINAL:
            return job
    key = f"platform-runtime:{len(existing) + 1}:{int(time.time())}"
    return commands.submit("platform-runtime", {}, key=key)


def perform(root, job_id):
    """Managed worker entrypoint for building the generic platform container."""
    from ..operations.worker import is_managed_worker

    if not is_managed_worker():
        raise ValueError("Platform runtime preparation requires Manager ownership")
    return prepare_runtime(root)
