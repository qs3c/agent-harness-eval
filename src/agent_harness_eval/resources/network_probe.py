"""Dependency-free container probe recording direct egress isolation evidence."""

import json
import os
import socket
import time
from pathlib import Path


def read_default_routes(proc_route=Path("/proc/net/route")):
    routes = []
    try:
        lines = proc_route.read_text().splitlines()
    except OSError:
        return None
    for line in lines[1:]:
        parts = line.split()
        if len(parts) < 4:
            continue
        iface, dest, flags = parts[0], parts[1], int(parts[3], 16)
        if iface != "lo" and dest == "00000000" and (flags & 0x1):
            routes.append(iface)
    return sorted(set(routes))


def main():
    directory = Path(os.environ.get("HARNESS_POLICY_DIRECTORY", "/installed-agent"))
    logs = Path(os.environ.get("HARNESS_LOG_DIRECTORY", "/logs/agent"))
    policy_file = directory / "model-policy.json"
    if not policy_file.is_file():
        return
    record = json.loads(policy_file.read_text())
    policy_digest = record.get("digest")

    default_routes = read_default_routes()
    egress_blocked = True
    for host, port in (("1.1.1.1", 443), ("8.8.8.8", 53)):
        try:
            with socket.create_connection((host, port), timeout=0.3):
                egress_blocked = False
                break
        except OSError:
            continue

    relay_reachable = False
    try:
        with socket.create_connection(("127.0.0.1", 18765), timeout=0.5):
            relay_reachable = True
    except OSError:
        relay_reachable = False

    payload = {
        "schema_version": 1,
        "policy_digest": policy_digest,
        "default_routes": default_routes,
        "external_egress_blocked": egress_blocked,
        "relay_reachable": relay_reachable,
        "network_enforced": (
            default_routes == [] and egress_blocked and relay_reachable
        ),
        "probed_at": time.time(),
    }
    logs.mkdir(parents=True, exist_ok=True)
    (logs / "network-enforcement.json").write_text(json.dumps(payload, indent=2))


if __name__ == "__main__":
    main()
