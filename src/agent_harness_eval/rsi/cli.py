import asyncio
import json
from pathlib import Path

from ..paths import add_data_dir_args, resolve_data_dir


def register(sub):
    q = sub.add_parser(
        "rsi-case", help="Freeze an evaluation diagnosis case (no model execution)"
    )
    q.add_argument("run", type=Path)
    q.add_argument("--agent", required=True)
    q.add_argument("--trials", nargs="+")
    add_data_dir_args(q)
    q = sub.add_parser(
        "rsi-candidate", help="Create an isolated improvement candidate from a case"
    )
    q.add_argument("case")
    q.add_argument("--profile", required=True)
    q.add_argument("--parent")
    add_data_dir_args(q)
    q = sub.add_parser(
        "rsi-action", help="Queue improve/evaluate/publish; optionally execute now"
    )
    q.add_argument("candidate")
    q.add_argument("kind", choices=["improve", "evaluate", "publish"])
    q.add_argument("--execute", action="store_true")
    q.add_argument("--allow-live", action="store_true")
    q.add_argument("--confirm-unbounded", action="store_true")
    add_data_dir_args(q)
    q = sub.add_parser("rsi-work", help="Execute a queued RSI action")
    q.add_argument("action")
    q.add_argument("--allow-live", action="store_true")
    add_data_dir_args(q)


def execute(args):
    from .evidence import create_case
    from .runner import create_candidate, perform
    from .store import Store

    root = resolve_data_dir(args.root, allow_in_repo=getattr(args, "allow_in_repo_data", False))
    store = Store(root)
    if args.command == "rsi-case":
        result = create_case(store, args.run, args.agent, args.trials)
    elif args.command == "rsi-candidate":
        result = asyncio.run(
            create_candidate(store, args.case, args.profile, args.parent)
        )
    elif args.command == "rsi-action":
        result = store.enqueue(args.candidate, args.kind, args.confirm_unbounded)
        if args.execute:
            from ..operations.commands import Commands
            from ..operations.manager import ensure
            from ..operations.submission import wait

            commands = Commands(root)
            job = commands.submit("rsi", {"action_id": result["id"]}, key="rsi:" + result["id"])
            ensure(root, allow_live=args.allow_live)
            wait(commands, job["id"])
            result = store.action(result["id"])
    else:
        from ..operations.worker import is_managed_worker

        if is_managed_worker():
            asyncio.run(perform(store, args.action, args.allow_live))
        else:
            from ..operations.commands import Commands
            from ..operations.manager import ensure
            from ..operations.submission import wait

            commands = Commands(root)
            job = commands.submit("rsi", {"action_id": args.action}, key="rsi:" + args.action)
            ensure(root, allow_live=args.allow_live)
            wait(commands, job["id"])
        result = store.action(args.action)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    if result.get("status") in {"failed", "interrupted"}:
        raise SystemExit(1)
