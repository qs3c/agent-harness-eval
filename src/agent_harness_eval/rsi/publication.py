import json
import re
import shutil

from ..guardian.evidence import now, read, write
from .git import assert_clean, deliver_local_branch, diff_stat, git
from .models import Command, Profile
from .process import checked as _default_checked

checked = _default_checked


def cli_available(binary: str) -> bool:
    """Return True if the hosting CLI exists on PATH (or when checked() is mocked in tests)."""
    if checked is not _default_checked:
        return True
    return shutil.which(binary) is not None


def resolve_delivery(profile: Profile | dict) -> dict:
    """Determine whether a candidate delivers via a local source branch or a remote hosting PR."""
    if isinstance(profile, dict):
        delivery_mode = profile.get("delivery_mode") or "auto"
        github_repo = profile.get("github_repository")
        remote_repo = profile.get("remote_repository")
        platform = profile.get("hosting_platform")
        repository = str(profile.get("repository") or "")
    else:
        delivery_mode = profile.delivery_mode
        github_repo = profile.github_repository
        remote_repo = profile.remote_repository
        platform = profile.hosting_platform
        repository = str(profile.repository)

    if delivery_mode == "local_branch":
        return {"mode": "local_branch", "platform": "local", "repository": repository}
    if github_repo:
        return {"mode": "remote_pr", "platform": "github", "repository": github_repo}
    if remote_repo:
        return {
            "mode": "remote_pr",
            "platform": platform or "github",
            "repository": remote_repo,
        }
    if delivery_mode == "remote_pr":
        raise ValueError("已指定远端 PR 交付模式，但未配置 github_repository 或 remote_repository")
    return {"mode": "local_branch", "platform": "local", "repository": repository}


def readiness(store, record):
    """Only promote a complete improvement measured at this exact parent/child."""
    if record.get("validation_stale"):
        return False, record.get("validation_stale_reason", "上游基线已漂移，需要重新验证。")
    if record.get("profile", {}).get("integration_recipe"):
        from .validation import current

        value = record.get("validation", {})
        if not current(record, value) or not value.get("promotable"):
            return False, "分层验证未通过、已过期或没有 benchmark 改善证据，保留草稿。"
    evaluations = record.get("evaluations", [])
    if not evaluations:
        return False, "尚未完成父子复评，保留草稿。"
    latest = evaluations[-1]
    from .regression import enabled

    if enabled(record) and latest.get("kind") != "targeted_regression":
        return False, "原任务重跑不能证明故障修复，需完成 DSH 针对性父子回归，保留草稿。"
    if latest.get("assessment") != "improved":
        return False, "最新父子复评未明确改善，保留草稿。"
    if (
        not latest.get("finished_at")
        or latest.get("issues")
        or any(latest.get("errors", {}).values())
    ):
        return False, "复评未完成或存在异常，保留草稿。"
    for side, key in (("parent", "parent_commit"), ("candidate", "candidate_commit")):
        expected = record["parent_commit" if side == "parent" else "commit"]
        measured = latest.get(key)
        if measured is None:
            # Legacy records retained source commits in frozen build metadata.
            identity = latest.get("id", "")
            if not re.fullmatch(r"[0-9a-f]{32}", identity):
                return False, "无法确认复评源码版本，保留草稿。"
            root = store.path("candidates", record["id"]) / "evaluations" / identity
            try:
                artifacts = read(root / (side + "-artifacts.json"), {})
                if not artifacts or any(
                    artifact.get("commit") != expected or not artifact.get("sha256")
                    for artifact in artifacts.values()
                ):
                    return False, "无法确认复评源码版本，保留草稿。"
            except (OSError, ValueError, AttributeError):
                return False, "无法确认复评源码版本，保留草稿。"
        elif measured != expected:
            return False, "复评源码版本与当前候选不一致，保留草稿。"
    return True, "最新父子复评明确改善，且被测父子提交与当前候选一致。"


def validate_url(repo, url, *, platform="github"):
    if platform == "gitee":
        pattern = rf"https://gitee\.com/{re.escape(repo)}/pulls/[0-9]+"
    elif platform == "gitlab":
        pattern = rf"https://gitlab\.com/{re.escape(repo)}/-/merge_requests/[0-9]+"
    else:
        pattern = rf"https://github\.com/{re.escape(repo)}/pull/[0-9]+"
    if not re.fullmatch(pattern, url):
        raise ValueError("Unexpected PR URL; inspect publication log before retry")


def _allowed_remotes(platform: str, repo: str) -> set[str]:
    host = {"github": "github.com", "gitee": "gitee.com", "gitlab": "gitlab.com"}[platform]
    return {
        f"https://{host}/{repo}.git",
        f"https://{host}/{repo}",
        f"git@{host}:{repo}.git",
    }


def _manual_pr_guide(platform: str, repo: str, branch: str, base: str, title: str, body_path: str, ready: bool, cli_name: str) -> dict:
    if platform == "gitee":
        create_url = f"https://gitee.com/{repo}/pull/new/{branch}...{base}"
        platform_label = "Gitee"
    elif platform == "gitlab":
        create_url = f"https://gitlab.com/{repo}/-/merge_requests/new?merge_request%5Bsource_branch%5D={branch}&merge_request%5Btarget_branch%5D={base}"
        platform_label = "GitLab"
    else:
        create_url = f"https://github.com/{repo}/compare/{base}...{branch}?expand=1"
        platform_label = "GitHub"
    pr_kind = "正式 PR" if ready else "草稿 PR"
    return {
        "platform": platform,
        "platform_label": platform_label,
        "repository": repo,
        "branch": branch,
        "base": base,
        "create_pr_url": create_url,
        "title": title,
        "pr_body_path": body_path,
        "recommended_state": "ready" if ready else "draft",
        "reason": f"未检测到 {platform_label} 自动建 PR 命令行工具（{cli_name}），已将验证通过的候选分支推送至远端，请按以下指引创建{pr_kind}。",
        "steps": [
            f"打开链接：{create_url}",
            f"确认源分支为 {branch}、目标分支为 {base}，并{'勾选草稿（Draft）' if not ready else '提交为待审阅 PR'}。",
            f"复制标题：{title}",
            f"从本地文件 {body_path} 复制中英文双语 PR 正文。",
        ],
    }


async def _publish_local_branch(store, record, profile: Profile):
    from .runner import write_pr_body

    root = store.path("candidates", record["id"])
    workspace = root / "workspace"
    branch = f"rsi/fix-{record['id'][:12]}"
    result = await deliver_local_branch(workspace, profile.repository, record["commit"], branch)
    stat = await diff_stat(workspace, record["parent_commit"], record["commit"])
    if record.get("diagnosis", {}).get("summary_en") and record.get("diagnosis", {}).get("changes_en"):
        write_pr_body(store, record)
    ready, ready_reason = readiness(store, record)
    delivery = {
        "mode": "local_branch",
        "branch": result["branch"],
        "commit": result["commit"],
        "parent_commit": record["parent_commit"],
        "repository": str(profile.repository),
        "created": result["created"],
        "diff_stat": stat,
        "ready": ready,
        "ready_reason": ready_reason,
        "delivered_at": now(),
    }
    write(root / "local-delivery.json", delivery)
    record["delivery_mode"] = "local_branch"
    record["local_delivery"] = delivery
    record["pr_ready_reason"] = ready_reason
    record.pop("pr_manual_guide", None)
    store.save("candidates", record)


class RemoteHostingAdapter:
    platform: str = "github"
    cli_binary: str = "gh"
    pass_env: list[str] = []

    async def publish(self, store, record, profile: Profile, repo: str):
        raise NotImplementedError


class GitHubAdapter(RemoteHostingAdapter):
    platform = "github"
    cli_binary = "gh"
    pass_env = ["GH_TOKEN", "GITHUB_TOKEN"]

    async def publish(self, store, record, profile: Profile, repo: str):
        from ..console import redact
        from .runner import pr_title, write_pr_body

        root = store.path("candidates", record["id"])
        workspace = root / "workspace"
        await assert_clean(workspace, record["commit"])
        branch = "codex/rsi-" + record["id"]
        # The destination must also be the source repository's configured GitHub remote.
        remote = await git(profile.repository, "remote", "get-url", "origin")
        if remote not in _allowed_remotes("github", repo):
            raise ValueError("Configured PR destination does not match source origin")
        ready, record["pr_ready_reason"] = readiness(store, record)
        record["delivery_mode"] = "remote_pr"

        if not cli_available(self.cli_binary):
            write_pr_body(store, record)
            body = root / "PR.md"
            body.write_text(redact(body.read_text(encoding="utf-8")), encoding="utf-8")
            write(
                root / "publication-intent.json",
                {"platform": "github", "repository": repo, "branch": branch, "commit": record["commit"]},
            )
            await checked(
                Command(
                    argv=[
                        "git",
                        "-c",
                        "core.hooksPath=/dev/null",
                        "push",
                        remote,
                        f"{record['commit']}:refs/heads/{branch}",
                    ],
                    pass_env=self.pass_env,
                ),
                workspace,
                root / "push.json",
            )
            record["pr_state"] = "manual_required"
            record["pr_manual_guide"] = _manual_pr_guide(
                "github", repo, branch, profile.pr_base, redact(pr_title(record)), str(body), ready, self.cli_binary
            )
            store.save("candidates", record)
            return

        common = ["gh", "pr"]
        result = await checked(
            Command(
                argv=[
                    *common,
                    "list",
                    "--repo",
                    repo,
                    "--head",
                    branch,
                    "--state",
                    "all",
                    "--json",
                    "url,headRefOid,state,isDraft",
                ],
                pass_env=self.pass_env,
            ),
            workspace,
        )
        existing = json.loads(result["stdout"])
        if existing:
            if len(existing) != 1:
                raise ValueError("Multiple PRs found for this candidate branch")
            pr = existing[0]
            url = pr["url"]
            validate_url(repo, url, platform="github")
            if record.get("pr_url") and record["pr_url"] != url:
                raise ValueError("Existing PR does not match recorded publication")
            state = pr["state"]
            if state not in {"OPEN", "CLOSED", "MERGED"} or type(pr["isDraft"]) is not bool:
                raise ValueError("Unexpected GitHub PR state")
            record["pr_url"] = url
            record["pr_state"] = (
                state.lower() if state != "OPEN" else "draft" if pr["isDraft"] else "ready"
            )
            record.pop("pr_manual_guide", None)
            store.save("candidates", record)
            if state != "OPEN":
                return
            if pr["headRefOid"] != record["commit"]:
                raise ValueError(
                    "Existing PR branch does not match this validated candidate"
                )
            write_pr_body(store, record)
            body = root / "PR.md"
            body.write_text(redact(body.read_text(encoding="utf-8")), encoding="utf-8")
            # Older gh pr edit versions query the retired Projects Classic fields.
            # The REST update needs only title/body and does not change draft state.
            payload = root / "pr-edit-request.json"
            write(
                payload,
                {
                    "title": redact(pr_title(record)),
                    "body": body.read_text(encoding="utf-8"),
                },
            )
            await checked(
                Command(
                    argv=[
                        "gh",
                        "api",
                        f"repos/{repo}/pulls/{url.rsplit('/', 1)[1]}",
                        "--hostname",
                        "github.com",
                        "--method",
                        "PATCH",
                        "--input",
                        str(payload),
                        "--jq",
                        ".html_url",
                    ],
                    pass_env=self.pass_env,
                ),
                workspace,
                root / "pr-edit.json",
            )
            if ready and pr["isDraft"]:
                await checked(
                    Command(
                        argv=[*common, "ready", url, "--repo", repo],
                        pass_env=self.pass_env,
                    ),
                    workspace,
                    root / "pr-ready.json",
                )
                record["pr_state"] = "ready"
        else:
            if record.get("pr_url"):
                raise ValueError(
                    "Recorded PR was not found; refusing to create a duplicate"
                )
            write_pr_body(store, record)
            body = root / "PR.md"
            body.write_text(redact(body.read_text(encoding="utf-8")), encoding="utf-8")
            write(
                root / "publication-intent.json",
                {"repository": repo, "branch": branch, "commit": record["commit"]},
            )
            await checked(
                Command(
                    argv=[
                        "git",
                        "-c",
                        "core.hooksPath=/dev/null",
                        "push",
                        remote,
                        f"{record['commit']}:refs/heads/{branch}",
                    ],
                    pass_env=self.pass_env,
                ),
                workspace,
                root / "push.json",
            )
            result = await checked(
                Command(
                    argv=[
                        *common,
                        "create",
                        "--repo",
                        repo,
                        *([] if ready else ["--draft"]),
                        "--base",
                        profile.pr_base,
                        "--head",
                        branch,
                        "--title",
                        pr_title(record),
                        "--body-file",
                        str(body),
                    ],
                    pass_env=self.pass_env,
                ),
                workspace,
                root / "publish.json",
            )
            url = result["stdout"].strip()
            record["pr_state"] = "ready" if ready else "draft"
            record.pop("pr_manual_guide", None)
        validate_url(repo, url, platform="github")
        record["pr_url"] = url
        store.save("candidates", record)


class GenericPushWithManualGuideAdapter(RemoteHostingAdapter):
    """Push validated branch to Gitee / GitLab and degrade cleanly to a manual PR guide when no CLI is available."""

    def __init__(self, platform: str, cli_binary: str, pass_env: list[str]):
        self.platform = platform
        self.cli_binary = cli_binary
        self.pass_env = pass_env

    async def publish(self, store, record, profile: Profile, repo: str):
        from ..console import redact
        from .runner import pr_title, write_pr_body

        root = store.path("candidates", record["id"])
        workspace = root / "workspace"
        await assert_clean(workspace, record["commit"])
        branch = "codex/rsi-" + record["id"]
        remote = await git(profile.repository, "remote", "get-url", "origin")
        if remote not in _allowed_remotes(self.platform, repo):
            raise ValueError("Configured PR destination does not match source origin")
        ready, record["pr_ready_reason"] = readiness(store, record)
        record["delivery_mode"] = "remote_pr"
        write_pr_body(store, record)
        body = root / "PR.md"
        body.write_text(redact(body.read_text(encoding="utf-8")), encoding="utf-8")
        write(
            root / "publication-intent.json",
            {"platform": self.platform, "repository": repo, "branch": branch, "commit": record["commit"]},
        )
        await checked(
            Command(
                argv=[
                    "git",
                    "-c",
                    "core.hooksPath=/dev/null",
                    "push",
                    remote,
                    f"{record['commit']}:refs/heads/{branch}",
                ],
                pass_env=self.pass_env,
            ),
            workspace,
            root / "push.json",
        )
        record["pr_state"] = "manual_required"
        record["pr_manual_guide"] = _manual_pr_guide(
            self.platform,
            repo,
            branch,
            profile.pr_base,
            redact(pr_title(record)),
            str(body),
            ready,
            self.cli_binary,
        )
        store.save("candidates", record)


ADAPTERS: dict[str, RemoteHostingAdapter] = {
    "github": GitHubAdapter(),
    "gitee": GenericPushWithManualGuideAdapter("gitee", "gitee", ["GITEE_TOKEN"]),
    "gitlab": GenericPushWithManualGuideAdapter("gitlab", "glab", ["GITLAB_TOKEN"]),
}


async def publish(store, record, *, best_effort=False):
    """Publish or reconcile, retaining partial progress for a safe retry."""
    try:
        await _publish(store, record)
    except Exception as error:
        from ..console import redact

        record["pr_sync_error"] = redact(str(error))
        store.save("candidates", record)
        if best_effort:
            return
        raise
    else:
        record["pr_sync_error"] = None
        record["pr_synced_at"] = now()
        store.save("candidates", record)


async def _publish(store, record):
    profile = Profile.model_validate(record["profile"])
    target = resolve_delivery(profile)
    if target["mode"] == "local_branch":
        await _publish_local_branch(store, record, profile)
        return
    adapter = ADAPTERS.get(target["platform"])
    if adapter is None:
        raise ValueError(f"暂不支持的远端代码托管平台：{target['platform']}")
    await adapter.publish(store, record, profile, target["repository"])
