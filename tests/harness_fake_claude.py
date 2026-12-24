"""A stand-in for the claude binary that really talks to the AgentForge tool server.

A test writes `behave(prompt, system, schema, call, resume)`. It returns the reply text, or
the structured answer when a schema was given. `call(tool, args)` is a real MCP request.
"""

import sys
from pathlib import Path

PROGRAM = '''#!{python}
import importlib.util, json, os, sys, urllib.request, uuid
argv = sys.argv
if argv[1] == "auth":
    print(json.dumps({{"loggedIn": True, "authMethod": "claude.ai", "apiProvider": "firstParty",
                      "subscriptionType": "max"}}))
    sys.exit()
def option(name):
    return argv[argv.index(name) + 1] if name in argv else None
model, schema = option("--model"), option("--json-schema")
config = json.loads(option("--mcp-config") or "{{}}").get("mcpServers", {{}}).get("agentforge")
def rpc(method, params):
    body = json.dumps({{"jsonrpc": "2.0", "id": 1, "method": method, "params": params}}).encode()
    head = {{"Content-Type": "application/json",
            "Authorization": "Bearer " + os.environ["AGENTFORGE_RUN_TOKEN"]}}
    with urllib.request.urlopen(urllib.request.Request(config["url"], body, head)) as answer:
        return json.load(answer)["result"]
def call(tool, args):
    return json.loads(rpc("tools/call", {{"name": tool, "arguments": args}})["content"][0]["text"])
if (option("--resume") or "").startswith("gone"):
    print(json.dumps({{"type": "result", "subtype": "error_during_execution", "is_error": True,
                      "startup_failure_reason": "resume_target_not_found"}}))
    sys.exit(1)
tools = ["mcp__agentforge__" + t["name"] for t in rpc("tools/list", {{}})["tools"]] if config else []
def say(event):
    print(json.dumps(event), flush=True)
say({{"type": "system", "subtype": "init", "apiKeySource": "none", "model": model,
     "tools": tools + (["StructuredOutput"] if schema else [])}})
spec = importlib.util.spec_from_file_location("behaviour", {behaviour!r})
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
resume = option("--resume")
answer = module.behave(sys.stdin.read(), option("--system-prompt"),
                       schema and json.loads(schema), call, resume)
text = answer if isinstance(answer, str) else ""
say({{"type": "assistant", "message": {{"model": model, "content": [{{"type": "text", "text": text}}]}}}})
say({{"type": "result", "subtype": "success", "is_error": False, "result": text, "num_turns": 1,
     "session_id": resume or str(uuid.uuid4()), "usage": {{"input_tokens": 1, "output_tokens": 1}},
     "structured_output": None if isinstance(answer, str) else answer}})
'''


def install(folder: Path, behaviour: str) -> str:
    """Write the program and its behaviour, and return the path of the program."""
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "behaviour.py").write_text(behaviour)
    program = folder / "claude"
    program.write_text(
        PROGRAM.format(python=sys.executable, behaviour=str(folder / "behaviour.py"))
    )
    program.chmod(0o755)
    return str(program)
