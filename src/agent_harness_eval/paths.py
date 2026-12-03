"""Platform asset vs. user data directory resolution, persistent config, and in-repo guard."""

from __future__ import annotations

import json
import os
import shutil
import sys
from pathlib import Path

APP_NAME = "agent-harness-eval"
ENV_DATA_DIR = "AHE_DATA_DIR"
ENV_CACHE_DIR = "AHE_CACHE_DIR"
ENV_CONFIG_DIR = "AHE_CONFIG_DIR"

# Directories and files belonging to a user workspace that must stay out of the platform repo.
USER_DATA_DIRS = (
    ".console",
    ".workspace",
    ".rsi",
    "artifacts",
    "rsi-profiles",
    "datasets",
    "experiments",
)
USER_DATA_FILES = (
    "console_reviews.json",
)


def user_config_dir() -> Path:
    """Return the small OS config directory storing only path pointers (never large data)."""
    configured = os.environ.get(ENV_CONFIG_DIR, "").strip()
    if configured:
        return Path(configured).expanduser().resolve()
    if sys.platform == "win32":
        base = os.environ.get("APPDATA", "").strip()
        root = Path(base) if base else (Path.home() / "AppData" / "Roaming")
        return (root / APP_NAME).resolve()
    xdg = os.environ.get("XDG_CONFIG_HOME", "").strip()
    root = Path(xdg) if xdg else (Path.home() / ".config")
    return (root / APP_NAME).resolve()


def user_config_path() -> Path:
    return user_config_dir() / "config.json"


def load_user_config() -> dict:
    path = user_config_path()
    if not path.is_file() or path.is_symlink():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _validate_path_input(raw: str | Path, *, label: str, allow_in_repo: bool = False) -> Path:
    text = str(raw).strip()
    if not text or any(ch in text for ch in ("\r", "\n", "\0")):
        raise ValueError(f"{label}路径无效")
    target = Path(text).expanduser().resolve()
    if not allow_in_repo:
        repo = find_platform_repo_root(target)
        if repo is not None:
            raise ValueError(
                f"{label}不能位于平台源码仓库内（{target} 位于 {repo}），请选择仓库外的大容量磁盘路径。"
            )
    return target


def save_user_config(
    *,
    data_dir: Path | str | None = None,
    cache_dir: Path | str | None = None,
    clear_cache_dir: bool = False,
    allow_in_repo: bool = False,
) -> dict:
    """Persist user-chosen data_dir / cache_dir pointers to config.json."""
    current = load_user_config()
    if data_dir is not None:
        resolved_data = _validate_path_input(data_dir, label="数据目录", allow_in_repo=allow_in_repo)
        current["data_dir"] = str(resolved_data)
    if clear_cache_dir:
        current.pop("cache_dir", None)
    elif cache_dir is not None:
        resolved_cache = _validate_path_input(cache_dir, label="缓存目录", allow_in_repo=allow_in_repo)
        current["cache_dir"] = str(resolved_cache)

    path = user_config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(current, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)
    return current


def configured_data_dir() -> tuple[Path | None, str]:
    """Return (path, source) where source is 'env', 'config', or 'unconfigured'."""
    env_val = os.environ.get(ENV_DATA_DIR, "").strip()
    if env_val:
        return Path(env_val).expanduser().resolve(), "env"
    cfg_val = str(load_user_config().get("data_dir") or "").strip()
    if cfg_val:
        return Path(cfg_val).expanduser().resolve(), "config"
    return None, "unconfigured"


def default_data_dir() -> Path | None:
    """Return the configured user data directory, or None when not yet configured."""
    path, _ = configured_data_dir()
    return path


def default_cache_dir() -> Path:
    """Return the host-shared cache directory (budget ledger & official regrading)."""
    configured = os.environ.get(ENV_CACHE_DIR, "").strip()
    if configured:
        return Path(configured).expanduser().resolve()
    cfg_val = str(load_user_config().get("cache_dir") or "").strip()
    if cfg_val:
        return Path(cfg_val).expanduser().resolve()
    return (Path.home() / ".cache" / APP_NAME).resolve()


def builtin_assets_dir() -> Path:
    """Return the read-only directory containing packaged built-in templates and smoke tasks."""
    return Path(__file__).resolve().parent / "builtin_assets"


def disk_usage_info(path: Path | str | None) -> dict | None:
    """Inspect free/total disk space for *path* (walking up to the nearest existing parent)."""
    if path is None:
        return None
    target = Path(path).expanduser().resolve()
    probe = target
    while not probe.exists() and probe.parent != probe:
        probe = probe.parent
    try:
        usage = shutil.disk_usage(probe)
    except OSError:
        return None
    gib = 1024 ** 3
    free_gib = round(usage.free / gib, 1)
    total_gib = round(usage.total / gib, 1)
    used_pct = round((usage.used / usage.total) * 100, 1) if usage.total else 0.0
    return {
        "path": str(target),
        "probe_path": str(probe),
        "exists": target.exists(),
        "free_gib": free_gib,
        "total_gib": total_gib,
        "used_pct": used_pct,
        "low_space": free_gib < 20.0,
    }


def _is_platform_repo_root(directory: Path) -> bool:
    pyproject = directory / "pyproject.toml"
    git_entry = directory / ".git"
    if not pyproject.is_file() or not git_entry.exists():
        return False
    try:
        text = pyproject.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return False
    return 'name = "agent-harness-eval"' in text or "name = 'agent-harness-eval'" in text


def find_platform_repo_root(path: Path | str) -> Path | None:
    """Return the enclosing platform repository root if *path* lies inside it, else None."""
    resolved = Path(path).expanduser().resolve()
    candidates = (resolved, *resolved.parents)
    for directory in candidates:
        if _is_platform_repo_root(directory):
            return directory
    return None


def is_inside_platform_repo(path: Path | str) -> bool:
    """Return True when *path* is the platform source repo or a subdirectory of it."""
    return find_platform_repo_root(path) is not None


def resolve_data_dir(
    explicit: Path | str | None = None,
    *,
    allow_in_repo: bool = False,
) -> Path:
    """Resolve the user data directory; require explicit setup when unconfigured and block in-repo writes."""
    if explicit is not None:
        target = Path(explicit).expanduser().resolve()
    else:
        configured, _ = configured_data_dir()
        if configured is None:
            example = r"D:\ahe-data" if sys.platform == "win32" else "/data/agent-harness-eval"
            raise ValueError(
                "尚未配置用户数据目录（为避免静默占满系统盘，平台不会自动写入默认目录）。"
                f"请先运行 `agent-harness-eval config set-data-dir {example}` 设置一个大容量磁盘目录，"
                f"或在命令中显式传入 `--data-dir <路径>` / 设置环境变量 `{ENV_DATA_DIR}`。"
            )
        target = configured

    if not allow_in_repo:
        repo = find_platform_repo_root(target)
        if repo is not None:
            raise ValueError(
                f"数据目录不能位于平台源码仓库内（{target} 位于 {repo}）。"
                f"请通过 `agent-harness-eval config set-data-dir <路径>` 或 `--data-dir` / `{ENV_DATA_DIR}` 指定仓库外路径；"
                "如需迁移仓库内旧数据，请先运行 `agent-harness-eval migrate-data --from . --to <新路径>`；"
                "仅开发调试时可附加 --allow-in-repo-data。"
            )
    return target


def storage_status(active_root: Path | str | None = None) -> dict:
    """Build a JSON-serializable summary of current and configured storage paths."""
    cfg = load_user_config()
    cfg_data = str(cfg.get("data_dir") or "").strip() or None
    cfg_cache = str(cfg.get("cache_dir") or "").strip() or None
    env_data = os.environ.get(ENV_DATA_DIR, "").strip() or None
    env_cache = os.environ.get(ENV_CACHE_DIR, "").strip() or None
    active = str(Path(active_root).expanduser().resolve()) if active_root is not None else None
    effective_cache = str(default_cache_dir())

    needs_restart = bool(active and cfg_data and Path(active).resolve() != Path(cfg_data).resolve())
    return {
        "active_data_dir": active,
        "configured_data_dir": cfg_data,
        "configured_cache_dir": cfg_cache,
        "effective_cache_dir": effective_cache,
        "env_data_dir": env_data,
        "env_cache_dir": env_cache,
        "config_file": str(user_config_path()),
        "storage_configured": bool(cfg_data or env_data),
        "needs_restart": needs_restart,
        "active_disk": disk_usage_info(active) if active else None,
        "configured_disk": disk_usage_info(cfg_data) if cfg_data else None,
        "cache_disk": disk_usage_info(effective_cache),
        "platform": sys.platform,
    }


def add_data_dir_args(parser) -> None:
    """Register unified --data-dir (alias --root) and --allow-in-repo-data flags."""
    parser.add_argument(
        "--data-dir",
        "--root",
        dest="root",
        type=Path,
        default=None,
        help="用户数据目录（优先级：--data-dir > AHE_DATA_DIR > config.json；未配置时需先执行 config set-data-dir）",
    )
    parser.add_argument(
        "--allow-in-repo-data",
        action="store_true",
        help="允许在平台源码仓库内写入用户数据（仅限开发调试）",
    )
