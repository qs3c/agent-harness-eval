"""Tests for platform source vs. user data directory separation and storage settings."""

import json
import sqlite3
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from agent_harness_eval.config import load
from agent_harness_eval.console import Console
from agent_harness_eval.migration import migrate_data
from agent_harness_eval.model_pool import legacy_key
from agent_harness_eval.paths import (
    ENV_CACHE_DIR,
    ENV_CONFIG_DIR,
    ENV_DATA_DIR,
    builtin_assets_dir,
    default_cache_dir,
    default_data_dir,
    is_inside_platform_repo,
    resolve_data_dir,
    save_user_config,
)
from agent_harness_eval.web import create_app


def test_unconfigured_data_dir_requires_explicit_setup(tmp_path, monkeypatch):
    monkeypatch.delenv(ENV_DATA_DIR, raising=False)
    monkeypatch.setenv(ENV_CONFIG_DIR, str(tmp_path / "cfg"))
    assert default_data_dir() is None
    with pytest.raises(ValueError, match="尚未配置用户数据目录"):
        resolve_data_dir()


def test_user_config_persists_data_dir_and_cache_dir(tmp_path, monkeypatch):
    monkeypatch.delenv(ENV_DATA_DIR, raising=False)
    monkeypatch.delenv(ENV_CACHE_DIR, raising=False)
    monkeypatch.setenv(ENV_CONFIG_DIR, str(tmp_path / "cfg"))

    chosen_data = tmp_path / "big-disk" / "ahe-data"
    chosen_cache = tmp_path / "big-disk" / "ahe-cache"
    save_user_config(data_dir=chosen_data, cache_dir=chosen_cache)

    assert default_data_dir() == chosen_data.resolve()
    assert resolve_data_dir() == chosen_data.resolve()
    assert default_cache_dir() == chosen_cache.resolve()

    # Env var takes precedence over config.json
    env_override = tmp_path / "env-data"
    monkeypatch.setenv(ENV_DATA_DIR, str(env_override))
    assert default_data_dir() == env_override.resolve()
    assert resolve_data_dir() == env_override.resolve()


def test_resolve_data_dir_blocks_platform_repo_unless_allowed():
    repo_root = Path(__file__).resolve().parents[1]
    assert is_inside_platform_repo(repo_root)
    assert is_inside_platform_repo(repo_root / "artifacts")

    with pytest.raises(ValueError, match="数据目录不能位于平台源码仓库内"):
        resolve_data_dir(repo_root)

    with pytest.raises(ValueError, match="数据目录不能位于平台源码仓库内"):
        resolve_data_dir(repo_root / "nested" / "subdir")

    assert resolve_data_dir(repo_root, allow_in_repo=True) == repo_root.resolve()


def test_builtin_assets_load_and_resolve_user_datasets(tmp_path):
    controls = builtin_assets_dir() / "experiments" / "controls.json"
    assert controls.is_file()
    exp = load(controls, data_dir=tmp_path)
    assert exp.name == "file-task-controls"
    assert len(exp.benchmark.tasks) == 2

    task_dir = tmp_path / "datasets" / "swe-smoke" / "django__django-13741"
    task_dir.mkdir(parents=True)
    (task_dir / "task.toml").write_text(
        'version = "1.0"\n[metadata]\n[verifier]\ntimeout_sec = 60\n[agent]\ntimeout_sec = 60\n[environment]\nbuild_timeout_sec = 60\ncpus = 1\nmemory_mb = 512\nstorage_mb = 1024\n'
    )
    swe_exp = load(builtin_assets_dir() / "experiments" / "swe-controls.json", data_dir=tmp_path)
    assert swe_exp.benchmark.tasks == [task_dir.resolve()]


def test_console_discovers_builtin_templates_in_empty_data_dir(tmp_path):
    console = Console(tmp_path)
    rows = {row["id"]: row for row in console.templates()}

    assert "controls" in rows
    assert rows["controls"]["origin"] == "builtin"
    assert rows["controls"]["available"] is True

    exp, selection = console.prepare({"template": "controls"})
    assert exp["name"] == "file-task-controls"
    assert len(exp["benchmark"]["tasks"]) == 2
    assert selection is None

    user_dir = tmp_path / "experiments"
    user_dir.mkdir()
    override = json.loads((builtin_assets_dir() / "experiments" / "controls.json").read_text())
    override["name"] = "user-custom-controls"
    override["benchmark"]["tasks"] = [
        str(builtin_assets_dir() / "tasks" / "file-create")
    ]
    (user_dir / "controls.json").write_text(json.dumps(override))

    updated = {row["id"]: row for row in console.templates()}
    assert updated["controls"]["origin"] == "user"
    assert updated["controls"]["name"] == "user-custom-controls"


def test_legacy_key_does_not_probe_sibling_platform_repo(tmp_path, monkeypatch):
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    sibling_repo = tmp_path / "agent-harness-eval"
    sibling_repo.mkdir()
    (sibling_repo / ".env").write_text("DEEPSEEK_API_KEY=should-not-leak\n")

    user_dir = tmp_path / "user-workspace"
    user_dir.mkdir()
    assert legacy_key(user_dir) == ""

    (user_dir / ".env").write_text("DEEPSEEK_API_KEY=from-user-dir\n")
    assert legacy_key(user_dir) == "from-user-dir"


def test_storage_settings_api_and_frontend_wiring(tmp_path, monkeypatch):
    monkeypatch.delenv(ENV_DATA_DIR, raising=False)
    monkeypatch.delenv(ENV_CACHE_DIR, raising=False)
    monkeypatch.setenv(ENV_CONFIG_DIR, str(tmp_path / "cfg"))

    workspace = tmp_path / "ws"
    workspace.mkdir()
    client = TestClient(create_app(workspace), base_url="http://localhost")

    res = client.get("/api/settings/storage")
    assert res.status_code == 200
    body = res.json()
    assert body["active_data_dir"] == str(workspace.resolve())
    assert body["storage_configured"] is False
    assert body["active_disk"]["total_gib"] > 0

    # Rejects relative path and in-repo path
    headers = {"Origin": "http://localhost"}
    bad_rel = client.put("/api/settings/storage", headers=headers, json={"data_dir": "relative/dir"})
    assert bad_rel.status_code == 422

    repo_root = Path(__file__).resolve().parents[1]
    bad_repo = client.put("/api/settings/storage", headers=headers, json={"data_dir": str(repo_root)})
    assert bad_repo.status_code == 422

    # Persists new external path and flags needs_restart when different from active workspace
    next_dir = tmp_path / "external-storage"
    next_cache = tmp_path / "external-cache"
    saved = client.put(
        "/api/settings/storage",
        headers=headers,
        json={"data_dir": str(next_dir), "cache_dir": str(next_cache)},
    )
    assert saved.status_code == 200
    payload = saved.json()
    assert payload["storage_configured"] is True
    assert payload["configured_data_dir"] == str(next_dir.resolve())
    assert payload["configured_cache_dir"] == str(next_cache.resolve())
    assert payload["needs_restart"] is True

    # Frontend exposes storage nav, script, and onboarding step
    static_dir = Path(__file__).resolve().parents[1] / "src" / "agent_harness_eval" / "static"
    index_html = (static_dir / "index.html").read_text(encoding="utf-8")
    assert 'href="#storage"' in index_html
    assert "/static/storage.js" in index_html
    home_js = (static_dir / "home.js").read_text(encoding="utf-8")
    assert "/api/settings/storage" in home_js
    assert "确认数据存储位置" in home_js


def test_migrate_data_dry_run_and_apply_rewrites_console_paths(tmp_path, monkeypatch):
    monkeypatch.delenv(ENV_DATA_DIR, raising=False)
    monkeypatch.setenv(ENV_CONFIG_DIR, str(tmp_path / "cfg"))

    legacy = tmp_path / "old-repo"
    target = tmp_path / "external-data"
    (legacy / "artifacts" / "run-001").mkdir(parents=True)
    manifest = legacy / "artifacts" / "run-001" / "manifest.json"
    manifest.write_text(json.dumps({"frozen": True, "original_path": str(legacy / "artifacts" / "run-001")}))
    (legacy / "rsi-profiles").mkdir()
    (legacy / "rsi-profiles" / "my-agent.json").write_text('{"id": "my-agent"}')
    (legacy / "console_reviews.json").write_text('{"reviews": []}')

    console_dir = legacy / ".console"
    console_dir.mkdir()
    db_path = console_dir / "runs.sqlite3"
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "CREATE TABLE runs (id TEXT PRIMARY KEY, path TEXT UNIQUE NOT NULL, config TEXT NOT NULL, status TEXT NOT NULL, created TEXT NOT NULL, updated TEXT NOT NULL, historical INTEGER NOT NULL DEFAULT 0, error TEXT, pid INTEGER)"
        )
        conn.execute(
            "INSERT INTO runs VALUES (?,?,?,?,?,?,0,NULL,NULL)",
            ("run-001", str((legacy / "artifacts" / "run-001").resolve()), "{}", "completed", "2026-01-01", "2026-01-01"),
        )

    preview = migrate_data(legacy, target, apply=False)
    assert preview["dry_run"] is True
    assert not target.exists()
    assert {item["name"] for item in preview["items"]} == {
        ".console",
        "artifacts",
        "rsi-profiles",
        "console_reviews.json",
    }

    applied = migrate_data(legacy, target, apply=True, set_default=True)
    assert applied["dry_run"] is False
    assert applied["source_preserved"] is True
    assert applied["rewritten_run_paths"] == 1
    assert applied["saved_as_default"] is True
    assert default_data_dir() == target.resolve()
    assert (legacy / "artifacts" / "run-001" / "manifest.json").is_file()
    assert (target / "rsi-profiles" / "my-agent.json").read_text() == '{"id": "my-agent"}'

    # Frozen manifest must remain untouched
    assert json.loads((target / "artifacts" / "run-001" / "manifest.json").read_text()) == json.loads(manifest.read_text())

    # Console SQLite run path must point to target/artifacts/run-001
    with sqlite3.connect(target / ".console" / "runs.sqlite3") as conn:
        row = conn.execute("SELECT path FROM runs WHERE id='run-001'").fetchone()
        assert Path(row[0]).resolve() == (target / "artifacts" / "run-001").resolve()

    # Running again skips existing target items safely
    rerun = migrate_data(legacy, target, apply=True)
    assert all(item["status"] == "skipped_exists" for item in rerun["items"])


def test_migrate_data_rejects_platform_repo_as_target(tmp_path):
    repo_root = Path(__file__).resolve().parents[1]
    with pytest.raises(ValueError, match="数据目录不能位于平台源码仓库内"):
        migrate_data(tmp_path, repo_root, apply=False)
