"""Compatibility projections between legacy queues and the single Commands store.

New submissions from console, RSI, and regrading write directly to Commands
(``.workspace/state.sqlite``). This module isolates the remaining compatibility
adoption for pre-existing/legacy rows and read-projection updates.
"""

from pathlib import Path

from ..workspace.models import identity
from .commands import Commands


def console_job_state(root, run_id):
    """Return authoritative job status/error from Commands if registered."""
    commands = Commands(root)
    job_id = identity({"operation_key": "console:" + run_id})
    try:
        job = commands.query(job_id)
    except KeyError:
        return None
    state = job["status"]
    mapped = "paused" if state == "held" else state
    return mapped, job["error"]


def adopt_legacy_queues(manager):
    """Idempotent compatibility inbox; legacy tables remain read projections."""
    from ..integrations.tracking import tick
    from ..rsi.cycle import tick as tick_cycles

    tick(manager.root)
    tick_cycles(manager.root)

    with manager.console.connect() as db:
        rows = db.execute(
            "SELECT * FROM runs WHERE status='queued' AND historical=0 ORDER BY created"
        ).fetchall()
    for row in rows:
        from .submission import submit_console

        submit_console(manager.console, row)

    from ..rsi.store import Store

    for action in Store(manager.root).actions():
        if action["status"] == "queued":
            manager.commands.submit(
                "rsi", {"action_id": action["id"]}, key="rsi:" + action["id"]
            )

    from ..regrading import database

    owned_outputs = {
        str(Path(j["payload"]["output"]).resolve())
        for j in manager.commands.list()
        if j["kind"] == "experiment" and "output" in j["payload"]
    }
    with database() as db:
        grades = db.execute(
            "SELECT * FROM jobs WHERE status='queued' ORDER BY created"
        ).fetchall()
    for grade in grades:
        output = Path(grade["output"]).resolve()
        if output.is_relative_to(manager.console.artifacts) or str(output) in owned_outputs:
            from ..guardian.evidence import read

            state = read(output / "batch-state.json", {})
            if state and state.get("phase") not in {"completed", "failed", "interrupted"}:
                continue
            manager.commands.submit(
                "grade", {"grade_id": grade["id"]}, key="grade:" + grade["id"]
            )


def project_job_states(manager):
    """Reflect authoritative Commands job state back to legacy read tables."""
    for job in manager.commands.list():
        if job["kind"] == "grade" and job["status"] == "cancelled":
            from ..regrading import database

            with database() as db:
                db.execute(
                    "UPDATE jobs SET status='cancelled' WHERE id=? AND status IN ('queued','running')",
                    (job["payload"]["grade_id"],),
                )
        elif job["kind"] == "rsi" and job["status"] == "cancelled":
            from ..rsi.store import Store

            store = Store(manager.root)
            key = job["payload"]["action_id"]
            if store.action(key)["status"] == "queued":
                store.finish(key, "cancelled", "Cancelled before execution")
        elif job["kind"] == "console":
            state, key = job["status"], job["payload"]["run_id"]
            row = manager.console.row(key)
            if state in {"held", "paused", "pausing", "cancelled"}:
                manager.console.update(key, "paused" if state == "held" else state)
            elif state == "queued" and row["status"] == "paused":
                manager.console.update(key, "queued")
            elif state in {"failed", "interrupted"} and row["status"] in {
                "queued",
                "running",
                "pausing",
                "paused",
            }:
                manager.console.update(key, state, job["error"])


def resolve_terminal_status(manager, job):
    """Determine final job status from the underlying executor's persisted state."""
    status = "completed"
    if job["kind"] == "console":
        status = manager.console.row(job["payload"]["run_id"])["status"]
    elif job["kind"] == "rsi":
        from ..rsi.store import Store

        status = Store(manager.root).action(job["payload"]["action_id"])["status"]
    elif job["kind"] == "grade":
        from ..regrading import database

        with database() as db:
            status = db.execute(
                "SELECT status FROM jobs WHERE id=?", (job["payload"]["grade_id"],)
            ).fetchone()[0]
    if status not in {"completed", "failed", "interrupted", "cancelled"}:
        status = "interrupted"
    return status
