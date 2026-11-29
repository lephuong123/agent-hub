#!/usr/bin/env python3
"""`claude` giả cho test provider (plan-local-models PR1): ghi env + argv + settings nhận được vào `FAKE_CLAUDE_DUMP` (JSONL), rồi
phát stream-json theo prompt. Không gọi model, không mạng.

Prompt:
- `down`    : server model chết (spike 8a) — 2 × system/api_retry, assistant `error: server_error`, result subtype=success + is_error=true.
- `nomodel` : model sai (spike 8b) — assistant `error: model_not_found`, result is_error=true, api_error_status 404.
- `trunc:N` : (PR2) một lượt API có input N token (stream_event message_start + usage của result) — test phát hiện Ollama cắt prompt.
- `hold:S`  : (PR2) chờ S giây rồi xong — test trần đồng thời theo provider.
- còn lại   : xong, `total_cost_usd` GIẢ (CLI tính model lạ như Opus) + modelUsage costBasis "unknown".
"""
import json
import os
import sys
import time

sys.stdin.reconfigure(encoding="utf-8")
sys.stdout.reconfigure(encoding="utf-8")
args = sys.argv[1:]
if args == ["--version"]:
    print("2.1.302 (Claude Code)")
    sys.exit(0)
sid = args[args.index("--session-id") + 1] if "--session-id" in args else (args[args.index("--resume") + 1] if "--resume" in args else "s")
first = json.loads(sys.stdin.readline())
prompt = first["message"]["content"]
settings = None
if "--settings" in args:
    try:
        with open(args[args.index("--settings") + 1], encoding="utf-8") as f:
            settings = json.load(f)
    except (OSError, ValueError):
        settings = None
dump = os.environ.get("FAKE_CLAUDE_DUMP")
if dump:
    with open(dump, "a", encoding="utf-8") as f:
        f.write(json.dumps({"argv": args, "env": dict(os.environ), "settings": settings, "prompt": prompt}) + "\n")


def out(o):
    o.setdefault("session_id", sid)
    print(json.dumps(o), flush=True)


model = os.environ.get("ANTHROPIC_MODEL") or "claude-haiku-5-5"
out({"type": "system", "subtype": "init", "model": model, "cwd": ".", "tools": [], "mcp_servers": [], "plugins": [], "memory_paths": None,
     "claude_code_version": "2.1.302"})
if prompt.startswith("down"):
    for i in range(2):
        out({"type": "system", "subtype": "api_retry", "attempt": i + 1, "max_retries": 2, "retry_delay_ms": 10, "error_status": None,
             "error": "Connection refused"})
    text = "API Error: Connection refused. connect ECONNREFUSED 127.0.0.1:11434"
    out({"type": "assistant", "error": "server_error", "message": {"id": "m1", "content": [{"type": "text", "text": text}]}})
    out({"type": "result", "subtype": "success", "is_error": True, "total_cost_usd": 0, "usage": {"input_tokens": 0, "output_tokens": 0},
         "result": text, "duration_ms": 600, "num_turns": 1})
elif prompt.startswith("nomodel"):
    text = "API Error: 404 model 'nope' not found"
    out({"type": "assistant", "error": "model_not_found", "message": {"id": "m1", "content": [{"type": "text", "text": text}]}})
    out({"type": "result", "subtype": "success", "is_error": True, "api_error_status": 404, "total_cost_usd": 0,
         "usage": {"input_tokens": 0, "output_tokens": 0}, "result": text, "duration_ms": 700, "num_turns": 1})
elif prompt.startswith("trunc:"):
    n = int(prompt.split(":", 1)[1])
    out({"type": "stream_event", "event": {"type": "message_start", "message": {"model": model, "usage": {"input_tokens": n, "output_tokens": 1}}}})
    out({"type": "assistant", "message": {"id": "m1", "content": [{"type": "text", "text": "garbled"}]}})
    out({"type": "result", "subtype": "success", "is_error": False, "total_cost_usd": 0.5, "usage": {"input_tokens": n, "output_tokens": 3},
         "result": "garbled", "duration_ms": 5, "num_turns": 1})
else:
    if prompt.startswith("hold:"):
        time.sleep(float(prompt.split(":", 1)[1]))
    out({"type": "assistant", "message": {"id": "m1", "content": [{"type": "text", "text": f"echo: {prompt}"}]}})
    out({"type": "result", "subtype": "success", "is_error": False, "total_cost_usd": 0.37,
         "usage": {"input_tokens": 10596, "output_tokens": 20}, "modelUsage": {model: {"costBasis": "unknown", "contextWindow": 1000000}},
         "result": "ok", "duration_ms": 5, "num_turns": 1})
sys.exit(0)
