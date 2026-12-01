"""Local experiment console facade; operations/Commands owns execution state."""

import hashlib
import json
import sqlite3
import subprocess
import threading
from contextlib import contextmanager
from pathlib import Path

from ..config import Experiment
from .runner import (
    claim_next_run,
    close_console,
    execute_rsi,
    execute_run,
    start_legacy_workers,
    terminate_process,
    work_loop,
)
from .safety import (
    now,
    read_json,
    read_manifest,
    redact,
    safe_file,
    usable_report,
    validate_tree,
)
from .submission import (
    Submission,
    benchmark_catalog,
    freeze_and_submit,
    list_templates,
    prepare_submission,
)
from .views import (
    build_comparison,
    build_detail,
    build_regrading_view,
    collect_evidence,
    compare_runs,
    list_runs,
    read_run_logs,
    report_state,
    set_official_regrading_policy,
    submit_batch_regrading,
)


class Console:
    def __init__(self, root: Path, allow_live=False):
        self.root = root.resolve()
        self.state = self.root / ".console"
        self.artifacts = self.root / "artifacts"
        self.allow_live = allow_live
        self.state.mkdir(exist_ok=True)
        self.artifacts.mkdir(exist_ok=True)
        for folder in ("inputs", "logs"):
            (self.state / folder).mkdir(exist_ok=True)
        self.db = self.state / "runs.sqlite3"
        with self.connect() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS runs (
                id TEXT PRIMARY KEY, path TEXT UNIQUE NOT NULL, config TEXT NOT NULL,
                status TEXT NOT NULL, created TEXT NOT NULL, updated TEXT NOT NULL,
                historical INTEGER NOT NULL DEFAULT 0, error TEXT, pid INTEGER)""")
        self.stop = threading.Event()
        self.regrade_worker = None
        self.worker = None
        self.process = None
        self.lock = None
        self.blocked = None
        from ..model_pool import ModelPool

        self.models = ModelPool(self.root)
        self.models.migrate()

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.db, timeout=10)
        db.row_factory = sqlite3.Row
        try:
            with db:
                yield db
        finally:
            db.close()

    def templates(self):
        return list_templates(self)

    def benchmarks(self, templates=None):
        return benchmark_catalog(self, templates=templates)

    def prepare(self, data, *, authorization=True):
        return prepare_submission(self, data, authorization=authorization)

    def preflight(self, data):
        from ..local_flow import preflight

        config, selection = self.prepare(data, authorization=False)
        return preflight(self, config, selection)

    def submit(self, data):
        return freeze_and_submit(self, data)

    def import_history(self):
        with self.connect() as db:
            for path in sorted(self.artifacts.iterdir()):
                if not path.is_dir() or path.is_symlink():
                    continue
                manifest = read_manifest(path)
                if not manifest or not isinstance(manifest.get("experiment"), dict):
                    continue
                try:
                    config = Experiment.model_validate(
                        manifest["experiment"]
                    ).model_dump(mode="json")
                except ValueError:
                    continue
                identity = (
                    "history-" + hashlib.sha256(path.name.encode()).hexdigest()[:20]
                )
                stamp = manifest.get("created_at") or now()
                db.execute(
                    "INSERT OR IGNORE INTO runs VALUES (?,?,?,?,?,?,1,NULL,NULL)",
                    (
                        identity,
                        str(path),
                        json.dumps(config),
                        "incomplete",
                        stamp,
                        stamp,
                    ),
                )

    def row(self, run_id):
        with self.connect() as db:
            row = db.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone()
        if row is None:
            raise KeyError("找不到运行")
        return dict(row)

    def evidence(self, row):
        return collect_evidence(self, row)

    @staticmethod
    def report_state(report, expected):
        return report_state(report, expected)

    def detail(self, run_id):
        return build_detail(self, run_id)

    def regrading_view(self, output, state):
        return build_regrading_view(output, state)

    def set_official_regrading(self, run_id, enabled):
        return set_official_regrading_policy(self, run_id, enabled)

    def submit_regrading(self, run_id, number):
        return submit_batch_regrading(self, run_id, number)

    def runs(self):
        return list_runs(self)

    def logs(self, run_id):
        return read_run_logs(self, run_id)

    def comparison(self, run_id):
        return build_comparison(self, run_id)

    def compare(self, left, right):
        return compare_runs(self, left, right)

    def update(self, run_id, status, error=None, pid=None):
        with self.connect() as db:
            db.execute(
                "UPDATE runs SET status=?,error=?,pid=?,updated=? WHERE id=?",
                (status, error, pid, now(), run_id),
            )

    def claim(self):
        return claim_next_run(self)

    def start(self):
        start_legacy_workers(self)

    def work(self):
        work_loop(self)

    def execute(self, row):
        execute_run(self, row)

    def execute_rsi(self, action):
        execute_rsi(self, action)

    def terminate(self):
        terminate_process(self)

    def close(self):
        close_console(self)


__all__ = [
    "Console",
    "Submission",
    "now",
    "read_json",
    "read_manifest",
    "redact",
    "safe_file",
    "usable_report",
    "validate_tree",
]
