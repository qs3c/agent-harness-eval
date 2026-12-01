"""Subprocess execution and legacy compatibility worker helpers for the console."""

import fcntl
import json
import os
import signal
import subprocess
import sys
import threading
from pathlib import Path

from .safety import now, read_json, redact, safe_file


def claim_next_run(console):
    with console.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        if db.execute(
            "SELECT 1 FROM runs WHERE status='running' AND historical=0"
        ).fetchone():
            return None
        row = db.execute(
            "SELECT * FROM runs WHERE status='queued' ORDER BY created LIMIT 1"
        ).fetchone()
        if row:
            db.execute(
                "UPDATE runs SET status='running',updated=? WHERE id=?",
                (now(), row["id"]),
            )
            return dict(row)
    return None


def start_legacy_workers(console):
    console.lock = (console.state / "server.lock").open("a")
    try:
        fcntl.flock(console.lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        console.lock.close()
        console.lock = None
        raise RuntimeError("该项目已有控制台服务，或上次评测进程尚未退出") from None
    with console.connect() as db:
        abandoned = db.execute(
            "SELECT id FROM runs WHERE status='running' AND historical=0"
        ).fetchall()
    for row in abandoned:
        console.update(
            row["id"],
            "interrupted",
            "服务意外退出；检查遗留进程和 Docker 容器后运行 recover",
        )
    with console.connect() as db:
        interrupted = db.execute(
            "SELECT 1 FROM runs WHERE status='interrupted' AND historical=0"
        ).fetchone()
    if interrupted:
        console.blocked = "存在中断运行。请检查遗留进程和 Docker 容器，处理后使用 agent-harness-eval serve --recover 启动"
    console.import_history()
    from ..rsi.store import Store

    Store(console.root).recover()
    console.worker = threading.Thread(
        target=console.work, daemon=True, name="evaluation-worker"
    )
    console.worker.start()
    from ..regrading import queue_worker

    console.regrade_worker = threading.Thread(
        target=queue_worker,
        args=(console.stop,),
        daemon=True,
        name="official-regrading-worker",
    )
    console.regrade_worker.start()


def work_loop(console):
    while not console.stop.is_set():
        if console.blocked:
            console.stop.wait(1)
            continue
        row = console.claim()
        if row is None:
            from ..rsi.store import Store

            action = Store(console.root).next_action()
            if action:
                console.execute_rsi(action)
                continue
            console.stop.wait(0.5)
            continue
        try:
            console.execute(row)
        except Exception as exc:  # noqa: BLE001 - persist failures at the worker boundary
            if console.process is not None:
                console.terminate()
                console.process = None
                console.blocked = "执行管理异常，检查遗留 Docker 容器后使用 --recover 重启"
                console.update(row["id"], "interrupted", redact(str(exc)))
            else:
                console.update(row["id"], "failed", redact(str(exc)))


def execute_run(console, row):
    run_id = row["id"]
    if console.stop.is_set():
        console.update(run_id, "queued")
        return
    config = console.state / "inputs" / run_id / "config.json"
    model = json.loads(row["config"])["model"]
    guardian = json.loads(row["config"]).get("guardian")
    child_env = {
        **os.environ,
        **console.models.environment(model, (guardian or {}).get("model")),
        **getattr(console, "operation_environment", {}),
    }
    # Allow the independent supervisor to persist evidence and clean Docker.
    console.shutdown_seconds = (
        4 * guardian["command_seconds"] + guardian["cleanup_seconds"] + 30
        if guardian
        else 120
    )
    if model["mode"] == "live" and (
        not console.allow_live or not child_env.get(model["api_key_env"])
    ):
        raise ValueError(
            "当前服务未开启真实模型执行或缺少凭据；旧队列不绕过本次启动策略"
        )
    if (
        guardian
        and guardian.get("model")
        and guardian["mode"] == "assist"
        and not console.allow_live
    ):
        raise ValueError("当前服务未开启守护模型执行")
    argv = [
        sys.executable,
        "-u",
        "-m",
        "agent_harness_eval.cli",
        "run",
        str(config),
        "--output",
        row["path"],
    ]
    resume = read_json(console.state, config.parent / "resume.json")
    if resume:
        if resume.get("run_id") != run_id:
            raise ValueError("恢复请求与实验不匹配")
        argv.append("--resume")
        if resume.get("workbench_repair"):
            repair = safe_file(Path(row["path"]), Path(resume["workbench_repair"]))
            argv += ["--workbench-repair", str(repair)]
    with (console.state / "logs" / (run_id + ".log")).open(
        "ab" if resume else "wb"
    ) as log:
        if console.lock is None:
            raise ValueError("Execution requires the manager ownership lock")
        child_env.update(
            HARNESS_LEGACY_LOCK_FD=str(console.lock.fileno()),
            HARNESS_LEGACY_LOCK_PATH=str(console.state / "server.lock"),
        )
        # Inherited flock prevents a restarted server launching alongside an orphan CLI.
        console.process = subprocess.Popen(
            argv,
            stdout=log,
            stderr=subprocess.STDOUT,
            cwd=console.root,
            env=child_env,
            start_new_session=True,
            pass_fds=(console.lock.fileno(),),
        )
        console.update(run_id, "running", pid=console.process.pid)
        while console.process.poll() is None:
            if console.stop.wait(0.3):
                console.terminate()
                break
        code = console.process.wait()
    console.process = None
    if console.stop.is_set():
        console.update(
            run_id, "interrupted", "服务已关闭；检查 Docker 清理情况后恢复队列"
        )
    elif code:
        console.update(run_id, "failed", f"评测进程退出码 {code}；请查看执行日志")
    else:
        detail = console.detail(run_id)
        status = console.report_state(detail["report"], detail["expected"])
        console.update(
            run_id,
            "completed" if status == "completed" else "failed",
            None if status == "completed" else "执行已结束，但有异常或结果不完整",
        )


def execute_rsi(console, action):
    from ..rsi.store import Store

    store = Store(console.root)
    console.shutdown_seconds = 150
    argv = [
        sys.executable,
        "-m",
        "agent_harness_eval.cli",
        "rsi-work",
        action["id"],
        "--root",
        str(console.root),
    ]
    if console.allow_live:
        argv.append("--allow-live")
    try:
        with (store.root / "actions" / (action["id"] + ".log")).open("wb") as log:
            console.process = subprocess.Popen(
                argv,
                stdout=log,
                stderr=subprocess.STDOUT,
                cwd=console.root,
                start_new_session=True,
                env={
                    **os.environ,
                    **getattr(console, "operation_environment", {}),
                    "HARNESS_LEGACY_LOCK_FD": str(console.lock.fileno()),
                    "HARNESS_LEGACY_LOCK_PATH": str(console.state / "server.lock"),
                },
                pass_fds=(console.lock.fileno(),),
            )
            while console.process.poll() is None:
                if console.stop.wait(0.3):
                    console.terminate()
                    break
            code = console.process.wait()
        if store.action(action["id"])["status"] == "queued":
            store.finish(
                action["id"],
                "failed",
                f"Worker exited before claiming action ({code})",
            )
        # A simultaneous standalone CLI may have claimed this action. Its
        # candidate lock must be checked before marking anything interrupted.
        store.recover()
    except Exception as error:  # noqa: BLE001 - protect the shared queue worker
        if console.process:
            console.terminate()
        if store.action(action["id"])["status"] == "queued":
            store.finish(action["id"], "failed", redact(str(error)))
        store.recover()
    finally:
        console.process = None


def terminate_process(console):
    process = console.process
    if process and process.poll() is None:
        try:
            os.killpg(process.pid, signal.SIGTERM)
            process.wait(timeout=getattr(console, "shutdown_seconds", 8))
        except subprocess.TimeoutExpired:
            os.killpg(process.pid, signal.SIGKILL)
            process.wait(timeout=5)
        except ProcessLookupError:
            pass


def close_console(console):
    console.stop.set()
    if console.regrade_worker:
        console.regrade_worker.join(timeout=1)
    if console.worker:
        console.worker.join(timeout=getattr(console, "shutdown_seconds", 8) + 12)
    if console.lock:
        console.lock.close()
        console.lock = None
