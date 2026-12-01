from .models import Command
from .process import run


async def git(directory, *args):
    result = await run(
        Command(
            argv=["git", "-c", "core.hooksPath=/dev/null", "-C", str(directory), *args],
            timeout_seconds=120,
        ),
        directory,
        limit=4 * 1024 * 1024,
    )
    if result["returncode"] or result["truncated"]:
        raise ValueError(
            "Git failed or output exceeds 4 MiB: " + result["stderr"][:2000]
        )
    return result["stdout"].strip()


async def clone(source, target, commit):
    if target.exists():
        raise ValueError("Candidate workspace already exists; create a new candidate")
    await git(
        source,
        "clone",
        "--no-hardlinks",
        "--no-checkout",
        "--",
        str(source),
        str(target),
    )
    await git(target, "checkout", "--detach", commit)
    if await git(target, "rev-parse", "HEAD") != commit:
        raise ValueError("Clone does not match parent commit")


async def assert_clean(workspace, commit):
    if await git(workspace, "rev-parse", "HEAD") != commit or await git(
        workspace, "status", "--porcelain"
    ):
        raise ValueError("Candidate changed after commit; validation no longer applies")


async def is_dirty(directory):
    return bool(await git(directory, "status", "--porcelain"))


async def ref_commit(directory, ref):
    result = await run(
        Command(
            argv=[
                "git",
                "-c",
                "core.hooksPath=/dev/null",
                "-C",
                str(directory),
                "rev-parse",
                "--verify",
                "--quiet",
                f"{ref}^{{commit}}",
            ],
            timeout_seconds=60,
        ),
        directory,
        limit=1024 * 1024,
    )
    if result["returncode"] != 0:
        return None
    return result["stdout"].strip() or None


async def diff_stat(directory, parent_commit, commit):
    return await git(directory, "diff", "--stat", parent_commit, commit)


async def deliver_local_branch(workspace, target_repo, commit, branch):
    """Push a validated candidate commit to a new branch in a local source repo without touching its worktree."""
    await assert_clean(workspace, commit)
    if await is_dirty(target_repo):
        raise ValueError(
            "本地源仓库存在未提交改动，为避免覆盖您的当前工作区已拒绝交付；请先提交或暂存（git stash）后再试。"
        )
    full_ref = f"refs/heads/{branch}"
    existing = await ref_commit(target_repo, full_ref)
    if existing is not None:
        if existing == commit:
            return {"branch": branch, "commit": commit, "created": False}
        raise ValueError(
            f"本地源仓库分支 {branch} 已存在且指向不同提交（{existing[:10]}），拒绝覆盖。"
        )
    await git(workspace, "push", str(target_repo), f"{commit}:{full_ref}")
    delivered = await ref_commit(target_repo, full_ref)
    if delivered != commit:
        raise ValueError("本地分支创建校验失败，目标提交不一致")
    return {"branch": branch, "commit": commit, "created": True}
