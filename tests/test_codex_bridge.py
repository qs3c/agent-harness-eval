"""Unit tests for the Codex Responses-to-Chat bridge in codex-eval.patch and mock_model tool support."""

import importlib.util
import json
import subprocess
import threading
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from agent_harness_eval.integrations.catalog import RECIPES
from agent_harness_eval.resources import mock_model


def _load_codex_entry(tmp_path: Path):
    patch = (RECIPES / "codex-eval.patch").resolve()
    work = tmp_path / "patched"
    work.mkdir()
    subprocess.run(["git", "apply", str(patch)], cwd=work, check=True)
    entry_path = work / ".harness-eval" / "entry.py"
    spec = importlib.util.spec_from_file_location("codex_entry_under_test", entry_path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def test_mock_model_supports_codex_exec_command_tool():
    request = {
        "model": "fixture-model",
        "messages": [{"role": "user", "content": "Create result.txt"}],
        "tools": [
            {
                "type": "function",
                "function": {
                    "name": "exec_command",
                    "description": "Runs a command in a PTY",
                    "parameters": {
                        "type": "object",
                        "properties": {"cmd": {"type": "string"}},
                        "required": ["cmd"],
                    },
                },
            }
        ],
    }
    anthropic, response = mock_model.fixture(request)
    assert not anthropic
    tool_call = response["choices"][0]["message"]["tool_calls"][0]
    assert tool_call["function"]["name"] == "exec_command"
    assert json.loads(tool_call["function"]["arguments"]) == {"cmd": "printf 'ready\\n' > result.txt"}


def test_codex_responses_bridge_roundtrips_with_mock_model(tmp_path):
    entry = _load_codex_entry(tmp_path)
    received = []

    class MockChatHandler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            received.append((self.path, body))
            _, response = mock_model.fixture(body)
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps(response).encode("utf-8"))

    upstream = ThreadingHTTPServer(("127.0.0.1", 0), MockChatHandler)
    threading.Thread(target=upstream.serve_forever, daemon=True).start()
    bridge = entry.start_bridge(f"http://127.0.0.1:{upstream.server_address[1]}/v1", "fixture-model")
    try:
        url = f"http://127.0.0.1:{bridge.server_address[1]}/v1/responses"
        turn1 = {
            "model": "fixture-model",
            "stream": True,
            "instructions": "You are Codex.",
            "input": [{"type": "message", "role": "user", "content": [{"type": "input_text", "text": "Create result.txt"}]}],
            "tools": [
                {
                    "type": "function",
                    "name": "exec_command",
                    "description": "Run shell command",
                    "parameters": {"type": "object", "properties": {"cmd": {"type": "string"}}},
                },
                {"type": "web_search"},
            ],
        }
        req1 = urllib.request.Request(url, data=json.dumps(turn1).encode(), headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req1, timeout=10) as resp1:
            sse1 = resp1.read().decode("utf-8")
        assert "event: response.completed" in sse1
        assert '"type": "function_call"' in sse1
        assert '"name": "exec_command"' in sse1

        turn2 = {
            "model": "fixture-model",
            "stream": False,
            "input": [
                {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "Create result.txt"}]},
                {"type": "function_call", "call_id": "fixture-call", "name": "exec_command", "arguments": '{"cmd": "printf \'ready\\\\n\' > result.txt"}'},
                {"type": "function_call_output", "call_id": "fixture-call", "output": "ok"},
            ],
            "tools": turn1["tools"],
        }
        req2 = urllib.request.Request(url, data=json.dumps(turn2).encode(), headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req2, timeout=10) as resp2:
            data2 = json.loads(resp2.read().decode("utf-8"))
        assert data2["status"] == "completed"
        assert data2["output"][0]["type"] == "message"
        assert data2["output"][0]["content"][0]["text"] == "Created result.txt."
        assert len(received) == 2
        assert all(path == "/v1/chat/completions" for path, _ in received)
        # Non-function tools (e.g. web_search) are filtered out for openai-chat compatibility.
        assert [t["function"]["name"] for t in received[0][1]["tools"]] == ["exec_command"]
    finally:
        bridge.shutdown()
        bridge.server_close()
        upstream.shutdown()
        upstream.server_close()
