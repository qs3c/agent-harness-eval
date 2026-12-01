"""Network policy fingerprinting and runtime egress-isolation verification."""

import socket
import time
from pathlib import Path

from ..workspace.models import identity


def freeze(tasks, *, search=None, review=None):
    from harbor.models.task.config import TaskConfig

    rows = []
    for task in tasks:
        config = TaskConfig.model_validate_toml((task / "task.toml").read_text())
        rows.append(
            {
                "task": task.name,
                "mode": config.agent.network_mode.value
                if config.agent.network_mode
                else "unspecified",
                "allowed_hosts": sorted(config.agent.allowed_hosts or []),
            }
        )
    value = {
        "tasks": rows,
        "search": search,
        "review": review,
        "review_scope": "仅覆盖经过平台审查入口的搜索；普通浏览器或 shell 流量不自动受 JEV 审查",
    }
    return {**value, "digest": identity(value)}


def read_default_routes(proc_route=Path("/proc/net/route")):
    """Return non-loopback default gateway interfaces from Linux routing table."""
    routes = []
    try:
        lines = Path(proc_route).read_text().splitlines()
    except OSError:
        return None
    for line in lines[1:]:
        parts = line.split()
        if len(parts) < 4:
            continue
        iface, dest, flags = parts[0], parts[1], int(parts[3], 16)
        # RTF_UP (0x1) and default destination 0.0.0.0
        if iface != "lo" and dest == "00000000" and (flags & 0x1):
            routes.append(iface)
    return sorted(set(routes))


def probe_enforcement(
    policy_digest,
    *,
    relay_host="127.0.0.1",
    relay_port=18765,
    probe_targets=(("1.1.1.1", 443), ("8.8.8.8", 53)),
    proc_route=Path("/proc/net/route"),
):
    """Actively probe whether direct external egress is blocked while local relay works."""
    default_routes = read_default_routes(proc_route)
    egress_blocked = True
    for host, port in probe_targets:
        try:
            with socket.create_connection((host, port), timeout=0.3):
                egress_blocked = False
                break
        except OSError:
            continue
    relay_reachable = False
    try:
        with socket.create_connection((relay_host, relay_port), timeout=0.5):
            relay_reachable = True
    except OSError:
        relay_reachable = False
    enforced = (
        default_routes == []
        and egress_blocked
        and relay_reachable
    )
    return {
        "schema_version": 1,
        "policy_digest": policy_digest,
        "default_routes": default_routes,
        "external_egress_blocked": egress_blocked,
        "relay_reachable": relay_reachable,
        "network_enforced": enforced,
        "probed_at": time.time(),
    }


def verify_enforcement(record, expected_policy_digest):
    """Independently verify a persisted network-enforcement.json probe record."""
    if not isinstance(record, dict):
        return False
    return (
        record.get("schema_version") == 1
        and record.get("policy_digest") == expected_policy_digest
        and record.get("default_routes") == []
        and record.get("external_egress_blocked") is True
        and record.get("relay_reachable") is True
        and record.get("network_enforced") is True
    )
