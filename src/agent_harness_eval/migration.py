"""Safe user-data migration from a legacy in-repo workspace to an external DATA_DIR."""

from __future__ import annotations

import shutil
import sqlite3
from pathlib import Path

from .paths import resolve_data_dir, save_user_config

MIGRATABLE_DIRS = (
    ".console",
    ".workspace",
    ".rsi",
    "artifacts",
    "rsi-profiles",
    "datasets",
)
MIGRATABLE_FILES = (
    "console_reviews.json",
)


def _measure(path: Path) -> tuple[int, int]:
    if path.is_file() or path.is_symlink():
        try:
            return 1, path.stat().st_size
        except OSError:
            return 1, 0
    files = 0
    total_bytes = 0
    for item in path.rglob("*"):
        if item.is_file() and not item.is_symlink():
            files += 1
            try:
                total_bytes += item.stat().st_size
            except OSError:
                pass
    return files, total_bytes


def _rewrite_console_run_paths(source: Path, target: Path) -> int:
    db_path = target / ".console" / "runs.sqlite3"
    if not db_path.is_file():
        return 0
    old_artifacts = (source / "artifacts").resolve()
    new_artifacts = (target / "artifacts").resolve()
    rewritten = 0
    conn = sqlite3.connect(db_path, timeout=15)
    try:
        conn.row_factory = sqlite3.Row
        tables = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        if "runs" not in tables:
            return 0
        rows = conn.execute("SELECT id, path FROM runs").fetchall()
        for row in rows:
            raw = row["path"]
            if not raw:
                continue
            try:
                rel = Path(raw).resolve().relative_to(old_artifacts)
            except ValueError:
                continue
            updated = str(new_artifacts / rel)
            if updated != raw:
                conn.execute("UPDATE runs SET path=? WHERE id=?", (updated, row["id"]))
                rewritten += 1
        conn.commit()
    finally:
        conn.close()
    return rewritten


def migrate_data(
    source: Path | str,
    target: Path | str | None = None,
    *,
    apply: bool = False,
    include_experiments: bool = False,
    set_default: bool = False,
) -> dict:
    """Preview (default) or copy user data from *source* to an external *target* directory."""
    src = Path(source).expanduser().resolve()
    if not src.is_dir():
        raise ValueError(f"源目录不存在：{src}")
    dst = resolve_data_dir(target, allow_in_repo=False)
    if src == dst or src in dst.parents or dst in src.parents:
        raise ValueError(f"源目录与目标目录不能相同或互为父子目录：{src} -> {dst}")

    dir_names = list(MIGRATABLE_DIRS)
    if include_experiments:
        dir_names.append("experiments")

    items = []
    for name in dir_names:
        entry = src / name
        if entry.is_dir() and not entry.is_symlink():
            files, size_bytes = _measure(entry)
            dest_entry = dst / name
            items.append(
                {
                    "name": name,
                    "kind": "dir",
                    "source": str(entry),
                    "target": str(dest_entry),
                    "files": files,
                    "bytes": size_bytes,
                    "status": "exists_in_target" if dest_entry.exists() else "pending",
                }
            )
    for name in MIGRATABLE_FILES:
        entry = src / name
        if entry.is_file() and not entry.is_symlink():
            files, size_bytes = _measure(entry)
            dest_entry = dst / name
            items.append(
                {
                    "name": name,
                    "kind": "file",
                    "source": str(entry),
                    "target": str(dest_entry),
                    "files": files,
                    "bytes": size_bytes,
                    "status": "exists_in_target" if dest_entry.exists() else "pending",
                }
            )

    rewritten_runs = 0
    saved_default = False
    if apply:
        dst.mkdir(parents=True, exist_ok=True)
        for item in items:
            if item["status"] == "exists_in_target":
                item["status"] = "skipped_exists"
                continue
            entry = Path(item["source"])
            dest_entry = Path(item["target"])
            if item["kind"] == "dir":
                shutil.copytree(entry, dest_entry, symlinks=True)
            else:
                shutil.copy2(entry, dest_entry)
            item["status"] = "copied"
        rewritten_runs = _rewrite_console_run_paths(src, dst)
        if set_default:
            save_user_config(data_dir=dst)
            saved_default = True

    return {
        "dry_run": not apply,
        "source": str(src),
        "target": str(dst),
        "items": items,
        "rewritten_run_paths": rewritten_runs,
        "saved_as_default": saved_default,
        "source_preserved": True,
        "next_step": (
            (
                f"已将 {dst} 设为默认数据目录，直接启动服务即可生效；核验无误后再手工清理旧仓库目录。"
                if saved_default
                else f"核验新目录数据无误后，请运行 `agent-harness-eval config set-data-dir {dst}` 将其设为默认目录，确认运行正常再手工清理旧仓库内的用户数据目录。"
            )
            if apply
            else "当前为预览模式，未写入任何文件；确认后附加 --apply（可同时加 --set-default）执行复制迁移。"
        ),
    }
