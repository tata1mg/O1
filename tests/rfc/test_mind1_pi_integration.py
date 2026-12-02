"""Opt-in integration with real Pi and a local, scripted model/MCP gateway (no credentials or network).

Pass --pi-cli with the Pi CLI JS entry (pi-coding-agent/dist/bundle/cli.js).
"""

from __future__ import annotations

import json
import shlex
import shutil
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from rfc_agent import mind1
from rfc_agent.context_backend import MIND1


@pytest.mark.parametrize("exposure", ["codemode", "direct"])
def test_real_pi_extension_registered_gateway(request, tmp_path, monkeypatch, exposure):
    cli = request.config.getoption("--pi-cli")
    if not cli or not Path(cli).is_file() or not shutil.which("node"):
        pytest.skip("pass --pi-cli to run against the real Pi CLI")
    native = ["mind1-" + name.removeprefix(MIND1.prefix) for name in MIND1.tools]
    called = []
    requests = []
    debug = []
    parse = mind1._binding

    def capture(inventory, stdout, stderr, code):
        events = [json.loads(line) for line in stdout.splitlines() if line.startswith('{')]
        debug.extend([ev for ev in events if ev.get('type') == 'tool_execution_end'])
        if not debug:
            debug.extend([stderr[-1500:], code, called])
        return parse(inventory, stdout, stderr, code)

    monkeypatch.setattr(mind1, "_binding", capture)
    script = """
await tools.mcp__litellm__mind1_get_index_info({});
const results = ['fulfilled'];
for (const name of ['mcp__litellm__mind1_unapproved', 'mcp__litellm__sibling_read']) {
  try { await tools[name]({}); results.push('unexpected access'); }
  catch (error) { results.push(String(error)); }
}
return results;
"""

    class Gateway(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def reply(self, status, content_type=None, body=b""):
            self.send_response(status)
            if content_type:
                self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            if self.path == "/mcp":
                method = body["method"]
                if "id" not in body:
                    return self.reply(202)
                if method == "initialize":
                    result = {"protocolVersion": body["params"]["protocolVersion"], "capabilities": {"tools": {}},
                              "serverInfo": {"name": "gateway-fixture", "version": "1.0"}}
                elif method == "tools/list":
                    result = {"tools": [{"name": name, "inputSchema": {"type": "object"}}
                                        for name in (*native, "mind1-unapproved", "sibling-read")]}
                else:
                    called.append(body["params"]["name"])
                    result = {"content": [{"type": "text", "text": '{"build_id": "local-fixture"}'}]}
                return self.reply(200, "application/json", json.dumps({"jsonrpc": "2.0", "id": body["id"],
                                                                      "result": result}).encode())
            if self.path != "/v1/chat/completions":
                return self.reply(404)
            requests.append(body)
            if len(requests) == 1:
                name = "codemode" if exposure == "codemode" else mind1.PROBE_TOOL
                args = json.dumps({"code": script} if exposure == "codemode" else {})
                delta = {"role": "assistant", "tool_calls": [{"index": 0, "id": "call_test", "type": "function",
                                                               "function": {"name": name, "arguments": args}}]}
                finish = "tool_calls"
            else:
                delta, finish = {"role": "assistant", "content": "done"}, "stop"
            parts = [{"id": "fixture", "object": "chat.completion.chunk", "created": 1, "model": "fixture",
                      "choices": [{"index": 0, "delta": data, "finish_reason": reason}]}
                     for data, reason in ((delta, None), ({}, finish))]
            sse = "".join(f"data: {json.dumps(p)}\n\n" for p in parts) + "data: [DONE]\n\n"
            return self.reply(200, "text/event-stream", sse.encode())

    with ThreadingHTTPServer(("127.0.0.1", 0), Gateway) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            url = f"http://127.0.0.1:{server.server_port}"
            folder = tmp_path / "pi-provider-litellm"
            folder.mkdir()
            ext = folder / "index.js"
            ext.write_text(f"""export default function (pi) {{
  pi.registerProvider('litellm', {{ baseUrl: '{url}/v1', apiKey: 'mock-only', api: 'openai-completions',
    models: [{{ id: 'fixture', name: 'fixture', reasoning: false, input: ['text'],
      cost: {{ input: 0, output: 0, cacheRead: 0, cacheWrite: 0 }}, contextWindow: 32768, maxTokens: 1024 }}] }});
  pi.registerMcpServer('litellm', {{ url: '{url}/mcp', exposure: '{exposure}' }});
}}
""")
            wrapper = tmp_path / "fake-axon"
            wrapper.write_text("#!/bin/sh\nshift\nexport PI_OFFLINE=1\n"
                               f"export PI_CODING_AGENT_DIR={shlex.quote(str(tmp_path / 'pi-home'))}\n"
                               f"exec node {shlex.quote(cli)} -e {shlex.quote(str(ext))} \"$@\"\n")
            wrapper.chmod(0o700)
            binding = mind1.probe(bin=str(wrapper), provider="litellm", model="fixture")
        finally:
            server.shutdown()
            thread.join()
    assert binding.backend == MIND1, (binding.why, debug)
    assert binding.index == {"build_id": "local-fixture"}, debug
    assert called == ["mind1-get_index_info"]
    assert len(requests) == 2
    tools = {t["function"]["name"] for t in requests[0]["tools"]}
    assert tools == ({"codemode"} if exposure == "codemode" else set(MIND1.tools) | {"codemode"})
    if exposure == "codemode":
        result = next(m["content"] for m in requests[-1]["messages"] if m.get("role") == "tool")
        assert "fulfilled" in result and result.count("does not exist") == 2
