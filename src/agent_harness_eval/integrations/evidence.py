"""Derived event views retain offsets into authoritative upstream output."""

import json


def normalize(logs, recipe):
    files = {("hermes", "cli-local-one-shot"): "hermes-stream.jsonl",
             ("opencode", "cli-standalone"): "opencode-stream.jsonl",
             ("codex", "cli-exec-responses-bridge"): "codex-stream.jsonl"}
    name = files.get((recipe.id, recipe.profile))
    if not name:
        return
    source = logs / name
    if not source.is_file() or (logs / "events.jsonl").exists():
        return
    events = []
    started_codex_tools = set()
    last_codex_message = None
    codex_tool_types = {"command_execution", "mcp_tool_call", "file_change", "web_search"}
    for number, line in enumerate(source.read_text().splitlines(), 1):
        if not line.strip():
            continue
        raw = json.loads(line)
        kind = raw.get("type")
        origin = {"file": source.name, "line": number, "kind": "native-cli"}
        if recipe.id == "codex":
            item = raw.get("item") if isinstance(raw.get("item"), dict) else {}
            item_type = item.get("type")
            item_id = item.get("id")
            if kind == "item.started" and item_type in codex_tool_types:
                if item_id:
                    started_codex_tools.add(item_id)
                data = {"name": item_type, "tool_call_id": item_id, "input": item}
                events.append({"type": "tool_call", "data": data, "source": origin})
            elif kind == "item.completed" and item_type in codex_tool_types:
                data = {"name": item_type, "tool_call_id": item_id, "input": item}
                if not item_id or item_id not in started_codex_tools:
                    events.append({"type": "tool_call", "data": data, "source": origin})
                events.append({
                    "type": "tool_result",
                    "data": {
                        "name": item_type,
                        "tool_call_id": item_id,
                        "output": item.get("aggregated_output", item.get("output")),
                        "exit_code": item.get("exit_code"),
                        "status": item.get("status"),
                        "item": item,
                    },
                    "source": origin,
                })
            elif kind == "item.completed" and item_type == "agent_message":
                last_codex_message = item.get("text")
                events.append({"type": "assistant_message", "data": raw, "source": origin})
            elif kind == "turn.completed":
                data = dict(raw)
                if last_codex_message is not None:
                    data["final_response"] = last_codex_message
                events.append({"type": "run_end", "data": data, "source": origin})
            else:
                events.append({"type": kind or "unknown", "data": raw, "source": origin})
            continue
        if recipe.id == "opencode":
            part = raw.get("part", {})
            if kind == "tool_use":
                state = part.get("state", {})
                data = {"name": part.get("tool"), "tool_call_id": part.get("id"), "input": state.get("input")}
                events.append({"type": "tool_call", "data": data, "source": origin})
                if state.get("status") in {"completed", "error"}:
                    events.append({"type": "tool_result", "data": {**data, "output": state.get("output"),
                                   "error": state.get("error"), "status": state["status"]}, "source": origin})
            else:
                events.append({"type": kind or "unknown", "data": raw, "source": origin})
            continue
        if kind == "tool_use":
            kind = "tool_call"
        elif kind == "result":
            kind = "run_end"
        data = dict(raw)
        if kind == "run_end":
            data["final_response"] = raw.get("text")
        events.append({"type": kind or "unknown", "data": data,
                       "source": origin})
    (logs / "events.jsonl").write_text("".join(json.dumps(event, ensure_ascii=False) + "\n" for event in events))
