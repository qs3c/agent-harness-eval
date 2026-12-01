"""Fixed-SHA builtin source acquisition and read-only source preflight; no repository hooks run on the host."""

import os
import re
import shutil
import subprocess
from pathlib import Path
from urllib.parse import urlsplit


def _clean_git_env():
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_TERMINAL_PROMPT="0")
    return env


def _classify_remote_error(stderr: str, source_type: str):
    lower = (stderr or "").lower()
    if any(
        token in lower
        for token in (
            "authentication failed",
            "could not read username",
            "terminal prompts disabled",
            "repository not found",
            "http basic: access denied",
            "401",
            "403",
            "permission denied",
            "access denied",
        )
    ):
        return (
            "auth_required",
            "仓库需要鉴权或不存在（可能是私有仓库）",
            [
                "如果这是私有仓库，V1 不在平台中保存 Git 密钥：建议先在本机终端 git clone 到本地目录，再填写该本地 Git 绝对路径接入。",
                "如果应为公开仓库，请确认仓库链接拼写正确且可见性已设为 Public。",
            ],
        )
    if any(
        token in lower
        for token in (
            "could not resolve host",
            "failed to connect",
            "connection timed out",
            "network is unreachable",
            "ssl",
            "gnutls",
            "proxy",
            "reset by peer",
            "unable to access",
        )
    ):
        tips = [
            "请检查本机网络连接或 HTTPS 代理（HTTP_PROXY / HTTPS_PROXY）配置。",
            "也可先将仓库克隆到本地，直接填写本地 Git 目录绝对路径接入。",
        ]
        if source_type == "github":
            tips.append("若 GitHub 访问不稳定，可将仓库镜像到 Gitee 后使用 Gitee HTTPS 地址接入。")
        return ("network_error", "无法连接到远端代码托管平台（网络不通、超时或 SSL/代理异常）", tips)
    return (
        "git_error",
        "远端 Git 预检失败",
        [
            "请确认仓库地址与分支名称正确，且本机已安装可用版本的 git。",
            "如需排查，可在本机终端运行 git ls-remote 验证连通性。",
        ],
    )


def preflight_source(repo_input: str, ref: str = "main", *, runner=subprocess.run):
    """Lightweight read-only preflight check before queueing a build or onboarding job."""
    from .sources import SUPPORTED_HOSTS, repository

    raw = (repo_input or "").strip()
    ref = (ref or "main").strip()
    base = {
        "ok": False,
        "category": "invalid_input",
        "source_type": "unknown",
        "normalized_repository": None,
        "ref": ref,
        "resolved_sha": None,
        "summary": "",
        "suggestions": [],
        "warnings": [],
    }
    if not raw:
        return {
            **base,
            "summary": "请填写 Agent 源码仓库地址或本机 Git 目录路径",
            "suggestions": ["支持 GitHub / Gitee / GitLab HTTPS 地址，或平台主机上的本地 Git 仓库绝对路径。"],
        }
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/-]*", ref) or ".." in ref or "//" in ref or ref.endswith(("/", ".lock")):
        return {
            **base,
            "summary": f"分支或 ref「{ref}」格式无效",
            "suggestions": ["请填写合法的 Git 分支名、标签名或 HEAD（例如 main、master）。"],
        }
    if raw.startswith("git@") or raw.startswith("ssh://"):
        return {
            **base,
            "category": "ssh_not_supported",
            "summary": "暂不支持直接填写 SSH 仓库地址",
            "suggestions": [
                "公开仓库请改用 HTTPS 地址（例如 https://github.com/owner/repo 或 https://gitee.com/owner/repo）。",
                "私有仓库请先在本机通过 SSH 克隆到本地目录，再填写该本地 Git 仓库的绝对路径。",
            ],
        }
    if raw.startswith("http://"):
        return {
            **base,
            "category": "invalid_input",
            "summary": "不支持明文 HTTP 仓库地址",
            "suggestions": ["请改用 HTTPS 仓库地址，或先克隆到本地后填写本机 Git 绝对路径。"],
        }
    if raw.startswith("https://"):
        url = urlsplit(raw)
        if url.username or url.password:
            return {
                **base,
                "category": "credentials_forbidden",
                "summary": "仓库地址不能内嵌用户名或访问令牌",
                "suggestions": [
                    "出于安全底线，凭据不会写入配置或源码记录。",
                    "私有仓库请先在本机克隆到本地目录，再使用本地 Git 目录路径接入。",
                ],
            }
        if url.hostname not in SUPPORTED_HOSTS:
            return {
                **base,
                "category": "unsupported_host",
                "summary": f"暂不支持远端域名「{url.hostname or raw}」",
                "suggestions": [
                    "V1 远端地址支持 github.com、gitee.com、gitlab.com 的 HTTPS 仓库。",
                    "若源码托管在其他私有 Git 服务，请先克隆到本机，再填写本地 Git 目录绝对路径。",
                ],
            }
        source_type = SUPPORTED_HOSTS[url.hostname]
        try:
            normalized = repository(raw)
        except ValueError as exc:
            return {
                **base,
                "source_type": source_type,
                "summary": str(exc),
                "suggestions": ["请使用完整仓库地址，例如 https://github.com/owner/repo。"],
            }
        env = _clean_git_env()
        selected = ref if ref == "HEAD" or ref.startswith("refs/") else "refs/heads/" + ref
        try:
            result = runner(
                ["git", "-c", "http.version=HTTP/1.1", "ls-remote", "--exit-code", "--", normalized, selected],
                env=env,
                capture_output=True,
                text=True,
                timeout=15,
            )
        except subprocess.TimeoutExpired:
            return {
                **base,
                "category": "network_error",
                "source_type": source_type,
                "normalized_repository": normalized,
                "summary": "连接远端仓库超时（15 秒）",
                "suggestions": [
                    "请检查网络或 HTTPS 代理设置，或将仓库克隆到本地后使用本地路径接入。",
                    "若访问 GitHub 较慢，可考虑镜像到 Gitee 后重试。",
                ],
            }
        except OSError as exc:
            return {
                **base,
                "category": "git_error",
                "source_type": source_type,
                "normalized_repository": normalized,
                "summary": f"无法执行 git 预检：{exc}",
                "suggestions": ["请确认平台主机已安装 git 并在 PATH 中可用。"],
            }
        if result.returncode == 0 and result.stdout.strip():
            rows = [line for line in result.stdout.splitlines() if line.strip()]
            sha = rows[0].split()[0]
            return {
                **base,
                "ok": True,
                "category": "ok",
                "source_type": source_type,
                "normalized_repository": normalized,
                "resolved_sha": sha,
                "summary": f"预检通过：已确认 {source_type} 仓库可达，分支 {ref} 指向 {sha[:12]}",
                "suggestions": [],
                "warnings": [],
            }
        if result.returncode == 2 and not (result.stderr or "").strip():
            # Remote was reachable, but ref was not found.
            return {
                **base,
                "category": "ref_not_found",
                "source_type": source_type,
                "normalized_repository": normalized,
                "summary": f"仓库可访问，但未找到分支或 ref「{ref}」",
                "suggestions": [
                    "请确认仓库默认分支名称（常见为 main 或 master），修改「分支 / ref」后重新预检。",
                ],
            }
        category, summary, suggestions = _classify_remote_error(result.stderr or "", source_type)
        # Double-check whether HEAD is reachable when ls-remote exited non-zero without auth/network stderr
        if category == "git_error":
            try:
                head_probe = runner(
                    ["git", "-c", "http.version=HTTP/1.1", "ls-remote", "--exit-code", "--", normalized, "HEAD"],
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=10,
                )
                if head_probe.returncode == 0 and head_probe.stdout.strip():
                    return {
                        **base,
                        "category": "ref_not_found",
                        "source_type": source_type,
                        "normalized_repository": normalized,
                        "summary": f"仓库可访问，但未找到分支或 ref「{ref}」",
                        "suggestions": ["请确认默认分支名称（常见为 main 或 master），修改后重新预检。"],
                    }
            except (subprocess.TimeoutExpired, OSError):
                pass
        return {
            **base,
            "category": category,
            "source_type": source_type,
            "normalized_repository": normalized,
            "summary": summary,
            "suggestions": suggestions,
        }

    # Local path preflight
    path = Path(raw)
    if not path.is_absolute():
        return {
            **base,
            "category": "invalid_local_path",
            "source_type": "local",
            "summary": "本地源码路径必须使用绝对路径",
            "suggestions": ["请填写平台主机上的绝对路径，例如 /home/yourname/my-agent。"],
        }
    if not path.exists() or not path.is_dir():
        return {
            **base,
            "category": "path_not_found",
            "source_type": "local",
            "summary": f"本地目录不存在或不可访问：{path}",
            "suggestions": ["请确认目录路径拼写正确，且运行平台的当前用户具备读取权限。"],
        }
    if not (path / ".git").exists():
        return {
            **base,
            "category": "not_git_repo",
            "source_type": "local",
            "summary": "该本地目录不是 Git 仓库（缺少 .git）",
            "suggestions": [
                f"请先在该目录初始化 Git 并提交一次代码：cd {path} && git init && git add . && git commit -m \"init\"",
                "初始化并提交完成后，重新点击「预检源码地址」。",
            ],
        }
    resolved = str(path.resolve())
    env = _clean_git_env()
    try:
        rev = runner(
            ["git", "-C", resolved, "rev-parse", "--verify", ref + "^{commit}"],
            env=env,
            capture_output=True,
            text=True,
            timeout=10,
        )
    except (subprocess.TimeoutExpired, OSError) as exc:
        return {
            **base,
            "category": "git_error",
            "source_type": "local",
            "normalized_repository": resolved,
            "summary": f"读取本地 Git 仓库失败：{exc}",
            "suggestions": ["请确认本机已安装 git 且仓库目录未损坏。"],
        }
    if rev.returncode != 0 or not rev.stdout.strip():
        branches = []
        try:
            branch_out = runner(
                ["git", "-C", resolved, "for-each-ref", "--format=%(refname:short)", "refs/heads"],
                env=env,
                capture_output=True,
                text=True,
                timeout=10,
            )
            if branch_out.returncode == 0:
                branches = [b.strip() for b in branch_out.stdout.splitlines() if b.strip()][:5]
        except (subprocess.TimeoutExpired, OSError):
            pass
        suggestions = [
            f"检测到本地分支：{', '.join(branches)}，请将「分支 / ref」改为上述分支之一。"
            if branches
            else "本地仓库可能尚未创建任何 commit，请先执行一次 git commit 后再预检。"
        ]
        return {
            **base,
            "category": "ref_not_found",
            "source_type": "local",
            "normalized_repository": resolved,
            "summary": f"本地仓库中未找到分支或提交「{ref}」",
            "suggestions": suggestions,
        }
    sha = rev.stdout.strip().splitlines()[0]
    warnings = []
    try:
        dirty = runner(
            ["git", "-C", resolved, "status", "--porcelain", "--untracked-files=all"],
            env=env,
            capture_output=True,
            text=True,
            timeout=10,
        )
        if dirty.returncode == 0 and dirty.stdout.strip():
            warnings.append("本地工作区存在未提交改动；平台构建只会基于已提交的 commit，建议先 git commit 后再接入。")
    except (subprocess.TimeoutExpired, OSError):
        pass
    return {
        **base,
        "ok": True,
        "category": "ok",
        "source_type": "local",
        "normalized_repository": resolved,
        "resolved_sha": sha,
        "summary": f"预检通过：本地 Git 仓库可用，{ref} 指向 {sha[:12]}",
        "suggestions": [],
        "warnings": warnings,
    }


def fetch_source(source, directory, log):
    from .sources import repository

    if not source.commit:
        raise ValueError("Source fetch requires a pinned commit")
    repository(source.repository)
    directory = Path(directory)
    directory.parent.mkdir(parents=True, exist_ok=True)
    if directory.exists():
        raise ValueError("Source acquisition directory already exists")
    if shutil.disk_usage(directory.parent).free < 2 * 1024**3:
        raise ValueError("Insufficient disk space for source acquisition")
    env = _clean_git_env()
    with Path(log).open("wb") as output:
        for argv in (["init", "-q", str(directory)], ["-C", str(directory), "remote", "add", "origin", source.repository],
                     ["-C", str(directory), "-c", "http.version=HTTP/1.1", "fetch", "--depth=1", "origin", source.commit],
                     ["-C", str(directory), "-c", "core.hooksPath=/dev/null", "checkout", "--detach", source.commit]):
            subprocess.run(["git", *argv], env=env, stdout=output, stderr=subprocess.STDOUT, check=True, timeout=300)
