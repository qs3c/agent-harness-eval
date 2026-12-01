"""Shared safety, bounded JSON I/O, and secret redaction helpers for the console."""

import json
import os
import re
from datetime import UTC, datetime
from pathlib import Path

from ..manifests import load_manifest
from ..provenance import validate_tree


def now():
    return datetime.now(UTC).isoformat()


def safe_file(root, path):
    root, path = Path(root).resolve(), Path(path)
    if path.is_symlink() or not path.resolve().is_relative_to(root):
        raise ValueError("文件路径越界或为符号链接")
    return path


def read_json(root, path, *, max_bytes=16 * 1024 * 1024):
    try:
        path = safe_file(root, path)
        if path.stat().st_size > max_bytes:
            return None
        data = json.loads(
            path.read_text(),
            parse_constant=lambda value: (_ for _ in ()).throw(ValueError(value)),
        )
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def read_manifest(root):
    try:
        safe_file(root, root / "manifest.json")
        return load_manifest(root)
    except (OSError, ValueError, TypeError):
        return None


def usable_report(value):
    """Reject broken result shapes before they reach the browser tables."""
    if (
        not value
        or not isinstance(value.get("agents"), dict)
        or not isinstance(value.get("trials"), list)
    ):
        return False
    for summary in value["agents"].values():
        if not isinstance(summary, dict):
            return False
        for key in ("expected", "recorded", "missing", "errors", "scored"):
            if not isinstance(summary.get(key), int) or summary[key] < 0:
                return False
        for key in ("mean_on_scored", "cost_usd"):
            if summary.get(key) is not None and not isinstance(
                summary[key], (int, float)
            ):
                return False
    return all(
        isinstance(t, dict) and isinstance(t.get("agent"), str) for t in value["trials"]
    )


def redact(text):
    for key, value in os.environ.items():
        if (
            re.search(r"KEY|TOKEN|SECRET|PASSWORD", key, re.IGNORECASE)
            and len(value) >= 8
        ):
            text = text.replace(value, "[REDACTED]")
    text = re.sub(r'(?i)Bearer\s+[^\s"\x27]+', "Bearer [REDACTED]", text)
    return re.sub(
        r"(?:sk-[\w-]{20,}|gh[pousr]_[\w]{25,}|github_pat_[\w]{30,})",
        "[REDACTED]",
        text,
    )


__all__ = [
    "now",
    "read_json",
    "read_manifest",
    "redact",
    "safe_file",
    "usable_report",
    "validate_tree",
]
